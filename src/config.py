"""Application constants and environment-backed settings."""

from __future__ import annotations

import os
from dataclasses import dataclass

APP_NAME = "JPG to PDF Converter"

MAX_IMAGES = 100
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
