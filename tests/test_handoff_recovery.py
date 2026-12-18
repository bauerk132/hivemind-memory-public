import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import anyio
import pytest
from mcp.client import Client

from hivemind.errors import ConflictError, HivemindError, PermissionDenied
from hivemind.server import build_server
from test_cli import cli
from test_mcp import _data

P = 'sample-project'


def timestamp(hours):
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()


def create(hm, *, to='codex', deadline=None, key=None, git=None):
    return hm.create_handoff(title='Synthetic recovery', project=P, from_agent='claude-primary',
                             to_agent=to, next_step='Check evidence', deadline=deadline,
                             idempotency_key=key, git=git)


def claim(hm, hid, actor='codex', version=None):
    return hm.transition_handoff(hid, status='working', agent=actor, expected_version=version)


def recover(hm, hid, version, to=None, actor='claude-primary'):
    return hm.recover_handoff(hid, expected_version=version, agent=actor, to_agent=to, reason='owner unavailable')


def test_expiry_survives_restart_without_changing_ownership(hm, make_hm):
    hid = create(hm, deadline=timestamp(-2))['id']
    claim(hm, hid)
    before = hm.get(hid)
    restarted = make_hm()
    item = next(x for x in restarted.list_handoffs(project=P) if x['id'] == hid)
    assert item['reminder'] == 'overdue'
    after = restarted.get(hid)
    assert after == before
    assert after['meta']['status'] == 'working' and after['meta']['claimed_by'] == 'codex'


def test_reminders_are_passive_and_renewal_versioned(hm):
    hid = create(hm, deadline=timestamp(1))['id']
    claim(hm, hid)
    item = hm.list_handoffs(project=P)[0]
    assert item['reminder'] == 'due'
    with pytest.raises(PermissionDenied):
        hm.renew_handoff(hid, deadline=timestamp(72), expected_version=2, agent='opencode')
    with pytest.raises(ConflictError):
        hm.renew_handoff(hid, deadline=timestamp(72), expected_version=1, agent='codex')
    out = hm.renew_handoff(hid, deadline=timestamp(72), expected_version=2, agent='codex', reason='more time')
    assert out['version'] == 3
    assert hm.get(hid)['meta']['claimed_by'] == 'codex'
    item = hm.list_handoffs(project=P)[0]
    assert item.get('reminder') not in ('due', 'overdue')


def test_reassign_requires_recipient_and_fences_old_owner_all_paths(hm):
    hid = create(hm, deadline=timestamp(-1))['id']
    claim(hm, hid)
    old_version = hm.get(hid)['meta']['version']
    with pytest.raises(PermissionDenied):
        recover(hm, hid, old_version, to='opencode', actor='antigravity')
    result = recover(hm, hid, old_version, to='opencode')
    assert result['status'] == 'submitted'
    meta = hm.get(hid)['meta']
    assert meta['to_agent'] == 'opencode' and not meta.get('claimed_by')
    assert any('owner unavailable' in str(event) for event in meta['history'])
    for version in (None, old_version, result['version']):
        with pytest.raises((ConflictError, PermissionDenied, HivemindError)):
            claim(hm, hid, actor='codex', version=version)
    new = claim(hm, hid, actor='opencode', version=result['version'])
    for version in (None, old_version):
        with pytest.raises((ConflictError, PermissionDenied, HivemindError)):
            hm.transition_handoff(hid, status='completed', agent='codex', expected_version=version, note='stale')
    assert hm.get(hid)['meta']['claimed_by'] == 'opencode'
    assert new['status'] == 'working'


def test_release_aba_requires_fresh_version_even_same_owner(hm):
    hid = create(hm)['id']
    claim(hm, hid)
    old = hm.get(hid)['meta']['version']
    released = recover(hm, hid, old, actor='codex')
    for version in (None, old):
        with pytest.raises((ConflictError, HivemindError)):
            claim(hm, hid, version=version)
    reclaimed = claim(hm, hid, version=released['version'])
    for version in (None, old):
        with pytest.raises((ConflictError, HivemindError)):
            hm.transition_handoff(hid, status='completed', agent='codex', expected_version=version, note='stale')
    assert hm.transition_handoff(hid, status='completed', agent='codex', expected_version=reclaimed['version'],
                                 note='done')['status'] == 'completed'


def test_concurrent_recovery_one_succeeds(hm, make_hm):
    hid = create(hm)['id']
    claim(hm, hid)
    def attempt(to):
        instance = make_hm()
        try:
            return recover(instance, hid, 2, to=to)['status']
        except ConflictError:
            return 'conflict'
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, ['opencode', 'antigravity'])) == ['conflict', 'submitted']
    assert len(hm.get(hid)['meta']['history']) == 3


def test_recovery_failure_rolls_back_and_legacy_claim_works(hm, monkeypatch):
    hid = create(hm)['id']
    claim(hm, hid)
    before = hm.get(hid)
    def fail(*args, **kwargs):
        raise RuntimeError('synthetic failure')
    monkeypatch.setattr(hm, '_save_meta_only', fail)
    with pytest.raises(RuntimeError, match='synthetic'):
        recover(hm, hid, 2)
    assert hm.get(hid) == before


def test_deadline_creation_idempotency_and_validation(hm):
    deadline = timestamp(3)
    first = create(hm, deadline=deadline, key='synthetic')
    assert create(hm, deadline=deadline, key='synthetic')['id'] == first['id']
    with pytest.raises(ConflictError):
        create(hm, deadline=timestamp(8), key='synthetic')
    for bad in ('nonsense', '2025-01-01', '2025-01-01T00:00:00'):
        with pytest.raises(HivemindError):
            create(hm, deadline=bad)


def test_reassignment_preserves_git_preflight(hm, tmp_path):
    git = {'repository': 'example.invalid/team/repo', 'branch': 'main', 'commit': 'a' * 40,
           'changed_paths': [], 'tests': [], 'acceptance': []}
    hid = create(hm, git=git)['id']
    preview = hm.check_handoff(hid, str(tmp_path / 'missing'))
    assert claim(hm, hid, version=1)['status'] == 'preflight_required'
    out = hm.transition_handoff(hid, status='working', agent='codex', expected_version=1,
        checkout=str(tmp_path / 'missing'), preview_token=preview['preview_token'], override_git=True)
    released = recover(hm, hid, out['version'], to='opencode')
    assert claim(hm, hid, actor='opencode', version=released['version'])['status'] == 'preflight_required'


def test_cli_recovery(home):
    h = cli(home, '--agent', 'claude-primary', 'handoff', 'new', 'CLI recovery', '--project', P,
            '--to', 'codex', '--next-step', 'review', '--deadline', timestamp(2))
    assert h.returncode == 0, h.stderr
    hid = json.loads(h.stdout)['id']
    assert cli(home, '--agent', 'codex', 'handoff', 'claim', hid).returncode == 0
    renewed = cli(home, '--agent', 'codex', 'handoff', 'renew', hid, '--deadline', timestamp(24),
                  '--expected-version', '2', '--reason', 'continuing')
    assert renewed.returncode == 0, renewed.stderr
    r = cli(home, '--agent', 'claude-primary', 'handoff', 'recover', hid, '--expected-version', '3',
            '--to', 'opencode', '--reason', 'reassign')
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)['status'] == 'submitted'


def test_local_mcp_recovery_and_remote_inventory(hm):
    hm.cfg.default_agent = 'codex'
    async def go():
        async with Client(build_server(hm)) as c:
            names = {t.name for t in (await c.list_tools()).tools}
            assert {'handoff_renew', 'handoff_recover'} <= names
            h = _data(await c.call_tool('handoff_create', {'title': 'MCP recovery', 'project': P,
                'to_agent': 'codex', 'next_step': 'review', 'deadline': timestamp(2)}))
            hid = h['id']
            _data(await c.call_tool('handoff_claim', {'id': hid}))
            renewed = _data(await c.call_tool('handoff_renew', {'id': hid, 'expected_version': 2,
                'deadline': timestamp(6)}))
            assert renewed['version'] == 3
            recovered = _data(await c.call_tool('handoff_recover', {'id': hid, 'expected_version': 3,
                'reason': 'pause'}))
            assert recovered['status'] == 'submitted'
        async with Client(build_server(hm, remote=True, read_only=False)) as c:
            names = {t.name for t in (await c.list_tools()).tools}
            assert not {'handoff_renew', 'handoff_recover'} & names
    anyio.run(go)


def test_managed_generic_release_needs_version_and_keeps_audit(hm):
    hid = create(hm, deadline=timestamp(1))['id']
    claim(hm, hid)
    renewed = hm.renew_handoff(hid, deadline=timestamp(10), expected_version=2, agent='codex')
    with pytest.raises(ConflictError):
        hm.transition_handoff(hid, status='submitted', agent='codex', note='paused')
    released = hm.transition_handoff(hid, status='submitted', agent='codex',
                                     expected_version=renewed['version'], note='paused')
    assert released['status'] == 'submitted'
    assert any('paused' in str(event) for event in hm.get(hid)['meta']['history'])
    with pytest.raises(ConflictError):
        claim(hm, hid)


def test_old_recipient_cannot_close_reassigned_submission(hm):
    hid = create(hm)['id']
    claim(hm, hid)
    assigned = recover(hm, hid, 2, to='opencode')
    for status in ('canceled', 'rejected'):
        with pytest.raises((ConflictError, PermissionDenied)):
            hm.transition_handoff(hid, status=status, agent='codex', expected_version=assigned['version'], note='old')
    assert hm.get(hid)['meta']['status'] == 'submitted'


def test_legacy_unversioned_release_reclaim(hm):
    hid = create(hm)['id']
    claim(hm, hid)
    hm.transition_handoff(hid, status='submitted', agent='codex', note='pause')
    assert claim(hm, hid)['status'] == 'working'
    assert hm.transition_handoff(hid, status='completed', agent='codex', note='done')['status'] == 'completed'


def test_deadline_overflow_rejected(hm):
    for value in ('9999-12-31T23:59:59-23:59', '0001-01-01T00:00:00+23:59'):
        with pytest.raises(HivemindError):
            create(hm, deadline=value)


def test_input_required_can_recover_and_new_recipient_claim(hm):
    hid = create(hm, deadline=timestamp(-1))['id']
    claim(hm, hid)
    blocked = hm.transition_handoff(hid, status='input-required', agent='codex', note='waiting')
    reassigned = recover(hm, hid, blocked['version'], to='opencode')
    out = claim(hm, hid, actor='opencode', version=reassigned['version'])
    assert out['status'] == 'working' and out['claimed_by'] == 'opencode'


def test_deadline_handoff_generic_release_fences_stale_claim(hm):
    hid = create(hm, deadline=timestamp(-1))['id']
    claim(hm, hid)
    released = hm.transition_handoff(hid, status='submitted', agent='codex', expected_version=2, note='pause')
    with pytest.raises(ConflictError):
        claim(hm, hid)
    with pytest.raises(ConflictError):
        claim(hm, hid, version=2)
    assert claim(hm, hid, version=released['version'])['status'] == 'working'


def test_remote_update_cannot_release_and_context_reminder_is_passive(hm):
    hm.cfg.default_agent = 'codex'
    hid = create(hm, deadline=timestamp(-1))['id']
    claim(hm, hid)
    before = hm.get(hid)
    context = hm.context('recovery', project=P, agent='codex')['markdown']
    assert 'overdue' in context.lower()
    assert hm.get(hid) == before
    async def go():
        async with Client(build_server(hm, remote=True, read_only=False)) as c:
            response = await c.call_tool('handoff_update', {'id': hid, 'status': 'submitted',
                'expected_version': before['meta']['version'], 'note': 'remote release'})
            assert response.is_error
    anyio.run(go)
    assert hm.get(hid) == before
