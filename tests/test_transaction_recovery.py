import base64
import hashlib
import json
import threading
from pathlib import Path

import pytest

from hivemind.journal import recover
from hivemind.store import atomic_write


def _fact(hm):
    return hm.write_memory(type="fact", project="demo", agent="owner", title="delete test", body="evidence")


def test_forget_failure_restores_source_and_removes_trash(hm, monkeypatch):
    item = _fact(hm)
    path = Path(item["path"])
    before = path.read_bytes()

    def fail(_):
        raise OSError("simulated index failure")

    monkeypatch.setattr(hm.index, "delete", fail)
    with pytest.raises(OSError):
        hm.forget(item["id"], agent="owner")
    assert path.read_bytes() == before
    assert hm.index.doc(item["id"]) is not None
    assert not list((hm.cfg.home / ".trash").glob("*"))


def test_recover_interrupted_forget(hm):
    item = _fact(hm)
    path = Path(item["path"])
    before = path.read_bytes()
    trash = hm.cfg.home / ".trash" / "interrupted.md"
    journal = hm.cfg.db_path.parent / ".write-journal" / "interrupted.json"
    record = {
        "id": "interrupted",
        "files": [
            {"path": str(path), "before": base64.b64encode(before).decode(), "after_missing": True},
            {"path": str(trash), "before": None, "after_hash": hashlib.sha256(before).hexdigest()},
        ],
    }
    atomic_write(journal, json.dumps(record))
    atomic_write(trash, before.decode())
    path.unlink()
    with hm.index.transaction():
        recover(hm.cfg, hm.index)
    assert path.read_bytes() == before
    assert not trash.exists()
    assert hm.index.doc(item["id"]) is not None


def test_shared_connection_reader_waits_for_rollback(hm):
    item = _fact(hm)
    written, release, finished = threading.Event(), threading.Event(), threading.Event()
    result = []

    def writer():
        try:
            with hm.index.transaction():
                hm.index.delete(item["id"])
                written.set()
                assert release.wait(5)
                raise ValueError("rollback")
        except ValueError:
            pass

    def reader():
        assert written.wait(5)
        result.append(hm.index.doc(item["id"]))
        finished.set()

    one = threading.Thread(target=writer)
    two = threading.Thread(target=reader)
    one.start()
    two.start()
    assert written.wait(5)
    assert not finished.wait(0.1)
    release.set()
    one.join(5)
    two.join(5)
    assert result and result[0] is not None


def test_post_commit_log_failure_does_not_fail_write(hm, monkeypatch):
    def fail(_):
        raise OSError("disk full")

    monkeypatch.setattr(hm, "_append_log", fail)
    item = _fact(hm)
    assert hm.index.doc(item["id"]) is not None
    assert hm.forget(item["id"], agent="owner")["status"] == "deleted"


def test_forget_failed_commit_recovers(hm):
    item = _fact(hm)
    path = Path(item["path"])
    before = path.read_bytes()
    original = hm.index.db

    class FailCommit:
        failed = False

        def __getattr__(self, name):
            return getattr(original, name)

        def execute(self, sql, *args):
            if sql == "COMMIT" and not self.failed:
                self.failed = True
                raise OSError("simulated commit failure")
            return original.execute(sql, *args)

    hm.index.db = FailCommit()
    with pytest.raises(OSError):
        hm.forget(item["id"], agent="owner")
    assert path.read_bytes() == before
    assert hm.index.doc(item["id"]) is not None
    assert not list((hm.cfg.home / ".trash").glob("*"))


def test_post_commit_cleanup_failure_does_not_fail_write(hm, monkeypatch):
    original = Path.unlink

    def fail_journal(path, *args, **kwargs):
        if path.parent.name == ".write-journal":
            raise OSError("simulated cleanup failure")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_journal)
    item = _fact(hm)
    assert hm.index.doc(item["id"]) is not None
    assert Path(item["path"]).exists()
