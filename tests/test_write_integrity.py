import base64
import hashlib
import json
from pathlib import Path

import pytest

from hivemind.errors import ConflictError
from hivemind.journal import recover
from hivemind.store import atomic_write


def test_recovery_restores_interrupted_replacement(hm):
    old = hm.write_memory(type="fact", project="demo", agent="owner", title="old", body="evidence")
    path = Path(old["path"])
    before = path.read_bytes()
    after = b"partial replacement"
    journal = hm.cfg.db_path.parent / ".write-journal" / "test.json"
    atomic_write(
        journal,
        json.dumps(
            {
                "id": "interrupted",
                "files": [
                    {
                        "path": str(path),
                        "before": base64.b64encode(before).decode(),
                        "after_hash": hashlib.sha256(after).hexdigest(),
                    }
                ],
            }
        ),
    )
    path.write_bytes(after)
    with hm.index.transaction():
        recover(hm.cfg, hm.index)
    assert path.read_bytes() == before
    assert not journal.exists()


def test_recovery_preserves_intervening_human_edit(hm):
    old = hm.write_memory(type="fact", project="demo", agent="owner", title="old")
    path = Path(old["path"])
    before = path.read_bytes()
    journal = hm.cfg.db_path.parent / ".write-journal" / "test.json"
    atomic_write(
        journal,
        json.dumps(
            {
                "id": "interrupted",
                "files": [
                    {
                        "path": str(path),
                        "before": base64.b64encode(before).decode(),
                        "after_hash": hashlib.sha256(b"partial").hexdigest(),
                    }
                ],
            }
        ),
    )
    path.write_text("human edit")
    with pytest.raises(ConflictError), hm.index.transaction():
        recover(hm.cfg, hm.index)
    assert path.read_text() == "human edit"
    assert journal.exists()


def test_consolidation_failure_rolls_back_all_files(hm, monkeypatch):
    from hivemind.consolidate import apply_proposal, consolidate

    old = hm.write_memory(type="fact", project="demo", agent="owner", title="old")

    class Planner:
        enabled = True

        def json(self, role, *args, **kwargs):
            if role == "advisor":
                return {"verdict": "approve"}
            return {
                "summary_markdown": "summary",
                "supersede": [{"id": old["id"], "reason": "included"}],
                "new_memories": [{"type": "fact", "title": "new", "body": "body"}],
            }

    hm.llm = Planner()
    proposal = consolidate(hm, "demo", agent="owner")
    original = hm.write_memory
    before = hm.cfg.log_path.read_bytes()

    def fail_second(**kwargs):
        if kwargs["type"] == "fact":
            raise RuntimeError("simulated interruption")
        return original(**kwargs)

    monkeypatch.setattr(hm, "write_memory", fail_second)
    with pytest.raises(RuntimeError):
        apply_proposal(hm, proposal["proposal_id"], agent="owner")
    assert hm.get(old["id"])["meta"]["status"] == "active"
    assert not hm.index.docs("type='summary' AND status='active' AND project=?", ("demo",))
    assert not list(hm.cfg.memory_dir.glob("demo/summary/*.md"))
    assert hm.cfg.log_path.read_bytes() == before


def test_consolidation_reviews_summary_outside_document_limit(hm, monkeypatch):
    from hivemind.consolidate import consolidate
    from hivemind.store import read_doc

    summary = hm.write_memory(
        type="summary", project="demo", agent="owner", title="old summary", body="prior context"
    )
    fact = hm.write_memory(type="fact", project="demo", agent="owner", title="new fact")
    original = hm.index.docs

    def limited(where="1=1", params=(), order="updated DESC", limit=None):
        rows = original(where, params, order, limit=None)
        if limit is not None:
            return [r for r in rows if r["id"] == fact["id"]]
        return rows

    monkeypatch.setattr(hm.index, "docs", limited)

    class Planner:
        enabled = True
        prompts = []

        def json(self, role, system, prompt, **kwargs):
            self.prompts.append(prompt)
            return {"verdict": "approve"} if role == "advisor" else {"summary_markdown": "updated"}

    hm.llm = Planner()
    proposal = consolidate(hm, "demo", agent="owner", max_docs=1)
    doc = read_doc(Path(proposal["path"]))
    assert summary["id"] in doc.meta["reviewed_inputs"]
    assert any("prior context" in prompt for prompt in hm.llm.prompts)


def test_consolidation_rechecks_manual_edit_after_embedding(hm, monkeypatch):
    from hivemind.consolidate import apply_proposal, consolidate

    old = hm.write_memory(type="fact", project="demo", agent="owner", title="old", body="original")

    class Planner:
        enabled = True

        def json(self, role, *args, **kwargs):
            if role == "advisor":
                return {"verdict": "approve"}
            return {"summary_markdown": "summary", "supersede": [{"id": old["id"], "reason": "included"}]}

    hm.llm = Planner()
    proposal = consolidate(hm, "demo", agent="owner")
    original = hm.write_memory

    def edit_during_summary(**kwargs):
        result = original(**kwargs)
        path = Path(old["path"])
        path.write_text(path.read_text().replace("original", "human correction"))
        return result

    monkeypatch.setattr(hm, "write_memory", edit_during_summary)
    with pytest.raises(ConflictError):
        apply_proposal(hm, proposal["proposal_id"], agent="owner")
    assert "human correction" in Path(old["path"]).read_text()
    assert not hm.index.docs("type='summary' AND project=? AND status='active'", ("demo",))
