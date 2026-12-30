"""Shared budgets for trusted in-process extensions. Untrusted code needs process mode."""

import inspect
import json

MAX_FRAME = 2 * 1024 * 1024
MAX_HTTP = 16 * 1024 * 1024


async def call(operation, *args):
    if inspect.iscoroutinefunction(operation):
        return await operation(*args)
    from backend.runtime.live_runner import writer_thread

    value = await writer_thread(operation, *args)
    return await value if inspect.isawaitable(value) else value


def check_size(value):
    if isinstance(value, (dict, list, str)):
        size = 0
        for piece in json.JSONEncoder(ensure_ascii=False).iterencode(value):
            size += len(piece.encode())
            if size > MAX_FRAME:
                raise ValueError("Plugin response too large")
