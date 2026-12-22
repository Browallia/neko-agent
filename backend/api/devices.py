"""Owner device management and anonymous, rate-limited pairing redemption."""

import asyncio
import json
import sqlite3

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from backend.core import devices, network_addresses

router = APIRouter(prefix="/api/devices")
NO_STORE = {"Cache-Control": "no-store"}


class DeviceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


class IssueCode(DeviceBody):
    replace_code: str | None = Field(default=None, pattern=r"^[A-Z2-7]{8}$", max_length=8)


class CodeStatus(DeviceBody):
    code: str = Field(pattern=r"^[A-Z2-7]{8}$", max_length=8)


class PairDevice(DeviceBody):
    code: str = Field(max_length=8)
    name: str = Field(default="", max_length=40)
    platform: str = Field(default="", max_length=16)


class RenameDevice(DeviceBody):
    alias: str = Field(max_length=40)


def token_mode(request: Request) -> bool:
    return request.app.state.device_auth()[0]


def owner_action(operation, *args):
    try:
        return operation(*args)
    except devices.DeviceError as exc:
        raise HTTPException(exc.status, str(exc), headers=NO_STORE) from None


@router.get("")
async def list_devices(request: Request, response: Response):
    response.headers.update(NO_STORE)
    token, lan = request.app.state.device_auth()
    auth_source = getattr(request.app.state, "auth_source", None)
    token_source = (
        auth_source()
        if callable(auth_source)
        else ("explicit" if token else "lan_legacy" if lan else "none")
    )
    # Keep the plugin status-panel hook on its host's event loop.
    addresses = network_addresses.pairing_addresses(
        getattr(request.app.state, "server_launch", None), token=token, lan=lan,
    )
    snapshot = await run_in_threadpool(request.app.state.devices.snapshot)
    return {
        **snapshot, **addresses,
        "auth_mode": "token" if token else "lan" if lan else "local_only",
        "token_source": token_source,
        "current_key": devices.presence_key(
            getattr(request.state, "device_id", None), request.headers.get("x-neko-client-id")
        ),
    }


@router.post("/pair-code")
def issue_pair_code(request: Request, response: Response, body: IssueCode | None = None):
    if not token_mode(request):
        raise HTTPException(400, "当前为免密模式，无需配对码", headers=NO_STORE)
    response.headers.update(NO_STORE)
    return owner_action(request.app.state.devices.issue, body.replace_code if body else None)


@router.post("/pair-code/status")
def pair_code_status(body: CodeStatus, request: Request, response: Response):
    if not token_mode(request):
        raise HTTPException(400, "当前为免密模式，无需配对码", headers=NO_STORE)
    response.headers.update(NO_STORE)
    return {"status": request.app.state.devices.pair_status(body.code)}


async def read_pair_request(request: Request) -> PairDevice:
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        raise devices.DeviceError("配对请求无效", 400)
    body = bytearray()
    try:
        async for chunk in request.stream():
            if len(body) + len(chunk) > 1024:
                raise devices.DeviceError("配对请求过大", 413)
            body.extend(chunk)
        return PairDevice.model_validate(json.loads(body))
    except (UnicodeError, ValueError, RecursionError, ValidationError, ClientDisconnect):
        raise devices.DeviceError("配对请求无效", 400) from None


@router.post("/pair")
async def pair(request: Request, response: Response):
    if not token_mode(request):
        raise HTTPException(400, "当前为免密模式，无需配对码", headers=NO_STORE)
    service = request.app.state.devices
    try:
        # Use the transport peer, never a caller-controlled forwarded header.
        if not service.admit_attempt(request.client.host if request.client else ""):
            raise devices.DeviceError("配对尝试过多，请稍后再试", 429)
        try:
            async with asyncio.timeout(5):
                body = await read_pair_request(request)
        except TimeoutError:
            raise devices.DeviceError("配对请求超时", 408) from None
        result = await run_in_threadpool(service.redeem, body.code, body.name, body.platform)
    except devices.DeviceError as exc:
        await asyncio.sleep(devices.PAIR_FAILURE_DELAY)
        raise HTTPException(exc.status, str(exc), headers=NO_STORE) from None
    except sqlite3.Error:
        await asyncio.sleep(devices.PAIR_FAILURE_DELAY)
        raise HTTPException(503, "暂时无法保存设备，请重试", headers=NO_STORE) from None
    response.headers.update(NO_STORE)
    return result


@router.patch("/{device_id}", status_code=204)
def rename_device(device_id: str, body: RenameDevice, request: Request):
    owner_action(request.app.state.devices.rename, device_id, body.alias)
    return Response(status_code=204, headers=NO_STORE)


@router.delete("/{device_id}", status_code=204)
def revoke_device(device_id: str, request: Request):
    owner_action(request.app.state.devices.revoke, device_id)
    return Response(status_code=204, headers=NO_STORE)
