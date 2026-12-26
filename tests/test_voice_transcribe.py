import asyncio
import io
import json
import tempfile
from pathlib import Path

import httpx
import pytest

from backend import app as web
from backend.api import voice
from backend.core import config, storage


def setup_voice(key=None):
    storage.set_settings(
        {"stt_base_url": "http://127.0.0.1:8080/v1", "stt_model": "custom-whisper"}
    )
    if key:
        path = config.ROOT / "secrets.json"
        path.write_text(json.dumps({"STT_API_KEY": key}))
        path.chmod(0o600)


def upstream(monkeypatch, handler):
    monkeypatch.setattr(
        voice,
        "_upstream_client",
        lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            trust_env=False,
            follow_redirects=False,
        ),
    )


def test_default_disabled_and_endpoint_write_requires_master(batch_a_client):
    service = web.app.state.devices
    paired = service.redeem(service.issue()["code"], "phone", "ios")["token"]

    async def check():
        async with batch_a_client() as client:
            default = await client.post(voice.PATH)
            assert default.status_code == 200 and default.json()["enabled"] is False
            public = (await client.get("/api/settings")).json()
            assert public["stt_configured"] is False
            blocked = await client.put(
                "/api/settings", json={"stt_base_url": "http://voice.example.com/v1"}
            )
            assert blocked.status_code == 400
            enabled = await client.put(
                "/api/settings",
                json={
                    "stt_base_url": "http://[::1]:9000/v1/",
                    "stt_model": "new-model",
                    "delivery_daily_preset": "strict",
                },
            )
            assert (
                enabled.status_code == 200 and enabled.json()["stt_configured"] is True
            )
            assert enabled.json()["delivery_daily_limit"] == "5"
            persisted = storage.get_settings()
            assert persisted["stt_model"] == "new-model"
            assert persisted["delivery_daily_preset"] == "strict"
            assert (
                "stt_model" not in enabled.json()
                and "stt_base_url" not in enabled.json()
            )
        async with batch_a_client(
            paired, peer="192.0.2.25", host="agent.example.com"
        ) as phone:
            blocked = await phone.put(
                "/api/settings", json={"stt_base_url": "https://voice.example.com/v1"}
            )
            assert blocked.status_code == 403
        async with batch_a_client(None) as unauthorized:
            assert (await unauthorized.post(voice.PATH)).status_code == 401

    asyncio.run(check())


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://voice.example.com/v1?",
        "https://user:pass@voice.example.com/v1",
        "https://voice.example.com/#",
        "https://169.254.169.254/v1",
        "https://[::ffff:169.254.169.254]/v1",
        "https://100.100.100.200/v1",
        "https://metadata.google.internal/v1",
        "https://10.1.2.3/v1",
        "https://127.1/v1",
        "http://voice.example.com/v1",
    ],
)
def test_invalid_endpoint(endpoint):
    with pytest.raises(ValueError):
        config.validate_stt_endpoint(endpoint)


def test_large_upload_does_not_spool_and_removes_secrets(batch_a_client, monkeypatch):
    setup_voice("opaque-test-stt-credential")
    redactable = "sk-Jd29xK94WZu782hd3A9bcv"
    audio = b"Neko audio marker" + b"a" * (2 * 1024 * 1024)
    called = []

    def handler(request):
        called.append(request)
        assert request.url == "http://127.0.0.1:8080/v1/audio/transcriptions"
        assert request.headers["Authorization"] == "Bearer opaque-test-stt-credential"
        assert b'filename="recording.webm"' in request.content
        assert audio in request.content and b"custom-whisper" in request.content
        body = json.dumps(
            {"text": f"文字 {redactable} opaque-test-stt-credential"}
        ).encode()
        return httpx.Response(200, stream=httpx.ByteStream(body))

    def no_temp(*a, **kw):
        pytest.fail("audio attempted to create a temporary file")

    upstream(monkeypatch, handler)
    for attr in ("TemporaryFile", "NamedTemporaryFile", "SpooledTemporaryFile"):
        monkeypatch.setattr(tempfile, attr, no_temp)
    monkeypatch.setattr("starlette.formparsers.SpooledTemporaryFile", no_temp)

    async def check():
        async with batch_a_client() as client:
            response = await client.post(
                voice.PATH,
                files={
                    "audio": (
                        "client-name.webm",
                        io.BytesIO(audio),
                        "audio/webm; codecs=opus",
                    )
                },
            )
            assert response.status_code == 200, response.text
            assert response.headers["cache-control"] == "no-store"
            assert response.json() == {
                "enabled": True,
                "text": "文字 [已脱敏] [已脱敏]",
            }
            assert len(called) == 1

    asyncio.run(check())
    with storage.database() as db:
        assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 0
    assert not (Path(config.ROOT) / "uploads" / "client-name.webm").exists()


def test_upload_limits_and_errors(batch_a_client, monkeypatch):
    setup_voice()
    called = []

    def timeout(request):
        called.append(request)
        raise httpx.ReadTimeout("do not return upstream details")

    upstream(monkeypatch, timeout)

    async def check():
        async with batch_a_client() as client:
            body_over = await client.post(
                voice.PATH,
                content=b"",
                headers={"content-length": str(voice.BODY_BYTES + 1)},
            )
            assert body_over.status_code == 413
            file_over = await client.post(
                voice.PATH,
                files={"audio": ("a.mp4", b"z" * (voice.AUDIO_BYTES + 1), "audio/mp4")},
            )
            assert file_over.status_code == 413
            bad = await client.post(
                voice.PATH, files={"audio": ("a.txt", b"x", "text/plain")}
            )
            assert bad.status_code == 400
            for part in (
                {"file": ("a.ogg", b"x", "audio/ogg")},
                {"audio": ("a.ogg", b"", "audio/ogg")},
            ):
                assert (await client.post(voice.PATH, files=part)).status_code == 400
            malformed = await client.post(
                voice.PATH,
                content=b"--test\r\n",
                headers={"content-type": "multipart/form-data; boundary=test"},
            )
            assert malformed.status_code == 400
            assert not called
            failed = await client.post(
                voice.PATH, files={"audio": ("a.wav", b"recording", "audio/wav")}
            )
            assert (
                failed.status_code == 502 and failed.json()["detail"] == voice.FAILURE
            )
            assert len(called) == 1

    asyncio.run(check())


def test_dns_is_pinned_and_private_answers_blocked(batch_a_client, monkeypatch):
    storage.set_settings({"stt_base_url": "https://voice.example.com:444/v1"})
    calls = []

    def redirect(request):
        calls.append(request)
        assert request.url.host == "1.1.1.1"
        assert request.headers["host"] == "voice.example.com:444"
        assert request.extensions["sni_hostname"] == "voice.example.com"
        return httpx.Response(307, headers={"location": "http://localhost/redir"})

    upstream(monkeypatch, redirect)

    async def check():
        loop = asyncio.get_running_loop()
        answers = ["1.1.1.1", "1.0.0.1", "8.8.8.8", "9.9.9.9", "169.254.169.254"]

        async def lookup(host, port, **kw):
            assert host == "voice.example.com" and port == 444
            return [(None, None, None, None, (ip, port)) for ip in answers]

        monkeypatch.setattr(loop, "getaddrinfo", lookup)
        async with batch_a_client() as client:
            audio = {"audio": ("a.ogg", b"test", "audio/ogg")}
            blocked = await client.post(voice.PATH, files=audio)
            assert blocked.status_code == 400 and not calls
            answers.pop()
            rejected = await client.post(voice.PATH, files=audio)
            assert rejected.status_code == 502 and len(calls) == 1

    asyncio.run(check())


@pytest.mark.parametrize(
    "outcome", ["ipv4-only", "fallback", "exhausted", "read-timeout"]
)
def test_dual_stack_tries_distinct_pinned_addresses_within_budget(
    batch_a_client, monkeypatch, outcome
):
    storage.set_settings({"stt_base_url": "https://voice.example.com:444/v1"})
    v6 = "2606:4700:4700::1111"
    v4, second_v4 = "1.1.1.1", "1.0.0.1"
    answers = [v6, v6, v4, v4, second_v4, "2606:4700:4700::1001", "8.8.8.8"]
    calls, lookups = [], []

    async def lookup(host, port, **kwargs):
        lookups.append((host, port))
        return [(None, None, None, None, (ip, port)) for ip in answers]

    def handler(request):
        address = request.url.host
        calls.append(address)
        assert request.headers["host"] == "voice.example.com:444"
        assert request.extensions["sni_hostname"] == "voice.example.com"
        assert request.url.path == "/v1/audio/transcriptions"
        if outcome == "read-timeout":
            raise httpx.ReadTimeout("response failed", request=request)
        if (
            outcome == "ipv4-only"
            and address == v4
            or outcome == "fallback"
            and address == second_v4
        ):
            assert b"sample-audio" in request.content
            return httpx.Response(200, stream=httpx.ByteStream(b'{"text":"ok"}'))
        failure = httpx.ConnectTimeout if address == v4 else httpx.ConnectError
        raise failure("connection failed", request=request)

    upstream(monkeypatch, handler)

    async def check():
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
        async with batch_a_client() as client:
            response = await client.post(
                voice.PATH, files={"audio": ("a.ogg", b"sample-audio", "audio/ogg")}
            )
        if outcome in {"ipv4-only", "fallback"}:
            assert response.status_code == 200 and response.json()["text"] == "ok"
        else:
            assert (
                response.status_code == 502
                and response.json()["detail"] == voice.FAILURE
            )

    asyncio.run(check())
    assert lookups == [("voice.example.com", 444)]
    assert calls == (
        [v4] if outcome in {"ipv4-only", "read-timeout"} else [v4, v6, second_v4]
    )


def test_voice_concurrency_rejects_third_request_and_releases_slots(
    batch_a_client, monkeypatch
):
    setup_voice()

    async def check():
        ready, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def handler(request):
            calls.append(request)
            if len(calls) == 2:
                ready.set()
            await release.wait()
            return httpx.Response(200, stream=httpx.ByteStream(b'{"text":"ok"}'))

        upstream(monkeypatch, handler)
        async with batch_a_client() as client:

            async def send():
                return await client.post(
                    voice.PATH, files={"audio": ("a.ogg", b"ok", "audio/ogg")}
                )

            pending = [asyncio.create_task(send()) for _ in range(2)]
            try:
                await asyncio.wait_for(ready.wait(), timeout=3)
                busy = await asyncio.wait_for(send(), timeout=3)
                assert busy.status_code == 429 and len(calls) == 2
            finally:
                release.set()
                admitted = await asyncio.gather(*pending)
            assert [response.status_code for response in admitted] == [200, 200]
            assert (await send()).status_code == 200 and len(calls) == 3
            assert web.app.state.voice_active == 0

    asyncio.run(check())


def test_insecure_secrets_permissions_refuse_voice_request(batch_a_client, monkeypatch):
    setup_voice("private-stt-key")
    (config.ROOT / "secrets.json").chmod(0o644)

    def unexpected(request):
        pytest.fail("a request using an insecure credential file reached upstream")

    upstream(monkeypatch, unexpected)

    async def check():
        async with batch_a_client() as client:
            failed = await client.post(
                voice.PATH, files={"audio": ("a.ogg", b"ok", "audio/ogg")}
            )
            assert (
                failed.status_code == 502 and failed.json()["detail"] == voice.FAILURE
            )
            assert "private-stt-key" not in failed.text

    asyncio.run(check())


def test_paired_voice_authentication_does_not_touch_last_seen(
    batch_a_client, monkeypatch
):
    setup_voice()
    service = web.app.state.devices
    token = service.redeem(service.issue()["code"], "phone", "ios")["token"]
    authenticate = service.authenticate
    touches = []

    def observe(token, *, touch=True):
        touches.append(touch)
        return authenticate(token, touch=touch)

    monkeypatch.setattr(service, "authenticate", observe)
    upstream(
        monkeypatch,
        lambda request: httpx.Response(200, stream=httpx.ByteStream(b'{"text":"ok"}')),
    )

    async def check():
        async with batch_a_client(
            token, peer="192.0.2.25", host="agent.example.com"
        ) as phone:
            reply = await phone.post(
                voice.PATH, files={"audio": ("a.ogg", b"ok", "audio/ogg")}
            )
            assert reply.status_code == 200 and reply.json() == {
                "enabled": True,
                "text": "ok",
            }

    asyncio.run(check())
    assert touches and not any(touches)
