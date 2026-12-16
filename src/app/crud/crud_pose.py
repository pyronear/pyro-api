# Copyright (C) 2024-2026, Pyronear.

# This program is licensed under the Apache License 2.0.
# See LICENSE or go to <https://www.apache.org/licenses/LICENSE-2.0> for full license details.

from typing import Any, cast

from sqlmodel import col, update
from sqlmodel.ext.asyncio.session import AsyncSession

from app.crud.base import BaseCRUD
from app.models import Pose
from app.schemas.poses import PoseCreate, PoseImage, PoseReferenceImage, PoseUpdate

__all__ = ["PoseCRUD"]


class PoseCRUD(BaseCRUD[Pose, PoseCreate, PoseUpdate | PoseImage | PoseReferenceImage]):
    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session, Pose)

    async def set_reference_image_if_missing(self, pose_id: int, key: str) -> None:
        """Set the reference image of a pose that has none, in one statement so that a concurrent calibration wins"""
        statement = (
            update(Pose)
            .where(col(Pose.id) == pose_id)
            .where(col(Pose.reference_image).is_(None))
            .values(reference_image=key)
        )
        await self.session.exec(cast(Any, statement))
        await self.session.commit()
