"""Outbound model policy and best-effort credential scrubbing."""
from .redact import redact
from .util import norm_project


def scrub(text: str) -> str:
    return redact(text)[0]


def models_allowed(cfg, project) -> bool:
    """Explicit false denies; unknown scope fails closed when restrictions exist.

    Omitted policies preserve the existing explicitly enabled integrations.
    """
    projects = cfg.projects or {}
    restricted = any('external_models' in v and v['external_models'] is not True for v in projects.values())
    if not project:
        return not restricted
    name = norm_project(project)
    if name not in projects:
        return not restricted
    return projects[name].get('external_models', True) is True
