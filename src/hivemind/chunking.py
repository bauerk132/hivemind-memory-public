"""Heading-aware Markdown chunking with overlap."""

from __future__ import annotations

import re

_HEAD = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")


def split_sections(body: str) -> list[tuple[str, str]]:
    sections: list[tuple[str, str]] = []
    path: list[str] = []
    current = ""
    buf: list[str] = []
    for line in body.splitlines():
        m = _HEAD.match(line)
        if m:
            if "".join(buf).strip():
                sections.append((current, "\n".join(buf).strip()))
            level = len(m.group(1))
            path = path[: level - 1]
            while len(path) < level - 1:
                path.append("")
            path.append(m.group(2).strip())
            current = " > ".join(p for p in path if p)
            buf = [line]
        else:
            buf.append(line)
    if "".join(buf).strip():
        sections.append((current, "\n".join(buf).strip()))
    return sections


def chunk_markdown(body: str, max_chars: int = 1400, overlap: int = 200) -> list[tuple[str, str]]:
    """Return [(section_path, text)]. Short docs stay whole; long ones split by heading, then paragraph."""
    body = (body or "").strip()
    if len(body) <= max_chars:
        return [("", body)]
    overlap = max(0, min(overlap, max_chars // 3))
    chunks: list[tuple[str, str]] = []
    for sec, text in split_sections(body):
        if len(text) <= max_chars:
            chunks.append((sec, text))
            continue
        cur = ""
        for para in re.split(r"\n\s*\n", text):
            step = max_chars - overlap
            pieces = [para] if len(para) <= max_chars else [para[i:i + max_chars] for i in range(0, len(para), step)]
            for piece in pieces:
                if cur and len(cur) + len(piece) + 2 > max_chars:
                    chunks.append((sec, cur))
                    tail = cur[-overlap:] if overlap else ""
                    cur = f"{tail}\n\n{piece}" if tail else piece
                    if len(cur) > max_chars:
                        cur = piece
                else:
                    cur = f"{cur}\n\n{piece}" if cur else piece
        if cur:
            chunks.append((sec, cur))
    return chunks or [("", body[:max_chars])]