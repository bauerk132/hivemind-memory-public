"""Secret scrubbing applied to every write. Defense in depth, not a guarantee."""

from __future__ import annotations

import re

_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----")),
    ("anthropic_key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}")),
    ("openai_key", re.compile(r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_\-]{20,}")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("slack_token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}")),
    ("notion_token", re.compile(r"\b(?:secret_|ntn_)[A-Za-z0-9]{30,}")),
    ("stripe_key", re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
]
_URL_CRED = re.compile(r"(\b[a-z][a-z0-9+.-]*://[^\s:/@]+:)([^\s@/]{3,})(@)", re.I)
_BEARER = re.compile(r"(?i)\b(bearer\s+)([A-Za-z0-9._~+/=-]{16,})")
_COOKIE = re.compile(r"(?im)^(\s*(?:set-)?cookie\s*:\s*)(\S.*)$")
_KV = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token|"
    r"client[_-]?secret|refresh[_-]?token|token)\b(\s*[:=]\s*)(['\"]?)([^\s'\"`,;]{8,})"
)
_PLACEHOLDER = re.compile(r"^(\[REDACTED|<|\$\{|\{env:|\$[A-Z_]|\*{3,}|x{6,}|\.\.\.)", re.I)


def redact(text: str | None) -> tuple[str, list[str]]:
    """Return (clean_text, sorted list of finding kinds)."""
    if not text:
        return text or "", []
    found: set[str] = set()

    for kind, rx in _PATTERNS:
        text, n = rx.subn(f"[REDACTED:{kind}]", text)
        if n:
            found.add(kind)

    def _sub_group(kind: str, group: int):
        def fn(m: re.Match) -> str:
            val = m.group(group)
            if _PLACEHOLDER.match(val):
                return m.group(0)
            found.add(kind)
            start, end = m.span(group)
            s0 = m.start(0)
            whole = m.group(0)
            return whole[: start - s0] + f"[REDACTED:{kind}]" + whole[end - s0:]
        return fn

    text = _URL_CRED.sub(_sub_group("url_password", 2), text)
    text = _BEARER.sub(_sub_group("bearer_token", 2), text)
    text = _COOKIE.sub(_sub_group("cookie", 2), text)
    text = _KV.sub(_sub_group("credential", 4), text)
    return text, sorted(found)