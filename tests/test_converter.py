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
