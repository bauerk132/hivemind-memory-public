from __future__ import annotations

from importlib import resources


def template_text(*parts: str) -> str:
    node = resources.files("hivemind").joinpath("templates", *parts)
    return node.read_text(encoding="utf-8")


def protocol_text() -> str:
    return template_text("AGENTS.md")


def iter_templates(prefix: str = "clients"):
    root = resources.files("hivemind").joinpath("templates", prefix)

    def walk(node, rel=""):
        for child in sorted(node.iterdir(), key=lambda c: c.name):
            path = f"{rel}/{child.name}" if rel else child.name
            if child.is_dir():
                yield from walk(child, path)
            else:
                yield path, child.read_text(encoding="utf-8")

    yield from walk(root)