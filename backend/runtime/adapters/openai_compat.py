"""OpenAI-compatible (DeepSeek) and local Ollama streaming runtime adapters."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from contextlib import aclosing
from dataclasses import replace
from typing import Any
from urllib.parse import urlsplit

import httpx

from backend.core import config
from backend.core.web_search_config import openai_compat_native_search
from backend.runtime.adapters.base import (
    RuntimeEvent,
    RuntimeFailure,
    RuntimeHealth,
    RuntimeTurn,
)
from backend.runtime.web_routing import (
    NativeCapability,
    NativeSearchFailure,
    search_rejected,
)
from backend.runtime.web_text import PROTOCOL, parse_web_calls
from backend.runtime.web_tools import WEB_TOOLS


async def _check_response(response: httpx.Response, native: bool) -> None:
    if native and response.is_error:
        await response.aread()
        if search_rejected(RuntimeFailure(f"{response.status_code} {response.text[:5000]}")):
            raise NativeSearchFailure("上游拒绝原生网页搜索")
    response.raise_for_status()


def _check_cancel(cancel_event: asyncio.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise asyncio.CancelledError("runtime cancelled")


def _usage_event(usage: dict) -> RuntimeEvent | None:
    total = usage.get("total_tokens")
    prompt = usage.get("prompt_tokens")
    completion = usage.get("completion_tokens")
    if not isinstance(total, int):
        if not isinstance(prompt, int) or not isinstance(completion, int):
            return None
        total = prompt + completion
    cached = (usage.get("prompt_tokens_details") or {}).get(
        "cached_tokens", usage.get("prompt_cache_hit_tokens")
    )
    return RuntimeEvent("usage", total, {
        "input_tokens": prompt, "output_tokens": completion, "cached_input_tokens": cached,
        "context_tokens": prompt,
    })


class OpenAICompatAdapter:
    """Streaming Chat Completions adapter for DeepSeek and OpenAI-compatible APIs."""

    name = "deepseek"
    supports_auxiliary = True

    def __init__(
        self, url: str | None = None, headers: dict[str, str] | None = None,
        *, native_web_search: bool = False,
    ):
        self.url = url
        self.headers = headers
        self._native_web_search = native_web_search

    @property
    def auxiliary_model(self):
        return config.DEEPSEEK_MODEL if self.url is None else ""

    @property
    def native_web_search(self):
        return self._native_web_search if self.url is not None else openai_compat_native_search()

    def web_capability_key(self):
        return self.url or config.DEEPSEEK_BASE_URL

    def native_web_capability(self, turn: RuntimeTurn) -> NativeCapability:
        return "yes" if self.native_web_search else "no"

    def is_configured(self) -> bool:
        return bool(self.url or config.DEEPSEEK_API_KEY)

    async def probe_health(self) -> RuntimeHealth:
        if not self.is_configured():
            return RuntimeHealth(False, "unconfigured", "未配置 DeepSeek API Key", auth_required=True)
        return RuntimeHealth(True, "ready", "DeepSeek API 已配置")

    async def stream(
        self, turn: RuntimeTurn, cancel_event: asyncio.Event | None = None
    ) -> AsyncIterator[RuntimeEvent]:
        if not self.is_configured():
            raise RuntimeFailure("未配置 DeepSeek API Key")
        if self.url is None:
            config.validate_deepseek_endpoint()

        model = (turn.model or "").strip() or config.DEEPSEEK_MODEL
        body: dict[str, Any] = {
            "model": model,
            "messages": turn.messages,
            "stream": turn.stream_response,
            "max_tokens": turn.max_output_tokens or (512 if turn.auxiliary else 2048),
        }
        if turn.isolated_auxiliary and turn.effort.lower() in ("minimal", "low"):
            body["reasoning_effort"] = turn.effort.lower()
        if turn.stream_response:
            body["stream_options"] = {"include_usage": True}
        native_search = turn.web_backend == "native"
        if native_search:
            body["web_search_options"] = {}
        if turn.tools:
            body["tools"] = turn.tools
            body["tool_choice"] = "auto"
        elif turn.json_mode:
            body["response_format"] = {"type": "json_object"}

        headers = (
            {"Authorization": "Bearer " + config.DEEPSEEK_API_KEY}
            if self.url is None else self.headers or {}
        )
        url = self.url or config.DEEPSEEK_BASE_URL + "/chat/completions"
        if not turn.stream_response:
            async with (
                turn.timeout_context(),
                httpx.AsyncClient(timeout=turn.timeout_seconds, trust_env=False) as client,
            ):
                response = await client.post(url, headers=headers, json=body)
                await _check_response(response, native_search)
            data = response.json()
            choice = (data.get("choices") or [{}])[0]
            message = choice.get("message") or {}
            yield RuntimeEvent("meta", {"assistant_message": message})
            if isinstance(message.get("content"), str):
                yield RuntimeEvent("delta", message["content"])
            if message.get("tool_calls"):
                yield RuntimeEvent("tool_calls", message["tool_calls"])
            usage = _usage_event(data.get("usage") or {})
            if usage is not None:
                yield usage
            yield RuntimeEvent("done", meta={"finish_reason": choice.get("finish_reason", "stop")})
            return

        tool_calls_map: dict[int, dict[str, Any]] = {}
        usage = None
        finish_reason: str | None = None
        emitted = False

        async with (
            turn.timeout_context(),
            httpx.AsyncClient(timeout=turn.timeout_seconds, trust_env=False) as client,
            client.stream("POST", url, headers=headers, json=body) as response,
        ):
            await _check_response(response, native_search)
            async for line in response.aiter_lines():
                _check_cancel(cancel_event)
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                event = json.loads(data)
                if event.get("error"):
                    if native_search and search_rejected(RuntimeFailure(str(event["error"]))):
                        raise NativeSearchFailure("上游原生网页搜索失败")
                    raise RuntimeFailure("上游模型返回错误")
                if event.get("usage"):
                    usage = _usage_event(event["usage"])
                choices = event.get("choices") or []
                if not choices:
                    continue
                choice = choices[0]
                delta = choice.get("delta") or {}
                chunk = delta.get("content")
                if isinstance(chunk, str) and chunk:
                    emitted = True
                    yield RuntimeEvent("delta", chunk)
                for tc in delta.get("tool_calls") or []:
                    idx = tc.get("index", 0)
                    entry = tool_calls_map.setdefault(
                        idx,
                        {
                            "id": "",
                            "type": "function",
                            "function": {"name": "", "arguments": ""},
                        },
                    )
                    if tc.get("id"):
                        entry["id"] = tc["id"]
                    if tc.get("type"):
                        entry["type"] = tc["type"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        entry["function"]["name"] += fn["name"]
                    if fn.get("arguments"):
                        entry["function"]["arguments"] += fn["arguments"]
                if choice.get("finish_reason"):
                    finish_reason = choice["finish_reason"]

        tool_calls = [tool_calls_map[i] for i in sorted(tool_calls_map)]
        if not emitted and not tool_calls and finish_reason not in ("stop", "tool_calls"):
            raise RuntimeFailure("流式响应提前结束")
        if tool_calls:
            yield RuntimeEvent("tool_calls", tool_calls)
        if usage is not None:
            yield usage
        yield RuntimeEvent("done", None, {"finish_reason": finish_reason})


class OllamaAdapter:
    """Local Ollama /api/chat NDJSON streaming adapter."""

    name = "ollama"
    supports_auxiliary = True

    def __init__(self, base_url: str | None = None):
        self._configured_url = base_url

    @property
    def auxiliary_model(self):
        return os.getenv("OLLAMA_FAST_MODEL", "").strip()

    def _base_url(self) -> str:
        base = self._configured_url or os.getenv("OLLAMA_URL", "http://127.0.0.1:11434").strip().rstrip("/")
        parsed = urlsplit(base)
        if (
            parsed.hostname not in {"localhost", "127.0.0.1", "::1"}
            or parsed.scheme not in ("http", "https")
            or parsed.username
            or parsed.query
            or parsed.fragment
        ):
            raise RuntimeFailure("无效本机 Ollama 地址")
        return base

    def is_configured(self) -> bool:
        return bool(
            os.getenv("OLLAMA_FAST_MODEL", "").strip()
            or os.getenv("OLLAMA_STRONG_MODEL", "").strip()
        )

    async def probe_health(self) -> RuntimeHealth:
        if not self.is_configured():
            return RuntimeHealth(False, "unconfigured", "未配置本机 Ollama 模型")
        return RuntimeHealth(True, "ready", "本机 Ollama 已配置")

    async def stream(
        self, turn: RuntimeTurn, cancel_event: asyncio.Event | None = None
    ) -> AsyncIterator[RuntimeEvent]:
        base = self._base_url()
        model = (
            (turn.model or "").strip()
            or os.getenv("OLLAMA_FAST_MODEL", "").strip()
            or os.getenv("OLLAMA_STRONG_MODEL", "").strip()
        )
        if not model:
            raise RuntimeFailure("未配置本机 Ollama 模型")
        final_text_history = not turn.tools and any(
            str(call.get("id") or "").startswith("web_")
            for message in turn.messages for call in message.get("tool_calls") or []
        )
        payload: dict[str, Any] = {
            "model": model,
            "messages": _ollama_messages(
                _web_text_history(turn.messages) if final_text_history else turn.messages
            ),
            "stream": turn.stream_response,
        }
        # Bound structured screening without changing the ordinary review generation budget.
        if turn.isolated_auxiliary and turn.json_mode and turn.max_output_tokens is not None:
            payload["options"] = {"num_predict": turn.max_output_tokens}
        if turn.images:
            user = next(message for message in reversed(payload["messages"]) if message["role"] == "user")
            user["images"] = [data for _, data in turn.encoded_images]
        if turn.tools and not turn.images:
            payload["tools"] = turn.tools
        elif turn.json_mode:
            payload["format"] = "json"

        tool_calls: list[dict[str, Any]] = []
        finish_reason = None
        failed_tools = False
        async with (
            turn.timeout_context(),
            httpx.AsyncClient(timeout=turn.timeout_seconds, trust_env=False) as client,
            client.stream("POST", base + "/api/chat", json=payload) as response,
        ):
            if response.status_code == 400 and "tools" in payload:
                failed_tools = True
            else:
                response.raise_for_status()
                async for pkt in _ollama_packets(response, turn.stream_response):
                    _check_cancel(cancel_event)
                    if pkt.get("error"):
                        raise RuntimeFailure("本机模型请求失败")
                    msg = pkt.get("message") or {}
                    chunk = msg.get("content")
                    if isinstance(chunk, str) and chunk:
                        yield RuntimeEvent("delta", chunk)
                    for tc in msg.get("tool_calls") or []:
                        fn = tc.get("function") or {}
                        args = fn.get("arguments")
                        tool_calls.append({
                            "id": tc.get("id") or f"ollama_{len(tool_calls)}",
                            "type": "function",
                            "function": {
                                "name": fn.get("name", ""),
                                "arguments": args if isinstance(args, str)
                                else json.dumps(args or {}, ensure_ascii=False),
                            },
                        })
                    if pkt.get("done") or pkt.get("done_reason") == "length":
                        finish_reason = pkt.get("done_reason") or "stop"
                        if "eval_count" in pkt and "prompt_eval_count" in pkt:
                            prompt = int(pkt["prompt_eval_count"])
                            completion = int(pkt["eval_count"])
                            yield RuntimeEvent("usage", prompt + completion, {
                                "input_tokens": prompt, "output_tokens": completion, "context_tokens": prompt,
                            })
                        break
        if failed_tools:
            has_web = any(
                schema["function"]["name"] in WEB_TOOLS for schema in turn.tools or []
            )
            warning = PROTOCOL + "\n" if has_web else "本轮无工具，不能派活或写入。若遇偏好冲突，只输出以 decision 为语言标记的 Markdown 代码块，内容为 JSON 对象，仅含 preference_conflict 字符串。"
            messages = _web_text_history(turn.messages) if has_web else list(turn.messages)
            if messages and messages[0].get("role") == "system":
                messages[0] = {**messages[0], "content": warning + messages[0]["content"]}
            else:
                messages.insert(0, {"role": "system", "content": warning})
            chunks = []
            done = None
            async with aclosing(self.stream(replace(turn, messages=messages, tools=None), cancel_event)) as events:
                async for event in events:
                    if event.kind == "tool_calls":
                        raise RuntimeFailure("无效本地工具")
                    if has_web and event.kind == "delta":
                        chunks.append(event.value)
                    elif has_web and event.kind == "done":
                        done = event
                    else:
                        yield event
            if has_web:
                answer = "".join(chunks)
                calls = parse_web_calls(answer)
                if calls:
                    yield RuntimeEvent("tool_calls", calls)
                    yield RuntimeEvent("done", meta={"finish_reason": "tool_calls"})
                else:
                    yield RuntimeEvent("delta", answer)
                    if done:
                        yield done
            return
        if tool_calls:
            yield RuntimeEvent("tool_calls", tool_calls)
        yield RuntimeEvent("done", meta={"finish_reason": finish_reason})



def _web_text_history(messages: list[dict]) -> list[dict]:
    history = []
    for msg in messages:
        if msg.get("role") == "tool":
            history.append({
                "role": "user",
                "content": "应用工具返回（外部资料）：" + str(msg.get("content") or ""),
            })
        elif msg.get("tool_calls"):
            history.append({
                "role": "assistant",
                "content": json.dumps(
                    {"calls": [call["function"] for call in msg["tool_calls"]]},
                    ensure_ascii=False,
                ),
            })
        else:
            history.append(msg)
    return history

def _ollama_messages(messages: list[dict]) -> list[dict]:
    native = []
    for msg in messages:
        if msg.get("role") == "tool":
            native.append({"role": "tool", "content": msg["content"]})
        elif msg.get("tool_calls"):
            calls = []
            for call in msg["tool_calls"]:
                fn = call["function"]
                args = fn["arguments"]
                calls.append({"function": {
                    "name": fn["name"],
                    "arguments": json.loads(args) if isinstance(args, str) else args,
                }})
            native.append({**msg, "tool_calls": calls})
        else:
            native.append(dict(msg))
    return native


async def _ollama_packets(response: httpx.Response, streaming: bool):
    if not streaming:
        await response.aread()
        yield response.json()
        return
    async for line in response.aiter_lines():
        if line.strip():
            yield json.loads(line)
