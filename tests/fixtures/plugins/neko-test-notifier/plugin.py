"""Notification sink for exercising host integrations with a mock transport."""

from dataclasses import asdict

import httpx

from backend.plugins.sdk import DeliveryResult, NotificationMessage, PluginBase


class TestNotifier(PluginBase):
    channel_id = "test_notifier"

    async def on_load(self):
        self.client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200))
        )

    async def on_unload(self):
        await self.client.aclose()

    async def send(self, message):
        response = await self.client.post(
            self.ctx.config["server_url"] + "/push",
            json={
                "title": message.title,
                "body": message.body,
                "group": message.group or self.ctx.config["default_group"],
                "device_key": self.ctx.secrets["device_key"],
            },
        )
        return DeliveryResult(
            response.is_success,
            self.channel_id,
            error="" if response.is_success else response.text,
        )

    async def test_connection(self):
        return await self.send(NotificationMessage("Test notification", "Host test"))

    async def invoke_tool(self, name, arguments):
        return asdict(await self.send(NotificationMessage(**arguments)))

    async def on_event(self, event, data):
        if event == "subtask.completed":
            if data["duration_sec"] < 30:
                return
            title = data["title"]
            body = "Task completed"
            key = f"{event}:{data['subtask_id']}:{data.get('attempt', 1)}"
        else:
            title = "Follow-up"
            body = data["decision_quote"]
            key = f"{event}:{data['echo_id']}"
        await self.ctx.deliver_with_dedup(
            self, NotificationMessage(title, body, dedup_key=key)
        )
