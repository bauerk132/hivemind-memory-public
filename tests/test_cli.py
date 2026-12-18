import json
import subprocess
import sys

import pytest

P = "sample-project"


def cli(home, *args, stdin=None, env_extra=None):
    import os
    env = {**os.environ, "HIVEMIND_HOME": str(home), "HIVEMIND_EMBEDDER": "hash", "HIVEMIND_NO_KEYCHAIN": "1",
           **(env_extra or {})}
    env.pop("HIVEMIND_AGENT", None) if not (env_extra or {}).get("HIVEMIND_AGENT") else None
    return subprocess.run([sys.executable, "-m", "hivemind", *args], input=stdin, capture_output=True, text=True,
                          env=env, timeout=60)


def test_init_add_search_context(tmp_path):
    home = tmp_path / "fresh"
    r = cli(home, "init")
    assert r.returncode == 0, r.stderr
    assert (home / "hivemind.toml").exists() and (home / "AGENTS.md").exists()
    r = cli(home, "add", "gotcha", "Never run migrations on prod from a laptop", "--project", "sample-project",
            "--body", "Use the deploy job.", "--evidence", "incident 2026-09-30")
    assert json.loads(r.stdout)["status"] == "written"
    r = cli(home, "search", "migrations prod laptop", "--json")
    assert json.loads(r.stdout)[0]["agent"] == "owner"
    r = cli(home, "reindex", "--full", "--verify")
    assert r.returncode == 0 and json.loads(r.stdout)["verify"]["ok"]


def test_session_start_hook_outputs_additional_context(home, tmp_path):
    cli(home, "add", "decision", "Reviewer is a Sonnet subagent", "--project", "sample-project")
    repo = tmp_path / "code" / "sample-project"  # mapped to sample-project in conftest
    payload = json.dumps({"session_id": "s1", "cwd": str(repo / "src"), "hook_event_name": "SessionStart",
                          "source": "startup"})
    r = cli(home, "context", "--hook", stdin=payload, env_extra={"HIVEMIND_AGENT": "claude-primary"})
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)["hookSpecificOutput"]
    assert out["hookEventName"] == "SessionStart"
    assert "project: sample-project" in out["additionalContext"] and "for: claude-primary" in out["additionalContext"]
    assert len(out["additionalContext"]) <= 9500


def test_hook_never_fails(tmp_path):
    r = cli(tmp_path / "nope" / "x", "context", "--hook", stdin="not json")
    assert r.returncode == 0 and "hook skipped" in r.stderr


def test_install_rules_is_idempotent(home, tmp_path):
    target = tmp_path / "AGENTS.md"
    target.write_text("# My existing rules\n\nKeep me.\n")
    assert json.loads(cli(home, "install-rules", "--target", str(target)).stdout)[str(target)] == "added"
    assert json.loads(cli(home, "install-rules", "--target", str(target)).stdout)[str(target)] == "unchanged"
    text = target.read_text(encoding="utf-8")
    assert text.count("<!-- hivemind:start -->") == 1 and "Keep me." in text
    cdir = tmp_path / "claude2"
    cli(home, "install-rules", "--target", "claude", "--claude-dir", str(cdir))
    assert f"@{home / 'AGENTS.md'}" in (cdir / "CLAUDE.md").read_text()


def test_clients_render_with_local_paths(home, tmp_path):
    out = tmp_path / "clients"
    r = cli(home, "clients", "--write", str(out))
    assert r.returncode == 0, r.stderr
    rendered = list(out.rglob("*"))
    assert any(p.name == ".mcp.json" for p in rendered)
    for p in rendered:
        if p.is_file():
            text = p.read_text(encoding="utf-8")
            assert "{{" not in text, p
            if p.suffix == ".json":
                json.loads(text)
    from pathlib import Path
    import tomllib
    codex = tomllib.loads((out / "codex" / "config.toml").read_text())
    assert codex["mcp_servers"]["hivemind"]["env"]["HIVEMIND_AGENT"] == "codex"
    assert codex["mcp_servers"]["hivemind"]["command"] == Path(sys.executable).as_posix()
    for name, model in (("hivemind-planner", "claude-opus-5-5"), ("hivemind-advisor", "claude-sonnet-5-5"),
                        ("memory-researcher", "claude-haiku-5-5"), ("memory-scribe", "claude-haiku-5-5")):
        assert f"model: {model}" in (out / "claude-code" / "agents" / f"{name}.md").read_text()


def test_handoff_cli_flow_and_digest(home):
    r = cli(home, "handoff", "new", "Ship hivemind to codex", "--next-step", "Paste config.toml", "--to", "codex",
            "--project", P, "--stopped-at", "configs rendered")
    hid = json.loads(r.stdout)["id"]
    assert "Ship hivemind" in cli(home, "handoff", "list", "--to", "codex").stdout
    assert json.loads(cli(home, "--agent", "codex", "handoff", "claim", hid).stdout)["claimed_by"] == "codex"
    r = cli(home, "--agent", "codex", "handoff", "update", hid, "completed", "--note", "doctor all green")
    assert json.loads(r.stdout)["status"] == "completed"
    d = json.loads(cli(home, "digest", "--json").stdout)
    assert d["rows"] and d["rows"][0]["properties"]["Project"] == "Sample project"


def test_doctor_runs(home):
    r = cli(home, "doctor")
    assert "sqlite fts5" in r.stdout and "index matches files" in r.stdout


def test_serve_headless_pythonw_does_not_crash(tmp_path, monkeypatch):
    import uvicorn

    from hivemind.cli import build_parser, cmd_serve

    h = tmp_path / "hm"
    h.mkdir()
    (h / "hivemind.toml").write_text(
        'timezone = "America/New_York"\n[retrieval]\nembedder = "hash"\nsync_interval = 0\n',
        encoding="utf-8",
    )

    captured = {}

    def fake_run(app, **kwargs):
        cfg = uvicorn.Config(app, **kwargs)
        cfg.load()
        captured["kwargs"] = kwargs
        captured["app"] = app

    monkeypatch.setattr(uvicorn, "run", fake_run)
    monkeypatch.setenv("HIVEMIND_TOKEN", "headless-test-token-123456")
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)

    args = build_parser().parse_args(
        ["--home", str(h), "--agent", "chatgpt-web", "serve", "--http", "--path-token", "--read-only", "--port", "8765"]
    )
    cmd_serve(args)

    assert captured["kwargs"]["log_config"] is None
    assert captured["kwargs"]["access_log"] is False


def test_remote_default_read_only_does_not_consume_inbox_on_startup(tmp_path, monkeypatch):
    import uvicorn
    from hivemind.cli import build_parser, cmd_serve

    home = tmp_path / 'hm'
    inbox = home / 'handoffs' / 'inbox'
    inbox.mkdir(parents=True)
    note = inbox / 'plan.md'
    note.write_text('# Synthetic handoff\n\nDo work.', encoding='utf-8')
    (home / 'hivemind.toml').write_text('[retrieval]\nembedder = "hash"\n', encoding='utf-8')
    monkeypatch.setenv('HIVEMIND_TOKEN', 'test-token-abcdefghijklmnop')
    monkeypatch.setattr(uvicorn, 'run', lambda *args, **kwargs: None)
    cmd_serve(build_parser().parse_args(['--home', str(home), 'serve', '--http', '--path-token']))
    assert note.exists()


def test_path_token_rotation_does_not_print_token(tmp_path, monkeypatch, capsys):
    import uvicorn
    from hivemind import secrets
    from hivemind.cli import build_parser, cmd_serve

    home = tmp_path / 'hm'
    home.mkdir()
    (home / 'hivemind.toml').write_text('[retrieval]\nembedder = "hash"\n', encoding='utf-8')
    values = iter(['first-private-token', 'rotated-private-token', 'rotated-private-token'])
    monkeypatch.setattr(secrets, 'get_remote_token', lambda home: (next(values), 'test'))
    monkeypatch.setattr(uvicorn, 'run', lambda *args, **kwargs: None)
    cmd_serve(build_parser().parse_args(['--home', str(home), 'serve', '--http', '--path-token']))
    output = capsys.readouterr().err
    assert '/mcp/<token>' in output
    assert 'first-private-token' not in output and 'rotated-private-token' not in output


# ---------------------------------------------------------------- split tokens: main (main client) vs connector
MAIN_TOKEN = "main-token-TESTVALUE-0123456789"
REMOTE_TOKEN = "remote-token-TESTVALUE-abcdefghij"


def _free_port():
    import socket

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _stub(handler):
    """A throwaway HTTP server on 127.0.0.1; handler(path, authorization_header) -> status code."""
    import http.server
    import threading

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            # Consume the body before closing so Windows does not reset the socket.
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            status = handler(self.path, self.headers.get("Authorization"))
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_get_remote_token_prefers_remote_and_falls_back_to_http(home, monkeypatch):
    from hivemind.secrets import get_remote_token, set_secret

    assert get_remote_token(home) == (None, "missing")
    set_secret("http-token", MAIN_TOKEN, home, backend="file")
    assert get_remote_token(home) == (MAIN_TOKEN, "fallback:http-token")
    set_secret("remote-token", REMOTE_TOKEN, home, backend="file")
    assert get_remote_token(home) == (REMOTE_TOKEN, "file")
    monkeypatch.setenv("HIVEMIND_REMOTE_TOKEN", "env-remote-token-0123456789")
    assert get_remote_token(home) == ("env-remote-token-0123456789", "env:HIVEMIND_REMOTE_TOKEN")
    assert (home / 'remote-token-source').read_text().strip() == 'file'
    monkeypatch.delenv("HIVEMIND_REMOTE_TOKEN")
    assert get_remote_token(home) == (None, 'unavailable:remote-token')


def test_remote_token_keychain_failure_never_revives_shared_or_stale_file(home, monkeypatch):
    from hivemind import secrets
    class Keyring:
        failed = False
        values = {}
        def set_password(self, service, name, value):
            self.values[name] = value
        def get_password(self, service, name):
            if self.failed:
                raise RuntimeError('backend offline')
            return self.values.get(name)
    kr = Keyring()
    monkeypatch.setattr(secrets, '_keyring', lambda: kr)
    secrets.set_secret('http-token', MAIN_TOKEN, home, backend='file')
    secrets.set_secret('remote-token', 'stale-file-token', home, backend='file')
    secrets.set_secret('remote-token', REMOTE_TOKEN, home, backend='keychain')
    assert secrets.get_remote_token(home) == (REMOTE_TOKEN, 'keychain')
    kr.failed = True
    assert secrets.get_remote_token(home) == (None, 'unavailable:remote-token')
    monkeypatch.setattr(secrets, '_keyring', lambda: None)
    assert secrets.get_remote_token(home) == (None, 'unavailable:remote-token')


def test_http_token_backend_and_environment_retirement_fail_closed(home, monkeypatch):
    from hivemind import secrets
    class Keyring:
        failed = False
        values = {}
        def set_password(self, service, name, value):
            self.values[name] = value
        def get_password(self, service, name):
            if self.failed:
                raise RuntimeError('offline')
            return self.values.get(name)
    kr = Keyring()
    monkeypatch.setattr(secrets, '_keyring', lambda: kr)
    secrets.set_secret('http-token', 'stale-file-token', home, backend='file')
    secrets.set_secret('http-token', MAIN_TOKEN, home, backend='keychain')
    assert secrets.get_secret('http-token', home) == MAIN_TOKEN
    kr.failed = True
    assert secrets.get_secret('http-token', home) is None
    monkeypatch.setenv('HIVEMIND_TOKEN', 'environment-token')
    assert secrets.get_secret('http-token', home) == 'environment-token'
    assert (home / 'http-token-source').read_text().strip() == 'keychain'
    monkeypatch.delenv('HIVEMIND_TOKEN')
    kr.failed = False
    assert secrets.get_secret('http-token', home) is None


@pytest.mark.parametrize('name', ['remote-token', 'http-token'])
def test_failed_backend_switch_does_not_reactivate_previous_secret(home, monkeypatch, name):
    from hivemind import secrets
    secrets.set_secret(name, 'old-file-token', home, backend='file')
    class BrokenKeyring:
        def set_password(self, *args):
            raise RuntimeError('write failure')
        def get_password(self, *args):
            return 'old-keychain-token'
    monkeypatch.setattr(secrets, '_keyring', lambda: BrokenKeyring())
    with pytest.raises(RuntimeError):
        secrets.set_secret(name, 'new-token', home, backend='keychain')
    assert (home / f'{name}-source').read_text().strip() == 'pending'
    if name == 'remote-token':
        assert secrets.get_remote_token(home) == (None, 'unavailable:remote-token')
    else:
        assert secrets.get_secret(name, home) is None


def test_remote_rotation_refuses_environment_override(home, monkeypatch, capsys):
    from types import SimpleNamespace
    from hivemind.cli import cmd_remote
    monkeypatch.setenv('HIVEMIND_REMOTE_TOKEN', REMOTE_TOKEN)
    with pytest.raises(SystemExit, match='overrides'):
        cmd_remote(SimpleNamespace(home=str(home), rcmd='setup', rotate=True))
    assert not (home / 'secrets' / 'remote-token').exists()
    assert capsys.readouterr().out == ''


def test_bearer_cli_provider_latches_environment_override(home, monkeypatch):
    import anyio
    import httpx
    import uvicorn
    from hivemind import server
    from hivemind.cli import build_parser, cmd_serve
    from hivemind.secrets import set_secret
    set_secret('http-token', MAIN_TOKEN, home, backend='file')
    monkeypatch.setenv('HIVEMIND_TOKEN', 'env-token-value')
    clock = [0.0]
    monkeypatch.setattr(server, '_monotonic', lambda: clock[0])
    captured = {}
    monkeypatch.setattr(uvicorn, 'run', lambda app, **kwargs: captured.setdefault('app', app))
    cmd_serve(build_parser().parse_args(['--home', str(home), 'serve', '--http', '--read-only']))
    assert (home / 'http-token-source').read_text().strip() == 'file'
    assert (home / 'http-token-env-retired').exists()
    monkeypatch.delenv('HIVEMIND_TOKEN')
    clock[0] = 6.0
    async def request():
        transport = httpx.ASGITransport(app=captured['app'])
        async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
            return await client.post('/mcp', headers={'Authorization': 'Bearer ' + MAIN_TOKEN}, json={})
    assert anyio.run(request).status_code == 401


def test_remote_rotate_writes_only_remote_token(home):
    from hivemind.secrets import set_secret

    set_secret("http-token", MAIN_TOKEN, home, backend="file")
    # before rotating, the connector shares main client’s token and the output says so
    r = cli(home, "remote", "setup")
    out = json.loads(r.stdout)
    assert out["token_source"] == "fallback:http-token" and "--rotate" in out["note"]
    assert not (home / "secrets" / "remote-token").exists()

    r = cli(home, "remote", "setup", "--rotate")
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["token_source"] == "file" and "note" not in out
    assert (home / "secrets" / "remote-token").read_text(encoding="utf-8").strip() != MAIN_TOKEN
    assert (home / "secrets" / "http-token").read_text(encoding="utf-8").strip() == MAIN_TOKEN


def test_remote_setup_generates_remote_token_when_none_exists(home):
    r = cli(home, "remote", "setup")
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["token_source"] == "file"
    assert (home / "secrets" / "remote-token").exists()
    assert not (home / "secrets" / "http-token").exists()


def test_connector_server_ignores_main_token_once_split(home, monkeypatch):
    import uvicorn

    import httpx

    from hivemind.cli import build_parser, cmd_serve
    from hivemind.secrets import set_secret

    set_secret("http-token", MAIN_TOKEN, home, backend="file")
    set_secret("remote-token", REMOTE_TOKEN, home, backend="file")
    captured = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: captured.setdefault("app", app))
    import io
    monkeypatch.setattr(sys, "stderr", io.StringIO())

    cmd_serve(build_parser().parse_args(["--home", str(home), "serve", "--http", "--path-token", "--read-only"]))

    async def post(path):
        transport = httpx.ASGITransport(app=captured["app"])
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            return (await c.post(path, json={})).status_code

    import anyio
    assert anyio.run(post, f"/mcp/{MAIN_TOKEN}") == 401  # main client’s token does not open the connector
    assert anyio.run(post, "/mcp/not-the-token") == 401


def test_token_check_reports_ok_wrong_and_not_running_without_printing_tokens(home, capsys):
    from hivemind.cli import main
    from hivemind.secrets import set_secret

    set_secret("http-token", MAIN_TOKEN, home, backend="file")
    set_secret("remote-token", REMOTE_TOKEN, home, backend="file")

    def accept_both(path, auth):
        return 200 if (path == "/mcp" and auth == f"Bearer {MAIN_TOKEN}") or path == f"/mcp/{REMOTE_TOKEN}" else 401

    def run_check(*argv):
        try:
            main(["--home", str(home), "token", "check", *argv])
        except SystemExit as e:
            return e.code
        return 0

    def report(capsys_out):
        return json.loads(capsys_out.out), capsys_out.out + capsys_out.err

    # both servers accept their own token
    stub = _stub(accept_both)
    try:
        port = stub.server_address[1]
        code = run_check("--main-port", str(port), "--remote-port", str(port))
        data, text = report(capsys.readouterr())
        assert code == 0 and data["main"]["status"] == "OK" and data["connector"]["status"] == "OK"
        assert data["shared_token"] is False
        assert MAIN_TOKEN not in text and REMOTE_TOKEN not in text
    finally:
        stub.shutdown()
        stub.server_close()

    # a server that refuses every token: WRONG TOKEN
    stub = _stub(lambda path, auth: 401)
    try:
        port = stub.server_address[1]
        code = run_check("--main-port", str(port), "--remote-port", str(port))
        data, text = report(capsys.readouterr())
        assert code == 1 and data["main"]["status"] == "WRONG TOKEN" and data["connector"]["status"] == "WRONG TOKEN"
        assert "within a few seconds" in data["next_step"]
        assert MAIN_TOKEN not in text and REMOTE_TOKEN not in text
    finally:
        stub.shutdown()
        stub.server_close()

    # nothing listening: NOT RUNNING
    dead = _free_port()
    code = run_check("--main-port", str(dead), "--remote-port", str(dead))
    data, text = report(capsys.readouterr())
    assert code == 1 and data["main"]["status"] == "NOT RUNNING" and data["connector"]["status"] == "NOT RUNNING"
    assert MAIN_TOKEN not in text and REMOTE_TOKEN not in text


def test_token_check_flags_connector_still_sharing_main_token(home, capsys):
    from hivemind.cli import main
    from hivemind.secrets import set_secret

    set_secret("http-token", MAIN_TOKEN, home, backend="file")  # no remote-token yet: fallback
    stub = _stub(lambda path, auth: 200 if auth == f"Bearer {MAIN_TOKEN}" or path == f"/mcp/{MAIN_TOKEN}" else 401)
    try:
        port = stub.server_address[1]
        try:
            main(["--home", str(home), "token", "check", "--main-port", str(port), "--remote-port", str(port)])
        except SystemExit as e:
            assert e.code == 1
        data = json.loads(capsys.readouterr().out)
        assert data["shared_token"] is True and data["connector"]["token_source"] == "fallback:http-token"
        assert MAIN_TOKEN not in json.dumps(data)
    finally:
        stub.shutdown()
        stub.server_close()


def test_token_copy_uses_clipboard_and_never_prints_the_token(home, monkeypatch, capsys):
    from hivemind import cli
    from hivemind.cli import main
    from hivemind.secrets import set_secret

    set_secret("http-token", MAIN_TOKEN, home, backend="file")
    set_secret("remote-token", REMOTE_TOKEN, home, backend="file")
    copied = []
    monkeypatch.setattr(cli, "_copy_to_clipboard", copied.append)
    monkeypatch.setattr(cli, "_tailscale", lambda: (None, "box.example.ts.net"))

    main(["--home", str(home), "token", "copy", "main"])
    out = capsys.readouterr()
    assert copied == [MAIN_TOKEN]
    assert json.loads(out.out) == {"copied": "main", "source": "file"}
    assert MAIN_TOKEN not in out.out + out.err

    main(["--home", str(home), "token", "copy", "connector"])
    out = capsys.readouterr()
    assert copied[-1] == f"https://box.example.ts.net/mcp/{REMOTE_TOKEN}"
    assert json.loads(out.out) == {"copied": "connector", "source": "file"}
    assert REMOTE_TOKEN not in out.out + out.err


def test_token_copy_without_clipboard_tool_fails_without_echoing(home, monkeypatch, capsys):
    from hivemind import cli
    from hivemind.cli import main
    from hivemind.errors import HivemindError
    from hivemind.secrets import set_secret

    set_secret("http-token", MAIN_TOKEN, home, backend="file")
    monkeypatch.setattr(cli, "_clipboard_command", lambda: None)
    with pytest.raises(HivemindError):
        cli._copy_to_clipboard(MAIN_TOKEN)
    with pytest.raises(SystemExit) as exc:
        main(["--home", str(home), "token", "copy", "main"])
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert "nothing copied" in captured.err.lower()
    assert MAIN_TOKEN not in captured.out + captured.err
