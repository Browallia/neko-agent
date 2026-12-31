"""High-confidence credential detection shared by input guards and output redaction."""

import base64
import math
import re
from collections import Counter
from collections.abc import Iterator

_VALUE = r"[A-Za-z0-9._~+/=!@#$%^*-]"
_QUOTED_VALUE = r"[A-Za-z0-9._~+/=!@#$%^&*-]"
_TECH_TAG = r"(?::\d+[a-zA-Z]+)?"
_PEM = re.compile(
    r"-----BEGIN (?P<kind>[A-Z0-9 ]*PRIVATE KEY)-----"
    r"[\s\S]*?(?:-----END (?P=kind)-----|\Z)"
)
_PREFIX_BODY = (
    r"(?:"
    r"sk-(?:(?:proj|ant(?:-api\d+)?|live)-)?(?P<sk>[A-Za-z0-9_-]{16,})"
    r"|gh[posur]_(?P<gh>[A-Za-z0-9]{36})|github_pat_(?P<pat>[A-Za-z0-9_]{30,})"
    r"|glpat-(?P<gl>[A-Za-z0-9_-]{20,})|(?:AKIA|ASIA)(?P<aws>[A-Z0-9]{16})"
    r"|neko_dev_(?P<device>[A-Za-z0-9_-]{24,})"
    r"|xox[baprs]-(?P<slack>[A-Za-z0-9-]{16,}))"
)
_PREFIX = re.compile(r"(?<![A-Za-z0-9_])" + _PREFIX_BODY + r"(?![A-Za-z0-9_-])")
_JWT = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{10,}")
_EMBEDDED_PREFIX = re.compile(_PREFIX_BODY + r"[A-Za-z0-9_-]*|" + _JWT.pattern)
_URL = re.compile(
    r"\b(?:https?|ftp|postgres(?:ql)?|mysql|redis|mongodb(?:\+srv)?|amqp|ssh)://"
    r"(?P<value>[^/?#\s:@`'\"><]*:[^/?#\s@`'\"><]+)(?=@[A-Za-z0-9\[])",
    re.IGNORECASE,
)
_AUTH = re.compile(
    r"(?<![A-Za-z0-9_])(?P<scheme>bearer|basic)[ \t]+(?P<value>[A-Za-z0-9._~+/=-]+)"
    r"(?=$|[\s\"'`,;>}\])）》，。；：！？])",
    re.IGNORECASE,
)
_AUTH_LABEL = r"(?:proxy[_-])?authorization"
_AUTH_HEADER = re.compile(
    rf"""(?<![A-Za-z0-9_.-]){_AUTH_LABEL}["'`]?[ \t]*[:=][ \t]*["'`]?"""
    rf"""(?:(?:Digest|AWS4-HMAC-SHA256)[ \t]+(?P<params>[\w-]+=.*?)(?=\r?$)"""
    rf"""|(?:(?P<scheme>[a-z][a-z0-9._-]*)[ \t]+)?(?P<value>{_VALUE}+)"""
    rf"""(?=$|[\s"'`,;>}}\])）》，。；：！？&]))""",
    re.IGNORECASE | re.MULTILINE,
)
_LABEL = (
    r"(?:[A-Za-z][A-Za-z0-9]*[_-])*"
    r"(?:api[_ -]?key|(?:private|access)[_-]?key|token|password|passwd|passphrase|secret|cookie)"
)
_CODE = r"(?:验证码|授权码|设备码|(?:auth|device|user|verification)[_ -]?code)"
_FIELD_LABEL = re.compile(rf"(?P<code>{_CODE})|{_LABEL}|{_AUTH_LABEL}|密码|口令", re.IGNORECASE)
_ASSIGNMENT = re.compile(
    rf"(?<![A-Za-z0-9_.-])(?:(?:{_LABEL}|密码|口令)|(?P<code>{_CODE}))"
    rf"""["'`]?[ \t]*(?:[:=：]|[是为])[ \t]*"""
    rf"""(?P<quote>["'`])?(?P<value>(?(quote){_QUOTED_VALUE}+|{_VALUE}+){_TECH_TAG})"""
    rf"""(?(quote)(?P=quote)|(?=$|[\s"'`,;:}})\]<>）》，。；：！？&]))""",
    re.IGNORECASE,
)
_FLAG = re.compile(
    rf"""(?<![\w-])--{_LABEL}(?:=|[ \t]+)(?P<quote>["'`])?"""
    rf"""(?P<value>(?(quote){_QUOTED_VALUE}+|{_VALUE}+){_TECH_TAG})"""
    rf"""(?(quote)(?P=quote)|(?=$|[\s"'`;&|)]))""",
    re.IGNORECASE,
)
_DEVICE_CODE = re.compile(
    rf"(?<![A-Za-z0-9_]){_CODE}[ \t]+(?P<value>(?:\d{{4,8}}|[A-Z0-9]{{4}}-[A-Z0-9]{{4}}))(?![\w-])",
)
_PLACEHOLDER = re.compile(
    r"(?:x{3,}|\*+|test\d*|example|your|placeholder|dummy|sample|fake|replace[-_]me|"
    r"(?:(?:your|example|dummy|sample|my[-_]custom|custom)[-_])?"
    r"(?:(?:api|access|bearer)[-_])?(?:token|password|secret|key)(?:[-_]here)?|"
    r"none|null|true|false|undefined|manager|config|policy|reset|login|hashed|context_window)",
    re.IGNORECASE,
)
_PREFIX_LABEL = re.compile(
    r"^(?:neko_dev_|sk-(?:(?:proj|ant(?:-api\d+)?|live)-)?|gh[posur]_|github_pat_|glpat-|(?:AKIA|ASIA)|xox[baprs]-)"
)
_CODE_IDENTIFIER = re.compile(
    r"\$?[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+"
    r"|[a-z]+\d{0,3}(?:[_-](?:[a-z]+\d{0,3}|\d{1,2}[a-z]{0,2}))+"
    r"|[a-z]+\d+(?:\.\d+)+(?::\d+[a-z]+)?"
    r"|\d+[kmgt](?:-\d+[kmgt])+"
)
_CODE_VALUE = re.compile(r"^(?:os\.(?:getenv|environ)|process\.env|env\.|settings\.|config\.)", re.IGNORECASE)
_VERSION_OR_UNIT = re.compile(
    r"(?:v?\d+(?:\.\d+)+(?:[-+](?:alpha|beta|rc|dev|post)\d*)?|v\d+|"
    r"\d+(?:\.\d+)?(?:[kmgt](?:i?b|hz)?|b|hz|ms|us|ns|s|min|h|px|em|rem|fps))",
    re.IGNORECASE,
)


def _entropy(value: str) -> float:
    size = len(value)
    return -sum((n / size) * math.log2(n / size) for n in Counter(value).values())


def _placeholder(value: str) -> bool:
    return bool(_PLACEHOLDER.fullmatch(_PREFIX_LABEL.sub("", value)))


def looks_like_secret_value(value: str) -> bool:
    if (
        len(value) < 8
        or not re.fullmatch(_QUOTED_VALUE + "+" + _TECH_TAG, value)
        or _placeholder(value)
        or _CODE_VALUE.match(value)
        or _VERSION_OR_UNIT.fullmatch(value)
    ):
        return False
    lower = any("a" <= ch <= "z" for ch in value)
    upper = any("A" <= ch <= "Z" for ch in value)
    digits = any(ch.isdigit() for ch in value)
    if value.isdecimal() or _CODE_IDENTIFIER.fullmatch(value):
        return False
    return (
        (digits and (lower or upper))
        or (lower and upper and any(not ch.isalnum() for ch in value))
        or (len(value) >= 16 and _entropy(value) >= 3.2)
    )


def _is_auth_value(scheme: str, value: str) -> bool:
    if _placeholder(value):
        return False
    if scheme.lower() == "basic":
        try:
            user, colon, password = base64.b64decode(value, validate=True).partition(b":")
        except ValueError:
            return False
        return bool(user and colon and password)
    return looks_like_secret_value(value)


def _spans(text: str) -> Iterator[tuple[int, int]]:
    for match in _PEM.finditer(text):
        yield match.span()
    for match in _PREFIX.finditer(text):
        body = match.group(match.lastgroup)
        if match.lastgroup == "device" or (
            not _placeholder(body) and (match.lastgroup != "sk" or looks_like_secret_value(body))
        ):
            yield match.span()
    for match in _JWT.finditer(text):
        yield match.span()
    for match in _URL.finditer(text):
        yield match.span("value")
    for match in _AUTH_HEADER.finditer(text):
        if match["params"]:
            yield match.span("params")
        elif _is_auth_value(match["scheme"] or "", match["value"]):
            yield match.span("value")
        elif match["scheme"] and looks_like_secret_value(match["scheme"]):
            yield match.span("scheme")
    for match in _AUTH.finditer(text):
        if _is_auth_value(match["scheme"], match["value"]):
            yield match.span("value")
    for match in _ASSIGNMENT.finditer(text):
        value = match["value"]
        if looks_like_secret_value(value) or (match["code"] and value.isdecimal() and 4 <= len(value) <= 8):
            yield match.span("value")
    for match in _FLAG.finditer(text):
        if looks_like_secret_value(match["value"]):
            yield match.span("value")
    for match in _DEVICE_CODE.finditer(text):
        yield match.span("value")


def contains_secret(text: str) -> bool:
    return next(_spans(text), None) is not None


def redact_secrets(text: str, replacement: str = "[已脱敏]", *, preserve_lines: bool = False) -> str:
    spans = sorted(_spans(text))
    if not spans:
        return text
    def mask(start, end):
        return replacement + ("".join(re.findall(r"\r\n|[\r\n]", text[start:end])) if preserve_lines else "")

    parts = []
    cursor = 0
    start, end = spans[0]
    for next_start, next_end in spans[1:]:
        if next_start < end:
            end = max(end, next_end)
            continue
        parts.extend((text[cursor:start], mask(start, end)))
        cursor, start, end = end, next_start, next_end
    parts.extend((text[cursor:start], mask(start, end), text[end:]))
    return "".join(parts)


def redact_peer_text(text: str) -> str:
    """Peer fields are not prose: also mask credential-shaped placeholders and embedded tokens."""
    cleaned = redact_secrets(text, "[已隐藏]")

    def mask(match):
        # The short prefix can also be the end of an ordinary word, e.g. "task-".
        if (match.lastgroup == "sk" and match.start() and cleaned[match.start() - 1].isalpha()
                and not looks_like_secret_value(match["sk"])):
            return match[0]
        return "[已隐藏]"

    return _EMBEDDED_PREFIX.sub(mask, cleaned)


def safe_identifier(value: object) -> str:
    """Discard a whole identifier rather than keeping part of a credential."""
    from backend.runtime.step_summary import redact_sensitive

    if (
        not isinstance(value, str) or not value or not value.isprintable()
        or any(ch.isspace() for ch in value)
        or redact_peer_text(value) != value or redact_sensitive(value) != value
    ):
        return ""
    return value


def redact_secret_fields(value, *, redact_text=redact_secrets, mask_labeled=False):
    """Redact text before serialization, optionally hiding even short values of credential fields."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            safe_key = redact_text(key) if isinstance(key, str) else key
            label = _FIELD_LABEL.fullmatch(key.strip()) if isinstance(key, str) else None
            if mask_labeled and isinstance(safe_key, str) and (label or _FIELD_LABEL.fullmatch(safe_key.strip())):
                cleaned[safe_key] = "[已隐藏]"
                continue
            candidate = item.strip() if label and isinstance(item, str) else ""
            if candidate and (
                looks_like_secret_value(candidate)
                or (label["code"] and candidate.isdecimal() and 4 <= len(candidate) <= 8)
                or any(char.isspace() or char in "\"'`;" for char in candidate)
            ):
                safe_item = "[已脱敏]"
            else:
                safe_item = redact_secret_fields(item, redact_text=redact_text, mask_labeled=mask_labeled)
            cleaned[safe_key] = safe_item
        return cleaned
    if isinstance(value, list):
        return [redact_secret_fields(item, redact_text=redact_text, mask_labeled=mask_labeled) for item in value]
    return value


class _SecretDetector:
    """Compatibility for callers that use the old guard as a predicate."""

    search = staticmethod(contains_secret)

    @staticmethod
    def sub(replacement: str, text: str) -> str:
        return redact_secrets(text, replacement)


SECRET = _SecretDetector()
