"""Private local search-feedback queue, separate from the rebuildable search index."""
import hashlib
import json
import sqlite3
from contextlib import closing

from .errors import ConflictError, HivemindError
from .redact import redact
from .util import norm_project, now_iso


def record_feedback(hm, query, project, revision, label, source_key, agent=None):
    actor = hm._writer(agent, project)
    if label not in ("outdated", "wrong-project", "useful"):
        raise HivemindError("Invalid feedback label.")
    if not isinstance(query, str) or not query.strip() or not isinstance(source_key, str) or not source_key.strip():
        raise HivemindError("Query and source key are required.")
    if (not isinstance(revision, dict) or set(revision) != {"id", "version", "content_hash"}
            or not isinstance(revision["id"], str) or type(revision["version"]) is not int
            or not isinstance(revision["content_hash"], str) or len(revision["content_hash"]) != 64
            or any(c not in "0123456789abcdef" for c in revision["content_hash"])):
        raise HivemindError("Invalid result revision.")
    clean_query = redact(query.strip())[0]
    payload = {"query_hash": hashlib.sha256(clean_query.encode()).hexdigest(), "project": norm_project(project),
               "revision": revision, "label": label, "actor": actor}
    payload_json = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    key = hashlib.sha256(source_key.encode()).hexdigest()
    dbpath = hm.cfg.db_path.parent / "search-feedback.sqlite3"
    dbpath.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(dbpath), timeout=30)) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS feedback (source_key TEXT PRIMARY KEY, payload TEXT NOT NULL, created TEXT NOT NULL, review_status TEXT NOT NULL)")
        prior = db.execute("SELECT payload FROM feedback WHERE source_key=?", (key,)).fetchone()
        if prior:
            if prior[0] != payload_json:
                raise ConflictError("Feedback source key has a different payload.")
            return {"status": "duplicate", "query_hash": payload["query_hash"]}
        if hm.open_revision(revision["id"], revision["version"], revision["content_hash"])["status"] != "available":
            raise HivemindError("Feedback requires an available search result revision.")
        db.execute("INSERT INTO feedback VALUES (?, ?, ?, ?)", (key, payload_json, now_iso(), "pending"))
        db.commit()
    return {"status": "recorded", "query_hash": payload["query_hash"]}


def list_feedback(hm):
    path = hm.cfg.db_path.parent / "search-feedback.sqlite3"
    if not path.exists():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='feedback'").fetchone():
            return []
        return [{**json.loads(row[0]), "created": row[1], "review_status": row[2]}
                for row in db.execute("SELECT payload, created, review_status FROM feedback ORDER BY created")]


def evaluation_for_query(hm, query, project):
    if not isinstance(query, str) or not query.strip():
        raise HivemindError("Query is required.")
    digest = hashlib.sha256(redact(query.strip())[0].encode()).hexdigest()
    return [row for row in list_feedback(hm)
            if row["query_hash"] == digest and row["project"] == norm_project(project)]
