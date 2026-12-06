"""Secrets (Notion token, HTTP token, Gmail app password) live in the OS keychain, never in hivemind.toml.

Lookup order: environment variable → OS keychain (`keyring`: macOS Keychain, Windows Credential Manager,
Secret Service on Linux) → owner-only file `~/.hivemind/secrets/<name>` (fallback when no keychain exists).
"""

from __future__ import annotations

import os
import re
import secrets as _stdlib_secrets
import stat
from pathlib import Path

from .errors import HivemindError

SERVICE = "hivemind"
KNOWN = {
    "notion-token": "HIVEMIND_NOTION_TOKEN",  # Notion internal integration secret (ntn_…)
    "http-token": "HIVEMIND_TOKEN",           # bearer token for the main `hivemind serve --http` (Muse)
    "remote-token": "HIVEMIND_REMOTE_TOKEN",  # path token for the connector server (`serve --http --path-token`)
    "anthropic-api-key": "ANTHROPIC_API_KEY",  # only if you turn on server-side [llm] features
    "gmail-app-password": "HIVEMIND_GMAIL_APP_PASSWORD",  # 16-character Google app password for the recap email
    "claude-oauth-token": "CLAUDE_CODE_OAUTH_TOKEN",  # optional: `claude setup-token`, if the scheduler can't log in
}


def _check(name: str) -> str:
    if name not in KNOWN:
        raise HivemindError(f"Unknown secret '{name}'. Known: {', '.join(KNOWN)}")
    return name


def _keyring():
    if os.environ.get("HIVEMIND_NO_KEYCHAIN"):
        return None
    try:
        import keyring  # type: ignore
        from keyring.backends import fail  # type: ignore
    except ImportError:
        return None
    try:
        if isinstance(keyring.get_keyring(), fail.Keyring):
            return None
    except Exception:  # noqa: BLE001
        return None
    return keyring


def _file(home: Path, name: str) -> Path:
    return Path(home).expanduser() / "secrets" / name


def get_secret(name: str, home: Path | str | None = None) -> str | None:
    _check(name)
    if os.environ.get(KNOWN[name]):
        return os.environ[KNOWN[name]].strip()
    kr = _keyring()
    if kr is not None:
        try:
            v = kr.get_password(SERVICE, name)
            if v:
                return v.strip()
        except Exception:  # noqa: BLE001
            pass
    if home is not None:
        f = _file(Path(home), name)
        if f.exists():
            return f.read_text(encoding="utf-8").strip() or None
    return None


def where(name: str, home: Path | str | None = None) -> str:
    """Which backend currently answers for `name` (never returns the value)."""
    _check(name)
    if os.environ.get(KNOWN[name]):
        return f"env:{KNOWN[name]}"
    kr = _keyring()
    if kr is not None:
        try:
            if kr.get_password(SERVICE, name):
                return "keychain"
        except Exception:  # noqa: BLE001
            pass
    if home is not None and _file(Path(home), name).exists():
        return "file"
    return "missing"


def describe(value: str) -> str:
    """What a secret looks like, without revealing it."""
    v = value or ""
    bits = [f"{len(v)} character{'' if len(v) == 1 else 's'}"]
    if any(ord(c) < 32 or ord(c) == 127 for c in v):
        bits.append("includes control characters (often Ctrl+V that didn't paste)")
    if any(not c.isascii() for c in v):
        bits.append("includes non-ASCII characters")
    if v and not v.isalpha():
        bits.append("includes non-letters")
    return ", ".join(bits)


def normalize(name: str, value: str, check: bool = True) -> str:
    value = (value or "").strip()
    if name == "gmail-app-password":
        value = "".join(value.split())  # Google shows it as 4 groups of 4; drop every kind of space
        if check and not re.fullmatch(r"[A-Za-z]{16}", value):
            raise HivemindError(
                f"That doesn't look like a Google app password (16 letters); got {describe(value)}. Nothing stored. "
                "Copy it again, then run:  Get-Clipboard | hivemind secrets set gmail-app-password   "
                "(macOS: pbpaste | hivemind secrets set gmail-app-password). Use --no-check to store it anyway.")
    return value


def set_secret(name: str, value: str, home: Path | str, backend: str = "auto", check: bool = True) -> str:
    _check(name)
    value = normalize(name, value, check)
    if not value:
        raise HivemindError("Empty secret; nothing stored.")
    kr = _keyring() if backend in ("auto", "keychain") else None
    if backend == "keychain" and kr is None:
        raise HivemindError("No OS keychain available. pip install keyring, or use --backend file.")
    if kr is not None:
        kr.set_password(SERVICE, name, value)
        return "keychain"
    f = _file(Path(home), name)
    f.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(f.parent, 0o700)
    except OSError:
        pass
    fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, stat.S_IRUSR | stat.S_IWUSR)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(value)
    return "file"


def get_remote_token(home: Path | str | None) -> tuple[str | None, str]:
    """(value, source) for the connector server's path token.

    Uses `remote-token`. Until `hivemind remote setup --rotate` has run, falls back to `http-token` so an
    existing connector URL keeps working; the source then reads "fallback:http-token"."""
    value = get_secret("remote-token", home)
    if value:
        return value, where("remote-token", home)
    value = get_secret("http-token", home)
    if value:
        return value, "fallback:http-token"
    return None, "missing"


def delete_secret(name: str, home: Path | str) -> list[str]:
    _check(name)
    removed = []
    kr = _keyring()
    if kr is not None:
        try:
            kr.delete_password(SERVICE, name)
            removed.append("keychain")
        except Exception:  # noqa: BLE001
            pass
    f = _file(Path(home), name)
    if f.exists():
        f.unlink()
        removed.append("file")
    return removed


def generate_token() -> str:
    return _stdlib_secrets.token_urlsafe(32)