from pathlib import Path
from hivemind.embed import HashEmbedder


def test_fresh_write_with_different_settings_is_reindexed(hm):
    old = hm.embedder
    hm.embedder = HashEmbedder(256)
    item = hm.write_memory(type="fact", title="New", body="content", project="demo", agent="codex")
    hm.embedder = old
    assert not hm.sync()["errors"]
    size = hm.index.db.execute("SELECT length(embedding) FROM chunks WHERE doc_id=?", (item["id"],)).fetchone()[0]
    assert size == old.dim * 4
    assert hm.index.db.execute("SELECT settings FROM doc_index_settings WHERE doc_id=?", (item["id"],)).fetchone()[0] == hm._index_settings()


def test_clean_comparison_finds_corruption_without_repair(hm):
    item = hm.write_memory(type="fact", title="Example", body="content", project="demo", agent="codex")
    assert hm.verify_clean()["ok"]
    before = Path(item["path"]).read_bytes()
    hm.index.db.execute("UPDATE chunks SET text='corrupted' WHERE doc_id=?", (item["id"],))
    report = hm.verify_clean()
    assert not report["ok"]
    assert any("chunk" in issue for issue in report["mismatches"])
    assert hm.index.db.execute("SELECT text FROM chunks WHERE doc_id=?", (item["id"],)).fetchone()[0] == "corrupted"
    assert Path(item["path"]).read_bytes() == before


def test_clean_comparison_reports_incomplete_generation(hm):
    hm.write_memory(type="fact", title="Example", body="content", project="demo", agent="codex")
    hm.index.db.execute("DELETE FROM doc_index_settings")
    report = hm.verify_clean()
    assert not report["ok"]
    assert any("settings incomplete" in issue for issue in report["mismatches"])
    assert not hm.sync()["errors"]
    assert hm.verify_clean()["ok"]


def test_clean_detects_jointly_corrupted_document_and_fts(hm):
    item = hm.write_memory(type="fact", title="Original", body="content", project="demo", agent="codex")
    hm.index.db.execute("UPDATE docs SET title='Altered' WHERE id=?", (item["id"],))
    hm.index.db.execute("UPDATE chunks_fts SET title='Altered'")
    report = hm.verify_clean()
    assert not report["ok"]
    assert any("metadata differs" in issue for issue in report["mismatches"])


def test_clean_detects_corrupt_context_even_if_fts_matches(hm):
    hm.write_memory(type="fact", title="Original", body="content", project="demo", agent="codex")
    hm.index.db.execute("UPDATE chunks SET ctx='wrong'")
    hm.index.db.execute("UPDATE chunks_fts SET body='wrong' || char(10) || (SELECT text FROM chunks LIMIT 1)")
    assert any("context differs" in issue for issue in hm.verify_clean()["mismatches"])


def test_clean_rejects_remote_embedder_before_call(hm):
    hm.cfg.embedder = "openai"
    hm.embedder.embed = lambda *a, **k: (_ for _ in ()).throw(AssertionError("unexpected network call"))
    report = hm.verify_clean()
    assert not report["ok"] and "remote" in report["errors"][0]


def test_clean_cli_does_not_repair_corruption(hm, capsys):
    from types import SimpleNamespace
    import json
    import pytest
    from hivemind.cli import cmd_reindex
    hm.write_memory(type="fact", title="Example", body="content", project="demo", agent="codex")
    hm.index.db.execute("DELETE FROM chunks_fts")
    with pytest.raises(SystemExit) as failure:
        cmd_reindex(SimpleNamespace(home=str(hm.cfg.home), verify_clean=True, full=False, verify=False))
    assert failure.value.code == 1
    assert not json.loads(capsys.readouterr().out)["ok"]
    assert hm.index.db.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0] == 0


def test_clean_reports_source_change_during_rebuild(hm, monkeypatch):
    item = hm.write_memory(type="fact", title="Example", body="content", project="demo", agent="codex")
    original = hm.embedder.embed
    def change_source(*args, **kwargs):
        result = original(*args, **kwargs)
        with Path(item["path"]).open("a", encoding="utf-8") as stream:
            stream.write("changed")
        return result
    monkeypatch.setattr(hm.embedder, "embed", change_source)
    assert any("changed during verification" in error for error in hm.verify_clean()["errors"])


def test_clean_cli_reports_legacy_settings_table_without_migration(hm, capsys):
    from types import SimpleNamespace
    import json
    import pytest
    from hivemind.cli import cmd_reindex
    hm.write_memory(type="fact", title="Example", body="content", project="demo", agent="codex")
    hm.index.db.execute("DROP TABLE doc_index_settings")
    with pytest.raises(SystemExit) as failure:
        cmd_reindex(SimpleNamespace(home=str(hm.cfg.home), verify_clean=True, full=False, verify=False))
    assert failure.value.code == 1
    assert "doc_index_settings" in json.loads(capsys.readouterr().out)["errors"][0]
    assert not hm.index.db.execute("SELECT 1 FROM sqlite_master WHERE name='doc_index_settings'").fetchone()


def test_clean_refuses_unavailable_embedder_fallback(hm):
    hm.embedder.fallback_from = "fastembed"
    report = hm.verify_clean()
    assert not report["ok"] and "fallback" in report["errors"][0]


def test_crlf_sync_matches_read_and_clean_preserves_bytes(hm):
    import hashlib
    from hivemind.store import read_doc
    item = hm.write_memory(type="fact", title="CRLF", body="first\nsecond", project="demo", agent="codex")
    path = Path(item["path"])
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    # Treat the CRLF file as an already-indexed source revision, not a manual edit.
    hm.index.db.execute("DELETE FROM docs WHERE id=?", (item["id"],))
    raw = path.read_bytes()
    assert not hm.sync()["errors"]
    chunk = hm.index.db.execute("SELECT text FROM chunks WHERE doc_id=?", (item["id"],)).fetchone()[0]
    assert chunk.strip() == read_doc(path).body.strip()
    assert hm.index.doc(item["id"])["content_hash"] == hashlib.sha256(raw).hexdigest()
    assert hm.verify_clean()["ok"]
    assert path.read_bytes() == raw


def test_context_settings_trigger_reindex(hm):
    hm.write_memory(type="fact", title="Settings", body="content", project="demo", agent="codex")
    previous = hm._index_settings()
    hm.cfg.features["contextualize_chunks"] = True
    assert hm._index_settings() != previous
    assert not hm.verify_clean()["ok"]
    assert not hm.sync()["errors"]
    assert hm.verify_clean()["ok"]
    previous = hm._index_settings()
    hm.cfg.roles["scribe"] = "other-model"
    assert hm._index_settings() != previous


def test_crlf_source_sync_matches_normal_text_reader(hm, tmp_path):
    import hashlib
    from hivemind.config import Source
    source = tmp_path / 'external'
    source.mkdir()
    path = source / 'notes.md'
    raw = b'# A heading\r\n\r\nfirst line\r\nsecond line\r\n'
    path.write_bytes(raw)
    hm.cfg.sources.append(Source('notes', source, 'demo'))
    assert not hm.sync()['errors']
    row = hm.index.path_map()[str(path)]
    assert row['content_hash'] == hashlib.sha256(raw).hexdigest()
    indexed = hm.index.db.execute('SELECT text FROM chunks WHERE doc_id=?', (row['id'],)).fetchone()[0]
    assert '\r' not in indexed
    assert hm.verify_index()['ok']
    assert hm.verify_clean()['ok']
    assert path.read_bytes() == raw


def test_clean_cli_fastembed_is_offline_and_missing_cache_fails(hm, monkeypatch, capsys):
    import json
    import sys
    import types
    from types import SimpleNamespace
    import pytest
    from hivemind.cli import cmd_reindex
    from hivemind import config
    hm.cfg.embedder = "fastembed"
    monkeypatch.setattr(config, "load_config", lambda home: hm.cfg)
    called = []
    def model(**kwargs):
        called.append(kwargs)
        raise RuntimeError("missing cache")
    monkeypatch.setitem(sys.modules, "fastembed", types.SimpleNamespace(TextEmbedding=model))
    with pytest.raises(SystemExit) as failure:
        cmd_reindex(SimpleNamespace(home=str(hm.cfg.home), verify_clean=True, full=False, verify=False))
    assert failure.value.code == 1
    assert called[0]["local_files_only"] is True
    assert "missing cache" in json.loads(capsys.readouterr().out)["errors"][0]
