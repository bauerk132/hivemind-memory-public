import json
import sqlite3
from pathlib import Path

from hivemind.health import health_report, health_lines
from hivemind.pathio import io_path


def put(path, value):
    p = io_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(value), encoding='utf-8')


def test_absent_invalid_and_no_mutation(tmp_path):
    home = tmp_path / 'not-created'
    before = health_report(home)
    assert before['config']['status'] == 'absent'
    assert before['index']['status'] == 'absent'
    assert before['delivery']['email_ledger'] == 'absent'
    assert not home.exists()
    home.mkdir()
    (home / 'hivemind.toml').write_text('[bad', encoding='utf-8')
    put(home / 'log' / 'delivery.json', {'bad': {'status': 'secret-raw-error'}})
    report = health_report(home)
    assert report['config']['status'] == 'invalid'
    assert report['delivery']['email_ledger'] == 'invalid'
    assert 'secret-raw-error' not in json.dumps(report)
    assert health_lines(report)


def test_index_readonly_and_deep_home(tmp_path):
    home = tmp_path
    for i in range(8):
        home /= 'deep_directory_component_%02d' % i
    path = io_path(home / 'index' / 'hivemind.db')
    path.parent.mkdir(parents=True)
    doc = io_path(home / 'test.md')
    doc.write_text('hello', encoding='utf-8')
    import hashlib
    with sqlite3.connect(str(path)) as db:
        db.executescript("""CREATE TABLE meta(key TEXT,value TEXT); CREATE TABLE docs(id TEXT,kind TEXT,status TEXT,claimed_by TEXT,path TEXT,content_hash TEXT,title TEXT,tags TEXT);
          CREATE TABLE chunks(id INTEGER,doc_id TEXT,ctx TEXT,text TEXT,embedding BLOB);
          CREATE TABLE chunks_fts(rowid INTEGER,title TEXT,body TEXT,tags TEXT);""")
        db.executemany('INSERT INTO meta VALUES (?,?)', [('embedder','hash-v1-256'), ('index_pending','do not display'), ('health_embedder_fallback','policy'), ('health_sync_at','2026-12-15T10:00:00+00:00'), ('health_sync_error_count','2')])
        db.execute('INSERT INTO docs VALUES (?,?,?,?,?,?,?,?)', ('hof_123','handoff','working','codex',str(doc),hashlib.sha256(b'hello').hexdigest(),'title',''))
        db.execute("INSERT INTO chunks VALUES (1,'hof_123','','hello',x'00000000')")
        db.execute("INSERT INTO chunks_fts VALUES (1,'title',char(10)||'hello','')")
    baseline = path.read_bytes()
    report = health_report(home)
    assert report['index']['status'] == 'ok'
    assert report['index']['sync']['index_pending'] is True
    assert report['index']['sync']['last_completed'] == '2026-12-15T10:00:00+00:00'
    assert report['index']['fallback'] == 'policy'
    assert report['index']['handoffs'] == [{'id':'hof_123','status':'working','owner':'codex'}]
    assert report['index']['integrity']['status'] == 'unavailable'
    assert path.read_bytes() == baseline
    doc.write_text('modified', encoding='utf-8')
    assert health_report(home)['index']['integrity']['status'] == 'unavailable'
    io_path(Path(str(path) + '-wal')).write_bytes(b'nonempty')
    assert health_report(home)['index']['status'] == 'invalid_or_unavailable'


def test_delivery_destinations_and_raw_content_excluded(tmp_path):
    home = tmp_path / 'home'
    put(home / 'log' / 'nightly-state.json', {'email_cursors': {'person@example.test':'2026-12-13'}, 'email_pending_days': {'person@example.test':['2026-12-14']}, 'notion_cursors': {'abc':'2026-12-12'}})
    put(home / 'log' / 'delivery.json', {'x': {'destination':'person@example.test','day':'2026-12-14','status':'pending','message_id':'secret-token'}})
    put(home / 'log' / 'notion-export.json', {'deliveries': {'abc|row': {'pending': {'operation':'generation', 'body':'secret-body'}}}})
    put(home / 'log' / 'nightly' / '2026-12-14.json', {'destinations': {'backups':[{'kind':'local', 'ok':False, 'error':'secret-error'}]}})
    report = health_report(home)
    email = next(iter(report['delivery']['email'].values()))
    assert email['cursor'] == '2026-12-13' and email['pending_days'] == ['2026-12-14']
    assert email['ledger']['pending'] == 1
    assert next(iter(report['delivery']['notion'].values()))['ledger']['pending'] == 1
    assert report['backups']['targets'] == [{'kind':'local','id':None,'ok':False}]
    assert 'secret-' not in json.dumps(report)


def test_active_wal_snapshot_includes_committed_metadata(tmp_path):
    home = tmp_path / 'wal-home'
    path = io_path(home / 'index' / 'hivemind.db')
    path.parent.mkdir(parents=True)
    from hivemind.health import readonly_index_snapshot
    with sqlite3.connect(str(path)) as writer:
        writer.execute('PRAGMA journal_mode=WAL')
        writer.execute('CREATE TABLE meta(key TEXT, value TEXT)')
        writer.execute("INSERT INTO meta VALUES ('proof','uncheckpointed')")
        writer.commit()
        assert Path(str(path) + '-wal').exists()
        with readonly_index_snapshot(home) as snapshot:
            assert snapshot.execute("SELECT value FROM meta WHERE key='proof'").fetchone()[0] == 'uncheckpointed'


def test_shared_integrity_verifier(home, hm):
    report = health_report(home)
    assert report['index']['status'] == 'ok'
    assert report['index']['integrity']['status'] == 'ok'
    assert report['index']['integrity']['bad_vectors'] is False
    journal = io_path(home / 'index' / '.write-journal')
    journal.mkdir(exist_ok=True)
    (journal / 'pending.json').write_text('{}', encoding='utf-8')
    assert health_report(home)['index']['integrity']['status'] == 'unavailable'


def test_configured_email_groups_and_invalid_state(tmp_path):
    home = tmp_path / 'group'
    home.mkdir()
    (home / 'hivemind.toml').write_text('[email]\nto = "two@example.test, one@example.test"\n', encoding='utf-8')
    put(home / 'log' / 'nightly-state.json', {'email_cursors': {'one@example.test,two@example.test':'2026-12-14'}})
    put(home / 'log' / 'delivery.json', {'x': {'destination':'one@example.test', 'day':'2026-12-14', 'status':'sent'}})
    report = health_report(home)
    configured = set(report['config']['destinations']['email'])
    assert set(report['delivery']['email']) <= configured
    assert len(configured) == 3
    assert all('(configured)' in line for line in health_lines(report) if line.startswith('  email '))
    put(home / 'log' / 'nightly-state.json', {'email_pending_days': {'x': 'invalid'}})
    assert health_report(home)['delivery']['nightly_state'] == 'invalid'


def test_notion_completion_prioritization_and_backup_target_ids(tmp_path):
    home = tmp_path / 'destinations'
    records = {}
    for i in range(1, 14):
        records[f'abc|2026-12-{i:02d}|report'] = {'page_id': 'a' * 32, 'completed_digest': 'b' * 64}
    records['abc|2026-12-01|report']['pending'] = {'operation': 'generation', 'digest': 'c' * 64}
    records['abc|2026-12-02|report']['completed_digest'] = 'invalid'
    put(home / 'log' / 'notion-export.json', {'deliveries': records})
    put(home / 'log' / 'nightly' / '2026-12-14.json', {'destinations': {'backups': [
        {'kind': 'folder', 'path': str(tmp_path / 'first' / 'Hivemind Backups' / 'host'), 'ok': True},
        {'kind': 'folder', 'path': str(tmp_path / 'second' / 'Hivemind Backups' / 'host'), 'ok': False}]}})
    report = health_report(home)
    row = next(iter(report['delivery']['notion'].values()))
    assert row['ledger'] == {'pending': 1, 'unknown': 1, 'completed': 11}
    assert {'day': '2026-12-01', 'status': 'pending'} in row['ledger_days']
    lines = health_lines(report)
    assert '    2026-12-01: pending' in lines
    assert '    2026-12-13: completed' in lines
    assert len({target['id'] for target in report['backups']['targets']}) == 2
    report['restore_drill'] = {'last_attempt': None, 'last_verified': None, 'error': 'evidence_unavailable'}
    assert 'Restore drill evidence: unavailable or invalid' in health_lines(report)


def test_effective_configuration_and_invalid_metadata(home, monkeypatch):
    monkeypatch.setenv('HIVEMIND_EMBEDDER', 'openai')
    monkeypatch.setenv('HIVEMIND_EMBED_MODEL', 'synthetic-model')
    monkeypatch.setenv('HIVEMIND_LLM', 'true')
    cfg = health_report(home)['config']
    assert cfg['status'] == 'ok'
    assert cfg['embedding'] == {'provider': 'openai', 'model': 'synthetic-model', 'model_status': 'configured'}
    assert cfg['llm']['enabled'] is True
    monkeypatch.setenv('HIVEMIND_EMBEDDER', 'unknown-provider')
    assert health_report(home)['config']['status'] == 'unsupported'
    monkeypatch.setenv('HIVEMIND_EMBED_MODEL', 'https://example.test/private')
    assert 'example.test' not in json.dumps(health_report(home))
    assert health_report(home)['config']['embedding']['model_status'] == 'withheld'
    monkeypatch.delenv('HIVEMIND_EMBEDDER')
    (home / 'hivemind.toml').write_text('[llm]\nenabled="false"\n', encoding='utf-8')
    assert health_report(home)['config']['status'] == 'invalid'
    put(home / 'log' / 'notion-export.json', {'deliveries': {'abc|not-a-date|report': {'page_id':'a'*32, 'completed_digest':'b'*64}}})
    assert health_report(home)['delivery']['notion_ledger'] == 'invalid'


def test_notion_destination_aliases(tmp_path):
    home = tmp_path / 'notion-alias'
    home.mkdir()
    (home / 'hivemind.toml').write_text('[notion]\nhandoff_log="collection://a-b-c"\n', encoding='utf-8')
    put(home / 'log' / 'nightly-state.json', {'notion_cursors': {'a-b-c':'2026-12-12'}})
    put(home / 'log' / 'notion-export.json', {'deliveries': {'abc|2026-12-12|report': {'page_id':'a'*32, 'completed_digest':'b'*64}}})
    report = health_report(home)
    assert len(report['delivery']['notion']) == 1
    dest, row = next(iter(report['delivery']['notion'].items()))
    assert dest in report['config']['destinations']['notion']
    assert row['cursor'] == '2026-12-12' and row['ledger']['completed'] == 1


def test_malformed_config_sources_and_sync_evidence(home, hm):
    config = home / 'hivemind.toml'
    original = config.read_text(encoding='utf-8')
    for bad in (original + '\n[[sources]]\nname="missing fields"\n', 'sources = [1]\n', original + '\n[backup]\nenabled="false"\n'):
        config.write_text(bad, encoding='utf-8')
        assert health_report(home)['config']['status'] == 'invalid'
    config.write_text(original, encoding='utf-8')
    hm.index.set_meta('health_sync_at', 'not-a-time')
    hm.index.set_meta('health_sync_error_count', 'invalid')
    assert health_report(home)['index']['sync']['evidence'] == 'invalid'
