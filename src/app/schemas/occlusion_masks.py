# Copyright (C) 2025-2026, Pyronear.

# This program is licensed under the Apache License 2.0.
# See LICENSE or go to <https://opensource.org/licenses/Apache-2.0> for full license details.

from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field

__all__ = [
    "OcclusionMaskCreate",
    "OcclusionMaskCreateWithImage",
    "OcclusionMaskRead",
    "OcclusionMaskUpdate",
    "OcclusionMaskUpdateWithImage",
]


class OcclusionMaskCreate(BaseModel):
    pose_id: int = Field(..., gt=0, description="ID of the pose")
    mask: str = Field(
        ...,
        min_length=2,
        max_length=255,
        description="string representation of tuple where each tuple is a relative coordinate in order xmin, ymin, xmax, ymax",
        json_schema_extra={"examples": ["(0.1,0.1,0.9,0.9)"]},
    )


class OcclusionMaskUpdate(BaseModel):
    mask: str = Field(
        ...,
        min_length=2,
        max_length=255,
        description="string representation of tuple where each tuple is a relative coordinate in order xmin, ymin, xmax, ymax",
        json_schema_extra={"examples": ["(0.1,0.1,0.9,0.9)"]},
    )


class OcclusionMaskCreateWithImage(OcclusionMaskCreate):
    image: Optional[str] = None


class OcclusionMaskUpdateWithImage(OcclusionMaskUpdate):
    image: Optional[str] = None


class OcclusionMaskRead(BaseModel):
    id: int
    pose_id: int
    mask: str
    image: Optional[str] = Field(None, description="bucket key of the pose image the mask was drawn on")
    image_url: Optional[str] = Field(None, description="URL of the pose image the mask was drawn on")
    created_at: datetime
