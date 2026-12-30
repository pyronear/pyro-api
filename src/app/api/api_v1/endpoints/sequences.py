# Copyright (C) 2025-2026, Pyronear.

# This program is licensed under the Apache License 2.0.
# See LICENSE or go to <https://www.apache.org/licenses/LICENSE-2.0> for full license details.


import math
from datetime import date, timedelta
from typing import Any, List, Union, cast

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response, Security, status
from sqlmodel import delete, func, select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from app.api.api_v1.endpoints.detections import _attach_sequence_to_alert
from app.api.dependencies import get_alert_crud, get_camera_crud, get_detection_crud, get_jwt, get_sequence_crud
from app.core.time import utcnow
from app.crud import AlertCRUD, CameraCRUD, DetectionCRUD, SequenceCRUD
from app.db import get_session
from app.models import COMPLETION_FAILED, AlertSequence, AnnotationType, Camera, Detection, Sequence, UserRole
from app.schemas.alerts import AlertCreate
from app.schemas.detections import DetectionWithUrl
from app.schemas.login import TokenPayload
from app.schemas.sequences import SequenceCompletionRead, SequenceLabel, SequenceRead
from app.services.alerts import refresh_alert_state
from app.services.risk import FwiClass, risk_service
from app.services.sequence_confidence import max_conf_filter_clause
from app.services.sequence_counts import get_detection_counts_by_sequence_ids
from app.services.storage import s3_service
from app.services.telemetry import telemetry_client
from app.services.validation import _organization_alert_lock

router = APIRouter()

DEFAULT_DETECTION_LIMIT = 10  # historical default, kept for sampling=1
MAX_DETECTION_LIMIT = 500
MAX_SAMPLING = 10_000


async def verify_org_rights(
    organization_id: int, camera_id: int, cameras: CameraCRUD = Depends(get_camera_crud)
) -> None:
    camera = cast(Camera, await cameras.get(camera_id, strict=True))
    if organization_id != camera.organization_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access forbidden.")


async def fetch_detection_page(
    response: Response,
    session: AsyncSession,
    detections: DetectionCRUD,
    sequence_id: int,
    *,
    limit: Union[int, None],
    offset: int,
    desc: bool,
    sampling: int,
) -> List[Detection]:
    """Page through a sequence's detections, shared by the platform and the public share routes."""
    if sampling > 1:
        # limit still truncates the thinned set, invisibly: you get what looks like a spread but is
        # only its tail. Size the set so an omitted limit spans it, and report it either way.
        counts = await get_detection_counts_by_sequence_ids(session, [sequence_id])
        sampled_total = math.ceil(max(0, counts.get(sequence_id, 0) - offset) / sampling)
        effective_limit = limit if limit is not None else min(MAX_DETECTION_LIMIT, sampled_total)
        response.headers["X-Sampled-Total"] = str(sampled_total)
        response.headers["X-Sampled-Truncated"] = str(effective_limit < sampled_total).lower()
    else:
        effective_limit = limit if limit is not None else DEFAULT_DETECTION_LIMIT
    return await detections.fetch_by_sequence(
        sequence_id, sampling=sampling, order_desc=desc, limit=effective_limit, offset=offset
    )


def _serialize_sequence(sequence: Sequence, detections_count: int = 0) -> SequenceRead:
    return SequenceRead(**sequence.model_dump(), detections_count=detections_count)


@router.get("/completion/failed", summary="List failed alert completions requiring an admin retry")
async def fetch_failed_completions(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    sequences: SequenceCRUD = Depends(get_sequence_crud),
    _: TokenPayload = Security(get_jwt, scopes=[UserRole.ADMIN]),
) -> List[SequenceCompletionRead]:
    failed = await sequences.fetch_all(
        filters=[("is_validated", True), ("completion_status", COMPLETION_FAILED)],
        order_by="id",
        limit=limit,
        offset=offset,
    )
    return [SequenceCompletionRead.model_validate(sequence, from_attributes=True) for sequence in failed]


@router.post(
    "/{sequence_id}/completion/retry",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Retry failed alert completion without revalidating the sequence",
    description="Repairs alert attachment without sending webhook, Telegram, or Slack notifications for the recovered event.",
)
async def retry_failed_completion(
    sequence_id: int = Path(..., gt=0),
    sequences: SequenceCRUD = Depends(get_sequence_crud),
    token_payload: TokenPayload = Security(get_jwt, scopes=[UserRole.ADMIN]),
) -> SequenceCompletionRead:
    sequence = cast(Sequence, await sequences.get(sequence_id, strict=True))
    if not await sequences.retry_sequence_completion(sequence_id):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Sequence has no failed alert completion.")
    telemetry_client.capture(
        token_payload.sub, event="sequence-completion-retry", properties={"sequence_id": sequence_id}
    )
    await sequences.session.refresh(sequence)
    return SequenceCompletionRead.model_validate(sequence, from_attributes=True)


@router.get("/{sequence_id}", status_code=status.HTTP_200_OK, summary="Fetch the information of a specific sequence")
async def get_sequence(
    sequence_id: int = Path(..., gt=0),
    cameras: CameraCRUD = Depends(get_camera_crud),
    sequences: SequenceCRUD = Depends(get_sequence_crud),
    session: AsyncSession = Depends(get_session),
    token_payload: TokenPayload = Security(get_jwt, scopes=[UserRole.ADMIN, UserRole.AGENT, UserRole.USER]),
) -> SequenceRead:
    telemetry_client.capture(token_payload.sub, event="sequences-get", properties={"sequence_id": sequence_id})
    sequence = cast(Sequence, await sequences.get(sequence_id, strict=True))

    if not token_payload.is_admin:
        await verify_org_rights(token_payload.organization_id, sequence.camera_id, cameras)

    counts = await get_detection_counts_by_sequence_ids(session, [sequence.id])
    return _serialize_sequence(sequence, counts.get(sequence.id, 0))


@router.get(
    "/{sequence_id}/detections",
    status_code=status.HTTP_200_OK,
    summary="Fetch the detections of a specific sequence",
    description=(
        "Returns the sequence's detections, including continuity rows: frames attached with "
        'bbox="[]" where the tracked object was not detected, kept so the frame timeline stays '
        "gapless. Filter on bbox if only real detections are wanted."
    ),
)
async def fetch_sequence_detections(
    response: Response,
    sequence_id: int = Path(..., gt=0),
    limit: Union[int, None] = Query(
        None,
        description=(
            f"Maximum number of detections to fetch. Defaults to {DEFAULT_DETECTION_LIMIT}, except "
            "when `sampling` is set and `limit` is omitted: it then spans the whole sampled set "
            f"from `offset` onward, capped at {MAX_DETECTION_LIMIT}."
        ),
        ge=1,
        le=MAX_DETECTION_LIMIT,
    ),
    offset: int = Query(
        0,
        description=(
            "Number of detections to skip, counted in raw detections whatever `sampling` is. When "
            "sampling, it counts from the oldest end regardless of `desc`, so "
            "`offset=20&sampling=48` starts at detection 21. Page by advancing `offset` in "
            "multiples of `sampling` to keep the grid on the same detections."
        ),
        ge=0,
    ),
    desc: bool = Query(True, description="Whether to order the detections by created_at in descending order"),
    sampling: int = Query(
        1,
        description=(
            "Keep one detection every N (1 = every detection). Frames are picked chronologically, "
            "so the set does not depend on `desc`. An explicit `limit` below "
            "`ceil((detections_count - offset) / sampling)` returns only part of the span (its "
            "most recent part when `desc=true`); omit `limit` to get the whole span, and read the "
            "`X-Sampled-Total` and `X-Sampled-Truncated` response headers to tell whether it "
            "covered the rest of the sequence."
        ),
        ge=1,
        le=MAX_SAMPLING,
    ),
    with_crop: bool = Query(
        False,
        description="If true, presign and include crop_url and native_crop_url for detections that have them. Defaults to false to skip the extra presigning when crops are not needed.",
    ),
    cameras: CameraCRUD = Depends(get_camera_crud),
    detections: DetectionCRUD = Depends(get_detection_crud),
    sequences: SequenceCRUD = Depends(get_sequence_crud),
    session: AsyncSession = Depends(get_session),
    token_payload: TokenPayload = Security(get_jwt, scopes=[UserRole.ADMIN, UserRole.AGENT, UserRole.USER]),
) -> List[DetectionWithUrl]:
    telemetry_client.capture(token_payload.sub, event="sequences-get", properties={"sequence_id": sequence_id})
    sequence = cast(Sequence, await sequences.get(sequence_id, strict=True))
    camera = cast(Camera, await cameras.get(sequence.camera_id, strict=True))
    if not token_payload.is_admin and token_payload.organization_id != camera.organization_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access forbidden.")

    # Get the bucket of the camera's organization
    bucket = s3_service.get_bucket(s3_service.resolve_bucket_name(camera.organization_id))
    fetched = await fetch_detection_page(
        response, session, detections, sequence_id, limit=limit, offset=offset, desc=desc, sampling=sampling
    )
    others_by_id = await detections.resolve_others_bboxes(fetched)
    return [
        DetectionWithUrl(
            **elt.model_dump(exclude={"others_bboxes"}),
            others_bboxes=others_by_id[elt.id],
            url=bucket.get_public_url(elt.bucket_key, verify_exists=False),
            crop_url=(
                bucket.get_public_url(elt.crop_bucket_key, verify_exists=False)
                if with_crop and elt.crop_bucket_key
                else None
            ),
            native_crop_url=(
                bucket.get_public_url(elt.native_crop_bucket_key, verify_exists=False)
                if with_crop and elt.native_crop_bucket_key
                else None
            ),
        )
        for elt in fetched
    ]


@router.get(
    "/unlabeled/latest",
    status_code=status.HTTP_200_OK,
    summary="Fetch all the unlabeled sequences from the last 24 hours",
)
async def fetch_latest_unlabeled_sequences(
    risk_score: Union[FwiClass, None] = Query(
        None,
        description="Override FWI class applied to every sequence; bypasses risk-api lookup. Ignored for admins.",
    ),
    session: AsyncSession = Depends(get_session),
    token_payload: TokenPayload = Security(get_jwt, scopes=[UserRole.ADMIN, UserRole.AGENT, UserRole.USER]),
) -> List[SequenceRead]:
    telemetry_client.capture(token_payload.sub, event="sequence-fetch-latest")
    is_admin = token_payload.is_admin

    stmt: Any = (
        select(Sequence)
        # Freshness window on last_seen_at, not started_at: started_at is now event time from the
        # device clock (drift, backlog flush), so a late upload would silently miss the feed.
        # last_seen_at is written from the server clock, same rule as the alert feed.
        .where(Sequence.last_seen_at > utcnow() - timedelta(hours=24))
        .where(Sequence.is_wildfire.is_(None))  # type: ignore[union-attr]
    )
    # Admins see every organization's sequences without risk-score filtering
    if not is_admin:
        camera_ids = (
            await session.exec(select(Camera.id).where(Camera.organization_id == token_payload.organization_id))
        ).all()
        classes: dict[int, Union[str, None]] = (
            dict.fromkeys(camera_ids, risk_score) if risk_score is not None else dict(risk_service.scores())
        )
        stmt = stmt.where(Sequence.camera_id.in_(camera_ids))  # type: ignore[attr-defined]
        seq_filter = max_conf_filter_clause(classes)
        if seq_filter is not None:
            stmt = stmt.where(seq_filter)
    # Most recently active first (the alert feed still orders on started_at).
    stmt = stmt.order_by(Sequence.last_seen_at.desc()).limit(15)  # type: ignore[attr-defined]

    fetched_sequences = (await session.exec(stmt)).all()
    counts = await get_detection_counts_by_sequence_ids(session, [sequence.id for sequence in fetched_sequences])
    return [_serialize_sequence(sequence, counts.get(sequence.id, 0)) for sequence in fetched_sequences]


@router.get("/all/fromdate", status_code=status.HTTP_200_OK, summary="Fetch all the sequences for a specific date")
async def fetch_sequences_from_date(
    from_date: date = Query(),
    limit: int = Query(15, ge=1, le=100, description="Maximum number of sequences to fetch"),
    offset: int = Query(0, ge=0, description="Number of sequences to skip before starting to fetch"),
    risk_score: Union[FwiClass, None] = Query(
        None,
        description="Override FWI class applied to every sequence; bypasses risk-api lookup. Ignored for admins.",
    ),
    session: AsyncSession = Depends(get_session),
    token_payload: TokenPayload = Security(get_jwt, scopes=[UserRole.ADMIN, UserRole.AGENT, UserRole.USER]),
) -> List[SequenceRead]:
    telemetry_client.capture(token_payload.sub, event="sequence-fetch-from-date")
    is_admin = token_payload.is_admin

    stmt: Any = select(Sequence).where(func.date(Sequence.started_at) == from_date)
    # Admins see every organization's sequences without risk-score filtering
    if not is_admin:
        # Limit to cameras in the same organization
        camera_ids = (
            await session.exec(select(Camera.id).where(Camera.organization_id == token_payload.organization_id))
        ).all()
        classes: dict[int, str | None]
        if risk_score is not None:
            classes = dict.fromkeys(camera_ids, risk_score)
        else:
            scores = await risk_service.get_scores_for_date(from_date, organization_id=token_payload.organization_id)
            classes = dict(scores)

        stmt = stmt.where(Sequence.camera_id.in_(camera_ids))  # type: ignore[attr-defined]
        seq_filter = max_conf_filter_clause(classes)
        if seq_filter is not None:
            stmt = stmt.where(seq_filter)
    stmt = stmt.order_by(Sequence.started_at.desc(), cast(Any, Sequence.id).desc()).limit(limit).offset(offset)  # type: ignore[attr-defined]

    fetched_sequences = (await session.exec(stmt)).all()
    counts = await get_detection_counts_by_sequence_ids(session, [sequence.id for sequence in fetched_sequences])
    return [_serialize_sequence(sequence, counts.get(sequence.id, 0)) for sequence in fetched_sequences]


@router.delete("/{sequence_id}", status_code=status.HTTP_200_OK, summary="Delete a sequence")
async def delete_sequence(
    sequence_id: int = Path(..., gt=0),
    sequences: SequenceCRUD = Depends(get_sequence_crud),
    alerts: AlertCRUD = Depends(get_alert_crud),
    session: AsyncSession = Depends(get_session),
    token_payload: TokenPayload = Security(get_jwt, scopes=[UserRole.ADMIN]),
) -> None:
    telemetry_client.capture(token_payload.sub, event="sequence-deletion", properties={"sequence_id": sequence_id})
    alert_ids_res = await session.exec(select(AlertSequence.alert_id).where(AlertSequence.sequence_id == sequence_id))
    alert_ids = list(alert_ids_res.all())
    # Unset the sequence_id in the detections
    unlink: Any = update(Detection).where(cast(Any, Detection.sequence_id) == sequence_id).values(sequence_id=None)
    await session.exec(unlink)
    # Drop alert links for this sequence to avoid FK issues
    delete_stmt: Any = delete(AlertSequence).where(cast(Any, AlertSequence.sequence_id) == sequence_id)
    await session.exec(delete_stmt)
    # Delete the sequence
    await sequences.delete(sequence_id, commit=False)
    # Refresh affected alerts
    for aid in alert_ids:
        await refresh_alert_state(aid, session, alerts, commit=False)
    await session.commit()


@router.patch("/{sequence_id}/label", status_code=status.HTTP_200_OK, summary="Label the nature of the sequence")
async def label_sequence(
    payload: SequenceLabel,
    sequence_id: int = Path(..., gt=0),
    cameras: CameraCRUD = Depends(get_camera_crud),
    sequences: SequenceCRUD = Depends(get_sequence_crud),
    alerts: AlertCRUD = Depends(get_alert_crud),
    session: AsyncSession = Depends(get_session),
    token_payload: TokenPayload = Security(get_jwt, scopes=[UserRole.ADMIN, UserRole.AGENT]),
) -> Sequence:
    telemetry_client.capture(token_payload.sub, event="sequence-label", properties={"sequence_id": sequence_id})
    sequence = cast(Sequence, await sequences.get(sequence_id, strict=True))

    if not token_payload.is_admin:
        await verify_org_rights(token_payload.organization_id, sequence.camera_id, cameras)

    previous_label = sequence.is_wildfire
    updated = await sequences.update(sequence_id, payload, commit=False)

    # Reverting a non-wildfire label: re-run cone matching. The sequence keeps its lonely alert
    # until the matching merges it into an overlapping one, so it is never left without an alert.
    # Unvalidated or cone-less sequences are skipped by the matching and keep their alert as-is.
    if (
        payload.is_wildfire == AnnotationType.WILDFIRE_SMOKE
        and previous_label is not None
        and previous_label != AnnotationType.WILDFIRE_SMOKE
    ):
        camera = cast(Camera, await cameras.get(sequence.camera_id, strict=True))
        async with _organization_alert_lock(camera.organization_id):
            await _attach_sequence_to_alert(
                updated, camera, cameras, sequences, alerts, anchor_on_sequence=True, commit=False
            )
            await session.commit()
        return updated

    if payload.is_wildfire is None or payload.is_wildfire == AnnotationType.WILDFIRE_SMOKE:
        await session.commit()
        return updated

    alert_ids_res = await session.exec(select(AlertSequence.alert_id).where(AlertSequence.sequence_id == sequence_id))
    alert_ids = list(alert_ids_res.all())

    # If the sequence is the only one in all of its alerts, leave them as-is —
    # detaching and recreating would just churn the alert id for no benefit.
    if alert_ids:
        siblings_stmt: Any = (
            select(AlertSequence.sequence_id)
            .where(cast(Any, AlertSequence.alert_id).in_(alert_ids))
            .where(AlertSequence.sequence_id != sequence_id)
            .limit(1)
        )
        siblings_res = await session.exec(siblings_stmt)
        if siblings_res.first() is None:
            await session.commit()
            return updated

        delete_links: Any = delete(AlertSequence).where(cast(Any, AlertSequence.sequence_id) == sequence_id)
        await session.exec(delete_links)
        for aid in alert_ids:
            await refresh_alert_state(aid, session, alerts, commit=False)

    # Create a fresh alert for this sequence alone
    camera = cast(Camera, await cameras.get(sequence.camera_id, strict=True))
    new_alert = await alerts.create(
        AlertCreate(
            organization_id=camera.organization_id,
            started_at=sequence.started_at,
            last_seen_at=sequence.last_seen_at,
            lat=None,
            lon=None,
        ),
        commit=False,
    )
    session.add(AlertSequence(alert_id=new_alert.id, sequence_id=sequence_id))
    await session.commit()

    return updated
