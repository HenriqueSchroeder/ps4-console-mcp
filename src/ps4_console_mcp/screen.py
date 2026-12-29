"""What the picture says: did it change, has it settled, and the JPEG handed to the model."""

import io

from PIL import Image, ImageChops

THUMB = (160, 90)
# Per pixel, 0-255. Above the slow glow of the PS4 home background, below any menu move.
PIXEL_THRESHOLD = 24
JPEG_QUALITY = 85


def thumb(frame) -> Image.Image:
    return frame.reformat(width=THUMB[0], height=THUMB[1], format="gray").to_image().convert("L")


def difference(a: Image.Image, b: Image.Image) -> float:
    """Percentage of the screen that differs."""
    histogram = ImageChops.difference(a, b).histogram()
    return round(100 * sum(histogram[PIXEL_THRESHOLD:]) / (THUMB[0] * THUMB[1]), 1)


def check_region(region: object) -> tuple[int, int, int, int] | None:
    if region is None:
        return None
    if (
        not isinstance(region, list)
        or len(region) != 4
        or not all(type(value) is int for value in region)
    ):
        raise ValueError("region must be [x, y, width, height] in pixels of the 1280x720 screen")
    x, y, width, height = region
    if not (0 <= x < 1280 and 0 <= y < 720 and 16 <= width <= 1280 and 16 <= height <= 720):
        raise ValueError("region out of the 1280x720 screen, or smaller than 16x16")
    return x, y, min(width, 1280 - x), min(height, 720 - y)


def jpeg(frame, region: tuple[int, int, int, int] | None) -> bytes:
    image = frame.to_image()
    if region:
        x, y, width, height = region
        image = image.crop((x, y, x + width, y + height))
        # A small crop is asked to read small text: enlarge it.
        scale = min(1280 / width, 720 / height, 4)
        if scale > 1:
            size = (round(width * scale), round(height * scale))
            image = image.resize(size, Image.Resampling.LANCZOS)
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=JPEG_QUALITY)
    return out.getvalue()
