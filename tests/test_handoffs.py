import pytest

from hivemind.errors import ConflictError, HivemindError, PermissionDenied

P = "sample-project"


def _h(hm, **kw):
    base = dict(title="Finish TASK-005", project=P, to_agent="claude", from_agent="codex",
                goal="Auth tests green", done="Wrote fixtures", stopped_at="tests/auth/test_login.py::test_expired",
                next_step="Fix token expiry check in auth/session.py", acceptance="pytest tests/auth passes")
    base.update(kw)
    return hm.create_handoff(**base)


def test_full_lifecycle_and_history(hm):
    h = _h(hm)
    assert h["status"] == "submitted"
    hm.transition_handoff(h["id"], status="working", agent="claude-secondary")
    hm.transition_handoff(h["id"], status="input-required", agent="claude-secondary", note="Need the staging DB url")
    hm.transition_handoff(h["id"], status="working", agent="claude-secondary")
    done = hm.transition_handoff(h["id"], status="completed", agent="claude-secondary",
                                 note="Fixed in commit 9ab12f; 14 passed")
    assert done["status"] == "completed" and done["version"] == 5
    doc = hm.get(h["id"])
    assert [x["status"] for x in doc["meta"]["history"]] == ["submitted", "working", "input-required", "working",
                                                             "completed"]
    assert "commit 9ab12f" in doc["body"]
    with pytest.raises(ConflictError):  # closed is closed
        hm.transition_handoff(h["id"], status="working", agent="codex")


def test_notes_required_and_claim_rules(hm):
    h = _h(hm)
    with pytest.raises(HivemindError):
        hm.transition_handoff(h["id"], status="rejected", agent="claude-primary")
    hm.transition_handoff(h["id"], status="working", agent="claude-primary")
    with pytest.raises(PermissionDenied):
        hm.transition_handoff(h["id"], status="completed", agent="codex", note="not mine")
    hm.transition_handoff(h["id"], status="submitted", agent="claude-primary")  # release
    assert "claimed_by" not in hm.get(h["id"])["meta"]
    hm.transition_handoff(h["id"], status="working", agent="opencode")
    hm.transition_handoff(h["id"], status="canceled", agent="owner")  # the operator can always step in


def test_expected_version_guard(hm):
    h = _h(hm)
    with pytest.raises(ConflictError):
        hm.transition_handoff(h["id"], status="working", agent="codex", expected_version=7)


def test_visibility_family_and_any(hm):
    _h(hm, title="for claude family", to_agent="claude")
    _h(hm, title="for anyone", to_agent="any")
    _h(hm, title="for codex only", to_agent="codex", from_agent="opencode")
    mine = {h["title"] for h in hm.list_handoffs(to_agent="claude-secondary")}
    assert mine == {"for claude family", "for anyone"}
    ctx = hm.context("", project=P, agent="claude-primary")["markdown"]
    assert "for claude family" in ctx and "for codex only" not in ctx


def test_handoff_needs_goal_or_next_step(hm):
    with pytest.raises(HivemindError):
        hm.create_handoff(title="vague", project=P, from_agent="codex")


def test_unknown_agent_rejected_but_suffixes_ok(hm):
    with pytest.raises(PermissionDenied):
        hm.write_memory(type="fact", title="x", project=P, agent="mallory")
    assert hm.write_memory(type="fact", title="ok", project=P, agent="chatgpt-desktop")["status"] == "written"
    assert hm.write_memory(type="fact", title="ok2", project=P, agent="adk:support-bot")["status"] == "written"


def test_strict_projects(make_hm):
    hm = make_hm(strict_projects=True)
    with pytest.raises(PermissionDenied):
        hm.write_memory(type="fact", title="x", project="random-new-thing", agent="codex")
    assert hm.write_memory(type="fact", title="x", project=P, agent="codex")["status"] == "written"


def test_read_only_blocks_writes(make_hm):
    hm = make_hm(read_only=True)
    with pytest.raises(PermissionDenied):
        hm.write_memory(type="fact", title="x", project=P, agent="codex")


def test_ownership_on_update(hm):
    w = hm.write_memory(type="fact", title="Port is 8080", project=P, agent="codex")
    with pytest.raises(PermissionDenied):
        hm.update_memory(w["id"], expected_version=1, agent="opencode", body="Port is 9090")
    # the project maintainer may tidy it; the operator always may
    assert hm.update_memory(w["id"], expected_version=1, agent="claude-primary", importance=4)["version"] == 2
    assert hm.update_memory(w["id"], expected_version=2, agent="owner", body="Port is 8081")["version"] == 3
    with pytest.raises(PermissionDenied):  # archiving someone else's memory hides it: also owner-only
        hm.update_memory(w["id"], expected_version=3, agent="opencode", status="archived")
    assert hm.update_memory(w["id"], expected_version=3, agent="codex", status="archived")["version"] == 4
    assert w["id"] not in [h["id"] for h in hm.search("port", project=P)]


def test_only_owner_override_for_other_claimant(hm):
    h = _h(hm)
    hm.transition_handoff(h["id"], status="working", agent="claude-primary")
    with pytest.raises(PermissionDenied):
        hm.transition_handoff(h["id"], status="canceled", agent="codex")
    hm.cfg.strict_agents = False
    with pytest.raises(PermissionDenied):
        hm.transition_handoff(h["id"], status="canceled", agent="unrecognized-human")
    assert hm.get(h["id"])["meta"]["status"] == "working"
    assert hm.transition_handoff(h["id"], status="canceled", agent="owner")["status"] == "canceled"
