"""Process termination around durable journal and SQLite transaction boundaries."""
import os
from pathlib import Path
import subprocess
import sys

import pytest
import hivemind
from hivemind.config import Config
from hivemind.core import Hivemind
from hivemind.errors import ConflictError


CHILD = r'''
import os, sys
from pathlib import Path
from hivemind.config import Config
from hivemind.core import Hivemind
from hivemind import journal
from hivemind.index import Index
home, doc_id, point = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
if point == 'during-recovery':
    original = journal.atomic_write
    def stop_after_restore(path, text):
        original(path, text)
        if Path(path).suffix == '.md': os._exit(81)
    journal.atomic_write = stop_after_restore
hm = Hivemind(Config(home=home, embedder='hash'), auto_sync=False)
if point in ('before-intent', 'after-intent'):
    original = journal._Journal.prepare
    def stop_prepare(self, path, text):
        if point == 'before-intent': os._exit(81)
        original(self, path, text)
        os._exit(81)
    journal._Journal.prepare = stop_prepare
elif point in ('upsert', 'update_fields', 'supersede'):
    index_method = 'update_fields' if point == 'supersede' else point
    original = getattr(Index, index_method)
    def stop_index(self, *args, **kwargs):
        original(self, *args, **kwargs)
        os._exit(81)
    setattr(Index, index_method, stop_index)
if point == 'supersede':
    hm.write_memory(type='fact', project='demo', agent='owner', title='successor', body='new', supersedes=[doc_id])
elif point == 'upsert':
    hm.update_memory(doc_id, expected_version=1, agent='owner', body='changed')
elif point != 'during-recovery':
    hm.update_memory(doc_id, expected_version=1, agent='owner', status='archived')
raise AssertionError('crash point not reached')
'''


def _crash(home, doc_id, point):
    env = dict(os.environ)
    env['PYTHONPATH'] = str(Path(hivemind.__file__).resolve().parent.parent)
    env['HIVEMIND_NO_KEYCHAIN'] = '1'
    env['HIVEMIND_EMBEDDER'] = 'hash'
    result = subprocess.run([sys.executable, '-c', CHILD, str(home), doc_id, point], env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 81, (result.returncode, result.stdout, result.stderr)


def _setup(hm):
    item = hm.write_memory(type='fact', project='demo', agent='owner', title='crash', body='original')
    path = Path(item['path'])
    before = path.read_bytes()
    home = hm.cfg.home
    hm.index.db.close()
    return item['id'], path, before, home


def test_sync_recovers_writer_crash_between_start_and_scan(hm, monkeypatch):
    item = hm.write_memory(type='fact', project='demo', agent='owner', title='crash', body='original')
    path = Path(item['path'])
    before = path.read_bytes()
    original = hm._iter_files
    crashed = False

    def interrupt(root, pattern):
        nonlocal crashed
        if not crashed:
            crashed = True
            _crash(hm.cfg.home, item['id'], 'upsert')
        yield from original(root, pattern)

    monkeypatch.setattr(hm, '_iter_files', interrupt)
    result = hm.sync(force=True)
    assert result['errors'], result
    assert path.read_bytes() == before
    assert hm.index.doc(item['id'])['version'] == 1
    assert hm.sync(force=True)['errors'] == []
    assert hm.verify_index()['ok']


@pytest.mark.parametrize('point', ['before-intent', 'after-intent', 'upsert', 'update_fields'])
def test_process_exit_at_write_boundaries(hm, point):
    doc_id, path, before, home = _setup(hm)
    _crash(home, doc_id, point)
    recovered = Hivemind(Config(home=home, embedder='hash'), auto_sync=False)
    try:
        assert path.read_bytes() == before
        assert recovered.get(doc_id)['meta']['version'] == 1
        assert recovered.index.doc(doc_id)['status'] == 'active'
        assert not list((home / 'index' / '.write-journal').glob('*.json'))
    finally:
        recovered.index.db.close()
    again = Hivemind(Config(home=home, embedder='hash'), auto_sync=False)
    try:
        assert path.read_bytes() == before
        assert again.get(doc_id)['meta']['version'] == 1
    finally:
        again.index.db.close()


def test_process_exit_during_recovery_is_idempotent(hm):
    doc_id, path, before, home = _setup(hm)
    _crash(home, doc_id, 'update_fields')
    assert path.read_bytes() != before
    _crash(home, doc_id, 'during-recovery')
    assert path.read_bytes() == before
    recovered = Hivemind(Config(home=home, embedder='hash'), auto_sync=False)
    try:
        assert recovered.get(doc_id)['meta']['version'] == 1
        assert path.read_bytes() == before
        assert not list((home / 'index' / '.write-journal').glob('*.json'))
    finally:
        recovered.index.db.close()


def test_manual_edit_after_interruption_fails_closed(hm):
    doc_id, path, before, home = _setup(hm)
    _crash(home, doc_id, 'update_fields')
    path.write_text('manual edit', encoding='utf-8')
    with pytest.raises(ConflictError, match='Manual recovery required'):
        Hivemind(Config(home=home, embedder='hash'), auto_sync=False)
    assert path.read_text(encoding='utf-8') == 'manual edit'
    assert list((home / 'index' / '.write-journal').glob('*.json'))

def test_manual_edit_concurrent_with_write_fails_closed(hm, tmp_path):
    import time
    doc_id, path, before, home = _setup(hm)
    ready, proceed = tmp_path / 'ready', tmp_path / 'proceed'
    child = r'''
import sys, time
from pathlib import Path
from hivemind import journal
from hivemind.config import Config
from hivemind.core import Hivemind
from hivemind.errors import ConflictError
home, doc_id, ready, proceed = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4])
hm = Hivemind(Config(home=home, embedder='hash'), auto_sync=False)
original = journal._Journal.prepare
def paused(self, path, text):
    ready.touch()
    deadline = time.monotonic() + 15
    while not proceed.exists():
        if time.monotonic() > deadline: raise TimeoutError('test coordination')
        time.sleep(.01)
    original(self, path, text)
journal._Journal.prepare = paused
try:
    hm.update_memory(doc_id, expected_version=1, agent='owner', status='archived')
except ConflictError:
    pass
else:
    raise AssertionError('manual edit not rejected')
finally:
    hm.index.db.close()
'''
    env = dict(os.environ)
    env['PYTHONPATH'] = str(Path(hivemind.__file__).resolve().parent.parent)
    env['HIVEMIND_NO_KEYCHAIN'] = '1'
    env['HIVEMIND_EMBEDDER'] = 'hash'
    proc = subprocess.Popen([sys.executable, '-c', child, str(home), doc_id, str(ready), str(proceed)],
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 15
        while not ready.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(.01)
        assert ready.exists(), 'child did not reach write boundary'
        path.write_text('manual edit during write', encoding='utf-8')
        proceed.touch()
        out, err = proc.communicate(timeout=20)
        assert proc.returncode == 0, (out, err)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    assert path.read_text(encoding='utf-8') == 'manual edit during write'
    restored = Hivemind(Config(home=home, embedder='hash'), auto_sync=False)
    try:
        assert restored.index.doc(doc_id)['version'] == 1
    finally:
        restored.index.db.close()

def test_multifile_conflict_does_not_partially_undo_crash(hm):
    doc_id, old, before, home = _setup(hm)
    _crash(home, doc_id, 'supersede')
    journal_dir = home / 'index' / '.write-journal'
    assert list(journal_dir.glob('*.json'))
    notes = set((home / 'memory').rglob('*.md'))
    successors = notes - {old}
    assert len(successors) == 1
    successor = successors.pop()
    successor_bytes = successor.read_bytes()
    old_after = old.read_bytes()
    old.write_text('human changed old record', encoding='utf-8')
    with pytest.raises(ConflictError, match='Manual recovery required'):
        Hivemind(Config(home=home, embedder='hash'), auto_sync=False)
    assert old.read_text(encoding='utf-8') == 'human changed old record'
    assert successor.read_bytes() == successor_bytes
    assert list(journal_dir.glob('*.json'))
    # Restoring the expected interrupted state permits a clean retry.
    old.write_bytes(old_after)
    recovered = Hivemind(Config(home=home, embedder='hash'), auto_sync=False)
    try:
        assert old.read_bytes() == before
        assert not successor.exists()
        assert not list(journal_dir.glob('*.json'))
    finally:
        recovered.index.db.close()
    again = Hivemind(Config(home=home, embedder='hash'), auto_sync=False)
    again.index.db.close()


def test_recovery_rechecks_before_mutation(tmp_path, monkeypatch):
    import base64
    import hashlib
    from hivemind import journal
    home = tmp_path / 'home'
    root = home / 'memory'
    root.mkdir(parents=True)
    first, second = root / 'first.md', root / 'second.md'
    first.write_text('after first', encoding='utf-8')
    second.write_text('after second', encoding='utf-8')
    def item(path, before, after):
        return {'path': str(path), 'before': base64.b64encode(before.encode()).decode(),
                'after_hash': hashlib.sha256(after.encode()).hexdigest()}
    files = [item(first, 'before first', 'after first'), item(second, 'before second', 'after second')]
    original = journal._read
    reads = 0
    def concurrent(path):
        nonlocal reads
        reads += 1
        if reads == 3:
            path.write_text('human edit', encoding='utf-8')
        return original(path)
    monkeypatch.setattr(journal, '_read', concurrent)
    with pytest.raises(ConflictError, match='Manual recovery required'):
        journal._restore(Config(home=home), files)
    assert second.read_text(encoding='utf-8') == 'human edit'
    assert first.read_text(encoding='utf-8') == 'after first'
