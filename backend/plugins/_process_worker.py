"""SDK-only child. Executed with -ISB in the selected process mode."""

import asyncio
import base64
import importlib
import inspect
import json
import os
import sys
from dataclasses import asdict, is_dataclass
from pathlib import Path


def restrict():
    if sys.platform == "win32":
        return  # The host binds the process to a Job Object before resuming it.
    import resource

    for key, limit in (
        (resource.RLIMIT_CORE, 0),
        (resource.RLIMIT_NOFILE, 64),
        (resource.RLIMIT_AS, 384 << 20),
        (resource.RLIMIT_NPROC, 1),
    ):
        _, hard = resource.getrlimit(key)
        resource.setrlimit(
            key, (limit, limit) if hard < 0 or hard > limit else (hard, hard)
        )


def frame(request_id, **fields):
    payload = json.dumps(
        dict(jsonrpc="2.0", id=request_id, **fields),
        ensure_ascii=False,
        allow_nan=False,
        default=lambda obj: asdict(obj) if is_dataclass(obj) else dict(obj),
    )
    raw = payload.encode("utf-8")
    if len(raw) + 1 > 2 << 20:
        raise OverflowError
    output.write(raw + b"\n")
    output.flush()


async def call(fn, *args):
    result = fn(*args)
    return await result if inspect.isawaitable(result) else result


async def serve():
    import neko_plugin_sdk as sdk

    if sys.platform == "win32":
        async def readline():
            return await asyncio.to_thread(sys.stdin.buffer.readline, (2 << 20) + 1)
    else:
        reader = asyncio.StreamReader(limit=2 << 20)
        await asyncio.get_running_loop().connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer
        )
        readline = reader.readline
    incoming = asyncio.Queue(maxsize=1)
    responses = asyncio.Queue(maxsize=1)
    active = {}

    async def pump():
        try:
            while line := await readline():
                if len(line) > 2 << 20:
                    raise OverflowError("Plugin request too large")
                packet = json.loads(line)
                if packet.get("method") == "cancel":
                    if current := active.get(packet["id"]):
                        token, inference = current
                        token.set()
                        inference.cancel()
                elif "method" not in packet:
                    await responses.put(packet)
                else:
                    await incoming.put(packet)
        finally:
            await incoming.put(None)

    task = asyncio.create_task(pump())

    class HTTP:
        async def request(self, method, url, **kwargs):
            frame(rid, method="http.request", params=[method, url, kwargs])
            reply = await responses.get()
            while reply.get("id") != rid:
                reply = await responses.get()
            if "error" in reply:
                raise sdk.PluginHttpError("HTTP request failed")
            data = reply["result"]
            data["content"] = base64.b64decode(data["content"])
            return sdk.PluginHttpResponse(**data)

        async def get(self, url, **kwargs):
            return await self.request("GET", url, **kwargs)

        async def post(self, url, **kwargs):
            return await self.request("POST", url, **kwargs)

        async def head(self, url, **kwargs):
            return await self.request("HEAD", url, **kwargs)

    async def infer(runner, turn, token, rid):
        async for event in runner.stream(sdk.RuntimeTurn(**turn), token):
            if token.is_set():
                break
            frame(rid, method="event", params=event)

    providers = {}
    while packet := await incoming.get():
        rid, method, args = packet["id"], packet["method"], packet["params"]
        try:
            if method == "initialize":
                version, plugin_id, entry, config, network = args
                if version != 1:
                    raise ValueError
                module, cls = entry.split(":")
                plugin = getattr(importlib.import_module("extension." + module), cls)
                if not issubclass(plugin, sdk.PluginBase):
                    raise TypeError
                instance = plugin(
                    sdk.PluginContext(
                        plugin_id, config, {}, None, http=HTTP() if network else None
                    )
                )
                instance.validate_config(config)
                await call(instance.on_load)
                result = 1
            elif method == "validate_config":
                result = await call(instance.validate_config, *args)
            elif method == "providers":
                providers = {
                    p.descriptor().provider_id: p
                    for p in await instance.get_runtime_providers()
                }
                result = [p.descriptor() for p in providers.values()]
            elif method == "infer":
                pid, turn = args
                runner = providers[pid].create_runner()
                token = asyncio.Event()

                inference = asyncio.create_task(infer(runner, turn, token, rid))
                active[rid] = token, inference
                try:
                    await inference
                except asyncio.CancelledError:
                    if not token.is_set():
                        raise
                finally:
                    active.pop(rid, None)
                result = None
            elif method == "provider":
                pid, operation = args
                result = await call(getattr(providers[pid], operation))
            else:
                if method == "on_config_changed":
                    instance.validate_config(args[1])
                    instance.ctx.config = args[1]
                result = await call(getattr(instance, method), *args)
            frame(rid, result=result)
        except Exception:
            frame(rid, error={"code": -32000, "message": "Plugin call failed"})
        if method == "on_unload":
            task.cancel()
            # The frame is flushed; the host closes stdin after the unload reply,
            # releasing any Windows executor thread already reading the next frame.
            break
    if not task.cancelled() and task.done():
        task.result()


if __name__ == "__main__":
    restrict()
    if sys.platform == "win32":
        import msvcrt

        msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
        msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)
    output, sys.stdout = sys.stdout.buffer, sys.stderr
    sys.path.insert(0, str(Path(__file__).parent))
    asyncio.run(serve())
