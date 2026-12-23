# Copyright (C) 2026, Pyronear.

# This program is licensed under the Apache License 2.0.
# See LICENSE or go to <https://opensource.org/licenses/Apache-2.0> for full license details.

"""Rendering of a detection for the notification channels."""

import io
from typing import Tuple

from PIL import Image, ImageDraw

__all__ = ["annotate_frame"]

_BOX_COLOR = (255, 40, 40)
# Smoke is often a few pixels wide: the inset shows at least this share of the frame width...
_MIN_ZOOM_SHARE = 0.12
# ...and takes this share of the frame height
_INSET_SHARE = 0.42


def annotate_frame(image: bytes, bbox: Tuple[float, float, float, float]) -> bytes:
    """Draw the detected box, and a zoom on it in the opposite corner so that it stays readable on a phone.

    Args:
        image: the encoded frame
        bbox: relative coordinates of the box (xmin, ymin, xmax, ymax)

    Returns:
        the annotated frame, encoded as JPEG
    """
    frame = Image.open(io.BytesIO(image)).convert("RGB")
    width, height = frame.size
    xmin, ymin, xmax, ymax = bbox[0] * width, bbox[1] * height, bbox[2] * width, bbox[3] * height
    x_center, y_center = (xmin + xmax) / 2, (ymin + ymax) / 2
    line = max(2, width // 320)

    side = min(max(2 * (xmax - xmin), 2 * (ymax - ymin), _MIN_ZOOM_SHARE * width), width, height)
    left = min(max(x_center - side / 2, 0), width - side)
    top = min(max(y_center - side / 2, 0), height - side)
    # Cropped before drawing, so the inset shows the smoke alone
    crop = frame.crop((int(left), int(top), int(left + side), int(top + side)))

    draw = ImageDraw.Draw(frame)
    draw.rectangle((xmin - 2 * line, ymin - 2 * line, xmax + 2 * line, ymax + 2 * line), outline=_BOX_COLOR, width=line)
    inset = int(_INSET_SHARE * height)
    # Nothing to magnify when the box already fills the frame
    if inset > side:
        x_inset = 0 if x_center > width / 2 else width - inset
        y_inset = 0 if y_center > height / 2 else height - inset
        frame.paste(crop.resize((inset, inset), Image.Resampling.LANCZOS), (x_inset, y_inset))
        draw.rectangle((x_inset, y_inset, x_inset + inset - 1, y_inset + inset - 1), outline=_BOX_COLOR, width=line)

    buffer = io.BytesIO()
    frame.save(buffer, format="JPEG", quality=88)
    return buffer.getvalue()
