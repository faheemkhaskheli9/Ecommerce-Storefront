"""Routes for the uploads area, moved verbatim from main.py (issue #57)."""

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session
from database import get_db
from models import User
from schemas import MediaUploadRequest
import media
import uuid
from main import current_user, owner_store, queue_media_cleanup

router = APIRouter()


@router.post("/stores/{slug}/media/upload-url")
def media_upload_url(slug: str, data: MediaUploadRequest, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_products")
    extension = media.CONTENT_TYPES[data.content_type]
    key = f"products/{store.id}/{uuid.uuid4().hex}.{extension}"
    queue_media_cleanup(db, key)  # removed a day later if no product ends up using it
    db.commit()
    return {"key": key, **media.create_upload(key, data.content_type, data.size)}


@router.put("/media/local/{key:path}")
async def local_media_upload(key: str, request: Request, content_type: str, size: int, expires: int, token: str):
    if (
        media.r2_configured()
        or not media.valid_media_key(key)
        or size < 1
        or size > media.MAX_IMAGE_BYTES
        or media.local_content_type(key) != content_type
        or not media.verify_local_upload(key, content_type, size, expires, token)
    ):
        raise HTTPException(403, "Upload link is invalid or expired")
    chunks = bytearray()
    async for chunk in request.stream():
        chunks.extend(chunk)
        if len(chunks) > media.MAX_IMAGE_BYTES:
            raise HTTPException(413, "Image must be smaller than 2 MB")
    if not chunks or len(chunks) != size:
        raise HTTPException(400, "Uploaded image size does not match the signed upload link")
    media.save_local(key, bytes(chunks))
    return {"uploaded": True}


@router.get("/media/{key:path}")
def serve_local_media(key: str):
    if media.r2_configured() or not media.valid_media_key(key):
        raise HTTPException(404, "Image not found")
    path = media.LOCAL_MEDIA_ROOT / key
    if not path.is_file():
        raise HTTPException(404, "Image not found")
    return FileResponse(path, media_type=media.local_content_type(key), headers={"Cache-Control": "public, max-age=86400"})
