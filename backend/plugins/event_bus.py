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

from backend.core import storage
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


@dataclass(frozen=True, slots=True)
class _DomainEnvelope:
    data: dict
    chain: tuple[str, ...]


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
                or target.id in active_chain  # Prevent A -> B -> A ping-pong cycles.
                or packages.get(target.id) is not target
                or not is_package_ready(target)
            ):
                continue
            hooks = target.manifest.get("hooks") or ()
            if not any(
                hook["event"] == event_name
                and all(
                    redacted.get(k) == v for k, v in hook.get("filter", {}).items()
                )
                for hook in hooks
            ):
                continue
            if self.enqueue(target, target.instance, event_name, _DomainEnvelope(redacted, next_chain)):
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
            try:
                if package.failures < FAILURE_LIMIT:
                    await dispatch_hooks(package, event, secrets.redact_data(data))
            except Exception:
                logger.warning("插件 %s Hook 执行失败", package.id)
                note_result(package, False)
            finally:
                _CAUSAL_CHAIN.reset(token)
                queue.task_done()

    async def dispatch_hooks(self, package, event, data, *, note_result):
        for hook in package.manifest["hooks"]:
            if hook["event"] != event or any(
                data.get(k) != v for k, v in hook.get("filter", {}).items()
            ):
                continue
            async with asyncio.timeout(package.timeout):
                handler = getattr(package.instance, hook["handler"])
                outcome = await handler(event, dict(data))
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

    async def deliver(self, package, channel, message, *, clock, reserve, settle):
        if not message.dedup_key:
            return await channel.send(message)
        key = (package.id, channel.channel_id, message.dedup_key)
        stamp = clock()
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
        try:
            result = await channel.send(message)
            state = (
                "skipped"
                if result.skipped_reason
                else "sent"
                if result.ok
                else "failed"
            )
            return result
        finally:
            await asyncio.to_thread(settle, key, stamp, state)

    async def notify_user(
        self,
        message: NotificationMessage,
        channels=None,
        *,
        packages,
        resolve_channel,
        notify_channel,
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
                selected.append(
                    notify_channel(package, package.instance, channel, message)
                )
        return await asyncio.gather(*selected)

    async def notify_channel(
        self, package, instance, channel, message, *, perform, deliver, note_result
    ):
        try:
            result = await perform(
                package, instance, deliver, package, channel, message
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
