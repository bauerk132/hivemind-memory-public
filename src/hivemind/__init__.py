"""Hivemind: local-first shared memory + handoffs for multi-agent setups."""

__version__ = "0.2.5"

from .errors import ConflictError, HivemindError, NotFound, PermissionDenied  # noqa: F401


def __getattr__(name):  # lazy so `python -m hivemind --help` stays fast
    if name == "Hivemind":
        from .core import Hivemind

        return Hivemind
    raise AttributeError(name)