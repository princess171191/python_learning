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
