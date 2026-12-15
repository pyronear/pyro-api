# Copyright (C) 2024-2026, Pyronear.

# This program is licensed under the Apache License 2.0.
# See LICENSE or go to <https://www.apache.org/licenses/LICENSE-2.0> for full license details.

from typing import Any, cast

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.crud.base import BaseCRUD
from app.models import Pose
from app.schemas.poses import PoseCreate, PoseImage, PoseUpdate

__all__ = ["PoseCRUD"]


class PoseCRUD(BaseCRUD[Pose, PoseCreate, PoseUpdate | PoseImage]):
    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session, Pose)

    async def lock(self, pose_id: int) -> Pose:
        """Read the pose with a row lock held until the caller commits: serializes a pose image replacement
        with the masks that keep the image they were drawn on."""
        statement: Any = (
            select(Pose).where(Pose.id == pose_id).with_for_update().execution_options(populate_existing=True)
        )
        return cast(Pose, (await self.session.exec(statement)).one())
