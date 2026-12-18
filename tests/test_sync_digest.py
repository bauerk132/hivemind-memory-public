from conftest import NOTION_TEST_ID
import json
import os
import time
from pathlib import Path

P = "sample-project"


def test_inbox_ingestion_creates_handoff_and_memory(hm, home):
    inbox = home / "handoffs" / "inbox"
    (inbox / "nmb.md").write_text("---\nproject: sample-project\nto_agent: codex\nfrom_agent: claude-primary\n---\n"
                                  "# Wire export endpoint\n\n## Next step\n\nAdd /export route\n", encoding="utf-8")
    (inbox / "note.md").write_text("---\nkind: memory\ntype: gotcha\nproject: sample-project\n---\n"
                                   "# uv lock must be committed\n\nCI fails otherwise.", encoding="utf-8")
    (inbox / "bad.md").write_text("---\nfrom_agent: mallory\n---\n# hi\n\n## Next step\n\nx", encoding="utf-8")
    stats = hm.sync()
    assert stats["ingested"] == 2 and any("bad.md" in e for e in stats["errors"])
    hs = hm.list_handoffs(project=P)
    assert hs[0]["title"] == "Wire export endpoint" and hs[0]["to_agent"] == "codex"
    assert hs[0]["next_step"] == "Add /export route"
    assert hm.search("uv lock committed", project=P)[0]["type"] == "gotcha"
    assert list((inbox / ".processed").iterdir()) and list((inbox / ".rejected").glob("*bad.md*"))
    assert not list(inbox.glob("*.md"))


def test_human_created_file_gets_frontmatter(hm, home):
    p = home / "memory" / "sample-project" / "my-note.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("# the operator's note on reviewer cadence\n\nReview every PR before merge.", encoding="utf-8")
    hm.sync()
    text = p.read_text()
    assert text.startswith("---") and "id: mem_" in text and "agent: owner" in text
    assert hm.search("reviewer cadence", project=P)[0]["title"] == "the operator's note on reviewer cadence"


def test_hand_edit_is_reindexed(hm):
    w = hm.write_memory(type="fact", title="Queue is Redis", project=P, agent="codex", body="Queue is Redis.")
    path = Path(w["path"])
    text = path.read_text().replace("Queue is Redis.", "Queue is Redis Streams with consumer groups.")
    time.sleep(0.01)
    path.write_text(text)
    os.utime(path, (time.time() + 2, time.time() + 2))
    hm.sync()
    assert "consumer groups" in hm.search("redis consumer groups", project=P)[0]["snippet"]


def test_sources_are_indexed_read_only(make_hm, home, tmp_path):
    src = tmp_path / "repo" / "docs" / "coordination" / "handoffs"
    src.mkdir(parents=True)
    f = src / "TASK-004.md"
    f.write_text("# TASK-004 round 4\n\nReviewer accepted after the retry fix.", encoding="utf-8")
    cfg_path = home / "hivemind.toml"
    cfg_path.write_text(cfg_path.read_text() + f'\n[[sources]]\nname = "nmb-handoffs"\npath = "{src.as_posix()}"\n'
                        'project = "sample-project"\n', encoding="utf-8")
    hm = make_hm()
    hit = hm.search("TASK-004 reviewer accepted", project=P)[0]
    assert hit["kind"] == "source" and hit["agent"] == "source:nmb-handoffs"
    assert f.read_text().startswith("# TASK-004")  # untouched: no frontmatter injected
    f.unlink()
    hm.sync()
    assert not [h for h in hm.search("TASK-004 reviewer accepted", project=P) if h["kind"] == "source"]


def test_embedder_change_triggers_reembed(make_hm):
    hm = make_hm()
    hm.write_memory(type="fact", title="x marks the spot", project=P, agent="codex")
    hm.index.set_meta("embedder", "something-else")
    assert make_hm().sync()["reembedded"] is False  # constructor already re-embedded
    assert make_hm().index.get_meta("embedder") == hm.embedder.name


def test_digest_rows_match_notion_log_schema(hm):
    hm.write_memory(type="decision", title="Adopt Hivemind for sample-project", project=P, agent="claude-primary")
    h = hm.create_handoff(title="Codex: wire MCP config", project=P, to_agent="codex", from_agent="claude-primary",
                          stopped_at="config.toml drafted", next_step="Run hivemind doctor")
    d = hm.digest()
    assert d["notion_data_source"] == "collection://" + NOTION_TEST_ID
    row = d["rows"][0]["properties"]
    assert set(row) == {"Entry", "date:Date:start", "date:Date:is_datetime", "Assistant / Account", "Project",
                        "What was done", "Stopped at", "Next step", "Next owner", "Work status"}
    assert row["Assistant / Account"] == "Claude" and row["Project"] == "Sample project"
    assert row["Next owner"] == "Codex" and row["Work status"] == "Planned"
    assert row["Next step"] == "Run hivemind doctor" and row["Stopped at"] == "config.toml drafted"
    assert h["id"] in d["rows"][0]["content"]


def test_audit_log_is_append_only_jsonl(hm):
    hm.write_memory(type="fact", title="a", project=P, agent="codex")
    hm.write_memory(type="fact", title="b", project=P, agent="codex")
    lines = [json.loads(x) for x in hm.cfg.log_path.read_text().splitlines()]
    assert [x["action"] for x in lines][-2:] == ["write", "write"] and all("ts" in x for x in lines)


def test_context_budget_respected(hm):
    for i in range(40):
        hm.write_memory(type="fact", title=f"Fact {i} about the deploy pipeline", project=P, agent="codex",
                        body="deploy pipeline detail " * 40)
    ctx = hm.context("deploy pipeline", project=P, agent="codex", budget_tokens=600)
    assert ctx["tokens"] < 900
