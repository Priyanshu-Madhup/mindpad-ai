"""
r2.py — Cloudflare R2 object storage for Mindpad AI (S3-compatible API).

Every user owns one folder, and inside it one folder per kind of file:

    users/{user_id}/pdfs/{doc_id}/{filename}
    users/{user_id}/insight-canvas/{notebook_id}/{timestamp}.png
    users/{user_id}/audio-podcast/{notebook_id}/{timestamp}.wav
    users/{user_id}/visual-podcast/{notebook_id}/{timestamp}.mp4

PDFs are keyed by doc_id (not notebook) because one uploaded PDF can be shared by several
notebooks through deduplication. Everything else is keyed by notebook, so deleting a notebook
or a user is a single prefix delete.

All uploads and deletes happen on the backend with the secret key; the browser only ever
receives the public URL. Files are read through R2_PUBLIC_URL (the bucket's public r2.dev
address or a custom domain). Keys contain unguessable ids, and no listing is exposed.

Environment (backend .env):
  R2_ACCOUNT_ID          Cloudflare account id
  R2_ACCESS_KEY_ID       R2 API token (Object Read & Write on the bucket)
  R2_SECRET_ACCESS_KEY
  R2_BUCKET              bucket name
  R2_PUBLIC_URL          public base URL of the bucket, no trailing slash
"""

import asyncio
import os
import re
import time
from typing import Optional
from urllib.parse import quote, unquote

import boto3
from botocore.config import Config
from dotenv import load_dotenv

load_dotenv()

R2_ACCOUNT_ID = os.environ.get("R2_ACCOUNT_ID", "")
R2_ACCESS_KEY_ID = os.environ.get("R2_ACCESS_KEY_ID", "")
R2_SECRET_ACCESS_KEY = os.environ.get("R2_SECRET_ACCESS_KEY", "")
R2_BUCKET = os.environ.get("R2_BUCKET", "")
R2_PUBLIC_URL = os.environ.get("R2_PUBLIC_URL", "").strip().rstrip("/")

# kind (as sent by the frontend) -> folder name inside the user's folder
FOLDERS = {
    "pdf": "pdfs",
    "insight-canvas": "insight-canvas",
    "audio-podcast": "audio-podcast",
    "visual-podcast": "visual-podcast",
}
# Every folder that is keyed by notebook (all except pdfs)
NOTEBOOK_FOLDERS = ("insight-canvas", "audio-podcast", "visual-podcast")

_client = None


def is_configured() -> bool:
    return all([R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_BUCKET, R2_PUBLIC_URL])


def _s3():
    global _client
    if _client is None:
        if not is_configured():
            raise RuntimeError(
                "Cloudflare R2 is not configured: set R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, "
                "R2_SECRET_ACCESS_KEY, R2_BUCKET and R2_PUBLIC_URL in the backend .env"
            )
        _client = boto3.client(
            "s3",
            endpoint_url=f"https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com",
            aws_access_key_id=R2_ACCESS_KEY_ID,
            aws_secret_access_key=R2_SECRET_ACCESS_KEY,
            region_name="auto",
            config=Config(signature_version="s3v4", retries={"max_attempts": 3, "mode": "standard"}),
        )
    return _client


# ── Keys & URLs ───────────────────────────────────────────────────────────────
def _safe(part: str) -> str:
    """Make one path segment safe: no slashes, no odd characters."""
    part = re.sub(r"[^A-Za-z0-9._-]+", "_", (part or "").strip())
    return part.strip("._") or "file"


def user_prefix(user_id: str) -> str:
    return f"users/{_safe(user_id)}/"


def build_key(user_id: str, kind: str, owner_id: str, filename: str) -> str:
    """
    kind      one of FOLDERS
    owner_id  doc_id for pdfs, notebook_id for everything else
    filename  stored name (extension included)
    """
    return f"{user_prefix(user_id)}{FOLDERS[kind]}/{_safe(owner_id)}/{_safe(filename)}"


def timestamped(ext: str) -> str:
    return f"{int(time.time() * 1000)}.{ext.lstrip('.')}"


def public_url(key: str) -> str:
    return f"{R2_PUBLIC_URL}/{quote(key, safe='/')}"


def url_to_key(url: str) -> Optional[str]:
    """The object key behind one of our public URLs, or None if the URL is not ours."""
    if not url or not R2_PUBLIC_URL or not url.startswith(R2_PUBLIC_URL + "/"):
        return None
    return unquote(url[len(R2_PUBLIC_URL) + 1:].split("?", 1)[0])


def url_belongs_to(url: str, user_id: str) -> bool:
    key = url_to_key(url)
    return bool(key) and key.startswith(user_prefix(user_id))


# ── Operations (boto3 is synchronous, so each runs in a worker thread) ────────
async def upload_bytes(key: str, data: bytes, content_type: str) -> str:
    """Store data under key and return its public URL."""
    await asyncio.to_thread(
        lambda: _s3().put_object(Bucket=R2_BUCKET, Key=key, Body=data, ContentType=content_type)
    )
    return public_url(key)


async def delete_key(key: str) -> None:
    await asyncio.to_thread(lambda: _s3().delete_object(Bucket=R2_BUCKET, Key=key))


async def delete_url(url: str) -> bool:
    """Delete the object behind one of our public URLs. Never raises; False if nothing was deleted."""
    key = url_to_key(url)
    if not key:
        return False
    try:
        await delete_key(key)
        return True
    except Exception as exc:
        print(f"[R2] delete failed for {key}: {exc}")
        return False


def _delete_prefix_sync(prefix: str) -> int:
    s3 = _s3()
    deleted = 0
    token = None
    while True:
        kwargs = {"Bucket": R2_BUCKET, "Prefix": prefix}
        if token:
            kwargs["ContinuationToken"] = token
        page = s3.list_objects_v2(**kwargs)
        keys = [{"Key": o["Key"]} for o in page.get("Contents", [])]
        if keys:
            s3.delete_objects(Bucket=R2_BUCKET, Delete={"Objects": keys, "Quiet": True})
            deleted += len(keys)
        if not page.get("IsTruncated"):
            return deleted
        token = page.get("NextContinuationToken")


async def delete_prefix(prefix: str) -> int:
    """Delete every object under prefix. Never raises; returns how many were deleted."""
    if not prefix.startswith("users/") or prefix.count("/") < 2:
        raise ValueError("refusing to delete a prefix that is not inside a user folder")
    try:
        return await asyncio.to_thread(_delete_prefix_sync, prefix)
    except Exception as exc:
        print(f"[R2] delete_prefix failed for {prefix}: {exc}")
        return 0


async def delete_user_folder(user_id: str) -> int:
    """Remove everything a user has stored (account deletion)."""
    return await delete_prefix(user_prefix(user_id))


async def delete_notebook_files(user_id: str, notebook_id: str) -> int:
    """Remove a notebook's insight canvas, audio podcast and visual podcast."""
    total = 0
    for folder in NOTEBOOK_FOLDERS:
        total += await delete_prefix(f"{user_prefix(user_id)}{folder}/{_safe(notebook_id)}/")
    return total
