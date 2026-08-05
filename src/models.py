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
