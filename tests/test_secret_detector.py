import pytest

from backend.runtime.step_summary import redact_sensitive
from backend.safety.policy import redact_preview
from backend.safety.secret_detector import (
    contains_secret,
    redact_peer_text,
    redact_secret_fields,
    redact_secrets,
    safe_identifier,
)


@pytest.mark.parametrize("text", [
    "应用密码是什么？",
    "1. 应用密码：打开 appleid.apple.com",
    "密码为什么总过期",
    "密码是明文存储的吗",
    "token是怎么计算的",
    "token：200k",
    "token：20000000KB",
    "token: v1.23.456",
    "secret manager",
    "password=None",
    "password=null",
    "secret: false",
    "password policy",
    "api_key: os.getenv('KEY')",
    "token=process.env.AUTH_TOKEN",
    "api_key=${SERVICE_KEY}",
    "password: context_window",
    "password: ordinaryEnglishWords表述",
    "Authorization: 授权方式说明",
    "Authorization: Bearer your_token_here",
    "Bearer my_custom_token",
    "".join(("api_key=sk-", "test1234567890123456")),
    "".join(("sk-ant-api03-", "x" * 20)),
    "".join(("ghp_", "x" * 36)),
    "--token=your_token_here",
    "Secret: MY_API_KEY_1",
    "API_KEY=MY_API_KEY_1",
    "TOKEN=GITHUB_TOKEN_V2",
    "api_key: $OPENAI_API_KEY_1",
    "password: db_password_v2",
    "token: oauth2_token",
    "token: oauth2-token",
    "token: utf-8-sig",
    "token: sha256-digest",
    "token: base64-encoded",
    "token: gpt-4o-mini",
    "token: claude-3-5-sonnet",
    "token: 100k-200k",
    "token: llama3.1",
    "token: llama3.1:8b",
    "Authorization: Token your_token_here",
    "Basic aGVsbG8gd29ybGQ=",
    "https://api.example.com/v1?next=hello",
])
def test_technical_prose_and_placeholders_are_preserved(text):
    assert not contains_secret(text)
    assert redact_secrets(text) == text
    assert redact_sensitive(text) == text
    assert redact_preview(text) == text


@pytest.mark.parametrize(("text", "credential"), [
    ("密码是 Abc!9xK2mP7q。", "Abc!9xK2mP7q"),
    ("密码是Abc!9xK2mP7q", "Abc!9xK2mP7q"),
    ("我的密码是Abc!9xK2mP7q。", "Abc!9xK2mP7q"),
    ("口令为Abc!9xK2mP7q", "Abc!9xK2mP7q"),
    ("验证码是839201", "839201"),
    ('password="Abc9&xK2mP7q"', "Abc9&xK2mP7q"),
    ('--password "Abc9&xK2mP7q"', "Abc9&xK2mP7q"),
    ('"api_key":"Abc9xK2mP7q"', "Abc9xK2mP7q"),
    ("`TOKEN=Abc9xK2mP7q`", "Abc9xK2mP7q"),
    ("Authorization: Bearer qJ8kTm2zPv9LsW3h", "qJ8kTm2zPv9LsW3h"),
    ("Authorization: Bearer secret_abc123456", "secret_abc123456"),
    ("--token=tok_secret_999", "tok_secret_999"),
    ("Authorization: Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
    ("Authorization: Basic YWRtaW46YWRtaW4=", "YWRtaW46YWRtaW4="),
    ("Authorization: Token xK9mP2vL8nQ4rT7w", "xK9mP2vL8nQ4rT7w"),
    ("Authorization: ApiKey xK9mP2vL8nQ4rT7w", "xK9mP2vL8nQ4rT7w"),
    ("Authorization: xK9mP2vL8nQ4rT7w", "xK9mP2vL8nQ4rT7w"),
    ("Proxy-Authorization: xK9mP2vL8nQ4rT7w", "xK9mP2vL8nQ4rT7w"),
    ('Authorization: Digest username="alice", response="abc"', 'response="abc"'),
    ("api_key=test_9xK2mP7qL4vN8rW", "test_9xK2mP7qL4vN8rW"),
    ("password=my_secret_12345", "my_secret_12345"),
    ("redis://:pass@host:6379/0", ":pass"),
    ("URL https://alice:hunter2@example.org/path", "alice:hunter2"),
    *[
        (f"记录 {credential}", credential)
        for credential in (
            "".join(("sk-proj-", "9aB3cD4eF5gH6iJ7kL8mN9oP")),
            "".join(("ghp_", "0123456789abcdefghijklmnopqrstuvwxyz")),
            "".join(("github_pat_", "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5")),
            "".join(("glpat-", "A1b2C3d4E5f6G7h8I9j0")),
            "".join(("ASIA", "A1B2C3D4E5F6G7H8")),
            "".join(("AKIA", "A1B2C3D4E5F6G7H8")),
            "".join(("xoxb-", "29384873-1839027-71ab23")),
            ".".join(("eyJhbGciOiJIUzI1NiJ9", "eyJzdWIiOiIxMjMifQ", "A1b2C3d4E5f6")),
        )
    ],
    (
        "\n".join((
            "记录",
            "-----BEGIN " + "PRIVATE KEY-----",
            "private material",
            "-----END " + "PRIVATE KEY-----",
            "结束",
        )),
        "private material",
    ),
])
def test_credentials_are_detected_and_redacted(text, credential):
    assert contains_secret(text)
    assert credential not in redact_secrets(text)
    assert credential not in redact_sensitive(text)
    assert credential not in redact_preview(text)
    assert not contains_secret(redact_secrets(text))


def test_embedded_jwt_is_redacted_and_disqualifies_identifiers():
    jwt = ".".join(("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9", "eyJzdWIiOiIxMjM0NTY3ODkwIn0", "A1b2C3d4E5f6" * 3))
    identifier = f"id{jwt}"
    assert redact_peer_text(identifier) == "id[已隐藏]"
    assert not safe_identifier(identifier)
    assert redact_sensitive(identifier) == "id[已隐藏]"


@pytest.mark.parametrize("identifier", [
    "task-research-summary-model",
    "ideyJzdWIiOiIxMjM0NTY3ODkwIn0",
    "ideyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ",
    "ideyJhbGciOiJIUzI1NiJ9.payload-demo.signature123",
])
def test_peer_text_keeps_non_jwt_identifiers(identifier):
    assert redact_peer_text(identifier) == redact_sensitive(identifier) == safe_identifier(identifier) == identifier


def test_redaction_keeps_json_fields_and_pem_surroundings():
    private_key = "\n".join((
        "-----BEGIN " + "PRIVATE KEY-----",
        "ZHVtbXk=",
        "-----END " + "PRIVATE KEY-----",
    ))
    assert redact_secrets(f"before {private_key} after", "[hidden]") == "before [hidden] after"
    assert redact_secret_fields({"token": "Abc9xK2mP7q", "history": ["应用密码是什么？"]}) == {
        "token": "[已脱敏]", "history": ["应用密码是什么？"],
    }


@pytest.mark.parametrize("prefix", ["gho_", "ghs_", "ghu_", "ghr_"])
def test_additional_github_token_prefixes(prefix):
    token = prefix + "0123456789abcdefghijklmnopqrstuvwxyz"
    assert contains_secret(token)
    assert redact_secrets(token) == "[已脱敏]"
    placeholder = prefix + "x" * 36
    assert not contains_secret(placeholder)


@pytest.mark.parametrize(("text", "expected"), [
    ("https://api.example.com/v1?token=Abc9xK2mP7q&foo=bar", "https://api.example.com/v1?token={mask}&foo=bar"),
    ("a=1&token=Abc9xK2mP7q&next=2&page=3", "a=1&token={mask}&next=2&page=3"),
    ("https://alice:test_pass@10.0.0.1/path", "https://{mask}@10.0.0.1/path"),
    ("https://alice:test@example.org/path", "https://{mask}@example.org/path"),
    ("redis://:pass@host:6379/0", "redis://{mask}@host:6379/0"),
])
def test_redaction_preserves_url_hosts_and_other_query_parameters(text, expected):
    assert redact_secrets(text) == expected.format(mask="[已脱敏]")
    assert redact_sensitive(text) == expected.format(mask="[已隐藏]")
    assert redact_preview(text) == expected.format(mask="[已脱敏]")


def test_step_summary_protects_userinfo_from_email_redaction():
    assert redact_sensitive("(https://alice@example.org/docs).") == "(https://[已隐藏]@example.org/docs)."


def test_structured_fields_redact_whole_values_and_preserve_unrelated_data():
    assert redact_secret_fields({
        "Cookie": "sid=Abc9xK2mP7q; Path=/",
        "secret": "my value with Abc9xK2mP7q",
        "api_key": 'Abc9xK2mP7q"extra',
        "密码": "two words",
        "verification_code": " 839201 ",
        "Authorization": "Basic YWRtaW46YWRtaW4=",
        "token": "GITHUB_TOKEN_V2",
        "my_api_key": "your_token_here",
        "secret_description": "这是一段说明，包含空格 example",
        42: ["密码政策", {"device-code": "339955"}, None],
    }) == {
        "Cookie": "[已脱敏]",
        "secret": "[已脱敏]",
        "api_key": "[已脱敏]",
        "密码": "[已脱敏]",
        "verification_code": "[已脱敏]",
        "Authorization": "[已脱敏]",
        "token": "GITHUB_TOKEN_V2",
        "my_api_key": "your_token_here",
        "secret_description": "这是一段说明，包含空格 example",
        42: ["密码政策", {"device-code": "[已脱敏]"}, None],
    }


@pytest.mark.parametrize("suffix", ["x" * 24, "Ab3_" * 10 + "--"])
def test_device_token_is_detected_and_redacted(suffix):
    device_token = "neko_dev_" + suffix
    text = f"设备凭证：`{device_token}`"
    assert contains_secret(text)
    assert redact_secrets(text) == "设备凭证：`[已脱敏]`"
    assert redact_sensitive(text) == "设备凭证：`[已隐藏]`"
    assert not contains_secret("neko_dev_" + "a" * 23)
