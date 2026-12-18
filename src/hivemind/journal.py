"""Coordinate Markdown replacements with the SQLite writer lock.

The database commit includes the journal ID. A later writer can distinguish
an interrupted replacement from a commit whose journal cleanup was interrupted.
Nested writes (proposal application) share one journal and one commit.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import sqlite3
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

from .errors import ConflictError
from .store import atomic_write
from .pathio import io_path, display_path


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read(path: Path) -> bytes | None:
    try:
        return io_path(path).read_bytes()
    except FileNotFoundError:
        return None


def _checked_path(cfg, path: Path) -> Path:
    target = display_path(io_path(path).resolve())
    roots = (cfg.memory_dir, cfg.handoff_dir, cfg.proposals_dir, cfg.home / ".trash")
    if io_path(path).is_symlink() or not any(target.is_relative_to(display_path(io_path(root).resolve())) for root in roots):
        raise ConflictError(f"Journal path outside store: {target}")
    return target


@dataclass
class _Journal:
    hm: object
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    files: dict = field(default_factory=dict)
    events: list[str] = field(default_factory=list)

    @property
    def path(self):
        return self.hm.cfg.db_path.parent / ".write-journal" / (self.id + ".json")

    def enlist(self, paths):
        for path in paths:
            target = _checked_path(self.hm.cfg, Path(path))
            if target not in self.files:
                before = _read(target)
                self.files[target] = {
                    "path": str(target),
                    "before": base64.b64encode(before).decode("ascii") if before is not None else None,
                }

    def prepare(self, path: Path, text: str | None):
        target = _checked_path(self.hm.cfg, path)
        item = self.files.get(target)
        if item is None:
            raise ConflictError(f"Unjournaled file write: {path}")
        # Editors do not take SQLite's lock. Check again after expensive embeddings.
        if _read(target) != _before(item):
            raise ConflictError(f"{path} changed during the write. Re-read and retry.")
        if text is None:
            item["after_missing"] = True
            item.pop("after_hash", None)
        else:
            item["after_hash"] = _hash(text.encode("utf-8"))
            item.pop("after_missing", None)
        record = {"id": self.id, "files": list(self.files.values())}
        atomic_write(self.path, json.dumps(record))


_active: ContextVar[_Journal | None] = ContextVar("write_journal", default=None)


def intend(path: Path, text: str):
    journal = _active.get()
    if journal is None:
        raise RuntimeError("A Markdown mutation requires a write transaction")
    journal.prepare(path, text)


def intend_delete(path: Path):
    journal = _active.get()
    if journal is None:
        raise RuntimeError("A Markdown mutation requires a write transaction")
    journal.prepare(path, None)


def defer_log(hm, line: str) -> bool:
    journal = _active.get()
    if journal is None or journal.hm is not hm:
        return False
    journal.events.append(line)
    return True


def _before(item):
    return base64.b64decode(item["before"]) if item["before"] is not None else None


def _restore(cfg, files):
    # Check every file before undoing any: a known manual edit in one member
    # must not cause partial rollback of the other members.
    pending, conflicts = [], []
    for item in reversed(files):
        if "after_hash" not in item and not item.get("after_missing"):
            continue
        path = _checked_path(cfg, Path(item["path"]))
        current, before = _read(path), _before(item)
        matches = (current is None if item.get("after_missing")
                   else current is not None and _hash(current) == item["after_hash"])
        if current == before:
            continue
        if not matches:
            conflicts.append(str(path))
        else:
            pending.append((item, path, before))
    if conflicts:
        raise ConflictError(
            "Manual recovery required. Files changed after an interrupted write: " + ", ".join(conflicts)
        )
    for item, path, before in pending:
        # Editors do not take our SQLite lock. Recheck each member just before
        # changing it; keep the journal if a concurrent edit is observed.
        path = _checked_path(cfg, path)
        current = _read(path)
        if current == before:
            continue
        matches = (current is None if item.get("after_missing")
                   else current is not None and _hash(current) == item["after_hash"])
        if not matches:
            raise ConflictError("Manual recovery required. Files changed after an interrupted write: " + str(path))
        if before is None:
            io_path(path).unlink(missing_ok=True)
        else:
            atomic_write(path, before.decode("utf-8"))


def recover(cfg, index):
    """Caller holds BEGIN IMMEDIATE. Leave conflicting journals for manual recovery."""
    if _active.get() is not None and _active.get().hm.index is index:
        return
    for path in io_path(cfg.db_path.parent / ".write-journal").glob("*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue  # The previous writer finished post-commit cleanup.
        if index.get_meta("last_committed_write") != record["id"]:
            _restore(cfg, record["files"])
        path.unlink(missing_ok=True)


@contextmanager
def write_transaction(hm, paths):
    parent = _active.get()
    if parent is not None and parent.hm is hm:
        parent.enlist(paths)
        yield
        return

    journal = _Journal(hm)
    try:
        with hm.index.transaction():
            recover(hm.cfg, hm.index)
            journal.enlist(paths)
            token = _active.set(journal)
            try:
                yield
                if io_path(journal.path).exists():
                    hm.index.set_meta("last_committed_write", journal.id)
            except BaseException:
                _restore(hm.cfg, list(journal.files.values()))
                io_path(journal.path).unlink(missing_ok=True)
                raise
            finally:
                _active.reset(token)
    except BaseException:
        # COMMIT itself can fail after the body has exited. Reacquire the
        # writer lock and consult the durable marker before touching files.
        if io_path(journal.path).exists():
            with hm.index.transaction():
                recover(hm.cfg, hm.index)
        raise
    try:
        # Recovery reads and removes journals while holding the SQLite writer
        # lock. Cleanup must hold the same lock: on Windows an overlapping
        # delete can otherwise make a reader see PermissionError.
        with hm.index.transaction():
            io_path(journal.path).unlink(missing_ok=True)
    except (OSError, sqlite3.Error):
        logging.getLogger(__name__).warning(
            "Committed write journal cleanup failed: %s", journal.path, exc_info=True
        )
    if journal.events:
        try:
            hm._append_log("\n".join(journal.events))
        except OSError:
            logging.getLogger(__name__).warning("Committed write audit logging failed", exc_info=True)
