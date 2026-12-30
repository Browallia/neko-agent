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


_STATUS = re.compile(r"\b(?:HTTP(?: status)?|status(?: code)?)\s*[:=]?\s*(\d{3})\b", re.IGNORECASE)
_QUOTA = re.compile(r"\b(?:insufficient_quota|quota_exceeded|exceeded your (?:monthly |current )?quota"
                    r"|(?:monthly )?quota (?:exceeded|exhausted)|out of credits)\b|额度已(?:耗尽|用完)", re.IGNORECASE)


def failure_kind(error, status=None):
    if isinstance(error, ModelFailure):
        return error.kind
    if isinstance(error, (httpx.ConnectError, httpx.TimeoutException)):
        return "temporary"
    text = str(error)[:2048]
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        if error.response.is_stream_consumed:
            try:
                text = error.response.text[:2048]
            except httpx.ResponseNotRead:
                text = ""
    if status is None and (match := _STATUS.search(text)):
        status = int(match[1])
    if status in (402, 429) and _QUOTA.search(text):
        return "quota_exhausted"
    if status == 401:
        return "login_required"
    if status == 403 or (status == 404 and "model" in text.lower()):
        return "model_unavailable"
    if status in (408, 429, 502, 503, 504):
        return "temporary"
    return None


def failure_notice(kind):
    from backend.core import i18n

    return i18n.t("chat." + kind, "zh", provider="模型服务").replace("模型服务 ", "")


class ModelFailure(RuntimeFailure):
    def __init__(self, kind):
        self.kind = kind
        super().__init__(failure_notice(kind))


class RuntimeRequestRejected(RuntimeFailure):
    """The upstream explicitly rejected the model request."""

    def __init__(self, message: str, *, invalid_history: bool = False):
        super().__init__(message)
        self.invalid_history = invalid_history


def describe_failure(error, meta):
    if kind := failure_kind(error):
        meta["failure_kind"] = kind
        return failure_notice(kind)
    return str(error)


def runtime_request_failure(message: str, *, status: int | None = None) -> RuntimeFailure:
    if kind := failure_kind(message, status):
        return ModelFailure(kind)
    missing_text = bool(_MISSING_TEXT.search(message))
    preview = message[:280]
    if missing_text or status == 400 or _BAD_REQUEST.search(message):
        return RuntimeRequestRejected(preview, invalid_history=missing_text)
    return RuntimeFailure(preview)


def request_error_key(exc: Exception) -> str:
    if kind := failure_kind(exc):
        return "chat." + kind
    if isinstance(exc, RuntimeRequestRejected):
        return "chat.invalid_history" if exc.invalid_history else "chat.invalid_request"
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 400:
        return "chat.invalid_request"
    if isinstance(exc, RuntimeFailure):
        classified = runtime_request_failure(str(exc))
        if isinstance(classified, RuntimeRequestRejected):
            return request_error_key(classified)
    return "chat.provider_error"
