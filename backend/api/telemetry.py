from fastapi import APIRouter

from backend.core import storage, telemetry

router = APIRouter()


@router.get("/api/runtime/usage")
def runtime_usage():
    with storage.database() as db:
        return telemetry.summary(db)


@router.get("/api/runtime/context-events")
def context_events():
    with storage.database() as db:
        return telemetry.event_summary(db)


@router.get("/api/runtime/costs")
def runtime_costs():
    with storage.database() as db:
        return telemetry.cost_summary(db)
