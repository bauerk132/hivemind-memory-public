import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

from hivemind.errors import ConflictError, HivemindError, PermissionDenied
from hivemind.journal import write_transaction
from hivemind.review import list_reviews, show_review, resolve_review

P = 'sample-project'


def seed(hm, reciprocal=False):
    ids = [hm.write_memory(type='decision', title=title, body=body, project=P, agent=agent,
                           evidence=[evidence], dedupe=False)['id']
           for title, body, agent, evidence in [('First', 'Original view', 'codex', 'source A'),
                                                 ('Second', 'Different view', 'claude-primary', 'source B'),
                                                 ('Unrelated', 'Other item', 'codex', 'source C')]]
    a, b, c = ids
    for ident, links in [(a, [b, c]), (b, [a] if reciprocal else [])]:
        doc = hm._read(ident)
        doc.meta['related'] = links
        with write_transaction(hm, [doc.path]):
            hm._save_meta_only(doc)
    return a, b, c


def resolve(hm, a, b, action, token=None, **kw):
    return resolve_review(hm, P, a, b, token=token or show_review(hm, P, a, b)['token'],
                          action=action, reason='reviewed evidence', agent='claude-primary', **kw)


@pytest.mark.parametrize('reciprocal', [False, True])
def test_list_show_keep_both_preserves_other_links_and_mirrors_history(hm, reciprocal):
    a, b, c = seed(hm, reciprocal)
    summary = hm.write_memory(type='summary', title='Current summary', body=f'Summary cites {a}', project=P,
                              agent='claude-primary')['id']
    pairs = list_reviews(hm, P)
    assert {frozenset((x['left'], x['right'])) for x in pairs} == {frozenset((a, b)), frozenset((a, c))}
    view = show_review(hm, P, a, b)
    assert [(view[k]['author'], view[k]['evidence'], view[k]['version']) for k in ('left', 'right')] == [
        ('codex', ['source A'], 1), ('claude-primary', ['source B'], 1)]
    assert all(view[k]['created'] and view[k]['updated'] for k in ('left', 'right'))
    assert view['summaries'][0]['id'] == summary and a in view['summaries'][0]['citations']
    resolve(hm, a, b, 'keep-both', view['token'])
    left, right = hm.get(a)['meta'], hm.get(b)['meta']
    assert b not in left.get('related', []) and a not in right.get('related', [])
    assert c in left['related'] and left['status'] == right['status'] == 'active'
    assert left['review_history'][-1] == right['review_history'][-1]
    assert left['review_history'][-1]['reason'] == 'reviewed evidence'
    with pytest.raises(ConflictError):
        resolve(hm, a, b, 'keep-both', view['token'])


def test_request_evidence_keeps_review_open_and_replace_marks_both(hm):
    a, b, c = seed(hm)
    first = show_review(hm, P, a, b)
    resolve(hm, a, b, 'request-evidence', first['token'])
    assert b in hm.get(a)['meta']['related']
    assert any({x['left'], x['right']} == {a, b} for x in list_reviews(hm, P))
    with pytest.raises(ConflictError):
        resolve(hm, a, b, 'replace', first['token'], winner=a)
    resolve(hm, a, b, 'replace', winner=a)
    left, right = hm.get(a)['meta'], hm.get(b)['meta']
    assert left['status'] == 'active' and b in left['supersedes']
    assert right['status'] == 'superseded' and right['superseded_by'] == a
    assert left['review_history'][-1] == right['review_history'][-1]
    assert c in left['related'] and hm.get(c)['meta']['status'] == 'active'


@pytest.mark.parametrize('changed', ['left', 'right', 'summary', 'new-summary'])
def test_stale_inputs_or_summaries_are_rejected(hm, changed):
    a, b, _ = seed(hm)
    summary = None
    if changed == 'summary':
        summary = hm.write_memory(type='summary', title='Summary', body=a, project=P, agent='claude-primary')['id']
    token = show_review(hm, P, a, b)['token']
    if changed == 'new-summary':
        hm.write_memory(type='summary', title='Summary', body='unrelated', project=P, agent='claude-primary')
    else:
        target = {'left': a, 'right': b, 'summary': summary}[changed]
        hm.update_memory(target, expected_version=hm.get(target)['meta']['version'], agent='claude-primary', body='changed')
    before = [hm.get(x) for x in (a, b)]
    with pytest.raises(ConflictError):
        resolve(hm, a, b, 'keep-both', token)
    assert [hm.get(x) for x in (a, b)] == before


def test_permissions_wrong_project_and_validation(hm):
    a, b, _ = seed(hm)
    token = show_review(hm, P, a, b)['token']
    with pytest.raises(HivemindError):
        show_review(hm, 'demo', a, b)
    with pytest.raises(PermissionDenied):
        resolve_review(hm, P, a, b, token=token, action='keep-both', reason='x', agent='codex')
    with pytest.raises(HivemindError):
        resolve(hm, a, b, 'replace', token)
    hm.cfg.read_only = True
    with pytest.raises(PermissionDenied):
        resolve(hm, a, b, 'keep-both', token)


def test_second_write_failure_rolls_back_both_records(hm, monkeypatch):
    a, b, _ = seed(hm)
    token = show_review(hm, P, a, b)['token']
    before = [hm.get(x) for x in (a, b)]
    save = hm._save_meta_only
    calls = 0
    def fail_second(doc):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError('synthetic write failure')
        return save(doc)
    monkeypatch.setattr(hm, '_save_meta_only', fail_second)
    with pytest.raises(RuntimeError, match='synthetic'):
        resolve(hm, a, b, 'keep-both', token)
    assert [hm.get(x) for x in (a, b)] == before


def test_concurrent_decisions_only_one_wins(hm, make_hm):
    a, b, _ = seed(hm)
    token = show_review(hm, P, a, b)['token']
    def attempt(_):
        instance = make_hm()
        try:
            resolve(instance, a, b, 'request-evidence', token)
            return 'success'
        except ConflictError:
            return 'stale'
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, range(2))) == ['stale', 'success']
    assert len(hm.get(a)['meta']['review_history']) == 1


def test_cli_list_show_resolve(home, hm):
    a, b, _ = seed(hm)
    def cli(*args):
        env = {**os.environ, 'HIVEMIND_HOME': str(home), 'HIVEMIND_NO_KEYCHAIN': '1', 'HIVEMIND_EMBEDDER': 'hash'}
        return subprocess.run([sys.executable, '-m', 'hivemind', '--agent', 'claude-primary', 'review', *args],
                              env=env, capture_output=True, text=True, timeout=30)
    listing = cli('list', P)
    assert listing.returncode == 0, listing.stderr
    assert any({x['left'], x['right']} == {a, b} for x in json.loads(listing.stdout))
    shown = cli('show', P, a, b)
    assert shown.returncode == 0, shown.stderr
    token = json.loads(shown.stdout)['token']
    result = cli('resolve', P, a, b, '--token', token, '--action', 'keep-both', '--reason', 'Both valid')
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)['status'] == 'resolved'



def test_manual_same_version_edit_invalidates_preview(hm):
    a, b, _ = seed(hm)
    token = show_review(hm, P, a, b)['token']
    doc = hm._read(a)
    version = doc.version
    doc.body = 'Manual change without version bump'
    with write_transaction(hm, [doc.path]):
        hm._save(doc, hm._chunks(doc.meta, doc.body))
    hm.sync(force=True)
    assert hm.get(a)['meta']['version'] == version
    with pytest.raises(ConflictError):
        resolve(hm, a, b, 'keep-both', token)


def test_normal_similarity_links_without_retirement(hm, monkeypatch):
    a = hm.write_memory(type='decision', title='Similar first', body='same context first', project=P,
                        agent='codex', dedupe=False)['id']
    monkeypatch.setattr(hm, '_similar', lambda *args, **kwargs: [{'id': a, 'title': 'Similar first',
                                                                 'similarity': 0.99, 'near_duplicate': True}])
    b = hm.write_memory(type='decision', title='Similar second', body='same context second', project=P,
                        agent='codex')['id']
    assert hm.get(a)['meta']['status'] == hm.get(b)['meta']['status'] == 'active'
    assert a in hm.get(b)['meta']['related']
    assert any({item['left'], item['right']} == {a, b} for item in list_reviews(hm, P))


def test_replace_older_winner_reports_reviewer_and_actual_day(hm):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from hivemind.changes import day_changes

    a, b, _ = seed(hm)
    # Make the winner older than the review without altering its identity or version.
    doc = hm._read(a)
    doc.meta['created'] = '2020-01-01T12:00:00+00:00'
    with write_transaction(hm, [doc.path]):
        hm._save_meta_only(doc)
    resolve(hm, a, b, 'replace', winner=a)
    today = datetime.now(ZoneInfo(hm.cfg.timezone)).date()
    events = day_changes(hm, today, P)[P]['superseded']
    event = next(x for x in events if x['id'] == b)
    assert event['by_id'] == a
    assert event['agent'] == hm.cfg.agent_label('claude-primary')
