from fastapi import APIRouter

from backend.core import storage, telemetry

router = APIRouter()


@router.get("/api/runtime/usage")
def runtime_usage():
    with storage.database() as db:
        return telemetry.summary(db)
