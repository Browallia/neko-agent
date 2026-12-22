from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from starlette.concurrency import iterate_in_threadpool

from backend.core import media, storage

router = APIRouter(prefix="/api/media")


class MediaResponse(StreamingResponse):
    def __init__(self, file, **kwargs):
        self.file = file
        super().__init__(iterate_in_threadpool(iter(lambda: file.read(64 * 1024), b"")), **kwargs)

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.file.close()


@router.get("/{media_id}")
def get_reply_media(media_id: str, request: Request):
    if not media.MEDIA_ID.fullmatch(media_id):
        raise HTTPException(404, "图片不存在")
    with storage.database() as db:
        row = db.execute(
            "SELECT * FROM reply_media WHERE id=? AND message_id IS NOT NULL", (media_id,),
        ).fetchone()
    if row is None:
        raise HTTPException(404, "图片不存在")
    try:
        file = media.open_stored(row)
    except (OSError, media.MediaError):
        raise HTTPException(404, "图片已清理或不可用") from None
    etag = '"' + row["sha256"] + '"'
    headers = {
        "Content-Disposition": "inline; filename*=UTF-8''" + quote(row["name"], safe=""),
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "Cache-Control": "private, max-age=31536000, immutable",
        "Vary": "Authorization",
        "ETag": etag,
    }
    tags = request.headers.get("if-none-match", "").split(",")
    if any(tag.strip().removeprefix("W/") in (etag, "*") for tag in tags):
        file.close()
        return Response(status_code=304, headers=headers)
    headers["Content-Length"] = str(row["size_bytes"])
    return MediaResponse(file, media_type=row["mime"], headers=headers)
