import yaml
import pytest

from hivemind.errors import ConflictError
from hivemind.store import parse_markdown, render_markdown


def test_protected_handoff_state_is_opaque_to_old_readers(hm):
    created = hm.create_handoff(title='protected', project='sample-project', from_agent='codex',
                                next_step='review', git={'repository': 'example.invalid/team/repo'})
    path = hm._read(created['id']).path
    raw = path.read_text(encoding='utf-8')
    legacy_metadata = yaml.safe_load(raw.split('---', 2)[1])
    assert legacy_metadata['status'] == 'v04:submitted'
    assert legacy_metadata['status'] not in {'submitted', 'working', 'input-required', 'completed', 'canceled', 'rejected'}
    assert hm.get(created['id'])['meta']['status'] == 'submitted'
    assert hm.list_handoffs(project='sample-project')[0]['status'] == 'submitted'
    preview = hm.check_handoff(created['id'])
    claimed = hm.transition_handoff(created['id'], status='working', agent='codex', expected_version=1,
                                    preview_token=preview['preview_token'], override_git=True)
    assert claimed['status'] == 'working'
    assert 'v04:working' in path.read_text(encoding='utf-8')
    assert hm.get(created['id'])['meta']['status'] == 'working'
    hm.sync(force=True)
    assert hm.get(created['id'])['meta']['status'] == 'working'
    assert hm.list_handoffs(project='sample-project')[0]['status'] == 'working'


def test_legacy_handoffs_remain_unmarked_and_recovery_becomes_protected(hm):
    created = hm.create_handoff(title='legacy', project='sample-project', from_agent='codex', next_step='review')
    path = hm._read(created['id']).path
    assert 'v04:' not in path.read_text(encoding='utf-8')
    claim = hm.transition_handoff(created['id'], status='working', agent='codex')
    assert 'v04:' not in path.read_text(encoding='utf-8')
    result = hm.recover_handoff(created['id'], agent='codex', expected_version=claim['version'], reason='stalled')
    assert result['status'] == 'submitted'
    assert 'v04:submitted' in path.read_text(encoding='utf-8')
    with pytest.raises(ConflictError):
        hm.transition_handoff(created['id'], status='working', agent='codex')


def test_deadline_state_and_unknown_marker():
    doc = {'id': 'hof_test', 'kind': 'handoff', 'status': 'submitted', 'deadline': '2030-01-01T00:00:00Z'}
    encoded = render_markdown(doc, 'example')
    assert yaml.safe_load(encoded.split('---', 2)[1])['status'] == 'v04:submitted'
    decoded, _ = parse_markdown(encoded)
    assert decoded['status'] == 'submitted'
    assert 'v04:submitted' in render_markdown(decoded, 'example')
    unknown, _ = parse_markdown('---\nkind: handoff\nstatus: v05:working\n---\nbody')
    assert unknown['status'] == 'v05:working'


def test_old_index_status_is_repaired_without_rewriting_record(hm):
    h = hm.create_handoff(title='indexed protected', project='sample-project', from_agent='codex',
                          next_step='review', deadline='2030-01-01T00:00:00Z')
    path = hm._read(h['id']).path
    before = path.read_bytes()
    with hm.index.transaction():
        hm.index.db.execute('UPDATE docs SET status=? WHERE id=?', ('v04:submitted', h['id']))
    assert not hm.sync()['errors']
    assert hm.index.doc(h['id'])['status'] == 'submitted'
    assert path.read_bytes() == before
    assert hm.verify_index()['ok']
    assert hm.verify_clean()['ok']
