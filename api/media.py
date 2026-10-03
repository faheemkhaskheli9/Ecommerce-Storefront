"""Product image uploads using Cloudflare R2 or a local development folder."""
import hashlib
import hmac
import os
import re
import time
from pathlib import Path

import boto3
from botocore.config import Config

MAX_IMAGE_BYTES = 2 * 1024 * 1024
CONTENT_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
LOCAL_MEDIA_ROOT = Path(os.getenv("LOCAL_MEDIA_ROOT", ".local-media")).resolve()


def r2_configured() -> bool:
    return all(os.getenv(name) for name in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET_NAME", "R2_PUBLIC_BASE_URL"))


def _client():
    return boto3.client(
        "s3", endpoint_url=f"https://{os.environ['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com",
        region_name="auto", aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
        config=Config(signature_version="s3v4"),
    )


def create_upload(key: str, content_type: str, size: int) -> dict:
    if r2_configured():
        url = _client().generate_presigned_url(
            "put_object", Params={"Bucket": os.environ["R2_BUCKET_NAME"], "Key": key, "ContentType": content_type, "ContentLength": size}, ExpiresIn=600,
        )
        return {"upload_url": url, "upload_method": "PUT", "upload_headers": {"Content-Type": content_type}, "image_url": public_url(key)}
    expires = int(time.time()) + 600
    token = hmac.new(_local_key().encode(), f"{key}:{content_type}:{size}:{expires}".encode(), hashlib.sha256).hexdigest()
    return {"upload_url": f"/media/local/{key}?content_type={content_type}&size={size}&expires={expires}&token={token}", "upload_method": "PUT", "upload_headers": {"Content-Type": content_type}, "image_url": public_url(key)}


def _local_key() -> str:
    return os.getenv("MEDIA_SIGNING_KEY", "marketday-local-media-development-key")


def verify_local_upload(key: str, content_type: str, size: int, expires: int, token: str) -> bool:
    expected = hmac.new(_local_key().encode(), f"{key}:{content_type}:{size}:{expires}".encode(), hashlib.sha256).hexdigest()
    return expires >= int(time.time()) and hmac.compare_digest(expected, token)


def save_local(key: str, body: bytes) -> None:
    path = (LOCAL_MEDIA_ROOT / key).resolve()
    if not path.is_relative_to(LOCAL_MEDIA_ROOT):
        raise ValueError("Invalid media path")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)


def object_exists(key: str) -> bool:
    if r2_configured():
        try:
            meta = _client().head_object(Bucket=os.environ["R2_BUCKET_NAME"], Key=key)
        except Exception:
            return False
        return meta.get("ContentLength", MAX_IMAGE_BYTES + 1) <= MAX_IMAGE_BYTES and meta.get("ContentType") in CONTENT_TYPES
    path = (LOCAL_MEDIA_ROOT / key).resolve()
    return path.is_relative_to(LOCAL_MEDIA_ROOT) and path.is_file() and path.stat().st_size <= MAX_IMAGE_BYTES


def delete_object(key: str) -> None:
    """Remove a stored object; a key that is already gone is not an error."""
    if r2_configured():
        _client().delete_object(Bucket=os.environ["R2_BUCKET_NAME"], Key=key)
        return
    path = (LOCAL_MEDIA_ROOT / key).resolve()
    if not path.is_relative_to(LOCAL_MEDIA_ROOT):
        raise ValueError("Invalid media path")
    path.unlink(missing_ok=True)


def public_url(key: str) -> str:
    if r2_configured():
        return f"{os.environ['R2_PUBLIC_BASE_URL'].rstrip('/')}/{key}"
    return f"{os.getenv('API_PUBLIC_URL', 'http://127.0.0.1:8000').rstrip('/')}/media/{key}"


def local_content_type(key: str) -> str | None:
    suffix = Path(key).suffix.lower().lstrip(".")
    return next((kind for kind, ext in CONTENT_TYPES.items() if suffix == ext), None)


def valid_key_for_store(key: str, store_id: int) -> bool:
    return bool(re.fullmatch(rf"(?:products|messages)/{store_id}/[0-9a-f]{{32}}\.(?:jpg|png|webp)", key))


def valid_media_key(key: str) -> bool:
    return bool(re.fullmatch(r"(?:products|messages)/[1-9][0-9]*/[0-9a-f]{32}\.(?:jpg|png|webp)", key))
