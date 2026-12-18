from hivemind import backup
from hivemind.config import Config, load_config
from hivemind.core import Hivemind
from hivemind.pathio import io_path


def test_session_cursor_survives_backup_restore_and_clean_rebuild(hm, tmp_path):
    first = hm.write_memory(type='decision', title='First decision', body='First synthetic version', project='demo', agent='codex', dedupe=False)
    hm.write_memory(type='decision', title='Second decision', body='Second synthetic version', project='demo', agent='codex', dedupe=False)
    page = hm.session_since('demo', 'codex', limit=1)
    assert page['unread'] == 2 and page['omitted'] == 1
    seen_id = page['events'][0]['id']
    next_page = hm.session_since('demo', 'codex', limit=1, after=page['next_after'])
    unseen_id = next_page['events'][0]['id']
    assert hm.session_acknowledge('demo', 'codex', page['receipt'])['acknowledged'] == 1
    snapshot = tmp_path / 'snapshot.zip'
    backup.make_snapshot(hm.cfg, snapshot)
    restored_home = tmp_path / 'restored'
    result = backup.restore(Config(home=restored_home), snapshot)
    assert not result['reindex']['errors']
    restored = Hivemind(load_config(restored_home))
    try:
        remaining = restored.session_since('demo', 'codex', limit=10)
        assert remaining['unread'] == 1
        assert [e['id'] for e in remaining['events']] == [unseen_id]
        assert seen_id not in [e['id'] for e in remaining['events']]
        assert restored.verify_clean()['ok']
        restored.index.db.close()
        for suffix in ('', '-wal', '-shm'):
            path = io_path(restored_home / 'index' / ('hivemind.db' + suffix))
            if path.exists():
                path.unlink()
        rebuilt = Hivemind(load_config(restored_home))
        try:
            after = rebuilt.session_since('demo', 'codex', limit=10)
            assert after['unread'] == 1
            assert [e['id'] for e in after['events']] == [unseen_id]
            assert rebuilt.verify_clean()['ok']
            assert rebuilt.session_acknowledge('demo', 'codex', after['receipt'])['acknowledged'] == 1
            assert rebuilt.session_since('demo', 'codex')['unread'] == 0
        finally:
            rebuilt.index.db.close()
    finally:
        try:
            restored.index.db.close()
        except Exception:
            pass
