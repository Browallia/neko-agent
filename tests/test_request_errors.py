import httpx
import pytest

from backend.core import i18n
from backend.runtime.request_errors import request_error_key, runtime_request_failure


@pytest.mark.parametrize(("message", "status", "key"), [
    ("Missing text in content of type text.", None, "chat.invalid_history"),
    ("InvalidParameter: unsupported effort", None, "chat.invalid_request"),
    ("Bad Request", 400, "chat.invalid_request"),
    ("field value rejected", 400, "chat.invalid_request"),
    ("HTTP 429", None, "chat.provider_error"),
    ("connection interrupted", None, "chat.provider_error"),
])
def test_model_error_copy(message, status, key):
    assert request_error_key(runtime_request_failure(message, status=status)) == key
    if key != "chat.provider_error":
        assert "登录" not in i18n.t(key, "zh", provider="Example")
        assert "sign-in" not in i18n.t(key, "en", provider="Example")


def test_http_400_classification_does_not_display_response_body():
    request = httpx.Request("POST", "https://example.test/model")
    response = httpx.Response(400, request=request, text="not for display")
    with pytest.raises(httpx.HTTPStatusError) as exc:
        response.raise_for_status()
    key = request_error_key(exc.value)
    assert key == "chat.invalid_request"
    assert "not for display" not in i18n.t(key, "en", provider="Example")
