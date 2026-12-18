import json
import hashlib
import sqlite3
from pathlib import Path

import pytest

from hivemind.cli import main
from hivemind.errors import ConflictError
from hivemind.key_audit import activate_constraint, scan_keys
from hivemind.store import read_doc, write_doc


def test_handoff_key_retry_and_mismatch_after_completion(hm):
    args = dict(project='demo', title='Review', from_agent='codex', to_agent='claude',
                next_step='Check', idempotency_key='private-key')
    first = hm.create_handoff(**args)
    hm.transition_handoff(first['id'], status='working', agent='claude-primary')
    hm.transition_handoff(first['id'], status='completed', agent='claude-primary', note='Finished')
    retry = hm.create_handoff(**args)
    assert retry['id'] == first['id'] and retry['handoff_status'] == 'completed'
    with pytest.raises(ConflictError):
        hm.create_handoff(**{**args, 'next_step': 'Different'})
    assert hm.create_handoff(**{**args, 'project': 'sample-project'})['id'] != first['id']


def test_source_upsert_and_reactivation_conflict(hm):
    args = dict(type='episode', project='demo', agent='codex', source_key='shared', title='First')
    first = hm.write_memory(**args)
    updated = hm.write_memory(**{**args, 'title': 'Second'})
    assert updated['id'] == first['id']
    hm.update_memory(first['id'], expected_version=updated['version'], agent='codex', status='archived')
    second = hm.write_memory(**{**args, 'title': 'Third'})
    assert second['id'] != first['id']
    with pytest.raises(ConflictError):
        hm.update_memory(first['id'], expected_version=updated['version'] + 1, agent='codex', status='active')


def test_audit_includes_unindexed_and_never_prints_keys(hm, home, capsys):
    first = hm.write_memory(type='episode', project='demo', agent='codex', source_key='SECRET-KEY', title='One')
    doc = read_doc(Path(first['path']))
    doc.meta['id'] = 'mem_unindexed'
    doc.path = doc.path.with_name('mem_unindexed.md')
    write_doc(doc)
    before = {p: p.read_bytes() for p in home.rglob('*') if p.is_file()}
    with pytest.raises(SystemExit):
        main(['--home', str(home), 'key-audit'])
    result = capsys.readouterr().out
    assert 'SECRET-KEY' not in result
    assert len(json.loads(result)['collisions']) == 1
    assert before == {p: p.read_bytes() for p in home.rglob('*') if p.is_file()}
    with pytest.raises(ConflictError):
        activate_constraint(hm.cfg)


def test_activation_requires_fresh_index_and_enforces_constraint(hm):
    first = hm.write_memory(type='episode', project='demo', agent='codex', source_key='k', title='One')
    path = Path(first['path'])
    path.write_text(path.read_text(encoding='utf8') + '\nmanual edit', encoding='utf8')
    with pytest.raises(ConflictError):
        activate_constraint(hm.cfg)
    hm.sync()
    activate_constraint(hm.cfg)
    with pytest.raises(sqlite3.IntegrityError):
        hm.index.db.execute("INSERT INTO docs (id, kind, project, status, source_key) VALUES ('other', 'memory', 'demo', 'active', 'k')")
    assert hm.write_memory(type='episode', project='demo', agent='codex', source_key='k', title='Updated')['id'] == first['id']


def test_legacy_completed_handoff_retry(hm):
    args = dict(project='demo', title='Review', from_agent='codex', next_step='Check', idempotency_key='old')
    first = hm.create_handoff(**args)
    hm.transition_handoff(first['id'], status='working', agent='claude-primary')
    hm.transition_handoff(first['id'], status='completed', agent='claude-primary', note='Done')
    path = Path(first['path'])
    doc = read_doc(path)
    doc.meta.pop('creation_fingerprint')
    write_doc(doc)
    hm.index.update_fields(first['id'], content_hash=hashlib.sha256(path.read_bytes()).hexdigest(),
                           meta_json=json.dumps(doc.meta))
    assert hm.create_handoff(**args)['id'] == first['id']


def test_same_key_race_with_different_payload_conflicts(hm, make_hm, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    clients = [hm, make_hm()]
    gate = Barrier(2, timeout=10)
    for client in clients:
        original = client._chunks
        def gated(*args, original=original):
            chunks = original(*args)
            gate.wait()
            return chunks
        monkeypatch.setattr(client, '_chunks', gated)
    def submit(pair):
        client, content = pair
        try:
            return client.create_handoff(project='demo', title='Review', next_step=content,
                                         from_agent='codex', idempotency_key='race')
        except ConflictError:
            return 'conflict'
    with ThreadPoolExecutor(2) as pool:
        result = list(pool.map(submit, zip(clients, ('one', 'two'))))
    assert result.count('conflict') == 1
    assert len(hm.index.docs("kind='handoff'")) == 1


def test_failed_index_write_restores_keyed_file_and_retry(hm, monkeypatch):
    original = hm.index.upsert
    def fail(*args, **kwargs):
        raise RuntimeError('simulated index failure')
    monkeypatch.setattr(hm.index, 'upsert', fail)
    args = dict(project='demo', title='Retry', next_step='Check', from_agent='codex', idempotency_key='rollback')
    with pytest.raises(RuntimeError):
        hm.create_handoff(**args)
    assert not list(hm.cfg.handoff_dir.rglob('*.md'))
    monkeypatch.setattr(hm.index, 'upsert', original)
    assert hm.create_handoff(**args)['status'] == 'submitted'
    assert hm.create_handoff(**args)['status'] == 'duplicate'


def test_activation_rejects_read_only_bad_index_and_pending_journal(hm):
    hm.cfg.read_only = True
    with pytest.raises(ConflictError):
        activate_constraint(hm.cfg)
    hm.cfg.read_only = False
    journal = hm.cfg.db_path.parent / '.write-journal'
    journal.mkdir(exist_ok=True)
    (journal / 'pending.json').write_text('{}', encoding='utf-8')
    with pytest.raises(ConflictError):
        activate_constraint(hm.cfg)
    (journal / 'pending.json').unlink()
    hm.index.db.execute('CREATE INDEX docs_scoped_active_key ON docs(source_key)')
    with pytest.raises(ConflictError):
        activate_constraint(hm.cfg)


def test_ambiguous_legacy_key_conflicts(hm):
    first = hm.write_memory(type='episode', project='demo', agent='codex', source_key='k', title='First')
    row = dict(hm.index.doc(first['id']))
    row.update(id='mem_second', path=row['path'] + '-different')
    cols = ','.join(row)
    hm.index.db.execute(f"INSERT INTO docs ({cols}) VALUES ({','.join('?' for _ in row)})", tuple(row.values()))
    with pytest.raises(ConflictError):
        hm.write_memory(type='episode', project='demo', agent='codex', source_key='k', title='First')


def test_distinct_explicit_keys_keep_identity_for_identical_content(hm):
    base = dict(type='episode', project='demo', agent='codex', title='Same', body='Same content')
    first = hm.write_memory(**base, source_key='key-one')
    second = hm.write_memory(**base, source_key='key-two')
    assert first['id'] != second['id']
    assert hm.write_memory(**base, source_key='key-one')['id'] == first['id']
    assert hm.write_memory(**base, source_key='key-two')['id'] == second['id']
    assert hm.write_memory(**base)['status'] == 'duplicate'


def test_malformed_yaml_does_not_expose_its_key(hm, home, capsys):
    path = hm.cfg.memory_dir / 'demo' / 'episode' / 'broken.md'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('---\nsource_key: SECRET-MALFORMED\ninvalid: [\n---\n', encoding='utf-8')
    before = path.read_bytes()
    with pytest.raises(SystemExit):
        main(['--home', str(home), 'key-audit'])
    output = capsys.readouterr().out
    assert 'SECRET-MALFORMED' not in output
    assert json.loads(output)['errors']
    assert path.read_bytes() == before


def test_audit_reports_linked_directory_without_traversal(hm, monkeypatch):
    from hivemind import key_audit
    linked = hm.cfg.memory_dir / 'linked'
    linked.mkdir()
    (linked / 'child.md').write_text('not visited', encoding='utf-8')
    original = key_audit._is_link
    monkeypatch.setattr(key_audit, '_is_link', lambda path: path == linked or original(path))
    records, report = scan_keys(hm.cfg)
    assert not records
    assert any(item['path'] == str(linked) and 'linked' in item['error'] for item in report['errors'])
