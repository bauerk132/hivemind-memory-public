"""Previews must never initialize or mutate the live store."""

import json
import pytest

from test_cli import cli

from hivemind.nightly import run_nightly


def snapshot(home):
    return {p.relative_to(home): p.read_bytes() if p.is_file() else None for p in home.rglob("*")}


def test_nightly_preview_on_uninitialized_home(tmp_path):
    home = tmp_path / "new"
    result = cli(home, "nightly", "--dry-run", "--json")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["dry_run"]
    assert not home.exists()


def test_nightly_preview_reports_inbox_without_side_effects(home):
    inbox = home / "handoffs" / "inbox"
    inbox.mkdir(parents=True)
    (inbox / "note.md").write_text("# Build Orchid\n\nRun the test suite")
    (home / "memory").mkdir()
    (home / "memory" / "idea.md").write_text("# Planned work")
    before = snapshot(home)
    result = cli(home, "nightly", "--dry-run", "--json")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["steps"][0]["data"]["ingested"] == 1
    assert snapshot(home) == before


def test_rule_preview_writes_neither_protocol_nor_client(tmp_path):
    home = tmp_path / "new"
    target = tmp_path / "client" / "AGENTS.md"
    result = cli(home, "install-rules", "--target", str(target), "--dry-run")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)[str(target)] == "would write"
    assert not target.parent.exists() and not home.exists()


@pytest.mark.parametrize("notion_enabled", [False, True])
def test_nightly_locks_before_state_read_through_checkpoint(hm, monkeypatch, notion_enabled):
    from pathlib import Path

    from hivemind import nightly
    from hivemind.errors import HivemindError
    from test_nightly import FakeNotion, client

    log = hm.cfg.home / "log"
    state, lock = log / "nightly-state.json", log / "nightly.lock"
    state.write_text("{}")
    read_text, write = Path.read_text, nightly.atomic_write
    observed = []

    def held():
        with pytest.raises(HivemindError, match="lock"):
            with nightly._Lock(lock):
                pass
        return True

    def check_read(path, *args, **kwargs):
        if path == state:
            observed.append(("read", held()))
        return read_text(path, *args, **kwargs)

    def check_write(path, text):
        if path == state:
            observed.append(("write", held()))
        return write(path, text)

    monkeypatch.setattr(Path, "read_text", check_read)
    monkeypatch.setattr(nightly, "atomic_write", check_write)
    skip = {"maintainer", "backup", "email"}
    if not notion_enabled:
        skip.add("notion")
    assert run_nightly(hm, skip=skip, client=client(FakeNotion()) if notion_enabled else None)["ok"]
    assert observed == [("read", True)] + [("write", True)] * (2 if notion_enabled else 1)
    assert lock.exists()  # persistent SQLite lock file; OS releases the lock, never delete it


def test_nightly_skip_and_backfill_preserve_delivery_cursor(hm):
    from datetime import date

    from test_nightly import FakeNotion, client

    state = hm.cfg.home / "log" / "nightly-state.json"
    state.write_text(json.dumps({"last_report_date": "2026-10-12"}))
    skip = {"maintainer", "backup", "email"}
    run_nightly(hm, day=date(2026, 10, 13), skip=skip | {"notion"})
    run_nightly(hm, day=date(2026, 10, 14), skip=skip)
    saved = json.loads(state.read_text())
    assert saved["last_local_report_date"] == "2026-10-14"
    assert saved["last_report_date"] == "2026-10-12"
    fake = FakeNotion()
    result = run_nightly(hm, day=date(2026, 10, 15), skip=skip, client=client(fake))
    assert result["ok"] and result["days"] == ["2026-10-13", "2026-10-14", "2026-10-15"]
    run_nightly(hm, day=date(2026, 10, 11), skip=skip, client=client(fake))
    saved = json.loads(state.read_text())
    assert saved["last_local_report_date"] == saved["last_report_date"] == "2026-10-15"
