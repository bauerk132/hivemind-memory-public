import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from hivemind.config import load_config  # noqa: E402
from hivemind.core import Hivemind  # noqa: E402

NOTION_DATA_SOURCE_ID = "00000000-0000-4000-8000-000000000001"

CONFIG = """
timezone = "America/New_York"
[retrieval]
embedder = "hash"
sync_interval = 0
[projects.agentscope]
notion_project = "Agent operations"
maintainer = "claude-primary"
paths = ["{repo}"]
[projects.demo]
notion_project = "Other"
[projects.job-search]
notion_project = "Job search"
[notion]
handoff_log = "collection://{notion_id}"
[backup]
enabled = true
"""


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("HIVEMIND_AGENT", "HIVEMIND_READ_ONLY", "HIVEMIND_LLM", "HIVEMIND_EMBEDDER", "HIVEMIND_TOKEN",
              "HIVEMIND_REMOTE_TOKEN", "HIVEMIND_STRICT_EMBEDDER",
              "ANTHROPIC_API_KEY", "HIVEMIND_NOTION_TOKEN", "HIVEMIND_GMAIL_APP_PASSWORD", "CLAUDE_CODE_OAUTH_TOKEN",
              "HIVEMIND_HOOKS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HIVEMIND_NO_KEYCHAIN", "1")  # never read the developer's real keychain in tests

    # Tests must never reach the real Notion API (some sandboxes proxy it with live credentials).
    from hivemind import notion_push

    def _no_network(*a, **k):
        raise AssertionError("test tried to call the real Notion API")

    monkeypatch.setattr(notion_push, "urllib_transport", _no_network)

    # ...nor send real email, nor call a real claude / codex / opencode installed on this machine.
    from hivemind import recap

    def _no_smtp(*a, **k):
        raise AssertionError("test tried to open a real SMTP connection")

    monkeypatch.setattr(recap.smtplib, "SMTP", _no_smtp)
    monkeypatch.setattr(recap.smtplib, "SMTP_SSL", _no_smtp)
    monkeypatch.setattr(recap, "WRITERS", {k: ["hivemind-test-no-such-binary"] for k in recap.WRITERS})


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "hm"
    h.mkdir()
    repo = tmp_path / "code" / "agentscope"
    repo.mkdir(parents=True)
    (h / "hivemind.toml").write_text(CONFIG.format(repo=repo.as_posix(), notion_id=NOTION_DATA_SOURCE_ID), encoding="utf-8")
    monkeypatch.setenv("HIVEMIND_HOME", str(h))
    return h


@pytest.fixture
def make_hm(home):
    def make(**overrides):
        cfg = load_config(home)
        for k, v in overrides.items():
            setattr(cfg, k, v)
        return Hivemind(cfg)
    return make


@pytest.fixture
def hm(make_hm):
    return make_hm()
