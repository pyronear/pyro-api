# Copyright (C) 2025-2026, Pyronear.

# This program is licensed under the Apache License 2.0.
# See LICENSE or go to <https://www.apache.org/licenses/LICENSE-2.0> for full license details.

import datetime as dt
from datetime import datetime
from typing import List, Optional

from pydantic import BaseModel, Field

from app.schemas.sequences import SequenceRead

__all__ = [
    "AlertBase",
    "AlertCount",
    "AlertCreate",
    "AlertDayCount",
    "AlertRead",
    "AlertReadWithSequences",
    "AlertUpdate",
]


class AlertBase(BaseModel):
    organization_id: Optional[int] = Field(None, gt=0)
    lat: Optional[float] = None
    lon: Optional[float] = None
    started_at: Optional[datetime] = None
    last_seen_at: Optional[datetime] = None


class AlertCreate(AlertBase):
    organization_id: int = Field(..., gt=0)  # ty: ignore[incompatible-mutable-override]
    started_at: datetime  # ty: ignore[incompatible-mutable-override]
    last_seen_at: datetime  # ty: ignore[incompatible-mutable-override]


class AlertUpdate(AlertBase):
    pass


class AlertRead(AlertCreate):
    id: int


class AlertReadWithSequences(AlertRead):
    sequences: List[SequenceRead] = Field(default_factory=list)


class AlertCount(BaseModel):
    count: int


class AlertDayCount(BaseModel):
    # Module-qualified type: a field named `date` would shadow `datetime.date`
    date: dt.date = Field(..., description="Day, in the requested timezone")
    count: int = Field(..., ge=1, description="Number of alerts started that day")
