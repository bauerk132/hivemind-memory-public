import json

import pytest

from hivemind.config import load_config
from hivemind.consolidate import apply_proposal, consolidate
from hivemind.core import Hivemind
from hivemind.errors import PermissionDenied
from hivemind.llm import LLM

P = "sample-project"


class FakeAnthropic:
    """Stands in for the Messages API; answers by model so we can assert routing."""

    def __init__(self, verdicts=("approve",)):
        self.calls, self.verdicts = [], list(verdicts)

    def __call__(self, payload):
        model = payload["model"]
        self.calls.append(model)
        prompt = payload["messages"][0]["content"]
        if "haiku" in model:
            text = "- TASK-004 accepted in round 4"
        elif "opus" in model:
            ids = [line.split()[1] for line in prompt.splitlines() if line.startswith("### mem_")]
            text = json.dumps({"summary_markdown": f"Sample project: TASK-004 accepted [{ids[0]}].",
                               "supersede": [{"id": ids[-1], "reason": "covered by summary"},
                                             {"id": "mem_bogus", "reason": "hallucinated id"}],
                               "new_memories": [{"type": "decision", "title": "Keep G2 reviewer on Sonnet",
                                                 "body": "From episodes."},
                                                {"type": "summary", "title": "sneaky second summary"}],
                               "open_questions": []})
        else:
            v = self.verdicts.pop(0) if self.verdicts else "approve"
            text = json.dumps({"verdict": v, "issues": [] if v == "approve" else ["unsupported claim"],
                               "must_fix": [] if v == "approve" else ["cite ids"]})
        return {"content": [{"type": "text", "text": text}]}


def _hm(home, fake):
    cfg = load_config(home)
    cfg.llm_enabled = True
    return Hivemind(cfg, llm=LLM(cfg, transport=fake))


def _seed(hm):
    hm.write_memory(type="episode", title="TASK-004 round 3", project=P, agent="claude-primary", body="Retry fix landed.")
    hm.write_memory(type="episode", title="TASK-004 round 4", project=P, agent="claude-primary", body="Accepted.")
    return hm.write_memory(type="gotcha", title="Reviewer needs fresh context", project=P, agent="codex",
                           body="Spawn a new subagent each round.")


def test_haiku_compress_opus_plan_sonnet_review_then_apply(home):
    fake = FakeAnthropic(verdicts=("revise", "approve"))
    hm = _hm(home, fake)
    _seed(hm)
    prop = consolidate(hm, P, agent="claude-primary")
    assert prop["verdict"] == "approve"
    assert fake.calls == ["claude-haiku-5-5", "claude-opus-5-5", "claude-sonnet-5-5", "claude-opus-5-5",
                          "claude-sonnet-5-5"]
    with pytest.raises(PermissionDenied):  # proposals are human/maintainer-gated
        apply_proposal(hm, prop["proposal_id"], agent="codex")
    res = apply_proposal(hm, prop["proposal_id"], agent="claude-primary")
    summ = hm.get(res["summary_id"])
    assert summ["meta"]["type"] == "summary" and summ["meta"]["model"] == "claude-opus-5-5"
    assert len(res["new_memories"]) == 1  # the 'summary' new_memory was filtered out
    assert len(res["superseded"]) == 1  # the hallucinated id was dropped
    ctx = hm.context("sample-project status", project=P, agent="codex")["markdown"]
    assert "Project summary" in ctx and res["summary_id"] in ctx


def test_rejected_proposal_needs_force(home):
    hm = _hm(home, FakeAnthropic(verdicts=("reject",)))
    _seed(hm)
    prop = consolidate(hm, P, agent="owner")
    with pytest.raises(PermissionDenied):
        apply_proposal(hm, prop["proposal_id"], agent="owner")
    assert apply_proposal(hm, prop["proposal_id"], agent="owner", force=True)["summary_id"]


def test_llm_features_use_haiku(home):
    fake = FakeAnthropic()
    cfg = load_config(home)
    cfg.llm_enabled = True
    cfg.features.update(rerank=True, query_expansion=True)
    hm = Hivemind(cfg, llm=LLM(cfg, transport=fake))
    for i in range(4):
        hm.write_memory(type="fact", title=f"Deploy fact {i}", project=P, agent="codex", body="deploy step")
    fake.calls.clear()
    hm.search("deploy", project=P)
    assert fake.calls and set(fake.calls) == {"claude-haiku-5-5"}
