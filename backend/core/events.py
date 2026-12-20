"""Application event fanout. Durable subtask cursors live in SQLite."""

import asyncio
from fnmatch import fnmatchcase
from threading import Event, Lock
from typing import Any

_subscribers: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = set()
_lock = Lock()
shutdown_event = Event()
RESTARTING = {"type": "server_restarting"}


def begin_shutdown():
    with _lock:
        if shutdown_event.is_set():
            return
        shutdown_event.set()
        for loop, queue in _subscribers:
            try:
                loop.call_soon_threadsafe(_deliver, queue, RESTARTING)
            except RuntimeError:
                pass
        _subscribers.clear()


def is_shutting_down():
    return shutdown_event.is_set()


def reset_shutdown():
    with _lock:
        shutdown_event.clear()


def subscribe():
    entry = (asyncio.get_running_loop(), asyncio.Queue(maxsize=256))
    with _lock:
        if shutdown_event.is_set():
            entry[1].put_nowait(RESTARTING)
        else:
            _subscribers.add(entry)
    return entry


def unsubscribe(entry):
    with _lock:
        _subscribers.discard(entry)


def _deliver(queue, event):
    if queue.qsize() >= 200 and event["type"] in ("chat_delta", "chat_status"):
        return
    if event is RESTARTING:
        while not queue.empty():
            queue.get_nowait()
    elif queue.full():
        while not queue.empty():
            queue.get_nowait()
        queue.put_nowait({"type": "sync"})
    queue.put_nowait(event)


def publish(kind: str, subject: int | str | None = None, payload: dict[str, Any] | None = None):
    event: dict[str, Any] = {"type": kind, "id": subject}
    if payload:
        event.update(payload)
    with _lock:
        for loop, queue in tuple(_subscribers):
            try:
                loop.call_soon_threadsafe(_deliver, queue, event)
            except RuntimeError:
                _subscribers.discard((loop, queue))


_domain_listeners: dict[object, tuple] = {}


def add_listener(pattern, callback):
    """Register a synchronous enqueue callback on the caller's event loop."""
    token = object()
    with _lock:
        _domain_listeners[token] = (pattern, asyncio.get_running_loop(), callback)

    def remove():
        with _lock:
            _domain_listeners.pop(token, None)

    return remove


def has_domain_listeners(event_type: str | None = None):
    with _lock:
        if event_type is None:
            return bool(_domain_listeners)
        return any(
            fnmatchcase(event_type, pattern) and not loop.is_closed()
            for pattern, loop, _ in _domain_listeners.values()
        )


def emit_domain_event(event_type: str, data: dict[str, Any]) -> bool:
    """Return whether at least one listener was scheduled."""
    with _lock:
        listeners = tuple(_domain_listeners.values())
    scheduled = False
    for pattern, loop, callback in listeners:
        if fnmatchcase(event_type, pattern):
            try:
                loop.call_soon_threadsafe(callback, event_type, dict(data))
            except RuntimeError:
                continue
            scheduled = True
    return scheduled
