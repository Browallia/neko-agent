"""Application event fanout. Durable subtask cursors live in SQLite."""

import asyncio
from contextlib import contextmanager
from fnmatch import fnmatchcase
from threading import Event, Lock
from typing import Any

_subscribers: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = set()
_lock = Lock()
_streams: set[asyncio.Task] = set()
shutdown_event = Event()
RESTARTING = {"type": "server_restarting"}


def begin_shutdown():
    with _lock:
        if shutdown_event.is_set():
            return
        shutdown_event.set()
        for task in tuple(_streams):
            try:
                task.get_loop().call_soon_threadsafe(task.cancel)
            except RuntimeError:
                pass
        for loop, queue in _subscribers:
            try:
                loop.call_soon_threadsafe(_deliver, queue, RESTARTING)
            except RuntimeError:
                pass
        _subscribers.clear()


def track_stream(task):
    with _lock:
        if shutdown_event.is_set():
            task.cancel()
        else:
            _streams.add(task)
    task.add_done_callback(_forget_stream)


def _forget_stream(task):
    with _lock:
        _streams.discard(task)


def is_shutting_down():
    return shutdown_event.is_set()


def reset_shutdown():
    with _lock:
        shutdown_event.clear()
    set_quiesced(False)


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
    if queue.qsize() >= 200 and (event.get("droppable") is True or event["type"] in ("chat_delta", "chat_status")):
        return
    if event is RESTARTING:
        while not queue.empty():
            queue.get_nowait()
    elif queue.full():
        while not queue.empty():
            queue.get_nowait()
        queue.put_nowait({"type": "sync"})
    queue.put_nowait(event)


def publish(
    kind: str, subject: int | str | None = None, payload: dict[str, Any] | None = None,
    *, exclude: tuple[asyncio.AbstractEventLoop, asyncio.Queue] | None = None,
):
    event: dict[str, Any] = {"type": kind, "id": subject}
    if payload:
        event.update(payload)
    with _lock:
        for loop, queue in tuple(_subscribers):
            if (loop, queue) == exclude:
                continue
            try:
                loop.call_soon_threadsafe(_deliver, queue, event)
            except RuntimeError:
                _subscribers.discard((loop, queue))


def publish_plugin_event(plugin_id: str, event: str, payload: dict, *, droppable: bool = False):
    from backend.plugins.secrets import redact_data
    from backend.safety.secret_detector import redact_secret_fields

    publish("plugin_event", plugin_id, dict(
        plugin_id=plugin_id, event=event, payload=redact_data(redact_secret_fields(payload)), droppable=droppable,
    ))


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


# The local restart controller briefly closes admission while taking the upgrade snapshot.
_admission_lock = Lock()
_quiesced = False
_activity: dict[str, int] = {}


def set_quiesced(value):
    global _quiesced
    with _admission_lock:
        _quiesced = value


def activity_reasons():
    with _admission_lock:
        return tuple(_activity)


@contextmanager
def activity(reason):
    with _admission_lock:
        admitted = not _quiesced
        if admitted:
            _activity[reason] = _activity.get(reason, 0) + 1
    try:
        yield admitted
    finally:
        if admitted:
            with _admission_lock:
                _activity[reason] -= 1
                if not _activity[reason]:
                    del _activity[reason]


def is_quiesced():
    with _admission_lock:
        return _quiesced
