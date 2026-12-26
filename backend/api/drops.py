from typing import Annotated, Literal

from fastapi import (
    APIRouter,
    File,
    Form,
    HTTPException,
    Path,
    Query,
    Response,
    UploadFile,
)
from pydantic import BaseModel, ConfigDict, Field

from backend.api.chat import MAX_ATTACHMENT_BYTES, MAX_ATTACHMENTS, attachment_mime
from backend.knowledge import drops
from backend.safety.secret_detector import SECRET

router = APIRouter(prefix="/api/drops")
Target = Literal["auto", "space", "todo", "wiki"]
DropId = Annotated[int, Path(gt=0, le=2**63 - 1)]


@router.post("")
def create_drop(
    response: Response,
    client_key: Annotated[str, Form(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")],
    target: Annotated[Target, Form()] = "auto",
    space_slug: Annotated[str | None, Form(max_length=100)] = None,
    text: Annotated[str, Form(max_length=1800)] = "",
    file: Annotated[list[UploadFile] | None, File()] = None,
    files: Annotated[list[UploadFile] | None, File()] = None,
):
    drops.validate_text(text)
    drops.validate_text(client_key)
    uploads = (file or []) + (files or [])
    if len(uploads) > MAX_ATTACHMENTS:
        raise HTTPException(413, f"每次最多上传 {MAX_ATTACHMENTS} 张图片")
    attachments = []
    for upload in uploads:
        raw_name = upload.filename or ""
        name = raw_name.replace("\\", "/").rsplit("/", 1)[-1].strip()
        if not name or len(name) > 200 or not raw_name.isprintable() or SECRET.search(raw_name):
            raise HTTPException(400, "请检查图片文件名")
        data = upload.file.read(MAX_ATTACHMENT_BYTES + 1)
        if not data or len(data) > MAX_ATTACHMENT_BYTES:
            raise HTTPException(413, "请选择非空且不超过 10 MiB 的图片")
        mime = attachment_mime(data)
        if not mime.startswith("image/"):
            raise HTTPException(415, "请选择 PNG、JPEG、GIF 或 WebP 图片")
        attachments.append((name, mime, data))
    text = text.strip()
    if not text and not attachments:
        raise HTTPException(422, "请写一句话、贴个链接或选一张图片")
    receipt = drops.create(client_key, target, space_slug, text, attachments)
    response.status_code = 202 if receipt["status"] == "processing" else 200
    return {"receipt": receipt}


@router.get("")
def list_drops(limit: Annotated[int, Query(ge=1, le=100)] = 20):
    return drops.recent(limit)


class DropPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: Target | None = None
    space_slug: str | None = Field(default=None, max_length=100)
    note: str | None = Field(default=None, max_length=1800)


@router.patch("/{drop_id}")
def change_drop(drop_id: DropId, body: DropPatch, response: Response):
    patch = body.model_dump(exclude_unset=True)
    if not patch or ("target" in patch and patch["target"] is None):
        raise HTTPException(422, "请提供新的去向或备注")
    if "note" in patch:
        drops.validate_text(patch["note"] or "")
    receipt = drops.change(drop_id, patch)
    response.status_code = 202 if receipt["status"] == "processing" else 200
    return {"receipt": receipt}


@router.post("/{drop_id}/undo")
def undo_drop(drop_id: DropId):
    return {"receipt": drops.undo(drop_id)}
