import io

import pytest
from PIL import Image

from app.services.annotation import annotate_frame


def _frame(size: tuple[int, int]) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, (90, 120, 150)).save(buffer, format="PNG")
    return buffer.getvalue()


def _is_red(pixel: tuple[int, int, int]) -> bool:
    return pixel[0] > 180 and pixel[1] < 110 and pixel[2] < 110


@pytest.mark.parametrize(
    ("bbox", "corner"),
    [
        # The inset goes to the corner opposite to the box
        ((0.70, 0.60, 0.73, 0.64), (1, 1)),
        ((0.10, 0.10, 0.13, 0.14), (1278, 718)),
    ],
)
def test_annotate_frame_adds_inset(bbox, corner):
    annotated = Image.open(io.BytesIO(annotate_frame(_frame((1280, 720)), bbox)))
    assert annotated.format == "JPEG"
    assert annotated.size == (1280, 720)
    assert _is_red(annotated.getpixel(corner))
    # Left side of the box, drawn just outside of it
    assert _is_red(annotated.getpixel((int(bbox[0] * 1280) - 6, int((bbox[1] + bbox[3]) / 2 * 720))))


@pytest.mark.parametrize("size", [(1280, 720), (720, 1280), (32, 32)])
def test_annotate_frame_large_box(size):
    annotated = Image.open(io.BytesIO(annotate_frame(_frame(size), (0.0, 0.0, 1.0, 1.0))))
    assert annotated.size == size
