"""Identify explicit input rejections without exposing provider error bodies."""

import re

import httpx

from backend.runtime.adapters.base import RuntimeFailure

_MISSING_TEXT = re.compile(r"\bmissing text in content of type [\"']?text\b", re.IGNORECASE)
_BAD_REQUEST = re.compile(
    r"\b(?:invalid_?parameter|invalid_request(?:_error)?|bad_?request)\b"
    r"|(?:\b(?:HTTP(?: status)?|status(?: code)?)\s*[:=]?\s*400\b)"
    r"|(?:\b400\s+Bad Request\b)",
    re.IGNORECASE,
)


class RuntimeRequestRejected(RuntimeFailure):
    """The upstream explicitly rejected the model request."""

    def __init__(self, message: str, *, invalid_history: bool = False):
        super().__init__(message)
        self.invalid_history = invalid_history


def runtime_request_failure(message: str, *, status: int | None = None) -> RuntimeFailure:
    missing_text = bool(_MISSING_TEXT.search(message))
    preview = message[:280]
    if missing_text or status == 400 or _BAD_REQUEST.search(message):
        return RuntimeRequestRejected(preview, invalid_history=missing_text)
    return RuntimeFailure(preview)


def request_error_key(exc: Exception) -> str:
    if isinstance(exc, RuntimeRequestRejected):
        return "chat.invalid_history" if exc.invalid_history else "chat.invalid_request"
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 400:
        return "chat.invalid_request"
    if isinstance(exc, RuntimeFailure):
        classified = runtime_request_failure(str(exc))
        if isinstance(classified, RuntimeRequestRejected):
            return request_error_key(classified)
    return "chat.provider_error"
