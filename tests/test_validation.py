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
