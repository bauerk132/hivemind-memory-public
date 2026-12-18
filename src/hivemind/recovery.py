"""Offline restore drills; evidence is separate from the live store and backups."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sqlite3
import tempfile
import zipfile
from datetime import datetime, timezone
from dataclasses import replace
from collections import Counter
from pathlib import Path

from . import backup
from .config import Config, load_config
from .core import Hivemind
from .pathio import io_path, display_path
from .store import atomic_write, parse_markdown
from .retrieve import query_terms


def _evidence(home):
    home = io_path(Path(home).expanduser().absolute()).resolve()
    if home == home.parent:
        raise ValueError('invalid home')
    name = hashlib.sha256(os.path.normcase(str(home)).encode()).hexdigest()[:24]
    return home, home.parent / ('.hivemind-drill-' + name + '.json')


def drill_status(home):
    try:
        home, path = _evidence(home)
        if backup._is_link(path):
            raise ValueError('unsafe evidence')
        if not path.exists():
            return {'last_attempt': None, 'last_verified': None}
        data = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(data, dict) or set(data) != {'last_attempt', 'last_verified'}:
            raise ValueError('invalid evidence')
        for key in ('last_attempt', 'last_verified'):
            row = data[key]
            if row is None:
                continue
            if (not isinstance(row, dict) or type(row.get('ok')) is not bool
                    or not isinstance(row.get('time'), str)
                    or not re.fullmatch(r'[0-9T:+.\-Z]{10,40}', row['time'])
                    or (row['ok'] and (set(row) != {'ok', 'time', 'files', 'managed_ids', 'samples', 'source_fingerprint'}
                        or type(row['files']) is not int or type(row['managed_ids']) is not int
                        or row['files'] < 1 or row['managed_ids'] < 1 or type(row['samples']) is not int
                        or not 1 <= row['samples'] <= row['managed_ids'] <= row['files'] or not isinstance(row['source_fingerprint'], str)
                        or not re.fullmatch(r'[0-9a-f]{64}', row['source_fingerprint'])))
                    or (not row['ok'] and (set(row) != {'ok', 'time', 'reason'}
                        or row['reason'] not in {'validation_failed', 'restore_failed', 'verification_failed', 'drill_failed'}))
                    or (key == 'last_verified' and not row['ok'])):
                raise ValueError('invalid evidence')
            if datetime.fromisoformat(row['time'].replace('Z', '+00:00')).utcoffset() is None:
                raise ValueError('invalid timestamp')
        return data
    except Exception:
        return {'last_attempt': None, 'last_verified': None, 'error': 'evidence_unavailable'}


def _inventory(source):
    """Read and hash an independently validated snapshot or mirror without following links."""
    source = io_path(source)
    if backup._is_link(source):
        raise ValueError('linked source')
    hashes, ids = {}, {}

    def consume(rel, stream):
        digest = hashlib.sha256()
        parts = rel.split('/')
        managed = (len(parts) >= 2 and parts[0] in ('memory', 'handoffs') and rel.endswith('.md')
                   and not any(p.startswith('.') for p in parts[1:])
                   and not (parts[0] == 'handoffs' and parts[1] == 'inbox'))
        chunks = []
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
            if managed:
                chunks.append(chunk)
        hashes[rel] = digest.hexdigest()
        if managed:
            meta, body = parse_markdown(b''.join(chunks).decode('utf-8'))
            doc_id = meta.get('id')
            if not isinstance(doc_id, str) or not doc_id.strip() or doc_id != doc_id.strip() or doc_id in ids:
                raise ValueError('invalid managed ID')
            title = meta.get('title') if isinstance(meta.get('title'), str) else ''
            ids[doc_id] = (rel, query_terms(title + ' ' + body[:4000]))

    if source.is_file() and source.suffix.lower() == '.zip':
        with zipfile.ZipFile(source) as z:
            entries = z.infolist()
            names = set()
            for info in entries:
                name = info.filename
                parts = name.rstrip('/').split('/')
                mode = info.external_attr >> 16
                key = name.rstrip('/').casefold()
                if (not name or name.startswith('/') or '\\' in name or ':' in name
                    or any(p in ('', '.', '..') for p in parts) or key in names
                    or (mode and stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR))):
                    raise ValueError('unsafe archive')
                names.add(key)
            for info in entries:
                if not info.is_dir() and info.filename != 'SNAPSHOT.json' and info.filename.split('/')[0].casefold() != 'index':
                    with z.open(info) as stream:
                        consume(info.filename, stream)
            # Bind the inventory to the entire archive, including its manifest and index.
        digest = hashlib.sha256()
        with source.open('rb') as stream:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
        source_digest = digest.hexdigest()
    elif source.is_dir():
        def fail(error):
            raise error
        for root, dirs, filenames in os.walk(source, followlinks=False, onerror=fail):
            root = Path(root)
            for name in dirs + filenames:
                p = root / name
                if backup._is_link(p) or not (p.is_file() or p.is_dir()):
                    raise ValueError('unsafe mirror')
            dirs[:] = [d for d in dirs if not (root == source and d.casefold() in backup.EXCLUDE_DIRS)]
            for name in filenames:
                p = root / name
                rel = p.relative_to(source).as_posix()
                if backup.EXCLUDE_FILES.match(name) or rel == 'SNAPSHOT.json':
                    continue
                with p.open('rb') as stream:
                    consume(rel, stream)
        source_digest = None
    else:
        raise ValueError('invalid source')
    if not ids:
        raise ValueError('no managed documents')
    return hashes, ids, source_digest


def _run_drill(home: Path, source: Path) -> dict:
    result = {'ok': False, 'time': datetime.now(timezone.utc).isoformat(), 'reason': 'validation_failed'}
    evidence = None
    safe_evidence = False
    try:
        home, evidence = _evidence(home)
        source = io_path(Path(source).expanduser().absolute())
        resolved_source = source.resolve()
        if backup._is_link(source) or backup._is_link(evidence):
            raise ValueError('unsafe path')
        if (resolved_source == home or home in resolved_source.parents or
            (source.is_dir() and (resolved_source in home.parents or resolved_source in evidence.parents)) or
            resolved_source == evidence):
            raise ValueError('overlapping paths')
        safe_evidence = True
        previous = drill_status(home)
        if previous.get('error'):
            raise ValueError('unsafe evidence')
        before, ids, digest = _inventory(source)
        result['reason'] = 'restore_failed'
        with tempfile.TemporaryDirectory(prefix='.hivemind-drill-', dir=home.parent) as temp:
            target = io_path(Path(temp) / 'restored')
            backup.restore(Config(home=target, embedder='hash', sources=[], llm_enabled=False), source)
            result['reason'] = 'verification_failed'
            after, after_ids, after_digest = _inventory(source)
            if before != after or ids != after_ids or digest != after_digest:
                raise ValueError('source changed')
            for marker in ('http-token-source', 'remote-token-source'):
                if (target / marker).read_text(encoding='ascii').strip() != 'pending':
                    raise ValueError('restored token backend not disabled')
            for rel, expected in before.items():
                # Fresh-home restore intentionally disables stored token backends.
                if rel in ('http-token-source', 'remote-token-source'):
                    continue
                path = target.joinpath(*rel.split('/'))
                if backup._is_link(path) or not path.is_file():
                    raise ValueError('restored bytes differ')
                actual_hash = hashlib.sha256()
                with path.open('rb') as stream:
                    while chunk := stream.read(1024 * 1024):
                        actual_hash.update(chunk)
                if actual_hash.hexdigest() != expected:
                    raise ValueError('restored bytes differ')
            restored_cfg = replace(load_config(target), home=display_path(target), sources=[], read_only=True,
                                   embedder='hash', embed_model='', llm_enabled=False, sync_interval=float('inf'))
            hm = Hivemind(restored_cfg, auto_sync=False)
            try:
                rows = {r['id']: (Path(r['path']), r['content_hash']) for r in hm.index.db.execute('SELECT id, path, content_hash FROM docs')}
                if set(rows) != set(ids) or any(io_path(rows[i][0]).resolve() != (target / ids[i][0]).resolve()
                                                   or rows[i][1] != before[ids[i][0]] for i in ids):
                    raise ValueError('index mismatch')
                if not hm.verify_index(sync_first=False)['ok']:
                    raise ValueError('index verification failed')
                # Exercise one representative from each managed kind present.
                kinds = {rel.split('/')[0] for rel, _ in ids.values()}
                sampled = set()
                frequencies = Counter(token for _, terms in ids.values() for token in set(terms))
                for kind in sorted(kinds):
                    candidates = []
                    for doc_id, (rel, terms) in ids.items():
                        if rel.split('/')[0] != kind or not terms:
                            continue
                        distinct = sorted(set(terms), key=lambda t: (frequencies[t], t))[:6]
                        candidates.append((sum(1 / frequencies[t] for t in distinct), doc_id, distinct))
                    candidates.sort(key=lambda c: (-c[0], c[1]))
                    for _, doc_id, distinct in candidates[:8]:
                        opened = hm.get(doc_id)
                        if opened['meta'].get('id') != doc_id:
                            raise ValueError('open failed')
                        matches = hm.search(' '.join(distinct), k=10, kinds=['handoff' if kind == 'handoffs' else kind], include_superseded=True)
                        if doc_id in {m['id'] for m in matches}:
                            sampled.add(kind)
                            break
                if sampled != kinds:
                    raise ValueError('no searchable representative')
            finally:
                hm.index.db.close()
            final_hashes, final_ids, final_digest = _inventory(source)
            if (before, ids, digest) != (final_hashes, final_ids, final_digest):
                raise ValueError('source changed')
        fingerprint = digest or hashlib.sha256(json.dumps(before, sort_keys=True).encode()).hexdigest()
        result = {'ok': True, 'time': result['time'], 'files': len(before), 'managed_ids': len(ids),
                  'samples': len(sampled), 'source_fingerprint': fingerprint}
        previous['last_verified'] = result
    except Exception:
        previous = locals().get('previous', {'last_attempt': None, 'last_verified': None})
    if safe_evidence and evidence is not None and not previous.get('error'):
        try:
            if backup._is_link(evidence):
                raise ValueError('unsafe evidence')
            previous['last_attempt'] = result
            atomic_write(evidence, json.dumps(previous, sort_keys=True))
            if os.name != 'nt':
                fd = os.open(evidence.parent, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        except Exception:
            return {'ok': False, 'time': result['time'], 'reason': 'evidence_unavailable'}
    return result





def run_drill(home: Path, source: Path) -> dict:
    """Serialize drills for this home; a crashed process releases the SQLite lock."""
    stamp = datetime.now(timezone.utc).isoformat()
    db = None
    try:
        resolved_home, evidence = _evidence(home)
        source = io_path(Path(source).expanduser().absolute())
        resolved_source = source.resolve()
        lock = evidence.with_suffix('.lock.sqlite')
        if (backup._is_link(lock) or backup._is_link(source) or resolved_source in (evidence, lock)
                or resolved_source == resolved_home or resolved_home in resolved_source.parents
                or (source.is_dir() and (resolved_source in resolved_home.parents or resolved_source in evidence.parents))):
            raise ValueError('unsafe path')
        # Fully initialize a unique private database before publishing its name.
        # Publication never replaces a pre-existing file, including a foreign lock.
        if not lock.exists():
            fd, staged_name = tempfile.mkstemp(prefix='.hivemind-lock-', suffix='.sqlite', dir=lock.parent)
            os.close(fd)
            staged = Path(staged_name)
            try:
                initial = sqlite3.connect(str(staged))
                try:
                    initial.execute('CREATE TABLE owner (identity TEXT NOT NULL)')
                    initial.execute('INSERT INTO owner VALUES (?)', (evidence.name,))
                    initial.commit()
                finally:
                    initial.close()
                try:
                    if os.name == 'nt':
                        os.rename(staged, lock)  # Windows rename fails if destination exists.
                    else:
                        import fcntl
                        parent_fd = os.open(lock.parent, os.O_RDONLY)
                        try:
                            fcntl.flock(parent_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            if not lock.exists() and not backup._is_link(lock):
                                os.rename(staged, lock)
                        finally:
                            fcntl.flock(parent_fd, fcntl.LOCK_UN)
                            os.close(parent_fd)
                except FileExistsError:
                    pass
            finally:
                staged.unlink(missing_ok=True)
        if backup._is_link(lock) or not lock.is_file() or lock.stat().st_nlink != 1:
            raise ValueError('unsafe lock')
        with lock.open('rb') as header:
            if header.read(16) != b'SQLite format 3\x00':
                raise ValueError('invalid lock')
        db = sqlite3.connect(str(lock), timeout=0)
        db.execute('BEGIN EXCLUSIVE')
        if db.execute('SELECT identity FROM owner').fetchall() != [(evidence.name,)]:
            raise ValueError('invalid lock owner')
        return _run_drill(resolved_home, source)
    except Exception:
        return {'ok': False, 'time': stamp, 'reason': 'drill_failed'}
    finally:
        if db is not None:
            db.close()
