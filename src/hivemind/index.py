"""SQLite index: FTS5 (BM25) + float32 embedding blobs. Rebuildable from the Markdown files."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from functools import wraps
from pathlib import Path

import numpy as np

from .errors import ConflictError

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS docs(
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,            -- memory | handoff | source
  type TEXT,
  project TEXT,
  title TEXT,
  status TEXT,
  agent TEXT,
  to_agent TEXT,
  claimed_by TEXT,
  priority TEXT,
  tags TEXT,                     -- JSON array
  importance INTEGER,
  path TEXT UNIQUE,
  created TEXT,
  updated TEXT,
  version INTEGER,
  mtime REAL,
  content_hash TEXT,             -- hash of the file text (change detection)
  dedupe_hash TEXT,              -- hash of normalized type/project/title/body
  source_key TEXT,
  meta_json TEXT
);
CREATE INDEX IF NOT EXISTS docs_lookup ON docs(kind, project, status);
CREATE INDEX IF NOT EXISTS docs_dedupe ON docs(dedupe_hash);
CREATE INDEX IF NOT EXISTS docs_source_key ON docs(source_key);
CREATE TABLE IF NOT EXISTS doc_index_settings(doc_id TEXT PRIMARY KEY, settings TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS chunks(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  doc_id TEXT NOT NULL,
  ord INTEGER,
  text TEXT,
  ctx TEXT,
  embedding BLOB
);
CREATE INDEX IF NOT EXISTS chunks_doc ON chunks(doc_id);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(title, body, tags, tokenize='porter unicode61');
INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', '1'), ('generation', '0');
"""

DOC_COLUMNS = (
    "id", "kind", "type", "project", "title", "status", "agent", "to_agent", "claimed_by", "priority",
    "tags", "importance", "path", "created", "updated", "version", "mtime", "content_hash",
    "dedupe_hash", "source_key", "meta_json",
)


def _locked(method):
    """Serialize shared-connection reads with outer write transactions."""
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return wrapper


class Index:
    def __init__(self, db_path: Path):
        from .pathio import io_path
        db_path = io_path(db_path)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(db_path), timeout=30, isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=30000")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        self._lock = threading.RLock()
        self._depth = 0
        self._vec_cache: tuple | None = None

    # ---- transactions (cross-process write lock) ---------------------
    @contextmanager
    def transaction(self):
        """BEGIN IMMEDIATE takes SQLite's write lock, which also serializes file writes across processes."""
        with self._lock:
            outer = self._depth == 0
            if outer:
                self.db.execute("BEGIN IMMEDIATE")
            self._depth += 1
            try:
                yield
                if outer:
                    self.db.execute("COMMIT")
            except BaseException:
                if outer:
                    self._vec_cache = None
                    if self.db.in_transaction:
                        self.db.execute("ROLLBACK")
                raise
            finally:
                self._depth -= 1

    def _bump(self) -> None:
        self.db.execute("UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key = 'generation'")

    # ---- meta -----------------------------------------------------------
    @_locked
    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self.db.execute(
                "INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )

    @_locked
    def generation(self) -> int:
        return int(self.get_meta("generation", "0") or 0)

    # ---- docs -----------------------------------------------------------
    def upsert(self, row: dict, chunks: list[dict]) -> None:
        with self._lock:
            # another doc id may already own this path (e.g. a human edited the id)
            stale = self.db.execute("SELECT id FROM docs WHERE path = ? AND id != ?", (row["path"], row["id"])).fetchall()
            for s in stale:
                self._delete_unlocked(s["id"])
            self._delete_chunks(row["id"])
            cols = ", ".join(DOC_COLUMNS)
            marks = ", ".join("?" for _ in DOC_COLUMNS)
            updates = ", ".join(f"{c} = excluded.{c}" for c in DOC_COLUMNS if c != "id")
            self.db.execute(
                f"INSERT INTO docs({cols}) VALUES ({marks}) ON CONFLICT(id) DO UPDATE SET {updates}",
                tuple(row.get(c) for c in DOC_COLUMNS),
            )
            settings = row.get("_index_settings")
            if settings is None:
                self.db.execute("DELETE FROM doc_index_settings WHERE doc_id=?", (row["id"],))
            else:
                self.db.execute("INSERT OR REPLACE INTO doc_index_settings(doc_id, settings) VALUES (?, ?)",
                                (row["id"], settings))
            for c in chunks:
                emb = np.asarray(c["embedding"], dtype=np.float32)
                cur = self.db.execute(
                    "INSERT INTO chunks(doc_id, ord, text, ctx, embedding) VALUES (?, ?, ?, ?, ?)",
                    (row["id"], c["ord"], c["text"], c["ctx"], emb.tobytes()),
                )
                self.db.execute(
                    "INSERT INTO chunks_fts(rowid, title, body, tags) VALUES (?, ?, ?, ?)",
                    (cur.lastrowid, row.get("title") or "", f"{c['ctx']}\n{c['text']}", row.get("tags") or ""),
                )
            self._bump()

    def update_fields(self, doc_id: str, **fields) -> None:
        if not fields:
            return
        with self._lock:
            sets = ", ".join(f"{k} = ?" for k in fields)
            self.db.execute(f"UPDATE docs SET {sets} WHERE id = ?", (*fields.values(), doc_id))
            self._bump()

    def _delete_chunks(self, doc_id: str) -> None:
        self.db.execute("DELETE FROM chunks_fts WHERE rowid IN (SELECT id FROM chunks WHERE doc_id = ?)", (doc_id,))
        self.db.execute("DELETE FROM chunks WHERE doc_id = ?", (doc_id,))

    def _delete_unlocked(self, doc_id: str) -> None:
        self._delete_chunks(doc_id)
        self.db.execute("DELETE FROM doc_index_settings WHERE doc_id = ?", (doc_id,))
        self.db.execute("DELETE FROM docs WHERE id = ?", (doc_id,))

    def delete(self, doc_id: str) -> None:
        with self._lock:
            self._delete_unlocked(doc_id)
            self._bump()

    @_locked
    def doc(self, doc_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM docs WHERE id = ?", (doc_id,)).fetchone()

    @_locked
    def docs(self, where: str = "1=1", params: tuple = (), order: str = "updated DESC", limit: int | None = None):
        sql = f"SELECT * FROM docs WHERE {where} ORDER BY {order}"
        if limit:
            sql += f" LIMIT {int(limit)}"
        return self.db.execute(sql, params).fetchall()

    @_locked
    def path_map(self) -> dict[str, sqlite3.Row]:
        return {r["path"]: r for r in self.db.execute("SELECT id, path, mtime, content_hash, status FROM docs")}

    @_locked
    def find_active(self, column: str, value: str, project: str | None = None,
                    kind: str | None = None) -> sqlite3.Row | None:
        assert column in {"dedupe_hash", "source_key"}
        sql, params = f"SELECT * FROM docs WHERE {column} = ? AND status NOT IN ('superseded', 'archived')", [value]
        if project is not None:
            sql += " AND project = ?"
            params.append(project)
        if kind is not None:
            sql += " AND kind = ?"
            params.append(kind)
        rows = self.db.execute(sql + " ORDER BY updated DESC LIMIT 2", params).fetchall()
        if column == "source_key" and len(rows) > 1:
            raise ConflictError("Multiple records own this scoped key; audit and reconcile them manually.")
        return rows[0] if rows else None

    @_locked
    def chunk_texts(self, chunk_ids: list[int]) -> dict[int, str]:
        if not chunk_ids:
            return {}
        marks = ",".join("?" for _ in chunk_ids)
        return {r["id"]: r["text"] for r in self.db.execute(f"SELECT id, text FROM chunks WHERE id IN ({marks})", chunk_ids)}

    @_locked
    def counts(self) -> dict:
        rows = self.db.execute("SELECT kind, type, status, COUNT(*) n FROM docs GROUP BY kind, type, status").fetchall()
        chunks = self.db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        return {"docs": [dict(r) for r in rows], "chunks": chunks}

    # ---- retrieval primitives ---------------------------------------
    @_locked
    def fts(self, match: str, where: str, params: tuple, limit: int = 50) -> list[tuple[int, str, float]]:
        sql = (
            "SELECT c.id AS cid, c.doc_id AS did, bm25(chunks_fts, 2.0, 1.0, 1.5) AS score "
            "FROM chunks_fts JOIN chunks c ON c.id = chunks_fts.rowid JOIN docs d ON d.id = c.doc_id "
            f"WHERE chunks_fts MATCH ? AND {where} ORDER BY score LIMIT ?"
        )
        try:
            rows = self.db.execute(sql, (match, *params, limit)).fetchall()
        except sqlite3.OperationalError:
            return []
        return [(r["cid"], r["did"], r["score"]) for r in rows]

    @_locked
    def allowed_doc_ids(self, where: str, params: tuple) -> set[str]:
        return {r[0] for r in self.db.execute(f"SELECT d.id FROM docs d WHERE {where}", params)}

    @_locked
    def vectors(self):
        """(chunk_ids, doc_ids, matrix) for all chunks, cached until any process writes."""
        gen = self.generation()
        if self._vec_cache and self._vec_cache[0] == gen:
            return self._vec_cache[1:]
        rows = self.db.execute("SELECT id, doc_id, embedding FROM chunks ORDER BY id").fetchall()
        dims = [len(r["embedding"]) // 4 for r in rows if r["embedding"]]
        dim = max(set(dims), key=dims.count) if dims else 0
        keep = [r for r in rows if r["embedding"] and len(r["embedding"]) // 4 == dim]
        ids = np.array([r["id"] for r in keep], dtype=np.int64)
        doc_ids = [r["doc_id"] for r in keep]
        mat = (
            np.frombuffer(b"".join(r["embedding"] for r in keep), dtype=np.float32).reshape(len(keep), dim)
            if keep else np.zeros((0, 0), dtype=np.float32)
        )
        self._vec_cache = (gen, ids, doc_ids, mat)
        return ids, doc_ids, mat
