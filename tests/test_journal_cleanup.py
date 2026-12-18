import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from hivemind import journal
from hivemind.store import atomic_write


def _write(hm, path, value):
    with journal.write_transaction(hm, [path]):
        journal.intend(path, value)
        atomic_write(path, value)
        hm.index.set_meta("cleanup_test", value)
        assert journal.defer_log(hm, value)


def _journals(hm):
    return list((hm.cfg.db_path.parent / ".write-journal").glob("*.json"))


def test_cleanup_holds_sqlite_writer_lock(hm, monkeypatch):
    path = hm.cfg.memory_dir / "cleanup-lock.md"
    original_unlink = Path.unlink
    checked = []

    def check_lock(target, *args, **kwargs):
        if target.parent.name == ".write-journal" and target.suffix == ".json":
            # A separate connection must fail immediately, at the actual unlink.
            with closing(sqlite3.connect(hm.cfg.db_path, timeout=0)) as other:
                with pytest.raises(sqlite3.OperationalError) as exc:
                    other.execute("BEGIN IMMEDIATE")
                assert exc.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
            checked.append(target)
        return original_unlink(target, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", check_lock)
    _write(hm, path, "committed")
    assert len(checked) == 1
    assert path.read_text(encoding="utf-8") == "committed"
    assert hm.index.get_meta("cleanup_test") == "committed"
    assert not _journals(hm)


@pytest.mark.parametrize("failure", ["lock", "unlink"])
def test_cleanup_failure_preserves_commit_and_next_write_recovers(hm, monkeypatch, caplog, failure):
    path = hm.cfg.memory_dir / "cleanup-failure.md"
    events = []
    monkeypatch.setattr(hm, "_append_log", events.append)
    original_transaction = hm.index.transaction
    original_unlink = Path.unlink
    transaction_calls = 0
    failed = False

    @contextmanager
    def fail_cleanup_lock():
        nonlocal transaction_calls, failed
        transaction_calls += 1
        if transaction_calls == 2:
            failed = True
            raise sqlite3.OperationalError("injected cleanup lock failure")
        with original_transaction():
            yield

    def fail_cleanup_unlink(target, *args, **kwargs):
        nonlocal failed
        if target.parent.name == ".write-journal" and target.suffix == ".json" and not failed:
            failed = True
            raise PermissionError("injected cleanup unlink failure")
        return original_unlink(target, *args, **kwargs)

    with monkeypatch.context() as patch:
        if failure == "lock":
            patch.setattr(hm.index, "transaction", fail_cleanup_lock)
        else:
            patch.setattr(Path, "unlink", fail_cleanup_unlink)
        _write(hm, path, "first")

    assert failed
    assert "Committed write journal cleanup failed" in caplog.text
    assert path.read_text(encoding="utf-8") == "first"
    assert hm.index.get_meta("cleanup_test") == "first"
    assert events == ["first"]
    assert len(_journals(hm)) == 1

    _write(hm, path, "second")
    assert path.read_text(encoding="utf-8") == "second"
    assert hm.index.get_meta("cleanup_test") == "second"
    assert events == ["first", "second"]
    assert not _journals(hm)
