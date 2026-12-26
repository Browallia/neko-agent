from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Path
from pydantic import BaseModel, ConfigDict

from backend.knowledge import loose_ends

router = APIRouter(prefix="/api/loose-ends")


class LooseEndAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["todo", "continue", "done", "dismiss", "reopen"]


@router.post("/{item_id}/action")
def act_on_loose_end(item_id: Annotated[int, Path(gt=0, le=2**63 - 1)], body: LooseEndAction):
    return loose_ends.transition(item_id, body.action, datetime.now().astimezone())
