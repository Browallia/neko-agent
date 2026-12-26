"""Plugin hook queues, notification delivery, and webhook admission."""

import asyncio
import hashlib
import hmac
import logging
import math
from collections import OrderedDict, deque
from contextvars import ContextVar
from functools import partial

from backend.core import delivery_gate, storage
from backend.plugins import secrets
from backend.plugins.models import (
    DELIVERY_WINDOW,
    FAILURE_LIMIT,
    LEASE,
    WEBHOOK_WINDOW,
    PluginError,
)
from backend.plugins.sdk import (
    DeliveryResult,
    NotificationMessage,
)

logger = logging.getLogger(__name__)
_hook_event = ContextVar("notification_hook_event", default=(None, None))


class EventBus:
    def __init__(self):
        self.webhook_buckets: OrderedDict[tuple[str, str, bool], deque[float]] = (
            OrderedDict()
        )

    @staticmethod
    def enqueue(package, instance, event, data):
        if (
            package.instance is not instance
            or package.missing()
            or package.failures >= FAILURE_LIMIT
        ):
            return
        try:
            package.queue.put_nowait((event, data))
        except asyncio.QueueFull:
            logger.warning("插件 %s 事件队列已满", package.id)

    async def consume(self, package, *, dispatch_hooks, note_result):
        queue = package.queue
        while True:
            event, data = await queue.get()
            try:
                if package.failures < FAILURE_LIMIT:
                    await dispatch_hooks(package, event, secrets.redact_data(data))
            except Exception:
                logger.warning("插件 %s Hook 执行失败", package.id)
                note_result(package, False)
            finally:
                queue.task_done()

    async def dispatch_hooks(self, package, event, data, *, note_result):
        for hook in package.manifest["hooks"]:
            if hook["event"] != event or any(
                data.get(k) != v for k, v in hook.get("filter", {}).items()
            ):
                continue
            async with asyncio.timeout(package.timeout):
                handler = getattr(package.instance, hook["handler"])
                token = _hook_event.set((event, data))
                try:
                    outcome = await handler(event, dict(data))
                finally:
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
                event, data = _hook_event.get()
                candidate = delivery_gate.from_channel(
                    message, event=event, data=data, channel_id=channel.channel_id
                )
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
        event, data = _hook_event.get()
        decision = prepared or await self.admit(
            delivery_gate.from_channel(message, event=event, data=data), web_online
        )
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
