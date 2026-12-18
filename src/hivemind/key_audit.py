"""Read-only legacy key audit and explicitly guarded index enforcement."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from pathlib import Path

from .backup import _is_link as _backup_is_link
from .pathio import io_path, display_path
from .errors import ConflictError
from .store import parse_markdown
from .util import norm_agent, norm_project, truncate

INDEX_SQL = "CREATE UNIQUE INDEX docs_scoped_active_key ON docs(project, kind, source_key) WHERE source_key IS NOT NULL AND source_key != '' AND status NOT IN ('superseded', 'archived') AND kind IN ('memory', 'handoff')"


def _is_link(path):
    return _backup_is_link(io_path(path))


def handoff_fingerprint(title, sender, recipient, body, priority, evidence, links, git=None, deadline=None):
    data = [title, sender, recipient, body.strip(), priority, evidence, links]
    if git is not None:
        data.append(git)
    if deadline is not None:
        data.append({"deadline": deadline})
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, separators=(',', ':'), sort_keys=True).encode()).hexdigest()


def original_handoff_fingerprint(doc):
    meta = doc.meta
    if meta.get('creation_fingerprint'):
        return meta['creation_fingerprint']
    # Older transitions append updates to the body. Recover the creation body
    # only when version and recorded transition history account for each edit.
    history = meta.get('history') or []
    if doc.version != max(1, len(history)):
        return None
    body = doc.body.strip()
    for event in reversed(history[1:]):
        if event.get('action') in ('renew', 'release', 'reassign') and not event.get('body_note'):
            continue
        if event.get('note'):
            marker = f"\n\n## Update: {event.get('status')} by {event.get('by')} ({event.get('at')})\n\n"
            pos = body.rfind(marker)
            if pos < 0 or truncate(body[pos + len(marker):], 160) != event['note']:
                return None
            body = body[:pos].strip()
    original_recipient = next((event.get('previous_to_agent') for event in history
                               if event.get('action') == 'reassign'), meta.get('to_agent'))
    return handoff_fingerprint(meta.get('title', ''), norm_agent(meta.get('from_agent') or meta.get('agent')),
                               norm_agent(original_recipient or 'any'), body, meta.get('priority') or 'P3',
                               meta.get('evidence') or [], meta.get('links') or [], meta.get('git'), meta.get('creation_deadline'))


def scan_keys(cfg):
    groups, records, errors = {}, [], []
    seen_ids = set()
    for root, kind in ((cfg.memory_dir, 'memory'), (cfg.handoff_dir, 'handoff')):
        if _is_link(root):
            errors.append({'path': str(root), 'error': 'linked root is not audited'})
            continue
        if not io_path(root).exists():
            continue
        paths = []
        def walk_error(exc):
            errors.append({'path': str(display_path(Path(exc.filename))) if exc.filename else str(root), 'error': 'cannot read directory'})
        for directory, dirs, files in os.walk(io_path(root), onerror=walk_error, followlinks=False):
            base = root / Path(directory).relative_to(io_path(root))
            for name in list(dirs):
                path = base / name
                if name.startswith('.') or (kind == 'handoff' and path == cfg.inbox_dir):
                    dirs.remove(name)
                elif _is_link(path):
                    dirs.remove(name)
                    errors.append({'path': str(path), 'error': 'linked directory is not audited'})
            for name in files:
                if name.startswith('.') or not name.endswith('.md'):
                    continue
                path = base / name
                if _is_link(path):
                    errors.append({'path': str(path), 'error': 'linked file is not audited'})
                else:
                    paths.append(path)
        for path in sorted(paths):
            try:
                raw = io_path(path).read_bytes()
                m, _ = parse_markdown(raw.decode('utf-8'))
                if not all(isinstance(m.get(k), str) and m[k].strip() for k in ('id', 'project', 'status')) or m.get('kind', kind) != kind:
                    raise ValueError('missing or invalid id, kind, project, or status')
                if norm_project(m['project']) != m['project']:
                    raise ValueError('project is not normalized')
                if m['id'] in seen_ids:
                    raise ValueError('duplicate record id')
                seen_ids.add(m['id'])
                status = m['status']
                key = m.get('source_key')
                if key is not None and not isinstance(key, str):
                    raise ValueError('source_key is not a string')
                row = {'id': m['id'], 'path': str(path), 'kind': kind, 'project': m['project'],
                       'status': status, 'hash': hashlib.sha256(raw).hexdigest(), 'key': key}
                records.append(row)
                if key and status not in ('archived', 'superseded'):
                    groups.setdefault((kind, m['project'], key), []).append(row)
            except (OSError, UnicodeError, ValueError, TypeError):
                errors.append({'path': str(path), 'error': 'unreadable or invalid record metadata'})
    collisions = [{'kind': k[0], 'project': k[1], 'records': [{'id': r['id'], 'path': r['path']} for r in rows]}
                  for k, rows in groups.items() if len(rows) > 1]
    return records, {'scanned': len(records), 'collisions': collisions, 'errors': errors}


def activate_constraint(cfg):
    """Under the writer lock, refuse any ambiguous, stale or incomplete store."""
    if cfg.read_only:
        raise ConflictError('Cannot enable a constraint in read-only mode.')
    if not io_path(cfg.db_path).is_file():
        raise ConflictError('Index does not exist; sync and audit before activation.')
    db = sqlite3.connect(str(io_path(cfg.db_path)), timeout=30, isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        db.execute('BEGIN IMMEDIATE')
        if any(io_path(cfg.db_path.parent / '.write-journal').glob('*.json')):
            raise ConflictError('Pending write journal; recover before activation.')
        records, report = scan_keys(cfg)
        if report['errors'] or report['collisions']:
            raise ConflictError('Key audit found errors or collisions; reconcile manually before activation.')
        rows = db.execute("SELECT id, path, kind, project, status, source_key, content_hash FROM docs WHERE kind IN ('memory','handoff')").fetchall()
        indexed = {r['id']: r for r in rows}
        if len(indexed) != len(records):
            raise ConflictError('Index differs from Markdown; sync and repeat audit.')
        for r in records:
            old = indexed.get(r['id'])
            if old is None or any(old[a] != r[b] for a, b in (('path','path'), ('kind','kind'), ('project','project'), ('status','status'), ('source_key','key'), ('content_hash','hash'))):
                raise ConflictError('Index differs from Markdown; sync and repeat audit.')
        existing = db.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name='docs_scoped_active_key'").fetchone()
        if existing and existing['sql'] != INDEX_SQL:
            raise ConflictError('Existing scoped key index has an unexpected definition.')
        if not existing:
            db.execute(INDEX_SQL)
        db.execute('COMMIT')
        return report
    except BaseException:
        if db.in_transaction:
            db.execute('ROLLBACK')
        raise
    finally:
        db.close()
