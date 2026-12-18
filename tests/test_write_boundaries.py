"""Interrupt real writers at file and database boundaries, then reopen the store."""

import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from hivemind.errors import ConflictError


@pytest.mark.parametrize("step", ["created", "retired", "committed"])
def test_crash_and_recovery(hm, make_hm, step):
    old = hm.write_memory(project="demo", type="fact", agent="codex", title="original")
    before = Path(old["path"]).read_bytes()
    script = """
import os, sys
from pathlib import Path
from hivemind import core
from hivemind.core import Hivemind

old_id, step = sys.argv[1:]
hm = Hivemind()
write = core.atomic_write
unlink = Path.unlink

def crash_after_write(path, text):
    write(path, text)
    if step == ("retired" if old_id in path.name else "created"):
        os._exit(42)

def crash_on_cleanup(path, *args, **kwargs):
    if step == "committed" and path.parent.name == ".write-journal":
        os._exit(42)
    return unlink(path, *args, **kwargs)

core.atomic_write = crash_after_write
Path.unlink = crash_on_cleanup
hm.write_memory(project="demo", type="fact", title="replacement", agent="codex", supersedes=[old_id])
"""
    source = Path(__file__).resolve().parents[1] / "src"
    result = subprocess.run(
        [sys.executable, "-c", script, old["id"], step], env=dict(os.environ, PYTHONPATH=str(source)), timeout=25
    )
    assert result.returncode == 42
    assert list((hm.cfg.db_path.parent / ".write-journal").glob("*.json"))
    resumed = make_hm()
    active = resumed.index.docs("status='active'")
    assert len(active) == 1
    if step == "committed":
        assert active[0]["title"] == "replacement"
        assert resumed.get(old["id"])["meta"]["superseded_by"] == active[0]["id"]
    else:
        assert active[0]["id"] == old["id"]
        assert Path(old["path"]).read_bytes() == before
        assert len(resumed.index.docs()) == 1
    assert resumed.verify_index()["ok"]
    assert not list((hm.cfg.db_path.parent / ".write-journal").glob("*.json"))


def test_commit_failure_rolls_back_files_and_releases_writer(hm):
    item = hm.write_memory(project="demo", type="fact", agent="codex", title="original")
    before = Path(item["path"]).read_bytes()
    denied = False

    def fail_first_commit(action, operation, *_):
        nonlocal denied
        if action == sqlite3.SQLITE_TRANSACTION and operation == "COMMIT" and not denied:
            denied = True
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    hm.index.db.set_authorizer(fail_first_commit)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            hm.update_memory(item["id"], agent="codex", expected_version=1, body="discard")
    finally:
        hm.index.db.set_authorizer(None)
    assert denied and not hm.index.db.in_transaction
    assert Path(item["path"]).read_bytes() == before
    assert hm.update_memory(item["id"], agent="codex", expected_version=1, body="keep")["version"] == 2


def test_edit_while_embedding_is_preserved(hm, monkeypatch):
    item = hm.write_memory(project="demo", type="fact", agent="codex", title="fact", body="original")
    path = Path(item["path"])
    build = hm._chunks

    def edited(*args):
        chunks = build(*args)
        path.write_text(path.read_text().replace("original", "human correction"))
        return chunks

    monkeypatch.setattr(hm, "_chunks", edited)
    with pytest.raises(ConflictError):
        hm.update_memory(item["id"], expected_version=1, body="stale", agent="codex")
    assert "human correction" in path.read_text()


@pytest.mark.parametrize("kind,key", [("summary", None), ("episode", "shared-session")])
def test_reactivation_cannot_duplicate_live_record(hm, kind, key):
    params = dict(type=kind, project="sample-project", agent="claude-primary", source_key=key)
    old = hm.write_memory(title="First", **params)
    hm.update_memory(old["id"], expected_version=1, status="archived", agent="claude-primary")
    hm.write_memory(title="Second", **params)
    with pytest.raises(ConflictError):
        hm.update_memory(old["id"], expected_version=2, status="active", agent="claude-primary")
    assert len(hm.index.docs("status='active'")) == 1


@pytest.mark.parametrize("kind", ["memory", "inbox"])
def test_simultaneous_import_or_creation_is_idempotent(hm, make_hm, monkeypatch, kind):
    clients = [hm, make_hm()]
    gate = Barrier(2, timeout=10)
    if kind == "inbox":
        (hm.cfg.inbox_dir / "build.md").write_text("# Build\n\nTest the release")
    for client in clients:

        def at_creation(*args, build=client._chunks):
            chunks = build(*args)
            gate.wait()
            return chunks

        monkeypatch.setattr(client, "_chunks", at_creation)

    def submit(client):
        if kind == "memory":
            return client.write_memory(
                type="episode", agent="codex", project="demo", title="Build", source_key="build"
            )["id"]
        errors = []
        client._ingest_inbox(errors)
        assert not errors
        return client.index.docs("kind='handoff'")[0]["id"]

    with ThreadPoolExecutor(2) as pool:
        ids = list(pool.map(submit, clients))
    assert len(set(ids)) == len(hm.index.docs()) == 1
    if kind == "inbox":
        assert len(list((hm.cfg.inbox_dir / ".processed").glob("*.md"))) == 1


def test_inbox_retries_transient_rename_and_preserves_replacement(hm, monkeypatch):
    from pathlib import Path
    path = hm.cfg.inbox_dir / 'retry.md'
    path.write_text('# Original\n\nSynthetic')
    original = Path.rename
    calls = []
    def rename(self, target):
        if self.name == 'retry.md':
            calls.append(1)
            if len(calls) == 1:
                raise PermissionError('synthetic contention')
        return original(self, target)
    monkeypatch.setattr(Path, 'rename', rename)
    assert hm._ingest_inbox([]) == 1 and len(calls) == 2
    path.write_text('# First\n\nSynthetic')
    calls.clear()
    def replace_on_retry(self, target):
        if self.name == 'retry.md':
            path.write_text('# Replacement\n\nKeep this')
            raise PermissionError('synthetic contention')
        return original(self, target)
    monkeypatch.setattr(Path, 'rename', replace_on_retry)
    assert hm._ingest_inbox([]) == 0
    assert 'Replacement' in path.read_text()


def test_inbox_persistent_permission_error_is_not_swallowed(hm, monkeypatch):
    from pathlib import Path
    path = hm.cfg.inbox_dir / 'blocked.md'
    path.write_text('# Blocked\n\nSynthetic')
    original = Path.rename
    calls = []
    def denied(self, target):
        if self.name == 'blocked.md':
            calls.append(1)
            raise PermissionError('synthetic persistent denial')
        return original(self, target)
    monkeypatch.setattr(Path, 'rename', denied)
    with pytest.raises(PermissionError):
        hm._ingest_inbox([])
    assert len(calls) == 5 and path.exists()
