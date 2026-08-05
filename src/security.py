"""Security helpers for names, sessions, Blob pathnames, and client tokens."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
import unicodedata
from pathlib import PurePosixPath
from urllib.parse import quote, urlencode
from uuid import uuid4

from src.config import (
    DOWNLOAD_URL_TTL_SECONDS,
    MAX_IMAGE_BYTES,
    SESSION_ID_MAX_LENGTH,
    SESSION_ID_MIN_LENGTH,
    UPLOAD_TOKEN_TTL_SECONDS,
)
from src.exceptions import BadRequestError

SESSION_RE = re.compile(
    rf"^[A-Za-z0-9_-]{{{SESSION_ID_MIN_LENGTH},{SESSION_ID_MAX_LENGTH}}}$"
)
SAFE_BLOB_COMPONENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
INVALID_FILENAME_RE = re.compile(r"[<>:\"/\\|?*\x00-\x1f\x7f]+")
MULTIPLE_DOTS_RE = re.compile(r"\.{2,}")


def validate_session_id(session_id: str) -> str:
    """Validate and return a URL/path-safe session identifier."""
    value = session_id.strip()
    if not SESSION_RE.fullmatch(value):
        raise BadRequestError(
            "INVALID_SESSION",
            "Mã phiên làm việc không hợp lệ. Hãy tải lại trang và thử lại.",
        )
    return value


def sanitize_original_name(filename: str) -> str:
    """Return a display-safe filename without path components or control chars."""
    normalized = unicodedata.normalize("NFKC", filename or "image.jpg")
    basename = PurePosixPath(normalized.replace("\\", "/")).name
    cleaned = INVALID_FILENAME_RE.sub("_", basename).strip(" .")
    cleaned = MULTIPLE_DOTS_RE.sub(".", cleaned)
    return (cleaned or "image.jpg")[:180]


def sanitize_pdf_filename(filename: str) -> str:
    """Sanitize a user-provided PDF filename and ensure a .pdf suffix."""
    normalized = unicodedata.normalize("NFKC", filename or "converted-images.pdf")
    basename = PurePosixPath(normalized.replace("\\", "/")).name
    cleaned = INVALID_FILENAME_RE.sub("_", basename)
    cleaned = MULTIPLE_DOTS_RE.sub(".", cleaned).strip(" ._")
    if not cleaned:
        cleaned = "converted-images"
    if not cleaned.lower().endswith(".pdf"):
        cleaned += ".pdf"
    stem = cleaned[:-4].strip(" ._") or "converted-images"
    return f"{stem[:116]}.pdf"


def build_upload_pathname(session_id: str) -> str:
    """Build a server-generated Blob pathname for one JPEG upload."""
    validate_session_id(session_id)
    return f"uploads/{session_id}/{uuid4().hex}.jpg"


def build_output_pathname(session_id: str) -> str:
    """Build a server-generated Blob pathname for one PDF output."""
    validate_session_id(session_id)
    return f"outputs/{session_id}/{uuid4().hex}.pdf"


def validate_scoped_pathname(
    pathname: str,
    session_id: str,
    *,
    allowed_roots: tuple[str, ...],
) -> str:
    """Reject traversal, external URLs, and pathnames outside the current session."""
    validate_session_id(session_id)
    if not pathname or pathname.startswith(("http://", "https://", "/")):
        raise BadRequestError("INVALID_PATHNAME", "Đường dẫn file không hợp lệ.")
    if "\\" in pathname or "//" in pathname or "\x00" in pathname:
        raise BadRequestError("INVALID_PATHNAME", "Đường dẫn file không hợp lệ.")

    pure = PurePosixPath(pathname)
    parts = pure.parts
    if any(part in {"", ".", ".."} for part in parts):
        raise BadRequestError("INVALID_PATHNAME", "Đường dẫn file không hợp lệ.")
    if len(parts) != 3 or parts[0] not in allowed_roots or parts[1] != session_id:
        raise BadRequestError(
            "PATHNAME_OUT_OF_SCOPE",
            "File không thuộc phiên làm việc hiện tại.",
        )
    if not SAFE_BLOB_COMPONENT_RE.fullmatch(parts[2]):
        raise BadRequestError("INVALID_PATHNAME", "Đường dẫn file không hợp lệ.")
    return pathname


def parse_store_id_from_read_write_token(token: str) -> str:
    """Parse the store ID using the current Vercel read/write token format."""
    parts = token.split("_")
    if len(parts) < 5 or parts[:3] != ["vercel", "blob", "rw"] or not parts[3]:
        raise RuntimeError("BLOB_READ_WRITE_TOKEN không đúng định dạng Vercel Blob hiện hành.")
    return parts[3]


def generate_blob_client_token(
    *,
    read_write_token: str,
    pathname: str,
    maximum_size_in_bytes: int = MAX_IMAGE_BYTES,
    ttl_seconds: int = UPLOAD_TOKEN_TTL_SECONDS,
) -> str:
    """Create a restricted Vercel Blob browser-upload token.

    This mirrors the current official @vercel/blob client-token algorithm:
    JSON payload -> base64 -> HMAC-SHA256 hex -> signed base64 envelope.
    """
    store_id = parse_store_id_from_read_write_token(read_write_token)
    valid_until_ms = int((time.time() + ttl_seconds) * 1000)
    token_payload = {
        "pathname": pathname,
        "maximumSizeInBytes": maximum_size_in_bytes,
        "allowedContentTypes": ["image/jpeg"],
        "validUntil": valid_until_ms,
        "addRandomSuffix": False,
        "allowOverwrite": False,
    }
    compact_json = json.dumps(
        token_payload,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    encoded_payload = base64.b64encode(compact_json).decode("ascii")
    secured_key = hmac.new(
        read_write_token.encode("utf-8"),
        encoded_payload.encode("ascii"),
        hashlib.sha256,
    ).hexdigest()
    envelope = base64.b64encode(
        f"{secured_key}.{encoded_payload}".encode("utf-8")
    ).decode("ascii")
    return f"vercel_blob_client_{store_id}_{envelope}"


def _base64url_decode_text(value: str) -> str:
    padded = value + "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")


def _base64url_no_padding(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def create_private_download_url(
    *,
    pathname: str,
    delegation_token: str,
    client_signing_token: str,
    filename: str,
    valid_until_ms: int,
    ttl_seconds: int = DOWNLOAD_URL_TTL_SECONDS,
) -> str:
    """Create a short-lived private Blob GET URL from issued signed-token material."""
    payload_segment = delegation_token.split(".", 1)[0]
    try:
        delegation = json.loads(_base64url_decode_text(payload_segment))
        store_id = str(delegation["storeId"]).lower()
        delegated_path = str(delegation["pathname"])
        operations = delegation["operations"]
        delegation_expiry = int(delegation["validUntil"])
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError("Vercel Blob trả về delegation token không hợp lệ.") from exc

    if store_id.startswith("store_"):
        store_id = store_id.removeprefix("store_")
    if delegated_path not in {pathname, "*"} or "get" not in operations:
        raise RuntimeError("Delegation token không cho phép tải file yêu cầu.")

    now_ms = int(time.time() * 1000)
    requested_expiry = min(now_ms + ttl_seconds * 1000, valid_until_ms, delegation_expiry)
    if requested_expiry <= now_ms:
        raise RuntimeError("Signed download token đã hết hạn.")

    params: dict[str, str] = {}
    if requested_expiry < delegation_expiry:
        params["vercel-blob-valid-until"] = str(requested_expiry)

    canonical_lines = ["operation=get", f"pathname={pathname}"]
    canonical_lines.extend(f"{key}={value}" for key, value in params.items() if value)
    canonical = "\n".join(sorted(canonical_lines, key=lambda item: item.encode("utf-8")))
    signature = _base64url_no_padding(
        hmac.new(
            client_signing_token.encode("utf-8"),
            canonical.encode("utf-8"),
            hashlib.sha256,
        ).digest()
    )

    query = {
        **params,
        "vercel-blob-delegation": delegation_token,
        "vercel-blob-signature": signature,
        "download": "1",
        "filename": sanitize_pdf_filename(filename),
    }
    encoded_path = quote(pathname, safe="/")
    return (
        f"https://{store_id}.private.blob.vercel-storage.com/{encoded_path}"
        f"?{urlencode(query)}"
    )
