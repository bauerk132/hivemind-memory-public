import json
import os
import subprocess
import sys
from pathlib import Path

import hivemind
from hivemind import backup
from hivemind.core import verify_index_readonly


def run(home, *args):
    env = {**os.environ, 'PYTHONPATH': str(Path(hivemind.__file__).resolve().parent.parent), 'HIVEMIND_HOME': str(home), 'HIVEMIND_EMBEDDER': 'hash', 'HIVEMIND_NO_KEYCHAIN': '1'}
    return subprocess.run([sys.executable, '-m', 'hivemind', 'doctor', *map(str, args)],
                          env=env, capture_output=True, text=True, timeout=90)


def test_doctor_drill_cli_success_and_failure_do_not_initialize_home(hm, tmp_path):
    hm.write_memory(type='fact', title='Synthetic recovery evidence', body='Distinctive synthetic recovery words', project='sample-project', agent='codex')
    archive = tmp_path / 'synthetic.zip'
    backup.make_snapshot(hm.cfg, archive)
    target = tmp_path / 'untouched'
    good = run(target, '--restore-drill', archive, '--json')
    assert good.returncode == 0, good.stderr + good.stdout
    assert json.loads(good.stdout)['ok']
    assert not target.exists()
    bad = run(target, '--restore-drill', tmp_path / 'missing.zip', '--json')
    assert bad.returncode != 0
    assert not json.loads(bad.stdout)['ok']
    assert not target.exists()
    status = json.loads(run(target, '--json').stdout)['restore_drill']
    assert status['last_attempt']['ok'] is False
    assert status['last_verified']['ok'] is True


def test_drill_verifies_snapshot_with_token_backend_marker(hm, tmp_path):
    hm.write_memory(type='fact', title='Synthetic marked snapshot', body='Distinctive rehearsal data', project='sample-project', agent='codex')
    (hm.cfg.home / 'http-token-source').write_text('file\n', encoding='ascii')
    (hm.cfg.home / 'remote-token-source').write_text('keychain\n', encoding='ascii')
    archive = tmp_path / 'marked.zip'
    backup.make_snapshot(hm.cfg, archive)
    result = run(tmp_path / 'untouched', '--restore-drill', archive, '--json')
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)['ok']


def test_doctor_json_and_default_leave_pending_journal_untouched(hm, home):
    hm.index.db.close()
    journal = home / 'index' / '.write-journal'
    journal.mkdir(parents=True, exist_ok=True)
    pending = journal / 'synthetic.json'
    pending.write_text('{"pending":true}', encoding='utf-8')
    before = pending.read_bytes()
    for args in [('--json',), ()]:
        result = run(home, *args)
        if args:
            assert isinstance(json.loads(result.stdout), dict)
        else:
            assert 'sqlite fts5' in result.stdout and 'index matches files' in result.stdout
            assert result.returncode != 0
        assert pending.read_bytes() == before


def test_readonly_verifier_detects_file_change_without_sync(hm, home):
    hm.write_memory(type='fact', title='Synthetic index evidence', body='Original words', project='sample-project', agent='codex')
    path = Path(hm.index.db.execute('SELECT path FROM docs LIMIT 1').fetchone()[0])
    hm.index.db.close()
    assert verify_index_readonly(home)['ok']
    path.write_text(path.read_text(encoding='utf-8') + '\nchanged outside index\n', encoding='utf-8')
    result = verify_index_readonly(home)
    assert not result['ok'] and result['changed']


def test_readonly_verifier_observes_open_wal(hm, home):
    hm.write_memory(type='fact', title='WAL evidence', body='Synthetic active WAL words', project='sample-project', agent='codex')
    wal = Path(str(hm.cfg.db_path) + '-wal')
    assert wal.is_file() and wal.stat().st_size > 0
    before = wal.read_bytes()
    result = verify_index_readonly(home)
    assert result['ok'] and result['indexed'] >= 1
    assert wal.read_bytes() == before


def test_doctor_does_not_hide_last_sync_error(hm, home):
    bad = hm.cfg.memory_dir / 'synthetic-invalid.md'
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_bytes(b'\xff')
    result = hm.sync(force=True)
    assert result['errors']
    assert hm.index.get_meta('health_sync_error_count') == str(len(result['errors']))
    before = bad.read_bytes()
    assert run(home, '--json').returncode != 0
    assert run(home).returncode != 0
    assert hm.index.get_meta('health_sync_error_count') == str(len(result['errors']))
    assert bad.read_bytes() == before
    bad.unlink()
    assert not hm.sync(force=True)['errors']
    report = run(home, '--json')
    assert report.returncode == 0, report.stdout + report.stderr
    assert json.loads(report.stdout)['index']['sync']['error_count'] == 0


def test_readonly_verifier_detects_uniform_wrong_hash_dimensions(hm, home):
    hm.write_memory(type='fact', title='Vector evidence', body='Vector words', project='sample-project', agent='codex')
    with hm.index.transaction():
        hm.index.db.execute("UPDATE chunks SET embedding=?", (bytes(8),))
    assert verify_index_readonly(home)['bad_vectors']


def test_config_drift_detected_with_active_wal_and_relative_home(hm, home, monkeypatch):
    hm.write_memory(type='fact', title='Configuration probe', body='Short synthetic content', project='sample-project', agent='codex')
    config = home / 'hivemind.toml'
    original = config.read_text(encoding='utf-8')
    monkeypatch.chdir(home.parent)
    assert verify_index_readonly(Path(home.name))['ok']
    config.write_text(original.replace('embedder = "hash"', 'embedder = "openai"'), encoding='utf-8')
    drift = verify_index_readonly(Path(home.name))
    assert drift['bad_embedder'] and drift['bad_index_settings'] and not drift['ok']
    from hivemind.health import health_report
    report = health_report(Path(home.name))
    assert report['index']['integrity']['status'] == 'degraded'
    # Exercise global settings even when the short document's single chunk stays unchanged.
    config.write_text(original.replace('sync_interval = 0', 'sync_interval = 0\nchunk_chars = 1001'), encoding='utf-8')
    drift = verify_index_readonly(Path(home.name))
    assert drift['bad_index_settings'] and not drift['ok']
    assert run(home, '--json').returncode != 0


def test_policy_fallback_index_is_not_config_drift(hm, home):
    config = home / 'hivemind.toml'
    original = config.read_text(encoding='utf-8')
    config.write_text(original.replace('embedder = "hash"', 'embedder = "openai"').replace(
        '[projects.demo]', '[projects.demo]\nexternal_models = false'), encoding='utf-8')
    from hivemind.config import load_config
    from hivemind.core import Hivemind
    hm.index.db.close()
    offline = Hivemind(load_config(home))
    try:
        result = verify_index_readonly(home)
        assert result['ok'] and not result['bad_embedder'] and not result['bad_index_settings']
    finally:
        offline.index.db.close()


def test_doctor_does_not_disclose_invalid_provider(home):
    secret = 'https://example.invalid/token-private-value'
    config = home / 'hivemind.toml'
    config.write_text(config.read_text(encoding='utf-8').replace('embedder = "hash"', f'embedder = "{secret}"'), encoding='utf-8')
    env = {**os.environ, 'PYTHONPATH': str(Path(hivemind.__file__).resolve().parent.parent),
           'HIVEMIND_HOME': str(home), 'HIVEMIND_NO_KEYCHAIN': '1'}
    env.pop('HIVEMIND_EMBEDDER', None)
    for extra in [[], ['--json']]:
        result = subprocess.run([sys.executable, '-m', 'hivemind', 'doctor', *extra], env=env,
                                capture_output=True, text=True, timeout=60)
        assert result.returncode != 0 and secret not in result.stdout + result.stderr


def test_relative_home_created_and_inspected_relatively(tmp_path, monkeypatch):
    from hivemind.config import load_config
    from hivemind.core import Hivemind
    monkeypatch.chdir(tmp_path)
    home = Path('relative-home')
    home.mkdir()
    (home / 'hivemind.toml').write_text('[retrieval]\nembedder = "hash"\n', encoding='utf-8')
    hm = Hivemind(load_config(home))
    try:
        hm.write_memory(type='fact', title='Relative', body='Synthetic relative store', project='demo', agent='codex')
        assert verify_index_readonly(home)['ok']
        assert verify_index_readonly(home.absolute())['ok']
    finally:
        hm.index.db.close()


def test_per_document_settings_drift_is_detected(hm, home):
    hm.write_memory(type='fact', title='Settings probe', body='Small note', project='sample-project', agent='codex')
    with hm.index.transaction():
        hm.index.db.execute("UPDATE doc_index_settings SET settings='stale'")
    result = verify_index_readonly(home)
    assert not result['ok'] and result['bad_index_settings'] >= 1
    assert run(home, '--json').returncode != 0
