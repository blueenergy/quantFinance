"""KB adapter exceptions."""
from __future__ import annotations

from typing import Optional


class KbError(Exception):
    """Base class for adapter errors."""


class WeKnoraError(KbError):
    def __init__(self, message: str, *, status_code: Optional[int] = None):
        super().__init__(message)
        self.status_code = status_code


class WeKnoraHTTPError(WeKnoraError):
    def __init__(self, message: str, *, status_code: int, body: str = ""):
        super().__init__(message, status_code=status_code)
        self.body = body


class WeKnoraAuthError(WeKnoraError):
    pass


class WeKnoraCircuitOpen(WeKnoraError):
    pass


class LlmError(KbError):
    pass


class LlmNotConfigured(LlmError):
    pass
