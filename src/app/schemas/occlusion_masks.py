# Copyright (C) 2025-2026, Pyronear.

# This program is licensed under the Apache License 2.0.
# See LICENSE or go to <https://opensource.org/licenses/Apache-2.0> for full license details.

from datetime import datetime

from pydantic import BaseModel, Field

__all__ = [
    "OcclusionMaskCreate",
    "OcclusionMaskRead",
    "OcclusionMaskStored",
    "OcclusionMaskUpdate",
    "OcclusionPoint",
]


class OcclusionPoint(BaseModel):
    x: float = Field(..., ge=0, le=1, description="relative x of the source on the reference image of the pose")
    y: float = Field(..., ge=0, le=1, description="relative y of the source on the reference image of the pose")


class OcclusionMaskCreate(OcclusionPoint):
    pose_id: int = Field(..., gt=0, description="ID of the pose")


class OcclusionMaskStored(OcclusionMaskCreate):
    reference_image: str


class OcclusionMaskUpdate(OcclusionPoint):
    reference_image: str


class OcclusionMaskRead(BaseModel):
    id: int
    pose_id: int
    x: float
    y: float
    reference_image: str = Field(..., description="bucket key of the pose reference image the point was placed on")
    created_at: datetime
