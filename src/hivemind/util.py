from __future__ import annotations

import hashlib
import re
import secrets
import time
from datetime import date, datetime, timezone

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def new_id(prefix: str) -> str:
    """Time-sortable id (ULID-style): 10 chars of ms timestamp + 8 random chars."""
    ms = int(time.time() * 1000)
    t = ""
    for _ in range(10):
        t = _CROCKFORD[ms & 31] + t
        ms >>= 5
    rnd = "".join(secrets.choice(_CROCKFORD) for _ in range(8))
    return f"{prefix}_{t}{rnd}"


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def to_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso(value) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime(value.year, value.month, value.day)
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


_SLUG_RE = re.compile(r"[^a-z0-9]+")


def slugify(text: str, max_len: int = 48) -> str:
    s = _SLUG_RE.sub("-", (text or "").lower()).strip("-")
    return s[:max_len].rstrip("-") or "untitled"


_AGENT_RE = re.compile(r"[^a-z0-9._:-]+")


def norm_agent(agent: str | None) -> str:
    a = _AGENT_RE.sub("-", (agent or "").strip().lower()).strip("-")
    return a or "unknown"


def norm_project(project: str | None) -> str:
    if not project or project.strip().lower() in {"", "_global", "global", "none"}:
        return "_global"
    return slugify(project, 64)


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def truncate(text: str, max_chars: int) -> str:
    text = text or ""
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    space = cut.rfind(" ")
    if space > max_chars * 0.7:
        cut = cut[:space]
    return cut.rstrip() + " …"


_HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)\s*#*\s*$", re.M)


def first_heading(body: str) -> str | None:
    m = _HEADING_RE.search(body or "")
    return m.group(1).strip() if m else None


def section(body: str, name: str) -> str:
    """Return the text under a '## <name>' heading (case-insensitive), or ''."""
    pattern = re.compile(rf"^#{{1,6}}\s+{re.escape(name)}\s*$", re.I | re.M)
    m = pattern.search(body or "")
    if not m:
        return ""
    rest = body[m.end():]
    nxt = re.search(r"^#{1,6}\s+", rest, re.M)
    return (rest[: nxt.start()] if nxt else rest).strip()


def zone(name: str):
    """ZoneInfo with a clear fix when the time zone database is missing (Windows without the tzdata package)."""
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    from .errors import HivemindError
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError as e:
        raise HivemindError(f"time zone '{name}' not found. Windows needs the tzdata package: "
                            '& "$env:USERPROFILE\\.hivemind-app\\venv\\Scripts\\python.exe" -m pip install tzdata') from e
