"""Typed application errors mapped to a stable JSON envelope by the API layer."""

from __future__ import annotations


class IdeError(Exception):
    """Base error carrying an HTTP status and a stable machine-readable code."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class ValidationError(IdeError):
    def __init__(self, message: str, code: str = "INVALID_REQUEST") -> None:
        super().__init__(400, code, message)


class NotFoundError(IdeError):
    def __init__(self, message: str = "Not found", code: str = "NOT_FOUND") -> None:
        super().__init__(404, code, message)


class ConflictError(IdeError):
    def __init__(self, message: str, code: str = "CONFLICT") -> None:
        super().__init__(409, code, message)


class PolicyError(IdeError):
    def __init__(self, message: str, code: str = "POLICY_DENIED", status: int = 403) -> None:
        super().__init__(status, code, message)
