from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict

from backend.core import events
from backend.ops import doctor

router = APIRouter()


class DoctorRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    force: bool = False


@router.post("/api/system/doctor")
async def system_doctor(
    request: Request, response: Response, body: DoctorRequest | None = None
):
    state = request.app.state
    host = state.authorize_update(request)
    if not host and not getattr(request.state, "device_id", None):
        raise HTTPException(403, "系统体检需要主机或已配对设备访问")
    core = getattr(state, "doctor", None)
    if core is None:
        core = state.doctor = doctor.Doctor()
    token, lan = state.device_auth()
    view = doctor.ServerView(
        getattr(state, "server_launch", None), token, lan, not events.is_shutting_down()
    )
    result = await core.get(view=view, force=bool(body and body.force))
    response.headers["Cache-Control"] = "no-store"
    if host:
        return result
    return {key: result[key] for key in ("status", "mode", "duration_ms", "human")}
