"""Backups: nothing is ever pruned from memory, so backups only guard against losing the laptop or the disk.

Each target gets  <root>/Hivemind Backups/<host>/
    mirror/                      exact Markdown copy (browsable in OneDrive / Google Drive)
    snapshots/daily/hivemind-YYYY-MM-DD.zip    kept `keep_daily` days
    snapshots/monthly/hivemind-YYYY-MM.zip     first backup of each month, kept forever by default
    LAST_BACKUP.json
The live SQLite index never sits in a sync folder (sync clients corrupt open databases); a consistent copy
made with SQLite's online-backup API goes inside each zip instead.
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import sqlite3
import stat
import tempfile
import uuid
import zipfile
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path

from .errors import HivemindError
from .util import now_iso

EXCLUDE_DIRS = {"index", "models", "secrets", ".trash", "__pycache__"}
EXCLUDE_FILES = re.compile(r"^(\.tmp-.*|.*\.lock|\.DS_Store)$")
SNAP_RE = re.compile(r"^hivemind-(\d{4}-\d{2}-\d{2})\.zip$")


def host_name() -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", platform.node().split(".")[0] or "laptop")[:40]


def detect_cloud_roots(home_dir: Path | None = None, env: dict | None = None) -> dict[str, list[Path]]:
    """Folders that OneDrive / Google Drive for desktop keep in sync on this machine."""
    h = Path(home_dir or Path.home())
    env = os.environ if env is None else env
    found: dict[str, list[Path]] = {"onedrive": [], "google-drive": []}
    od = [Path(env[k]) for k in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial") if env.get(k)]
    od += sorted(h.glob("Library/CloudStorage/OneDrive*"))  # macOS File Provider
    od += sorted(p for p in h.glob("OneDrive*") if p.is_dir())  # Windows %USERPROFILE%\OneDrive[ - Org], Linux clients
    gd: list[Path] = []
    for p in sorted(h.glob("Library/CloudStorage/GoogleDrive-*")):  # macOS Drive for desktop
        gd.append(p / "My Drive" if (p / "My Drive").is_dir() else p)
    gd += [p for p in (h / "Google Drive" / "My Drive", h / "My Drive", h / "Google Drive") if p.is_dir()]
    if os.name == "nt":  # Drive for desktop mounts a virtual drive, G: by default
        gd += [Path(f"{L}:/My Drive") for L in "GHIJKLMNOPQRSTUVWXYZ" if Path(f"{L}:/My Drive").is_dir()]
    for key, paths in (("onedrive", od), ("google-drive", gd)):
        seen = set()
        for p in paths:
            try:
                rp = p.resolve()
            except OSError:
                continue
            if rp.is_dir() and rp not in seen:
                seen.add(rp)
                found[key].append(p)
        if key == "google-drive":  # prefer ".../My Drive" over its parent when both were found
            found[key] = [p for p in found[key] if not any(q != p and q.parent == p for q in found[key])]
    return found


def resolve_targets(cfg, home_dir: Path | None = None, env: dict | None = None) -> list[dict]:
    b = cfg.backup
    out: list[dict] = []
    for t in b.get("targets", ["auto"]):
        if t == "auto":
            for kind, paths in detect_cloud_roots(home_dir, env).items():
                out += [{"kind": kind, "root": p} for p in paths[:1]]  # first account of each service
        elif t in ("onedrive", "google-drive"):
            out += [{"kind": t, "root": p} for p in detect_cloud_roots(home_dir, env)[t][:1]]
        else:
            out.append({"kind": "folder", "root": Path(t).expanduser()})
    if b.get("local_dir"):
        out.append({"kind": "local", "root": Path(b["local_dir"]).expanduser(), "local": True})
    uniq, seen = [], set()
    for t in out:
        k = str(t["root"])
        if k not in seen:
            seen.add(k)
            uniq.append(t)
    return uniq


def _outside_home(home: Path, destination: Path) -> None:
    root, dest = home.resolve(), destination.resolve()
    if dest == root or root in dest.parents:
        raise HivemindError(f"Backup destination must be outside the live home: {destination}")


def _files(home: Path):
    def fail_scan(error):
        raise HivemindError(f"Cannot scan backup source: {error}") from error

    for dirpath, dirnames, filenames in os.walk(home, onerror=fail_scan, followlinks=False):
        root = Path(dirpath)
        rel_dir = root.relative_to(home)
        dirnames[:] = [d for d in dirnames if not (root / d).is_symlink()
                       and not (rel_dir == Path(".") and d.casefold() in EXCLUDE_DIRS)
                       and d != "__pycache__"]
        for f in filenames:
            if (not (root / f).is_symlink() and not EXCLUDE_FILES.match(f)
                    and not (rel_dir == Path(".") and f == "SNAPSHOT.json")):
                yield rel_dir / f


def _mirror(home: Path, dest: Path) -> dict:
    _outside_home(home, dest)
    # Complete the scan before changing or pruning a previously valid mirror.
    files = list(_files(home))
    dest.mkdir(parents=True, exist_ok=True)
    want = set(files)
    copied = 0
    for rel in files:
        src, dst = home / rel, dest / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(f".tmp-{dst.name}")
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)
        copied += 1
    removed = 0
    def fail_scan(error):
        raise HivemindError(f"Cannot scan backup mirror: {error}") from error
    for dirpath, _dirs, filenames in os.walk(dest, topdown=False, onerror=fail_scan):
        for f in filenames:
            rel = Path(dirpath).relative_to(dest) / f
            if rel not in want:
                (dest / rel).unlink()
                removed += 1
        if Path(dirpath) != dest and not any(Path(dirpath).iterdir()):
            Path(dirpath).rmdir()
    return {"files": len(want), "copied": copied, "removed": removed}


def _sqlite_copy(db_path: Path, out: Path) -> bool:
    if db_path.is_symlink() or db_path.parent.is_symlink() or not db_path.exists():
        return False
    src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)
    dst = sqlite3.connect(str(out))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return True


def make_snapshot(cfg, out_zip: Path) -> dict:
    """Zip of every Markdown/log/config file + a consistent copy of the index. Written atomically."""
    home = cfg.home
    _outside_home(home, out_zip)
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=out_zip.parent, prefix=".tmp-", suffix=".zip")
    os.close(fd)
    n = 0
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as z:
            for rel in _files(home):
                z.write(home / rel, rel.as_posix())
                n += 1
            with tempfile.TemporaryDirectory() as td:
                db_copy = Path(td) / "hivemind.db"
                if _sqlite_copy(cfg.db_path, db_copy):
                    z.write(db_copy, "index/hivemind.db")
            z.writestr("SNAPSHOT.json", json.dumps({"created": now_iso(), "host": host_name(), "files": n}))
        with zipfile.ZipFile(tmp) as z:
            bad = z.testzip()
        if bad:
            raise HivemindError(f"Snapshot verification failed at {bad}")
        os.replace(tmp, out_zip)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return {"zip": str(out_zip), "files": n, "bytes": out_zip.stat().st_size}


def _prune(daily_dir: Path, today: date, keep_daily: int) -> list[str]:
    if keep_daily <= 0 or not daily_dir.exists():
        return []
    cutoff = today - timedelta(days=keep_daily)
    gone = []
    for p in daily_dir.iterdir():
        m = SNAP_RE.match(p.name)
        if m and date.fromisoformat(m.group(1)) < cutoff:
            p.unlink()
            gone.append(p.name)
    return sorted(gone)


def run_backup(cfg, *, today: date | None = None, targets: list[dict] | None = None,
               home_dir: Path | None = None, env: dict | None = None) -> dict:
    today = today or datetime.now().date()
    b = cfg.backup
    targets = targets if targets is not None else resolve_targets(cfg, home_dir, env)
    if not targets:
        raise HivemindError("No backup target: no OneDrive / Google Drive folder found and no [backup] local_dir.")
    keep_daily, keep_monthly = int(b.get("keep_daily", 30)), int(b.get("keep_monthly", 0))
    results, built = [], None
    for t in targets:
        base = Path(t["root"]) / b.get("folder_name", "Hivemind Backups") / host_name()
        res = {"kind": t["kind"], "path": str(base), "ok": False}
        try:
            _outside_home(cfg.home, base)
            if not t.get("local") or b.get("local_mirror", False):
                res["mirror"] = _mirror(cfg.home, base / "mirror")
            daily = base / "snapshots" / "daily" / f"hivemind-{today.isoformat()}.zip"
            if built is None:
                built = make_snapshot(cfg, daily)
            else:  # build once, copy to the other targets
                daily.parent.mkdir(parents=True, exist_ok=True)
                tmp = daily.with_name(f".tmp-{daily.name}")
                shutil.copy2(built["zip"], tmp)
                os.replace(tmp, daily)
            res["snapshot"] = str(daily)
            monthly = base / "snapshots" / "monthly" / f"hivemind-{today:%Y-%m}.zip"
            if not monthly.exists():
                monthly.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(daily, monthly)
                res["monthly"] = str(monthly)
            res["pruned"] = _prune(daily.parent, today, keep_daily)
            if keep_monthly > 0:
                months = sorted(monthly.parent.glob("hivemind-*.zip"))
                for p in months[:-keep_monthly]:
                    p.unlink()
            (base / "LAST_BACKUP.json").write_text(json.dumps(
                {"finished": now_iso(), "date": today.isoformat(), "files": built["files"],
                 "snapshot": daily.name}, indent=2), encoding="utf-8")
            res["ok"] = True
        except Exception as e:  # noqa: BLE001 - one bad target must not stop the others
            res["error"] = f"{type(e).__name__}: {e}"
        results.append(res)
    return {"date": today.isoformat(), "ok": all(r["ok"] for r in results), "targets": results,
            "files": built["files"] if built else 0}


def _stage_restore(source: Path, stage: Path) -> None:
    """Validate and copy a snapshot or mirror without following links."""
    if source.is_file() and source.suffix.lower() == ".zip":
        try:
            with zipfile.ZipFile(source) as archive:
                seen = set()
                entries = archive.infolist()
                for info in entries:
                    name = info.filename
                    parts = name.rstrip("/").split("/")
                    mode = info.external_attr >> 16
                    if (not name or name.startswith("/") or "\\" in name or ":" in name
                            or any(p in ("", ".", "..") for p in parts)
                            or (mode and stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR))
                            or name.rstrip("/") in seen):
                        raise HivemindError(f"Unsafe or duplicate path in snapshot: {name}")
                    seen.add(name.rstrip("/"))
                if archive.testzip() is not None:
                    raise HivemindError("Snapshot contains corrupt files")
                if "SNAPSHOT.json" not in seen:
                    raise HivemindError("Snapshot manifest is missing")
                manifest = json.loads(archive.read("SNAPSHOT.json"))
                files = [i for i in entries if not i.is_dir() and i.filename != "SNAPSHOT.json"
                         and i.filename.split("/")[0].casefold() != "index"]
                if not isinstance(manifest, dict) or type(manifest.get("files")) is not int or manifest["files"] != len(files):
                    raise HivemindError("Snapshot manifest file count does not match")
                for info in files:
                    parts = Path(info.filename).parts
                    if parts[0].casefold() in EXCLUDE_DIRS:
                        raise HivemindError(f"Excluded path in snapshot: {info.filename}")
                    target = stage.joinpath(*parts)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(info) as src, target.open("xb") as dst:
                        shutil.copyfileobj(src, dst)
        except (zipfile.BadZipFile, OSError, ValueError, KeyError) as exc:
            raise HivemindError(f"Invalid snapshot: {exc}") from exc
    elif source.is_dir():
        def fail_walk(error):
            raise HivemindError(f"Cannot read mirror: {error}") from error

        for root, dirs, files in os.walk(source, followlinks=False, onerror=fail_walk):
            root = Path(root)
            for name in dirs + files:
                path = root / name
                if path.is_symlink() or not (path.is_file() or path.is_dir()):
                    raise HivemindError(f"Unsafe mirror entry: {path}")
            dirs[:] = [d for d in dirs if not (root == source and d.casefold() in EXCLUDE_DIRS)]
            for name in files:
                rel = (root / name).relative_to(source)
                if EXCLUDE_FILES.match(name) or rel == Path("SNAPSHOT.json"):
                    continue
                dst = stage / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(root / name, dst)
    else:
        raise HivemindError(f"{source} is neither a snapshot .zip nor a mirror folder.")


def restore(cfg, source: Path, *, force: bool = False) -> dict:
    """Validate and rebuild in a sibling directory, then swap with rollback on failure."""
    import yaml

    from .config import load_config
    from .core import Hivemind
    from .store import parse_markdown, write_doc

    source = Path(source).expanduser().absolute()
    home = Path(cfg.home).expanduser().absolute()
    if source.is_symlink():
        raise HivemindError(f"Restore source must not be a symlink: {source}")
    if home.is_symlink() or (home.exists() and not home.is_dir()):
        raise HivemindError(f"Restore destination is not a directory: {home}")
    if home.exists() and any(home.iterdir()) and not force:
        raise HivemindError(f"{home} already contains data. Re-run with --force (it is moved aside, not deleted).")
    resolved_source, resolved_home = source.resolve(), home.resolve()
    if (resolved_source == resolved_home or resolved_home in resolved_source.parents
            or (source.is_dir() and resolved_source in resolved_home.parents)):
        raise HivemindError("Restore source and destination must not contain each other")
    home.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=f".{home.name}-restore-", dir=home.parent))
    moved = None
    try:
        _stage_restore(source, stage)
        # A mirror or archive must contain recognizable store data, not just arbitrary files.
        recognized = (stage / "hivemind.toml").is_file() or any(
            p.is_file() for root in (stage / "memory", stage / "handoffs")
            for p in root.rglob("*.md")
        )
        if not recognized:
            raise HivemindError("Restore source contains no recognizable Hivemind data")
        try:
            restored_cfg = load_config(stage)
        except Exception as exc:
            raise HivemindError(f"Invalid restored configuration: {exc}") from exc
        # Rebuild locally. A normal sync migrates embeddings to the configured model.
        staged_cfg = replace(restored_cfg, home=stage, sources=[], read_only=True,
                             embedder="hash", embed_model="", llm_enabled=False)
        hm = Hivemind(staged_cfg, auto_sync=False)
        try:
            expected = {}
            for kind, root, src, pattern in hm._roots():
                for path in hm._iter_files(root, pattern):
                    text = path.read_text(encoding="utf-8")
                    if re.match(r"\A---[ \t]*(?:\r?\n|$)", text):
                        match = re.match(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", text, re.S)
                        try:
                            frontmatter = yaml.safe_load(match.group(1)) if match else None
                        except yaml.YAMLError as exc:
                            raise HivemindError(f"Malformed frontmatter: {path}") from exc
                        if not match or not isinstance(frontmatter, dict):
                            raise HivemindError(f"Malformed frontmatter: {path}")
                    meta, _ = parse_markdown(text)
                    if "id" not in meta:
                        doc = hm._prepare(kind, root, src, path, text)
                        write_doc(doc)  # Adoption is confined to the staged copy.
                        doc_id = doc.id
                    else:
                        doc_id = meta["id"]
                    if (not isinstance(doc_id, str) or not doc_id.strip()
                            or doc_id != doc_id.strip() or doc_id in expected):
                        raise HivemindError(f"Malformed or duplicate document ID: {path}")
                    expected[doc_id] = str(path)
            stats = hm.sync(force=True)
            if stats["errors"]:
                raise HivemindError(f"Restore indexing failed: {stats['errors']}")
            actual = {row["id"]: row["path"] for row in hm.index.db.execute("SELECT id, path FROM docs")}
            if actual != expected:
                raise HivemindError("Restored index does not match document IDs and paths")
            with hm.index.transaction():
                for doc_id, path in expected.items():
                    final_path = Path(cfg.home) / Path(path).relative_to(stage)
                    hm.index.db.execute("UPDATE docs SET path = ? WHERE id = ?", (str(final_path), doc_id))
        finally:
            hm.index.db.close()
        if (home / "secrets").exists():
            shutil.copytree(home / "secrets", stage / "secrets", symlinks=True)
        if home.exists():
            moved = home.with_name(f"{home.name}.before-restore-{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex}")
            os.replace(home, moved)
        try:
            os.replace(stage, home)
        except BaseException:
            if moved is not None:
                os.replace(moved, home)
            raise
        return {"restored_to": str(home), "from": str(source),
                "previous_data": str(moved) if moved else None, "reindex": stats}
    finally:
        shutil.rmtree(stage, ignore_errors=True)
