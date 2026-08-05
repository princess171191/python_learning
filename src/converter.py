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
