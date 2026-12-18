import json
import os
import socket
import sys
import threading
import time

import anyio
import httpx
import pytest
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

from hivemind.server import build_http_app, build_server

P = "sample-project"
READ_TOOLS = {"memory_context", "memory_search", "memory_get", "memory_open_revision", "handoff_list", "memory_digest", "memory_stats", "memory_since", "handoff_check"}
WRITE_TOOLS = {"memory_write", "memory_update", "memory_acknowledge", "memory_search_feedback", "handoff_create", "handoff_claim", "handoff_update", "handoff_renew", "handoff_recover", "memory_sync"}
REMOTE_WRITE_TOOLS = {"memory_write", "handoff_create", "handoff_claim", "handoff_update"}


def _data(res):
    assert not res.is_error, res.content
    if res.structured_content is not None:
        sc = res.structured_content
        return sc["result"] if isinstance(sc, dict) and set(sc) == {"result"} else sc
    texts = [c.text for c in res.content if getattr(c, "type", "") == "text"]
    if len(texts) == 1:
        try:
            return json.loads(texts[0])
        except ValueError:
            return texts[0]
    return [json.loads(t) for t in texts]


def run(coro_fn):
    return anyio.run(coro_fn)


def test_in_memory_tools_round_trip(make_hm):
    hm = make_hm()
    hm.cfg.default_agent = "codex"  # what HIVEMIND_AGENT would set
    server = build_server(hm)

    async def go():
        async with Client(server) as c:
            names = {t.name for t in (await c.list_tools()).tools}
            assert READ_TOOLS | WRITE_TOOLS <= names
            w = _data(await c.call_tool("memory_write", {"type": "decision", "title": "Use uv for env management",
                                                          "project": P, "agent": "claude-primary",
                                                          "evidence": ["pyproject.toml"]}))
            assert w["status"] == "written"
            got = _data(await c.call_tool("memory_get", {"id": w["id"]}))
            assert got["meta"]["agent"] == "codex"  # client identity wins over the model-typed agent
            hits = _data(await c.call_tool("memory_search", {"query": "uv env management", "project": P}))
            assert hits[0]["id"] == w["id"]
            h = _data(await c.call_tool("handoff_create", {"title": "Port CI to uv", "next_step": "Edit ci.yml",
                                                            "project": P, "to_agent": "claude"}))
            ctx = _data(await c.call_tool("memory_context", {"task": "uv", "project": P}))
            assert w["id"] in ctx and "data written by agents" in ctx
            proto = await c.read_resource("hivemind://protocol")
            assert "supersede another author's record instead of editing it" in proto.contents[0].text
            bad = await c.call_tool("handoff_update", {"id": h["id"], "status": "completed"})
            assert bad.is_error  # needs a claim + note
    run(go)


def test_read_only_server_hides_write_tools(make_hm):
    server = build_server(make_hm(), read_only=True)

    async def go():
        async with Client(server) as c:
            names = {t.name for t in (await c.list_tools()).tools}
            assert names == READ_TOOLS
    run(go)


def test_remote_server_without_hm_applies_read_only_before_sync(tmp_path, monkeypatch):
    from hivemind.config import Config
    from hivemind import config
    cfg = Config(home=tmp_path / 'hm', embedder='hash')
    cfg.inbox_dir.mkdir(parents=True)
    note = cfg.inbox_dir / 'plan.md'
    note.write_text('# Synthetic handoff\n\nDo work.', encoding='utf-8')
    monkeypatch.setattr(config, 'load_config', lambda: cfg)
    build_server(remote=True)
    assert cfg.read_only and note.exists()


def test_path_token_rejects_missing_token_even_if_localhost_insecure(make_hm):
    with pytest.raises(SystemExit):
        build_http_app(make_hm(), token=None, path_token=True, allow_unauthenticated_localhost=True)


def test_remote_mcp_omits_paths_and_local_opt_in(make_hm):
    hm = make_hm()
    item = hm.write_memory(type='fact', title='Path evidence', body='see C:\\Users\\My Name\\private.txt',
                           project=P, agent='codex', evidence=['/etc/private/file'])
    async def go():
        async with Client(build_server(hm, remote=True)) as client:
            names = {t.name for t in (await client.list_tools()).tools}
            assert names == READ_TOOLS
            result = _data(await client.call_tool('memory_get', {'id': item['id']}))
            assert 'path' not in result and 'private' not in json.dumps(result)
            context = _data(await client.call_tool('memory_context', {'task': 'Path evidence', 'project': P}))
            assert 'private' not in context
            error = await client.call_tool('memory_get', {'id': '/etc/private/file'})
            assert error.is_error and '/etc/private' not in str(error.content)
            digest = _data(await client.call_tool('memory_digest', {}))
            assert 'Assistant / Account' in json.dumps(digest)
        async with Client(build_server(hm, include_local_paths=True)) as client:
            result = _data(await client.call_tool('memory_get', {'id': item['id']}))
            assert result['path'] == item['path']
        with pytest.raises(ValueError):
            build_http_app(hm, token='local-test-token', remote=True, include_local_paths=True)
    run(go)


def test_local_sync_errors_omit_paths_unless_opted_in(make_hm, monkeypatch):
    hm = make_hm()
    path = 'C:\\Users\\example\\private.txt'
    monkeypatch.setattr(hm, 'sync', lambda: {'errors': [f'{path}: invalid document']})

    async def go():
        async with Client(build_server(hm)) as client:
            result = _data(await client.call_tool('memory_sync', {}))
            assert 'private.txt' not in json.dumps(result)
            assert '[local path omitted]' in result['errors'][0]
        async with Client(build_server(hm, include_local_paths=True)) as client:
            result = _data(await client.call_tool('memory_sync', {}))
            assert path in result['errors'][0]
    run(go)


def _stdio(home, agent):
    env = {**os.environ, "HIVEMIND_HOME": str(home), "HIVEMIND_AGENT": agent}
    return StdioServerParameters(command=sys.executable, args=["-m", "hivemind", "serve"], env=env)


def test_stdio_two_agents_share_one_store(home):
    """Two real server processes (as two different clients would spawn) see each other's writes."""

    async def go():
        async with Client(_stdio(home, "codex")) as codex, Client(_stdio(home, "claude-secondary")) as claude:
            h = _data(await codex.call_tool("handoff_create", {
                "title": "Review TASK-007 diff", "next_step": "Run the G2 reviewer on branch task-007", "project": P,
                "to_agent": "claude", "idempotency_key": "codex-sess-1:handoff"}))
            await claude.call_tool("memory_sync", {})
            mine = _data(await claude.call_tool("handoff_list", {"to_agent": "claude-secondary"}))
            assert [x["id"] for x in mine] == [h["id"]]
            claimed = _data(await claude.call_tool("handoff_claim", {"id": h["id"]}))
            assert claimed["claimed_by"] == "claude-secondary"
            again = await codex.call_tool("handoff_claim", {"id": h["id"]})
            assert again.is_error
            dup = _data(await codex.call_tool("handoff_create", {
                "title": "Review TASK-007 diff", "next_step": "Run the G2 reviewer on branch task-007", "project": P,
                "to_agent": "claude", "idempotency_key": "codex-sess-1:handoff"}))
            assert dup["status"] == "duplicate"
            mismatch = await codex.call_tool("handoff_create", {
                "title": "Review TASK-007 diff", "next_step": "x", "project": P,
                "idempotency_key": "codex-sess-1:handoff"})
            assert mismatch.is_error
    run(go)


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _serve(app, port):
    import uvicorn
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", access_log=False))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    return server, t


INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                   "clientInfo": {"name": "t", "version": "0"}}}
HDRS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


def test_http_bearer_required(make_hm):
    app, path = build_http_app(make_hm(), token="t0ken-abcdefghijklmnop", read_only=True)
    port = _free_port()
    server, t = _serve(app, port)
    try:
        url = f"http://127.0.0.1:{port}{path}"
        r1 = httpx.post(url, json=INIT, headers=HDRS)
        assert r1.status_code == 401 and r1.headers.get("www-authenticate") == "Bearer"
        r2 = httpx.post(url, json=INIT, headers={**HDRS, "authorization": "Bearer wrong"})
        assert r2.status_code == 401 and r2.headers.get("www-authenticate") == "Bearer"
        ok = httpx.post(url, json=INIT, headers={**HDRS, "authorization": "Bearer t0ken-abcdefghijklmnop"})
        assert ok.status_code == 200
    finally:
        server.should_exit = True
        t.join(5)


def test_http_bearer_auth_responses(tmp_path):
    from hivemind.config import load_config
    from hivemind.core import Hivemind

    h = tmp_path / "hm"
    h.mkdir()
    (h / "hivemind.toml").write_text(
        'timezone = "America/New_York"\n[retrieval]\nembedder = "hash"\nsync_interval = 0\n',
        encoding="utf-8",
    )
    hm = Hivemind(load_config(h))
    app, path = build_http_app(hm, token="t0ken-abcdefghijklmnop", path_token=False, read_only=True)
    port = _free_port()
    server, t = _serve(app, port)
    try:
        url = f"http://127.0.0.1:{port}{path}"
        r1 = httpx.post(url, json=INIT, headers=HDRS)
        assert r1.status_code == 401 and r1.headers.get("www-authenticate") == "Bearer"
        r2 = httpx.get(f"http://127.0.0.1:{port}/mcp", headers=HDRS)
        assert r2.status_code == 401 and r2.headers.get("www-authenticate") == "Bearer"
        ok = httpx.post(url, json=INIT, headers={**HDRS, "authorization": "Bearer t0ken-abcdefghijklmnop"})
        assert ok.status_code == 200
    finally:
        server.should_exit = True
        t.join(5)


def test_http_path_token_auth_responses(tmp_path):
    from hivemind.config import load_config
    from hivemind.core import Hivemind

    h = tmp_path / "hm"
    h.mkdir()
    repo = tmp_path / "code" / "sample-project"
    repo.mkdir(parents=True)
    (h / "hivemind.toml").write_text(
        f'timezone = "America/New_York"\n[retrieval]\nembedder = "hash"\nsync_interval = 0\n'
        f'[projects.{P}]\npaths = ["{repo.as_posix()}"]\n',
        encoding="utf-8",
    )
    hm = Hivemind(load_config(h))
    hm.write_memory(type="fact", title="Tunnel host is hm.example.dev", project=P, agent="owner")
    token = "pathtoken-1234567890abcdef"
    app, path = build_http_app(hm, token=token, path_token=True, read_only=True)
    port = _free_port()
    server, t = _serve(app, port)
    try:
        base = f"http://127.0.0.1:{port}"
        for method, req_path in (
            ("GET", "/"),
            ("GET", "/mcp"),
            ("POST", "/mcp"),
            ("GET", "/mcp/"),
            ("GET", "/mcp//"),
            ("GET", "/.well-known/oauth-protected-resource"),
            ("GET", "/.well-known/oauth-authorization-server"),
            ("GET", "/mcp/wrong-secret/extra"),
            ("GET", f"/mcp/{token}/extra"),
            ("POST", f"/mcp/{token}/extra"),
        ):
            r = httpx.request(method, f"{base}{req_path}", json=INIT if method == "POST" else None, headers=HDRS)
            assert r.status_code == 404, (method, req_path, r.status_code)
            assert "www-authenticate" not in {k.lower() for k in r.headers}

        for method, req_path in (
            ("GET", "/mcp/wrong-secret"),
            ("POST", "/mcp/wrong-secret"),
            ("DELETE", "/mcp/wrong-secret"),
            ("POST", "/mcp/wrong-secret/"),
        ):
            r = httpx.request(method, f"{base}{req_path}", json=INIT if method == "POST" else None, headers=HDRS)
            assert r.status_code == 401, (method, req_path, r.status_code)
            assert "www-authenticate" not in {k.lower() for k in r.headers}
            assert r.json() == {"error": "unauthorized"}

        ok = httpx.post(f"{base}{path}", json=INIT, headers=HDRS)
        assert ok.status_code == 200

        async def go():
            async with Client(f"{base}{path}") as c:
                names = {x.name for x in (await c.list_tools()).tools}
                assert names == READ_TOOLS
                hits = _data(await c.call_tool("memory_search", {"query": "tunnel host", "project": P}))
                assert hits and hits[0]["title"].startswith("Tunnel host")
        run(go)
    finally:
        server.should_exit = True
        t.join(5)


def test_http_path_token_read_only_with_real_client(make_hm):
    hm = make_hm()
    hm.write_memory(type="fact", title="Tunnel host is hm.example.dev", project=P, agent="owner")
    token = "pathtoken-1234567890abcdef"
    app, path = build_http_app(hm, token=token, path_token=True, read_only=True)
    assert path == f"/mcp/{token}"
    port = _free_port()
    server, t = _serve(app, port)
    try:
        assert httpx.post(f"http://127.0.0.1:{port}/mcp", json=INIT, headers=HDRS).status_code == 404

        async def go():
            async with Client(f"http://127.0.0.1:{port}{path}") as c:
                names = {x.name for x in (await c.list_tools()).tools}
                assert names == READ_TOOLS
                hits = _data(await c.call_tool("memory_search", {"query": "tunnel host", "project": P}))
                assert hits and hits[0]["title"].startswith("Tunnel host")
        run(go)
    finally:
        server.should_exit = True
        t.join(5)


def test_http_requires_token_unless_insecure_localhost(make_hm):
    with pytest.raises(SystemExit):
        build_http_app(make_hm(), token=None)
    app, path = build_http_app(make_hm(), token=None, allow_unauthenticated_localhost=True)
    assert path == "/mcp"


def test_http_path_token_defaults_to_read_only_from_config(make_hm):
    hm = make_hm()
    token = "pathtoken-default-ro-12345678"
    app, path = build_http_app(hm, token=token, path_token=True)
    port = _free_port()
    server, t = _serve(app, port)
    try:
        async def go():
            async with Client(f"http://127.0.0.1:{port}{path}") as c:
                names = {x.name for x in (await c.list_tools()).tools}
                assert names == READ_TOOLS
                stats = _data(await c.call_tool("memory_stats", {}))
                assert stats["read_only"] is True
        run(go)
    finally:
        server.should_exit = True
        t.join(5)


def test_bearer_defaults_remote_and_path_token_cannot_be_marked_local(make_hm):
    hm = make_hm()
    build_http_app(hm, token='bearer-token-value')
    assert hm.cfg.read_only
    with pytest.raises(ValueError):
        build_http_app(make_hm(), token='path-token-value', path_token=True, remote=False, include_local_paths=True)


def test_invalid_remote_read_only_config_fails_closed(make_hm):
    hm = make_hm()
    hm.cfg.remote['read_only'] = 0
    server = build_server(hm, remote=True)
    async def go():
        async with Client(server) as client:
            names = {t.name for t in (await client.list_tools()).tools}
            assert names == READ_TOOLS
    run(go)


def test_http_path_token_remote_write_exposes_only_scoped_tools(tmp_path):
    from hivemind.config import load_config
    from hivemind.core import Hivemind

    h = tmp_path / "hm"
    h.mkdir()
    (h / "hivemind.toml").write_text(
        'timezone = "America/New_York"\n[retrieval]\nembedder = "hash"\nsync_interval = 0\n'
        '[remote]\nread_only = false\n',
        encoding="utf-8",
    )
    hm = Hivemind(load_config(h))
    hm.cfg.default_agent = "chatgpt-web"
    token = "pathtoken-write-1234567890abcd"
    app, path = build_http_app(hm, token=token, path_token=True)
    port = _free_port()
    server, t = _serve(app, port)
    try:
        async def go():
            async with Client(f"http://127.0.0.1:{port}{path}") as c:
                names = {x.name for x in (await c.list_tools()).tools}
                assert names == READ_TOOLS | REMOTE_WRITE_TOOLS
                assert "memory_update" not in names
                assert "memory_sync" not in names
                assert not any(k in n for n in names for k in ("delete", "purge", "archive", "forget"))
                stats = _data(await c.call_tool("memory_stats", {}))
                assert stats["read_only"] is False
                w = _data(await c.call_tool("memory_write", {"type": "fact", "title": "Remote write works",
                                                              "project": P}))
                assert w["status"] == "written"
                hof = _data(await c.call_tool("handoff_create", {"title": "Remote handoff", "next_step": "Verify",
                                                                  "project": P, "to_agent": "claude"}))
                assert hof["status"] == "submitted"
                cl = _data(await c.call_tool("handoff_claim", {"id": hof["id"]}))
                assert cl["status"] == "working"
                up = _data(await c.call_tool("handoff_update", {"id": hof["id"], "status": "completed",
                                                                 "note": "Verified over remote"}))
                assert up["status"] == "completed"
        run(go)
    finally:
        server.should_exit = True
        t.join(5)


def test_http_path_token_explicit_read_only_overrides_remote_config(tmp_path):
    from hivemind.config import load_config
    from hivemind.core import Hivemind

    h = tmp_path / "hm"
    h.mkdir()
    (h / "hivemind.toml").write_text(
        'timezone = "America/New_York"\n[retrieval]\nembedder = "hash"\nsync_interval = 0\n'
        '[remote]\nread_only = false\n',
        encoding="utf-8",
    )
    hm = Hivemind(load_config(h))
    server = build_server(hm, read_only=True, remote=True)

    async def go():
        async with Client(server) as c:
            names = {x.name for x in (await c.list_tools()).tools}
            assert names == READ_TOOLS
            stats = _data(await c.call_tool("memory_stats", {}))
            assert stats["read_only"] is True
    run(go)


class _FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _post_status(url, auth=None):
    headers = {**HDRS, **({"authorization": f"Bearer {auth}"} if auth is not None else {})}
    return httpx.post(url, json=INIT, headers=headers).status_code


def test_http_bearer_picks_up_rotated_token_without_restart(make_hm, monkeypatch):
    from hivemind import server as srv

    clock = _FakeClock()
    monkeypatch.setattr(srv, "_monotonic", clock)
    tokens = {"cur": "rotate-A-0123456789abcdef"}
    reads = []

    def provider():
        reads.append(1)
        return tokens["cur"]

    app, path = build_http_app(make_hm(), token=None, read_only=True, token_provider=provider)
    port = _free_port()
    server, t = _serve(app, port)
    try:
        url = f"http://127.0.0.1:{port}{path}"
        a, b = "rotate-A-0123456789abcdef", "rotate-B-0123456789abcdef"
        assert _post_status(url, a) == 200
        reads_before = len(reads)
        assert _post_status(url, a) == 200 and len(reads) == reads_before  # success never re-reads

        tokens["cur"] = b  # rotated on disk; the server still expects A
        assert _post_status(url, b) == 401  # inside the 5 s window: no re-read yet
        clock.now += 5
        assert _post_status(url, b) == 200  # window passed: re-read, B now accepted
        assert _post_status(url, a) == 401  # the old token is refused at once
    finally:
        server.should_exit = True
        t.join(5)


def test_http_path_token_picks_up_rotated_token_and_keeps_404s(make_hm, monkeypatch):
    from hivemind import server as srv

    clock = _FakeClock()
    monkeypatch.setattr(srv, "_monotonic", clock)
    tokens = {"cur": "pathtoken-A-1234567890abcdef"}
    app, path = build_http_app(make_hm(), token=None, path_token=True, read_only=True,
                               token_provider=lambda: tokens["cur"])
    a, b = "pathtoken-A-1234567890abcdef", "pathtoken-B-1234567890abcdef"
    assert path == f"/mcp/{a}"
    port = _free_port()
    server, t = _serve(app, port)
    try:
        base = f"http://127.0.0.1:{port}"
        assert _post_status(f"{base}{path}") == 200
        # the internal route is not reachable directly, before or after rotation
        assert httpx.post(f"{base}/mcp", json=INIT, headers=HDRS).status_code == 404
        assert httpx.post(f"{base}/mcp/{a}/extra", json=INIT, headers=HDRS).status_code == 404

        tokens["cur"] = b
        assert _post_status(f"{base}/mcp/{b}") == 401
        clock.now += 5
        assert _post_status(f"{base}/mcp/{b}") == 200
        assert _post_status(f"{base}/mcp/{a}") == 401
        assert httpx.post(f"{base}/mcp", json=INIT, headers=HDRS).status_code == 404

        async def go():
            async with Client(f"{base}/mcp/{b}") as c:
                assert {x.name for x in (await c.list_tools()).tools} == READ_TOOLS
        run(go)
    finally:
        server.should_exit = True
        t.join(5)
