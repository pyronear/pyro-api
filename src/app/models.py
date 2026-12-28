# Copyright (C) 2024-2026, Pyronear.

# This program is licensed under the Apache License 2.0.
# See LICENSE or go to <https://www.apache.org/licenses/LICENSE-2.0> for full license details.

from datetime import datetime
from enum import Enum
from typing import Union

from sqlalchemy import CheckConstraint, Index, text
from sqlmodel import Field, SQLModel

from app.core.config import settings
from app.core.time import utcnow
from app.core.types import ResourceName

__all__ = ["Alert", "AlertSequence", "AlertShare", "Camera", "Detection", "Organization", "Pose", "Sequence", "User"]


class UserRole(str, Enum):
    ADMIN = "admin"
    AGENT = "agent"
    USER = "user"


class Role(str, Enum):
    ADMIN = "admin"
    AGENT = "agent"
    CAMERA = "camera"
    USER = "user"


class AnnotationType(str, Enum):
    WILDFIRE_SMOKE = "wildfire_smoke"
    OTHER_SMOKE = "other_smoke"
    OTHER = "other"


class User(SQLModel, table=True):
    __tablename__ = "users"
    id: int = Field(None, primary_key=True)
    organization_id: int = Field(..., foreign_key="organizations.id", nullable=False)
    role: UserRole = Field(UserRole.USER, nullable=False)
    # Allow sign-up/in via login + password
    login: str = Field(..., index=True, unique=True, min_length=2, max_length=50, nullable=False)
    hashed_password: str = Field(..., min_length=5, max_length=70, nullable=False)
    created_at: datetime = Field(default_factory=utcnow, nullable=False)


class Camera(SQLModel, table=True):
    __tablename__ = "cameras"
    id: int = Field(None, primary_key=True)
    organization_id: int = Field(..., foreign_key="organizations.id", nullable=False)
    name: ResourceName = Field(..., nullable=False, unique=True)
    angle_of_view: float = Field(..., gt=0, le=360, nullable=False)
    elevation: float = Field(..., gt=0, lt=10000, nullable=False)
    lat: float = Field(..., gt=-90, lt=90)
    lon: float = Field(..., gt=-180, lt=180)
    is_trustable: bool = True
    last_active_at: Union[datetime, None] = None
    last_image: Union[str, None] = None
    created_at: datetime = Field(default_factory=utcnow, nullable=False)
    # Device connection — never exposed in public API responses
    camera_ip: Union[str, None] = Field(default=None, nullable=True)
    device_ip: Union[str, None] = Field(default=None, nullable=True)


class Pose(SQLModel, table=True):
    __tablename__ = "poses"
    id: int = Field(default=None, primary_key=True)
    # Cascades: deleting a camera deletes its poses, sequences and detections, then their masks and alert links
    camera_id: int = Field(..., foreign_key="cameras.id", ondelete="CASCADE", nullable=False)
    azimuth: float = Field(..., ge=0, lt=360)
    patrol_id: int | None = Field(default=None, max_length=100)
    active: bool = Field(default=True, nullable=False)
    image: Union[str, None] = None
    # First pose image received, kept when the engine replaces the pose image daily: the device measures
    # how much the camera moved from it
    reference_image: Union[str, None] = None


class OcclusionMask(SQLModel, table=True):
    __tablename__ = "occlusion_masks"
    id: int = Field(default=None, primary_key=True)
    pose_id: int = Field(..., foreign_key="poses.id", ondelete="CASCADE", nullable=False)
    # A point on the source of a recurring false positive, on the reference image the point was placed on
    x: float = Field(..., nullable=False)
    y: float = Field(..., nullable=False)
    reference_image: str = Field(..., nullable=False)
    created_at: datetime = Field(default_factory=utcnow, nullable=False)


class Detection(SQLModel, table=True):
    __tablename__ = "detections"
    __table_args__ = (
        Index("ix_detections_sequence_id_created_at", "sequence_id", "created_at"),
        Index("ix_detections_bucket_key", "bucket_key"),
        Index("ix_detections_shift_reference", "shift_reference"),
        Index(
            "ix_detections_unassigned_camera_pose_created_at",
            "camera_id",
            "pose_id",
            "created_at",
            postgresql_where=text("sequence_id IS NULL"),
        ),
    )
    id: int = Field(None, primary_key=True)
    camera_id: int = Field(..., foreign_key="cameras.id", ondelete="CASCADE", nullable=False)
    pose_id: int = Field(..., foreign_key="poses.id", nullable=False)
    sequence_id: Union[int, None] = Field(None, foreign_key="sequences.id", nullable=True)
    bucket_key: str
    crop_bucket_key: Union[str, None] = Field(default=None, nullable=True)
    # Region of the camera frame around the bbox, at the camera's native resolution (not downscaled
    # like the frame in bucket_key), and its "(xmin,ymin,xmax,ymax)" position in the full frame.
    native_crop_bucket_key: Union[str, None] = Field(default=None, nullable=True)
    native_crop_window: Union[str, None] = Field(default=None, nullable=True)
    bbox: str = Field(..., min_length=2, max_length=settings.MAX_BBOX_STR_LENGTH_SINGLE, nullable=False)
    others_bboxes: Union[str, None] = Field(default=None, max_length=settings.MAX_BBOX_STR_LENGTH_OTHERS, nullable=True)
    created_at: datetime = Field(default_factory=utcnow, nullable=False)
    recorded_at: datetime = Field(
        default_factory=utcnow,
        nullable=False,
        description="UTC timestamp of when the image was captured on-device. Defaults to created_at when unknown.",
    )
    # Camera shift measured on the device: offset of the frame from the reference image of the pose, relative to the frame width and height, the registration score and the key of the reference image it was measured from (kept in storage while cited). All or none.
    shift_x: Union[float, None] = Field(default=None, nullable=True)
    shift_y: Union[float, None] = Field(default=None, nullable=True)
    shift_score: Union[float, None] = Field(default=None, nullable=True)
    shift_reference: Union[str, None] = Field(default=None, nullable=True)


# sequences.validation_status values — the single source of truth (enforced by a DB CHECK
# constraint; the worker and the CRUD queue guards both import from here).
VALIDATED_BY_MODEL = "model"
FAIL_OPEN_UNAVAILABLE = "fail_open_unavailable"
FAIL_OPEN_STALE = "fail_open_stale"
WINDOW_EXHAUSTED = "window_exhausted"
VALIDATION_FAILED = "failed"
# Terminal states: the queue must never resurrect these.
TERMINAL_VALIDATION_STATUSES = (WINDOW_EXHAUSTED, VALIDATION_FAILED)
# Alert completion has its own retry budget; failures must never overwrite a verdict.
COMPLETION_PENDING = "pending"
COMPLETION_COMPLETED = "completed"
COMPLETION_FAILED = "failed"
# sequences.temporal_api_version value for a score computed on the device and sent with the
# detection: the worker applies the threshold to it instead of calling the model.
TEMPORAL_SCORE_SOURCE_ENGINE = "engine"


class Sequence(SQLModel, table=True):
    __tablename__ = "sequences"
    __table_args__ = (
        CheckConstraint(
            "completion_status IN ('pending', 'completed', 'failed')", name="ck_sequences_completion_status"
        ),
        Index("ix_sequences_failed_completion", "id", postgresql_where=text("completion_status = 'failed'")),
        Index("ix_sequences_camera_pose_last_seen", "camera_id", "pose_id", "last_seen_at"),
        Index(
            "ix_sequences_validation_due_at",
            "validation_due_at",
            postgresql_where=text("validation_due_at IS NOT NULL"),
        ),
    )
    id: int = Field(None, primary_key=True)
    camera_id: int = Field(..., foreign_key="cameras.id", ondelete="CASCADE", nullable=False)
    pose_id: Union[int, None] = Field(None, foreign_key="poses.id", nullable=True)
    camera_azimuth: float = Field(..., ge=0, lt=360)
    is_wildfire: Union[AnnotationType, None] = None
    sequence_azimuth: Union[float, None] = Field(None, nullable=True)
    cone_angle: Union[float, None] = Field(None, nullable=True)
    started_at: datetime = Field(..., nullable=False)
    last_seen_at: datetime = Field(..., nullable=False)
    max_conf: Union[float, None] = Field(
        None,
        nullable=True,
        description=(
            "Highest detection confidence ever attached to this sequence. "
            "Monotonic: not recomputed downward when detections are deleted or reassigned."
        ),
    )
    temporal_model_score: Union[float, None] = Field(
        None,
        nullable=True,
        description="Latest temporal-model smoke probability for this sequence, or None if never scored.",
    )
    # Provenance of temporal_model_score, written in the same UPDATE: lets stored scores be
    # evaluated per model release / serving image (e.g. against is_wildfire annotations)
    # long after redeploys. None when never scored, or when the serving build is unstamped.
    temporal_model_version: Union[str, None] = Field(
        None,
        nullable=True,
        max_length=32,
        description="Model release that produced temporal_model_score (manifest version, e.g. '0.1.0').",
    )
    temporal_api_version: Union[str, None] = Field(
        None,
        nullable=True,
        max_length=32,
        description=(
            "Temporal API serving-code version (Docker image tag) that produced temporal_model_score, "
            "or 'engine' when the device scored the sequence itself and sent the score with the detection."
        ),
    )
    is_validated: bool = Field(
        default=False,
        nullable=False,
        description=(
            "Whether the sequence passed validation (risk gate + temporal model, or fail-open). "
            "Only validated sequences are triangulated and notified."
        ),
    )
    # Job plumbing is excluded from ordinary API responses. The due marker and lease
    # serve both validation and the subsequent alert-completion phase.
    validation_due_at: Union[datetime, None] = Field(
        None,
        nullable=True,
        exclude=True,
        description=(
            "When set, the sequence is queued for validation or post-validation alert completion. "
            "New detections preserve the oldest due time for FIFO ordering. After validation "
            "passes, the marker stays set until completion succeeds or exhausts its retries."
        ),
    )
    validation_lease_until: Union[datetime, None] = Field(
        None,
        nullable=True,
        exclude=True,
        description=(
            "Lease claimed by the validation worker processing this sequence; other workers skip "
            "the row until it expires. An expired lease with validation_due_at still set means the "
            "worker died mid-job and the job is up for grabs again."
        ),
    )
    validation_status: Union[str, None] = Field(
        None,
        nullable=True,
        max_length=32,
        exclude=True,
        description=(
            "How validation concluded: 'model' (temporal model confirmed), 'fail_open_unavailable' "
            "(model unreachable/breaker open), 'fail_open_stale' (queued past the max age), "
            "'window_exhausted' (scored but never confirmed within the frame window; terminal), "
            "'failed' (gave up before reaching a verdict; terminal). NULL while pending, for "
            "pre-gate sequences, or when a legacy verdict's reason was lost. Allowed values "
            "are enforced by a DB CHECK constraint."
        ),
    )
    validation_attempts: int = Field(
        default=0,
        nullable=False,
        exclude=True,
        description=(
            "Consecutive errored validation runs (reset on a completed scoring job or a passing "
            "verdict). At MAX_VALIDATION_ATTEMPTS the job dead-letters as validation_status='failed' "
            "instead of retrying forever."
        ),
    )
    completion_status: Union[str, None] = Field(
        None,
        nullable=True,
        max_length=16,
        exclude=True,
        description=(
            "Post-validation alert processing: pending, completed, or failed (requires an admin retry). "
            "NULL before validation. Completed does not imply notification delivery."
        ),
    )
    completion_attempts: int = Field(
        default=0,
        nullable=False,
        exclude=True,
        description="Consecutive alert-completion errors; reset on successful completion or an admin retry.",
    )
    completion_suppress_notifications: bool = Field(
        default=False,
        nullable=False,
        exclude=True,
        description="Set by admin retry so recovered events never send new notifications, even after worker restarts.",
    )


class Alert(SQLModel, table=True):
    __tablename__ = "alerts"
    # Alerts of an organization over a period (History, per-day counts)
    __table_args__ = (Index("ix_alerts_organization_id_started_at", "organization_id", "started_at"),)
    id: int = Field(None, primary_key=True)
    organization_id: int = Field(..., foreign_key="organizations.id", nullable=False)
    lat: Union[float, None] = Field(default=None, gt=-90, lt=90, nullable=True)
    lon: Union[float, None] = Field(default=None, gt=-180, lt=180, nullable=True)
    started_at: datetime = Field(..., nullable=False)
    last_seen_at: datetime = Field(..., nullable=False)


class AlertSequence(SQLModel, table=True):
    __tablename__ = "alerts_sequences"
    alert_id: int = Field(primary_key=True, foreign_key="alerts.id")
    # Indexed: the primary key starts with alert_id, so it cannot serve lookups by sequence (cascades included)
    sequence_id: int = Field(primary_key=True, foreign_key="sequences.id", ondelete="CASCADE", index=True)


class AlertShare(SQLModel, table=True):
    """A link granting read access to an alert outside its organization.

    Only the SHA-256 of the token is stored, so a link cannot be shown again after creation.
    """

    __tablename__ = "alert_shares"
    id: int = Field(None, primary_key=True)
    # Cascade: alerts are also deleted by bulk statements (merges, emptied alerts) that skip the ORM.
    alert_id: int = Field(..., foreign_key="alerts.id", ondelete="CASCADE", index=True, nullable=False)
    # Organization owning the alert, copied at creation so listing and cancelling need no join
    organization_id: int = Field(..., foreign_key="organizations.id", nullable=False)
    created_by: Union[int, None] = Field(None, foreign_key="users.id", ondelete="SET NULL", nullable=True)
    token_hash: str = Field(..., max_length=64, unique=True, index=True, nullable=False)
    created_at: datetime = Field(default_factory=utcnow, nullable=False)
    expires_at: datetime = Field(..., nullable=False)
    revoked_at: Union[datetime, None] = Field(None, nullable=True)


class Organization(SQLModel, table=True):
    __tablename__ = "organizations"
    id: int = Field(None, primary_key=True)
    name: ResourceName = Field(..., nullable=False, unique=True)
    telegram_id: Union[str, None] = Field(None, nullable=True)
    slack_hook: Union[str, None] = Field(None, nullable=True)


class Webhook(SQLModel, table=True):
    __tablename__ = "webhooks"
    id: int = Field(None, primary_key=True)
    url: str = Field(..., nullable=False, unique=True)
