"""FastAPI entrypoint for Vercel and local Uvicorn development."""

from __future__ import annotations

import asyncio
import logging
import tempfile
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from vercel.blob import BlobError, BlobNotFoundError

from src.blob_service import (
    delete_blobs,
    download_private_blob,
    get_blob_metadata,
    issue_private_download_url,
    upload_private_pdf,
)
from src.config import (
    ALLOWED_CONTENT_TYPES,
    ALLOWED_EXTENSIONS,
    APP_NAME,
    DOWNLOAD_URL_TTL_SECONDS,
    MAX_IMAGE_BYTES,
    MAX_IMAGES,
    MAX_TOTAL_BYTES,
    UPLOAD_TOKEN_TTL_SECONDS,
    settings,
)
from src.converter import LocalImage, convert_images_to_pdf
from src.exceptions import (
    AppError,
    BadRequestError,
    InternalProcessingError,
    PayloadTooLargeError,
    UnsupportedMediaError,
)
from src.models import (
    CleanupRequest,
    CleanupResponse,
    ConvertRequest,
    ConvertResponse,
    ErrorResponse,
    HealthResponse,
    UploadTokenRequest,
    UploadTokenResponse,
)
from src.security import (
    build_output_pathname,
    build_upload_pathname,
    generate_blob_client_token,
    validate_scoped_pathname,
)

logger = logging.getLogger("jpg-to-pdf")
logging.basicConfig(level=logging.INFO)

BASE_DIR = Path(__file__).resolve().parent
PUBLIC_DIR = BASE_DIR / "public"

app = FastAPI(
    title=APP_NAME,
    version="1.0.0",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


@app.middleware("http")
async def add_security_headers(request: Request, call_next: Any):
    """Add browser security headers without enabling cross-origin API access."""
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' https://esm.sh; "
        "style-src 'self'; "
        "img-src 'self' blob: data:; "
        "connect-src 'self' https://vercel.com https://*.blob.vercel-storage.com; "
        "object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
    )
    return response


def error_payload(error_code: str, message: str) -> dict[str, object]:
    return ErrorResponse(error_code=error_code, message=message).model_dump()


@app.exception_handler(AppError)
async def handle_app_error(_: Request, exc: AppError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content=error_payload(exc.error_code, exc.message),
    )


@app.exception_handler(RequestValidationError)
async def handle_validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
    """Return a stable error shape instead of exposing Pydantic internals."""
    errors = exc.errors()
    locations = {str(part) for error in errors for part in error.get("loc", ())}
    messages = " ".join(str(error.get("msg", "")) for error in errors)

    if "size" in locations or ("images" in locations and "max_length" in messages):
        status_code, code = 413, "LIMIT_EXCEEDED"
        message = "File hoặc danh sách ảnh vượt quá giới hạn cho phép."
    elif "content_type" in locations:
        status_code, code = 415, "UNSUPPORTED_IMAGE"
        message = "Chỉ chấp nhận ảnh JPG/JPEG."
    else:
        status_code, code = 422, "VALIDATION_ERROR"
        message = "Dữ liệu hoặc cài đặt PDF không hợp lệ."

    return JSONResponse(
        status_code=status_code,
        content=error_payload(code, message),
    )


@app.exception_handler(Exception)
async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled error on %s", request.url.path)
    return JSONResponse(
        status_code=500,
        content=error_payload(
            "INTERNAL_ERROR",
            "Đã xảy ra lỗi nội bộ. Vui lòng thử lại sau.",
        ),
    )


@app.get("/api/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    return HealthResponse()


@app.post(
    "/api/upload-token",
    response_model=UploadTokenResponse,
    responses={400: {"model": ErrorResponse}, 413: {"model": ErrorResponse}, 415: {"model": ErrorResponse}},
)
async def create_upload_token(payload: UploadTokenRequest) -> UploadTokenResponse:
    """Return a short-lived token scoped to one server-generated JPEG pathname."""
    suffix = Path(payload.original_name).suffix.lower()
    if suffix not in ALLOWED_EXTENSIONS:
        raise UnsupportedMediaError(
            "UNSUPPORTED_IMAGE",
            f"File {payload.original_name} không có định dạng JPG/JPEG.",
        )
    if payload.size > MAX_IMAGE_BYTES:
        raise PayloadTooLargeError(
            "IMAGE_TOO_LARGE",
            f"Ảnh {payload.original_name} vượt quá 10 MB.",
        )

    pathname = build_upload_pathname(payload.session_id)
    token = settings.require_read_write_token()
    client_token = generate_blob_client_token(
        read_write_token=token,
        pathname=pathname,
    )
    return UploadTokenResponse(
        pathname=pathname,
        client_token=client_token,
        expires_in=UPLOAD_TOKEN_TTL_SECONDS,
    )


@app.post(
    "/api/convert",
    response_model=ConvertResponse,
    responses={
        400: {"model": ErrorResponse},
        413: {"model": ErrorResponse},
        415: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
        500: {"model": ErrorResponse},
    },
)
async def convert(payload: ConvertRequest) -> ConvertResponse:
    """Download private inputs, create a PDF in /tmp, upload it, and sign a GET URL."""
    if len(payload.images) > MAX_IMAGES:
        raise PayloadTooLargeError(
            "TOO_MANY_IMAGES",
            f"Chỉ được chuyển đổi tối đa {MAX_IMAGES} ảnh.",
        )

    ordered = sorted(payload.images, key=lambda item: item.order)
    input_pathnames = [
        validate_scoped_pathname(
            item.pathname,
            payload.session_id,
            allowed_roots=("uploads",),
        )
        for item in ordered
    ]
    output_pathname: str | None = None
    output_uploaded = False
    response_ready = False

    try:
        metadata_items = []
        total_size = 0
        for item, pathname in zip(ordered, input_pathnames, strict=True):
            try:
                metadata = await get_blob_metadata(pathname)
            except BlobNotFoundError as exc:
                raise BadRequestError(
                    "UPLOAD_NOT_FOUND",
                    f"Không tìm thấy ảnh {item.original_name}. Hãy tải ảnh lại.",
                ) from exc

            if metadata.content_type not in ALLOWED_CONTENT_TYPES:
                raise UnsupportedMediaError(
                    "UNSUPPORTED_IMAGE",
                    f"Ảnh {item.original_name} không có MIME type JPEG hợp lệ.",
                )
            if metadata.size > MAX_IMAGE_BYTES:
                raise PayloadTooLargeError(
                    "IMAGE_TOO_LARGE",
                    f"Ảnh {item.original_name} vượt quá 10 MB.",
                )
            total_size += metadata.size
            if total_size > MAX_TOTAL_BYTES:
                raise PayloadTooLargeError(
                    "TOTAL_TOO_LARGE",
                    "Tổng dung lượng ảnh vượt quá 80 MB.",
                )
            metadata_items.append(metadata)

        with tempfile.TemporaryDirectory(prefix="jpg-to-pdf-", dir="/tmp") as temp_dir:
            workdir = Path(temp_dir)
            local_images: list[LocalImage] = []
            for index, (item, pathname) in enumerate(
                zip(ordered, input_pathnames, strict=True),
                start=1,
            ):
                destination = workdir / f"input-{index:03d}.jpg"
                await download_private_blob(pathname, destination)
                if destination.stat().st_size != metadata_items[index - 1].size:
                    raise BadRequestError(
                        "INCOMPLETE_UPLOAD",
                        f"Ảnh {item.original_name} tải xuống không đầy đủ.",
                    )
                local_images.append(LocalImage(metadata=item, path=destination))

            conversion = await asyncio.to_thread(
                convert_images_to_pdf,
                local_images,
                payload,
                workdir,
            )

            output_pathname = build_output_pathname(payload.session_id)
            uploaded = await upload_private_pdf(conversion.pdf_path, output_pathname)
            output_pathname = uploaded.pathname
            output_uploaded = True
            download_url = await issue_private_download_url(
                pathname=output_pathname,
                filename=payload.output_filename,
            )

            response_ready = True
            return ConvertResponse(
                filename=payload.output_filename,
                download_url=download_url,
                output_pathname=output_pathname,
                page_count=conversion.page_count,
                file_size=conversion.file_size,
                download_expires_in=DOWNLOAD_URL_TTL_SECONDS,
            )

    except AppError:
        raise
    except BlobError as exc:
        logger.warning("Vercel Blob operation failed: %s", type(exc).__name__)
        raise InternalProcessingError(
            "Không thể truy cập bộ nhớ tạm. Vui lòng kiểm tra Vercel Blob và thử lại."
        ) from exc
    except (OSError, RuntimeError, ValueError) as exc:
        logger.warning("PDF conversion failed: %s", type(exc).__name__)
        raise InternalProcessingError() from exc
    finally:
        cleanup_paths = list(input_pathnames)
        if output_uploaded and output_pathname and not response_ready:
            cleanup_paths.append(output_pathname)
        try:
            await delete_blobs(cleanup_paths)
        except Exception as cleanup_error:  # noqa: BLE001 - cleanup must not mask the main result
            logger.warning("Blob cleanup failed for %d object(s): %s", len(cleanup_paths), type(cleanup_error).__name__)


@app.post(
    "/api/cleanup",
    response_model=CleanupResponse,
    responses={400: {"model": ErrorResponse}, 500: {"model": ErrorResponse}},
)
async def cleanup(payload: CleanupRequest) -> CleanupResponse:
    """Delete uploaded inputs or generated outputs scoped to the current session."""
    validated = [
        validate_scoped_pathname(
            pathname,
            payload.session_id,
            allowed_roots=("uploads", "outputs"),
        )
        for pathname in payload.pathnames
    ]
    try:
        await delete_blobs(validated)
    except BlobNotFoundError:
        # Cleanup is idempotent: an already-deleted object is considered successful.
        pass
    except BlobError as exc:
        logger.warning("Cleanup endpoint failed: %s", type(exc).__name__)
        raise InternalProcessingError("Không thể xóa file tạm lúc này.") from exc
    return CleanupResponse(deleted_count=len(validated))


@app.get("/", include_in_schema=False)
async def index() -> FileResponse:
    return FileResponse(
        PUBLIC_DIR / "index.html",
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/styles.css", include_in_schema=False)
async def styles() -> FileResponse:
    """Serve static assets when running directly with Uvicorn.

    On Vercel, files in ``public/`` are served by the CDN before this route.
    """
    return FileResponse(PUBLIC_DIR / "styles.css", media_type="text/css; charset=utf-8")


@app.get("/app.js", include_in_schema=False)
async def javascript() -> FileResponse:
    return FileResponse(PUBLIC_DIR / "app.js", media_type="text/javascript; charset=utf-8")


@app.get("/favicon.svg", include_in_schema=False)
async def favicon() -> FileResponse:
    return FileResponse(PUBLIC_DIR / "favicon.svg", media_type="image/svg+xml")
