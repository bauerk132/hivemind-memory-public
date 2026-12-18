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
from .pathio import io_path

SERVICE = "hivemind"
KNOWN = {
    "notion-token": "HIVEMIND_NOTION_TOKEN",  # Notion internal integration secret (ntn_…)
    "http-token": "HIVEMIND_TOKEN",           # bearer token for the main `hivemind serve --http` (main client)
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


def _remote_marker(home: Path | str) -> Path:
    # Non-secret state is backed up with the store; secrets/ itself is excluded.
    return io_path(Path(home).expanduser() / 'remote-token-source')


def _http_marker(home: Path | str) -> Path:
    return io_path(Path(home).expanduser() / 'http-token-source')


def _env_latch(home: Path | str, name: str) -> Path:
    return io_path(Path(home).expanduser() / (name + '-env-retired'))


def _mark_remote_dedicated(home: Path | str, backend: str) -> None:
    _mark_source(_remote_marker(home), backend)


def _mark_source(marker: Path, backend: str) -> None:
    try:
        from .store import atomic_write
        atomic_write(marker, backend + '\n')
    except OSError as exc:
        raise HivemindError('Cannot persist dedicated remote-token marker; refusing token fallback.') from exc


def get_secret(name: str, home: Path | str | None = None) -> str | None:
    _check(name)
    if name == 'http-token' and home is not None:
        return _get_http_token(home)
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


def _get_http_token(home: Path | str) -> str | None:
    marker = _http_marker(home)
    latch = _env_latch(home, 'http-token')
    env = os.environ.get(KNOWN['http-token'], '').strip()
    if env:
        if not latch.exists():
            _mark_source(latch, 'retired')
        return env
    if latch.exists():
        return None
    if marker.exists():
        try:
            backend = marker.read_text(encoding='ascii').strip()
            if backend == 'keychain':
                kr = _keyring()
                value = kr.get_password(SERVICE, 'http-token') if kr is not None else None
            elif backend == 'file':
                file = io_path(_file(Path(home), 'http-token'))
                value = file.read_text(encoding='utf-8') if file.exists() else None
            else:
                value = None
        except Exception:
            value = None
        return value.strip() if value and value.strip() else None
    kr = _keyring()
    try:
        value = kr.get_password(SERVICE, 'http-token') if kr is not None else None
    except Exception:
        return None
    backend = 'keychain'
    if not value:
        file = io_path(_file(Path(home), 'http-token'))
        value = file.read_text(encoding='utf-8') if file.exists() else None
        backend = 'file'
    if value and value.strip():
        _mark_source(marker, backend)
        return value.strip()
    return None


def where(name: str, home: Path | str | None = None) -> str:
    """Which backend currently answers for `name` (never returns the value)."""
    _check(name)
    if home is not None and name == 'remote-token':
        return get_remote_token(home)[1]
    if home is not None and name == 'http-token':
        value = get_secret(name, home)
        if not value:
            return 'unavailable:http-token' if _http_marker(home).exists() else 'missing'
        if os.environ.get(KNOWN[name]):
            return f'env:{KNOWN[name]}'
        return _http_marker(home).read_text(encoding='ascii').strip()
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
    if name == 'remote-token':
        _mark_remote_dedicated(home, 'pending')
    elif name == 'http-token':
        _mark_source(_http_marker(home), 'pending')
    if kr is not None:
        kr.set_password(SERVICE, name, value)
        if name in ('http-token', 'remote-token'):
            _mark_source(_remote_marker(home) if name == 'remote-token' else _http_marker(home), 'keychain')
            _env_latch(home, name).unlink(missing_ok=True)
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
    if name in ('http-token', 'remote-token'):
        _mark_source(_remote_marker(home) if name == 'remote-token' else _http_marker(home), 'file')
        _env_latch(home, name).unlink(missing_ok=True)
    return "file"


def get_remote_token(home: Path | str | None) -> tuple[str | None, str]:
    """(value, source) for the connector server's path token.

    Uses `remote-token`. Until `hivemind remote setup --rotate` has run, falls back to `http-token` so an
    existing connector URL keeps working; the source then reads "fallback:http-token"."""
    marker = _remote_marker(home) if home is not None else None
    latch = _env_latch(home, 'remote-token') if home is not None else None
    env = os.environ.get(KNOWN['remote-token'], '').strip()
    if env:
        if latch is not None and not latch.exists():
            _mark_source(latch, 'retired')
        return env, 'env:HIVEMIND_REMOTE_TOKEN'
    if latch is not None and latch.exists():
        return None, 'unavailable:remote-token'
    if marker is not None and marker.exists():
        try:
            backend = marker.read_text(encoding='ascii').strip()
            if backend == 'keychain':
                kr = _keyring()
                value = kr.get_password(SERVICE, 'remote-token') if kr is not None else None
            elif backend == 'file':
                file = io_path(_file(Path(home), 'remote-token'))
                value = file.read_text(encoding='utf-8') if file.exists() else None
            else:
                value = None
        except Exception:
            value = None
        return (value.strip(), backend) if value and value.strip() else (None, 'unavailable:remote-token')
    kr = _keyring()
    try:
        value = kr.get_password(SERVICE, 'remote-token') if kr is not None else None
    except Exception:
        return None, 'unavailable:remote-token'
    source = 'keychain'
    if not value and home is not None:
        file = io_path(_file(Path(home), 'remote-token'))
        value = file.read_text(encoding='utf-8') if file.exists() else None
        source = 'file'
    if value:
        if home is not None:
            _mark_remote_dedicated(home, source)
        return value.strip(), source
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
