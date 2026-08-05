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
