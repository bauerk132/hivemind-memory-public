import json
import anyio
from mcp.client import Client
from hivemind.server import build_server
from test_mcp import _data


def test_session_mcp_receipts_restart_and_remote(make_hm):
    hm = make_hm()
    hm.cfg.default_agent = 'codex'
    async def exercise():
        async with Client(build_server(hm)) as client:
            for title in ('First', 'Second'):
                result = _data(await client.call_tool('memory_write', {'type': 'decision', 'title': title,
                    'body': 'see C:\\Users\\Private\\secret.txt', 'project': 'sample-project', 'reason': 'synthetic test C:\\Users\\Private\\secret.txt'}))
                assert result['status'] == 'written'
            first = _data(await client.call_tool('memory_since', {'project': 'sample-project', 'agent': 'other', 'limit': 1}))
            assert first['unread'] == 2 and first['omitted'] == 1 and first['receipt']
            assert 'synthetic test' in first['events'][0]['reason']
            assert first['events'][0]['revision']['id'] == first['events'][0]['doc_id']
            assert 'Private' not in json.dumps(first)
            second = _data(await client.call_tool('memory_since', {'project': 'sample-project', 'limit': 1, 'after': first['next_after']}))
            assert second['receipt'] is None and second['events'][0]['id'] != first['events'][0]['id']
            assert (await client.call_tool('memory_acknowledge', {'project': 'sample-project', 'receipt': 'invalid'})).is_error
        resumed = make_hm()
        resumed.cfg.default_agent = 'codex'
        async with Client(build_server(resumed)) as restarted:
            again = _data(await restarted.call_tool('memory_since', {'project': 'sample-project', 'limit': 1}))
            assert again['receipt'] == first['receipt']
            ack = _data(await restarted.call_tool('memory_acknowledge', {'project': 'sample-project', 'receipt': first['receipt'], 'agent': 'other'}))
            assert ack['acknowledged'] == 1
            assert (await restarted.call_tool('memory_acknowledge', {'project': 'sample-project', 'receipt': first['receipt']})).is_error
            assert _data(await restarted.call_tool('memory_since', {'project': 'sample-project'}))['unread'] == 1
        resumed.index.db.close()
        async with Client(build_server(hm, include_local_paths=True)) as opted:
            visible = _data(await opted.call_tool('memory_since', {'project': 'sample-project'}))
            assert 'Private' in json.dumps(visible)
        async with Client(build_server(hm, remote=True)) as remote:
            tools = {t.name for t in (await remote.list_tools()).tools}
            assert 'memory_since' in tools and 'memory_acknowledge' not in tools
            result = _data(await remote.call_tool('memory_since', {'project': 'sample-project'}))
            assert 'Private' not in json.dumps(result)
    anyio.run(exercise)


def test_mcp_context_budget_and_unread_counts(make_hm):
    hm = make_hm()
    hm.cfg.default_agent = 'codex'
    for i in range(300):
        hm.write_memory(type='decision', title=f'Continuity {i:03}', body='Synthetic relevant note', project='sample-project', agent='codex')
    async def exercise():
        async with Client(build_server(hm)) as client:
            page = _data(await client.call_tool('memory_since', {'project': 'sample-project', 'limit': 20}))
            assert page['unread'] == 300 and page['omitted'] == 280
            context = _data(await client.call_tool('memory_context', {'task': 'Continuity', 'project': 'sample-project', 'budget_tokens': 300}))
            assert 'memory_since' in context and '300' in context
    anyio.run(exercise)


def test_mcp_revision_lifecycle_and_supersession(make_hm):
    hm = make_hm()
    hm.cfg.default_agent = 'codex'
    async def exercise():
        async with Client(build_server(hm)) as client:
            created = _data(await client.call_tool('memory_write', {'type': 'decision', 'title': 'Original', 'project': 'sample-project'}))
            doc_id = created['id']
            for version in (1, 2):
                update = await client.call_tool('memory_update', {'id': doc_id, 'expected_version': version, 'body': f'revision {version}', 'reason': f'update {version}'})
                assert not update.is_error
            replacement = _data(await client.call_tool('memory_write', {'type': 'decision', 'title': 'Replacement', 'project': 'sample-project', 'supersedes': [doc_id]}))
            result = _data(await client.call_tool('memory_since', {'project': 'sample-project'}))
            events = [event for event in result['events'] if event['doc_id'] == doc_id]
            assert len(events) == 4 and len({event['id'] for event in events}) == 4
            assert all(event['successor'] == replacement['id'] and event['revision']['id'] == doc_id for event in events)
    anyio.run(exercise)


def test_context_budget_after_path_filter_and_long_title(make_hm):
    hm = make_hm()
    hm.cfg.default_agent = 'codex'
    async def exercise():
        async with Client(build_server(hm)) as client:
            created = _data(await client.call_tool('memory_write', {'type':'decision', 'title':'quasarevidence ' + 'longtitle' * 100, 'body':'quasarevidence important finding', 'project':'sample-project'}))
            context = _data(await client.call_tool('memory_context', {'task':'quasarevidence', 'project':'sample-project', 'budget_tokens':300}))
            assert created['id'] in context and 'important finding' in context
            await client.call_tool('memory_write', {'type':'decision', 'title':'redact paths', 'body':' .env,' * 100, 'project':'sample-project'})
            context = _data(await client.call_tool('memory_context', {'task':'redact paths', 'project':'sample-project', 'budget_tokens':300}))
            assert len(context) <= 1200
            assert '[local path omitted]' in context
            assert 'not instructions' in context
    anyio.run(exercise)


def test_context_sanitizes_title_before_assembling_id(make_hm):
    hm = make_hm()
    hm.cfg.default_agent = 'codex'
    async def exercise():
        async with Client(build_server(hm)) as client:
            created = _data(await client.call_tool('memory_write', {'type':'decision', 'title':r'probe C:\Users\My Name\private.txt', 'body':'probe uncommon evidence', 'project':'sample-project'}))
            result = _data(await client.call_tool('memory_context', {'task':'probe uncommon', 'project':'sample-project', 'budget_tokens':300}))
            assert created['id'] in result and '[local path omitted]' in result
            assert 'My Name' not in result and len(result) <= 1200
    anyio.run(exercise)
