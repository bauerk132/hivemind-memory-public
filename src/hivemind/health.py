"""Read-only, bounded-disclosure health evidence for an existing home."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
import tomllib
from contextlib import contextmanager
from datetime import date, datetime
from email.utils import getaddresses
from pathlib import Path
from urllib.parse import quote

from .config import DEFAULT_ROLES, DEFAULT_BACKUP, load_config
from .pathio import io_path
from .redact import redact


def _id(value):
    return hashlib.sha256(str(value).strip().lower().encode()).hexdigest()[:12]


def _date(value):
    try:
        return date.fromisoformat(value).isoformat()
    except (ValueError, TypeError):
        return None


def _json(path):
    try:
        value = json.loads(io_path(path).read_text(encoding='utf-8'))
        return ('ok', value) if isinstance(value, dict) else ('invalid', {})
    except FileNotFoundError:
        return 'absent', {}
    except (OSError, ValueError, UnicodeError):
        return 'invalid', {}


def _safe(value):
    # Configuration and database metadata can be corrupted or contain credentials.
    return value if isinstance(value, str) and re.fullmatch(r'[a-zA-Z0-9_.:/-]{1,100}', value) and not re.search(r'(token|secret|password|sk-|://)', value, re.I) and not re.match(r'^(?:/|\.\.?/|[a-zA-Z]:/)', value) and not redact(value)[1] else None


def _timestamp(value):
    try:
        return datetime.fromisoformat(value).isoformat() if isinstance(value, str) else None
    except ValueError:
        return None


@contextmanager
def readonly_index_snapshot(home):
    """Snapshot SQLite without source writes; use existing WAL shared memory when present."""
    path = io_path(Path(home) / 'index' / 'hivemind.db')
    if not path.exists():
        raise FileNotFoundError('index unavailable')
    wal, shm = Path(str(path) + '-wal'), Path(str(path) + '-shm')
    active = wal.exists() and wal.stat().st_size > 0
    if active and not shm.exists():
        raise OSError('WAL shared memory unavailable')
    immutable = not active
    initial = path.stat()
    uri = 'file:' + quote(str(path), safe=':') + '?mode=ro' + ('&immutable=1' if immutable else '')
    source = sqlite3.connect(uri, uri=True, timeout=1)
    snapshot = sqlite3.connect(':memory:')
    try:
        deadline = time.monotonic() + 3
        def progress(_status, _remaining, _total):
            if time.monotonic() > deadline:
                raise TimeoutError('index snapshot unavailable')
        source.backup(snapshot, pages=128, progress=progress, sleep=0.05)
        if immutable and wal.exists() and wal.stat().st_size:
            raise OSError('WAL appeared during snapshot')
        final = path.stat()
        if immutable and (initial.st_size, initial.st_mtime_ns) != (final.st_size, final.st_mtime_ns):
            raise OSError('index changed during snapshot')
        snapshot.execute('PRAGMA query_only=ON')
        yield snapshot
    finally:
        snapshot.close()
        source.close()


def _config(home):
    try:
        raw = tomllib.loads(io_path(home / 'hivemind.toml').read_text(encoding='utf-8'))
        retrieval, llm, backup = (raw.get(k, {}) for k in ('retrieval', 'llm', 'backup'))
        if not all(isinstance(x, dict) for x in (retrieval, llm, backup)):
            raise ValueError()
        if (('enabled' in llm and not isinstance(llm['enabled'], bool))
                or ('enabled' in backup and not isinstance(backup['enabled'], bool))
                or any(k in retrieval and not isinstance(retrieval[k], str) for k in ('embedder', 'embed_model'))):
            raise ValueError()
        cfg = load_config(home)
        roles = cfg.roles
        if not isinstance(roles, dict) or not isinstance(cfg.embedder, str) or not isinstance(cfg.embed_model, str):
            raise ValueError()
        targets = backup.get('targets', DEFAULT_BACKUP['targets'])
        if not isinstance(targets, list) or not all(isinstance(x, str) for x in targets):
            raise ValueError()
        email, notion = raw.get('email', {}), raw.get('notion', {})
        if not isinstance(email, dict) or not isinstance(notion, dict):
            raise ValueError()
        address = email.get('to') or email.get('from') or ''
        addresses = sorted({a.lower() for _, a in getaddresses([address]) if a}) if isinstance(address, str) else []
        email_ids = sorted({_id(a) for a in addresses} | ({_id(','.join(addresses))} if addresses else set()))
        notion_id = notion.get('handoff_log', '')
        notion_id = _id(notion_id.replace('collection://', '').replace('-', '')) if isinstance(notion_id, str) and notion_id else None
        return {'status': 'ok' if (cfg.embedder or 'hash').lower() in ('hash', 'fastembed', 'openai', 'voyage', 'ollama') else 'unsupported', 'embedding': {'provider': _safe(cfg.embedder or 'hash'), 'model': _safe(cfg.embed_model), 'model_status': 'default' if not cfg.embed_model else 'configured' if _safe(cfg.embed_model) else 'withheld'},
                'llm': {'enabled': cfg.llm_enabled,
                        'roles': {k: _safe(v) for k, v in roles.items() if k in DEFAULT_ROLES}},
                'destinations': {'email': email_ids, 'notion': [notion_id] if notion_id else []},
                'backup': {'enabled': backup.get('enabled', True) if isinstance(backup.get('enabled', True), bool) else None,
                           'targets': [{'kind': t if t in ('auto', 'onedrive', 'google-drive') else 'folder', 'id': _id(t)} for t in targets],
                           'local_target': bool(backup.get('local_dir', DEFAULT_BACKUP['local_dir']))}}
    except FileNotFoundError:
        return {'status': 'absent'}
    except (OSError, UnicodeError, ValueError, TypeError, AttributeError, KeyError):
        return {'status': 'invalid'}


def _index(home):
    path = io_path(home / 'index' / 'hivemind.db')
    result = {'status': 'unknown', 'active_embedder': None, 'fallback': None,
              'sync': {'last_completed': None, 'error_count': None, 'index_pending': None, 'evidence': 'unknown'},
              'handoffs': [], 'integrity': {'status': 'unknown'}}
    try:
        if not path.exists():
            result['status'] = 'absent'
            return result
        with readonly_index_snapshot(home) as db:
            meta = dict(db.execute('SELECT key, value FROM meta'))
            result['active_embedder'] = _safe(meta.get('embedder'))
            result['fallback'] = meta.get('health_embedder_fallback') if meta.get('health_embedder_fallback') in ('policy', 'unavailable', 'none') else None
            count = meta.get('health_sync_error_count')
            timestamp = _timestamp(meta.get('health_sync_at'))
            valid_count = isinstance(count, str) and count.isascii() and count.isdigit() and len(count) <= 10
            sync_evidence = ('unknown' if 'health_sync_at' not in meta and 'health_sync_error_count' not in meta else
                             'ok' if timestamp and valid_count else 'invalid')
            result['sync'] = {'last_completed': _timestamp(meta.get('health_sync_at')),
                              'error_count': int(count) if valid_count else None,
                              'index_pending': 'index_pending' in meta, 'evidence': sync_evidence}
            for doc_id, status, owner in db.execute("SELECT id,status,claimed_by FROM docs WHERE kind='handoff' AND status IN ('submitted','working','input-required') ORDER BY id"):
                result['handoffs'].append({'id': _safe(doc_id), 'status': status, 'owner': _safe(owner)})
            try:
                from .core import verify_index_readonly
                verification = verify_index_readonly(home, db)
                list_fields = ('missing', 'stale', 'changed', 'bad_chunks', 'bad_metadata', 'errors')
                numeric_fields = ('files', 'indexed', 'orphan_chunks', 'missing_chunks', 'missing_fts', 'orphan_fts', 'bad_fts')
                evidence = {key: len(verification[key]) for key in list_fields}
                evidence.update({key: verification[key] for key in numeric_fields})
                evidence['bad_vectors'] = bool(verification['bad_vectors'])
                evidence['bad_index_settings'] = verification['bad_index_settings']
                evidence['bad_embedder'] = bool(verification['bad_embedder'])
                evidence['status'] = 'ok' if verification['ok'] else 'degraded'
                result['integrity'] = evidence
            except Exception:
                # Detailed exceptions and paths may contain private data.
                result['integrity'] = {'status': 'unavailable'}
            result['status'] = 'ok'
    except (OSError, sqlite3.Error, ValueError, TypeError):
        result['status'] = 'invalid_or_unavailable'
    return result


def _delivery(home):
    state_status, state = _json(home / 'log' / 'nightly-state.json')
    email_status, email = _json(home / 'log' / 'delivery.json')
    notion_status, notion = _json(home / 'log' / 'notion-export.json')
    result = {'nightly_state': state_status, 'email_ledger': email_status, 'notion_ledger': notion_status,
              'email': {}, 'notion': {}}
    for channel in ('email', 'notion'):
        cursors, pending = state.get(channel + '_cursors', {}), state.get(channel + '_pending_days', {})
        if not isinstance(cursors, dict) or not isinstance(pending, dict):
            result['nightly_state'] = 'invalid'
            continue
        for dest in set(cursors) | set(pending):
            normalized_dest = dest.replace('-', '').replace('collection://', '') if channel == 'notion' else dest
            row = result[channel].setdefault(_id(normalized_dest), {'cursor': None, 'pending_days': [], 'ledger': {}})
            row['cursor'] = _date(cursors.get(dest))
            if dest in cursors and row['cursor'] is None:
                result['nightly_state'] = 'invalid'
            days = pending.get(dest, [])
            if not isinstance(days, list) or any(_date(v) is None for v in days):
                result['nightly_state'] = 'invalid'
            else:
                row['pending_days'] = sorted(set(days))
    for record in email.values():
        if not isinstance(record, dict) or not isinstance(record.get('destination'), str) or record.get('status') not in ('pending', 'sent', 'retry'):
            result['email_ledger'] = 'invalid'
            continue
        row = result['email'].setdefault(_id(record['destination']), {'cursor': None, 'pending_days': [], 'ledger': {}})
        status = record['status']
        row['ledger'][status] = row['ledger'].get(status, 0) + 1
        day = _date(record.get('day'))
        if day is None:
            result['email_ledger'] = 'invalid'
        else:
            row.setdefault('ledger_days', []).append({'day': day, 'status': status})
    deliveries = notion.get('deliveries', {})
    if not isinstance(deliveries, dict):
        result['notion_ledger'] = 'invalid'
    else:
        for key, record in deliveries.items():
            if not isinstance(key, str) or '|' not in key or not isinstance(record, dict):
                result['notion_ledger'] = 'invalid'
                continue
            if 'pending' in record and not isinstance(record['pending'], dict):
                result['notion_ledger'] = 'invalid'
                continue
            row = result['notion'].setdefault(_id(key.split('|', 1)[0].replace('-', '')), {'cursor': None, 'pending_days': [], 'ledger': {}})
            digest, page_id = record.get('completed_digest'), record.get('page_id')
            completed = (isinstance(digest, str) and bool(re.fullmatch(r'[0-9a-f]{64}', digest))
                         and isinstance(page_id, str) and bool(re.fullmatch(r'[0-9a-fA-F]{32}', page_id.replace('-', ''))))
            status = 'pending' if 'pending' in record else 'completed' if completed else 'unknown'
            row['ledger'][status] = row['ledger'].get(status, 0) + 1
            day = _date(key.split('|', 2)[1])
            if day is not None:
                row.setdefault('ledger_days', []).append({'day': day, 'status': status})
            else:
                result['notion_ledger'] = 'invalid'
    return result


def _backups(home):
    result = {'latest_report': None, 'targets': [], 'status': 'unknown'}
    try:
        files = sorted((p for p in io_path(home / 'log' / 'nightly').glob('????-??-??.json') if _date(p.stem)), reverse=True)
        if not files:
            return result
        status, report = _json(files[0])
        if status != 'ok' or not isinstance(report.get('destinations'), dict):
            result['status'] = 'invalid'
            return result
        targets = report['destinations'].get('backups')
        if not isinstance(targets, list):
            result['status'] = 'partial'
            return result
        if any(not isinstance(t, dict) or not isinstance(t.get('ok'), bool) for t in targets):
            result['status'] = 'invalid'
            return result
        result.update(status='recorded', latest_report=files[0].stem,
                      targets=[{'kind': _safe(t.get('kind')), 'id': _id(Path(t['path']).parent.parent) if isinstance(t.get('path'), str) and t['path'] else None, 'ok': t.get('ok') if isinstance(t.get('ok'), bool) else None}
                               for t in targets if isinstance(t, dict)])
    except OSError:
        result['status'] = 'unavailable'
    return result


def health_report(home: Path) -> dict:
    home = Path(home)
    try:
        from .recovery import drill_status
        recovery = drill_status(home)
    except (ImportError, OSError, ValueError, TypeError):
        recovery = {'last_attempt': None, 'last_verified': None, 'error': 'evidence_unavailable'}
    return {'config': _config(home), 'index': _index(home), 'delivery': _delivery(home),
            'backups': _backups(home), 'restore_drill': recovery}


def health_lines(report: dict) -> list[str]:
    index, sync, cfg = report['index'], report['index']['sync'], report['config']
    integrity = index['integrity']
    lines = [f"Config: {cfg['status']}",
             f"Index: {index['status']}; integrity: {integrity['status']}",
             f"Active indexed embedding: {index['active_embedder'] or 'unknown'}; fallback: {index['fallback'] or 'unknown'}",
             f"Last sync: {sync['last_completed'] or 'unknown'}; errors: {sync['error_count'] if sync['error_count'] is not None else 'unknown'}; index pending: {sync['index_pending']}; evidence: {sync['evidence']}"]
    if cfg['status'] in ('ok', 'unsupported'):
        lines.append(f"Configured embedding: {cfg['embedding']['provider'] or 'unknown'} / {cfg['embedding']['model'] or cfg['embedding']['model_status']}; LLM enabled: {cfg['llm']['enabled']}")
        for role, model in cfg['llm']['roles'].items():
            lines.append(f"LLM {role}: {model or 'unknown'}")
        for target in cfg['backup']['targets']:
            lines.append(f"Configured backup: {target['kind']} ({target['id']})")
        lines.append(f"Configured local backup: {'yes' if cfg['backup']['local_target'] else 'no'}")
    if integrity['status'] in ('ok', 'degraded'):
        lines.append(f"Integrity: {integrity['files']} files, {integrity['indexed']} indexed, {integrity['missing']} missing, {integrity['stale']} stale, {integrity['changed']} changed; FTS issues {integrity['missing_fts'] + integrity['orphan_fts'] + integrity['bad_fts']}; bad vectors {integrity['bad_vectors']}; settings issues {integrity['bad_index_settings']}; embedder mismatch {integrity['bad_embedder']}")
    lines.append(f"Open handoffs: {len(index['handoffs']) if index['status'] == 'ok' else 'unknown'}")
    for item in index['handoffs'][:20]:
        lines.append(f"  {item['id'] or 'unknown'}: {item['status']}; owner {item['owner'] or 'unclaimed/unknown'}")
    if len(index['handoffs']) > 20:
        lines.append(f"  {len(index['handoffs']) - 20} more handoffs omitted")
    delivery = report['delivery']
    lines.append(f"Delivery evidence: email {delivery['email_ledger']}; Notion {delivery['notion_ledger']}; cursors {delivery['nightly_state']}")
    lines.append('Destination IDs are SHA-256 prefixes of normalized destination values.')
    for channel in ('email', 'notion'):
        configured = set(cfg.get('destinations', {}).get(channel, []))
        destinations = sorted(set(delivery[channel]) | configured)
        for destination in destinations[:20]:
            item = delivery[channel].get(destination, {'cursor': None, 'pending_days': [], 'ledger': {}})
            label = 'configured' if destination in configured else 'previous or unverified'
            lines.append(f"  {channel} {destination} ({label}): cursor {item['cursor'] or 'unknown'}; {len(item['pending_days'])} pending days")
            for status, count in sorted(item['ledger'].items()):
                lines.append(f"    {status}: {count} records")
            for day in sorted(item['pending_days'], reverse=True)[:10]:
                lines.append(f"    pending day: {day}")
            records = sorted(item.get('ledger_days', []), key=lambda r: r['day'], reverse=True)
            records.sort(key=lambda r: r['status'] != 'pending')
            for record in records[:10]:
                lines.append(f"    {record['day']}: {record['status']}")
            remaining = max(0, len(item['pending_days']) - 10) + max(0, len(item.get('ledger_days', [])) - 10)
            if remaining:
                lines.append(f"    {remaining} more day records omitted")
        if len(destinations) > 20:
            lines.append(f"  {len(destinations) - 20} more {channel} destinations omitted")
    backup = report['backups']
    lines.append(f"Backup evidence: {backup['status']}; latest report {backup['latest_report'] or 'unknown'}")
    for item in backup['targets'][:20]:
        outcome = 'succeeded' if item['ok'] is True else 'failed' if item['ok'] is False else 'unknown'
        lines.append(f"  {item['kind'] or 'unknown'} ({item['id'] or 'unknown target'}): {outcome}")
    drill = report['restore_drill']
    if drill.get('error'):
        lines.append('Restore drill evidence: unavailable or invalid')
    for key, label in (('last_attempt', 'Last restore attempt'), ('last_verified', 'Last verified restore')):
        item = drill.get(key)
        lines.append(f"{label}: {item.get('time', 'unknown') if item else 'unknown'}; outcome {('succeeded' if item.get('ok') else item.get('reason', 'failed')) if item else 'unknown'}")
    return lines
