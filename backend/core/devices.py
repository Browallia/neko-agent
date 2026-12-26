"""Device credentials, short-lived pairing and SSE presence for a single Hub."""

import asyncio
import base64
import hashlib
import re
import secrets
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from threading import RLock

from backend.core import events, storage

PAIR_TTL = 600
PAIR_HISTORY_TTL = 3600
PAIR_HISTORY_LIMIT = 256
DEVICE_LIMIT = 64
DISCONNECT_GRACE = 10
PAIR_FAILURE_DELAY = 0.5
PAIR_ATTEMPTS_PER_PEER = 30
PAIR_ATTEMPTS_GLOBAL = 120
PAIR_RATE_WINDOW = 60
DEVICE_TOKEN_PREFIX = "neko_dev_"
CLIENT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}", re.ASCII)
PAIR_CODE = re.compile(r"[A-Z2-7]{8}", re.ASCII)
PLATFORMS = {"ios", "ipados", "android", "macos", "windows", "linux", "other"}


class DeviceError(Exception):
    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status


def display_name(value: str) -> str:
    return "".join(char for char in value if char.isprintable()).strip()[:40]


def presence_key(device_id: str | None, client_id: str | None) -> str | None:
    if device_id:
        return f"dev:{device_id}"
    if client_id and CLIENT_ID.fullmatch(client_id):
        return f"client:{client_id}"
    return None


@dataclass
class PairCode:
    expires_at: float
    used_at: float | None = None

    def status(self, now: float) -> str:
        if self.used_at is not None:
            return "used"
        return "pending" if now < self.expires_at else "expired"


@dataclass
class Presence:
    name: str
    last_seen_at: float
    streams: dict[object, tuple[asyncio.AbstractEventLoop, Callable[[], None]]] = field(
        default_factory=dict
    )
    grace: asyncio.TimerHandle | None = None


class Devices:
    def __init__(self):
        self._lock = RLock()
        self._tokens: dict[str, str] = {}
        self._last_seen: dict[str, float] = {}
        self._codes: dict[str, PairCode] = {}
        self._attempts: deque[tuple[float, str]] = deque()
        self._presence: dict[str, Presence] = {}

    def load(self):
        with self._lock, storage.database() as db:
            rows = db.execute(
                "SELECT id, token_hash, last_seen_at FROM devices WHERE revoked_at IS NULL"
            ).fetchall()
            self._tokens = {row["token_hash"]: row["id"] for row in rows}
            self._last_seen = {row["id"]: row["last_seen_at"] for row in rows}

    def authenticate(self, token: str, *, touch=True) -> str | None:
        if not token.startswith(DEVICE_TOKEN_PREFIX) or len(token) != len(DEVICE_TOKEN_PREFIX) + 43:
            return None
        digest = hashlib.sha256(token.encode()).hexdigest()
        with self._lock:
            device_id = self._tokens.get(digest)
            if device_id and touch:
                self._touch_locked(device_id)
            return device_id

    def touch(self, device_id: str):
        with self._lock:
            if device_id in self._last_seen:
                self._touch_locked(device_id)

    def _touch_locked(self, device_id: str):
        now = time.time()
        if now - self._last_seen[device_id] >= 60:
            with storage.database() as db:
                db.execute("UPDATE devices SET last_seen_at=? WHERE id=?", (now, device_id))
            self._last_seen[device_id] = now

    def _prune_codes(self, now: float):
        for code, entry in list(self._codes.items()):
            end = entry.used_at if entry.used_at is not None else entry.expires_at
            if end + PAIR_HISTORY_TTL <= now:
                del self._codes[code]

    def issue(self, replace_code: str | None = None) -> dict:
        with self._lock:
            now = time.time()
            self._prune_codes(now)
            if len(self._last_seen) >= DEVICE_LIMIT:
                raise DeviceError("已达配对设备上限，请先移除旧设备", 409)
            if replace_code in self._codes and self._codes[replace_code].status(now) == "pending":
                self._codes[replace_code].expires_at = now
            if len(self._codes) >= PAIR_HISTORY_LIMIT:
                retired = next(
                    (code for code, entry in self._codes.items() if entry.status(now) != "pending"),
                    None,
                )
                if retired is None:
                    raise DeviceError("待用配对码过多，请稍后重试", 429)
                del self._codes[retired]
            while True:
                code = base64.b32encode(secrets.token_bytes(5)).decode("ascii")
                if code not in self._codes:
                    break
            entry = self._codes[code] = PairCode(now + PAIR_TTL)
            return {"code": code, "expires_at": entry.expires_at, "ttl_seconds": PAIR_TTL}

    def pair_status(self, code: str) -> str:
        with self._lock:
            now = time.time()
            self._prune_codes(now)
            entry = self._codes.get(code)
            return entry.status(now) if entry else "expired"

    def admit_attempt(self, peer: str) -> bool:
        with self._lock:
            now = time.monotonic()
            while self._attempts and self._attempts[0][0] <= now - PAIR_RATE_WINDOW:
                self._attempts.popleft()
            if len(self._attempts) >= PAIR_ATTEMPTS_GLOBAL or sum(
                address == peer for _, address in self._attempts
            ) >= PAIR_ATTEMPTS_PER_PEER:
                return False
            self._attempts.append((now, peer))
            return True

    def redeem(self, code: str, name: str, platform: str) -> dict:
        with self._lock:
            now = time.time()
            entry = self._codes.get(code) if PAIR_CODE.fullmatch(code) else None
            if entry is None or entry.status(now) != "pending":
                raise DeviceError("配对码无效、已使用或已过期，请扫描新的二维码", 400)
            if len(self._last_seen) >= DEVICE_LIMIT:
                raise DeviceError("已达配对设备上限，请先移除旧设备", 409)
            device_id = f"dev_{secrets.token_hex(8)}"
            token = DEVICE_TOKEN_PREFIX + secrets.token_urlsafe(32)
            digest = hashlib.sha256(token.encode()).hexdigest()
            name = display_name(name) or "新设备"
            platform = platform if platform in PLATFORMS else ""
            with storage.database() as db:
                db.execute(
                    """INSERT INTO devices(id, name, platform, token_hash, created_at, last_seen_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (device_id, name, platform, digest, now, now),
                )
            entry.used_at = now
            self._tokens[digest] = device_id
            self._last_seen[device_id] = now
            self._publish(pair_changed=True)
            return {"id": device_id, "name": name, "token": token}

    def rename(self, device_id: str, alias: str):
        with self._lock:
            with storage.database() as db:
                changed = db.execute(
                    "UPDATE devices SET alias=? WHERE id=? AND revoked_at IS NULL",
                    (display_name(alias), device_id),
                ).rowcount
                if not changed:
                    raise DeviceError("设备不存在", 404)
            self._publish()

    def revoke(self, device_id: str):
        with self._lock:
            with storage.database() as db:
                row = db.execute(
                    "UPDATE devices SET revoked_at=? WHERE id=? AND revoked_at IS NULL "
                    "RETURNING token_hash",
                    (time.time(), device_id),
                ).fetchone()
                if row is None:
                    raise DeviceError("设备不存在", 404)
            self._tokens.pop(row["token_hash"], None)
            self._last_seen.pop(device_id, None)
            presence = self._presence.pop(f"dev:{device_id}", None)
            if presence:
                self._cancel_grace(presence)
                for loop, disconnect in presence.streams.values():
                    if not loop.is_closed():
                        loop.call_soon_threadsafe(disconnect)
            self._publish()

    def snapshot(self) -> dict:
        with self._lock, storage.database() as db:
            devices = []
            for row in db.execute(
                "SELECT id, name, alias, platform, created_at, last_seen_at FROM devices "
                "WHERE revoked_at IS NULL ORDER BY last_seen_at DESC, id"
            ):
                device = dict(row)
                key = f"dev:{row['id']}"
                presence = self._presence.get(key)
                device.update(
                    key=key,
                    online=presence is not None,
                    tabs=len(presence.streams) if presence else 0,
                )
                if presence:
                    device["last_seen_at"] = max(device["last_seen_at"], presence.last_seen_at)
                devices.append(device)
            active_clients = [
                {"key": key, "name": presence.name, "last_seen_at": presence.last_seen_at,
                 "tabs": len(presence.streams)}
                for key, presence in self._presence.items() if not key.startswith("dev:")
            ]
            return {"online_count": len(self._presence), "devices": devices,
                    "active_clients": active_clients}

    def web_online(self) -> bool:
        with self._lock:
            return any(presence.streams and not key.startswith("dev:")
                       for key, presence in self._presence.items())

    def online_count(self) -> int:
        with self._lock:
            return len(self._presence)

    def _publish(self, *, exclude=None, **extra):
        events.publish("devices", payload={"online_count": len(self._presence), **extra}, exclude=exclude)

    @staticmethod
    def _cancel_grace(presence: Presence):
        if presence.grace is not None:
            presence.grace.cancel()
            presence.grace = None

    def join(
        self, key: str, device_id: str | None, name: str, connection: object,
        disconnect: Callable[[], None],
    ) -> bool:
        with self._lock:
            if device_id and device_id not in self._last_seen:
                return False
            presence = self._presence.get(key)
            if presence is None:
                presence = self._presence[key] = Presence(
                    display_name(name) or "浏览器", time.time()
                )
            self._cancel_grace(presence)
            presence.last_seen_at = time.time()
            presence.streams[connection] = (asyncio.get_running_loop(), disconnect)
            # The joining stream receives the count in its initial sync frame.
            self._publish(exclude=connection)
            return True

    def leave(self, key: str, connection: object):
        with self._lock:
            presence = self._presence.get(key)
            if presence is None or presence.streams.pop(connection, None) is None:
                return
            presence.last_seen_at = time.time()
            if not presence.streams:
                # Compare the specific timer, so a stale callback cannot expire a new session.
                def expire():
                    with self._lock:
                        if presence.grace is timer and self._presence.get(key) is presence:
                            del self._presence[key]
                            self._publish()

                timer = asyncio.get_running_loop().call_later(DISCONNECT_GRACE, expire)
                presence.grace = timer
            self._publish()
