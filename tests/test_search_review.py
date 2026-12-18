import anyio
import json
import pytest
from concurrent.futures import ThreadPoolExecutor
from mcp.client import Client
from hivemind.errors import ConflictError, HivemindError
from hivemind.search_feedback import list_feedback
from hivemind.server import build_server
from test_mcp import _data
from test_cli import cli


def seed(hm):
    w = hm.write_memory(type='fact', title='Orchid deploy uses blue branch', project='sample-project', agent='codex', body='Synthetic evidence.')
    hit = next(x for x in hm.search('Orchid deploy blue branch', project='sample-project') if x['id'] == w['id'])
    return w, hit['revision']


def test_revision_and_stale_same_version(hm):
    w, rev = seed(hm)
    opened = hm.open_revision(**{'doc_id': rev['id'], 'version': rev['version'], 'content_hash': rev['content_hash']})
    assert opened['status'] == 'available' and 'Synthetic evidence.' in opened['body']
    assert 'session_events' not in opened['meta'] and not opened['body'].startswith('---')
    from pathlib import Path
    p = Path(hm.get(w['id'])['path'])
    p.write_text(p.read_text(encoding='utf-8') + '\nmodified', encoding='utf-8')
    assert hm.open_revision(rev['id'], rev['version'], rev['content_hash'])['status'] == 'unavailable'


def test_feedback_idempotency_and_durability(hm, make_hm):
    _, rev = seed(hm)
    args = ('Orchid deploy', 'sample-project', rev, 'useful', 'synthetic-key')
    assert hm.search_feedback(*args, agent='codex')['status'] == 'recorded'
    assert hm.search_feedback(*args, agent='codex')['status'] == 'duplicate'
    assert len(list_feedback(make_hm())) == 1
    assert 'Orchid deploy' not in str(list_feedback(hm))
    with pytest.raises(ConflictError):
        hm.search_feedback('different', *args[1:], agent='codex')


def test_fabricated_revision_is_rejected(hm):
    _, rev = seed(hm)
    rev = {**rev, 'content_hash': 'a' * 64}
    with pytest.raises((ConflictError, HivemindError)):
        hm.search_feedback('Orchid deploy', 'sample-project', rev, 'useful', 'fabricated', agent='codex')


def test_mcp_search_feedback_and_readonly(hm):
    hm.cfg.default_agent = 'codex'
    seed(hm)
    async def run():
        async with Client(build_server(hm)) as c:
            hits = _data(await c.call_tool('memory_search', {'query': 'Orchid deploy blue branch', 'project': 'sample-project'}))
            revision = hits[0]['revision']
            result = _data(await c.call_tool('memory_search_feedback', {'query': 'Orchid deploy blue branch', 'project': 'sample-project', 'revision': revision, 'label': 'useful', 'source_key': 'mcp-feedback'}))
            assert result['status'] == 'recorded'
        async with Client(build_server(hm, read_only=True)) as c:
            assert 'memory_search_feedback' not in {t.name for t in (await c.list_tools()).tools}
    anyio.run(run)


def test_concurrent_identical_feedback(hm):
    _, rev = seed(hm)
    def submit(_):
        return hm.search_feedback('Orchid deploy', 'sample-project', rev, 'useful', 'concurrent', agent='codex')['status']
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(submit, range(2))) == ['duplicate', 'recorded']
    assert len(list_feedback(hm)) == 1


def test_cli_feedback_query_replay(hm, home):
    _, rev = seed(hm)
    result = cli(home, '--agent', 'codex', 'feedback', '--query', 'Orchid deploy', '--project', 'sample-project',
                 '--id', rev['id'], '--version', str(rev['version']), '--content-hash', rev['content_hash'],
                 '--label', 'useful', '--source-key', 'cli-key')
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)['status'] == 'recorded'
    result = cli(home, '--agent', 'codex', 'feedback', '--list', '--query', 'Orchid deploy', '--project', 'sample-project')
    assert result.returncode == 0, result.stderr
    assert len(json.loads(result.stdout)) == 1


def test_passage_signals_and_context_pins(hm):
    w = hm.write_memory(type='fact', title='Synthetic deployment', project='sample-project', agent='codex', body=('filler words ' * 35) + 'orchidtarget deploys safely')
    hit = next(x for x in hm.search('orchidtarget deploys', project='sample-project') if x['id'] == w['id'])
    assert 'orchidtarget' in hit['matched_passage'].lower()
    assert hit['passage_reason'] and hit['signals']['bm25_rank'] >= 1
    assert hit['signals']['bm25_query_index'] == 0
    hm.write_memory(type='preference', title='Synthetic preference', project='sample-project', agent='codex', body='Concise output')
    ctx = hm.context('orchidtarget deploys', project='sample-project', agent='codex')
    assert any(p['reason'] for p in ctx['pins'])


def test_remote_surface_hides_feedback_and_local_paths(hm):
    hm.cfg.default_agent = 'codex'
    seed(hm)
    async def run():
        async with Client(build_server(hm, remote=True)) as c:
            assert 'memory_search_feedback' not in {t.name for t in (await c.list_tools()).tools}
            hits = _data(await c.call_tool('memory_search', {'query': 'Orchid deploy blue branch', 'project': 'sample-project'}))
            assert 'path' not in hits[0]
    anyio.run(run)


def test_external_yaml_revision_excludes_frontmatter(hm, tmp_path):
    from hivemind.config import Source
    source = tmp_path / 'external'
    source.mkdir()
    raw = '---\ntitle: External\n---\norchidexternal body\n'
    (source / 'note.md').write_text(raw, encoding='utf-8')
    hm.cfg.sources.append(Source('notes', source, 'sample-project'))
    hm.sync(force=True)
    hit = next(x for x in hm.search('orchidexternal', project='sample-project') if x['kind'] == 'source')
    rev = hit['revision']
    opened = hm.open_revision(rev['id'], rev['version'], rev['content_hash'])
    assert opened['status'] == 'available' and opened['body'].strip() == 'orchidexternal body'
