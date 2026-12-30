"""Plugin hook queues, notification delivery, and webhook admission."""

import asyncio
import hashlib
import hmac
import json
import logging
import math
import time
from collections import OrderedDict, deque
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from fnmatch import fnmatchcase
from functools import partial

from backend.core import delivery_gate, storage
from backend.plugins import manifest as plugin_manifest
from backend.plugins import secrets
from backend.plugins.models import (
    DELIVERY_WINDOW,
    FAILURE_LIMIT,
    LEASE,
    WEBHOOK_WINDOW,
    PluginError,
    is_package_ready,
)
from backend.plugins.sdk import (
    DeliveryResult,
    NotificationMessage,
)
from backend.safety.secret_detector import redact_secret_fields

logger = logging.getLogger(__name__)

_DOMAIN_PUBLISH_WINDOW = 60.0
_DOMAIN_PUBLISH_LIMIT = 60
_DOMAIN_MAX_HOPS = 4
_DOMAIN_MAX_DEPTH = 6
_DOMAIN_MAX_BYTES = 64 * 1024
_DOMAIN_MAX_ITEMS = 256
_DOMAIN_MAX_NODES = 1024
_CAUSAL_CHAIN: ContextVar[tuple[str, ...]] = ContextVar("plugin_event_chain", default=())


# A receiver may opt into a final reply from its immediate peer. Retain
# the full chain and never allow a receipt handler to publish another event.
_INCOMING: ContextVar[tuple[str, str, str | None] | None] = ContextVar("plugin_incoming", default=None)


@dataclass(frozen=True, slots=True)
class _DomainEnvelope:
    data: dict
    chain: tuple[str, ...]
    receipt_source: str | None = None


@dataclass(slots=True)
class _NotificationHook:
    event: str
    data: dict
    active: bool = True


_hook_event: ContextVar[_NotificationHook | None] = ContextVar(
    "notification_hook_event", default=None
)


def _channel_candidate(message, *, channel_id=""):
    hook = _hook_event.get()
    if hook is not None and hook.active:
        return delivery_gate.from_channel(
            message, event=hook.event, data=hook.data, channel_id=channel_id
        )
    return delivery_gate.from_channel(message, channel_id=channel_id)


def _normalize_payload(
    value,
    *,
    depth: int = 0,
    seen: set[int] | None = None,
    budget: list[int] | None = None,
):
    """Produce a bounded, JSON-safe, string-keyed copy before secret redaction."""
    if budget is None:
        # [remaining_nodes, remaining_utf8_bytes]
        budget = [_DOMAIN_MAX_NODES, _DOMAIN_MAX_BYTES]
    budget[0] -= 1
    if budget[0] < 0:
        raise ValueError("事件数据节点数量超限")
    if depth > _DOMAIN_MAX_DEPTH:
        raise ValueError("事件数据嵌套深度超限")
    if value is None or isinstance(value, (bool, int, float, str)):
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("事件数据含非有限数值")
        if isinstance(value, str):
            budget[1] -= len(value.encode("utf-8")) + 2
        else:
            budget[1] -= len(str(value))
        if budget[1] < 0:
            raise ValueError("事件数据超过体积上限")
        return value
    if seen is None:
        seen = set()
    obj_id = id(value)
    if obj_id in seen:
        raise ValueError("事件数据存在循环引用")
    if isinstance(value, Mapping):
        if len(value) > _DOMAIN_MAX_ITEMS:
            raise ValueError("事件数据字段数量超限")
        budget[1] -= 2
        if budget[1] < 0:
            raise ValueError("事件数据超过体积上限")
        seen.add(obj_id)
        try:
            result = {}
            for key, item in value.items():
                if not isinstance(key, str):
                    raise ValueError("事件数据仅允许字符串键")
                budget[1] -= len(key.encode("utf-8")) + 4
                if budget[1] < 0:
                    raise ValueError("事件数据超过体积上限")
                result[key] = _normalize_payload(
                    item, depth=depth + 1, seen=seen, budget=budget
                )
            return result
        finally:
            seen.discard(obj_id)
    if isinstance(value, (list, tuple)):
        if len(value) > _DOMAIN_MAX_ITEMS:
            raise ValueError("事件数据列表长度超限")
        budget[1] -= 2
        if budget[1] < 0:
            raise ValueError("事件数据超过体积上限")
        seen.add(obj_id)
        try:
            return [
                _normalize_payload(item, depth=depth + 1, seen=seen, budget=budget)
                for item in value
            ]
        finally:
            seen.discard(obj_id)
    raise ValueError(f"不支持的事件数据类型：{type(value).__name__}")


class EventBus:
    def __init__(self):
        self.webhook_buckets: OrderedDict[tuple[str, str, bool], deque[float]] = (
            OrderedDict()
        )
        self.publish_buckets: OrderedDict[str, deque[float]] = OrderedDict()

    @staticmethod
    def enqueue(package, instance, event, data):
        if (
            package.instance is not instance
            or package.missing()
            or package.failures >= FAILURE_LIMIT
        ):
            return False
        try:
            package.queue.put_nowait((event, data))
            return True
        except asyncio.QueueFull:
            logger.warning("插件 %s 事件队列已满", package.id)
            return False

    def _reserve_publish_slot(self, plugin_id: str, *, now: float) -> bool:
        cutoff = now - _DOMAIN_PUBLISH_WINDOW
        buckets = self.publish_buckets
        while buckets and next(iter(buckets.values()))[-1] <= cutoff:
            buckets.popitem(last=False)
        bucket = buckets.setdefault(plugin_id, deque())
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= _DOMAIN_PUBLISH_LIMIT:
            return False
        bucket.append(now)
        buckets.move_to_end(plugin_id)
        return True

    def clear_publish_buckets(self, plugin_id: str) -> None:
        self.publish_buckets.pop(plugin_id, None)

    def publish_domain_event(
        self,
        generation,
        event_name: str,
        data,
        *,
        packages,
        clock=time.monotonic,
        chain: tuple[str, ...] | None = None,
    ) -> bool:
        """Validate, rate-limit, redact, and synchronously enqueue to healthy subscribers.

        Returns True iff at least one healthy subscriber accepted the event into its queue.
        """
        if not generation.current():
            return False
        package = generation.package
        if packages.get(package.id) is not package or not is_package_ready(package, require_config=False):
            return False
        if not isinstance(event_name, str) or "*" in event_name:
            return False
        if not plugin_manifest.validate_publish_pattern(package.id, event_name):
            return False
        namespace = plugin_manifest.plugin_event_namespace(package.id)
        for other in tuple(packages.values()):
            if (
                other.id != package.id
                and other.enabled
                and any(p.startswith("events:publish:") for p in other.manifest.get("permissions", ()))
                and plugin_manifest.plugin_event_namespace(other.id) == namespace
            ):
                logger.warning("插件 %s 与 %s 事件命名空间 %s 冲突，已拦截发布", package.id, other.id, namespace)
                return False
        publish_patterns = tuple(
            p.removeprefix("events:publish:")
            for p in generation.permissions
            if p.startswith("events:publish:")
        )
        if not any(fnmatchcase(event_name, pat) for pat in publish_patterns):
            return False
        incoming = _INCOMING.get()
        if incoming and incoming[2]:
            return False
        active_chain = _CAUSAL_CHAIN.get() if chain is None else chain
        if len(active_chain) >= _DOMAIN_MAX_HOPS:
            logger.warning("插件 %s 事件 %s 超过因果跳数上限，已拦截", package.id, event_name)
            return False
        if not isinstance(data, Mapping):
            raise ValueError("事件数据必须是字典")
        normalized = _normalize_payload(data)
        encoded = json.dumps(normalized, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) > _DOMAIN_MAX_BYTES:
            raise ValueError("事件数据超过体积上限")
        if not self._reserve_publish_slot(package.id, now=clock()):
            logger.warning("插件 %s 领域事件发布频率超限", package.id)
            return False
        redacted = secrets.redact_data(redact_secret_fields(normalized))
        next_chain = (*active_chain, package.id)
        delivered = False
        for target in tuple(packages.values()):
            if (
                target.id == package.id  # Prevent self-trigger loops.
                or packages.get(target.id) is not target
                or not is_package_ready(target)
            ):
                continue
            terminal = target.id in active_chain
            if terminal and (target.id != active_chain[-1] or not incoming or incoming[0] != package.id):
                continue
            hooks = target.manifest.get("hooks") or ()
            if not any(
                hook["event"] == event_name
                and (not terminal or incoming[1] in hook.get("receipt_for", ()))
                and all(
                    redacted.get(k) == v for k, v in hook.get("filter", {}).items()
                )
                for hook in hooks
            ):
                continue
            if self.enqueue(target, target.instance, event_name, _DomainEnvelope(redacted, next_chain, incoming[1] if terminal else None)):
                delivered = True
        return delivered

    async def consume(self, package, *, dispatch_hooks, note_result):
        queue = package.queue
        while True:
            event, raw = await queue.get()
            if isinstance(raw, _DomainEnvelope):
                data, chain = raw.data, raw.chain
            else:
                data, chain = raw, ()
            token = _CAUSAL_CHAIN.set(chain)
            source = _INCOMING.set((package.id, event, raw.receipt_source) if isinstance(raw, _DomainEnvelope) else None)
            try:
                if package.failures < FAILURE_LIMIT:
                    await dispatch_hooks(package, event, secrets.redact_data(data))
            except Exception:
                logger.warning("插件 %s Hook 执行失败", package.id)
                note_result(package, False)
            finally:
                _INCOMING.reset(source)
                _CAUSAL_CHAIN.reset(token)
                queue.task_done()

    async def dispatch_hooks(self, package, event, data, *, note_result):
        incoming = _INCOMING.get()
        for hook in package.manifest["hooks"]:
            if incoming and incoming[2] and incoming[2] not in hook.get("receipt_for", ()):
                continue
            if hook["event"] != event or any(
                data.get(k) != v for k, v in hook.get("filter", {}).items()
            ):
                continue
            async with asyncio.timeout(package.timeout):
                handler = getattr(package.instance, hook["handler"])
                context = _NotificationHook(event, data)
                token = _hook_event.set(context)
                try:
                    from backend.plugins.quotas import call

                    chain = _CAUSAL_CHAIN.get()
                    if (incoming and not incoming[2] and chain and hook["event"] == event
                            and plugin_manifest.validate_publish_pattern(chain[-1], event)
                            and isinstance(data.get("project_id"), str) and data.get("delivery_id")
                            and isinstance(data.get("event_keys"), list)):
                        from backend.runtime import session_input

                        # Freeze the publisher's envelope before the receiving hook can mutate it.
                        with session_input.incoming(package, {}, [data.get("project_id")], source="forge",
                                                    reference=json.loads(json.dumps(data))):
                            outcome = await call(handler, event, dict(data))
                    else:
                        outcome = await call(handler, event, dict(data))
                finally:
                    # Child tasks inherit the context but cannot retain host privileges.
                    context.active = False
                    _hook_event.reset(token)
            if isinstance(outcome, DeliveryResult):
                note_result(package, outcome.ok, outcome.skipped_reason)
            elif outcome is not None:
                note_result(package, True)

    @staticmethod
    def reserve(key, stamp):
        with storage.database() as db:
            db.execute(
                "DELETE FROM plugin_delivery_log WHERE stamp<?",
                (stamp - DELIVERY_WINDOW,),
            )
            return (
                db.execute(
                    """INSERT INTO plugin_delivery_log VALUES (?,?,?,'pending',?)
                   ON CONFLICT(plugin_id,channel_id,dedup_key) DO UPDATE
                   SET state='pending',stamp=excluded.stamp
                   WHERE state IN ('failed','skipped') OR (state='pending' AND stamp<?)
                   RETURNING stamp""",
                    (*key, stamp, stamp - LEASE),
                ).fetchone()
                is not None
            )

    @staticmethod
    def settle(key, stamp, state):
        with storage.database() as db:
            db.execute(
                """UPDATE plugin_delivery_log SET state=?
                   WHERE plugin_id=? AND channel_id=? AND dedup_key=? AND stamp=?""",
                (state, *key, stamp),
            )

    async def deliver(
        self,
        package,
        channel,
        message,
        *,
        clock,
        reserve,
        settle,
        prepared=None,
        web_online=False,
    ):
        key = (package.id, channel.channel_id, message.dedup_key)
        stamp = clock()
        if message.dedup_key:
            reservation = asyncio.create_task(asyncio.to_thread(reserve, key, stamp))
            try:
                reserved = await asyncio.shield(reservation)
            except asyncio.CancelledError:
                if await reservation:
                    await asyncio.to_thread(settle, key, stamp, "failed")
                raise
            if not reserved:
                return DeliveryResult(
                    True, channel.channel_id, skipped_reason="deduplicated"
                )
        state = "failed"
        decision = None
        try:
            if prepared is None:
                candidate = _channel_candidate(message, channel_id=channel.channel_id)
                decision = await self.admit(candidate, web_online)
            admitted = prepared or decision
            if admitted.disposition != "push_now":
                state = "skipped"
                return DeliveryResult(
                    True, channel.channel_id, skipped_reason=f"gate:{admitted.reason}"
                )
            result = await channel.send(
                delivery_gate.channel_message(message, admitted)
            )
            state = (
                "skipped"
                if result.skipped_reason
                else "sent"
                if result.ok
                else "failed"
            )
            return result
        finally:
            try:
                if decision and decision.disposition == "push_now":
                    await asyncio.to_thread(
                        delivery_gate.settle, decision, state == "sent"
                    )
            finally:
                if message.dedup_key:
                    await asyncio.to_thread(settle, key, stamp, state)

    @staticmethod
    async def admit(candidate, web_online):
        reservation = asyncio.create_task(
            asyncio.to_thread(delivery_gate.admit, candidate, web_online=web_online)
        )
        try:
            return await asyncio.shield(reservation)
        except asyncio.CancelledError:
            decision = await reservation
            if decision.disposition == "push_now":
                await asyncio.to_thread(delivery_gate.settle, decision, False)
            raise

    async def notify_user(
        self,
        message: NotificationMessage,
        channels=None,
        *,
        packages,
        resolve_channel,
        notify_channel,
        prepared=None,
        web_online=False,
    ):
        selected = []
        for package in packages.values():
            if (
                not package.instance
                or package.missing()
                or package.failures >= FAILURE_LIMIT
            ):
                continue
            for declaration in package.manifest.get("channels", []):
                channel_id = declaration["id"]
                categories = declaration.get("categories")
                if channels is not None and channel_id not in channels:
                    continue
                if (
                    channels is None
                    and categories
                    and message.category not in categories
                ):
                    continue
                channel = resolve_channel(package.instance, channel_id)
                selected.append((package, package.instance, channel))
        if not selected:
            return []
        decision = prepared or await self.admit(_channel_candidate(message), web_online)
        if decision.disposition != "push_now":
            return [
                DeliveryResult(
                    True, channel.channel_id, skipped_reason=f"gate:{decision.reason}"
                )
                for _, _, channel in selected
            ]
        results = []

        async def send(package, instance, channel):
            result = await notify_channel(
                package, instance, channel, message, prepared=decision
            )
            results.append(result)
            return result

        try:
            # A plugin can be disabled while another channel has already
            # delivered. Wait for all channels before settling the shared slot.
            outcomes = await asyncio.gather(
                *(send(*entry) for entry in selected), return_exceptions=True
            )
            return [
                DeliveryResult(False, entry[2].channel_id, error="通知通道未完成")
                if isinstance(result, BaseException)
                else result
                for entry, result in zip(selected, outcomes, strict=True)
            ]
        finally:
            if prepared is None:
                await asyncio.to_thread(
                    delivery_gate.settle,
                    decision,
                    any(r.ok and not r.skipped_reason for r in results),
                )

    async def notify_channel(
        self,
        package,
        instance,
        channel,
        message,
        *,
        perform,
        deliver,
        note_result,
        prepared=None,
    ):
        try:
            result = await perform(
                package,
                instance,
                partial(deliver, prepared=prepared),
                package,
                channel,
                message,
            )
        except PluginError as exc:
            return DeliveryResult(False, channel.channel_id, error=str(exc))
        note_result(package, result.ok, result.skipped_reason)
        return result

    def get_webhook(self, plugin_id, endpoint, *, get):
        package = get(plugin_id)
        for webhook in package.manifest.get("webhooks", []):
            if webhook["endpoint"] == endpoint:
                break
        else:
            raise PluginError("Webhook 不存在", 404)
        if (
            not package.enabled
            or not package.instance
            or package.failures >= FAILURE_LIMIT
        ):
            raise PluginError("Webhook 插件未启用或不可用", 409)
        return package, webhook

    def webhook_secret(self, package, webhook, *, host_token_digest):
        value = package.secrets.get(webhook["auth"]["secret_field"], "")
        if len(value) < 24 or (
            host_token_digest is not None
            and hmac.compare_digest(
                hashlib.sha256(value.encode()).digest(), host_token_digest
            )
        ):
            raise PluginError("Webhook 凭证未配置或不可用", 503)
        return value

    def clear_webhook_buckets(self, plugin_id):
        for key in list(self.webhook_buckets):
            if key[0] == plugin_id:
                del self.webhook_buckets[key]

    def reserve_webhook(self, plugin_id, endpoint, limit, *, authenticated, now):
        # Ingress runs on the manager's event loop. There are no awaits between
        # pruning, checking and reserving a slot.
        cutoff = now - WEBHOOK_WINDOW
        buckets = self.webhook_buckets
        while buckets and next(iter(buckets.values()))[-1] <= cutoff:
            buckets.popitem(last=False)
        key = (plugin_id, endpoint, authenticated)
        bucket = buckets.setdefault(key, deque())
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= limit:
            return max(1, math.ceil(bucket[len(bucket) - limit] - cutoff))
        bucket.append(now)
        buckets.move_to_end(key)
        return 0
