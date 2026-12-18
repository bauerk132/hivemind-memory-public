import threading
import zipfile

import pytest

from hivemind import backup
from hivemind.errors import HivemindError


@pytest.mark.parametrize("kind", ["snapshot", "mirror"])
def test_backup_blocks_supersession_during_collection(hm, make_hm, tmp_path, monkeypatch, kind):
    old = hm.write_memory(type="fact", project="demo", agent="owner", title="old", body="old")["id"]
    writer = make_hm()
    original = backup._files
    started, finished = threading.Event(), threading.Event()
    result = []

    def write():
        started.set()
        try:
            result.append(writer.write_memory(type="fact", project="demo", agent="owner", title="new", body="new", supersedes=[old])["id"])
        finally:
            finished.set()

    thread = threading.Thread(target=write)
    def interleaved(home):
        paths = list(original(home))
        thread.start()
        assert started.wait(5)
        assert not finished.wait(0.3)
        yield from paths

    monkeypatch.setattr(backup, "_files", interleaved)
    path = tmp_path / ("snapshot.zip" if kind == "snapshot" else "mirror")
    try:
        if kind == "snapshot":
            backup.make_snapshot(hm.cfg, path)
            with zipfile.ZipFile(path) as archive:
                texts = [archive.read(n).decode("utf-8") for n in archive.namelist() if n.endswith(".md")]
        else:
            backup._mirror(hm.cfg.home, path)
            texts = [p.read_text(encoding="utf-8") for p in path.rglob("*.md")]
    finally:
        thread.join(10)
        writer.index.db.close()
    assert finished.is_set() and result
    assert not any("superseded_by: " + result[0] in t for t in texts)
    assert any("id: " + old in t for t in texts)


@pytest.mark.parametrize("kind", ["snapshot", "mirror"])
def test_pending_journal_prevents_backup_without_modification(hm, tmp_path, kind):
    journal = hm.cfg.db_path.parent / ".write-journal" / "pending.json"
    journal.parent.mkdir(exist_ok=True)
    journal.write_text("{}", encoding="utf-8")
    path = tmp_path / ("snapshot.zip" if kind == "snapshot" else "mirror")
    with pytest.raises(HivemindError, match="Pending write journal"):
        if kind == "snapshot":
            backup.make_snapshot(hm.cfg, path)
        else:
            backup._mirror(hm.cfg.home, path)
    assert journal.read_text(encoding="utf-8") == "{}"
    assert not path.exists()


def test_backup_rejects_nonfile_index(home, tmp_path):
    db = home / "index" / "hivemind.db"
    db.mkdir(parents=True)
    with pytest.raises(HivemindError, match="not a regular file"):
        backup._mirror(home, tmp_path / "mirror")


def test_backup_rejects_linked_journal(hm, tmp_path, monkeypatch):
    journal = hm.cfg.db_path.parent / ".write-journal"
    original = backup._is_link
    monkeypatch.setattr(backup, "_is_link", lambda path: path.name == journal.name or original(path))
    with pytest.raises(HivemindError, match="Unsafe backup journal"):
        backup._mirror(hm.cfg.home, tmp_path / "mirror")


def test_backup_does_not_ignore_unreadable_journal(hm, tmp_path, monkeypatch):
    journal = hm.cfg.db_path.parent / ".write-journal"
    journal.mkdir(exist_ok=True)
    original = backup.os.scandir
    def denied(path):
        if str(path).endswith(".write-journal"):
            raise PermissionError("denied")
        return original(path)
    monkeypatch.setattr(backup.os, "scandir", denied)
    with pytest.raises(PermissionError, match="denied"):
        backup._mirror(hm.cfg.home, tmp_path / "mirror")
