"""Markdown + YAML-frontmatter files are the source of truth. The SQLite index is disposable."""

from __future__ import annotations

import contextlib
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

import yaml

from .util import to_iso

_FM_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)(.*)\Z", re.S)


def _normalize(value):
    if isinstance(value, datetime):
        return to_iso(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _normalize(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_normalize(v) for v in value]
    return value


def parse_markdown(text: str) -> tuple[dict, str]:
    m = _FM_RE.match(text)
    if not m:
        return {}, text
    try:
        meta = yaml.safe_load(m.group(1)) or {}
    except yaml.YAMLError:
        return {}, text
    if not isinstance(meta, dict):
        return {}, text
    return _normalize(meta), m.group(2)


def render_markdown(meta: dict, body: str) -> str:
    fm = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True, default_flow_style=None, width=1000)
    return f"---\n{fm}---\n\n{(body or '').strip()}\n"


def atomic_write(path: Path, text: str) -> None:
    """Write via temp file + fsync + rename so readers never see a half-written file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


@dataclass
class Doc:
    meta: dict
    body: str
    path: Path

    @property
    def id(self) -> str:
        return self.meta.get("id", "")

    @property
    def version(self) -> int:
        try:
            return int(self.meta.get("version", 1))
        except (TypeError, ValueError):
            return 1


def read_doc(path: Path) -> Doc:
    meta, body = parse_markdown(path.read_text(encoding="utf-8", errors="replace"))
    return Doc(meta, body, path)


def write_doc(doc: Doc) -> None:
    atomic_write(doc.path, render_markdown(doc.meta, doc.body))