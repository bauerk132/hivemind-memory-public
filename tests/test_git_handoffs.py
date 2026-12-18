import json
import subprocess
from concurrent.futures import ThreadPoolExecutor

import pytest
from mcp.client import Client
import anyio

from hivemind.errors import ConflictError, HivemindError
from hivemind.server import build_server
from test_mcp import _data


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def checkout(tmp_path):
    p = tmp_path / "repo"
    p.mkdir()
    git(p, "init")
    git(p, "config", "user.email", "test@example.invalid")
    git(p, "config", "user.name", "Synthetic")
    git(p, "remote", "add", "origin", "https://user:secret@example.invalid/team/demo.git")
    (p / "a.txt").write_text("example", encoding="utf-8")
    git(p, "add", "a.txt")
    git(p, "commit", "-m", "fixture")
    return p


def metadata(repo):
    return {"repository": "example.invalid/team/demo", "branch": git(repo, "branch", "--show-current"),
            "commit": git(repo, "rev-parse", "HEAD"), "changed_paths": ["a.txt"],
            "tests": [{"command": "pytest", "result": "passed"}], "acceptance": ["tests pass"]}


def make(hm, repo, **extra):
    return hm.create_handoff(title="synthetic", project="sample-project", from_agent="codex", next_step="review",
                             git=metadata(repo), **extra)


def claim(hm, h, repo, **kw):
    preview = hm.check_handoff(h["id"], str(repo))
    return hm.transition_handoff(h["id"], status="working", agent="codex", expected_version=preview["version"],
                                 checkout=str(repo), preview_token=preview["preview_token"], **kw)


def test_matching_and_metadata_idempotency(hm, checkout):
    h = make(hm, checkout, idempotency_key="one")
    assert make(hm, checkout, idempotency_key="one")["status"] == "duplicate"
    changed = metadata(checkout)
    changed["acceptance"] = ["different"]
    with pytest.raises(ConflictError):
        hm.create_handoff(title="synthetic", project="sample-project", from_agent="codex", next_step="review", git=changed, idempotency_key="one")
    assert hm.list_handoffs(project="sample-project")[0]["git"] == metadata(checkout)
    p = hm.check_handoff(h["id"], str(checkout))
    assert p["git"]["repository_match"] and p["git"]["commit_match"] and not p["git"]["dirty"]
    assert "secret" not in json.dumps(p) and str(checkout) not in json.dumps(p)
    assert claim(hm, h, checkout)["status"] == "working"


def test_drift_receipt_and_missing(hm, checkout, tmp_path, monkeypatch):
    h = make(hm, checkout)
    original = hm.check_handoff(h["id"], str(checkout))
    (checkout / "untracked").write_text("x")
    result = hm.transition_handoff(h["id"], status="working", agent="codex", expected_version=1,
        checkout=str(checkout), override_git=True, preview_token=original["preview_token"])
    assert result["status"] == "preflight_required" and result["git"]["dirty"]
    assert claim(hm, h, checkout)["status"] == "preflight_required"
    assert hm.check_handoff(h["id"], str(tmp_path / "none"))["git"]["status"] == "missing_repository"
    plain = tmp_path / "plain"
    plain.mkdir()
    assert hm.check_handoff(h["id"], str(plain))["git"]["status"] == "missing_repository"
    monkeypatch.setattr("hivemind.git_handoff.shutil.which", lambda _: None)
    assert hm.check_handoff(h["id"], str(checkout))["git"]["status"] == "git_unavailable"
    assert claim(hm, h, checkout, override_git=True)["status"] == "working"


def test_changed_host_branch_commit_and_concurrent_claim(hm, checkout):
    h = make(hm, checkout)
    git(checkout, "remote", "set-url", "origin", "https://elsewhere.invalid/team/demo.git")
    git(checkout, "checkout", "-b", "other")
    (checkout / "a.txt").write_text("changed")
    git(checkout, "add", "a.txt")
    git(checkout, "commit", "-m", "second")
    p = hm.check_handoff(h["id"], str(checkout))
    assert not p["git"]["repository_match"] and not p["git"]["branch_match"] and not p["git"]["commit_match"]
    def attempt(_):
        try:
            return hm.transition_handoff(h["id"], status="working", agent="codex", expected_version=1,
                checkout=str(checkout), override_git=True, preview_token=p["preview_token"])["status"]
        except ConflictError:
            return "conflict"
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, range(2))) == ["conflict", "working"]


def test_invalid_and_inbox(hm, checkout):
    bad = metadata(checkout)
    bad["changed_paths"] = ["../secret"]
    with pytest.raises(HivemindError):
        hm.create_handoff(title="x", next_step="x", git=bad)
    from hivemind.store import render_markdown
    inbox = hm.cfg.inbox_dir
    inbox.mkdir(parents=True, exist_ok=True)
    (inbox / "fixture.md").write_text(render_markdown({"title": "inbox", "project": "sample-project", "git": metadata(checkout)}, "body"), encoding="utf-8")
    hm.sync()
    assert next(x for x in hm.list_handoffs(project="sample-project") if x["title"] == "inbox")["git"] == metadata(checkout)


def test_mcp_local_and_remote(hm, checkout):
    hm.cfg.default_agent = "codex"
    async def go():
        async with Client(build_server(hm)) as c:
            h = _data(await c.call_tool("handoff_create", {"title": "mcp", "next_step": "check", "git": metadata(checkout)}))
            h = h.get("result", h)
            p = _data(await c.call_tool("handoff_check", {"id": h["id"], "checkout": str(checkout)}))
            p = p.get("result", p)
            assert p["git"]["status"] == "checked"
            out = _data(await c.call_tool("handoff_claim", {"id": h["id"], "checkout": str(checkout), "expected_version": 1, "preview_token": p["preview_token"]}))
            assert out.get("result", out)["status"] == "working"
        async with Client(build_server(hm, remote=True, read_only=False)) as c:
            private_git = metadata(checkout)
            private_git["changed_paths"] = ["odd/private-name"]
            private_git["tests"] = [{"command": "tool --arg=/unusual/local/location", "result": "https://user:password@example.invalid/private"}]
            private_git["acceptance"] = ["hidden:localpath"]
            h = hm.create_handoff(title="remote", next_step="check", from_agent="codex", git=private_git)
            fetched = _data(await c.call_tool("memory_get", {"id": h["id"]}))
            exposed = json.dumps(fetched)
            assert "private-name" not in exposed and "unusual/local" not in exposed and "password" not in exposed and "hidden:localpath" not in exposed
            p = _data(await c.call_tool("handoff_check", {"id": h["id"], "checkout": str(checkout)}))
            p = p.get("result", p)
            assert p["git"]["status"] == "local_checkout_required" and str(checkout) not in json.dumps(p)
            assert "preview_token" not in p
            out = _data(await c.call_tool("handoff_claim", {"id": h["id"], "checkout": str(checkout), "expected_version": 1, "override_git": True, "preview_token": "fake"}))
            assert out.get("result", out)["status"] == "preflight_required"
    anyio.run(go)


def test_cli_structured_handoff(home, checkout):
    from test_cli import cli
    created = cli(home, "handoff", "new", "CLI fixture", "--next-step", "review", "--git", json.dumps(metadata(checkout)))
    assert created.returncode == 0, created.stderr
    hid = json.loads(created.stdout)["id"]
    preview = cli(home, "handoff", "check", hid, "--checkout", str(checkout))
    p = json.loads(preview.stdout)
    assert p["git"]["status"] == "checked"
    result = cli(home, "handoff", "claim", hid, "--checkout", str(checkout), "--expected-version", "1",
                 "--preview-token", p["preview_token"])
    assert json.loads(result.stdout)["status"] == "working"
    bad = cli(home, "handoff", "new", "bad", "--next-step", "x", "--git", "{private")
    assert bad.returncode != 0 and "private" not in bad.stderr and "Invalid Git handoff JSON" in bad.stderr


def test_origin_matching_is_conservative(hm, checkout):
    h = make(hm, checkout)
    for origin in ("https:///team/demo.git", "https://example.invalid:8443/team/demo.git",
                   "https://example.invalid/Team/demo.git"):
        git(checkout, "remote", "set-url", "origin", origin)
        report = hm.check_handoff(h["id"], str(checkout))["git"]
        assert report["repository_match"] is False
    git(checkout, "remote", "set-url", "origin", "https://example.invalid/team/demo.git")
    report = hm.check_handoff(h["id"], str(checkout))["git"]
    assert report["actual_repository"] == report["expected_repository"]


def test_remote_manual_git_projection_and_invalid_metadata():
    from hivemind.server import _remote_value
    from hivemind.git_handoff import inspect_checkout

    manual = {"kind": "handoff", "git": {"repository": "example.invalid/team/demo",
              "acceptance": ["sensitive:localpath"]}}
    assert "sensitive:localpath" not in json.dumps(_remote_value(manual, hide_git=True))
    manual["git"]["repository"] = "/local/private"
    assert _remote_value(manual, hide_git=True)["git"] is None
    assert inspect_checkout(manual["git"], "ignored")["status"] == "inspection_failed"
