class HivemindError(Exception):
    """Base error. Messages are written for the calling agent: say what to do next."""


class ConflictError(HivemindError):
    """Optimistic-concurrency or claim conflict."""


class PermissionDenied(HivemindError):
    """Ownership rule or read-only mode blocked the write."""


class NotFound(HivemindError):
    pass