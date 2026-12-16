# Copyright (C) 2020-2026, Pyronear.

# This program is licensed under the Apache License 2.0.
# See LICENSE or go to <https://opensource.org/licenses/Apache-2.0> for full license details.

from datetime import datetime
from typing import Optional, Union

from pydantic import BaseModel, Field

from app.core.config import settings
from app.models import AnnotationType, Detection

__all__ = [
    "EMPTY_BBOXES",
    "SCORES_PATTERN",
    "DetectionCreate",
    "DetectionLabel",
    "DetectionRead",
    "DetectionUrl",
    "DetectionWithUrl",
]


class DetectionLabel(BaseModel):
    is_wildfire: AnnotationType


# Regex for a float between 0 and 1, with a maximum of 3 decimals
FLOAT_PATTERN = r"(0?\.[0-9]{1,3}|0|1)"
BOX_PATTERN = rf"\({FLOAT_PATTERN},{FLOAT_PATTERN},{FLOAT_PATTERN},{FLOAT_PATTERN},{FLOAT_PATTERN}\)"
# An empty list is valid: a frame with no detection (kept for sequence continuity).
BOXES_PATTERN = rf"^\[({BOX_PATTERN}(,{BOX_PATTERN})*)?\]$"
# Temporal-model scores computed on the device, one per bbox in the same order.
SCORES_PATTERN = rf"^\[({FLOAT_PATTERN}(,{FLOAT_PATTERN})*)?\]$"
# Position of each native crop in the full frame (xmin, ymin, xmax, ymax), one per bbox in the same
# order. Up to 6 decimals: 3 would be about 4 px on a 4K frame, too coarse to map labels to the crop.
WINDOW_FLOAT_PATTERN = r"(0?\.[0-9]{1,6}|0|1)"
WINDOW_PATTERN = rf"\({WINDOW_FLOAT_PATTERN},{WINDOW_FLOAT_PATTERN},{WINDOW_FLOAT_PATTERN},{WINDOW_FLOAT_PATTERN}\)"
WINDOWS_PATTERN = rf"^\[({WINDOW_PATTERN}(,{WINDOW_PATTERN})*)?\]$"
# A bbox may stick out of its window by this much: the bbox is rounded to 3 decimals and the window
# to the pixel (0.0005 + 1 px, about 0.0013 on a 1280 px wide frame).
WINDOW_BBOX_TOLERANCE = 0.002
# 37 chars per window, plus the separating commas and the brackets
MAX_WINDOWS_STR_LENGTH = settings.MAX_BOXES_PER_DETECTION * 38 + 1

# Stored bbox of a continuity detection: a frame attached to a sequence with no detection on it.
EMPTY_BBOXES = "[]"


class DetectionCreate(BaseModel):
    camera_id: int = Field(..., gt=0)
    pose_id: int = Field(..., gt=0)
    bucket_key: str
    crop_bucket_key: Optional[str] = None
    native_crop_bucket_key: Optional[str] = None
    native_crop_window: Optional[str] = None
    bbox: str = Field(
        ...,
        min_length=2,
        max_length=settings.MAX_BBOX_STR_LENGTH_SINGLE,
        description="string representation of list of tuples where each tuple is a relative coordinate in order xmin, ymin, xmax, ymax, conf",
        json_schema_extra={"examples": ["[(0.1, 0.1, 0.9, 0.9, 0.5)]"]},
    )
    others_bboxes: Optional[str] = Field(None, max_length=settings.MAX_BBOX_STR_LENGTH_OTHERS)
    # Only set when the sequence is known at creation time (continuity rows); real detections
    # are matched to a sequence after creation.
    sequence_id: Optional[int] = Field(None, gt=0)
    recorded_at: Optional[datetime] = Field(
        None, description="UTC timestamp of when the image was captured on-device. Defaults to server now if omitted."
    )
    shift_x: Optional[float] = None
    shift_y: Optional[float] = None
    shift_score: Optional[float] = None
    shift_reference: Optional[str] = None


class DetectionUrl(BaseModel):
    url: str = Field(..., description="temporary URL to access the media content")
    crop_url: Optional[str] = Field(None, description="temporary URL to access the cropped media content, if any")
    native_crop_url: Optional[str] = Field(
        None, description="temporary URL to access the native resolution crop, if any"
    )


class DetectionRead(Detection):
    pass


class DetectionWithUrl(Detection):
    url: str = Field(..., description="temporary URL to access the media content")
    crop_url: Optional[str] = Field(None, description="temporary URL to access the cropped media content, if any")
    native_crop_url: Optional[str] = Field(
        None, description="temporary URL to access the native resolution crop, if any"
    )


class DetectionSequence(BaseModel):
    sequence_id: Union[int, None] = Field(..., gt=0)
