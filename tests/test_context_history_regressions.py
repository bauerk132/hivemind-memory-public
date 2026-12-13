from datetime import date

from hivemind import core
from hivemind.changes import day_changes
from hivemind.safety import UNTRUSTED_BANNER


def test_context_reserves_evidence_and_counts_omissions(hm):
    for i in range(8):
        hm.write_memory(type="preference", title=f"Preference {i}", agent="codex", body="rules " * 100)
    fact = hm.write_memory(
        type="fact", title="Orchid deployment", agent="codex", body="Orchid uses blue deployment"
    )
    ctx = hm.context("Orchid deployment", budget_tokens=300)
    assert ctx["tokens"] <= 300
    assert UNTRUSTED_BANNER in ctx["markdown"]
    assert fact["id"] in ctx["ids"] and fact["id"] in ctx["markdown"]
    assert ctx["omitted"]["preferences"] > 0


def test_context_includes_later_matching_handoff(hm):
    for i in range(51):
        hm.create_handoff(
            title=f"Other {i}", next_step="Build", priority="P1", from_agent="opencode", to_agent="claude"
        )
    mine = hm.create_handoff(
        title="Mine", next_step="Test", priority="P2", from_agent="opencode", to_agent="codex"
    )
    result = hm.context("", agent="codex")
    assert mine["id"] in result["ids"]
    assert result["handoffs_waiting"] == 1


def test_history_uses_creation_and_transition_dates_and_actors(hm, monkeypatch):
    monkeypatch.setattr(core, "now_iso", lambda: "2026-11-10T20:00:00Z")
    fact = hm.write_memory(type="fact", project="demo", agent="codex", title="Original")
    handoff = hm.create_handoff(
        title="Work", project="demo", from_agent="codex", to_agent="claude", next_step="Test"
    )
    monkeypatch.setattr(core, "now_iso", lambda: "2026-11-11T20:00:00Z")
    hm.update_memory(fact["id"], agent="codex", expected_version=1, title="Current")
    hm.transition_handoff(handoff["id"], status="working", agent="claude-primary")
    hm.transition_handoff(handoff["id"], status="completed", agent="claude-primary", note="Done")
    first = day_changes(hm, date(2026, 11, 10))["demo"]
    second = day_changes(hm, date(2026, 11, 11))["demo"]
    assert first["new"]["fact"][0]["current_title"]
    assert len(first["handoffs_opened"]) == 1 and not first["handoffs_completed"]
    assert len(second["handoffs_completed"]) == 1
    assert second["handoffs_completed"][0]["agent"] == hm.cfg.agent_label("claude-primary")


def test_digest_uses_intermediate_history_and_actor(hm, monkeypatch):
    monkeypatch.setattr(core, "now_iso", lambda: "2026-11-10T20:00:00Z")
    handoff = hm.create_handoff(
        title="Work", project="demo", from_agent="codex", to_agent="claude", next_step="Test"
    )
    monkeypatch.setattr(core, "now_iso", lambda: "2026-11-11T20:00:00Z")
    hm.transition_handoff(handoff["id"], status="working", agent="claude-primary")
    hm.transition_handoff(handoff["id"], status="input-required", agent="claude-primary", note="Need input")
    monkeypatch.setattr(core, "now_iso", lambda: "2026-11-12T20:00:00Z")
    hm.transition_handoff(handoff["id"], status="working", agent="claude-primary")
    hm.transition_handoff(handoff["id"], status="completed", agent="claude-primary", note="Done")
    first = hm.digest("2026-11-10")["rows"]
    second = hm.digest("2026-11-11")["rows"]
    third = hm.digest("2026-11-12")["rows"]
    assert first[0]["agent_label"] == hm.cfg.agent_label("codex")
    assert second[0]["agent_label"] == hm.cfg.agent_label("claude-primary")
    assert "input-required" in second[0]["properties"]["What was done"]
    assert third[0]["agent_label"] == hm.cfg.agent_label("claude-primary")
    assert "completed" in third[0]["properties"]["What was done"]


def test_context_limits_file_reads_and_preserves_ids_at_cutoff(hm, monkeypatch):
    for i in range(14):
        hm.write_memory(type="preference", title=f"Rule {i}", agent="codex", body="rules " * 50)
    for i in range(14):
        hm.create_handoff(title=f"Task {i}", next_step="Test", from_agent="opencode", to_agent="codex")
    reads = []
    original = core.read_doc

    def counted(path):
        reads.append(path)
        return original(path)

    monkeypatch.setattr(core, "read_doc", counted)
    # Avoid the sync's file scans so this measures context assembly.
    monkeypatch.setattr(hm, "maybe_sync", lambda: None)
    result = hm.context("", agent="codex", budget_tokens=150)
    assert len(reads) <= 18
    assert result["tokens"] <= 150
    assert all(doc_id in result["markdown"] for doc_id in result["ids"])
    assert result["handoffs_waiting"] == 14


def test_digest_replacement_credits_only_successor_author(hm, monkeypatch):
    monkeypatch.setattr(core, "now_iso", lambda: "2026-11-10T20:00:00Z")
    old = hm.write_memory(type="decision", project="demo", agent="codex", title="First")
    monkeypatch.setattr(core, "now_iso", lambda: "2026-11-11T20:00:00Z")
    hm.write_memory(type="decision", project="demo", agent="opencode", title="Second", supersedes=[old["id"]])
    assert [r["agent_label"] for r in hm.digest("2026-11-11")["rows"]] == [hm.cfg.agent_label("opencode")]
    assert [r["agent_label"] for r in hm.digest("2026-11-10")["rows"]] == [hm.cfg.agent_label("codex")]


def test_intermediate_edits_survive_a_later_revision_and_rebuild(hm, monkeypatch):
    monkeypatch.setattr(core, "now_iso", lambda: "2026-11-10T20:00:00Z")
    item = hm.write_memory(type="fact", project="agentscope", agent="codex", title="First")
    monkeypatch.setattr(core, "now_iso", lambda: "2026-11-11T20:00:00Z")
    hm.update_memory(item["id"], agent="claude-primary", expected_version=1, title="Second")
    monkeypatch.setattr(core, "now_iso", lambda: "2026-11-12T20:00:00Z")
    hm.update_memory(item["id"], agent="codex", expected_version=2, title="Third")
    assert not hm.sync(force=True)["errors"]
    changes = day_changes(hm, date(2026, 11, 11))["agentscope"]
    assert not changes["new"]
    assert changes["revisions"][0]["version"] == 2
    assert changes["revisions"][0]["agent"] == hm.cfg.agent_label("claude-primary")
    assert hm.digest("2026-11-11")["rows"][0]["agent_label"] == hm.cfg.agent_label("claude-primary")


def test_context_keeps_one_handoff_and_summary_with_many_search_hits(hm):
    project = "agentscope"
    for i in range(12):
        hm.write_memory(
            type="episode", project=project, title=f"Orchid {i}", agent="codex", body="Orchid work " * 80
        )
    handoff = hm.create_handoff(
        title="Review", project=project, from_agent="opencode", to_agent="codex", next_step="Inspect"
    )
    summary = hm.write_memory(
        type="summary", project=project, title="Overview", body="Status " * 80, agent="claude-primary"
    )
    result = hm.context("Orchid work", project=project, agent="codex", budget_tokens=500)
    assert result["tokens"] <= 500
    assert handoff["id"] in result["ids"] and summary["id"] in result["ids"]
    assert "Relevant memories" in result["markdown"] and result["omitted"]["memories"]
