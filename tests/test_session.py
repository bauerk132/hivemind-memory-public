import pytest
from hivemind import session
from hivemind.errors import HivemindError


def test_ack_and_replay(hm):
    hm.write_memory(type='decision', title='Start', body='first choice', project='demo', agent='codex')
    page = session.since(hm, 'demo', 'codex')
    assert len(page['events']) == 1 and page['receipt']
    assert session.since(hm, 'demo', 'codex')['events'] == page['events']
    assert session.acknowledge(hm, 'demo', 'codex', page['receipt'])['acknowledged'] == 1
    assert session.since(hm, 'demo', 'codex')['events'] == []
    with pytest.raises(HivemindError): session.acknowledge(hm, 'demo', 'codex', page['receipt'])


def test_stale_and_scope(hm):
    one = hm.write_memory(type='decision', title='One', body='first', project='demo', agent='codex')
    page = session.since(hm, 'demo', 'codex', limit=1)
    hm.update_memory(one['id'], expected_version=1, body='changed', agent='codex')
    with pytest.raises(HivemindError): session.acknowledge(hm, 'demo', 'other', page['receipt'])
    with pytest.raises(HivemindError): session.acknowledge(hm, 'demo', 'codex', page['receipt'])
    fresh = session.since(hm, 'demo', 'codex', limit=1)
    assert session.acknowledge(hm, 'demo', 'codex', fresh['receipt'])['acknowledged'] == 1
    assert len(session.since(hm, 'demo', 'codex')['events']) == 1


def test_pagination_cannot_ack_later_page(hm):
    for i in range(3): hm.write_memory(type='decision', title=f'Choice {i}', body=f'body {i}', project='demo', agent='codex')
    first = session.since(hm, 'demo', 'codex', limit=1)
    later = session.since(hm, 'demo', 'codex', limit=1, after=first['next_after'])
    assert later['receipt'] is None and later['omitted'] == 1
    session.acknowledge(hm, 'demo', 'codex', first['receipt'])
    assert session.since(hm, 'demo', 'codex')['unread'] == 2


def test_two_concurrent_acknowledgments(hm, make_hm):
    from concurrent.futures import ThreadPoolExecutor
    hm.write_memory(type='decision', title='Choice', body='body', project='demo', agent='codex')
    hm.write_memory(type='decision', title='Next', body='second', project='demo', agent='codex')
    receipt = session.since(hm, 'demo', 'codex', limit=1)['receipt']
    import threading
    barrier = threading.Barrier(2)
    def ack():
        other = make_hm()
        try:
            barrier.wait(timeout=10)
            try: return session.acknowledge(other, 'demo', 'codex', receipt)['acknowledged']
            except HivemindError as exc:
                assert 'stale receipt' in str(exc)
                return 0
        finally: other.index.db.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: ack(), range(2))) == [0, 1]
    assert session.since(hm, 'demo', 'codex')['unread'] == 1


def test_read_only_ack_rejected(hm):
    hm.write_memory(type='decision', title='Choice', body='body', project='demo', agent='codex')
    receipt = session.since(hm, 'demo', 'codex')['receipt']
    hm.cfg.read_only = True
    with pytest.raises(HivemindError): session.acknowledge(hm, 'demo', 'codex', receipt)


def test_late_event_invalidates_stale_page(hm, monkeypatch):
    import hivemind.core as core
    hm.write_memory(type='decision', title='Choice', body='body', project='demo', agent='codex')
    old = session.since(hm, 'demo', 'codex', limit=1)
    monkeypatch.setattr(core, 'now_iso', lambda: '2000-01-01T00:00:00Z')
    hm.write_memory(type='decision', title='Late', body='older event', project='demo', agent='codex')
    with pytest.raises(HivemindError): session.acknowledge(hm, 'demo', 'codex', old['receipt'])
    assert session.since(hm, 'demo', 'codex')['unread'] == 2


def test_offline_session_does_not_sync(hm, monkeypatch):
    hm.write_memory(type='decision', title='Choice', body='body', project='demo', agent='codex')
    def fail(*args, **kwargs): raise AssertionError('sync attempted')
    monkeypatch.setattr(hm, 'sync', fail)
    page = session.since(hm, 'demo', 'codex')
    session.acknowledge(hm, 'demo', 'codex', page['receipt'])
    assert page['warning'] and page['fallback'] in ('none', 'policy', 'unavailable')


def test_recipient_filter_precedes_limit_and_priority(hm):
    for i in range(5): hm.create_handoff(title=f'Other {i}', project='demo', from_agent='codex', to_agent='opencode', next_step='do work')
    mine = hm.create_handoff(title='Mine', project='demo', from_agent='codex', to_agent='codex', next_step='do work', priority='P1')
    page = session.since(hm, 'demo', 'codex', limit=1)
    assert page['next_claimable']['id'] == mine['id']
    assert page['unread'] == 1


def test_legacy_gap_visible(hm):
    item = hm.write_memory(type='decision', title='Choice', body='body', project='demo', agent='codex')
    with hm.index.transaction():
        import json
        row = hm.index.doc(item['id'])
        meta = json.loads(row['meta_json'])
        meta.pop('session_events')
        hm.index.db.execute('UPDATE docs SET meta_json = ? WHERE id = ?', (json.dumps(meta), item['id']))
    assert session.since(hm, 'demo', 'codex')['legacy_unknown'] == 1


def test_decision_versions_and_current_summary(hm):
    item = hm.write_memory(type='decision', title='Same title', body='first choice', project='demo', agent='codex')
    hm.update_memory(item['id'], expected_version=1, body='second choice', reason='new evidence', agent='codex')
    hm.update_memory(item['id'], expected_version=2, body='third choice', reason='final evidence', agent='codex')
    first = session.since(hm, 'demo', 'codex', limit=1)
    assert first['events'][0]['current_summary'] == 'third choice'
    events = session.since(hm, 'demo', 'codex')['events']
    assert [e['version'] for e in events] == [1, 2, 3]
    assert [e['by'] for e in events] == ['codex'] * 3
    assert [e['reason'] for e in events[1:]] == ['new evidence', 'final evidence']


def test_any_family_and_blocked_omission(hm):
    for target in ('any', 'claude'):
        item = hm.create_handoff(title='Waiting', project='demo', from_agent='codex', to_agent=target, next_step='follow up')
        hm.transition_handoff(item['id'], status='working', agent='claude-secondary', expected_version=1)
        hm.transition_handoff(item['id'], status='input-required', agent='claude-secondary', expected_version=2, note='waiting for input')
    page = session.since(hm, 'demo', 'claude-secondary', limit=1)
    assert len(page['blocked']) == 1 and page['blocked_omitted'] == 1


def test_restore_divergent_same_excerpt_rejects_old_receipt(tmp_path, monkeypatch):
    import hivemind.core as core
    from hivemind import backup
    from hivemind.config import Config
    monkeypatch.setattr(core, 'now_iso', lambda: '2026-01-01T00:00:00Z')
    cfg = Config(home=tmp_path / 'live', default_agent='codex')
    hm = core.Hivemind(cfg)
    record = hm.write_memory(type='decision', title='Choice', body='initial', project='demo', agent='codex')
    snapshot = tmp_path / 'snapshot.zip'
    backup.make_snapshot(cfg, snapshot)
    prefix = 'shared ' * 60
    hm.update_memory(record['id'], expected_version=1, body=prefix + 'A', reason='same', agent='codex')
    receipt = session.since(hm, 'demo', 'codex')['receipt']
    hm.index.db.close()
    backup.restore(cfg, snapshot, force=True)
    hm = core.Hivemind(cfg)
    hm.update_memory(record['id'], expected_version=1, body=prefix + 'B', reason='same', agent='codex')
    with pytest.raises(HivemindError, match='stale receipt'):
        session.acknowledge(hm, 'demo', 'codex', receipt)
    assert session.since(hm, 'demo', 'codex')['unread'] == 2


def test_invalid_event_versions_rejected_and_partial_legacy():
    from hivemind.changes import session_events
    def event(version):
        return {'id': f'mem_x:{version}', 'version': version, 'at': '2026-01-01', 'by': 'codex', 'action': 'updated'}
    with pytest.raises(ValueError): session_events({'version': 2, 'session_events': [event(1), event(99)]}, 'mem_x')
    with pytest.raises(ValueError): session_events({'version': 2, 'session_events': [event(1), event(1)]}, 'mem_x')
    assert session_events({'version': 3, 'session_events': [event(2), event(3)]}, 'mem_x') is not None


def test_partial_event_history_reports_legacy_gap(hm):
    import json
    item = hm.write_memory(type='decision', title='Choice', body='initial', project='demo', agent='codex')
    hm.update_memory(item['id'], expected_version=1, body='second', agent='codex')
    hm.update_memory(item['id'], expected_version=2, body='third', agent='codex')
    with hm.index.transaction():
        row = hm.index.doc(item['id'])
        meta = json.loads(row['meta_json'])
        meta['session_events'] = meta['session_events'][1:]
        hm.index.db.execute('UPDATE docs SET meta_json=? WHERE id=?', (json.dumps(meta), item['id']))
    page = session.since(hm, 'demo', 'codex')
    assert page['legacy_unknown'] == 1
    assert [e['version'] for e in page['events']] == [2, 3]
