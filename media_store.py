"""
Uploaded photos, videos, voice notes and documents.

Where files live:
- Cloudflare R2 (object storage, free up to 10 GB) when the R2_* variables are set. The database
  keeps only a small record of each file (name, type, size, owner), not the file itself.
- Otherwise, in the database (the old way). Files uploaded before R2 was set up stay there until
  `python migrate_media_to_r2.py` copies them.
- The server's disk is only a cache: Render wipes it on every redeploy and restart.

GET /uploads/{kind}/{name}   (same URLs as before, so existing messages and both apps keep working)
  1. from the disk cache when it's there
  2. otherwise from the database copy, if there is one (files from before R2)
  3. otherwise from R2 (and the cache is filled again)
  4. 404 when none of them has it; names without a database record never reach R2
  Videos, and documents over 10 MB, in R2 are not passed through this server: the answer is a
  redirect to a short-lived signed R2 link, which also lets video players jump around (byte ranges).

View once: photos and videos sent as "view once" are named once_<random>.<ext>. They are never
cached (Cache-Control: no-store) and are deleted everywhere (R2, database, disk cache) as soon as
the receiver has opened them (message_routes: POST /api/messages/{id}/view-once/opened).

R2 settings (Render: Environment; locally: .env):
  R2_ACCOUNT_ID         the id in your Cloudflare dashboard URL (dash.cloudflare.com/<id>/...)
  R2_ACCESS_KEY_ID      from R2 > Manage API tokens > Create API token
  R2_SECRET_ACCESS_KEY  shown once when the token is created
  R2_BUCKET             the bucket name, e.g. flick-media
  R2_ENDPOINT           optional: another S3-compatible endpoint (used by tests)
"""

import asyncio
import logging
import os
import re
import shutil
import uuid
from typing import BinaryIO, Optional, Tuple

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, RedirectResponse, Response

from database import async_session_factory
from models import MediaFile

logger = logging.getLogger("Media")

router = APIRouter(tags=["media"])

UPLOAD_ROOT = "uploads"
KINDS = {"images", "videos", "audio", "documents"}
# Documents are downloaded, never shown by the browser (an uploaded .html or .svg must not run
# as a page of this site); only PDFs open in the browser's viewer
INLINE_DOCUMENT_EXTS = {"pdf"}
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,120}$")
CONTENT_TYPES = {
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "gif": "image/gif",
    "webp": "image/webp",
    "heic": "image/heic",
    "m4a": "audio/mp4",
    "pdf": "application/pdf",
    "mp4": "video/mp4",
    "mov": "video/quicktime",
    "m4v": "video/x-m4v",
    "3gp": "video/3gpp",
    "webm": "video/webm",
    "mkv": "video/x-matroska",
}
# View-once photos / videos: once_<random>.<ext> (see the top of this file)
VIEW_ONCE_PREFIX = "once_"
VIEW_ONCE_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
# Bigger files in R2 are handed out as signed R2 links instead of passing through this server
# (videos always: players need byte ranges). The links work for this long.
PASS_THROUGH_MAX_BYTES = 10 * 1024 * 1024
SIGNED_LINK_SECONDS = 3600
# Uploads bigger than this aren't kept in the server's disk cache while R2 has them
CACHE_MAX_BYTES = 10 * 1024 * 1024
# Names are random, so a file never changes: browsers may keep it
CACHE_HEADERS = {
    "Cache-Control": "public, max-age=31536000, immutable",
    "X-Content-Type-Options": "nosniff",
}

for _kind in KINDS:
    os.makedirs(os.path.join(UPLOAD_ROOT, _kind), exist_ok=True)


# -----------------------------------------------------------------------------
# Cloudflare R2 (S3-compatible)
# -----------------------------------------------------------------------------
def _env(name: str) -> str:
    return os.getenv(name, "").strip().strip('"\'')


R2_BUCKET = _env("R2_BUCKET")
_r2_endpoint = _env("R2_ENDPOINT") or (
    f"https://{_env('R2_ACCOUNT_ID')}.r2.cloudflarestorage.com" if _env("R2_ACCOUNT_ID") else ""
)
_r2_client = None

if R2_BUCKET and _r2_endpoint and _env("R2_ACCESS_KEY_ID") and _env("R2_SECRET_ACCESS_KEY"):
    try:
        import boto3
        from botocore.config import Config

        _r2_client = boto3.client(
            "s3",
            endpoint_url=_r2_endpoint,
            aws_access_key_id=_env("R2_ACCESS_KEY_ID"),
            aws_secret_access_key=_env("R2_SECRET_ACCESS_KEY"),
            region_name="auto",
            config=Config(
                signature_version="s3v4",
                retries={"max_attempts": 3, "mode": "standard"},
                connect_timeout=10,
                read_timeout=30,
                # Cloudflare's recommended settings for current boto3 versions
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
                # Some S3-compatible services want one style of bucket address: R2_ADDRESSING_STYLE
                # = "virtual" (bucket.host/key, e.g. Railway Buckets) or "path" (host/bucket/key).
                # Not set: boto3 decides (what Cloudflare R2 has always used here).
                s3={"addressing_style": _env("R2_ADDRESSING_STYLE").lower()}
                if _env("R2_ADDRESSING_STYLE").lower() in ("virtual", "path")
                else None,
            ),
        )
        logger.info("Media files are stored in R2 bucket %s", R2_BUCKET)
    except Exception as e:
        logger.error("R2 is configured but could not be set up (%s); files go to the database", e)
        _r2_client = None
else:
    logger.info("R2 is not configured (R2_* variables); media files are stored in the database")


def r2_enabled() -> bool:
    return _r2_client is not None


def _r2_key(kind: str, name: str) -> str:
    return f"{kind}/{name}"


async def r2_put(kind: str, name: str, data: bytes, content_type: str) -> None:
    await asyncio.to_thread(
        _r2_client.put_object,
        Bucket=R2_BUCKET,
        Key=_r2_key(kind, name),
        Body=data,
        ContentType=content_type,
        CacheControl=headers_for(kind, name)["Cache-Control"],  # view-once files: no-store
    )


async def r2_get(kind: str, name: str) -> Optional[bytes]:
    """The file's bytes from R2, or None if it isn't there."""
    def fetch() -> Optional[bytes]:
        try:
            obj = _r2_client.get_object(Bucket=R2_BUCKET, Key=_r2_key(kind, name))
        except _r2_client.exceptions.NoSuchKey:
            return None
        return obj["Body"].read()

    return await asyncio.to_thread(fetch)


async def r2_put_file(kind: str, name: str, fileobj: BinaryIO, content_type: str, cache_control: str) -> None:
    """Uploads a file object in parts (boto3 multipart), so a 100 MB video is never all in memory."""
    fileobj.seek(0)
    await asyncio.to_thread(
        _r2_client.upload_fileobj,
        fileobj,
        R2_BUCKET,
        _r2_key(kind, name),
        ExtraArgs={"ContentType": content_type, "CacheControl": cache_control},
    )


async def r2_delete(kind: str, name: str) -> None:
    await asyncio.to_thread(_r2_client.delete_object, Bucket=R2_BUCKET, Key=_r2_key(kind, name))


def r2_signed_link(kind: str, name: str, content_type: str, headers: dict) -> str:
    """A link straight to the file in R2, valid for SIGNED_LINK_SECONDS, with this site's headers."""
    params = {
        "Bucket": R2_BUCKET,
        "Key": _r2_key(kind, name),
        "ResponseContentType": content_type,
        "ResponseCacheControl": headers.get("Cache-Control", CACHE_HEADERS["Cache-Control"]),
    }
    if headers.get("Content-Disposition"):
        params["ResponseContentDisposition"] = headers["Content-Disposition"]
    return _r2_client.generate_presigned_url("get_object", Params=params, ExpiresIn=SIGNED_LINK_SECONDS)


async def r2_size(kind: str, name: str) -> Optional[int]:
    """Size of the file in R2, or None if it isn't there."""
    def head() -> Optional[int]:
        try:
            return int(_r2_client.head_object(Bucket=R2_BUCKET, Key=_r2_key(kind, name))["ContentLength"])
        except Exception:
            return None

    return await asyncio.to_thread(head)


# -----------------------------------------------------------------------------
# Saving and serving
# -----------------------------------------------------------------------------
def new_name(prefix: str, ext: str, view_once: bool = False) -> str:
    """
    photo_<128 random bits>.jpg: unguessable, so a link can't be found by trying names.
    View once: once_<random>.jpg (never cached, deleted once opened).
    """
    return f"{VIEW_ONCE_PREFIX if view_once else prefix + '_'}{uuid.uuid4().hex}.{ext}"


def is_view_once_name(name: str) -> bool:
    return str(name or "").startswith(VIEW_ONCE_PREFIX)


_MEDIA_URL_RE = re.compile(r"/uploads/(images|videos|audio|documents)/([A-Za-z0-9_.-]{1,120})(?:[?#].*)?$")


def media_ref(url: str) -> Optional[Tuple[str, str]]:
    """(kind, name) of a /uploads/... address (absolute or not), or None."""
    m = _MEDIA_URL_RE.search(str(url or ""))
    if not m or m.group(2).startswith("."):
        return None
    return m.group(1), m.group(2)


def document_name(original: str) -> str:
    """
    doc_<random>_<the original name, made safe>: unguessable like every upload, and a download
    keeps a recognisable name (report.pdf -> doc_1f2e..._report.pdf).
    """
    base = os.path.basename(str(original or "").replace("\\", "/")).strip() or "file"
    stem, dot, ext = base.rpartition(".")
    if not dot:
        stem, ext = base, ""
    clean = lambda t: re.sub(r"[^A-Za-z0-9_.-]+", "_", t).strip("._") or "file"
    ext = re.sub(r"[^A-Za-z0-9]", "", ext)[:10].lower()
    prefix = f"doc_{uuid.uuid4().hex}_"
    room = 120 - len(prefix) - (len(ext) + 1 if ext else 0)
    return prefix + clean(stem)[:room] + (f".{ext}" if ext else "")


def headers_for(kind: str, name: str) -> dict:
    if is_view_once_name(name):
        return VIEW_ONCE_HEADERS
    if kind != "documents":
        return CACHE_HEADERS
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    readable = name.split("_", 2)[-1] if name.startswith("doc_") else name
    disposition = "inline" if ext in INLINE_DOCUMENT_EXTS else "attachment"
    return {**CACHE_HEADERS, "Content-Disposition": f'{disposition}; filename="{readable}"'}


def media_type_for(kind: str, name: str) -> str:
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if kind == "documents" and ext not in INLINE_DOCUMENT_EXTS:
        return "application/octet-stream"
    return CONTENT_TYPES.get(ext, "application/octet-stream")


def _cache_path(kind: str, name: str) -> str:
    return os.path.join(UPLOAD_ROOT, kind, name)


def _write_cache(kind: str, name: str, data: bytes) -> None:
    try:
        with open(_cache_path(kind, name), "wb") as f:
            f.write(data)
    except OSError as e:
        logger.debug("Media cache write failed for %s: %s", name, e)


async def save_media(kind: str, name: str, data: bytes, owner_id: Optional[str]) -> str:
    """Stores the file (R2 if set up, else the database; then the disk cache). Returns its /uploads/... path."""
    content_type = media_type_for(kind, name)
    stored = b""  # an empty database copy means "the file is in R2"
    if r2_enabled():
        try:
            await r2_put(kind, name, data, content_type)
        except Exception as e:
            # Never lose an upload: keep it in the database instead
            logger.error("R2 upload failed for %s (%s); keeping it in the database", name, e)
            stored = data
    else:
        stored = data
    async with async_session_factory() as db:
        db.add(MediaFile(
            name=name, kind=kind, content_type=content_type,
            size=len(data), data=stored, owner_id=owner_id,
        ))
        await db.commit()
    _write_cache(kind, name, data)
    return f"/{UPLOAD_ROOT}/{kind}/{name}"


async def save_media_file(kind: str, name: str, fileobj: BinaryIO, size: int, owner_id: Optional[str]) -> str:
    """
    Like save_media, for big files (videos up to 100 MB, documents up to 50 MB) that the upload left in a file
    on disk: R2 gets it in parts, so the whole file is never in memory (except when R2 isn't set
    up, or failed: then the database keeps it, as for every other upload). Returns its path.
    """
    content_type = media_type_for(kind, name)
    stored = b""  # an empty database copy means "the file is in R2"
    if r2_enabled():
        try:
            await r2_put_file(kind, name, fileobj, content_type, headers_for(kind, name)["Cache-Control"])
        except Exception as e:
            logger.error("R2 upload failed for %s (%s); keeping it in the database", name, e)
            fileobj.seek(0)
            stored = fileobj.read()
    else:
        fileobj.seek(0)
        stored = fileobj.read()
    async with async_session_factory() as db:
        db.add(MediaFile(
            name=name, kind=kind, content_type=content_type,
            size=size, data=stored, owner_id=owner_id,
        ))
        await db.commit()
    # The disk cache is for files served by this server; big ones in R2 are fetched from R2
    if stored or size <= CACHE_MAX_BYTES:
        try:
            fileobj.seek(0)
            with open(_cache_path(kind, name), "wb") as f:
                shutil.copyfileobj(fileobj, f, 1024 * 1024)
        except OSError as e:
            logger.debug("Media cache write failed for %s: %s", name, e)
    return f"/{UPLOAD_ROOT}/{kind}/{name}"


async def delete_media(kind: str, name: str) -> None:
    """Removes a file everywhere: the disk cache, the database record (and copy) and R2."""
    if kind not in KINDS or not NAME_RE.match(name) or name.startswith("."):
        return
    try:
        os.remove(_cache_path(kind, name))
    except FileNotFoundError:
        pass
    except OSError as e:
        logger.warning("Couldn't remove cached %s: %s", name, e)
    async with async_session_factory() as db:
        row = await db.get(MediaFile, name)
        if row is not None and row.kind == kind:
            await db.delete(row)
            await db.commit()
    if r2_enabled():
        try:
            await r2_delete(kind, name)
        except Exception as e:
            logger.error("R2 delete failed for %s: %s", name, e)


async def delete_view_once_media(url: str, owner_id: str) -> bool:
    """
    Deletes the file of an opened view-once photo / video. Only view-once files uploaded by the
    message's sender: a message can't point at someone else's file to get it deleted.
    Returns whether a file was deleted.
    """
    ref = media_ref(url)
    if not ref or ref[0] not in ("images", "videos") or not is_view_once_name(ref[1]):
        return False
    kind, name = ref
    async with async_session_factory() as db:
        row = await db.get(MediaFile, name)
    if row is None or row.kind != kind or not owner_id or row.owner_id != owner_id:
        return False
    await delete_media(kind, name)
    return True


@router.get("/uploads/{kind}/{name}")
async def serve_media(kind: str, name: str):
    if kind not in KINDS or not NAME_RE.match(name) or name.startswith("."):
        raise HTTPException(status_code=404, detail="Not found")
    media_type = media_type_for(kind, name)
    headers = headers_for(kind, name)
    path = _cache_path(kind, name)
    if os.path.isfile(path):
        return FileResponse(path, media_type=media_type, headers=headers)
    async with async_session_factory() as db:
        row = await db.get(MediaFile, name)
    # Every upload has a database record, so a name without one doesn't exist: answer 404 without
    # asking R2 (made-up names can't run up R2 read charges)
    if row is None or row.kind != kind:
        raise HTTPException(status_code=404, detail="Not found")
    data = row.data or None
    if data is None and r2_enabled() and (kind == "videos" or (row.size or 0) > PASS_THROUGH_MAX_BYTES):
        # Straight from R2: nothing this big passes through the server, and players can seek
        content_type = media_type if kind == "documents" else (row.content_type or media_type)
        try:
            link = r2_signed_link(kind, name, content_type, headers)
        except Exception as e:
            logger.error("R2 link failed for %s: %s", name, e)
            raise HTTPException(status_code=503, detail="Media temporarily unavailable")
        return RedirectResponse(link, status_code=302, headers={"Cache-Control": "no-store"})
    if data is None and r2_enabled():
        try:
            data = await r2_get(kind, name)
        except Exception as e:
            logger.error("R2 read failed for %s: %s", name, e)
            raise HTTPException(status_code=503, detail="Media temporarily unavailable")
    if data is None:
        raise HTTPException(status_code=404, detail="Not found")
    _write_cache(kind, name, data)
    if kind == "videos" and os.path.isfile(path):
        # From the cache file: answers byte-range requests, which video players need
        return FileResponse(path, media_type=row.content_type or media_type, headers=headers)
    return Response(
        content=data, media_type=media_type if kind == "documents" else (row.content_type or media_type), headers=headers
    )
