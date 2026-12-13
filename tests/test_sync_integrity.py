from pathlib import Path

from hivemind.embed import HashEmbedder


def test_manual_edit_advances_revision_and_preserves_body(hm):
    item = hm.write_memory(type="fact", title="Example", body="before", project="demo", agent="codex")
    path = Path(item["path"])
    path.write_text(path.read_text().replace("before", "after"))
    assert not hm.sync()["errors"]
    result = hm.get(item["id"])
    assert result["meta"]["version"] == 2
    assert "after" in result["body"]


def test_fts_loss_is_reported(hm):
    hm.write_memory(type="fact", title="Example", body="body", project="demo", agent="codex")
    hm.index.db.execute("DELETE FROM chunks_fts")
    check = hm.verify_index()
    assert not check["ok"]
    assert check["missing_fts"] > 0


def test_failed_model_change_retries(hm):
    item = hm.write_memory(type="fact", title="Example", body="body", project="demo", agent="codex")
    new = HashEmbedder(256)
    original = new.embed
    new.embed = lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("offline"))
    hm.embedder = new
    assert hm.sync()["errors"]
    assert hm.index.get_meta("embedder") != new.name
    new.embed = original
    assert not hm.sync()["errors"]
    assert hm.index.get_meta("embedder") == new.name
    assert (
        len(hm.index.db.execute("SELECT embedding FROM chunks WHERE doc_id=?", (item["id"],)).fetchone()[0])
        == 1024
    )


def test_sync_does_not_index_obsolete_prepared_content(hm, monkeypatch):
    item = hm.write_memory(type="fact", title="Example", body="before", project="demo", agent="codex")
    path = Path(item["path"])
    path.write_text(path.read_text().replace("before", "first"))
    original = hm._chunks

    def edit_during_embedding(meta, body):
        chunks = original(meta, body)
        path.write_text(path.read_text().replace("first", "second"))
        return chunks

    monkeypatch.setattr(hm, "_chunks", edit_during_embedding)
    assert hm.sync()["errors"]
    assert "second" in path.read_text()
    monkeypatch.setattr(hm, "_chunks", original)
    assert not hm.sync()["errors"]
    assert "second" in hm.get(item["id"])["body"]


def test_read_only_sync_leaves_manual_edit_for_writable_sync(hm, make_hm):
    item = hm.write_memory(type="fact", title="Example", body="before", project="demo", agent="codex")
    path = Path(item["path"])
    path.write_text(path.read_text().replace("before", "after"))
    reader = make_hm(read_only=True)
    assert reader.sync()["errors"]
    assert not hm.sync()["errors"]
    assert hm.get(item["id"])["meta"]["version"] == 2


def test_verification_detects_missing_later_chunk_and_corrupt_fts(hm):
    hm.cfg.chunk_chars = 120
    hm.cfg.chunk_overlap = 20
    item = hm.write_memory(
        type="fact",
        title="Long",
        body="\n\n".join(f"paragraph {i} " + "word " * 25 for i in range(8)),
        project="demo",
        agent="codex",
    )
    hm.sync()
    rows = hm.index.db.execute("SELECT id FROM chunks WHERE doc_id=? ORDER BY ord", (item["id"],)).fetchall()
    assert len(rows) > 1
    hm.index.db.execute("DELETE FROM chunks_fts WHERE rowid=?", (rows[1][0],))
    hm.index.db.execute("DELETE FROM chunks WHERE id=?", (rows[1][0],))
    assert hm.verify_index()["bad_chunks"]
    hm.sync(force=True)
    hm.index.db.execute("UPDATE chunks_fts SET title='incorrect'")
    assert hm.verify_index()["bad_fts"] > 0


def test_migration_retry_even_after_return_to_old_model(hm):
    hm.write_memory(type="fact", title="Example", body="body", project="demo", agent="codex")
    hm.write_memory(type="fact", title="Second", body="other", project="demo", agent="codex")
    old = hm.embedder
    new = HashEmbedder(256)
    embed = new.embed
    calls = 0

    def fail_second(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("offline")
        return embed(*args, **kwargs)

    new.embed = fail_second
    hm.embedder = new
    assert hm.sync()["errors"]
    lengths = lambda: {r[0] for r in hm.index.db.execute("SELECT DISTINCT length(embedding) FROM chunks")}
    assert lengths() == {256 * 4, old.dim * 4}
    hm.embedder = old
    result = hm.sync()
    assert result["reembedded"] and not result["errors"]
    assert hm.index.get_meta("index_pending") is None
    assert lengths() == {old.dim * 4}


def test_invalid_managed_utf8_is_not_overwritten(hm):
    item = hm.write_memory(type="fact", title="Example", body="body", project="demo", agent="codex")
    path = Path(item["path"])
    original = path.read_bytes() + b"\xff"
    path.write_bytes(original)
    assert hm.sync()["errors"]
    assert path.read_bytes() == original


def test_read_only_sync_does_not_publish_a_temporary_id(hm, make_hm):
    path = hm.cfg.memory_dir / "note.md"
    path.write_text("# Original")
    reader = make_hm(read_only=True)
    assert reader.sync()["errors"]
    assert str(path) not in reader.index.path_map()
    assert path.read_text() == "# Original"
    assert not hm.sync()["errors"]
    assert hm.index.path_map()[str(path)]["id"] in path.read_text()


def test_verification_catches_hidden_records_and_null_fts(hm):
    item = hm.write_memory(type="fact", title="Example", body="body", project="demo", agent="codex")
    hm.index.db.execute("UPDATE docs SET status='archived'")
    hm.index.db.execute("UPDATE chunks_fts SET title=NULL")
    report = hm.verify_index()
    assert not report["ok"]
    assert item["path"] in report["bad_metadata"]
    assert report["bad_fts"] == 1
    hm.sync(force=True)
    assert hm.verify_index()["ok"]
