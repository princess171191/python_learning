# JPG to PDF Converter — Toàn bộ source code

Tài liệu này chứa toàn bộ nội dung từng file trong project, không rút gọn bằng dấu `...`.

## File: `app.py`

```python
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
```

## File: `requirements.txt`

```text
fastapi>=0.116,<1.0
uvicorn>=0.35,<1.0
Pillow>=11.3,<13.0
img2pdf>=0.6.1,<1.0
python-multipart>=0.0.20,<1.0
httpx>=0.28.1,<1.0
pydantic>=2.11,<3.0
vercel>=0.8.1,<1.0
```

## File: `vercel.json`

```json
{
  "$schema": "https://openapi.vercel.sh/vercel.json",
  "functions": {
    "app.py": {
      "maxDuration": 60
    }
  },
  "headers": [
    {
      "source": "/styles.css",
      "headers": [
        {
          "key": "Cache-Control",
          "value": "public, max-age=3600, must-revalidate"
        }
      ]
    },
    {
      "source": "/app.js",
      "headers": [
        {
          "key": "Cache-Control",
          "value": "public, max-age=3600, must-revalidate"
        }
      ]
    },
    {
      "source": "/favicon.svg",
      "headers": [
        {
          "key": "Cache-Control",
          "value": "public, max-age=86400, must-revalidate"
        }
      ]
    }
  ]
}
```

## File: `pyproject.toml`

```toml
[build-system]
requires = ["setuptools>=75"]
build-backend = "setuptools.build_meta"

[project]
name = "jpg-to-pdf-vercel"
version = "1.0.0"
description = "FastAPI JPG to PDF converter for Vercel and Vercel Blob"
readme = "README.md"
requires-python = ">=3.12,<3.13"
dependencies = [
  "fastapi>=0.116,<1.0",
  "uvicorn>=0.35,<1.0",
  "Pillow>=11.3,<13.0",
  "img2pdf>=0.6.1,<1.0",
  "python-multipart>=0.0.20,<1.0",
  "httpx>=0.28.1,<1.0",
  "pydantic>=2.11,<3.0",
  "vercel>=0.8.1,<1.0",
]

[project.optional-dependencies]
dev = [
  "pytest>=8.4,<10.0",
  "pypdf>=5.8,<7.0",
]

[tool.pytest.ini_options]
testpaths = ["tests"]
addopts = "-q"

[tool.setuptools.packages.find]
include = ["src*"]
```

## File: `.python-version`

```text
3.12
```

## File: `.env.example`

```text
# Để trống trong GitHub. Vercel sẽ cấp giá trị thật khi Blob Store được kết nối.
BLOB_READ_WRITE_TOKEN=
BLOB_STORE_ID=
```

## File: `.gitignore`

```text
.venv/
__pycache__/
*.py[cod]
.pytest_cache/
.coverage
htmlcov/
.env
.env.*
!.env.example
.vercel/
.DS_Store
Thumbs.db
*.log
/tmp/
```

## File: `README.md`

```markdown
# JPG to PDF Converter

Ứng dụng web chuyển tối đa 20 ảnh JPG/JPEG thành một file PDF, hỗ trợ sắp xếp, xoay ảnh, A4/Letter/tự động, lề, contain/cover, chất lượng và màu nền.

Backend dùng FastAPI trên Vercel Python Functions. Ảnh không đi qua request body của FastAPI: trình duyệt nhận client token giới hạn rồi upload trực tiếp lên **Private Vercel Blob**. FastAPI chỉ nhận pathname và metadata, tải ảnh về `/tmp`, tạo PDF, upload PDF riêng tư, rồi cấp URL tải xuống ký ngắn hạn. Các file trong `public/` được Vercel phục vụ như static assets qua CDN; những route static tương ứng trong `app.py` chỉ để chạy thuận tiện bằng Uvicorn local.

## 1. Kiến trúc

```text
Browser
  ├─ POST /api/upload-token ──> FastAPI tạo pathname ngẫu nhiên + client token 5 phút
  ├─ PUT ảnh trực tiếp ───────> Private Vercel Blob
  ├─ POST /api/convert ───────> FastAPI nhận pathname + cài đặt
  │                              ├─ HEAD kiểm tra MIME/dung lượng
  │                              ├─ stream Blob -> /tmp
  │                              ├─ Pillow: verify, EXIF, xoay, RGB, contain/cover
  │                              ├─ img2pdf: ghép đúng thứ tự
  │                              ├─ upload PDF -> Private Blob
  │                              └─ tạo signed GET URL 10 phút
  ├─ GET signed URL ──────────> tải PDF trực tiếp từ Private Blob
  └─ POST /api/cleanup ───────> xóa PDF sau khi tải thành công
```

### Vì sao có phần signed URL dùng `httpx`?

Package Python `vercel` hiện cung cấp các thao tác Blob công khai như `head_async`, `download_file_async`, `upload_file_async` và `delete_async`. Phần signed-token/presign mới hiện được công khai trong SDK JavaScript, chưa có helper tương ứng trong public API Python. Vì vậy source gọi đúng Blob control endpoint `/signed-token` bằng `httpx`, sau đó áp dụng đúng HMAC contract của Vercel để tạo URL GET ngắn hạn. Không có method SDK giả.

### Dữ liệu tạm

- Ảnh đầu vào: Private Blob, pathname ngẫu nhiên theo session; xóa trong `finally` sau mọi lần gọi `/api/convert`, kể cả thất bại.
- File xử lý local: chỉ nằm trong `/tmp` qua `TemporaryDirectory`; tự xóa khi request kết thúc.
- PDF đầu ra: Private Blob; xóa sau khi trình duyệt tải thành công hoặc khi người dùng tạo phiên mới.
- Khi tab đóng trước khi chuyển đổi, frontend dùng `sendBeacon` để cleanup best-effort.

## 2. Cây thư mục

```text
jpg-to-pdf-vercel/
├── app.py
├── requirements.txt
├── vercel.json
├── pyproject.toml
├── .python-version
├── .env.example
├── .gitignore
├── README.md
├── public/
│   ├── index.html
│   ├── styles.css
│   ├── app.js
│   └── favicon.svg
├── src/
│   ├── __init__.py
│   ├── config.py
│   ├── models.py
│   ├── converter.py
│   ├── image_utils.py
│   ├── blob_service.py
│   ├── security.py
│   └── exceptions.py
└── tests/
    ├── conftest.py
    ├── test_converter.py
    └── test_validation.py
```

## 3. Yêu cầu môi trường

- Python 3.12.
- Node.js chỉ cần để cài Vercel CLI; frontend không có npm build. Với Private Blob, dùng Vercel CLI 50.20.0 trở lên.
- Một Vercel project đã kết nối Vercel Blob.
- Trình duyệt hiện đại hỗ trợ ES modules, Fetch, Blob và AbortController.

Frontend import bản cố định `@vercel/blob@2.4.0` qua ESM CDN để upload trực tiếp mà không cần npm build. Đây là SDK lưu trữ, không phải framework UI. CSP chỉ cho phép script từ same-origin và `https://esm.sh`.

## 4. Chạy local

### Windows PowerShell

```powershell
cd jpg-to-pdf-vercel
py -3.12 -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
npm install -g vercel
vercel login
vercel link
vercel env pull .env.local
vercel dev
```

Mở `http://localhost:3000`.

Nếu PowerShell chặn activate:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.venv\Scripts\Activate.ps1
```

### Windows Command Prompt

```bat
cd jpg-to-pdf-vercel
py -3.12 -m venv .venv
.venv\Scripts\activate.bat
python -m pip install --upgrade pip
pip install -r requirements.txt
npm install -g vercel
vercel login
vercel link
vercel env pull .env.local
vercel dev
```

### macOS/Linux

```bash
cd jpg-to-pdf-vercel
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
npm install -g vercel
vercel login
vercel link
vercel env pull .env.local
vercel dev
```

### Chạy bằng Uvicorn

Uvicorn cũng phục vụ frontend và API từ cùng origin. Khi deploy, Vercel ưu tiên các file `public/index.html`, `public/styles.css`, `public/app.js` và `public/favicon.svg` ở lớp static CDN; khi chạy Uvicorn, `app.py` phục vụ các URL tương ứng:

```bash
uvicorn app:app --reload
```

Mở `http://127.0.0.1:8000`.

Uvicorn vẫn cần biến `BLOB_READ_WRITE_TOKEN`; hãy đặt biến môi trường hoặc nạp giá trị từ `.env.local` bằng terminal/IDE. Source không tự đọc file `.env` để tránh thêm dependency không cần thiết.

Kiểm tra health:

```bash
curl http://127.0.0.1:8000/api/health
```

Kết quả:

```json
{"status":"ok"}
```

## 5. Tạo và kết nối Vercel Blob

1. Đăng nhập Vercel và mở project.
2. Vào **Storage**.
3. Chọn **Create Database/Store** rồi chọn **Blob**.
4. Tạo store mới.
5. Chọn **Private** nếu giao diện cho phép chọn access lúc tạo store.
6. Kết nối store với đúng project và đúng environment: Development, Preview, Production.
7. Kiểm tra project có các biến được Vercel cấp, đặc biệt:
   - `BLOB_READ_WRITE_TOKEN`
   - `BLOB_STORE_ID` nếu Vercel cung cấp cho cấu hình OIDC/store-scoped.
8. Không copy token vào source, README, screenshot hoặc GitHub.
9. Redeploy sau khi kết nối hoặc thay đổi environment variables.

### OIDC và token hiện hành

Private Blob hiện hỗ trợ OIDC trên Vercel Functions. Tuy nhiên, public API của package Python `vercel` 0.8.x đang dùng tham số `token` cho các Blob operation, còn cơ chế client-token HMAC phía browser cần read/write secret. Vì source này bắt buộc dùng Python SDK và client token giới hạn, cấu hình triển khai dùng `BLOB_READ_WRITE_TOKEN` (hoặc token tương thích do Vercel cấp cho store).

Không đặt `VERCEL_OIDC_TOKEN` vào GitHub hoặc tự tạo giá trị giả. Nếu project của bạn chỉ có OIDC mà không có `BLOB_READ_WRITE_TOKEN`, hãy tạo/kết nối credential read-write cho store trong Vercel Dashboard trước khi deploy source này. Read/write token chỉ tồn tại trong environment của Function và không được trả về trình duyệt; frontend chỉ nhận token con giới hạn một pathname, JPEG, 10 MB và 5 phút.

Local:

```bash
vercel env pull .env.local
```

Không commit `.env.local`; `.gitignore` đã chặn toàn bộ `.env*` ngoại trừ `.env.example` trống.

## 6. Deploy bằng GitHub và Vercel

### Tạo repository GitHub

1. Vào GitHub, chọn **New repository**.
2. Đặt tên, ví dụ `jpg-to-pdf-vercel`.
3. Không thêm README hoặc `.gitignore` mới nếu thư mục này đã có sẵn.
4. Trong terminal tại thư mục project:

```bash
git init
git add .
git commit -m "Initial JPG to PDF converter"
git branch -M main
git remote add origin https://github.com/YOUR_ACCOUNT/jpg-to-pdf-vercel.git
git push -u origin main
```

### Import vào Vercel

1. Đăng nhập Vercel.
2. Chọn **Add New → Project**.
3. Import repository GitHub vừa tạo.
4. Để Vercel tự nhận diện Python/FastAPI. Nếu cần chọn preset, chọn **Other**; không chọn React, Next.js hoặc framework frontend.
5. Root Directory phải là thư mục chứa `app.py`.
6. Không thêm Build Command frontend.
7. Python version lấy từ `.python-version` và `requires-python`: 3.12.
8. Tạo/kết nối Blob Store như mục trên.
9. Xác nhận `BLOB_READ_WRITE_TOKEN` có trong Production và Preview/Development cần dùng.
10. Chọn **Deploy**.

Source không dùng cấu hình `builds`/`routes` cũ. FastAPI được Python runtime nhận diện tự động; `vercel.json` chỉ đặt `maxDuration` và cache header cho các file static. Không đặt `memory` trong `vercel.json`; khi cần thay đổi bộ nhớ Function, chỉnh trong Vercel Dashboard theo plan/runtime hiện tại.

### Kiểm tra sau deploy

Mở:

```text
https://YOUR-PROJECT.vercel.app/api/health
```

Phải nhận:

```json
{"status":"ok"}
```

Sau đó thử:

1. Chọn một ảnh JPG nhỏ.
2. Quan sát trạng thái upload.
3. Tạo PDF.
4. Tải PDF.
5. Xác nhận thông báo: `File tạm đã được xóa khỏi máy chủ.`

### Xem Function Logs

- Vercel Dashboard → project → **Logs** hoặc **Functions**.
- Lọc route `/api/upload-token`, `/api/convert`, `/api/cleanup`.
- Source chỉ log loại lỗi và số object cleanup, không log nội dung ảnh, token hoặc biến môi trường.

### Redeploy sau khi sửa code

```bash
git add .
git commit -m "Fix PDF converter"
git push
```

Vercel tự tạo deployment mới từ branch đã kết nối. Có thể vào tab **Deployments** và chọn **Redeploy** nếu cần chạy lại cùng commit.

## 7. Chạy kiểm thử

Cài dependency dev:

```bash
pip install -e ".[dev]"
pytest
```

Hoặc:

```bash
pip install -r requirements.txt
pip install pytest pypdf
pytest -q
```

Test bao phủ:

- Một và nhiều JPG.
- A4 dọc/ngang, Letter, trang tự động khác kích thước.
- EXIF orientation.
- Ảnh dọc/ngang, CMYK.
- Lề 0 và 10 mm.
- Contain và cover.
- Xoay 90/180/270 độ.
- File giả JPG, JPEG hỏng.
- Pixel limit.
- Quá 20 ảnh, danh sách rỗng.
- Tên PDF nguy hiểm.
- Path traversal, URL ngoài, pathname khác session.

Kiểm tra syntax thủ công:

```bash
python -m compileall app.py src tests
node --check public/app.js
```

## 8. API

### `GET /api/health`

```json
{"status":"ok"}
```

### `POST /api/upload-token`

Request:

```json
{
  "session_id": "f42c6d7d15d6482ea8ae4aa1a377da70",
  "original_name": "photo.jpg",
  "size": 1024000,
  "content_type": "image/jpeg"
}
```

Response chứa pathname ngẫu nhiên và client token 5 phút. Token không thể ghi sang pathname khác, không overwrite, chỉ `image/jpeg`, tối đa 10 MB.

### `POST /api/convert`

```json
{
  "session_id": "f42c6d7d15d6482ea8ae4aa1a377da70",
  "output_filename": "converted-images.pdf",
  "page_size": "a4",
  "orientation": "auto",
  "margin_mm": 10,
  "fit_mode": "contain",
  "quality": 82,
  "background": "white",
  "images": [
    {
      "pathname": "uploads/f42c6d7d15d6482ea8ae4aa1a377da70/2b7f7ac6c3b84a929b9527df7867871b.jpg",
      "original_name": "photo.jpg",
      "rotation": 0,
      "order": 1
    }
  ]
}
```

Backend không nhận URL Internet. Pathname phải đúng dạng `uploads/{session_id}/{uuid}.jpg`.

### `POST /api/cleanup`

```json
{
  "session_id": "f42c6d7d15d6482ea8ae4aa1a377da70",
  "pathnames": [
    "outputs/f42c6d7d15d6482ea8ae4aa1a377da70/45f5dc6e95fc4c8b8be7654c4c924829.pdf"
  ]
}
```

Endpoint cũng nhận input pathname cùng session để xóa ảnh khi người dùng bỏ ảnh khỏi danh sách trước khi convert.

## 9. Các lỗi thường gặp

### `BLOB_READ_WRITE_TOKEN chưa được cấu hình`

Nguyên nhân: Blob Store chưa kết nối project/environment hoặc deployment cũ chưa nhận biến mới.

Cách sửa:

1. Storage → Blob Store → Connect Project.
2. Kiểm tra Production/Preview/Development.
3. Redeploy.
4. Local: chạy `vercel env pull .env.local` và nạp biến vào terminal/IDE.

### `/api/health` trả 404

- Kiểm tra Root Directory có `app.py`.
- Không chọn preset frontend sai.
- Kiểm tra Vercel build log có nhận Python runtime.
- Không dùng cấu hình `builds`/`routes` cũ ghi đè zero-config routing.

### Giao diện hiện nhưng upload không chạy

- Mở DevTools → Console và Network.
- Kiểm tra CSP hoặc mạng công ty có chặn `https://esm.sh`.
- Kiểm tra `/api/upload-token` có trả 200.
- Kiểm tra Blob Store là store đúng project.
- Không truyền `addRandomSuffix`, `allowOverwrite` hoặc `cacheControlMaxAge` vào `client/put()`; source đã đặt các ràng buộc này trong client token phía server theo contract SDK.
- Nếu môi trường cần self-host dependency, tải đúng ESM build của `@vercel/blob@2.4.0` vào `public` và đổi import đầu file `public/app.js`; không đổi API usage.

### `403` hoặc `Access denied` từ Blob

- Token thuộc store khác.
- Store chưa được cấp cho environment hiện tại.
- Preview deployment không có environment variable.
- Token đã bị rotate nhưng deployment chưa redeploy.

### `Không thể tạo URL tải xuống riêng tư`

- Blob API hoặc package contract đã thay đổi sau bản source này.
- Kiểm tra Function Logs và cập nhật `vercel` cùng `@vercel/blob` đồng bộ.
- Không chuyển output sang public chỉ để “sửa nhanh” nếu PDF có dữ liệu cá nhân.

### `413` dù ảnh dưới 10 MB

Có thể:

- Tổng ảnh vượt 80 MB.
- Ảnh vượt 40 megapixel dù file nén nhỏ.
- Danh sách vượt 20 ảnh.

### Function timeout

- Giảm số ảnh hoặc độ phân giải.
- Dùng chất lượng 65/82.
- Tăng `maxDuration` nếu plan Vercel cho phép.
- Không tăng `PDF_RENDER_DPI` tùy tiện; giá trị hiện tại là 150 DPI để cân bằng chất lượng, RAM và thời gian.

### PDF bị cắt ảnh

Chọn **Vừa trong trang**. Chế độ **Phủ đầy trang** chủ động crop từ tâm để lấp đầy vùng nội dung.

### PDF lớn

- Chọn chất lượng 65 hoặc 82.
- Dùng A4/Letter thay vì trang tự động cho ảnh có độ phân giải rất lớn.
- Không thêm ảnh trùng.

## 10. Bảo mật đã áp dụng

- Same-origin API; không mở CORS.
- CSP, `nosniff`, chống iframe và hạn chế permissions.
- Client token giới hạn pathname, MIME, kích thước, TTL và không overwrite.
- UUID cho Blob pathname; không dùng tên gốc làm key.
- Pydantic `extra="forbid"`.
- MIME từ Blob metadata và magic/format bằng Pillow.
- `Image.verify()`, load lại ảnh và kiểm tra 40 MP.
- `ImageOps.exif_transpose()` trước user rotation.
- Chặn URL ngoài, slash bất thường, `..`, backslash và pathname khác session.
- Sanitize tên PDF ở frontend và backend.
- Không render tên file bằng `innerHTML`; dùng `textContent`/DOM node.
- Không log ảnh, token hoặc environment variables.
- File local chỉ trong `/tmp` và `TemporaryDirectory`.
- Input Blob được xóa trong `finally`.
```

## File: `public/index.html`

```html
<!doctype html>
<html lang="vi">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="description" content="Chuyển nhiều ảnh JPG thành một file PDF ngay trên trình duyệt.">
  <meta name="theme-color" content="#2563eb">
  <title>JPG to PDF Converter</title>
  <link rel="icon" href="/favicon.svg" type="image/svg+xml">
  <link rel="stylesheet" href="/styles.css">
  <script type="module" src="/app.js"></script>
</head>
<body>
  <a class="skip-link" href="#main-content">Bỏ qua đến nội dung chính</a>

  <header class="site-header">
    <div class="header-inner">
      <div class="brand-icon" aria-hidden="true">
        <svg viewBox="0 0 24 24" role="img">
          <path d="M6 2.75h7.4L18.25 7.6V20A1.25 1.25 0 0 1 17 21.25H6A1.25 1.25 0 0 1 4.75 20V4A1.25 1.25 0 0 1 6 2.75Z" fill="none" stroke="currentColor" stroke-width="1.7"/>
          <path d="M13 3v5h5M8 12h6M8 15.5h6" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/>
        </svg>
      </div>
      <div>
        <h1>JPG to PDF</h1>
        <p>Chuyển nhiều ảnh JPG thành một file PDF</p>
      </div>
    </div>
  </header>

  <main id="main-content" class="app-shell">
    <div class="layout-grid">
      <section class="workspace-column" aria-labelledby="images-heading">
        <div class="panel upload-panel">
          <div
            id="drop-zone"
            class="drop-zone"
            role="button"
            tabindex="0"
            aria-label="Kéo ảnh JPG vào đây hoặc nhấn để chọn ảnh"
          >
            <div class="upload-icon" aria-hidden="true">
              <svg viewBox="0 0 24 24">
                <path d="M12 15V4m0 0L8 8m4-4 4 4M5 14.5v3.25A2.25 2.25 0 0 0 7.25 20h9.5A2.25 2.25 0 0 0 19 17.75V14.5" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>
              </svg>
            </div>
            <h2>Kéo ảnh JPG vào đây</h2>
            <p>Hoặc chọn ảnh từ thiết bị</p>
            <button id="choose-files-button" class="button button-primary" type="button">Chọn ảnh</button>
            <p class="limit-text">Tối đa 20 ảnh · 10 MB/ảnh · Tổng 80 MB · 40 megapixel/ảnh</p>
          </div>
          <input id="file-input" class="visually-hidden" type="file" accept=".jpg,.jpeg,image/jpeg" multiple>
        </div>

        <div id="image-panel" class="panel image-panel is-hidden">
          <div class="panel-heading row-between">
            <div>
              <h2 id="images-heading">Danh sách ảnh</h2>
              <p id="image-summary" class="muted">0 ảnh</p>
            </div>
            <div class="heading-actions">
              <button id="add-more-button" class="button button-secondary" type="button">Thêm ảnh</button>
              <button id="clear-all-button" class="button button-danger-ghost" type="button">Xóa tất cả</button>
            </div>
          </div>
          <p class="sort-hint">Kéo thả để sắp xếp trên máy tính, hoặc dùng nút lên/xuống trên thiết bị cảm ứng.</p>
          <ol id="image-list" class="image-list" aria-label="Danh sách ảnh theo thứ tự trang PDF"></ol>
        </div>

        <section id="progress-card" class="panel progress-card is-hidden" aria-labelledby="progress-title">
          <div class="panel-heading">
            <h2 id="progress-title">Đang xử lý</h2>
            <p id="progress-message" class="muted" aria-live="polite">Đang chuẩn bị...</p>
          </div>
          <ol id="progress-steps" class="progress-steps">
            <li data-step="verify"><span>1</span><strong>Đang kiểm tra ảnh</strong></li>
            <li data-step="upload"><span>2</span><strong>Đang upload ảnh</strong></li>
            <li data-step="convert"><span>3</span><strong>Đang tạo PDF</strong></li>
            <li data-step="download"><span>4</span><strong>Đang chuẩn bị tải xuống</strong></li>
            <li data-step="done"><span>5</span><strong>Hoàn tất</strong></li>
          </ol>
          <button id="cancel-button" class="button button-secondary" type="button">Hủy xử lý</button>
        </section>

        <section id="success-card" class="panel success-card is-hidden" aria-labelledby="success-title">
          <div class="success-icon" aria-hidden="true">
            <svg viewBox="0 0 24 24">
              <path d="m6.5 12.5 3.4 3.4 7.6-8" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/>
            </svg>
          </div>
          <div>
            <h2 id="success-title">PDF đã sẵn sàng</h2>
            <p id="success-filename" class="success-filename"></p>
            <p id="success-meta" class="muted"></p>
            <p id="cleanup-message" class="cleanup-message" aria-live="polite"></p>
          </div>
          <div class="success-actions">
            <button id="download-button" class="button button-primary button-large" type="button">Tải PDF</button>
            <button id="new-pdf-button" class="button button-secondary button-large" type="button">Tạo PDF mới</button>
          </div>
        </section>
      </section>

      <aside class="settings-column" aria-labelledby="settings-heading">
        <div class="panel settings-panel">
          <div class="panel-heading">
            <h2 id="settings-heading">Cài đặt PDF</h2>
            <p class="muted">Tùy chỉnh cách ảnh xuất hiện trong PDF.</p>
          </div>

          <form id="settings-form" novalidate>
            <div class="form-group">
              <label for="output-filename">Tên file</label>
              <input id="output-filename" name="output_filename" type="text" value="converted-images.pdf" maxlength="120" autocomplete="off">
              <p class="field-help">Đuôi .pdf sẽ được tự động thêm.</p>
            </div>

            <fieldset class="form-group">
              <legend>Kích thước trang</legend>
              <div class="segmented-control segmented-three">
                <label><input type="radio" name="page_size" value="auto"><span>Tự động</span></label>
                <label><input type="radio" name="page_size" value="a4" checked><span>A4</span></label>
                <label><input type="radio" name="page_size" value="letter"><span>Letter</span></label>
              </div>
            </fieldset>

            <fieldset class="form-group">
              <legend>Hướng trang</legend>
              <div class="segmented-control segmented-three">
                <label><input type="radio" name="orientation" value="auto" checked><span>Tự động</span></label>
                <label><input type="radio" name="orientation" value="portrait"><span>Dọc</span></label>
                <label><input type="radio" name="orientation" value="landscape"><span>Ngang</span></label>
              </div>
            </fieldset>

            <div class="form-group">
              <label for="margin-mm">Lề trang</label>
              <select id="margin-mm" name="margin_mm">
                <option value="0">Không có lề</option>
                <option value="5">5 mm</option>
                <option value="10" selected>10 mm</option>
                <option value="20">20 mm</option>
              </select>
            </div>

            <fieldset class="form-group">
              <legend>Cách đặt ảnh</legend>
              <div class="stacked-options">
                <label class="option-card">
                  <input type="radio" name="fit_mode" value="contain" checked>
                  <span><strong>Vừa trong trang</strong><small>Giữ toàn bộ ảnh, không cắt.</small></span>
                </label>
                <label class="option-card">
                  <input type="radio" name="fit_mode" value="cover">
                  <span><strong>Phủ đầy trang</strong><small>Có thể cắt một phần ảnh từ tâm.</small></span>
                </label>
              </div>
            </fieldset>

            <div class="form-group">
              <label for="quality">Chất lượng</label>
              <select id="quality" name="quality">
                <option value="65">Nhỏ · 65</option>
                <option value="82" selected>Cân bằng · 82</option>
                <option value="92">Cao · 92</option>
              </select>
              <p class="field-help">Chất lượng cao sẽ làm PDF có dung lượng lớn hơn.</p>
            </div>

            <fieldset class="form-group">
              <legend>Màu nền</legend>
              <div class="color-options">
                <label><input type="radio" name="background" value="white" checked><span class="color-dot white"></span>Trắng</label>
                <label><input type="radio" name="background" value="black"><span class="color-dot black"></span>Đen</label>
                <label><input type="radio" name="background" value="light-gray"><span class="color-dot gray"></span>Xám nhạt</label>
              </div>
            </fieldset>

            <button id="create-pdf-button" class="button button-primary button-large create-button" type="submit" disabled>
              Tạo PDF
            </button>
            <p id="form-error" class="form-error" role="alert"></p>
          </form>
        </div>
      </aside>
    </div>
  </main>

  <div id="mobile-action" class="mobile-action is-hidden">
    <button id="mobile-create-button" class="button button-primary button-large" type="button">Tạo PDF</button>
  </div>

  <div id="toast" class="toast" role="status" aria-live="polite" aria-atomic="true"></div>
  <div id="global-live" class="visually-hidden" aria-live="assertive" aria-atomic="true"></div>
</body>
</html>
```

## File: `public/styles.css`

```css
:root {
  color-scheme: light;
  --bg: #f2f6fb;
  --surface: #ffffff;
  --surface-soft: #f8fafc;
  --text: #172033;
  --muted: #667085;
  --border: #dbe4ef;
  --border-strong: #c7d3e3;
  --primary: #2563eb;
  --primary-dark: #1d4ed8;
  --primary-soft: #eaf1ff;
  --danger: #c93636;
  --danger-soft: #fff1f1;
  --success: #14804a;
  --success-soft: #eaf8f0;
  --warning: #9a6700;
  --shadow: 0 12px 30px rgba(31, 55, 85, 0.08);
  --radius: 16px;
  --radius-small: 12px;
  font-family: Inter, ui-sans-serif, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Arial, sans-serif;
}

* {
  box-sizing: border-box;
}

html {
  min-width: 320px;
  background: var(--bg);
}

body {
  min-height: 100vh;
  margin: 0;
  background: var(--bg);
  color: var(--text);
  font-size: 16px;
  line-height: 1.5;
  -webkit-font-smoothing: antialiased;
}

button,
input,
select {
  font: inherit;
}

button,
[role="button"] {
  -webkit-tap-highlight-color: transparent;
}

button:focus-visible,
input:focus-visible,
select:focus-visible,
[role="button"]:focus-visible {
  outline: 3px solid rgba(37, 99, 235, 0.28);
  outline-offset: 2px;
}

.skip-link {
  position: fixed;
  top: 8px;
  left: 8px;
  z-index: 999;
  transform: translateY(-150%);
  border-radius: 8px;
  background: var(--text);
  color: #fff;
  padding: 10px 14px;
  text-decoration: none;
}

.skip-link:focus {
  transform: translateY(0);
}

.site-header {
  border-bottom: 1px solid rgba(199, 211, 227, 0.8);
  background: rgba(255, 255, 255, 0.92);
}

.header-inner {
  display: flex;
  align-items: center;
  gap: 14px;
  width: min(1220px, calc(100% - 32px));
  margin: 0 auto;
  padding: 19px 0;
}

.brand-icon {
  display: grid;
  place-items: center;
  width: 48px;
  height: 48px;
  flex: 0 0 48px;
  border-radius: 14px;
  background: var(--primary);
  color: white;
  box-shadow: 0 8px 18px rgba(37, 99, 235, 0.22);
}

.brand-icon svg {
  width: 27px;
  height: 27px;
}

.site-header h1,
.panel h2 {
  margin: 0;
}

.site-header h1 {
  font-size: clamp(1.25rem, 2vw, 1.55rem);
  line-height: 1.2;
}

.site-header p {
  margin: 3px 0 0;
  color: var(--muted);
  font-size: 0.94rem;
}

.app-shell {
  width: min(1220px, calc(100% - 32px));
  margin: 0 auto;
  padding: 28px 0 46px;
}

.layout-grid {
  display: grid;
  grid-template-columns: minmax(0, 1.55fr) minmax(320px, 0.75fr);
  gap: 24px;
  align-items: start;
}

.workspace-column,
.settings-column {
  min-width: 0;
}

.workspace-column {
  display: grid;
  gap: 20px;
}

.settings-column {
  position: sticky;
  top: 20px;
}

.panel {
  border: 1px solid rgba(219, 228, 239, 0.95);
  border-radius: var(--radius);
  background: var(--surface);
  box-shadow: var(--shadow);
}

.panel-heading {
  padding: 22px 22px 0;
}

.panel-heading h2 {
  font-size: 1.13rem;
}

.muted,
.field-help,
.sort-hint,
.limit-text {
  color: var(--muted);
}

.panel-heading .muted,
.field-help,
.sort-hint {
  margin: 5px 0 0;
  font-size: 0.88rem;
}

.row-between {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
}

.heading-actions,
.success-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 9px;
}

.upload-panel {
  padding: 14px;
}

.drop-zone {
  display: flex;
  min-height: 285px;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  border: 2px dashed #b9c9dc;
  border-radius: 14px;
  background: linear-gradient(180deg, #fbfdff 0%, #f7faff 100%);
  padding: 30px 22px;
  text-align: center;
  transition: border-color 160ms ease, background 160ms ease, transform 160ms ease;
  cursor: pointer;
}

.drop-zone.is-dragover {
  border-color: var(--primary);
  background: var(--primary-soft);
  transform: translateY(-1px);
}

.drop-zone h2 {
  margin: 13px 0 4px;
  font-size: 1.22rem;
}

.drop-zone > p {
  margin: 0 0 17px;
  color: var(--muted);
}

.upload-icon {
  display: grid;
  place-items: center;
  width: 62px;
  height: 62px;
  border-radius: 18px;
  background: var(--primary-soft);
  color: var(--primary);
}

.upload-icon svg {
  width: 32px;
  height: 32px;
}

.drop-zone .limit-text {
  margin: 17px 0 0;
  font-size: 0.82rem;
}

.button {
  display: inline-flex;
  min-height: 44px;
  align-items: center;
  justify-content: center;
  gap: 8px;
  border: 1px solid transparent;
  border-radius: 11px;
  padding: 9px 15px;
  font-weight: 700;
  line-height: 1.2;
  text-decoration: none;
  cursor: pointer;
  transition: background 150ms ease, border-color 150ms ease, transform 120ms ease, opacity 150ms ease;
}

.button:active:not(:disabled) {
  transform: translateY(1px);
}

.button:disabled {
  cursor: not-allowed;
  opacity: 0.48;
}

.button-primary {
  border-color: var(--primary);
  background: var(--primary);
  color: #fff;
}

.button-primary:hover:not(:disabled) {
  border-color: var(--primary-dark);
  background: var(--primary-dark);
}

.button-secondary {
  border-color: var(--border-strong);
  background: #fff;
  color: var(--text);
}

.button-secondary:hover:not(:disabled) {
  background: var(--surface-soft);
}

.button-danger-ghost {
  border-color: transparent;
  background: transparent;
  color: var(--danger);
}

.button-danger-ghost:hover:not(:disabled) {
  background: var(--danger-soft);
}

.button-large {
  min-height: 50px;
  padding: 12px 19px;
}

.image-panel {
  overflow: hidden;
}

.sort-hint {
  padding: 0 22px 14px;
}

.image-list {
  display: grid;
  gap: 10px;
  margin: 0;
  padding: 0 16px 18px;
  list-style: none;
}

.image-item {
  display: grid;
  grid-template-columns: 46px 84px minmax(0, 1fr) auto;
  gap: 13px;
  align-items: center;
  min-height: 108px;
  border: 1px solid var(--border);
  border-radius: var(--radius-small);
  background: #fff;
  padding: 11px;
  transition: border-color 150ms ease, box-shadow 150ms ease, opacity 150ms ease;
}

.image-item[draggable="true"] {
  cursor: grab;
}

.image-item.is-dragging {
  opacity: 0.48;
}

.image-item.is-drop-target {
  border-color: var(--primary);
  box-shadow: 0 0 0 3px rgba(37, 99, 235, 0.12);
}

.page-number {
  display: grid;
  place-items: center;
  width: 38px;
  height: 38px;
  border-radius: 12px;
  background: var(--primary-soft);
  color: var(--primary-dark);
  font-weight: 800;
}

.thumbnail-wrap {
  display: grid;
  width: 84px;
  height: 84px;
  place-items: center;
  overflow: hidden;
  border-radius: 10px;
  background: #edf2f7;
}

.thumbnail-wrap img {
  width: 100%;
  height: 100%;
  object-fit: contain;
  transition: transform 180ms ease;
}

.file-info {
  min-width: 0;
}

.file-name {
  overflow: hidden;
  margin: 0;
  font-weight: 750;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.file-meta,
.file-status {
  margin: 4px 0 0;
  color: var(--muted);
  font-size: 0.84rem;
}

.file-status.status-error,
.item-error {
  color: var(--danger);
}

.file-status.status-success {
  color: var(--success);
}

.item-error {
  margin: 5px 0 0;
  font-size: 0.82rem;
}

.upload-progress {
  width: min(280px, 100%);
  height: 6px;
  overflow: hidden;
  border-radius: 99px;
  background: #e8edf4;
  margin-top: 7px;
}

.upload-progress-bar {
  width: 0;
  height: 100%;
  border-radius: inherit;
  background: var(--primary);
  transition: width 100ms linear;
}

.item-actions {
  display: grid;
  grid-template-columns: repeat(3, 44px);
  gap: 6px;
}

.icon-button {
  display: grid;
  width: 44px;
  height: 44px;
  place-items: center;
  border: 1px solid var(--border);
  border-radius: 10px;
  background: #fff;
  color: #344054;
  cursor: pointer;
}

.icon-button:hover:not(:disabled) {
  border-color: #aebed1;
  background: var(--surface-soft);
}

.icon-button.danger {
  color: var(--danger);
}

.icon-button:disabled {
  cursor: not-allowed;
  opacity: 0.4;
}

.icon-button svg {
  width: 19px;
  height: 19px;
  pointer-events: none;
}

.settings-panel {
  overflow: hidden;
}

#settings-form {
  padding: 19px 22px 22px;
}

.form-group {
  min-width: 0;
  margin: 0 0 20px;
  padding: 0;
  border: 0;
}

.form-group > label,
.form-group legend {
  display: block;
  margin-bottom: 8px;
  color: #2d3748;
  font-size: 0.92rem;
  font-weight: 750;
}

input[type="text"],
select {
  width: 100%;
  min-height: 46px;
  border: 1px solid var(--border-strong);
  border-radius: 10px;
  background: #fff;
  color: var(--text);
  padding: 10px 12px;
}

input[type="text"]:focus,
select:focus {
  border-color: var(--primary);
}

.segmented-control {
  display: grid;
  overflow: hidden;
  border: 1px solid var(--border-strong);
  border-radius: 10px;
  background: #fff;
}

.segmented-three {
  grid-template-columns: repeat(3, minmax(0, 1fr));
}

.segmented-control label {
  position: relative;
  min-width: 0;
}

.segmented-control label + label {
  border-left: 1px solid var(--border-strong);
}

.segmented-control input {
  position: absolute;
  opacity: 0;
  pointer-events: none;
}

.segmented-control span {
  display: grid;
  min-height: 45px;
  place-items: center;
  padding: 8px 6px;
  color: var(--muted);
  font-size: 0.86rem;
  font-weight: 700;
  text-align: center;
  cursor: pointer;
}

.segmented-control input:checked + span {
  background: var(--primary-soft);
  color: var(--primary-dark);
}

.segmented-control input:focus-visible + span {
  box-shadow: inset 0 0 0 3px rgba(37, 99, 235, 0.26);
}

.stacked-options {
  display: grid;
  gap: 8px;
}

.option-card {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  border: 1px solid var(--border);
  border-radius: 11px;
  padding: 11px 12px;
  cursor: pointer;
}

.option-card:has(input:checked) {
  border-color: var(--primary);
  background: var(--primary-soft);
}

.option-card input {
  width: 18px;
  height: 18px;
  margin: 3px 0 0;
  accent-color: var(--primary);
}

.option-card span {
  display: grid;
}

.option-card strong {
  font-size: 0.9rem;
}

.option-card small {
  margin-top: 2px;
  color: var(--muted);
  font-size: 0.8rem;
}

.color-options {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 7px;
}

.color-options label {
  display: flex;
  min-height: 44px;
  align-items: center;
  justify-content: center;
  gap: 6px;
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 8px;
  font-size: 0.82rem;
  cursor: pointer;
}

.color-options label:has(input:checked) {
  border-color: var(--primary);
  background: var(--primary-soft);
  color: var(--primary-dark);
  font-weight: 700;
}

.color-options input {
  position: absolute;
  opacity: 0;
}

.color-dot {
  width: 17px;
  height: 17px;
  border: 1px solid #bac4d1;
  border-radius: 50%;
}

.color-dot.white { background: #fff; }
.color-dot.black { background: #111827; border-color: #111827; }
.color-dot.gray { background: #eef1f5; }

.create-button {
  width: 100%;
}

.form-error {
  min-height: 22px;
  margin: 10px 0 0;
  color: var(--danger);
  font-size: 0.86rem;
}

.progress-card {
  padding-bottom: 22px;
}

.progress-steps {
  display: grid;
  gap: 11px;
  margin: 20px 22px;
  padding: 0;
  list-style: none;
}

.progress-steps li {
  display: flex;
  align-items: center;
  gap: 11px;
  color: #98a2b3;
}

.progress-steps span {
  display: grid;
  width: 30px;
  height: 30px;
  flex: 0 0 30px;
  place-items: center;
  border: 1px solid var(--border-strong);
  border-radius: 50%;
  background: #fff;
  font-size: 0.8rem;
}

.progress-steps strong {
  font-size: 0.92rem;
}

.progress-steps li.is-active {
  color: var(--primary-dark);
}

.progress-steps li.is-active span {
  border-color: var(--primary);
  background: var(--primary);
  color: #fff;
  box-shadow: 0 0 0 5px rgba(37, 99, 235, 0.1);
}

.progress-steps li.is-complete {
  color: var(--success);
}

.progress-steps li.is-complete span {
  border-color: var(--success);
  background: var(--success-soft);
}

#cancel-button {
  margin-left: 22px;
}

.success-card {
  display: grid;
  grid-template-columns: 58px minmax(0, 1fr) auto;
  gap: 16px;
  align-items: center;
  padding: 22px;
  border-color: #b9e4cb;
}

.success-icon {
  display: grid;
  width: 56px;
  height: 56px;
  place-items: center;
  border-radius: 50%;
  background: var(--success-soft);
  color: var(--success);
}

.success-icon svg {
  width: 31px;
  height: 31px;
}

.success-card h2 {
  font-size: 1.18rem;
}

.success-filename {
  overflow-wrap: anywhere;
  margin: 5px 0 0;
  font-weight: 750;
}

.success-card .muted {
  margin: 3px 0 0;
  font-size: 0.88rem;
}

.cleanup-message {
  min-height: 20px;
  margin: 5px 0 0;
  color: var(--success);
  font-size: 0.84rem;
}

.mobile-action {
  display: none;
}

.toast {
  position: fixed;
  right: 20px;
  bottom: 20px;
  z-index: 1000;
  max-width: min(390px, calc(100vw - 32px));
  transform: translateY(20px);
  border-radius: 11px;
  background: #172033;
  color: #fff;
  padding: 12px 15px;
  box-shadow: 0 13px 35px rgba(20, 32, 51, 0.25);
  opacity: 0;
  pointer-events: none;
  transition: opacity 160ms ease, transform 160ms ease;
}

.toast.is-visible {
  transform: translateY(0);
  opacity: 1;
}

.is-hidden {
  display: none !important;
}

.visually-hidden {
  position: absolute !important;
  width: 1px !important;
  height: 1px !important;
  overflow: hidden !important;
  clip: rect(0 0 0 0) !important;
  clip-path: inset(50%) !important;
  white-space: nowrap !important;
}

@media (max-width: 960px) {
  .layout-grid {
    grid-template-columns: 1fr;
  }

  .settings-column {
    position: static;
  }

  .settings-panel {
    margin-bottom: 78px;
  }

  .mobile-action {
    position: fixed;
    right: 0;
    bottom: 0;
    left: 0;
    z-index: 100;
    display: block;
    border-top: 1px solid var(--border);
    background: rgba(255, 255, 255, 0.96);
    padding: 10px 16px max(10px, env(safe-area-inset-bottom));
    box-shadow: 0 -8px 24px rgba(31, 55, 85, 0.08);
  }

  .mobile-action .button {
    width: 100%;
  }
}

@media (max-width: 700px) {
  .header-inner,
  .app-shell {
    width: min(100% - 22px, 1220px);
  }

  .header-inner {
    padding: 14px 0;
  }

  .brand-icon {
    width: 44px;
    height: 44px;
    flex-basis: 44px;
  }

  .app-shell {
    padding-top: 16px;
  }

  .layout-grid,
  .workspace-column {
    gap: 14px;
  }

  .panel {
    border-radius: 14px;
  }

  .upload-panel {
    padding: 9px;
  }

  .drop-zone {
    min-height: 250px;
    padding: 26px 14px;
  }

  .row-between {
    flex-direction: column;
  }

  .heading-actions {
    width: 100%;
  }

  .heading-actions .button {
    flex: 1;
  }

  .image-item {
    grid-template-columns: 40px 72px minmax(0, 1fr);
    min-height: 0;
  }

  .thumbnail-wrap {
    width: 72px;
    height: 72px;
  }

  .item-actions {
    grid-column: 1 / -1;
    grid-template-columns: repeat(6, minmax(44px, 1fr));
    border-top: 1px solid var(--border);
    padding-top: 9px;
  }

  .icon-button {
    width: 100%;
  }

  .success-card {
    grid-template-columns: 50px minmax(0, 1fr);
  }

  .success-icon {
    width: 48px;
    height: 48px;
  }

  .success-actions {
    grid-column: 1 / -1;
  }

  .success-actions .button {
    flex: 1;
  }
}

@media (max-width: 440px) {
  .site-header p {
    font-size: 0.82rem;
  }

  .panel-heading,
  #settings-form {
    padding-right: 16px;
    padding-left: 16px;
  }

  .sort-hint {
    padding-right: 16px;
    padding-left: 16px;
  }

  .image-list {
    padding-right: 10px;
    padding-left: 10px;
  }

  .image-item {
    grid-template-columns: 36px 62px minmax(0, 1fr);
    gap: 9px;
    padding: 9px;
  }

  .thumbnail-wrap {
    width: 62px;
    height: 62px;
  }

  .page-number {
    width: 34px;
    height: 34px;
  }

  .file-name {
    font-size: 0.9rem;
  }

  .file-meta,
  .file-status {
    font-size: 0.76rem;
  }

  .item-actions {
    grid-template-columns: repeat(3, 1fr);
  }

  .segmented-control span {
    font-size: 0.78rem;
  }

  .color-options {
    grid-template-columns: 1fr;
  }

  .color-options label {
    justify-content: flex-start;
    padding-left: 15px;
  }
}

@media (prefers-reduced-motion: reduce) {
  *,
  *::before,
  *::after {
    scroll-behavior: auto !important;
    transition-duration: 0.01ms !important;
    animation-duration: 0.01ms !important;
    animation-iteration-count: 1 !important;
  }
}
```

## File: `public/app.js`

```javascript
import { put } from "https://esm.sh/@vercel/blob@2.4.0";

const LIMITS = Object.freeze({
  maxImages: 20,
  maxImageBytes: 10 * 1024 * 1024,
  maxTotalBytes: 80 * 1024 * 1024,
  maxPixels: 40_000_000,
});

const state = {
  sessionId: createSessionId(),
  items: [],
  processing: false,
  draggedId: null,
  operationController: null,
  result: null,
  toastTimer: null,
};

const elements = {
  dropZone: document.querySelector("#drop-zone"),
  chooseFilesButton: document.querySelector("#choose-files-button"),
  fileInput: document.querySelector("#file-input"),
  imagePanel: document.querySelector("#image-panel"),
  imageList: document.querySelector("#image-list"),
  imageSummary: document.querySelector("#image-summary"),
  addMoreButton: document.querySelector("#add-more-button"),
  clearAllButton: document.querySelector("#clear-all-button"),
  settingsForm: document.querySelector("#settings-form"),
  createButton: document.querySelector("#create-pdf-button"),
  mobileAction: document.querySelector("#mobile-action"),
  mobileCreateButton: document.querySelector("#mobile-create-button"),
  formError: document.querySelector("#form-error"),
  progressCard: document.querySelector("#progress-card"),
  progressMessage: document.querySelector("#progress-message"),
  progressSteps: [...document.querySelectorAll("#progress-steps li")],
  cancelButton: document.querySelector("#cancel-button"),
  successCard: document.querySelector("#success-card"),
  successFilename: document.querySelector("#success-filename"),
  successMeta: document.querySelector("#success-meta"),
  cleanupMessage: document.querySelector("#cleanup-message"),
  downloadButton: document.querySelector("#download-button"),
  newPdfButton: document.querySelector("#new-pdf-button"),
  outputFilename: document.querySelector("#output-filename"),
  toast: document.querySelector("#toast"),
  globalLive: document.querySelector("#global-live"),
};

class ApiError extends Error {
  constructor(message, code = "REQUEST_FAILED", status = 0) {
    super(message);
    this.name = "ApiError";
    this.code = code;
    this.status = status;
  }
}

function createSessionId() {
  if (globalThis.crypto?.randomUUID) {
    return globalThis.crypto.randomUUID().replaceAll("-", "");
  }
  const bytes = new Uint8Array(24);
  globalThis.crypto.getRandomValues(bytes);
  return [...bytes].map((value) => value.toString(16).padStart(2, "0")).join("");
}

function createItemId() {
  return globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

function formatBytes(bytes) {
  if (!Number.isFinite(bytes) || bytes < 0) return "0 B";
  const units = ["B", "KB", "MB", "GB"];
  let value = bytes;
  let unitIndex = 0;
  while (value >= 1024 && unitIndex < units.length - 1) {
    value /= 1024;
    unitIndex += 1;
  }
  const digits = unitIndex === 0 ? 0 : value >= 10 ? 1 : 2;
  return `${value.toFixed(digits)} ${units[unitIndex]}`;
}

function announce(message) {
  elements.globalLive.textContent = "";
  window.setTimeout(() => {
    elements.globalLive.textContent = message;
  }, 20);
}

function showToast(message) {
  window.clearTimeout(state.toastTimer);
  elements.toast.textContent = message;
  elements.toast.classList.add("is-visible");
  state.toastTimer = window.setTimeout(() => {
    elements.toast.classList.remove("is-visible");
  }, 3200);
}

function currentTotalBytes() {
  return state.items.reduce((sum, item) => sum + item.file.size, 0);
}

function isJpegFilename(name) {
  return /\.(jpe?g)$/i.test(name);
}

async function hasJpegMagic(file) {
  const bytes = new Uint8Array(await file.slice(0, 3).arrayBuffer());
  return bytes.length === 3 && bytes[0] === 0xff && bytes[1] === 0xd8 && bytes[2] === 0xff;
}

function loadImageDimensions(objectUrl) {
  return new Promise((resolve, reject) => {
    const image = new Image();
    image.decoding = "async";
    image.onload = () => {
      const width = image.naturalWidth;
      const height = image.naturalHeight;
      if (!width || !height) {
        reject(new Error("Không thể đọc kích thước ảnh."));
        return;
      }
      resolve({ width, height });
    };
    image.onerror = () => reject(new Error("Ảnh bị hỏng hoặc không thể hiển thị."));
    image.src = objectUrl;
  });
}

function fileFingerprint(file) {
  return `${file.name}\u0000${file.size}\u0000${file.lastModified}`;
}

async function addFiles(fileList) {
  if (state.processing) return;
  elements.formError.textContent = "";

  const incoming = [...fileList];
  const existingFingerprints = new Set(state.items.map((item) => item.fingerprint));
  let remainingBytes = LIMITS.maxTotalBytes - currentTotalBytes();
  let addedCount = 0;
  const errors = [];

  for (const file of incoming) {
    if (state.items.length >= LIMITS.maxImages) {
      errors.push(`Chỉ được chọn tối đa ${LIMITS.maxImages} ảnh.`);
      break;
    }

    const fingerprint = fileFingerprint(file);
    if (existingFingerprints.has(fingerprint)) {
      errors.push(`${file.name}: ảnh này đã có trong danh sách.`);
      continue;
    }
    if (!isJpegFilename(file.name)) {
      errors.push(`${file.name}: chỉ chấp nhận đuôi .jpg hoặc .jpeg.`);
      continue;
    }
    if (file.size <= 0) {
      errors.push(`${file.name}: file trống.`);
      continue;
    }
    if (file.size > LIMITS.maxImageBytes) {
      errors.push(`${file.name}: vượt quá 10 MB.`);
      continue;
    }
    if (file.size > remainingBytes) {
      errors.push(`${file.name}: tổng dung lượng sẽ vượt quá 80 MB.`);
      continue;
    }

    let magicOk = false;
    try {
      magicOk = await hasJpegMagic(file);
    } catch {
      magicOk = false;
    }
    if (!magicOk) {
      errors.push(`${file.name}: nội dung file không phải JPEG hợp lệ.`);
      continue;
    }

    const objectUrl = URL.createObjectURL(file);
    try {
      const { width, height } = await loadImageDimensions(objectUrl);
      if (width * height > LIMITS.maxPixels) {
        errors.push(`${file.name}: vượt quá 40 megapixel.`);
        URL.revokeObjectURL(objectUrl);
        continue;
      }
      state.items.push({
        id: createItemId(),
        fingerprint,
        file,
        objectUrl,
        width,
        height,
        rotation: 0,
        pathname: null,
        status: "ready",
        progress: 0,
        error: "",
      });
      existingFingerprints.add(fingerprint);
      remainingBytes -= file.size;
      addedCount += 1;
    } catch (error) {
      URL.revokeObjectURL(objectUrl);
      errors.push(`${file.name}: ${error.message}`);
    }
  }

  elements.fileInput.value = "";
  render();

  if (addedCount) {
    const message = `Đã thêm ${addedCount} ảnh.`;
    showToast(message);
    announce(message);
  }
  if (errors.length) {
    const uniqueErrors = [...new Set(errors)];
    elements.formError.textContent = uniqueErrors.join(" ");
    announce(uniqueErrors.join(" "));
  }
}

function createIconButton(label, symbol, onClick, { danger = false, disabled = false } = {}) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = `icon-button${danger ? " danger" : ""}`;
  button.setAttribute("aria-label", label);
  button.title = label;
  button.textContent = symbol;
  button.disabled = disabled;
  button.addEventListener("click", onClick);
  return button;
}

function statusLabel(item) {
  switch (item.status) {
    case "checking": return "Đang kiểm tra";
    case "uploading": return `Đang upload ${Math.round(item.progress)}%`;
    case "uploaded": return "Đã upload";
    case "processed": return "Đã đưa vào PDF";
    case "retry": return "Cần upload lại khi thử tiếp";
    case "error": return "Có lỗi";
    default: return "Sẵn sàng";
  }
}

function renderImageList() {
  elements.imageList.replaceChildren();

  state.items.forEach((item, index) => {
    const li = document.createElement("li");
    li.className = "image-item";
    li.dataset.itemId = item.id;
    li.draggable = !state.processing;

    li.addEventListener("dragstart", (event) => {
      if (state.processing) {
        event.preventDefault();
        return;
      }
      state.draggedId = item.id;
      li.classList.add("is-dragging");
      event.dataTransfer.effectAllowed = "move";
      event.dataTransfer.setData("text/plain", item.id);
    });
    li.addEventListener("dragend", () => {
      state.draggedId = null;
      document.querySelectorAll(".image-item").forEach((node) => {
        node.classList.remove("is-dragging", "is-drop-target");
      });
    });
    li.addEventListener("dragover", (event) => {
      if (!state.draggedId || state.draggedId === item.id) return;
      event.preventDefault();
      event.dataTransfer.dropEffect = "move";
      li.classList.add("is-drop-target");
    });
    li.addEventListener("dragleave", () => li.classList.remove("is-drop-target"));
    li.addEventListener("drop", (event) => {
      event.preventDefault();
      li.classList.remove("is-drop-target");
      const draggedId = event.dataTransfer.getData("text/plain") || state.draggedId;
      moveItemTo(draggedId, item.id);
    });

    const pageNumber = document.createElement("div");
    pageNumber.className = "page-number";
    pageNumber.textContent = String(index + 1);
    pageNumber.setAttribute("aria-label", `Trang ${index + 1}`);

    const thumbnailWrap = document.createElement("div");
    thumbnailWrap.className = "thumbnail-wrap";
    const image = document.createElement("img");
    image.src = item.objectUrl;
    image.alt = `Ảnh xem trước của ${item.file.name}`;
    image.style.transform = `rotate(${item.rotation}deg)`;
    thumbnailWrap.append(image);

    const info = document.createElement("div");
    info.className = "file-info";
    const name = document.createElement("p");
    name.className = "file-name";
    name.textContent = item.file.name;
    name.title = item.file.name;
    const meta = document.createElement("p");
    meta.className = "file-meta";
    meta.textContent = `${formatBytes(item.file.size)} · ${item.width} × ${item.height}px · Xoay ${item.rotation}°`;
    const status = document.createElement("p");
    status.className = "file-status";
    if (item.status === "error") status.classList.add("status-error");
    if (["uploaded", "processed"].includes(item.status)) status.classList.add("status-success");
    status.textContent = statusLabel(item);
    info.append(name, meta, status);

    if (["uploading", "uploaded"].includes(item.status)) {
      const progress = document.createElement("div");
      progress.className = "upload-progress";
      progress.setAttribute("role", "progressbar");
      progress.setAttribute("aria-label", `Tiến trình upload ${item.file.name}`);
      progress.setAttribute("aria-valuemin", "0");
      progress.setAttribute("aria-valuemax", "100");
      progress.setAttribute("aria-valuenow", String(Math.round(item.progress)));
      const progressBar = document.createElement("div");
      progressBar.className = "upload-progress-bar";
      progressBar.style.width = `${Math.max(0, Math.min(100, item.progress))}%`;
      progress.append(progressBar);
      info.append(progress);
    }

    if (item.error) {
      const itemError = document.createElement("p");
      itemError.className = "item-error";
      itemError.textContent = item.error;
      info.append(itemError);
    }

    const actions = document.createElement("div");
    actions.className = "item-actions";
    const controlsDisabled = state.processing;
    actions.append(
      createIconButton("Đưa ảnh lên một trang", "↑", () => moveItem(index, index - 1), {
        disabled: controlsDisabled || index === 0,
      }),
      createIconButton("Đưa ảnh xuống một trang", "↓", () => moveItem(index, index + 1), {
        disabled: controlsDisabled || index === state.items.length - 1,
      }),
      createIconButton("Xoay trái 90 độ", "↶", () => rotateItem(item.id, -90), {
        disabled: controlsDisabled,
      }),
      createIconButton("Xoay phải 90 độ", "↷", () => rotateItem(item.id, 90), {
        disabled: controlsDisabled,
      }),
      createIconButton("Xóa ảnh", "×", () => removeItem(item.id), {
        danger: true,
        disabled: controlsDisabled,
      }),
    );

    li.append(pageNumber, thumbnailWrap, info, actions);
    elements.imageList.append(li);
  });
}

function render() {
  const hasItems = state.items.length > 0;
  elements.imagePanel.classList.toggle("is-hidden", !hasItems);
  elements.imageSummary.textContent = `${state.items.length} ảnh · ${formatBytes(currentTotalBytes())}`;
  elements.createButton.disabled = !hasItems || state.processing;
  elements.mobileCreateButton.disabled = !hasItems || state.processing;
  elements.mobileAction.classList.toggle("is-hidden", !hasItems || Boolean(state.result));
  elements.addMoreButton.disabled = state.processing;
  elements.clearAllButton.disabled = state.processing;
  elements.chooseFilesButton.disabled = state.processing;
  renderImageList();
}

function moveItem(fromIndex, toIndex) {
  if (state.processing || toIndex < 0 || toIndex >= state.items.length || fromIndex === toIndex) return;
  const [item] = state.items.splice(fromIndex, 1);
  state.items.splice(toIndex, 0, item);
  render();
  announce(`${item.file.name} hiện ở trang ${toIndex + 1}.`);
}

function moveItemTo(draggedId, targetId) {
  if (state.processing || !draggedId || draggedId === targetId) return;
  const fromIndex = state.items.findIndex((item) => item.id === draggedId);
  const targetIndex = state.items.findIndex((item) => item.id === targetId);
  if (fromIndex < 0 || targetIndex < 0) return;
  const [item] = state.items.splice(fromIndex, 1);
  const adjustedTarget = fromIndex < targetIndex ? targetIndex - 1 : targetIndex;
  state.items.splice(adjustedTarget, 0, item);
  render();
  announce(`${item.file.name} hiện ở trang ${adjustedTarget + 1}.`);
}

function rotateItem(id, delta) {
  if (state.processing) return;
  const item = state.items.find((entry) => entry.id === id);
  if (!item) return;
  item.rotation = (item.rotation + delta + 360) % 360;
  render();
  announce(`${item.file.name} đã xoay ${item.rotation} độ.`);
}

async function removeItem(id) {
  if (state.processing) return;
  const index = state.items.findIndex((item) => item.id === id);
  if (index < 0) return;
  const [item] = state.items.splice(index, 1);
  URL.revokeObjectURL(item.objectUrl);
  if (item.pathname) {
    await cleanupPathnames([item.pathname], { silent: true });
  }
  render();
  announce(`Đã xóa ${item.file.name}.`);
}

async function clearAll() {
  if (!state.items.length || state.processing) return;
  const confirmed = window.confirm("Bạn có chắc muốn xóa toàn bộ ảnh khỏi danh sách?");
  if (!confirmed) return;
  const paths = state.items.map((item) => item.pathname).filter(Boolean);
  state.items.forEach((item) => URL.revokeObjectURL(item.objectUrl));
  state.items = [];
  await cleanupPathnames(paths, { silent: true });
  render();
  announce("Đã xóa toàn bộ ảnh.");
}

function selectedValue(name) {
  return elements.settingsForm.elements[name].value;
}

function sanitizePdfFilename(value) {
  const base = String(value || "converted-images.pdf")
    .normalize("NFKC")
    .replace(/[<>:"/\\|?*\u0000-\u001f\u007f]+/g, "_")
    .replace(/\.{2,}/g, ".")
    .replace(/^[\s._]+|[\s._]+$/g, "") || "converted-images";
  const withExtension = base.toLowerCase().endsWith(".pdf") ? base : `${base}.pdf`;
  const stem = withExtension.slice(0, -4).replace(/[\s._]+$/g, "") || "converted-images";
  return `${stem.slice(0, 116)}.pdf`;
}

function buildConvertPayload() {
  const outputFilename = sanitizePdfFilename(elements.outputFilename.value);
  elements.outputFilename.value = outputFilename;
  return {
    session_id: state.sessionId,
    output_filename: outputFilename,
    page_size: selectedValue("page_size"),
    orientation: selectedValue("orientation"),
    margin_mm: Number(selectedValue("margin_mm")),
    fit_mode: selectedValue("fit_mode"),
    quality: Number(selectedValue("quality")),
    background: selectedValue("background"),
    images: state.items.map((item, index) => ({
      pathname: item.pathname,
      original_name: item.file.name,
      rotation: item.rotation,
      order: index + 1,
    })),
  };
}

async function fetchJson(url, options = {}, timeoutMs = 30_000) {
  const controller = new AbortController();
  const timeoutId = window.setTimeout(() => controller.abort(new DOMException("Timeout", "AbortError")), timeoutMs);
  const externalSignal = options.signal;
  const onExternalAbort = () => controller.abort(externalSignal.reason);
  if (externalSignal) {
    if (externalSignal.aborted) controller.abort(externalSignal.reason);
    else externalSignal.addEventListener("abort", onExternalAbort, { once: true });
  }

  try {
    const response = await fetch(url, {
      ...options,
      signal: controller.signal,
      headers: {
        Accept: "application/json",
        ...(options.body ? { "Content-Type": "application/json" } : {}),
        ...(options.headers ?? {}),
      },
    });
    let data = null;
    try {
      data = await response.json();
    } catch {
      data = null;
    }
    if (!response.ok) {
      throw new ApiError(
        data?.message || `Yêu cầu thất bại với mã HTTP ${response.status}.`,
        data?.error_code || "REQUEST_FAILED",
        response.status,
      );
    }
    return data;
  } catch (error) {
    if (error?.name === "AbortError") {
      throw new ApiError("Yêu cầu đã bị hủy hoặc hết thời gian chờ.", "REQUEST_ABORTED", 0);
    }
    if (error instanceof ApiError) throw error;
    throw new ApiError("Không thể kết nối đến máy chủ. Hãy kiểm tra mạng và thử lại.", "NETWORK_ERROR", 0);
  } finally {
    window.clearTimeout(timeoutId);
    externalSignal?.removeEventListener("abort", onExternalAbort);
  }
}

async function requestUploadToken(item, signal) {
  return fetchJson(
    "/api/upload-token",
    {
      method: "POST",
      signal,
      body: JSON.stringify({
        session_id: state.sessionId,
        original_name: item.file.name,
        size: item.file.size,
        content_type: "image/jpeg",
      }),
    },
    20_000,
  );
}

async function uploadItem(item, signal) {
  if (item.pathname && item.status !== "uploaded") {
    await cleanupPathnames([item.pathname], { silent: true });
    item.pathname = null;
  }

  item.status = "checking";
  item.error = "";
  item.progress = 0;
  render();

  if (!(await hasJpegMagic(item.file))) {
    throw new ApiError(`${item.file.name} không phải JPEG hợp lệ.`, "INVALID_IMAGE", 415);
  }

  const tokenData = await requestUploadToken(item, signal);
  item.status = "uploading";
  item.pathname = tokenData.pathname;
  render();

  try {
    const uploaded = await put(tokenData.pathname, item.file, {
      access: "private",
      token: tokenData.client_token,
      contentType: "image/jpeg",
      multipart: item.file.size > 4 * 1024 * 1024,
      abortSignal: signal,
      onUploadProgress: ({ percentage }) => {
        item.progress = Number.isFinite(percentage) ? percentage : item.progress;
        item.status = "uploading";
        render();
      },
    });
    item.pathname = uploaded.pathname || tokenData.pathname;
    item.progress = 100;
    item.status = "uploaded";
    render();
  } catch (error) {
    item.status = "error";
    item.error = error?.message || "Không thể upload ảnh.";
    render();
    throw error;
  }
}

function setProgressStep(step, message) {
  const order = ["verify", "upload", "convert", "download", "done"];
  const activeIndex = order.indexOf(step);
  elements.progressSteps.forEach((node) => {
    const index = order.indexOf(node.dataset.step);
    node.classList.toggle("is-complete", index < activeIndex);
    node.classList.toggle("is-active", index === activeIndex);
  });
  elements.progressMessage.textContent = message;
  announce(message);
}

function setProcessing(processing) {
  state.processing = processing;
  elements.settingsForm.querySelectorAll("input, select, button").forEach((control) => {
    control.disabled = processing;
  });
  elements.cancelButton.disabled = !processing;
  render();
}

function resetUploadedStateForRetry() {
  state.items.forEach((item) => {
    item.pathname = null;
    item.progress = 0;
    item.status = "retry";
  });
}

async function createPdf() {
  if (state.processing || !state.items.length) return;

  elements.formError.textContent = "";
  elements.successCard.classList.add("is-hidden");
  elements.cleanupMessage.textContent = "";
  elements.progressCard.classList.remove("is-hidden");
  state.operationController = new AbortController();
  let convertStarted = false;

  setProcessing(true);
  try {
    setProgressStep("verify", "Đang kiểm tra định dạng, dung lượng và kích thước ảnh...");
    for (const item of state.items) {
      if (!(await hasJpegMagic(item.file))) {
        item.status = "error";
        item.error = "Nội dung file không phải JPEG hợp lệ.";
        throw new ApiError(`Ảnh ${item.file.name} không hợp lệ.`, "INVALID_IMAGE", 415);
      }
      if (item.width * item.height > LIMITS.maxPixels) {
        throw new ApiError(`Ảnh ${item.file.name} vượt quá 40 megapixel.`, "IMAGE_TOO_MANY_PIXELS", 413);
      }
    }

    setProgressStep("upload", "Đang upload ảnh trực tiếp lên Vercel Blob...");
    for (let index = 0; index < state.items.length; index += 1) {
      const item = state.items[index];
      if (!item.pathname || item.status !== "uploaded") {
        elements.progressMessage.textContent = `Đang upload ảnh ${index + 1}/${state.items.length}: ${item.file.name}`;
        await uploadItem(item, state.operationController.signal);
      }
    }

    setProgressStep("convert", "Đang tạo PDF theo thứ tự và cài đặt đã chọn...");
    convertStarted = true;
    const result = await fetchJson(
      "/api/convert",
      {
        method: "POST",
        signal: state.operationController.signal,
        body: JSON.stringify(buildConvertPayload()),
      },
      65_000,
    );

    state.items.forEach((item) => {
      item.pathname = null;
      item.status = "processed";
      item.progress = 100;
    });

    setProgressStep("download", "Đang chuẩn bị đường dẫn tải xuống riêng tư...");
    state.result = { ...result, cleaned: false, downloaded: false };
    elements.successFilename.textContent = result.filename;
    elements.successMeta.textContent = `${result.page_count} trang · ${formatBytes(result.file_size)}`;
    elements.downloadButton.disabled = false;
    elements.downloadButton.textContent = "Tải PDF";

    setProgressStep("done", "Hoàn tất. PDF đã sẵn sàng để tải xuống.");
    elements.progressCard.classList.add("is-hidden");
    elements.successCard.classList.remove("is-hidden");
    elements.successCard.scrollIntoView({ behavior: "smooth", block: "nearest" });
    showToast("PDF đã được tạo thành công.");
  } catch (error) {
    if (convertStarted) {
      resetUploadedStateForRetry();
    } else if (error?.code === "REQUEST_ABORTED") {
      const uploadedPaths = state.items.map((item) => item.pathname).filter(Boolean);
      await cleanupPathnames(uploadedPaths, { silent: true });
      resetUploadedStateForRetry();
    }

    const message = error instanceof ApiError
      ? error.message
      : error?.message || "Không thể tạo PDF. Vui lòng thử lại.";
    elements.formError.textContent = message;
    elements.progressCard.classList.add("is-hidden");
    announce(message);
    showToast(message);
  } finally {
    state.operationController = null;
    setProcessing(false);
  }
}

async function cleanupPathnames(pathnames, { silent = false } = {}) {
  const uniquePaths = [...new Set(pathnames.filter(Boolean))];
  if (!uniquePaths.length) return true;
  try {
    await fetchJson(
      "/api/cleanup",
      {
        method: "POST",
        body: JSON.stringify({ session_id: state.sessionId, pathnames: uniquePaths }),
      },
      20_000,
    );
    return true;
  } catch (error) {
    if (!silent) {
      showToast(error.message || "Không thể xóa file tạm.");
    }
    return false;
  }
}

async function downloadResult() {
  if (!state.result || state.result.cleaned || state.processing) return;
  elements.downloadButton.disabled = true;
  elements.downloadButton.textContent = "Đang tải...";
  elements.cleanupMessage.textContent = "";

  const controller = new AbortController();
  const timeoutId = window.setTimeout(() => controller.abort(), 120_000);
  try {
    const response = await fetch(state.result.download_url, {
      method: "GET",
      signal: controller.signal,
      cache: "no-store",
    });
    if (!response.ok) {
      throw new ApiError(`Không thể tải PDF (HTTP ${response.status}).`, "DOWNLOAD_FAILED", response.status);
    }
    const pdfBlob = await response.blob();
    if (!pdfBlob.size) {
      throw new ApiError("File PDF tải về bị trống.", "EMPTY_DOWNLOAD", 500);
    }

    const objectUrl = URL.createObjectURL(pdfBlob);
    const anchor = document.createElement("a");
    anchor.href = objectUrl;
    anchor.download = state.result.filename;
    anchor.rel = "noopener";
    document.body.append(anchor);
    anchor.click();
    anchor.remove();
    window.setTimeout(() => URL.revokeObjectURL(objectUrl), 30_000);

    state.result.downloaded = true;
    const cleaned = await cleanupPathnames([state.result.output_pathname], { silent: true });
    if (cleaned) {
      state.result.cleaned = true;
      elements.cleanupMessage.textContent = "File tạm đã được xóa khỏi máy chủ.";
      elements.downloadButton.textContent = "Đã tải PDF";
      elements.downloadButton.disabled = true;
    } else {
      elements.cleanupMessage.textContent = "PDF đã tải xong, nhưng chưa thể xóa file tạm. Bạn vẫn có thể dùng file vừa tải.";
      elements.downloadButton.textContent = "Tải lại PDF";
      elements.downloadButton.disabled = false;
    }
    announce("PDF đã được tải xuống.");
  } catch (error) {
    elements.cleanupMessage.textContent = error?.message || "Không thể tải PDF. Vui lòng thử lại.";
    elements.downloadButton.textContent = "Thử tải lại";
    elements.downloadButton.disabled = false;
  } finally {
    window.clearTimeout(timeoutId);
  }
}

async function resetApplication() {
  if (state.processing) return;
  if (state.result && !state.result.cleaned) {
    await cleanupPathnames([state.result.output_pathname], { silent: true });
  }
  const uploadedPaths = state.items.map((item) => item.pathname).filter(Boolean);
  await cleanupPathnames(uploadedPaths, { silent: true });
  state.items.forEach((item) => URL.revokeObjectURL(item.objectUrl));
  state.items = [];
  state.result = null;
  state.sessionId = createSessionId();
  elements.outputFilename.value = "converted-images.pdf";
  elements.formError.textContent = "";
  elements.cleanupMessage.textContent = "";
  elements.successCard.classList.add("is-hidden");
  elements.progressCard.classList.add("is-hidden");
  render();
  elements.dropZone.focus();
}

function openFilePicker() {
  if (!state.processing) elements.fileInput.click();
}

function bindEvents() {
  elements.chooseFilesButton.addEventListener("click", (event) => {
    event.stopPropagation();
    openFilePicker();
  });
  elements.addMoreButton.addEventListener("click", openFilePicker);
  elements.dropZone.addEventListener("click", (event) => {
    if (event.target === elements.chooseFilesButton) return;
    openFilePicker();
  });
  elements.dropZone.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      openFilePicker();
    }
  });
  elements.fileInput.addEventListener("change", () => addFiles(elements.fileInput.files));

  for (const eventName of ["dragenter", "dragover"]) {
    elements.dropZone.addEventListener(eventName, (event) => {
      event.preventDefault();
      if (!state.processing) elements.dropZone.classList.add("is-dragover");
    });
  }
  for (const eventName of ["dragleave", "drop"]) {
    elements.dropZone.addEventListener(eventName, (event) => {
      event.preventDefault();
      elements.dropZone.classList.remove("is-dragover");
    });
  }
  elements.dropZone.addEventListener("drop", (event) => {
    if (!state.processing) addFiles(event.dataTransfer.files);
  });

  elements.clearAllButton.addEventListener("click", clearAll);
  elements.settingsForm.addEventListener("submit", (event) => {
    event.preventDefault();
    createPdf();
  });
  elements.mobileCreateButton.addEventListener("click", createPdf);
  elements.cancelButton.addEventListener("click", () => {
    state.operationController?.abort(new DOMException("Canceled by user", "AbortError"));
  });
  elements.downloadButton.addEventListener("click", downloadResult);
  elements.newPdfButton.addEventListener("click", resetApplication);
  elements.outputFilename.addEventListener("blur", () => {
    elements.outputFilename.value = sanitizePdfFilename(elements.outputFilename.value);
  });

  window.addEventListener("pagehide", () => {
    const paths = state.items.map((item) => item.pathname).filter(Boolean);
    if (state.result && !state.result.cleaned) paths.push(state.result.output_pathname);
    if (!paths.length) return;
    const body = new Blob(
      [JSON.stringify({ session_id: state.sessionId, pathnames: [...new Set(paths)] })],
      { type: "application/json" },
    );
    navigator.sendBeacon?.("/api/cleanup", body);
  });
}

bindEvents();
render();
```

## File: `public/favicon.svg`

```xml
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
  <rect width="64" height="64" rx="15" fill="#2563eb"/>
  <path d="M18 11h19l10 10v32H18z" fill="#fff"/>
  <path d="M37 11v11h10" fill="#bfdbfe"/>
  <path d="M24 31h16M24 38h16M24 45h11" stroke="#2563eb" stroke-width="4" stroke-linecap="round"/>
</svg>
```

## File: `src/__init__.py`

```python
"""JPG to PDF Converter application package."""
```

## File: `src/config.py`

```python
"""Application constants and environment-backed settings."""

from __future__ import annotations

import os
from dataclasses import dataclass

APP_NAME = "JPG to PDF Converter"

MAX_IMAGES = 20
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_TOTAL_BYTES = 80 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000

ALLOWED_CONTENT_TYPES = ("image/jpeg", "image/jpg", "image/pjpeg")
ALLOWED_EXTENSIONS = (".jpg", ".jpeg")
ALLOWED_ROTATIONS = (0, 90, 180, 270)
ALLOWED_MARGINS_MM = (0, 5, 10, 20)
ALLOWED_QUALITIES = (65, 82, 92)

MM_TO_POINTS = 72.0 / 25.4
A4_SIZE_MM = (210.0, 297.0)
LETTER_SIZE_POINTS = (612.0, 792.0)
PDF_RENDER_DPI = 150

UPLOAD_TOKEN_TTL_SECONDS = 5 * 60
DOWNLOAD_URL_TTL_SECONDS = 10 * 60
BLOB_REQUEST_TIMEOUT_SECONDS = 60.0
CONVERT_TIMEOUT_SECONDS = 55.0
BLOB_API_URL = "https://vercel.com/api/blob"
BLOB_API_VERSION = "12"

SESSION_ID_MIN_LENGTH = 16
SESSION_ID_MAX_LENGTH = 80


@dataclass(frozen=True, slots=True)
class Settings:
    """Runtime configuration read from environment variables."""

    blob_read_write_token: str | None
    blob_store_id: str | None
    vercel_oidc_token: str | None
    environment: str

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            blob_read_write_token=os.getenv("BLOB_READ_WRITE_TOKEN"),
            blob_store_id=os.getenv("BLOB_STORE_ID"),
            vercel_oidc_token=os.getenv("VERCEL_OIDC_TOKEN"),
            environment=os.getenv("VERCEL_ENV", "development"),
        )

    def require_read_write_token(self) -> str:
        """Return the Blob read/write token or raise a configuration error."""
        token = (self.blob_read_write_token or "").strip()
        if not token:
            raise RuntimeError(
                "BLOB_READ_WRITE_TOKEN chưa được cấu hình. "
                "Kết nối Vercel Blob với project và chạy lại deployment."
            )
        return token


settings = Settings.from_env()
```

## File: `src/models.py`

```python
"""Pydantic request and response models."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from src.config import (
    ALLOWED_MARGINS_MM,
    ALLOWED_QUALITIES,
    ALLOWED_ROTATIONS,
    MAX_IMAGE_BYTES,
    MAX_IMAGES,
)
from src.security import sanitize_original_name, sanitize_pdf_filename, validate_session_id


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ErrorResponse(StrictModel):
    success: Literal[False] = False
    error_code: str
    message: str


class HealthResponse(StrictModel):
    status: Literal["ok"] = "ok"


class UploadTokenRequest(StrictModel):
    session_id: str
    original_name: str = Field(min_length=1, max_length=255)
    size: int = Field(gt=0, le=MAX_IMAGE_BYTES)
    content_type: str = Field(min_length=1, max_length=100)

    @field_validator("session_id")
    @classmethod
    def validate_session(cls, value: str) -> str:
        return validate_session_id(value)

    @field_validator("original_name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        return sanitize_original_name(value)

    @field_validator("content_type")
    @classmethod
    def validate_content_type(cls, value: str) -> str:
        normalized = value.lower().split(";", 1)[0].strip()
        if normalized not in {"image/jpeg", "image/jpg", "image/pjpeg"}:
            raise ValueError("Chỉ chấp nhận ảnh JPG/JPEG.")
        return "image/jpeg"


class UploadTokenResponse(StrictModel):
    success: Literal[True] = True
    pathname: str
    client_token: str
    expires_in: int


class ImageItem(StrictModel):
    pathname: str = Field(min_length=1, max_length=950)
    original_name: str = Field(min_length=1, max_length=255)
    rotation: int = 0
    order: int = Field(ge=1, le=MAX_IMAGES)

    @field_validator("original_name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        return sanitize_original_name(value)

    @field_validator("rotation")
    @classmethod
    def validate_rotation(cls, value: int) -> int:
        if value not in ALLOWED_ROTATIONS:
            raise ValueError("Góc xoay phải là 0, 90, 180 hoặc 270 độ.")
        return value


class ConvertRequest(StrictModel):
    session_id: str
    output_filename: str = "converted-images.pdf"
    page_size: Literal["auto", "a4", "letter"] = "a4"
    orientation: Literal["auto", "portrait", "landscape"] = "auto"
    margin_mm: int = 10
    fit_mode: Literal["contain", "cover"] = "contain"
    quality: int = 82
    background: Literal["white", "black", "light-gray"] = "white"
    images: list[ImageItem] = Field(min_length=1, max_length=MAX_IMAGES)

    @field_validator("session_id")
    @classmethod
    def validate_session(cls, value: str) -> str:
        return validate_session_id(value)

    @field_validator("output_filename")
    @classmethod
    def clean_output_filename(cls, value: str) -> str:
        return sanitize_pdf_filename(value)

    @field_validator("margin_mm")
    @classmethod
    def validate_margin(cls, value: int) -> int:
        if value not in ALLOWED_MARGINS_MM:
            raise ValueError("Lề trang không hợp lệ.")
        return value

    @field_validator("quality")
    @classmethod
    def validate_quality(cls, value: int) -> int:
        if value not in ALLOWED_QUALITIES:
            raise ValueError("Chất lượng ảnh không hợp lệ.")
        return value

    @model_validator(mode="after")
    def validate_image_order(self) -> "ConvertRequest":
        pathnames = [item.pathname for item in self.images]
        orders = [item.order for item in self.images]
        if len(pathnames) != len(set(pathnames)):
            raise ValueError("Danh sách ảnh có file bị trùng.")
        if len(orders) != len(set(orders)):
            raise ValueError("Thứ tự ảnh bị trùng.")
        if sorted(orders) != list(range(1, len(orders) + 1)):
            raise ValueError("Thứ tự ảnh phải liên tục từ 1.")
        return self


class ConvertResponse(StrictModel):
    success: Literal[True] = True
    filename: str
    download_url: str
    output_pathname: str
    page_count: int
    file_size: int
    download_expires_in: int


class CleanupRequest(StrictModel):
    session_id: str
    pathnames: list[str] = Field(min_length=1, max_length=MAX_IMAGES + 1)

    @field_validator("session_id")
    @classmethod
    def validate_session(cls, value: str) -> str:
        return validate_session_id(value)

    @field_validator("pathnames")
    @classmethod
    def unique_paths(cls, values: list[str]) -> list[str]:
        if len(values) != len(set(values)):
            raise ValueError("Danh sách file cần xóa bị trùng.")
        return values


class CleanupResponse(StrictModel):
    success: Literal[True] = True
    deleted_count: int
```

## File: `src/converter.py`

```python
"""PDF conversion orchestration independent of FastAPI and Blob storage."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import img2pdf

from src.config import PDF_RENDER_DPI
from src.image_utils import (
    BACKGROUND_COLORS,
    load_normalized_image,
    render_pdf_page,
    validate_jpeg_file,
)
from src.models import ConvertRequest, ImageItem


@dataclass(frozen=True, slots=True)
class LocalImage:
    metadata: ImageItem
    path: Path


@dataclass(frozen=True, slots=True)
class ConversionResult:
    pdf_path: Path
    page_count: int
    file_size: int


def convert_images_to_pdf(
    local_images: list[LocalImage],
    request: ConvertRequest,
    workdir: Path,
) -> ConversionResult:
    """Validate, transform, render, and combine local JPEGs into a PDF."""
    if not local_images:
        raise ValueError("At least one local image is required")

    ordered_images = sorted(local_images, key=lambda item: item.metadata.order)
    page_paths: list[Path] = []
    background = BACKGROUND_COLORS[request.background]

    for index, local_image in enumerate(ordered_images, start=1):
        display_name = local_image.metadata.original_name
        validate_jpeg_file(local_image.path, display_name)
        normalized = load_normalized_image(
            local_image.path,
            rotation=local_image.metadata.rotation,
            background=background,
            display_name=display_name,
        )
        try:
            page_path = workdir / f"page-{index:03d}.jpg"
            render_pdf_page(
                normalized,
                destination=page_path,
                page_size=request.page_size,
                orientation=request.orientation,
                margin_mm=request.margin_mm,
                fit_mode=request.fit_mode,
                quality=request.quality,
                background_name=request.background,
            )
            page_paths.append(page_path)
        finally:
            normalized.close()

    pdf_path = workdir / "result.pdf"
    layout_fun = img2pdf.get_fixed_dpi_layout_fun((PDF_RENDER_DPI, PDF_RENDER_DPI))
    with pdf_path.open("wb") as output_file:
        output_file.write(
            img2pdf.convert(
                [str(path) for path in page_paths],
                layout_fun=layout_fun,
                rotation=img2pdf.Rotation.ifvalid,
            )
        )

    file_size = pdf_path.stat().st_size
    if file_size <= 0:
        raise RuntimeError("Generated PDF is empty")
    return ConversionResult(
        pdf_path=pdf_path,
        page_count=len(page_paths),
        file_size=file_size,
    )
```

## File: `src/image_utils.py`

```python
"""JPEG validation, normalization, and page rendering helpers."""

from __future__ import annotations

import math
import warnings
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

from src.config import (
    A4_SIZE_MM,
    LETTER_SIZE_POINTS,
    MAX_IMAGE_PIXELS,
    MM_TO_POINTS,
    PDF_RENDER_DPI,
)
from src.exceptions import PayloadTooLargeError, UnsupportedMediaError

Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS

BACKGROUND_COLORS: dict[str, tuple[int, int, int]] = {
    "white": (255, 255, 255),
    "black": (0, 0, 0),
    "light-gray": (238, 241, 245),
}


@dataclass(frozen=True, slots=True)
class ImageInfo:
    width: int
    height: int
    mode: str
    format: str


@dataclass(frozen=True, slots=True)
class RenderedPage:
    path: Path
    width_px: int
    height_px: int


def validate_jpeg_file(path: Path, display_name: str) -> ImageInfo:
    """Verify JPEG magic/structure and enforce the 40-megapixel limit."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(path) as image:
                if image.format != "JPEG":
                    raise UnsupportedMediaError(
                        "UNSUPPORTED_IMAGE",
                        f"Ảnh {display_name} không phải file JPG/JPEG hợp lệ.",
                    )
                width, height = image.size
                mode = image.mode
                image.verify()
    except PayloadTooLargeError:
        raise
    except UnsupportedMediaError:
        raise
    except (Image.DecompressionBombWarning, Image.DecompressionBombError) as exc:
        raise PayloadTooLargeError(
            "IMAGE_TOO_MANY_PIXELS",
            f"Ảnh {display_name} vượt quá giới hạn 40 megapixel.",
        ) from exc
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
        raise UnsupportedMediaError(
            "INVALID_IMAGE",
            f"Ảnh {display_name} bị hỏng hoặc không hợp lệ.",
        ) from exc

    if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS:
        raise PayloadTooLargeError(
            "IMAGE_TOO_MANY_PIXELS",
            f"Ảnh {display_name} vượt quá giới hạn 40 megapixel.",
        )
    return ImageInfo(width=width, height=height, mode=mode, format="JPEG")


def _to_rgb(image: Image.Image, background: tuple[int, int, int]) -> Image.Image:
    """Convert CMYK, palette, grayscale, and alpha modes to an RGB image."""
    if image.mode == "RGB":
        return image.copy()
    if image.mode == "CMYK":
        return image.convert("RGB")

    if image.mode == "P":
        if "transparency" in image.info:
            image = image.convert("RGBA")
        else:
            return image.convert("RGB")

    if image.mode in {"RGBA", "LA"}:
        rgba = image.convert("RGBA")
        canvas = Image.new("RGBA", rgba.size, (*background, 255))
        canvas.alpha_composite(rgba)
        return canvas.convert("RGB")

    return image.convert("RGB")


def load_normalized_image(
    path: Path,
    *,
    rotation: int,
    background: tuple[int, int, int],
    display_name: str,
) -> Image.Image:
    """Load, apply EXIF orientation, apply user rotation, and return RGB pixels."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(path) as source:
                if source.format != "JPEG":
                    raise UnsupportedMediaError(
                        "UNSUPPORTED_IMAGE",
                        f"Ảnh {display_name} không phải file JPG/JPEG hợp lệ.",
                    )
                source.load()
                oriented = ImageOps.exif_transpose(source)
                normalized = _to_rgb(oriented, background)
    except UnsupportedMediaError:
        raise
    except (Image.DecompressionBombWarning, Image.DecompressionBombError) as exc:
        raise PayloadTooLargeError(
            "IMAGE_TOO_MANY_PIXELS",
            f"Ảnh {display_name} vượt quá giới hạn 40 megapixel.",
        ) from exc
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
        raise UnsupportedMediaError(
            "INVALID_IMAGE",
            f"Ảnh {display_name} bị hỏng hoặc không thể đọc.",
        ) from exc

    if rotation:
        rotated = normalized.rotate(-rotation, expand=True, resample=Image.Resampling.BICUBIC)
        normalized.close()
        normalized = rotated
    return normalized


def _points_to_pixels(points: float) -> int:
    return max(1, int(round(points * PDF_RENDER_DPI / 72.0)))


def _mm_to_pixels(mm: float) -> int:
    return max(0, int(round(mm * PDF_RENDER_DPI / 25.4)))


def _fixed_page_points(page_size: str) -> tuple[float, float]:
    if page_size == "a4":
        return A4_SIZE_MM[0] * MM_TO_POINTS, A4_SIZE_MM[1] * MM_TO_POINTS
    if page_size == "letter":
        return LETTER_SIZE_POINTS
    raise ValueError(f"Unsupported fixed page size: {page_size}")


def _orient_dimensions(
    width: int,
    height: int,
    orientation: str,
    image_width: int,
    image_height: int,
) -> tuple[int, int]:
    desired = orientation
    if desired == "auto":
        desired = "landscape" if image_width > image_height else "portrait"
    if desired == "landscape" and height > width:
        return height, width
    if desired == "portrait" and width > height:
        return height, width
    return width, height


def _scaled_auto_canvas(
    image_width: int,
    image_height: int,
    margin_px: int,
    orientation: str,
) -> tuple[int, int]:
    """Create an image-sized variable page while keeping dimensions memory-safe."""
    width = image_width + 2 * margin_px
    height = image_height + 2 * margin_px
    width, height = _orient_dimensions(
        width,
        height,
        orientation,
        image_width,
        image_height,
    )

    # The source limit is 40 MP. Keep the full page at or below the same ceiling.
    total_pixels = width * height
    if total_pixels > MAX_IMAGE_PIXELS:
        scale = math.sqrt(MAX_IMAGE_PIXELS / total_pixels)
        width = max(1, int(width * scale))
        height = max(1, int(height * scale))
    return width, height


def render_pdf_page(
    image: Image.Image,
    *,
    destination: Path,
    page_size: str,
    orientation: str,
    margin_mm: int,
    fit_mode: str,
    quality: int,
    background_name: str,
) -> RenderedPage:
    """Render one centered PDF page as a JPEG without distorting image ratio."""
    background = BACKGROUND_COLORS[background_name]
    margin_px = _mm_to_pixels(margin_mm)

    if page_size == "auto":
        page_width, page_height = _scaled_auto_canvas(
            image.width,
            image.height,
            margin_px,
            orientation,
        )
        # Preserve the requested physical margin after auto-page downscaling.
        if image.width + 2 * margin_px > 0:
            scale = min(
                page_width / (image.width + 2 * margin_px),
                page_height / (image.height + 2 * margin_px),
            )
            effective_margin = max(0, int(round(margin_px * scale)))
        else:
            effective_margin = margin_px
    else:
        width_pt, height_pt = _fixed_page_points(page_size)
        page_width = _points_to_pixels(width_pt)
        page_height = _points_to_pixels(height_pt)
        page_width, page_height = _orient_dimensions(
            page_width,
            page_height,
            orientation,
            image.width,
            image.height,
        )
        effective_margin = margin_px

    inner_width = page_width - 2 * effective_margin
    inner_height = page_height - 2 * effective_margin
    if inner_width <= 0 or inner_height <= 0:
        raise ValueError("Page margin leaves no drawable area")

    page = Image.new("RGB", (page_width, page_height), background)
    try:
        if fit_mode == "contain":
            placed = ImageOps.contain(
                image,
                (inner_width, inner_height),
                method=Image.Resampling.LANCZOS,
            )
        elif fit_mode == "cover":
            placed = ImageOps.fit(
                image,
                (inner_width, inner_height),
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.5),
            )
        else:
            raise ValueError(f"Unsupported fit mode: {fit_mode}")

        try:
            left = effective_margin + (inner_width - placed.width) // 2
            top = effective_margin + (inner_height - placed.height) // 2
            page.paste(placed, (left, top))
        finally:
            placed.close()

        subsampling = 0 if quality >= 92 else 1 if quality >= 82 else 2
        page.save(
            destination,
            format="JPEG",
            quality=quality,
            optimize=True,
            progressive=False,
            subsampling=subsampling,
            dpi=(PDF_RENDER_DPI, PDF_RENDER_DPI),
        )
    finally:
        page.close()

    return RenderedPage(path=destination, width_px=page_width, height_px=page_height)
```

## File: `src/blob_service.py`

```python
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
```

## File: `src/security.py`

```python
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
```

## File: `src/exceptions.py`

```python
"""Application-specific exceptions with safe client-facing messages."""

from __future__ import annotations


class AppError(Exception):
    """Known error that may be returned to the frontend without a stack trace."""

    def __init__(self, status_code: int, error_code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.message = message


class BadRequestError(AppError):
    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(400, error_code, message)


class PayloadTooLargeError(AppError):
    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(413, error_code, message)


class UnsupportedMediaError(AppError):
    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(415, error_code, message)


class InvalidSettingsError(AppError):
    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(422, error_code, message)


class InternalProcessingError(AppError):
    def __init__(self, message: str = "Không thể xử lý file PDF. Vui lòng thử lại.") -> None:
        super().__init__(500, "INTERNAL_ERROR", message)
```

## File: `tests/conftest.py`

```python
"""Shared test fixtures."""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image


@pytest.fixture
def jpeg_factory(tmp_path: Path):
    counter = 0

    def create(
        name: str | None = None,
        *,
        size: tuple[int, int] = (320, 240),
        color: tuple[int, int, int] = (30, 120, 210),
        mode: str = "RGB",
        exif_orientation: int | None = None,
    ) -> Path:
        nonlocal counter
        counter += 1
        path = tmp_path / (name or f"image-{counter}.jpg")
        if mode == "CMYK":
            image = Image.new("CMYK", size, (10, 20, 30, 0))
        else:
            image = Image.new(mode, size, color)
        try:
            exif = image.getexif()
            if exif_orientation is not None:
                exif[274] = exif_orientation
            image.save(path, "JPEG", quality=90, exif=exif)
        finally:
            image.close()
        return path

    return create
```

## File: `tests/test_converter.py`

```python
"""Tests for image normalization and PDF generation."""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image
from pypdf import PdfReader

from src.config import MM_TO_POINTS
from src.converter import LocalImage, convert_images_to_pdf
from src.image_utils import BACKGROUND_COLORS, load_normalized_image, render_pdf_page
from src.models import ConvertRequest, ImageItem


def make_request(
    paths: list[Path],
    *,
    page_size: str = "a4",
    orientation: str = "auto",
    margin_mm: int = 10,
    fit_mode: str = "contain",
    quality: int = 82,
    background: str = "white",
    rotations: list[int] | None = None,
) -> ConvertRequest:
    rotations = rotations or [0] * len(paths)
    return ConvertRequest(
        session_id="a" * 32,
        output_filename="test.pdf",
        page_size=page_size,
        orientation=orientation,
        margin_mm=margin_mm,
        fit_mode=fit_mode,
        quality=quality,
        background=background,
        images=[
            ImageItem(
                pathname=f"uploads/{'a' * 32}/{index}.jpg",
                original_name=path.name,
                rotation=rotations[index - 1],
                order=index,
            )
            for index, path in enumerate(paths, start=1)
        ],
    )


def local_images(paths: list[Path], request: ConvertRequest) -> list[LocalImage]:
    return [
        LocalImage(metadata=item, path=path)
        for item, path in zip(request.images, paths, strict=True)
    ]


def test_one_jpg_creates_one_page(jpeg_factory, tmp_path: Path) -> None:
    path = jpeg_factory(size=(300, 500))
    request = make_request([path])
    result = convert_images_to_pdf(local_images([path], request), request, tmp_path)
    reader = PdfReader(result.pdf_path)
    assert result.page_count == 1
    assert len(reader.pages) == 1
    assert result.file_size > 0


def test_multiple_jpgs_keep_order_and_page_count(jpeg_factory, tmp_path: Path) -> None:
    paths = [
        jpeg_factory("first.jpg", color=(255, 0, 0)),
        jpeg_factory("second.jpg", color=(0, 255, 0)),
        jpeg_factory("third.jpg", color=(0, 0, 255)),
    ]
    request = make_request(paths)
    result = convert_images_to_pdf(local_images(paths, request), request, tmp_path)
    assert len(PdfReader(result.pdf_path).pages) == 3


@pytest.mark.parametrize("orientation,expected_landscape", [("portrait", False), ("landscape", True)])
def test_a4_orientation(jpeg_factory, tmp_path: Path, orientation: str, expected_landscape: bool) -> None:
    path = jpeg_factory(size=(640, 360))
    request = make_request([path], page_size="a4", orientation=orientation)
    result = convert_images_to_pdf(local_images([path], request), request, tmp_path)
    page = PdfReader(result.pdf_path).pages[0]
    width = float(page.mediabox.width)
    height = float(page.mediabox.height)
    assert (width > height) is expected_landscape
    expected_short = 210 * MM_TO_POINTS
    assert min(width, height) == pytest.approx(expected_short, abs=1.0)


def test_letter_page_size(jpeg_factory, tmp_path: Path) -> None:
    path = jpeg_factory()
    request = make_request([path], page_size="letter", orientation="portrait")
    result = convert_images_to_pdf(local_images([path], request), request, tmp_path)
    page = PdfReader(result.pdf_path).pages[0]
    assert float(page.mediabox.width) == pytest.approx(612, abs=1.0)
    assert float(page.mediabox.height) == pytest.approx(792, abs=1.0)


def test_auto_page_can_vary_per_image(jpeg_factory, tmp_path: Path) -> None:
    paths = [jpeg_factory("portrait.jpg", size=(300, 600)), jpeg_factory("wide.jpg", size=(900, 300))]
    request = make_request(paths, page_size="auto", orientation="auto", margin_mm=0)
    result = convert_images_to_pdf(local_images(paths, request), request, tmp_path)
    pages = PdfReader(result.pdf_path).pages
    assert float(pages[0].mediabox.height) > float(pages[0].mediabox.width)
    assert float(pages[1].mediabox.width) > float(pages[1].mediabox.height)


def test_exif_orientation_is_applied(jpeg_factory) -> None:
    path = jpeg_factory(size=(400, 200), exif_orientation=6)
    image = load_normalized_image(
        path,
        rotation=0,
        background=BACKGROUND_COLORS["white"],
        display_name=path.name,
    )
    try:
        assert image.size == (200, 400)
    finally:
        image.close()


@pytest.mark.parametrize(
    "rotation,expected",
    [(90, (200, 400)), (180, (400, 200)), (270, (200, 400))],
)
def test_user_rotation(jpeg_factory, rotation: int, expected: tuple[int, int]) -> None:
    path = jpeg_factory(size=(400, 200))
    image = load_normalized_image(
        path,
        rotation=rotation,
        background=BACKGROUND_COLORS["white"],
        display_name=path.name,
    )
    try:
        assert image.size == expected
        assert image.mode == "RGB"
    finally:
        image.close()


def test_cmyk_jpeg_becomes_rgb(jpeg_factory) -> None:
    path = jpeg_factory(mode="CMYK")
    image = load_normalized_image(
        path,
        rotation=0,
        background=BACKGROUND_COLORS["white"],
        display_name=path.name,
    )
    try:
        assert image.mode == "RGB"
    finally:
        image.close()


@pytest.mark.parametrize("margin_mm", [0, 10])
def test_margin_options_render(jpeg_factory, tmp_path: Path, margin_mm: int) -> None:
    path = jpeg_factory(size=(400, 400), color=(220, 20, 20))
    image = load_normalized_image(
        path,
        rotation=0,
        background=BACKGROUND_COLORS["white"],
        display_name=path.name,
    )
    output = tmp_path / f"margin-{margin_mm}.jpg"
    try:
        render_pdf_page(
            image,
            destination=output,
            page_size="a4",
            orientation="portrait",
            margin_mm=margin_mm,
            fit_mode="contain",
            quality=92,
            background_name="white",
        )
    finally:
        image.close()
    with Image.open(output) as rendered:
        corner = rendered.getpixel((2, 2))
        assert all(channel > 225 for channel in corner)


@pytest.mark.parametrize("fit_mode", ["contain", "cover"])
def test_contain_and_cover(jpeg_factory, tmp_path: Path, fit_mode: str) -> None:
    path = jpeg_factory(size=(800, 200), color=(200, 30, 30))
    image = load_normalized_image(
        path,
        rotation=0,
        background=BACKGROUND_COLORS["white"],
        display_name=path.name,
    )
    output = tmp_path / f"{fit_mode}.jpg"
    try:
        page = render_pdf_page(
            image,
            destination=output,
            page_size="a4",
            orientation="portrait",
            margin_mm=0,
            fit_mode=fit_mode,
            quality=92,
            background_name="white",
        )
    finally:
        image.close()
    with Image.open(output) as rendered:
        top_center = rendered.getpixel((page.width_px // 2, 2))
        if fit_mode == "contain":
            assert all(channel > 220 for channel in top_center)
        else:
            assert top_center[0] > top_center[1] + 80
```

## File: `tests/test_validation.py`

```python
"""Tests for security, request validation, and invalid image handling."""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image
from pydantic import ValidationError

from src import image_utils
from src.exceptions import BadRequestError, PayloadTooLargeError, UnsupportedMediaError
from src.image_utils import validate_jpeg_file
from src.models import ConvertRequest, ImageItem
from src.security import sanitize_pdf_filename, validate_scoped_pathname

SESSION = "s" * 32


def valid_item(index: int = 1) -> ImageItem:
    return ImageItem(
        pathname=f"uploads/{SESSION}/{index}.jpg",
        original_name=f"photo-{index}.jpg",
        rotation=0,
        order=index,
    )


def test_file_with_jpg_extension_but_not_image(tmp_path: Path) -> None:
    path = tmp_path / "fake.jpg"
    path.write_text("not a jpeg", encoding="utf-8")
    with pytest.raises(UnsupportedMediaError):
        validate_jpeg_file(path, path.name)


def test_corrupt_jpeg(tmp_path: Path) -> None:
    path = tmp_path / "broken.jpg"
    path.write_bytes(b"\xff\xd8\xff\xe0broken")
    with pytest.raises(UnsupportedMediaError):
        validate_jpeg_file(path, path.name)


def test_image_over_pixel_limit(monkeypatch, tmp_path: Path) -> None:
    path = tmp_path / "large.jpg"
    image = Image.new("RGB", (101, 101), "white")
    image.save(path, "JPEG")
    image.close()

    monkeypatch.setattr(image_utils, "MAX_IMAGE_PIXELS", 10_000)
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 10_000)
    with pytest.raises(PayloadTooLargeError):
        validate_jpeg_file(path, path.name)


def test_too_many_images() -> None:
    with pytest.raises(ValidationError):
        ConvertRequest(
            session_id=SESSION,
            output_filename="out.pdf",
            images=[valid_item(index) for index in range(1, 22)],
        )


def test_empty_image_list() -> None:
    with pytest.raises(ValidationError):
        ConvertRequest(session_id=SESSION, output_filename="out.pdf", images=[])


def test_dangerous_pdf_filename_is_sanitized() -> None:
    result = sanitize_pdf_filename("../../<script>:report?.PDF")
    assert result.endswith(".pdf")
    assert "/" not in result
    assert "<" not in result
    assert ".." not in result


def test_pathname_must_belong_to_session() -> None:
    with pytest.raises(BadRequestError):
        validate_scoped_pathname(
            f"uploads/{'x' * 32}/photo.jpg",
            SESSION,
            allowed_roots=("uploads",),
        )


@pytest.mark.parametrize(
    "pathname",
    [
        f"uploads/{SESSION}/../secret.jpg",
        f"uploads/{SESSION}//photo.jpg",
        "https://example.com/photo.jpg",
        f"/uploads/{SESSION}/photo.jpg",
        f"uploads\\{SESSION}\\photo.jpg",
    ],
)
def test_path_traversal_and_external_urls_are_rejected(pathname: str) -> None:
    with pytest.raises(BadRequestError):
        validate_scoped_pathname(pathname, SESSION, allowed_roots=("uploads",))


def test_invalid_rotation() -> None:
    with pytest.raises(ValidationError):
        ImageItem(
            pathname=f"uploads/{SESSION}/photo.jpg",
            original_name="photo.jpg",
            rotation=45,
            order=1,
        )


def test_duplicate_order_is_rejected() -> None:
    with pytest.raises(ValidationError):
        ConvertRequest(
            session_id=SESSION,
            output_filename="out.pdf",
            images=[valid_item(1), valid_item(2).model_copy(update={"order": 1})],
        )
```
