"""Independent HiveMind regression checks. Run with the repository's src on PYTHONPATH.

Regression cases reproduced on v0.2.5.
All files are temporary. No remote services or model downloads are used.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from threading import Barrier

import pytest

from hivemind import core
from hivemind.backup import make_snapshot, restore
from hivemind.changes import day_changes
from hivemind.config import Config, Source
from hivemind.core import Hivemind
from hivemind.embed import HashEmbedder
from hivemind.errors import ConflictError, HivemindError
from hivemind.nightly import run_nightly


@pytest.fixture
def hm(tmp_path, monkeypatch):
    monkeypatch.setenv("HIVEMIND_NO_KEYCHAIN", "1")
    cfg = Config(home=tmp_path / "store", default_agent="codex", sync_interval=3600)
    cfg.projects["demo"] = {"maintainer": "codex"}
    return Hivemind(cfg)


def fact(hm, title="Orchid", **kwargs):
    return hm.write_memory(type="fact", title=title, project="demo", **kwargs)


def test_invalid_restore_keeps_original_in_place(hm, tmp_path):
    old = fact(hm)
    with pytest.raises(HivemindError):
        restore(hm.cfg, tmp_path / "missing.zip", force=True)
    assert Path(old["path"]).is_file()


def test_restore_to_another_home_preserves_ids_after_first_reindex(hm, tmp_path):
    old = fact(hm)
    archive = tmp_path / "backup.zip"
    make_snapshot(hm.cfg, archive)
    new_cfg = Config(home=tmp_path / "restored")
    restore(new_cfg, archive)
    loaded = Hivemind(new_cfg, auto_sync=False)
    stats = loaded.sync(force=True)
    assert loaded.index.doc(old["id"]) is not None, stats


def test_two_concurrent_retries_create_one_handoff(hm, monkeypatch):
    clients = [hm, Hivemind(hm.cfg)]
    gate = Barrier(2, timeout=5)
    # Pause both clients after their initial lookups, before either saves.
    for client in clients:
        original = client._chunks

        def gated(*args, build=original):
            chunks = build(*args)
            gate.wait()
            return chunks

        monkeypatch.setattr(client, "_chunks", gated)

    def submit(client):
        return client.create_handoff(title="Orchid", next_step="Check build",
                                     idempotency_key="build:1")["id"]

    with ThreadPoolExecutor(2) as workers:
        ids = list(workers.map(submit, clients))
    assert len(set(ids)) == 1


def test_replacement_preserves_an_intervening_edit(hm, monkeypatch):
    old = fact(hm, body="original")
    editor = Hivemind(hm.cfg)
    original = hm._chunks

    def edit_during_embedding(*args):
        editor.update_memory(old["id"], expected_version=1, body="new evidence")
        return original(*args)

    monkeypatch.setattr(hm, "_chunks", edit_during_embedding)
    try:
        fact(hm, "Orchid replacement", supersedes=[old["id"]])
    except ConflictError:
        pass
    assert hm.get(old["id"])["body"] == "new evidence"


def test_failed_embedding_does_not_silently_advance_version(hm, monkeypatch):
    old = fact(hm)

    def unavailable(*args, **kwargs):
        raise HivemindError("offline")

    monkeypatch.setattr(hm.embedder, "embed", unavailable)
    with pytest.raises(HivemindError):
        hm.update_memory(old["id"], expected_version=1, body="new evidence")
    disk = hm.get(old["id"])["meta"]["version"]
    sql = hm.index.doc(old["id"])["version"]
    assert disk == sql == 1


def test_interrupted_embedder_change_retries_remaining_work(hm, monkeypatch):
    fact(hm)
    new = HashEmbedder(dim=256)
    hm.embedder = new

    def unavailable(*args, **kwargs):
        raise HivemindError("offline")

    with monkeypatch.context() as m:
        m.setattr(new, "embed", unavailable)
        assert hm.sync()["errors"]
    hm.sync()
    assert hm.index.vectors()[2].shape[1] == new.dim


def test_source_search_hit_can_be_opened(hm, tmp_path):
    src = tmp_path / "repo"
    src.mkdir()
    (src / "plan.md").write_text("# Orchid deployment\n\nShip on Monday.")
    hm.cfg.sources.append(Source("notes", src, "demo"))
    hm.sync()
    hit = hm.search("Orchid deployment")[0]
    assert "Ship on Monday" in hm.get(hit["id"])["body"]


def test_dry_run_does_not_consume_inbox(hm):
    note = hm.cfg.inbox_dir / "plan.md"
    note.write_text("# Orchid deployment\n\nShip on Monday.")
    run_nightly(hm, dry_run=True)
    assert note.exists()


def test_human_edit_invalidates_stale_version(hm):
    old = fact(hm, body="original")
    path = Path(old["path"])
    path.write_text(path.read_text().replace("original", "edited by hand"))
    hm.sync(force=True)
    try:
        hm.update_memory(old["id"], expected_version=1, body="stale client")
    except ConflictError:
        pass
    assert hm.get(old["id"])["body"] == "edited by hand"


def test_context_obeys_its_own_estimated_budget(hm):
    for i in range(8):
        hm.write_memory(type="preference", title=f"Rule {i}", body="Orchid " * 50)
    result = hm.context("deploy", budget_tokens=300)
    assert result["tokens"] <= 300


def test_context_filters_for_recipient_before_limiting(hm):
    for i in range(50):
        hm.create_handoff(title=f"Other {i}", next_step="Build", priority="P1",
                          from_agent="opencode", to_agent="claude")
    mine = hm.create_handoff(title="My work", next_step="Test", priority="P2",
                             from_agent="opencode", to_agent="codex")
    assert mine["id"] in hm.context("", agent="codex")["ids"]


def test_later_edit_does_not_erase_yesterdays_activity(hm, monkeypatch):
    monkeypatch.setattr(core, "now_iso", lambda: "2026-11-10T20:00:00Z")
    old = fact(hm)
    day = date(2026, 11, 10)
    assert day_changes(hm, day)["demo"]["new"]["fact"]
    monkeypatch.setattr(core, "now_iso", lambda: "2026-11-11T20:00:00Z")
    hm.update_memory(old["id"], expected_version=1, body="new evidence")
    assert day_changes(hm, day).get("demo", {}).get("new", {}).get("fact")


def test_only_one_active_summary_per_project(hm):
    hm.write_memory(type="summary", project="demo", title="Monday")
    try:
        hm.write_memory(type="summary", project="demo", title="Tuesday")
    except HivemindError:
        pass
    assert len(hm.index.docs("type='summary' AND project='demo' AND status='active'")) == 1


def test_verify_detects_missing_search_entries(hm):
    fact(hm)
    # Simulate a missing derived search entry in an isolated test index.
    with hm.index.transaction():
        hm.index.db.execute("DELETE FROM chunks_fts")
    assert not hm.verify_index()["ok"]


def test_failed_replacement_leaves_an_active_original(hm, monkeypatch):
    old = fact(hm)
    original = core.atomic_write

    def fail_new_file(path, text):
        if path != Path(old["path"]):
            raise OSError("simulated failure writing replacement")
        return original(path, text)

    monkeypatch.setattr(core, "atomic_write", fail_new_file)
    with pytest.raises(OSError):
        fact(hm, "Orchid rewrite", supersedes=[old["id"]])
    hm.sync(force=True)
    assert hm.get(old["id"])["meta"]["status"] == "active"


def test_stale_proposal_cannot_retire_revised_evidence(hm):
    from hivemind.consolidate import apply_proposal, consolidate

    old = fact(hm)

    class Planner:
        enabled = True

        def json(self, role, *args, **kwargs):
            if role == "advisor":
                return {"verdict": "approve"}
            return {"summary_markdown": "Orchid",
                    "supersede": [{"id": old["id"], "reason": "included"}]}

    hm.llm = Planner()
    proposal = consolidate(hm, "demo")
    hm.update_memory(old["id"], expected_version=1, body="Corrected after review")
    try:
        apply_proposal(hm, proposal["proposal_id"])
    except HivemindError:
        pass
    assert hm.get(old["id"])["meta"]["status"] == "active"


def test_unchanged_source_passes_file_verification(hm, tmp_path):
    src = tmp_path / "repo"
    src.mkdir()
    (src / "plan.md").write_text("# Orchid deployment\n\nShip on Monday.")
    hm.cfg.sources.append(Source("notes", src, "demo"))
    assert not hm.sync()["errors"]
    assert hm.verify_index()["ok"]


def test_install_rules_preview_preserves_protocol(hm, tmp_path):
    from argparse import Namespace
    from hivemind.cli import cmd_install_rules

    protocol = hm.cfg.home / "AGENTS.md"
    protocol.write_text("Local instructions")
    cmd_install_rules(Namespace(home=hm.cfg.home, target=[str(tmp_path / "client.md")],
                                dry_run=True))
    assert protocol.read_text() == "Local instructions"
