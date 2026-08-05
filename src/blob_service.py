"""Vercel Blob operations and short-lived private download URL creation."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import httpx
from vercel.blob import (
    BlobError,
    delete_async,
    download_file_async,
    head_async,
    upload_file_async,
)

from src.config import (
    BLOB_API_URL,
    BLOB_API_VERSION,
    BLOB_REQUEST_TIMEOUT_SECONDS,
    DOWNLOAD_URL_TTL_SECONDS,
    settings,
)
from src.security import (
    create_private_download_url,
    parse_store_id_from_read_write_token,
)


@dataclass(frozen=True, slots=True)
class BlobMetadata:
    pathname: str
    size: int
    content_type: str
    url: str


@dataclass(frozen=True, slots=True)
class UploadedBlob:
    pathname: str
    url: str


async def get_blob_metadata(pathname: str) -> BlobMetadata:
    """Read private Blob metadata without downloading the object body."""
    token = settings.require_read_write_token()
    result = await head_async(pathname, token=token)
    return BlobMetadata(
        pathname=result.pathname,
        size=result.size,
        content_type=(result.content_type or "").lower().split(";", 1)[0],
        url=result.url,
    )


async def download_private_blob(pathname: str, destination: Path) -> None:
    """Stream a private Blob object to a local /tmp path."""
    token = settings.require_read_write_token()
    await download_file_async(
        pathname,
        destination,
        access="private",
        token=token,
        timeout=BLOB_REQUEST_TIMEOUT_SECONDS,
        overwrite=True,
        create_parents=True,
    )


async def upload_private_pdf(source: Path, pathname: str) -> UploadedBlob:
    """Upload the generated PDF to a random private Blob pathname."""
    token = settings.require_read_write_token()
    result = await upload_file_async(
        source,
        pathname,
        access="private",
        content_type="application/pdf",
        add_random_suffix=False,
        overwrite=False,
        cache_control_max_age=60,
        token=token,
        multipart=source.stat().st_size > 5 * 1024 * 1024,
    )
    return UploadedBlob(pathname=result.pathname, url=result.url)


async def delete_blobs(pathnames: list[str]) -> None:
    """Delete one or more Blob objects. Empty input is a no-op."""
    if not pathnames:
        return
    token = settings.require_read_write_token()
    await delete_async(pathnames, token=token)


async def issue_private_download_url(
    *,
    pathname: str,
    filename: str,
) -> str:
    """Issue signed-token material and build a private direct-download URL.

    The Python SDK currently exposes Blob object operations but not signed-token
    helpers, so this function calls the official Blob control endpoint with
    httpx and applies the same HMAC contract used by @vercel/blob.
    """
    token = settings.require_read_write_token()
    store_id = parse_store_id_from_read_write_token(token)
    valid_until_ms = int((time.time() + DOWNLOAD_URL_TTL_SECONDS) * 1000)
    request_id = f"{store_id}:{int(time.time() * 1000)}:{uuid4().hex[:16]}"

    headers = {
        "authorization": f"Bearer {token}",
        "content-type": "application/json",
        "x-api-version": BLOB_API_VERSION,
        "x-vercel-blob-store-id": store_id,
        "x-api-blob-request-id": request_id,
    }
    payload = {
        "pathname": pathname,
        "operations": ["get"],
        "validUntil": valid_until_ms,
    }

    async with httpx.AsyncClient(timeout=BLOB_REQUEST_TIMEOUT_SECONDS) as client:
        response = await client.post(
            f"{BLOB_API_URL}/signed-token",
            headers=headers,
            content=json.dumps(payload, separators=(",", ":")),
        )
    if response.status_code >= 400:
        raise BlobError(
            f"Không thể tạo URL tải xuống riêng tư (HTTP {response.status_code})."
        )

    try:
        data = response.json()
        delegation_token = str(data["delegationToken"])
        client_signing_token = str(data["clientSigningToken"])
        issued_valid_until = int(data["validUntil"])
    except (ValueError, KeyError, TypeError) as exc:
        raise BlobError("Phản hồi signed-token từ Vercel Blob không hợp lệ.") from exc

    return create_private_download_url(
        pathname=pathname,
        delegation_token=delegation_token,
        client_signing_token=client_signing_token,
        filename=filename,
        valid_until_ms=issued_valid_until,
    )
