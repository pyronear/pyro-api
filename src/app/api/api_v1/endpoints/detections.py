# Copyright (C) 2024-2026, Pyronear.

# This program is licensed under the Apache License 2.0.
# See LICENSE or go to <https://www.apache.org/licenses/LICENSE-2.0> for full license details.


import itertools
import logging
import re
from ast import literal_eval
from datetime import datetime, timedelta
from typing import AbstractSet, Any, Dict, List, Optional, Set, Tuple, Union, cast

import anyio
from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Path,
    Query,
    Response,
    Security,
    UploadFile,
    status,
)
from sqlalchemy import update
from sqlmodel import delete, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.api.dependencies import (
    get_camera_crud,
    get_detection_crud,
    get_jwt,
    get_pose_crud,
    get_sequence_crud,
)
from app.core.config import settings
from app.core.time import to_utc_naive, utcnow
from app.crud import AlertCRUD, CameraCRUD, DetectionCRUD, PoseCRUD, SequenceCRUD
from app.models import (
    TEMPORAL_SCORE_SOURCE_ENGINE,
    Alert,
    AlertSequence,
    AlertShare,
    Camera,
    Detection,
    Pose,
    Role,
    Sequence,
    UserRole,
)
from app.schemas.alerts import AlertCreate, AlertUpdate
from app.schemas.detections import (
    BOX_PATTERN,
    BOXES_PATTERN,
    EMPTY_BBOXES,
    FLOAT_PATTERN,
    MAX_WINDOWS_STR_LENGTH,
    SCORES_PATTERN,
    WINDOW_BBOX_TOLERANCE,
    WINDOW_PATTERN,
    WINDOWS_PATTERN,
    DetectionCreate,
    DetectionRead,
    DetectionSequence,
    DetectionUrl,
)
from app.schemas.login import TokenPayload
from app.schemas.sequences import SequenceUpdate
from app.services.cones import resolve_cone
from app.services.images import delete_objects, delete_unreferenced_crop, delete_unreferenced_image
from app.services.overlap import compute_overlap_async, haversine_km
from app.services.sequence_confidence import max_conf_from_bboxes
from app.services.storage import s3_service, upload_file
from app.services.telemetry import telemetry_client

logger = logging.getLogger("uvicorn.error")

router = APIRouter()


def _extract_bbox_strings(bboxes: str) -> List[str]:
    return [match.group(0) for match in re.finditer(BOX_PATTERN, bboxes)]


def _bbox_list_to_str(bboxes: List[str]) -> str:
    return f"[{','.join(bboxes)}]"


def _parse_bbox(bbox_str: str) -> Tuple[float, float, float, float, float]:
    try:
        bbox = literal_eval(bbox_str)
    except (SyntaxError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid bbox format.") from exc
    if not isinstance(bbox, tuple) or len(bbox) != 5:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid bbox format.")
    return cast(Tuple[float, float, float, float, float], bbox)


async def _upload_detection_media(
    file: UploadFile,
    crops: List[UploadFile],
    native_crops: List[UploadFile],
    bbox_count: int,
    organization_id: int,
    camera_id: int,
) -> Tuple[str, List[Optional[str]], List[Optional[str]]]:
    bucket_key: Optional[str] = None
    crop_bucket_keys: List[Optional[str]] = [None] * bbox_count
    native_crop_bucket_keys: List[Optional[str]] = [None] * bbox_count
    uploaded_keys: List[str] = []

    async def _upload_frame() -> None:
        nonlocal bucket_key
        key = await upload_file(file, organization_id, camera_id)
        uploaded_keys.append(key)
        bucket_key = key

    async def _upload_crop(idx: int, crop: UploadFile) -> None:
        # Prefix with the bbox index so byte-identical crops in the same request still get
        # distinct keys. Two requests in the same second can still share one: see delete_unreferenced_crop.
        key = await upload_file(crop, organization_id, camera_id, key_prefix=f"crop_{idx}_")
        uploaded_keys.append(key)
        crop_bucket_keys[idx] = key

    async def _upload_native_crop(idx: int, native_crop: UploadFile) -> None:
        key = await upload_file(native_crop, organization_id, camera_id, key_prefix=f"native_crop_{idx}_")
        uploaded_keys.append(key)
        native_crop_bucket_keys[idx] = key

    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(_upload_frame)
            for idx, crop in enumerate(crops):
                tg.start_soon(_upload_crop, idx, crop)
            for idx, native_crop in enumerate(native_crops):
                tg.start_soon(_upload_native_crop, idx, native_crop)
    except BaseException as exc:
        if uploaded_keys:
            with anyio.CancelScope(shield=True):
                await delete_objects(organization_id, uploaded_keys)
        if isinstance(exc, BaseExceptionGroup):
            for sub_exc in exc.exceptions:
                if isinstance(sub_exc, HTTPException):
                    raise sub_exc from exc
        raise

    return cast(str, bucket_key), crop_bucket_keys, native_crop_bucket_keys


def _bboxes_overlap(
    left: Tuple[float, float, float, float, float],
    right: Tuple[float, float, float, float, float],
    tolerance: float = 0.0,
) -> bool:
    # A negative intersection is a gap: allow up to `tolerance` (relative coords) per axis
    # so a plume whose bbox drifts between frames still matches its sequence.
    lx_min, ly_min, lx_max, ly_max, _ = left
    rx_min, ry_min, rx_max, ry_max, _ = right
    inter_w = min(lx_max, rx_max) - max(lx_min, rx_min)
    inter_h = min(ly_max, ry_max) - max(ly_min, ry_min)
    return inter_w > -tolerance and inter_h > -tolerance


def _bbox_match_score(
    seq_bbox: Tuple[float, float, float, float, float],
    det_bbox: Tuple[float, float, float, float, float],
) -> float:
    # IoU minus the squared distance between the centers, in squared diagonals of the new box.
    # The distance ranks boxes matched only through the tolerance gap (IoU 0). Its unit is the new
    # box, the same for every candidate: with the box enclosing both (DIoU) the unit grows next to a
    # plume-wide box, which would then outrank a small smoke's own neighbouring box.
    sx_min, sy_min, sx_max, sy_max, _ = seq_bbox
    dx_min, dy_min, dx_max, dy_max, _ = det_bbox
    inter_w = min(sx_max, dx_max) - max(sx_min, dx_min)
    inter_h = min(sy_max, dy_max) - max(sy_min, dy_min)
    # Two gaps would multiply into a positive area
    inter = inter_w * inter_h if inter_w > 0 and inter_h > 0 else 0.0
    union = (sx_max - sx_min) * (sy_max - sy_min) + (dx_max - dx_min) * (dy_max - dy_min) - inter
    iou = inter / union if union > 0 else 0.0
    center_gap2 = ((sx_min + sx_max - dx_min - dx_max) ** 2 + (sy_min + sy_max - dy_min - dy_max) ** 2) / 4
    diagonal2 = (dx_max - dx_min) ** 2 + (dy_max - dy_min) ** 2
    return iou - center_gap2 / diagonal2 if diagonal2 > 0 else iou


def _best_matching_sequence(
    candidates: List[Tuple[Sequence, Tuple[float, float, float, float, float]]],
    det_bbox: Tuple[float, float, float, float, float],
) -> Optional[Sequence]:
    # Among the candidates within tolerance (most recent first), the one whose last real bbox
    # matches best. Best match, not first match: see #662.
    best: Optional[Tuple[Sequence, float]] = None
    for seq, seq_bbox in candidates:
        if not _bboxes_overlap(seq_bbox, det_bbox, settings.SEQUENCE_BBOX_TOLERANCE):
            continue
        score = _bbox_match_score(seq_bbox, det_bbox)
        # Strict: on an exact tie the most recent sequence keeps the box, as first-match did
        if best is None or score > best[1]:
            best = (seq, score)
    return best[0] if best is not None else None


async def _get_continuity_sequences(
    sequences: SequenceCRUD,
    camera_id: int,
    pose_id: int,
) -> List[Sequence]:
    """Sequences of the pose seen recently enough for an unmatched frame to be attached to them."""
    return await sequences.fetch_all(
        filters=[("camera_id", camera_id), ("pose_id", pose_id)],
        inequality_pair=(
            "last_seen_at",
            ">",
            utcnow() - timedelta(seconds=settings.SEQUENCE_CONTINUITY_SECONDS),
        ),
    )


async def _create_continuity_detection(
    detections: DetectionCRUD,
    camera_id: int,
    pose_id: int,
    bucket_key: str,
    sequence_id: int,
    recorded_at: datetime,
) -> Detection:
    """Attach a frame to a sequence whose object was not detected on it (empty bbox).

    Continuity rows keep the sequence's frame timeline gapless for the temporal model.
    They never refresh last_seen_at nor max_conf: the sequence's lifetime and confidence
    track real evidence only.
    """
    return await detections.create(
        DetectionCreate(
            camera_id=camera_id,
            pose_id=pose_id,
            bucket_key=bucket_key,
            bbox=EMPTY_BBOXES,
            sequence_id=sequence_id,
            recorded_at=recorded_at,
        ),
        commit=False,
    )


async def _attach_continuity_detections(
    detections: DetectionCRUD,
    sequences: SequenceCRUD,
    continuity_sequences: List[Sequence],
    camera_id: int,
    pose_id: int,
    bucket_key: str,
    recorded_at: datetime,
    skip_sequence_ids: AbstractSet[int] = frozenset(),
) -> List[Detection]:
    """Attach the frame as a continuity row to every given sequence not already covered.

    Each touched sequence is re-enqueued for validation: its frame set changed even though
    no real evidence was added.
    """
    created: List[Detection] = []
    for seq in continuity_sequences:
        if seq.id in skip_sequence_ids:
            continue
        created.append(
            await _create_continuity_detection(detections, camera_id, pose_id, bucket_key, seq.id, recorded_at)
        )
        await sequences.enqueue_validation(seq.id)
    return created


async def _get_camera_by_id(
    camera: Camera,
    cameras: CameraCRUD,
    sequence_camera_id: int,
) -> Dict[int, Camera]:
    org_cameras = await cameras.fetch_all(filters=("organization_id", camera.organization_id))
    camera_by_id = {cam.id: cam for cam in org_cameras}
    if sequence_camera_id not in camera_by_id:
        camera_by_id[sequence_camera_id] = camera
    return camera_by_id


async def _get_recent_sequences(
    sequences: SequenceCRUD,
    camera_ids: List[int],
    sequence_: Sequence,
    anchor_on_sequence: bool = False,
) -> List[Sequence]:
    relaxation = timedelta(seconds=settings.SEQUENCE_RELAXATION_SECONDS)
    # Anchoring on the sequence's own window lets a late relabel still find its neighbours
    anchor = sequence_.started_at if anchor_on_sequence else utcnow()
    recent_sequences = await sequences.fetch_all(
        in_pair=("camera_id", camera_ids),
        inequality_pair=("last_seen_at", ">", anchor - relaxation),
    )
    if anchor_on_sequence:
        recent_sequences = [seq for seq in recent_sequences if seq.started_at <= sequence_.last_seen_at + relaxation]
    if all(seq.id != sequence_.id for seq in recent_sequences):
        recent_sequences.append(sequence_)
    return recent_sequences


def _build_overlap_records(
    recent_sequences: List[Sequence],
    camera_by_id: Dict[int, Camera],
) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    for seq in recent_sequences:
        cam = camera_by_id.get(seq.camera_id)
        if cam is None or seq.sequence_azimuth is None or seq.cone_angle is None:
            continue
        # Only validated sequences are eligible for triangulation (as target or partner).
        if not seq.is_validated:
            continue
        records.append({
            "id": int(seq.id),
            "pose_id": seq.pose_id,
            "lat": float(cam.lat),
            "lon": float(cam.lon),
            "sequence_azimuth": float(seq.sequence_azimuth),
            "cone_angle": float(seq.cone_angle),
            "is_wildfire": seq.is_wildfire,
            "started_at": seq.started_at,
            "last_seen_at": seq.last_seen_at,
        })
    return records


async def _resolve_groups_and_locations(
    records: List[Dict[str, Any]],
    sequence_id: int,
) -> Optional[Tuple[List[Tuple[int, ...]], Dict[Tuple[int, ...], Optional[Tuple[float, float]]]]]:
    if not records:
        return None
    result = await compute_overlap_async(records)
    row = next((row for row in result if row["id"] == int(sequence_id)), None)
    if row is None:
        return None
    groups = [tuple(g) for g in row["event_groups"]]
    locations = row.get("event_smoke_locations", [])
    group_locations: Dict[Tuple[int, ...], Optional[Tuple[float, float]]] = {}
    for idx, group in enumerate(groups):
        group_locations[group] = locations[idx] if idx < len(locations) else None
    return groups, group_locations


async def _fetch_alert_mapping(session: AsyncSession, seq_ids: List[int]) -> Dict[int, Set[int]]:
    mapping: Dict[int, Set[int]] = {}
    if not seq_ids:
        return mapping
    stmt: Any = select(AlertSequence.alert_id, AlertSequence.sequence_id).where(
        AlertSequence.sequence_id.in_(seq_ids)  # type: ignore[attr-defined]
    )
    res = await session.exec(stmt)
    for aid, sid in res:
        mapping.setdefault(int(sid), set()).add(int(aid))
    return mapping


def _group_time_bounds(
    group: Tuple[int, ...],
    seq_by_id: Dict[int, Sequence],
) -> Tuple[datetime, datetime]:
    start_at = min(seq_by_id[int(sid)].started_at for sid in group if int(sid) in seq_by_id)
    last_seen_at = max(seq_by_id[int(sid)].last_seen_at for sid in group if int(sid) in seq_by_id)
    return start_at, last_seen_at


def _collect_existing_alert_ids(group: Tuple[int, ...], mapping: Dict[int, Set[int]]) -> Set[int]:
    return {aid for sid in group for aid in mapping.get(int(sid), set())}


async def _maybe_update_alert(
    alerts: AlertCRUD,
    target_alert_id: int,
    location: Optional[Tuple[float, float]],
    start_at: datetime,
    last_seen_at: datetime,
) -> None:
    current_alert = cast(Alert, await alerts.get(target_alert_id, strict=True))
    new_start_at = min(start_at, current_alert.started_at) if current_alert.started_at else start_at
    new_last_seen = max(last_seen_at, current_alert.last_seen_at) if current_alert.last_seen_at else last_seen_at
    # A location-less group (e.g. same-mast only) still widens the time bounds but must
    # not erase a location the alert already has.
    lat, lon = location if location is not None else (current_alert.lat, current_alert.lon)
    if (
        (location is not None and (current_alert.lat is None or current_alert.lon is None))
        or (current_alert.started_at is None or new_start_at < current_alert.started_at)
        or (current_alert.last_seen_at is None or new_last_seen > current_alert.last_seen_at)
    ):
        await alerts.update(
            target_alert_id,
            AlertUpdate(lat=lat, lon=lon, started_at=new_start_at, last_seen_at=new_last_seen),
            commit=False,
        )


async def _filter_candidate_alert_ids(
    existing_alert_ids: Set[int],
    location: Optional[Tuple[float, float]],
    alerts: AlertCRUD,
) -> Set[int]:
    if location is None or not existing_alert_ids:
        return existing_alert_ids
    kept: Set[int] = set()
    for aid in existing_alert_ids:
        alert = cast(Alert, await alerts.get(aid, strict=True))
        if alert.lat is None or alert.lon is None:
            kept.add(aid)
            continue
        if haversine_km(location[0], location[1], alert.lat, alert.lon) <= settings.ALERT_MERGE_MAX_DISTANCE_KM:
            kept.add(aid)
    return kept


async def _merge_alerts(
    target_alert_id: int,
    absorbed_ids: Set[int],
    alerts: AlertCRUD,
    queued_links: Optional[List[AlertSequence]] = None,
) -> None:
    """Absorb duplicate alerts into the target: relink their sequences, widen the target's
    time bounds, inherit a location if the target has none, then delete the absorbed rows."""
    session = alerts.session
    target = cast(Alert, await alerts.get(target_alert_id, strict=True))
    absorbed = sorted(await alerts.get_in(list(absorbed_ids), "id"), key=lambda a: a.id)

    links_stmt: Any = select(AlertSequence).where(
        AlertSequence.alert_id.in_([target_alert_id, *absorbed_ids])  # type: ignore[attr-defined]
    )
    links = (await session.exec(links_stmt)).all()
    target_seq_ids = {link.sequence_id for link in links if link.alert_id == target_alert_id}
    # Links to the target queued by the caller but not committed yet count as existing,
    # otherwise relinking would insert the same composite key twice.
    target_seq_ids |= {link.sequence_id for link in queued_links or [] if link.alert_id == target_alert_id}
    for link in links:
        if link.alert_id == target_alert_id or link.sequence_id in target_seq_ids:
            continue
        target_seq_ids.add(link.sequence_id)
        session.add(AlertSequence(alert_id=target_alert_id, sequence_id=link.sequence_id))

    target.started_at = min([target.started_at, *[a.started_at for a in absorbed]])
    target.last_seen_at = max([target.last_seen_at, *[a.last_seen_at for a in absorbed]])
    if target.lat is None or target.lon is None:
        located = next((a for a in absorbed if a.lat is not None and a.lon is not None), None)
        if located is not None:
            target.lat = located.lat
            target.lon = located.lon
    session.add(target)

    delete_links_stmt: Any = delete(AlertSequence).where(cast(Any, AlertSequence.alert_id).in_(list(absorbed_ids)))
    await session.exec(delete_links_stmt)
    # Public links follow the merge, otherwise a link sent just before it would die with the absorbed alert
    repoint_shares_stmt: Any = (
        update(AlertShare)
        .where(cast(Any, AlertShare.alert_id).in_(list(absorbed_ids)))
        .values(alert_id=target_alert_id)
    )
    await session.exec(repoint_shares_stmt)
    delete_alerts_stmt: Any = delete(Alert).where(cast(Any, Alert.id).in_(list(absorbed_ids)))
    await session.exec(delete_alerts_stmt)
    await session.flush()


def _rewrite_after_merge(
    mapping: Dict[int, Set[int]],
    to_link: List[AlertSequence],
    absorbed_ids: Set[int],
    target_alert_id: int,
) -> None:
    """Point in-memory attach state at the merge survivor so later groups neither reference
    deleted alerts nor duplicate links the merge already created."""
    kept: List[AlertSequence] = []
    seen: Set[Tuple[int, int]] = set()
    for link in to_link:
        if link.alert_id in absorbed_ids:
            if target_alert_id in mapping.get(link.sequence_id, set()):
                # The merge relinked this sequence (or a link is already queued): drop it.
                continue
            link.alert_id = target_alert_id
        pair = (link.alert_id, link.sequence_id)
        if pair in seen:
            continue
        seen.add(pair)
        kept.append(link)
    to_link[:] = kept
    for alert_ids in mapping.values():
        if alert_ids & absorbed_ids:
            alert_ids -= absorbed_ids
            alert_ids.add(target_alert_id)


async def _candidates_are_one_event(candidates: Set[int], alerts: AlertCRUD) -> bool:
    """Whether every located candidate sits within the merge radius of the others.

    A location-less group passes the distance filter against every candidate, so on its
    own it says nothing about which distant alerts are the same event — e.g. two cameras
    on one mast can each watch a different fire along the same bearing."""
    located = []
    for aid in candidates:
        alert = cast(Alert, await alerts.get(aid, strict=True))
        if alert.lat is not None and alert.lon is not None:
            located.append((alert.lat, alert.lon))
    return all(
        haversine_km(lat1, lon1, lat2, lon2) <= settings.ALERT_MERGE_MAX_DISTANCE_KM
        for (lat1, lon1), (lat2, lon2) in itertools.combinations(located, 2)
    )


async def _get_or_create_alert_id(
    existing_alert_ids: Set[int],
    location: Optional[Tuple[float, float]],
    organization_id: int,
    start_at: datetime,
    last_seen_at: datetime,
    alerts: AlertCRUD,
    queued_links: Optional[List[AlertSequence]] = None,
) -> Tuple[int, Set[int]]:
    """Pick the alert a group belongs to, merging duplicates when the group's sequences
    span several compatible alerts. Returns the target alert id and the absorbed ids."""
    candidates = await _filter_candidate_alert_ids(existing_alert_ids, location, alerts)
    if candidates:
        target_alert_id = min(candidates)
        absorbed_ids = set(candidates) - {target_alert_id}
        if absorbed_ids and location is None and not await _candidates_are_one_event(candidates, alerts):
            # Without a triangulated location, a group bridging distant alerts is not
            # merge evidence: link to the oldest one and leave the others alive.
            absorbed_ids = set()
        if absorbed_ids:
            await _merge_alerts(target_alert_id, absorbed_ids, alerts, queued_links)
        await _maybe_update_alert(alerts, target_alert_id, location, start_at, last_seen_at)
        return target_alert_id, absorbed_ids
    alert = await alerts.create(
        AlertCreate(
            organization_id=organization_id,
            lat=location[0] if isinstance(location, tuple) else None,
            lon=location[1] if isinstance(location, tuple) else None,
            started_at=start_at,
            last_seen_at=last_seen_at,
        ),
        commit=False,
    )
    return alert.id, set()


def _build_links_for_group(
    group: Tuple[int, ...],
    target_alert_id: int,
    mapping: Dict[int, Set[int]],
) -> List[AlertSequence]:
    links: List[AlertSequence] = []
    for sid in group:
        sid_int = int(sid)
        if target_alert_id in mapping.get(sid_int, set()):
            continue
        mapping.setdefault(sid_int, set()).add(target_alert_id)
        links.append(AlertSequence(alert_id=target_alert_id, sequence_id=sid_int))
    return links


async def _attach_sequence_to_alert(
    sequence_: Sequence,
    camera: Camera,
    cameras: CameraCRUD,
    sequences: SequenceCRUD,
    alerts: AlertCRUD,
    anchor_on_sequence: bool = False,
    *,
    commit: bool = True,
) -> Optional[int]:
    """Assign the given sequence to an alert based on cone/time overlap."""
    camera_by_id = await _get_camera_by_id(camera, cameras, sequence_.camera_id)

    # Fetch recent sequences for the organization based on recency of last_seen_at
    recent_sequences = await _get_recent_sequences(sequences, list(camera_by_id.keys()), sequence_, anchor_on_sequence)

    # Build records for overlap computation
    records = _build_overlap_records(recent_sequences, camera_by_id)
    resolved = await _resolve_groups_and_locations(records, int(sequence_.id))
    if resolved is None:
        return None
    groups, group_locations = resolved

    seq_by_id = {seq.id: seq for seq in recent_sequences}
    seq_ids = list(seq_by_id.keys())

    # Existing alert links
    session = sequences.session
    mapping = await _fetch_alert_mapping(session, seq_ids)

    to_link: List[AlertSequence] = []
    alert_id: Optional[int] = None

    for g in groups:
        location = group_locations.get(g)
        start_at, last_seen_at = _group_time_bounds(g, seq_by_id)
        existing_alert_ids = _collect_existing_alert_ids(g, mapping)
        target_alert_id, absorbed_ids = await _get_or_create_alert_id(
            existing_alert_ids,
            location,
            camera.organization_id,
            start_at,
            last_seen_at,
            alerts,
            queued_links=to_link,
        )
        if absorbed_ids:
            _rewrite_after_merge(mapping, to_link, absorbed_ids, target_alert_id)
        if int(sequence_.id) in g:
            alert_id = target_alert_id
        to_link.extend(_build_links_for_group(g, target_alert_id, mapping))

    if to_link:
        session.add_all(to_link)
    if commit:
        await session.commit()
    else:
        await session.flush()

    return alert_id


@router.post(
    "/",
    status_code=status.HTTP_201_CREATED,
    summary="Register a new wildfire detection",
    # The return annotation is not a valid response-model type (a 204 Response is returned
    # for an empty frame extending no sequence), so the model is declared explicitly.
    response_model=DetectionRead,
)
async def create_detection(
    bboxes: str = Form(
        ...,
        description="string representation of list of detection localizations, each represented as a tuple of relative coords (max 3 decimals) in order: xmin, ymin, xmax, ymax, conf",
        pattern=BOXES_PATTERN,
        min_length=2,
        max_length=settings.MAX_BBOX_STR_LENGTH,
    ),
    pose_id: int = Form(..., gt=0, description="pose id of the detection"),
    recorded_at: Optional[datetime] = Form(
        None,
        description=(
            "Timestamp of when the image was captured by the engine. Timezone-aware values are "
            "converted to UTC; naive values are assumed UTC. Defaults to server now if omitted."
        ),
    ),
    temporal_model_scores: Optional[str] = Form(
        None,
        pattern=SCORES_PATTERN,
        max_length=settings.MAX_BBOX_STR_LENGTH,
        description=(
            "string representation of the list of smoke probabilities (max 3 decimals) from the temporal model "
            "run on the device, one per bbox in the same order. When given, the API applies its own threshold "
            "to them instead of scoring the sequences itself."
        ),
    ),
    native_crop_windows: Optional[str] = Form(
        None,
        pattern=WINDOWS_PATTERN,
        max_length=MAX_WINDOWS_STR_LENGTH,
        description=(
            "string representation of the list of native crop positions in the full frame, as relative "
            "coordinates in order xmin, ymin, xmax, ymax (max 6 decimals), one per bbox in the same order"
        ),
        json_schema_extra={"examples": ["[(0.25,0.3,0.583333,0.633333)]"]},
    ),
    shift_x: Optional[float] = Form(
        None,
        ge=-1,
        le=1,
        description=(
            "camera shift measured on the device: horizontal offset of the frame from the reference image of the "
            "pose, relative to the frame width. Given with shift_y and shift_score. "
            "Stored on the detections of the boxes, not on continuity rows."
        ),
    ),
    shift_y: Optional[float] = Form(
        None, ge=-1, le=1, description="vertical offset of the camera shift, relative to the frame height"
    ),
    shift_score: Optional[float] = Form(
        None, ge=-1, le=1, description="registration score of the camera shift (correlation, not a probability)"
    ),
    shift_reference: Optional[str] = Form(
        None,
        max_length=100,
        description=(
            "bucket key of the reference image of the pose the camera shift was measured from "
            "(`reference_image` of the pose), so shifts stay readable after a recalibration"
        ),
    ),
    file: UploadFile = File(..., alias="file"),
    crop_files: Optional[List[UploadFile]] = File(None, alias="crop"),
    native_crop_files: Optional[List[UploadFile]] = File(
        None,
        alias="native_crop",
        description=(
            "regions of the camera frame at its native resolution (not downscaled like `file`), "
            "one per bbox in the same order, each located by its entry in `native_crop_windows`"
        ),
    ),
    detections: DetectionCRUD = Depends(get_detection_crud),
    sequences: SequenceCRUD = Depends(get_sequence_crud),
    cameras: CameraCRUD = Depends(get_camera_crud),
    poses: PoseCRUD = Depends(get_pose_crud),
    token_payload: TokenPayload = Security(get_jwt, scopes=[Role.CAMERA]),
) -> Union[Detection, Response]:
    telemetry_client.capture(f"camera|{token_payload.sub}", event="detections-create")

    # The Form regex already constrains the format; parse to validate coordinate ordering on
    # every box (an empty list parses to no box at all and is a valid frame with no detection).
    bbox_strings = _extract_bbox_strings(bboxes)
    # The length limit of the form field only stops 6 boxes written with every decimal
    if len(bbox_strings) > settings.MAX_BOXES_PER_DETECTION:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"A detection holds at most {settings.MAX_BOXES_PER_DETECTION} bboxes.",
        )
    if any(box[0] >= box[2] or box[1] >= box[3] for box in map(_parse_bbox, bbox_strings)):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="xmin & ymin are expected to be respectively smaller than xmax & ymax",
        )

    # Authorize before any S3 upload to avoid orphan objects on 403
    pose = cast(Pose, await poses.get(pose_id, strict=True))
    if pose.camera_id != token_payload.sub:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access forbidden.")
    if not pose.active:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Pose is not active.")

    # Validate crop/bbox alignment before any S3 upload to avoid orphan objects.
    # Each crop frames a single object, so there must be exactly one crop per bbox (or none at all).
    crops = crop_files or []
    if crops and len(crops) != len(bbox_strings):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Number of crops must match the number of bboxes.",
        )
    # Same alignment rule for native crops, each with the window locating it in the full frame.
    native_crops = native_crop_files or []
    windows: List[Tuple[str, ...]] = re.findall(WINDOW_PATTERN, native_crop_windows or "")
    if len(native_crops) != len(windows) or (native_crops and len(native_crops) != len(bbox_strings)):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Number of native crops and of native crop windows must match the number of bboxes.",
        )
    if any(float(w[0]) >= float(w[2]) or float(w[1]) >= float(w[3]) for w in windows):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="xmin & ymin of a native crop window are expected to be respectively smaller than xmax & ymax",
        )
    # A window that does not hold its bbox (wrong window, crops in another order) would misplace the
    # labels at retraining without any error. `windows` is empty when no native crop is sent.
    for box, window in zip(map(_parse_bbox, bbox_strings), windows, strict=False):
        xmin, ymin, xmax, ymax = map(float, window)
        if (
            box[0] < xmin - WINDOW_BBOX_TOLERANCE
            or box[1] < ymin - WINDOW_BBOX_TOLERANCE
            or box[2] > xmax + WINDOW_BBOX_TOLERANCE
            or box[3] > ymax + WINDOW_BBOX_TOLERANCE
        ):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="A native crop window is expected to contain its bbox.",
            )
    if any((native_crop.size or 0) > settings.MAX_NATIVE_CROP_BYTES for native_crop in native_crops):
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=f"A native crop is at most {settings.MAX_NATIVE_CROP_BYTES} bytes.",
        )
    # Same alignment rule for the device's temporal scores: one per bbox.
    scores: Optional[List[float]] = None
    if temporal_model_scores is not None:
        scores = [float(value) for value in re.findall(FLOAT_PATTERN, temporal_model_scores)]
        if len(scores) != len(bbox_strings):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Number of temporal model scores must match the number of bboxes.",
            )

    shift = (shift_x, shift_y, shift_score, shift_reference)
    if None in shift and any(value is not None for value in shift):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="shift_x, shift_y, shift_score and shift_reference must be given together.",
        )
    # Pose images of a camera are stored under its id: a camera cannot cite (and keep) another camera's images
    if shift_reference is not None and not shift_reference.startswith(f"{token_payload.sub}-"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="shift_reference is not an image of this camera."
        )

    # The engine may report when the image was actually captured; fall back to now when it doesn't.
    # This is the event time the platform displays, and it sets the sequence's started_at; liveness
    # gates (last_seen_at, continuity) still key on created_at, the monotonic server clock. Aware
    # timestamps are normalized to UTC, naive ones are assumed UTC, and all rows from a single
    # upload share the same capture time.
    effective_recorded_at = to_utc_naive(recorded_at) if recorded_at is not None else utcnow()

    # Frame with no detection: it only matters as continuity for recently-seen sequences of
    # the pose. Without one, store nothing at all — empty frames must never seed a sequence
    # (the historical placeholder bboxes did, creating phantom sequences).
    if not bbox_strings:
        continuity_sequences = await _get_continuity_sequences(sequences, token_payload.sub, pose_id)
        if not continuity_sequences:
            return Response(status_code=status.HTTP_204_NO_CONTENT)
        bucket_key = await upload_file(file, token_payload.organization_id, token_payload.sub)
        await sequences.lock_pose(pose_id)
        # Uploading and waiting may change which sequences still need continuity.
        continuity_sequences = await _get_continuity_sequences(sequences, token_payload.sub, pose_id)
        if not continuity_sequences:
            return Response(status_code=status.HTTP_204_NO_CONTENT)
        continuity_dets = await _attach_continuity_detections(
            detections, sequences, continuity_sequences, token_payload.sub, pose_id, bucket_key, effective_recorded_at
        )
        await detections.session.commit()
        return DetectionRead(**continuity_dets[0].model_dump())

    # Upload media concurrently; clean up any already-uploaded objects if one upload fails.
    bucket_key, crop_bucket_keys, native_crop_bucket_keys = await _upload_detection_media(
        file,
        crops,
        native_crops,
        len(bbox_strings),
        token_payload.organization_id,
        token_payload.sub,
    )

    # Keep media I/O outside the lock; serialize matching and every write for this pose.
    await sequences.lock_pose(pose_id)
    created: List[Detection] = []
    camera = cast(Camera, await cameras.get(token_payload.sub, strict=True))
    # sequences touched by this request, to mark due for validation (DB-backed queue).
    affected_sequences: Set[int] = set()

    for idx, bbox_str in enumerate(bbox_strings):
        single_bboxes = _bbox_list_to_str([bbox_str])
        other_bbox_strings = bbox_strings[:idx] + bbox_strings[idx + 1 :]
        others_bboxes = _bbox_list_to_str(other_bbox_strings) if other_bbox_strings else None
        det = await detections.create(
            DetectionCreate(
                camera_id=token_payload.sub,
                pose_id=pose_id,
                bucket_key=bucket_key,
                crop_bucket_key=crop_bucket_keys[idx],
                native_crop_bucket_key=native_crop_bucket_keys[idx],
                native_crop_window=f"({','.join(windows[idx])})" if windows else None,
                bbox=single_bboxes,
                others_bboxes=others_bboxes,
                recorded_at=effective_recorded_at,
                shift_x=shift_x,
                shift_y=shift_y,
                shift_score=shift_score,
                shift_reference=shift_reference,
            ),
            commit=False,
        )

        det_bbox = _parse_bbox(bbox_str)
        device_score = scores[idx] if scores is not None else None
        # Sequence handling
        # Check if there is a sequence that was seen recently
        candidate_sequences = await sequences.fetch_all(
            filters=[("camera_id", token_payload.sub), ("pose_id", pose_id)],
            inequality_pair=(
                "last_seen_at",
                ">",
                utcnow() - timedelta(seconds=settings.SEQUENCE_RELAXATION_SECONDS),
            ),
            order_by="last_seen_at",
            order_desc=True,
        )
        latest_detections = await detections.get_latest_bboxes([seq.id for seq in candidate_sequences])
        candidate_bboxes: List[Tuple[Sequence, Tuple[float, float, float, float, float]]] = []
        for seq in candidate_sequences:
            latest = latest_detections.get(seq.id)
            bbox_strs = _extract_bbox_strings(latest.bbox) if latest is not None else []
            if bbox_strs:
                candidate_bboxes.append((seq, _parse_bbox(bbox_strs[0])))
        matched_sequence = _best_matching_sequence(candidate_bboxes, det_bbox)

        if matched_sequence is not None:
            await sequences.update(matched_sequence.id, SequenceUpdate(last_seen_at=det.created_at), commit=False)
            det = await detections.update(det.id, DetectionSequence(sequence_id=matched_sequence.id), commit=False)
            # Only the primary bbox tracks the sequence; siblings in others_bboxes are unrelated detections.
            det_max_conf = max_conf_from_bboxes(det.bbox)
            if det_max_conf is not None:
                await sequences.bump_max_conf(matched_sequence.id, det_max_conf)
            # A frame without a score (the device skipped its model on this frame) keeps the
            # previous device verdict: it is never reset to the API path.
            if device_score is not None:
                await sequences.set_temporal_score(
                    matched_sequence.id, device_score, api_version=TEMPORAL_SCORE_SOURCE_ENGINE
                )
            affected_sequences.add(matched_sequence.id)
        else:
            det_filters: List[tuple[str, Any]] = [
                ("camera_id", token_payload.sub),
                ("pose_id", pose_id),
                ("sequence_id", None),
            ]
            dets_ = await detections.fetch_all(
                filters=det_filters,
                inequality_pair=(
                    "created_at",
                    ">",
                    utcnow() - timedelta(seconds=settings.SEQUENCE_MIN_INTERVAL_SECONDS),
                ),
                order_by="created_at",
                order_desc=False,
            )
            overlapping_dets: List[Detection] = []
            for cand in dets_:
                cand_bbox_strs = _extract_bbox_strings(cand.bbox)
                if not cand_bbox_strs:
                    continue
                cand_bbox = _parse_bbox(cand_bbox_strs[0])
                if _bboxes_overlap(cand_bbox, det_bbox, settings.SEQUENCE_BBOX_TOLERANCE):
                    overlapping_dets.append(cand)

            if len(overlapping_dets) >= settings.SEQUENCE_MIN_INTERVAL_DETS:
                # First captured, not first inserted: a backlog flush can upload detections out of
                # capture order, and started_at is event time. created_at then id break the tie
                # (bboxes of one upload share the same recorded_at).
                first_det = min(overlapping_dets, key=lambda item: (item.recorded_at, item.created_at, item.id))
                cone_azimuth, cone_angle = resolve_cone(pose.azimuth, first_det.bbox, camera.angle_of_view)
                seq_max_conf = max_conf_from_bboxes(*[d.bbox for d in overlapping_dets])
                sequence_ = await sequences.create(
                    Sequence(
                        camera_id=token_payload.sub,
                        pose_id=pose_id,
                        camera_azimuth=pose.azimuth,
                        sequence_azimuth=cone_azimuth,
                        cone_angle=cone_angle,
                        started_at=first_det.recorded_at,
                        last_seen_at=det.created_at,
                        max_conf=seq_max_conf,
                    ),
                    commit=False,
                )
                for det_ in overlapping_dets:
                    updated = await detections.update(
                        det_.id, DetectionSequence(sequence_id=sequence_.id), commit=False
                    )
                    if det_.id == det.id:
                        det = updated
                if device_score is not None:
                    await sequences.set_temporal_score(
                        sequence_.id, device_score, api_version=TEMPORAL_SCORE_SOURCE_ENGINE
                    )
                affected_sequences.add(sequence_.id)

        created.append(det)

    # Continuity pass: a recently-seen sequence of this pose whose object was not detected on
    # this frame (no bbox matched it, e.g. one of two smokes faded) still gets the frame,
    # attached with an empty bbox, so its frame timeline stays gapless for the temporal model.
    # The helper enqueues validation itself, so these sequences stay out of affected_sequences.
    await _attach_continuity_detections(
        detections,
        sequences,
        await _get_continuity_sequences(sequences, token_payload.sub, pose_id),
        token_payload.sub,
        pose_id,
        bucket_key,
        effective_recorded_at,
        skip_sequence_ids=affected_sequences,
    )

    # Mark touched sequences due for validation (idempotent: one queue entry per sequence,
    # whichever uvicorn worker received the detection). The per-process validation worker
    # claims due sequences from the DB and runs the gated pipeline: triangulation and ALL
    # notification channels (webhooks, Telegram, Slack) fire only once validated. A score
    # computed on the device was stored above, so the worker skips its own model call.
    for seq_id in affected_sequences:
        await sequences.enqueue_validation(seq_id)

    # Detection rows, sequence membership/confidence and validation jobs become visible together.
    await detections.session.commit()

    first_det = cast(Detection, await detections.get(created[0].id, strict=True))
    return DetectionRead(**first_det.model_dump())


@router.get("/{detection_id}", status_code=status.HTTP_200_OK, summary="Fetch the information of a specific detection")
async def get_detection(
    detection_id: int = Path(..., gt=0),
    cameras: CameraCRUD = Depends(get_camera_crud),
    detections: DetectionCRUD = Depends(get_detection_crud),
    token_payload: TokenPayload = Security(get_jwt, scopes=[UserRole.ADMIN, UserRole.AGENT, UserRole.USER]),
) -> Detection:
    telemetry_client.capture(token_payload.sub, event="detections-get", properties={"detection_id": detection_id})
    detection = cast(Detection, await detections.get(detection_id, strict=True))

    if token_payload.is_admin:
        return detection

    camera = cast(Camera, await cameras.get(detection.camera_id, strict=True))
    if token_payload.organization_id != camera.organization_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access forbidden.")
    return DetectionRead(**detection.model_dump())


@router.get("/{detection_id}/url", status_code=200)
async def get_detection_url(
    detection_id: int = Path(..., gt=0),
    cameras: CameraCRUD = Depends(get_camera_crud),
    detections: DetectionCRUD = Depends(get_detection_crud),
    token_payload: TokenPayload = Security(get_jwt, scopes=[UserRole.ADMIN, UserRole.AGENT, UserRole.USER]),
) -> DetectionUrl:
    """Resolve the temporary media image URL"""
    telemetry_client.capture(token_payload.sub, event="detections-url", properties={"detection_id": detection_id})
    # Check in DB
    detection = cast(Detection, await detections.get(detection_id, strict=True))

    camera = cast(Camera, await cameras.get(detection.camera_id, strict=True))
    if not token_payload.is_admin and token_payload.organization_id != camera.organization_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access forbidden.")
    bucket = s3_service.get_bucket(s3_service.resolve_bucket_name(camera.organization_id))
    crop_url, native_crop_url = (
        bucket.get_public_url(key, verify_exists=False) if key else None
        for key in (detection.crop_bucket_key, detection.native_crop_bucket_key)
    )
    return DetectionUrl(
        url=bucket.get_public_url(detection.bucket_key, verify_exists=False),
        crop_url=crop_url,
        native_crop_url=native_crop_url,
    )


@router.get("/", status_code=status.HTTP_200_OK, summary="Fetch a page of detections")
async def fetch_detections(
    limit: int = Query(100, ge=1, le=500, description="Maximum number of detections to fetch"),
    offset: int = Query(0, ge=0, description="Number of detections to skip"),
    detections: DetectionCRUD = Depends(get_detection_crud),
    token_payload: TokenPayload = Security(get_jwt, scopes=[UserRole.ADMIN, UserRole.AGENT, UserRole.USER]),
) -> List[DetectionRead]:
    telemetry_client.capture(token_payload.sub, event="detections-fetch")
    return [
        DetectionRead(**elt.model_dump())
        for elt in await detections.fetch_page(
            organization_id=None if token_payload.is_admin else token_payload.organization_id,
            limit=limit,
            offset=offset,
        )
    ]


@router.delete("/{detection_id}", status_code=status.HTTP_200_OK, summary="Delete a detection")
async def delete_detection(
    detection_id: int = Path(..., gt=0),
    detections: DetectionCRUD = Depends(get_detection_crud),
    cameras: CameraCRUD = Depends(get_camera_crud),
    poses: PoseCRUD = Depends(get_pose_crud),
    token_payload: TokenPayload = Security(get_jwt, scopes=[UserRole.ADMIN]),
) -> None:
    telemetry_client.capture(token_payload.sub, event="detections-deletion", properties={"detection_id": detection_id})
    detection = cast(Detection, await detections.get(detection_id, strict=True))
    camera = cast(Camera, await cameras.get(detection.camera_id, strict=True))
    await detections.delete(detection_id)
    if detection.crop_bucket_key:
        await delete_unreferenced_crop(camera.organization_id, detection.crop_bucket_key, detections)
    if detection.native_crop_bucket_key:
        await delete_unreferenced_crop(
            camera.organization_id, detection.native_crop_bucket_key, detections, column="native_crop_bucket_key"
        )
    # The frame object is shared by every detection of the same upload (multi-bbox siblings,
    # continuity rows), and can back a last image or a pose image: only delete it once no row
    # references it.
    await delete_unreferenced_image(camera.organization_id, detection.bucket_key, cameras, poses, detections)
    if detection.shift_reference and detection.shift_reference != detection.bucket_key:
        await delete_unreferenced_image(camera.organization_id, detection.shift_reference, cameras, poses, detections)
