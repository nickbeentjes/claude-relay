"""Domain errors.

Storage, spawn and tool code raise these; the HTTP layer maps them to status
codes and the MCP layer maps them to tool error results. Messages are written
for the remote caller and never contain filesystem paths.
"""

from __future__ import annotations


class RelayError(Exception):
    """Base class for errors that are safe to show to an authenticated caller."""

    status_code = 500

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class InvalidInputError(RelayError):
    status_code = 400


class ForbiddenError(RelayError):
    status_code = 403


class NotFoundError(RelayError):
    status_code = 404


class ConflictError(RelayError):
    status_code = 409


class PayloadTooLargeError(RelayError):
    status_code = 413


class TooManyRequestsError(RelayError):
    status_code = 429


class BackendError(RelayError):
    status_code = 502
