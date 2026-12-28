"""SDK-only child. Executed with -ISB inside the selected OS sandbox."""

import asyncio
import base64
import importlib
import inspect
import json
import sys
from dataclasses import asdict, is_dataclass
from pathlib import Path


def restrict():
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
        allow_nan=False,
        default=lambda obj: asdict(obj) if is_dataclass(obj) else dict(obj),
    )
    if len(payload) > 2 << 20:
        raise OverflowError
    output.write(payload + "\n")
    output.flush()


async def call(fn, *args):
    result = fn(*args)
    return await result if inspect.isawaitable(result) else result


async def serve():
    import neko_plugin_sdk as sdk

    class HTTP:
        async def request(self, method, url, **kwargs):
            frame(rid, method="http.request", params=[method, url, kwargs])
            reply = json.loads(sys.stdin.readline())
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

    providers = {}
    for line in sys.stdin:
        packet = json.loads(line)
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
            elif method == "providers":
                providers = {
                    p.descriptor().provider_id: p
                    for p in await instance.get_runtime_providers()
                }
                result = [p.descriptor() for p in providers.values()]
            elif method == "infer":
                pid, turn = args
                runner = providers[pid].create_runner()
                async for event in runner.stream(
                    sdk.RuntimeTurn(**turn), asyncio.Event()
                ):
                    frame(rid, method="event", params=event)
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
            return


if __name__ == "__main__":
    restrict()
    output, sys.stdout = sys.stdout, sys.stderr
    sys.path.insert(0, str(Path(__file__).parent))
    asyncio.run(serve())
