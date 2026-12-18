from pathlib import Path
import json
import zipfile

from hivemind import backup, recovery


def test_drill_snapshot_and_failure_preserves_success(hm, tmp_path):
    hm.write_memory(type='fact', project='demo', title='Recovery probe', body='Lantern quasar recovery verification', agent='codex')
    source = tmp_path / 'snapshot.zip'
    backup.make_snapshot(hm.cfg, source)
    result = recovery.run_drill(hm.cfg.home, source)
    assert result['ok'], result
    status = recovery.drill_status(hm.cfg.home)
    assert status['last_verified'] == result
    source.write_bytes(b'corrupt')
    failed = recovery.run_drill(hm.cfg.home, source)
    assert not failed['ok']
    assert recovery.drill_status(hm.cfg.home)['last_verified'] == result
    assert recovery.drill_status(hm.cfg.home)['last_attempt'] == failed


def test_drill_rejects_empty_and_unsafe_zip(tmp_path):
    home = tmp_path / 'home'
    home.mkdir()
    (home / 'sentinel').write_text('unchanged')
    source = tmp_path / 'bad.zip'
    with zipfile.ZipFile(source, 'w') as z:
        z.writestr('../escape', 'bad')
        z.writestr('SNAPSHOT.json', json.dumps({'files': 1}))
    assert not recovery.run_drill(home, source)['ok']
    assert (home / 'sentinel').read_text() == 'unchanged'
    assert not (tmp_path / 'escape').exists()


def test_drill_detects_changed_source(hm, tmp_path, monkeypatch):
    hm.write_memory(type='fact', project='demo', title='Probe', body='unique lantern quasar', agent='codex')
    source = tmp_path / 'mirror'
    backup._mirror(hm.cfg.home, source)
    original = backup.restore
    def changed(cfg, source_path, **kwargs):
        result = original(cfg, source_path, **kwargs)
        (source / 'new.txt').write_text('changed')
        return result
    monkeypatch.setattr(backup, 'restore', changed)
    assert not recovery.run_drill(hm.cfg.home, source)['ok']


def test_drill_failed_search_cannot_pass(hm, tmp_path, monkeypatch):
    hm.write_memory(type='fact', project='demo', title='Probe', body='unique lantern quasar', agent='codex')
    source = tmp_path / 'mirror'
    backup._mirror(hm.cfg.home, source)
    monkeypatch.setattr(recovery.Hivemind, 'search', lambda *args, **kwargs: [])
    assert not recovery.run_drill(hm.cfg.home, source)['ok']


def test_drill_evidence_alias_must_not_replace_source(tmp_path):
    home = tmp_path / 'home'
    home.mkdir()
    _, source = recovery._evidence(home)
    source.write_text('keep this file')
    assert not recovery.run_drill(home, source)['ok']
    assert source.read_text() == 'keep this file'


def test_drill_rejects_duplicate_ids(hm, tmp_path):
    hm.write_memory(type='fact', project='demo', title='Probe', body='unique lantern quasar', agent='codex')
    source = tmp_path / 'mirror'
    backup._mirror(hm.cfg.home, source)
    note = next((source / 'memory').rglob('*.md'))
    (note.parent / 'duplicate.md').write_bytes(note.read_bytes())
    assert not recovery.run_drill(hm.cfg.home, source)['ok']


def test_drill_rejects_link_without_touching_target(hm, tmp_path):
    import pytest
    hm.write_memory(type='fact', project='demo', title='Probe', body='unique lantern quasar', agent='codex')
    source = tmp_path / 'mirror'
    backup._mirror(hm.cfg.home, source)
    target = tmp_path / 'external'
    target.write_text('protected')
    try:
        (source / 'link').symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip('symlink unavailable')
    assert not recovery.run_drill(hm.cfg.home, source)['ok']
    assert target.read_text() == 'protected'


def test_drill_concurrent_lock_does_not_overwrite_success(hm, tmp_path, monkeypatch):
    import threading
    hm.write_memory(type='fact', project='demo', title='Probe', body='unique lantern quasar', agent='codex')
    source = tmp_path / 'mirror'
    backup._mirror(hm.cfg.home, source)
    assert recovery.run_drill(hm.cfg.home, source)['ok']
    last = recovery.drill_status(hm.cfg.home)['last_verified']
    entered, release = threading.Event(), threading.Event()
    original = backup.restore
    def blocking(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return original(*args, **kwargs)
    monkeypatch.setattr(backup, 'restore', blocking)
    thread = threading.Thread(target=recovery.run_drill, args=(hm.cfg.home, source))
    thread.start()
    try:
        assert entered.wait(10)
        assert not recovery.run_drill(hm.cfg.home, source)['ok']
        assert recovery.drill_status(hm.cfg.home)['last_verified'] == last
    finally:
        release.set()
        thread.join(20)
    assert not thread.is_alive()


def test_drill_checks_memory_and_handoff_without_resync(hm, tmp_path, monkeypatch):
    hm.write_memory(type='fact', project='demo', title='Probe', body='unique lantern quasar', agent='codex')
    hm.create_handoff(title='Handoff recovery', project='demo', from_agent='codex', next_step='velvet octopus followup')
    source = tmp_path / 'mirror'
    backup._mirror(hm.cfg.home, source)
    original = recovery.Hivemind.sync
    def forbidden_sync(self, *args, **kwargs):
        if str(self.cfg.home).endswith('restored'):
            raise AssertionError('verification must not rebuild the restored index')
        return original(self, *args, **kwargs)
    monkeypatch.setattr(recovery.Hivemind, 'sync', forbidden_sync)
    result = recovery.run_drill(hm.cfg.home, source)
    assert result['ok'], result
    assert result['samples'] == 2
    assert len(result['source_fingerprint']) == 64


def test_drill_evidence_collision_does_not_clobber(hm, tmp_path):
    hm.write_memory(type='fact', project='demo', title='Probe', body='unique lantern quasar', agent='codex')
    source = tmp_path / 'mirror'
    backup._mirror(hm.cfg.home, source)
    _, evidence = recovery._evidence(hm.cfg.home)
    evidence.write_text('unrelated file')
    assert not recovery.run_drill(hm.cfg.home, source)['ok']
    assert evidence.read_text() == 'unrelated file'


def test_drill_deep_home_and_mirror(hm, tmp_path):
    hm.write_memory(type='fact', project='demo', title='Probe', body='unique lantern quasar', agent='codex')
    deep = tmp_path
    for i in range(9):
        deep = deep / ('long-segment-' + str(i) + '-abcdefghijklmnop')
    from hivemind.pathio import io_path
    io_path(deep).mkdir(parents=True)
    source = deep / 'mirror'
    backup._mirror(hm.cfg.home, source)
    home = deep / 'live'
    io_path(home).mkdir()
    result = recovery.run_drill(home, source)
    assert result['ok'], result


def test_drill_detects_tampered_restored_bytes(hm, tmp_path, monkeypatch):
    hm.write_memory(type='fact', project='demo', title='Probe', body='unique lantern quasar', agent='codex')
    source = tmp_path / 'mirror'
    backup._mirror(hm.cfg.home, source)
    original = backup.restore
    def corrupt(cfg, path, **kwargs):
        result = original(cfg, path, **kwargs)
        note = next((cfg.home / 'memory').rglob('*.md'))
        note.write_text('corrupt', encoding='utf-8')
        return result
    monkeypatch.setattr(backup, 'restore', corrupt)
    assert recovery.run_drill(hm.cfg.home, source)['reason'] == 'verification_failed'


def test_drill_detects_tampered_restored_index(hm, tmp_path, monkeypatch):
    import sqlite3
    hm.write_memory(type='fact', project='demo', title='Probe', body='unique lantern quasar', agent='codex')
    source = tmp_path / 'mirror'
    backup._mirror(hm.cfg.home, source)
    original = backup.restore
    def corrupt(cfg, path, **kwargs):
        result = original(cfg, path, **kwargs)
        with sqlite3.connect(str(cfg.db_path)) as db:
            db.execute("UPDATE docs SET content_hash = 'wrong'")
        return result
    monkeypatch.setattr(backup, 'restore', corrupt)
    assert recovery.run_drill(hm.cfg.home, source)['reason'] == 'verification_failed'


def test_drill_rejects_malformed_evidence(hm, tmp_path):
    _, path = recovery._evidence(hm.cfg.home)
    path.write_text(json.dumps({'last_attempt': {'ok': True, 'time': '2026-99-99T99:99:99+00:00',
        'files': 1, 'managed_ids': 2, 'samples': 3, 'source_fingerprint': 'a' * 64}, 'last_verified': None}))
    assert recovery.drill_status(hm.cfg.home)['error'] == 'evidence_unavailable'
    assert not recovery.run_drill(hm.cfg.home, tmp_path / 'missing')['ok']
    assert '2026-99-99' in path.read_text()


def test_drill_refuses_hardlinked_lock(hm, tmp_path):
    import os
    import pytest
    protected = tmp_path / 'protected'
    protected.write_bytes(b'not a lock')
    _, evidence = recovery._evidence(hm.cfg.home)
    lock = evidence.with_suffix('.lock.sqlite')
    try:
        os.link(protected, lock)
    except OSError:
        pytest.skip('hardlinks unavailable')
    assert not recovery.run_drill(hm.cfg.home, tmp_path / 'missing')['ok']
    assert protected.read_bytes() == b'not a lock'


def test_drill_rejects_corrupt_restored_chunks_and_fts(hm, tmp_path, monkeypatch):
    import sqlite3
    import pytest
    hm.write_memory(type='fact', project='demo', title='Probe', body='lantern quasar evidence', agent='codex')
    source = tmp_path / 'mirror'
    backup._mirror(hm.cfg.home, source)
    original = backup.restore
    for index, statement in enumerate(("UPDATE chunks SET text='unrelated corrupt data'", "DELETE FROM chunks_fts")):
        def corrupt(cfg, path, **kwargs):
            result = original(cfg, path, **kwargs)
            with sqlite3.connect(str(cfg.db_path)) as db:
                db.execute(statement)
            return result
        with monkeypatch.context() as patch:
            patch.setattr(backup, 'restore', corrupt)
            result = recovery.run_drill(tmp_path / ('new-home-' + str(index)), source)
            assert result['reason'] == 'verification_failed'


def test_drill_with_nondefault_chunk_configuration(hm, tmp_path):
    hm.write_memory(type='fact', project='demo', title='Probe', body=('lantern quasar evidence ' * 200), agent='codex')
    source = tmp_path / 'mirror'
    backup._mirror(hm.cfg.home, source)
    cfg = source / 'hivemind.toml'
    text = cfg.read_text(encoding='utf-8')
    text = text.replace('embedder = "hash"', 'embedder = "hash"\nchunk_chars = 320\nchunk_overlap = 40')
    cfg.write_text(text, encoding='utf-8')
    result = recovery.run_drill(hm.cfg.home, source)
    assert result['ok'], result


def test_interrupted_lock_publication_recovers(hm, tmp_path, monkeypatch):
    import os
    import pytest
    hm.write_memory(type='fact', project='demo', title='Probe', body='lantern quasar evidence', agent='codex')
    source = tmp_path / 'mirror'
    backup._mirror(hm.cfg.home, source)
    _, evidence = recovery._evidence(hm.cfg.home)
    lock = evidence.with_suffix('.lock.sqlite')
    original = os.rename
    def interrupted(src, dst):
        if Path(dst) == lock:
            raise OSError('simulated interruption before publication')
        return original(src, dst)
    with monkeypatch.context() as patch:
        patch.setattr(recovery.os, 'rename', interrupted)
        assert not recovery.run_drill(hm.cfg.home, source)['ok']
    assert not lock.exists()
    assert recovery.run_drill(hm.cfg.home, source)['ok']


def test_existing_empty_lock_is_not_clobbered(hm, tmp_path):
    _, evidence = recovery._evidence(hm.cfg.home)
    lock = evidence.with_suffix('.lock.sqlite')
    lock.touch()
    assert not recovery.run_drill(hm.cfg.home, tmp_path / 'missing')['ok']
    assert lock.is_file() and lock.stat().st_size == 0


def test_search_tries_another_candidate_when_first_misses(hm, tmp_path, monkeypatch):
    hm.write_memory(type='fact', project='demo', title='First probe', body='lantern quasar evidence', agent='codex')
    hm.write_memory(type='fact', project='demo', title='Second probe', body='octopus velvet followup', agent='codex')
    source = tmp_path / 'mirror'
    backup._mirror(hm.cfg.home, source)
    original = recovery.Hivemind.search
    calls = []
    def first_misses(self, *args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            return []
        return original(self, *args, **kwargs)
    monkeypatch.setattr(recovery.Hivemind, 'search', first_misses)
    assert recovery.run_drill(hm.cfg.home, source)['ok']
    assert len(calls) == 2


def test_search_common_body_in_large_store(tmp_path):
    source = tmp_path / 'mirror'
    source.mkdir()
    (source / 'hivemind.toml').write_text('', encoding='utf-8')
    notes = source / 'memory' / 'demo'
    notes.mkdir(parents=True)
    for i in range(81):
        (notes / f'{i:03}.md').write_text(
            f'---\nid: mem_{i:03}\nkind: memory\ntype: fact\nproject: demo\ntitle: unique{i:03}\nstatus: active\nversion: 1\n---\n\nshared common repeated recovery text\n', encoding='utf-8')
    result = recovery.run_drill(tmp_path / 'home', source)
    assert result['ok'], result
    assert result['managed_ids'] == 81
