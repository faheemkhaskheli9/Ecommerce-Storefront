"""Product image uploads using Cloudflare R2 or a local development folder."""

import hashlib
import hmac
import http.client
import ipaddress
import os
import re
import socket
import ssl
import time
import urllib.parse
from pathlib import Path

import boto3
from botocore.config import Config

MAX_IMAGE_BYTES = 2 * 1024 * 1024
CONTENT_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
LOCAL_MEDIA_ROOT = Path(os.getenv("LOCAL_MEDIA_ROOT", ".local-media")).resolve()
FETCH_TIMEOUT_SECONDS = 10  # per connect or read
FETCH_DEADLINE_SECONDS = 30  # whole download, so a server dripping bytes cannot hold the worker
FETCH_MAX_REDIRECTS = 3


class ImageFetchError(ValueError):
    """Why an image link could not be imported; the message is safe to show the merchant."""


def _public_address(host: str, port: int) -> str:
    try:
        answers = {info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)}
    except (socket.gaierror, UnicodeError) as exc:
        raise ImageFetchError("The link's host was not found") from exc
    # Every answer must be public, not just the one we would use: otherwise a mixed answer lets a host point at
    # 127.0.0.1 or the cloud metadata address (169.254.169.254) half the time.
    addresses = [ipaddress.ip_address(answer.split("%")[0]) for answer in answers]
    if not addresses or any(not address.is_global or address.is_multicast for address in addresses):
        raise ImageFetchError("The link points at a private or reserved address")
    return str(addresses[0])


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """Connects to the address that was checked, not to a fresh DNS answer (no DNS rebinding)."""

    def __init__(self, host, port, address):
        super().__init__(host, port, timeout=FETCH_TIMEOUT_SECONDS)
        self.address = address

    def connect(self):
        self.sock = socket.create_connection((self.address, self.port), self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, port, address):
        super().__init__(host, port, timeout=FETCH_TIMEOUT_SECONDS, context=ssl.create_default_context())
        self.address = address

    def connect(self):
        # The certificate is still checked against the link's host name.
        self.sock = self._context.wrap_socket(socket.create_connection((self.address, self.port), self.timeout), server_hostname=self.host)


def sniff_image_type(body: bytes) -> str | None:
    """The type from the file's own signature; a server's Content-Type header is not trusted."""
    if body.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if body.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if body[:4] == b"RIFF" and body[8:12] == b"WEBP":
        return "image/webp"
    return None


def fetch_image(url: str) -> tuple[bytes, str]:
    """Download a merchant-supplied image link without letting it reach private networks (PRD v2 7.18).

    Only http(s) on ports 80 and 443; every hop of a redirect is checked again; the body is capped at
    MAX_IMAGE_BYTES and must be a JPEG, PNG or WebP by its signature. Returns (body, content type).
    """
    deadline = time.monotonic() + FETCH_DEADLINE_SECONDS
    for _ in range(FETCH_MAX_REDIRECTS + 1):
        try:
            parts = urllib.parse.urlsplit(url)
        except ValueError as exc:
            raise ImageFetchError("The link is not a valid web address") from exc
        try:
            port = parts.port or (443 if parts.scheme == "https" else 80)
        except ValueError as exc:
            raise ImageFetchError("The link has an invalid port") from exc
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ImageFetchError("The link must start with http:// or https://")
        if port not in (80, 443):
            raise ImageFetchError("Only links on the standard web ports are fetched")
        address = _public_address(parts.hostname, port)
        connection = (_PinnedHTTPSConnection if parts.scheme == "https" else _PinnedHTTPConnection)(parts.hostname, port, address)
        try:
            # Pasted links often carry raw spaces or non-ASCII letters; existing %xx escapes are kept as they are.
            target = urllib.parse.urlunsplit(("", "", parts.path or "/", parts.query, ""))
            connection.request(
                "GET",
                urllib.parse.quote(target, safe="%/:=&?~#+!$,;'@()*[]"),
                headers={"User-Agent": "MarketdayImageImport/1.0", "Accept": ", ".join(CONTENT_TYPES)},
            )
            response = connection.getresponse()
            if response.status in (301, 302, 303, 307, 308) and response.getheader("Location"):
                location = response.getheader("Location").encode("latin-1")  # http.client decodes header bytes as latin-1
                url = urllib.parse.urljoin(url, urllib.parse.quote(location, safe="%/:=&?~#+!$,;'@()*[]"))
                continue
            if response.status != 200:
                raise ImageFetchError(f"The server answered {response.status}")
            body = bytearray()
            while len(body) <= MAX_IMAGE_BYTES:
                if time.monotonic() > deadline:
                    raise ImageFetchError("The download took too long")
                chunk = response.read1(64 * 1024)  # read1: one socket read, so the deadline is checked between drips
                if not chunk:
                    break
                body.extend(chunk)
        except ImageFetchError:
            raise
        except (OSError, http.client.HTTPException, ValueError) as exc:  # ValueError: a malformed redirect or host
            raise ImageFetchError("The image could not be downloaded") from exc
        finally:
            connection.close()
        if len(body) > MAX_IMAGE_BYTES:
            raise ImageFetchError("The image is larger than 2 MB")
        content_type = sniff_image_type(bytes(body))
        if not content_type:
            raise ImageFetchError("The link is not a JPEG, PNG or WebP image")
        return bytes(body), content_type
    raise ImageFetchError("The link redirects too many times")


def put_object(key: str, body: bytes, content_type: str) -> None:
    """Store bytes the server already holds (the image import), as opposed to a browser upload."""
    if r2_configured():
        _client().put_object(Bucket=os.environ["R2_BUCKET_NAME"], Key=key, Body=body, ContentType=content_type)
    else:
        save_local(key, body)


def r2_configured() -> bool:
    return all(os.getenv(name) for name in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET_NAME", "R2_PUBLIC_BASE_URL"))


def _client():
    return boto3.client(
        "s3",
        endpoint_url=f"https://{os.environ['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com",
        region_name="auto",
        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
        config=Config(signature_version="s3v4"),
    )


def create_upload(key: str, content_type: str, size: int) -> dict:
    if r2_configured():
        url = _client().generate_presigned_url(
            "put_object",
            Params={"Bucket": os.environ["R2_BUCKET_NAME"], "Key": key, "ContentType": content_type, "ContentLength": size},
            ExpiresIn=600,
        )
        return {"upload_url": url, "upload_method": "PUT", "upload_headers": {"Content-Type": content_type}, "image_url": public_url(key)}
    expires = int(time.time()) + 600
    token = hmac.new(_local_key().encode(), f"{key}:{content_type}:{size}:{expires}".encode(), hashlib.sha256).hexdigest()
    return {
        "upload_url": f"/media/local/{key}?content_type={content_type}&size={size}&expires={expires}&token={token}",
        "upload_method": "PUT",
        "upload_headers": {"Content-Type": content_type},
        "image_url": public_url(key),
    }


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
