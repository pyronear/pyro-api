import asyncio
import hashlib
import io
from ast import literal_eval
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Union
from unittest.mock import AsyncMock, patch

import pytest  # type: ignore
from botocore.exceptions import ClientError, EndpointConnectionError
from fastapi import HTTPException, UploadFile
from httpx import AsyncClient
from sqlmodel import select, text
from sqlmodel.ext.asyncio.session import AsyncSession

from app.api.api_v1.endpoints import detections as detections_api
from app.api.api_v1.endpoints.detections import (
    _attach_sequence_to_alert,
    _bbox_match_score,
    _bboxes_overlap,
    _best_matching_sequence,
    _build_links_for_group,
    _build_overlap_records,
    _fetch_alert_mapping,
    _filter_candidate_alert_ids,
    _get_camera_by_id,
    _get_or_create_alert_id,
    _get_recent_sequences,
    _maybe_update_alert,
    _merge_alerts,
    _parse_bbox,
    _resolve_groups_and_locations,
    create_detection,
)
from app.api.api_v1.endpoints.sequences import label_sequence
from app.core.config import settings
from app.core.time import utcnow
from app.crud import AlertCRUD, CameraCRUD, DetectionCRUD, OrganizationCRUD, PoseCRUD, SequenceCRUD
from app.db import session_factory
from app.models import (
    TEMPORAL_SCORE_SOURCE_ENGINE,
    WINDOW_EXHAUSTED,
    Alert,
    AlertSequence,
    AnnotationType,
    Camera,
    Detection,
    Organization,
    Pose,
    Role,
    Sequence,
    Webhook,
)
from app.schemas.login import TokenPayload
from app.schemas.sequences import SequenceLabel
from app.services import validation as validation_service
from app.services.cones import resolve_cone
from app.services.slack import slack_client
from app.services.storage import s3_service
from app.services.telegram import telegram_client
from app.services.validation import process_next_due_validation


@pytest.mark.parametrize(
    ("user_idx", "cam_idx", "payload", "status_code", "status_detail", "repeat"),
    [
        (None, None, {"pose_id": 1, "bboxes": "[(0.6,0.6,0.7,0.7,0.6)]"}, 401, "Not authenticated", None),
        (0, None, {"pose_id": 1, "bboxes": "[(0.6,0.6,0.7,0.7,0.6)]"}, 403, "Incompatible token scope.", None),
        (1, None, {"pose_id": 1, "bboxes": "[(0.6,0.6,0.7,0.7,0.6)]"}, 403, "Incompatible token scope.", None),
        (2, None, {"pose_id": 1, "bboxes": "[(0.6,0.6,0.7,0.7,0.6)]"}, 403, "Incompatible token scope.", None),
        (None, 0, {}, 422, None, None),
        (None, 0, {"pose_id": 3, "bboxes": []}, 422, None, None),
        (None, 1, {"pose_id": 1, "bboxes": (0.6, 0.6, 0.6, 0.6, 0.6)}, 422, None, None),
        (None, 1, {"pose_id": 1, "bboxes": "[(0.6, 0.6, 0.6, 0.6, 0.6)]"}, 422, None, None),
        (None, 0, {"pose_id": 3, "bboxes": "[(0.6,0.6,0.7,0.7,0.6)]"}, 403, "Access forbidden.", None),
        (
            None,
            1,
            {"pose_id": 3, "bboxes": "[(0.6,0.6,0.7,0.7,0.6)]"},
            201,
            None,
            0,
        ),
        # sequence creation
        (
            None,
            1,
            {"pose_id": 3, "bboxes": "[(0.6,0.6,0.7,0.7,0.6)]"},
            201,
            None,
            2,
        ),
        # multiple bboxes produce multiple detections
        (
            None,
            1,
            {"pose_id": 3, "bboxes": "[(0.6,0.6,0.7,0.7,0.6),(0.2,0.2,0.3,0.3,0.8)]"},
            201,
            None,
            0,
        ),
    ],
)
@pytest.mark.asyncio
async def test_create_detection(
    async_client: AsyncClient,
    detection_session: AsyncSession,
    mock_img: bytes,
    user_idx: Union[int, None],
    cam_idx: Union[int, None],
    payload: Dict[str, Any],
    status_code: int,
    status_detail: Union[str, None],
    repeat: Union[int, None],
):
    auth = None
    if isinstance(user_idx, int):
        auth = pytest.get_token(
            pytest.user_table[user_idx]["id"],
            pytest.user_table[user_idx]["role"].split(),
            pytest.user_table[user_idx]["organization_id"],
        )
    elif isinstance(cam_idx, int):
        auth = pytest.get_token(
            pytest.camera_table[cam_idx]["id"],
            ["camera"],
            pytest.camera_table[cam_idx]["organization_id"],
        )

    response = await async_client.post(
        "/detections", data=payload, files={"file": ("logo.png", mock_img, "image/png")}, headers=auth
    )
    assert response.status_code == status_code, print(response.__dict__)
    if isinstance(status_detail, str):
        assert response.json()["detail"] == status_detail
    if response.status_code // 100 == 2:
        data = response.json()
        assert data["pose_id"] == payload.get("pose_id")
        if isinstance(payload.get("bboxes"), str):
            boxes = literal_eval(payload["bboxes"])
            if len(boxes) <= 1:
                assert data["bbox"] == payload["bboxes"]
                assert data.get("others_bboxes") is None
            else:
                det_boxes = literal_eval(data["bbox"])
                assert len(det_boxes) == 1
                assert det_boxes[0] in boxes
                assert data.get("others_bboxes") is not None
        assert data["id"] == max(entry["id"] for entry in pytest.detection_table) + 1
        assert data["camera_id"] == pytest.camera_table[cam_idx]["id"]
    created_ids: List[int] = []
    if response.status_code // 100 == 2:
        created_ids.append(response.json()["id"])
    if isinstance(repeat, int) and repeat > 0:
        det_ids = [response.json()["id"]]
        for _ in range(repeat):
            response = await async_client.post(
                "/detections", data=payload, files={"file": ("logo.png", mock_img, "image/png")}, headers=auth
            )
            assert response.status_code == status_code, print(response.__dict__)
            det_ids.append(response.json()["id"])
        # Final response will have a sequence_id
        assert isinstance(response.json()["sequence_id"], int)
        sequence_id = response.json()["sequence_id"]
        # Check that the other detections have the same sequence_id
        for det_id in det_ids[:-1]:
            response = await async_client.get(
                f"/detections/{det_id}",
                headers=pytest.get_token(
                    pytest.user_table[0]["id"],
                    pytest.user_table[0]["role"].split(),
                    pytest.user_table[0]["organization_id"],
                ),
            )
            assert response.status_code == 200
            assert response.json()["sequence_id"] == sequence_id
        created_ids.extend(det_ids)

    # Multi-bbox input should create one detection per bbox and store siblings in others_bboxes
    if response.status_code == 201 and isinstance(payload.get("bboxes"), str) and repeat in (0, None):
        boxes = literal_eval(payload["bboxes"])
        if len(boxes) <= 1:
            return
        bucket_key = response.json()["bucket_key"]
        latest_res = await detection_session.exec(
            select(Detection).where(Detection.bucket_key == bucket_key)  # type: ignore[attr-defined]
        )
        dets = latest_res.all()
        assert len(dets) == len(boxes)
        assert {det.pose_id for det in dets} == {payload["pose_id"]}
        assert {det.bucket_key for det in dets} == {bucket_key}
        box_counter = Counter(boxes)
        for det in dets:
            det_boxes = literal_eval(det.bbox)
            assert len(det_boxes) == 1
            det_box = det_boxes[0]
            assert det_box in box_counter
            expected_others = []
            for box, count in box_counter.items():
                expected_others.extend([box] * count)
            expected_others.remove(det_box)
            assert det.others_bboxes is not None
            assert Counter(literal_eval(det.others_bboxes)) == Counter(expected_others)


def test_parse_bbox_invalid_syntax_raises():
    with pytest.raises(HTTPException) as exc:
        _parse_bbox("not-a-bbox")
    assert exc.value.status_code == 422


def test_parse_bbox_invalid_shape_raises():
    with pytest.raises(HTTPException) as exc:
        _parse_bbox("(0.1,0.2)")
    assert exc.value.status_code == 422


@pytest.mark.asyncio
async def test_create_detection_rejects_inverted_bbox(
    async_client: AsyncClient, detection_session: AsyncSession, mock_img: bytes
):
    auth = pytest.get_token(
        pytest.camera_table[0]["id"],
        ["camera"],
        pytest.camera_table[0]["organization_id"],
    )
    payload = {"pose_id": pytest.pose_table[0]["id"], "bboxes": "[(0.9,0.1,0.2,0.2,0.9)]"}
    response = await async_client.post(
        "/detections", data=payload, files={"file": ("logo.png", mock_img, "image/png")}, headers=auth
    )
    assert response.status_code == 422
    assert response.json()["detail"] == "xmin & ymin are expected to be respectively smaller than xmax & ymax"


@pytest.mark.asyncio
async def test_create_detection_empty_bboxes_without_active_sequence_stores_nothing(
    async_client: AsyncClient, detection_session: AsyncSession, mock_img: bytes
):
    auth = pytest.get_token(
        pytest.camera_table[0]["id"],
        ["camera"],
        pytest.camera_table[0]["organization_id"],
    )
    payload = {"pose_id": pytest.pose_table[0]["id"], "bboxes": "[]"}
    # Empty frames must never seed a sequence (no phantom sequences from no-detection frames)
    for _ in range(settings.SEQUENCE_MIN_INTERVAL_DETS):
        response = await async_client.post(
            "/detections", data=payload, files={"file": ("logo.png", mock_img, "image/png")}, headers=auth
        )
        assert response.status_code == 204, response.__dict__
    detection_session.expire_all()
    dets = (await detection_session.exec(select(Detection))).all()
    assert len(dets) == len(pytest.detection_table)
    seqs = (await detection_session.exec(select(Sequence))).all()
    assert len(seqs) == len(pytest.sequence_table)


@pytest.mark.asyncio
async def test_create_detection_empty_bboxes_rejects_crops(
    async_client: AsyncClient, detection_session: AsyncSession, mock_img: bytes
):
    auth = pytest.get_token(
        pytest.camera_table[0]["id"],
        ["camera"],
        pytest.camera_table[0]["organization_id"],
    )
    payload = {"pose_id": pytest.pose_table[0]["id"], "bboxes": "[]"}
    response = await async_client.post(
        "/detections",
        data=payload,
        files=[("file", ("logo.png", mock_img, "image/png")), ("crop", ("crop.png", mock_img, "image/png"))],
        headers=auth,
    )
    assert response.status_code == 422
    assert response.json()["detail"] == "Number of crops must match the number of bboxes."


@pytest.mark.asyncio
async def test_create_detection_empty_bboxes_extends_active_sequence(
    async_client: AsyncClient, detection_session: AsyncSession, mock_img: bytes
):
    auth = pytest.get_token(
        pytest.camera_table[1]["id"],
        ["camera"],
        pytest.camera_table[1]["organization_id"],
    )
    payload = {"pose_id": 3, "bboxes": "[(0.6,0.6,0.7,0.7,0.6)]"}
    for _ in range(settings.SEQUENCE_MIN_INTERVAL_DETS):
        response = await async_client.post(
            "/detections", data=payload, files={"file": ("logo.png", mock_img, "image/png")}, headers=auth
        )
        assert response.status_code == 201, response.__dict__
    sequence_id = response.json()["sequence_id"]
    assert isinstance(sequence_id, int)
    detection_session.expire_all()
    sequence = await detection_session.get(Sequence, sequence_id)
    last_seen_before = sequence.last_seen_at
    # Clear the queue marker to observe the re-enqueue triggered by the continuity row
    sequence.validation_due_at = None
    detection_session.add(sequence)
    await detection_session.commit()

    response = await async_client.post(
        "/detections",
        data={"pose_id": 3, "bboxes": "[]"},
        files={"file": ("logo.png", mock_img, "image/png")},
        headers=auth,
    )
    assert response.status_code == 201, response.__dict__
    data = response.json()
    assert data["bbox"] == "[]"
    assert data["sequence_id"] == sequence_id

    detection_session.expire_all()
    sequence = await detection_session.get(Sequence, sequence_id)
    # A continuity row is not real evidence: the sequence lifetime is untouched...
    assert sequence.last_seen_at == last_seen_before
    # ...but the frame set changed, so validation is due again
    assert sequence.validation_due_at is not None

    # Spatial matching must survive the continuity row (compare against the last REAL bbox)
    response = await async_client.post(
        "/detections", data=payload, files={"file": ("logo.png", mock_img, "image/png")}, headers=auth
    )
    assert response.status_code == 201, response.__dict__
    assert response.json()["sequence_id"] == sequence_id


@pytest.mark.asyncio
async def test_create_detection_continuity_row_for_unmatched_sequence(
    async_client: AsyncClient, detection_session: AsyncSession, mock_img: bytes
):
    auth = pytest.get_token(
        pytest.camera_table[1]["id"],
        ["camera"],
        pytest.camera_table[1]["organization_id"],
    )
    # Two disjoint objects on the same pose -> two sequences. Each frame gets distinct bytes:
    # bucket keys are content+second based, so identical uploads would collide on one key.
    both = {"pose_id": 3, "bboxes": "[(0.6,0.6,0.7,0.7,0.6),(0.1,0.1,0.2,0.2,0.8)]"}
    for idx in range(settings.SEQUENCE_MIN_INTERVAL_DETS):
        response = await async_client.post(
            "/detections",
            data=both,
            files={"file": ("logo.png", mock_img + bytes([idx]), "image/png")},
            headers=auth,
        )
        assert response.status_code == 201, response.__dict__
    detection_session.expire_all()
    new_seqs = (
        await detection_session.exec(
            select(Sequence).where(Sequence.id > max(entry["id"] for entry in pytest.sequence_table))
        )
    ).all()
    assert len(new_seqs) == 2

    # Only the first object is detected on the next frame
    response = await async_client.post(
        "/detections",
        data={"pose_id": 3, "bboxes": "[(0.6,0.6,0.7,0.7,0.6)]"},
        files={"file": ("logo.png", mock_img + b"-final-frame", "image/png")},
        headers=auth,
    )
    assert response.status_code == 201, response.__dict__
    matched_seq_id = response.json()["sequence_id"]
    assert isinstance(matched_seq_id, int)
    (unmatched_seq,) = [seq for seq in new_seqs if seq.id != matched_seq_id]
    unmatched_seq_id = unmatched_seq.id
    unmatched_last_seen = unmatched_seq.last_seen_at

    # The unmatched sequence still gets the frame, as a continuity row sharing the bucket_key
    bucket_key = response.json()["bucket_key"]
    detection_session.expire_all()
    rows = (
        await detection_session.exec(
            select(Detection).where(Detection.bucket_key == bucket_key)  # type: ignore[attr-defined]
        )
    ).all()
    assert len(rows) == 2
    by_seq = {row.sequence_id: row for row in rows}
    assert by_seq[matched_seq_id].bbox == "[(0.6,0.6,0.7,0.7,0.6)]"
    assert by_seq[unmatched_seq_id].bbox == "[]"
    # No duplicate attach: the matched sequence got the real row only
    assert len(by_seq) == 2

    unmatched_after = await detection_session.get(Sequence, unmatched_seq_id)
    assert unmatched_after.last_seen_at == unmatched_last_seen


@pytest.mark.asyncio
async def test_latest_bbox_batch_skips_continuity_and_breaks_ties(sequence_session, select_queries):
    now = utcnow()
    sequence_session.add_all([
        Detection(
            camera_id=1, pose_id=1, sequence_id=1, bucket_key=key, bbox=box, created_at=now + timedelta(seconds=age)
        )
        for key, box, age in [("old", "[(.1,.1,.2,.2,.1)]", 0), ("new", "[(.2,.2,.3,.3,.9)]", 0), ("empty", "[]", 1)]
    ])
    await sequence_session.commit()
    latest = await DetectionCRUD(sequence_session).get_latest_bboxes([1, 2])
    assert set(latest) == {1}
    assert latest[1].bucket_key == "new"
    assert sum("FROM detections" in sql for sql, _ in select_queries) == 1
    assert await DetectionCRUD(sequence_session).get_latest_bboxes([]) == {}


@pytest.mark.asyncio
async def test_latest_bboxes_per_sequence_limits_and_orders(sequence_session, select_queries):
    now = utcnow()
    sequence_session.add_all([
        Detection(
            camera_id=1, pose_id=1, sequence_id=1, bucket_key=key, bbox=box, created_at=now + timedelta(seconds=age)
        )
        for key, box, age in [("old", "[(.1,.1,.2,.2,.1)]", 0), ("new", "[(.2,.2,.3,.3,.9)]", 0), ("empty", "[]", 1)]
    ])
    await sequence_session.commit()
    latest = await DetectionCRUD(sequence_session).fetch_latest_with_bbox([1, 2], limit_per_sequence=2)
    assert set(latest) == {1}
    assert [det.bucket_key for det in latest[1]] == ["new", "old"]
    assert sum("FROM detections" in sql for sql, _ in select_queries) == 1
    assert await DetectionCRUD(sequence_session).fetch_latest_with_bbox([], limit_per_sequence=2) == {}


@pytest.mark.parametrize("stored_bbox", [None, "[]", "invalid", "[(.1,.1,.2,.2,.9)]"])
@pytest.mark.asyncio
async def test_matching_uses_latest_real_bbox(async_client, sequence_session, monkeypatch, stored_bbox):
    sequence = await sequence_session.get(Sequence, 1)
    sequence.last_seen_at = utcnow()
    if stored_bbox is not None:
        sequence_session.add(Detection(camera_id=1, pose_id=1, sequence_id=1, bucket_key="before", bbox=stored_bbox))
    await sequence_session.commit()
    monkeypatch.setattr(detections_api, "upload_file", AsyncMock(return_value="new-frame"))
    response = await async_client.post(
        "/detections",
        headers=pytest.get_token(1, ["camera"], 1),
        data={"pose_id": 1, "bboxes": "[(0.1,0.1,0.2,0.2,0.9)]"},
        files={"file": ("frame.jpg", b"frame", "image/jpeg")},
    )
    assert response.status_code == 201, response.text
    assert response.json()["sequence_id"] == (1 if stored_bbox and stored_bbox.startswith("[(") else None)


@pytest.mark.asyncio
async def test_matching_prefers_best_overlap_over_most_recent(async_client, sequence_session, monkeypatch):
    # Two fires on one pose (#662). A plume-wide bbox covers fire B and only touches fire A's last bbox,
    # within tolerance. Fire A's sequence was seen one second later, so first-match attached the box to it.
    now = utcnow()
    fire_a = await sequence_session.get(Sequence, 1)
    fire_a.last_seen_at = now - timedelta(minutes=4)
    fire_b = Sequence(
        camera_id=1,
        pose_id=1,
        camera_azimuth=fire_a.camera_azimuth,
        sequence_azimuth=fire_a.sequence_azimuth,
        cone_angle=fire_a.cone_angle,
        started_at=now - timedelta(hours=1),
        last_seen_at=now - timedelta(minutes=4, seconds=1),
    )
    sequence_session.add(fire_b)
    await sequence_session.commit()
    fire_b_id = fire_b.id
    sequence_session.add_all([
        Detection(camera_id=1, pose_id=1, sequence_id=1, bucket_key="fire-a", bbox="[(0.308,0.524,0.318,0.538,0.21)]"),
        Detection(camera_id=1, pose_id=1, sequence_id=fire_b_id, bucket_key="fire-b", bbox="[(0.48,0.2,0.6,0.5,0.6)]"),
    ])
    await sequence_session.commit()
    monkeypatch.setattr(detections_api, "upload_file", AsyncMock(side_effect=["giant-frame", "next-frame"]))

    # The giant bbox, then fire B's next bbox. On main the giant bbox re-anchored fire A's sequence onto
    # fire B, so fire B's next bbox went to fire A too.
    for frame, bbox in [(b"giant", "[(0.348,0.070,0.684,0.524,0.5)]"), (b"next", "[(0.49,0.21,0.61,0.5,0.6)]")]:
        response = await async_client.post(
            "/detections",
            headers=pytest.get_token(1, ["camera"], 1),
            data={"pose_id": 1, "bboxes": bbox},
            files={"file": ("frame.jpg", frame, "image/jpeg")},
        )
        assert response.status_code == 201, response.text
        assert response.json()["sequence_id"] == fire_b_id, bbox


@pytest.mark.asyncio
async def test_get_camera_by_id_adds_missing_sequence_camera(detection_session: AsyncSession):
    cam_crud = CameraCRUD(detection_session)
    camera = await detection_session.get(Camera, pytest.camera_table[0]["id"])
    assert camera is not None

    missing_camera_id = 999
    camera_by_id = await _get_camera_by_id(camera, cam_crud, missing_camera_id)
    assert camera_by_id[missing_camera_id].id == camera.id


@pytest.mark.asyncio
async def test_get_recent_sequences_appends_missing_sequence(detection_session: AsyncSession):
    seq_crud = SequenceCRUD(detection_session)
    now = utcnow()
    camera_id = pytest.camera_table[0]["id"]
    pose_id = pytest.pose_table[0]["id"]
    old_seq = Sequence(
        camera_id=camera_id,
        pose_id=pose_id,
        camera_azimuth=12.0,
        sequence_azimuth=12.0,
        cone_angle=10.0,
        started_at=now - timedelta(seconds=120),
        last_seen_at=now - timedelta(seconds=settings.SEQUENCE_RELAXATION_SECONDS + 30),
    )
    recent_seq = Sequence(
        camera_id=camera_id,
        pose_id=pose_id,
        camera_azimuth=20.0,
        sequence_azimuth=20.0,
        cone_angle=10.0,
        started_at=now - timedelta(seconds=30),
        last_seen_at=now,
    )
    detection_session.add(old_seq)
    detection_session.add(recent_seq)
    await detection_session.commit()
    await detection_session.refresh(old_seq)

    recent_sequences = await _get_recent_sequences(seq_crud, [camera_id], old_seq)
    assert any(seq.id == old_seq.id for seq in recent_sequences)


@pytest.mark.asyncio
async def test_build_overlap_records_skips_missing_cone_data(detection_session: AsyncSession):
    now = utcnow()
    camera = await detection_session.get(Camera, pytest.camera_table[0]["id"])
    assert camera is not None
    seq = Sequence(
        camera_id=camera.id,
        pose_id=None,
        camera_azimuth=0.0,
        sequence_azimuth=None,
        cone_angle=None,
        started_at=now,
        last_seen_at=now,
    )
    records = _build_overlap_records([seq], {camera.id: camera})
    assert records == []


@pytest.mark.asyncio
async def test_resolve_groups_and_locations_empty_records_returns_none():
    assert await _resolve_groups_and_locations([], 1) is None


@pytest.mark.asyncio
async def test_resolve_groups_and_locations_no_match_returns_none():
    now = utcnow()
    records = [
        {
            "id": 1,
            "lat": 3.6,
            "lon": -45.2,
            "sequence_azimuth": 10.0,
            "cone_angle": 20.0,
            "is_wildfire": None,
            "started_at": now - timedelta(seconds=10),
            "last_seen_at": now,
        }
    ]
    assert await _resolve_groups_and_locations(records, 999) is None


@pytest.mark.parametrize(
    ("left", "right", "tolerance", "expected"),
    [
        # Overlapping boxes always match
        ((0.1, 0.1, 0.3, 0.3, 0.9), (0.2, 0.2, 0.4, 0.4, 0.9), 0.0, True),
        # Disjoint boxes with zero tolerance never match
        ((0.1, 0.1, 0.3, 0.3, 0.9), (0.32, 0.1, 0.5, 0.3, 0.9), 0.0, False),
        # Gap smaller than the tolerance matches
        ((0.1, 0.1, 0.3, 0.3, 0.9), (0.32, 0.1, 0.5, 0.3, 0.9), 0.05, True),
        # Gap larger than the tolerance does not match
        ((0.1, 0.1, 0.3, 0.3, 0.9), (0.4, 0.1, 0.5, 0.3, 0.9), 0.05, False),
        # Tolerance applies per axis
        ((0.1, 0.1, 0.3, 0.3, 0.9), (0.32, 0.32, 0.5, 0.5, 0.9), 0.05, True),
    ],
)
def test_bboxes_overlap_tolerance(left, right, tolerance, expected):
    assert _bboxes_overlap(left, right, tolerance) is expected
    assert _bboxes_overlap(right, left, tolerance) is expected


@pytest.mark.parametrize(
    ("seq_bbox", "det_bbox", "expected"),
    [
        # Identical boxes
        ((0.1, 0.1, 0.3, 0.3, 0.9), (0.1, 0.1, 0.3, 0.3, 0.9), 1.0),
        # A box centered inside a larger one: IoU only
        ((0.1, 0.1, 0.3, 0.3, 0.9), (0.15, 0.15, 0.25, 0.25, 0.9), 0.25),
        # IoU 1/3, centers 0.1 apart, new box diagonal² 0.08
        ((0.1, 0.1, 0.3, 0.3, 0.9), (0.2, 0.1, 0.4, 0.3, 0.9), 1 / 3 - 0.01 / 0.08),
        # Diagonal neighbours within tolerance: two gaps are no intersection, only the distance counts
        ((0.1, 0.1, 0.3, 0.3, 0.9), (0.32, 0.32, 0.5, 0.5, 0.9), -0.0882 / 0.0648),
        # Same neighbours, larger new box: the distance is measured in new box diagonals
        ((0.32, 0.32, 0.5, 0.5, 0.9), (0.1, 0.1, 0.3, 0.3, 0.9), -0.0882 / 0.08),
        # A zero-width stored box on the new box's edge: no area, so only the distance counts
        ((0.1, 0.1, 0.1, 0.3, 0.9), (0.1, 0.1, 0.3, 0.3, 0.9), -0.01 / 0.08),
    ],
)
def test_bbox_match_score(seq_bbox, det_bbox, expected):
    assert _bbox_match_score(seq_bbox, det_bbox) == pytest.approx(expected)


GIANT_BBOX = (0.348, 0.070, 0.684, 0.524, 0.5)
FIRE_A_BBOX = (0.308, 0.524, 0.318, 0.538, 0.21)


@pytest.mark.parametrize(
    ("candidates", "det_bbox", "expected"),
    [
        # #662: the giant bbox only touches fire A's box (most recent) and covers fire B's
        ([("A", FIRE_A_BBOX), ("B", (0.48, 0.2, 0.6, 0.5, 0.6))], GIANT_BBOX, "B"),
        # Same, with fire B's box just outside the giant one: IoU is 0 for both, the distance decides
        ([("A", FIRE_A_BBOX), ("B", (0.5, 0.03, 0.56, 0.065, 0.6))], GIANT_BBOX, "B"),
        # Once fire B holds the giant bbox, fire A's own box still goes back to fire A
        ([("B", GIANT_BBOX), ("A", FIRE_A_BBOX)], FIRE_A_BBOX, "A"),
        # ...and so does a drifting fire A box inside the giant one
        ([("B", GIANT_BBOX), ("A", (0.5, 0.4, 0.6, 0.5, 0.6))], (0.51, 0.41, 0.61, 0.51, 0.6), "A"),
        # ...and a fire A box partly inside the giant one, near fire A's last box
        ([("B", GIANT_BBOX), ("A", FIRE_A_BBOX)], (0.33, 0.5, 0.35, 0.53, 0.6), "A"),
        # A small smoke next to its own last box, within tolerance only, inside the giant box
        ([("B", GIANT_BBOX), ("A", (0.4, 0.4, 0.41, 0.41, 0.6))], (0.43, 0.4, 0.44, 0.41, 0.6), "A"),
        ([("A", (0.33, 0.3, 0.34, 0.31, 0.6)), ("B", GIANT_BBOX)], (0.345, 0.3, 0.355, 0.31, 0.6), "A"),
        # A small smoke that suddenly covers its plume: the new box contains its last box
        ([("A", (0.4, 0.4, 0.42, 0.42, 0.6)), ("B", (0.47, 0.25, 0.55, 0.4, 0.6))], (0.38, 0.25, 0.46, 0.42, 0.6), "A"),
        # Known limit: a plume fading back to a small box 0.05 from a neighbour of that size goes to
        # the neighbour (first-match gave it to the plume, the most recent sequence)
        ([("A", (0.4, 0.1, 0.6, 0.5, 0.6)), ("B", (0.53, 0.46, 0.56, 0.5, 0.6))], (0.48, 0.44, 0.52, 0.5, 0.6), "B"),
        # Both intersect: the better match wins over the most recent
        ([("A", (0.1, 0.1, 0.3, 0.3, 0.6)), ("B", (0.2, 0.1, 0.4, 0.3, 0.6))], (0.25, 0.1, 0.35, 0.3, 0.6), "B"),
        # A sliver of intersection does not beat a close box matched through the tolerance gap
        ([("O", (0.0, 0.0, 0.461, 0.401, 0.6)), ("A", (0.4, 0.4, 0.45, 0.45, 0.6))], (0.46, 0.4, 0.51, 0.45, 0.6), "A"),
        # Two boxes of one frame: A was just matched to the first one (and became the most recent),
        # the second one, next to it within tolerance, still goes to its own sequence
        ([("A", (0.1, 0.1, 0.2, 0.2, 0.6)), ("B", (0.22, 0.1, 0.32, 0.2, 0.6))], (0.22, 0.1, 0.32, 0.2, 0.6), "B"),
        # A box the size of B's, shifted by 0.06, goes to B even inside A's large box (first-match gave A)
        ([("A", (0.4, 0.1, 0.7, 0.5, 0.6)), ("B", (0.66, 0.4, 0.74, 0.48, 0.6))], (0.6, 0.4, 0.68, 0.48, 0.6), "B"),
        # Matched only through the tolerance gap: still matched
        ([("A", (0.1, 0.1, 0.2, 0.2, 0.6))], (0.22, 0.1, 0.32, 0.2, 0.6), "A"),
        # Exact tie: the most recent sequence keeps the box, as with first-match
        ([("A", (0.1, 0.1, 0.2, 0.2, 0.6)), ("B", (0.1, 0.1, 0.2, 0.2, 0.6))], (0.22, 0.1, 0.32, 0.2, 0.6), "A"),
        # Nothing within tolerance
        ([("A", (0.1, 0.1, 0.2, 0.2, 0.6))], (0.5, 0.5, 0.6, 0.6, 0.6), None),
    ],
)
def test_best_matching_sequence(candidates, det_bbox, expected):
    now = utcnow()
    sequences = {
        name: Sequence(id=idx, camera_id=1, pose_id=1, camera_azimuth=0.0, started_at=now, last_seen_at=now)
        for idx, (name, _) in enumerate(candidates, start=1)
    }
    matched = _best_matching_sequence([(sequences[name], bbox) for name, bbox in candidates], det_bbox)
    assert matched is (sequences[expected] if expected else None)


@pytest.mark.asyncio
async def test_fetch_alert_mapping_empty(detection_session: AsyncSession):
    mapping = await _fetch_alert_mapping(detection_session, [])
    assert mapping == {}


@pytest.mark.asyncio
async def test_fetch_alert_mapping_returns_mapping(detection_session: AsyncSession):
    now = utcnow()
    alert = Alert(organization_id=1, lat=1.0, lon=1.0, started_at=now, last_seen_at=now)
    detection_session.add(alert)
    await detection_session.commit()
    await detection_session.refresh(alert)

    sequence = await detection_session.get(Sequence, pytest.sequence_table[0]["id"])
    assert sequence is not None
    link = AlertSequence(alert_id=alert.id, sequence_id=sequence.id)
    detection_session.add(link)
    await detection_session.commit()

    mapping = await _fetch_alert_mapping(detection_session, [sequence.id])
    assert mapping == {sequence.id: {alert.id}}


@pytest.mark.asyncio
async def test_maybe_update_alert_updates_fields(detection_session: AsyncSession):
    alert_crud = AlertCRUD(detection_session)
    now = utcnow()
    alert = Alert(organization_id=1, lat=None, lon=None, started_at=now, last_seen_at=now)
    detection_session.add(alert)
    await detection_session.commit()
    await detection_session.refresh(alert)

    location = (2.0, 3.0)
    start_at = now - timedelta(seconds=30)
    last_seen_at = now + timedelta(seconds=30)
    await _maybe_update_alert(alert_crud, alert.id, location, start_at, last_seen_at)

    updated = await alert_crud.get(alert.id, strict=True)
    assert updated.lat == location[0]
    assert updated.lon == location[1]
    assert updated.started_at == start_at
    assert updated.last_seen_at == last_seen_at


@pytest.mark.asyncio
async def test_maybe_update_alert_widens_bounds_without_location(detection_session: AsyncSession):
    alert_crud = AlertCRUD(detection_session)
    now = utcnow()
    alert = Alert(organization_id=1, lat=5.0, lon=6.0, started_at=now, last_seen_at=now)
    detection_session.add(alert)
    await detection_session.commit()
    await detection_session.refresh(alert)

    # A location-less group (e.g. same-mast only) must still extend the time bounds
    # without erasing the existing location.
    start_at = now - timedelta(seconds=60)
    last_seen_at = now + timedelta(seconds=60)
    await _maybe_update_alert(alert_crud, alert.id, None, start_at, last_seen_at)

    updated = await alert_crud.get(alert.id, strict=True)
    assert (updated.lat, updated.lon) == (5.0, 6.0)
    assert updated.started_at == start_at
    assert updated.last_seen_at == last_seen_at


@pytest.mark.asyncio
async def test_get_or_create_alert_id_reuses_existing_alert(detection_session: AsyncSession):
    alert_crud = AlertCRUD(detection_session)
    now = utcnow()
    alert1 = Alert(organization_id=1, lat=None, lon=None, started_at=now, last_seen_at=now)
    alert2 = Alert(organization_id=1, lat=None, lon=None, started_at=now, last_seen_at=now)
    detection_session.add(alert1)
    detection_session.add(alert2)
    await detection_session.commit()
    await detection_session.refresh(alert1)
    await detection_session.refresh(alert2)

    location = (1.5, 2.5)
    target_id, absorbed_ids = await _get_or_create_alert_id(
        {alert2.id, alert1.id},
        location,
        1,
        now - timedelta(seconds=10),
        now + timedelta(seconds=10),
        alert_crud,
    )
    assert target_id == min(alert1.id, alert2.id)
    assert absorbed_ids == {max(alert1.id, alert2.id)}

    updated = await alert_crud.get(target_id, strict=True)
    assert updated.lat == location[0]
    assert updated.lon == location[1]


def test_build_links_for_group_skips_existing_alert():
    group = (1, 2, 3)
    mapping: Dict[int, set[int]] = {1: {10}, 2: set(), 3: {10}}
    links = _build_links_for_group(group, 10, mapping)
    assert {link.sequence_id for link in links} == {2}
    assert mapping[2] == {10}


# Real-world geometry from a dev-API alert (org 2 / 2026-04-21):
# - smoke triangulated by seq 5 (cam 7 NNW) + seq 20 (cam 5 W) lands at ~(48.39, 2.66)
# - seq 1 + seq 2 cone-axes cross ~14 km north at ~(48.55, 2.85)
SMOKE_LOCATION = (48.3913, 2.6582)
DISTANT_LOCATION = (48.5529, 2.8536)


@pytest.mark.asyncio
async def test_filter_candidate_keeps_alert_within_threshold(detection_session: AsyncSession):
    alert_crud = AlertCRUD(detection_session)
    now = utcnow()
    nearby = Alert(
        organization_id=1,
        lat=SMOKE_LOCATION[0] + 0.005,
        lon=SMOKE_LOCATION[1] + 0.005,
        started_at=now,
        last_seen_at=now,
    )
    detection_session.add(nearby)
    await detection_session.commit()
    await detection_session.refresh(nearby)

    kept = await _filter_candidate_alert_ids({nearby.id}, SMOKE_LOCATION, alert_crud)
    assert kept == {nearby.id}


@pytest.mark.asyncio
async def test_filter_candidate_drops_alert_beyond_threshold(detection_session: AsyncSession):
    alert_crud = AlertCRUD(detection_session)
    now = utcnow()
    far = Alert(
        organization_id=1,
        lat=DISTANT_LOCATION[0],
        lon=DISTANT_LOCATION[1],
        started_at=now,
        last_seen_at=now,
    )
    detection_session.add(far)
    await detection_session.commit()
    await detection_session.refresh(far)

    kept = await _filter_candidate_alert_ids({far.id}, SMOKE_LOCATION, alert_crud)
    assert kept == set()


@pytest.mark.asyncio
async def test_filter_candidate_keeps_alert_with_no_location(detection_session: AsyncSession):
    alert_crud = AlertCRUD(detection_session)
    now = utcnow()
    anchorless = Alert(organization_id=1, lat=None, lon=None, started_at=now, last_seen_at=now)
    detection_session.add(anchorless)
    await detection_session.commit()
    await detection_session.refresh(anchorless)

    kept = await _filter_candidate_alert_ids({anchorless.id}, SMOKE_LOCATION, alert_crud)
    assert kept == {anchorless.id}


@pytest.mark.asyncio
async def test_filter_candidate_returns_unchanged_when_location_missing(detection_session: AsyncSession):
    alert_crud = AlertCRUD(detection_session)
    now = utcnow()
    a = Alert(
        organization_id=1,
        lat=DISTANT_LOCATION[0],
        lon=DISTANT_LOCATION[1],
        started_at=now,
        last_seen_at=now,
    )
    detection_session.add(a)
    await detection_session.commit()
    await detection_session.refresh(a)

    kept = await _filter_candidate_alert_ids({a.id}, None, alert_crud)
    assert kept == {a.id}


@pytest.mark.asyncio
async def test_get_or_create_alert_id_creates_new_when_existing_too_far(detection_session: AsyncSession):
    alert_crud = AlertCRUD(detection_session)
    now = utcnow()
    distant = Alert(
        organization_id=1,
        lat=DISTANT_LOCATION[0],
        lon=DISTANT_LOCATION[1],
        started_at=now,
        last_seen_at=now,
    )
    detection_session.add(distant)
    await detection_session.commit()
    await detection_session.refresh(distant)

    target_id, absorbed_ids = await _get_or_create_alert_id(
        {distant.id},
        SMOKE_LOCATION,
        1,
        now - timedelta(seconds=10),
        now + timedelta(seconds=10),
        alert_crud,
    )
    assert target_id != distant.id
    assert absorbed_ids == set()
    new_alert = await alert_crud.get(target_id, strict=True)
    assert (new_alert.lat, new_alert.lon) == SMOKE_LOCATION


@pytest.mark.asyncio
async def test_get_or_create_alert_id_picks_nearby_over_distant(detection_session: AsyncSession):
    alert_crud = AlertCRUD(detection_session)
    now = utcnow()
    distant = Alert(
        organization_id=1,
        lat=DISTANT_LOCATION[0],
        lon=DISTANT_LOCATION[1],
        started_at=now,
        last_seen_at=now,
    )
    nearby = Alert(
        organization_id=1,
        lat=SMOKE_LOCATION[0] + 0.003,
        lon=SMOKE_LOCATION[1] + 0.003,
        started_at=now,
        last_seen_at=now,
    )
    detection_session.add(distant)
    detection_session.add(nearby)
    await detection_session.commit()
    await detection_session.refresh(distant)
    await detection_session.refresh(nearby)

    # Even though `distant` may have a smaller id, it must be filtered out by the distance gate.
    target_id, absorbed_ids = await _get_or_create_alert_id(
        {distant.id, nearby.id},
        SMOKE_LOCATION,
        1,
        now - timedelta(seconds=10),
        now + timedelta(seconds=10),
        alert_crud,
    )
    assert target_id == nearby.id
    assert absorbed_ids == set()


@pytest.mark.asyncio
async def test_merge_alerts_absorbs_duplicates(detection_session: AsyncSession):
    alert_crud = AlertCRUD(detection_session)
    now = utcnow()
    cam = await detection_session.get(Camera, pytest.camera_table[0]["id"])
    assert cam is not None
    seq1 = Sequence(camera_id=cam.id, camera_azimuth=0.0, started_at=now, last_seen_at=now)
    seq2 = Sequence(camera_id=cam.id, camera_azimuth=0.0, started_at=now, last_seen_at=now)
    target = Alert(organization_id=1, lat=None, lon=None, started_at=now, last_seen_at=now - timedelta(seconds=30))
    duplicate = Alert(
        organization_id=1,
        lat=SMOKE_LOCATION[0],
        lon=SMOKE_LOCATION[1],
        started_at=now - timedelta(seconds=60),
        last_seen_at=now,
    )
    detection_session.add_all([seq1, seq2, target, duplicate])
    await detection_session.commit()
    for obj in (seq1, seq2, target, duplicate):
        await detection_session.refresh(obj)
    detection_session.add_all([
        AlertSequence(alert_id=target.id, sequence_id=seq1.id),
        AlertSequence(alert_id=duplicate.id, sequence_id=seq1.id),
        AlertSequence(alert_id=duplicate.id, sequence_id=seq2.id),
    ])
    await detection_session.commit()

    await _merge_alerts(target.id, {duplicate.id}, alert_crud)

    merged = await alert_crud.get(target.id, strict=True)
    # Bounds widened and location inherited from the absorbed alert
    assert merged.started_at == duplicate.started_at
    assert merged.last_seen_at == duplicate.last_seen_at
    assert (merged.lat, merged.lon) == SMOKE_LOCATION
    # Sequences relinked without duplicating the shared one
    links_res = await detection_session.exec(select(AlertSequence))
    links = {(link.alert_id, link.sequence_id) for link in links_res.all()}
    assert links == {(target.id, seq1.id), (target.id, seq2.id)}
    assert await alert_crud.get(duplicate.id) is None


@pytest.mark.asyncio
async def test_get_or_create_alert_id_does_not_merge_distant_alerts_without_location(
    detection_session: AsyncSession,
):
    """A location-less group bridging two located alerts far apart (e.g. two same-mast
    cameras each watching a different fire along the same bearing) must not merge them."""
    alert_crud = AlertCRUD(detection_session)
    now = utcnow()
    fire_a = Alert(organization_id=1, lat=SMOKE_LOCATION[0], lon=SMOKE_LOCATION[1], started_at=now, last_seen_at=now)
    fire_b = Alert(
        organization_id=1, lat=DISTANT_LOCATION[0], lon=DISTANT_LOCATION[1], started_at=now, last_seen_at=now
    )
    detection_session.add_all([fire_a, fire_b])
    await detection_session.commit()
    await detection_session.refresh(fire_a)
    await detection_session.refresh(fire_b)

    target_id, absorbed_ids = await _get_or_create_alert_id(
        {fire_a.id, fire_b.id},
        None,
        1,
        now - timedelta(seconds=10),
        now + timedelta(seconds=10),
        alert_crud,
    )
    assert target_id == min(fire_a.id, fire_b.id)
    assert absorbed_ids == set()
    assert await alert_crud.get(fire_a.id) is not None
    assert await alert_crud.get(fire_b.id) is not None


@pytest.mark.asyncio
async def test_get_or_create_alert_id_merges_close_alerts_without_location(detection_session: AsyncSession):
    """A location-less group may still merge alerts that are themselves colocated (or unlocated)."""
    alert_crud = AlertCRUD(detection_session)
    now = utcnow()
    located = Alert(organization_id=1, lat=SMOKE_LOCATION[0], lon=SMOKE_LOCATION[1], started_at=now, last_seen_at=now)
    nearby = Alert(
        organization_id=1,
        lat=SMOKE_LOCATION[0] + 0.005,
        lon=SMOKE_LOCATION[1] + 0.005,
        started_at=now,
        last_seen_at=now,
    )
    unlocated = Alert(organization_id=1, lat=None, lon=None, started_at=now, last_seen_at=now)
    detection_session.add_all([located, nearby, unlocated])
    await detection_session.commit()
    for obj in (located, nearby, unlocated):
        await detection_session.refresh(obj)

    target_id, absorbed_ids = await _get_or_create_alert_id(
        {located.id, nearby.id, unlocated.id},
        None,
        1,
        now - timedelta(seconds=10),
        now + timedelta(seconds=10),
        alert_crud,
    )
    all_ids = {located.id, nearby.id, unlocated.id}
    assert target_id == min(all_ids)
    assert absorbed_ids == all_ids - {target_id}
    for aid in absorbed_ids:
        assert await alert_crud.get(aid) is None


@pytest.mark.asyncio
async def test_attach_sequence_to_alert_returns_without_overlap_records(detection_session: AsyncSession):
    seq_crud = SequenceCRUD(detection_session)
    alert_crud = AlertCRUD(detection_session)
    cam_crud = CameraCRUD(detection_session)
    camera = await detection_session.get(Camera, pytest.camera_table[0]["id"])
    assert camera is not None
    now = utcnow()
    sequence = Sequence(
        camera_id=camera.id,
        pose_id=None,
        camera_azimuth=0.0,
        sequence_azimuth=None,
        cone_angle=None,
        started_at=now,
        last_seen_at=now,
    )
    detection_session.add(sequence)
    await detection_session.commit()
    await detection_session.refresh(sequence)

    await _attach_sequence_to_alert(sequence, camera, cam_crud, seq_crud, alert_crud)

    alerts = await alert_crud.fetch_all()
    assert alerts == []


@pytest.mark.asyncio
async def test_detection_counts_split_sequences_and_alerts(
    async_client: AsyncClient,
    detection_session: AsyncSession,
    mock_img: bytes,
    monkeypatch,
):
    monkeypatch.setattr(settings, "SEQUENCE_MIN_INTERVAL_DETS", 1)
    auth = pytest.get_token(
        pytest.camera_table[0]["id"],
        ["camera"],
        pytest.camera_table[0]["organization_id"],
    )
    pose_id = pytest.pose_table[0]["id"]

    bbox_a = "[(0.05,0.05,0.10,0.10,0.9)]"
    bbox_b = "[(0.90,0.90,0.95,0.95,0.9)]"
    bbox_both = "[(0.05,0.05,0.10,0.10,0.9),(0.90,0.90,0.95,0.95,0.9)]"

    async def count(model):
        res = await detection_session.exec(select(model))
        return len(res.all())

    base_det = await count(Detection)
    base_seq = await count(Sequence)
    base_alert = await count(Alert)
    base_map = await count(AlertSequence)

    resp1 = await async_client.post(
        "/detections",
        data={"pose_id": pose_id, "bboxes": bbox_a},
        files={"file": ("logo.png", mock_img, "image/png")},
        headers=auth,
    )
    assert resp1.status_code == 201, resp1.text
    # The worker loop is not running in tests: process due sequences synchronously.
    await pytest.drain_validation_queue()
    assert await count(Detection) == base_det + 1
    assert await count(Sequence) == base_seq + 1
    assert await count(Alert) == base_alert + 1
    assert await count(AlertSequence) == base_map + 1

    resp2 = await async_client.post(
        "/detections",
        data={"pose_id": pose_id, "bboxes": bbox_a},
        files={"file": ("logo.png", mock_img, "image/png")},
        headers=auth,
    )
    assert resp2.status_code == 201, resp2.text
    await pytest.drain_validation_queue()
    assert await count(Detection) == base_det + 2
    assert await count(Sequence) == base_seq + 1
    assert await count(Alert) == base_alert + 1
    assert await count(AlertSequence) == base_map + 1

    resp3 = await async_client.post(
        "/detections",
        data={"pose_id": pose_id, "bboxes": bbox_b},
        files={"file": ("logo.png", mock_img, "image/png")},
        headers=auth,
    )
    assert resp3.status_code == 201, resp3.text
    await pytest.drain_validation_queue()
    # +2: the real detection (new sequence) plus a continuity row attaching the frame to the
    # still-active first sequence, whose object was not detected on it.
    assert await count(Detection) == base_det + 4
    assert await count(Sequence) == base_seq + 2
    assert await count(Alert) == base_alert + 2
    assert await count(AlertSequence) == base_map + 2

    resp4 = await async_client.post(
        "/detections",
        data={"pose_id": pose_id, "bboxes": bbox_both},
        files={"file": ("logo.png", mock_img, "image/png")},
        headers=auth,
    )
    assert resp4.status_code == 201, resp4.text
    await pytest.drain_validation_queue()
    # +2 real detections (one per bbox, both sequences matched -> no continuity row)
    assert await count(Detection) == base_det + 6
    assert await count(Sequence) == base_seq + 2
    assert await count(Alert) == base_alert + 2
    assert await count(AlertSequence) == base_map + 2


@pytest.mark.asyncio
async def test_create_detection_triggers_telegram_notifications(
    async_client: AsyncClient,
    detection_session: AsyncSession,
    mock_img: bytes,
    monkeypatch,
):
    """Webhooks and Telegram fire only once the validation worker validates the sequence."""
    monkeypatch.setattr(settings, "SEQUENCE_MIN_INTERVAL_DETS", 1)
    calls: Dict[str, List[str]] = {"webhooks": [], "telegram": []}

    async def fake_dispatch_webhook(url: str, det: Detection) -> None:
        await asyncio.sleep(0)
        calls["webhooks"].append(url)

    def fake_telegram_notify(channel_id: str, message: str) -> None:
        calls["telegram"].append(channel_id)

    monkeypatch.setattr(validation_service, "dispatch_webhook", fake_dispatch_webhook)
    monkeypatch.setattr(telegram_client, "is_enabled", True)
    monkeypatch.setattr(telegram_client, "notify", fake_telegram_notify)

    org = await detection_session.get(Organization, pytest.organization_table[0]["id"])
    assert org is not None
    org.telegram_id = "test-channel"
    detection_session.add(org)
    detection_session.add(Webhook(url="http://example.com/webhook-telegram"))
    await detection_session.commit()

    auth = pytest.get_token(
        pytest.camera_table[0]["id"],
        ["camera"],
        pytest.camera_table[0]["organization_id"],
    )
    payload = {"pose_id": pytest.pose_table[0]["id"], "bboxes": "[(0.1,0.1,0.2,0.2,0.9)]"}
    response = await async_client.post(
        "/detections", data=payload, files={"file": ("logo.png", mock_img, "image/png")}, headers=auth
    )
    assert response.status_code == 201, response.text
    assert calls["webhooks"] == []  # gated: nothing fires at creation
    assert calls["telegram"] == []

    # The worker picks the due sequence up; temporal unconfigured -> fail-open validates.
    # Notifications run as a detached task off the worker's critical path: drain them.
    assert await process_next_due_validation() is True
    await asyncio.gather(*validation_service._pending_notifications, return_exceptions=True)
    assert calls["webhooks"] == ["http://example.com/webhook-telegram"]
    assert calls["telegram"] == ["test-channel"]


@pytest.mark.asyncio
async def test_create_detection_triggers_slack_notifications(
    async_client: AsyncClient,
    detection_session: AsyncSession,
    mock_img: bytes,
    monkeypatch,
):
    """All channels (webhooks + Slack here) fire only once the worker validates the sequence."""
    monkeypatch.setattr(settings, "SEQUENCE_MIN_INTERVAL_DETS", 1)
    calls: Dict[str, List[str]] = {"webhooks": [], "slack": []}

    async def fake_dispatch_webhook(url: str, det: Detection) -> None:
        await asyncio.sleep(0)
        calls["webhooks"].append(url)

    def fake_slack_notify(slack_hook: str, title: str, text_body: str) -> object:
        calls["slack"].append(slack_hook)

        class DummyResponse:
            status_code = 200
            text = "ok"

        return DummyResponse()

    monkeypatch.setattr(validation_service, "dispatch_webhook", fake_dispatch_webhook)
    monkeypatch.setattr(telegram_client, "is_enabled", False)
    monkeypatch.setattr(slack_client, "is_enabled", True)
    monkeypatch.setattr(slack_client, "notify", fake_slack_notify)

    org = await detection_session.get(Organization, pytest.organization_table[0]["id"])
    assert org is not None
    org.slack_hook = "http://example.com/slack"
    detection_session.add(org)
    detection_session.add(Webhook(url="http://example.com/webhook-slack"))
    await detection_session.commit()

    auth = pytest.get_token(
        pytest.camera_table[0]["id"],
        ["camera"],
        pytest.camera_table[0]["organization_id"],
    )
    payload = {"pose_id": pytest.pose_table[0]["id"], "bboxes": "[(0.12,0.12,0.2,0.2,0.9)]"}
    response = await async_client.post(
        "/detections", data=payload, files={"file": ("logo.png", mock_img, "image/png")}, headers=auth
    )
    assert response.status_code == 201, response.text
    assert calls["webhooks"] == []  # gated: every channel waits for validation
    assert calls["slack"] == []

    # The worker picks the due sequence up; temporal unconfigured -> fail-open validates.
    # Notifications run as a detached task off the worker's critical path: drain them.
    assert await process_next_due_validation() is True
    await asyncio.gather(*validation_service._pending_notifications, return_exceptions=True)
    assert calls["webhooks"] == ["http://example.com/webhook-slack"]
    assert calls["slack"] == ["http://example.com/slack"]


@pytest.mark.asyncio
async def test_create_detection_enqueues_validation_on_append(
    async_client: AsyncClient, detection_session: AsyncSession, mock_img: bytes, monkeypatch
):
    """Appending a detection to an existing sequence must mark it due for validation (main path)."""
    monkeypatch.setattr(settings, "SEQUENCE_MIN_INTERVAL_DETS", 1)

    cam = pytest.camera_table[1]
    auth = pytest.get_token(cam["id"], ["camera"], cam["organization_id"])
    payload = {"pose_id": pytest.pose_table[2]["id"], "bboxes": "[(0.3,0.3,0.5,0.5,0.9)]"}

    first = await async_client.post(
        "/detections", data=payload, files={"file": ("logo.png", mock_img, "image/png")}, headers=auth
    )
    assert first.status_code == 201, first.text
    sequence_id = first.json()["sequence_id"]
    assert isinstance(sequence_id, int)
    seq = await detection_session.get(Sequence, sequence_id)
    assert seq is not None
    assert seq.validation_due_at is not None  # creation path enqueues

    # Reset the queue marker to assert the append path on its own.
    seq.validation_due_at = None
    detection_session.add(seq)
    await detection_session.commit()

    second = await async_client.post(
        "/detections", data=payload, files={"file": ("logo.png", mock_img, "image/png")}, headers=auth
    )
    assert second.status_code == 201, second.text
    assert second.json()["sequence_id"] == sequence_id  # appended, not a new sequence
    await detection_session.refresh(seq)
    assert seq.validation_due_at is not None  # append path re-enqueues


@pytest.mark.asyncio
async def test_create_detection_sequence_flow_direct(detection_session: AsyncSession, monkeypatch):
    monkeypatch.setattr(settings, "SEQUENCE_MIN_INTERVAL_DETS", 1)

    camera_id = pytest.camera_table[0]["id"]
    org_id = pytest.camera_table[0]["organization_id"]
    pose_id = pytest.pose_table[0]["id"]

    detections = DetectionCRUD(detection_session)
    organizations = OrganizationCRUD(detection_session)
    sequences = SequenceCRUD(detection_session)
    cameras = CameraCRUD(detection_session)
    poses = PoseCRUD(detection_session)
    org = await organizations.get(org_id, strict=True)
    org.telegram_id = "tg-channel"
    org.slack_hook = "http://example.com/slack-direct"
    detection_session.add(org)
    detection_session.add(Webhook(url="http://example.com/webhook-direct"))
    await detection_session.commit()

    invalid_det = Detection(
        camera_id=camera_id,
        pose_id=pose_id,
        sequence_id=None,
        bucket_key="invalid",
        bbox="[]",
    )
    detection_session.add(invalid_det)
    await detection_session.commit()

    token_payload = TokenPayload(sub=camera_id, scopes=[Role.CAMERA], organization_id=org_id)
    upload = UploadFile(filename="img.png", file=io.BytesIO(b"img"))

    det_read = await create_detection(
        bboxes="[(0.2,0.2,0.3,0.3,0.9)]",
        pose_id=pose_id,
        recorded_at=None,
        temporal_model_scores=None,
        file=upload,
        crop_files=None,
        native_crop_files=None,
        native_crop_windows=None,
        shift_x=None,
        shift_y=None,
        shift_score=None,
        shift_reference=None,
        detections=detections,
        sequences=sequences,
        cameras=cameras,
        poses=poses,
        token_payload=token_payload,
    )
    assert det_read.sequence_id is not None

    created_sequences = await sequences.fetch_all(filters=[("camera_id", camera_id), ("pose_id", pose_id)])
    assert created_sequences
    actual_sequence = max(created_sequences, key=lambda seq: seq.id or 0)

    dummy_sequence = Sequence(
        camera_id=camera_id,
        pose_id=pose_id,
        camera_azimuth=actual_sequence.camera_azimuth,
        sequence_azimuth=actual_sequence.sequence_azimuth,
        cone_angle=actual_sequence.cone_angle,
        started_at=actual_sequence.started_at,
        last_seen_at=actual_sequence.last_seen_at,
    )

    async def fake_fetch_all(*args, **kwargs):
        await asyncio.sleep(0)
        return [dummy_sequence, actual_sequence]

    monkeypatch.setattr(sequences, "fetch_all", fake_fetch_all)

    upload_again = UploadFile(filename="img-2.png", file=io.BytesIO(b"img2"))
    det_read_2 = await create_detection(
        bboxes="[(0.25,0.25,0.35,0.35,0.9)]",
        pose_id=pose_id,
        recorded_at=None,
        temporal_model_scores=None,
        file=upload_again,
        crop_files=None,
        native_crop_files=None,
        native_crop_windows=None,
        shift_x=None,
        shift_y=None,
        shift_score=None,
        shift_reference=None,
        detections=detections,
        sequences=sequences,
        cameras=cameras,
        poses=poses,
        token_payload=token_payload,
    )
    assert det_read_2.sequence_id == actual_sequence.id


@pytest.mark.parametrize(
    ("user_idx", "detection_id", "status_code", "status_detail", "expected_idx"),
    [
        (None, 1, 401, "Not authenticated", None),
        (0, 0, 422, None, None),
        (0, 10, 404, "Table Detection has no corresponding entry.", None),
        (0, 1, 200, None, 0),
        (0, 2, 200, None, 1),
        (1, 1, 200, None, 0),
        (1, 2, 200, None, 1),
        (2, 1, 403, "Access forbidden.", None),
    ],
)
@pytest.mark.asyncio
async def test_get_detection(
    async_client: AsyncClient,
    detection_session: AsyncSession,
    user_idx: Union[int, None],
    detection_id: int,
    status_code: int,
    status_detail: Union[str, None],
    expected_idx: Union[int, None],
):
    auth = None
    if isinstance(user_idx, int):
        auth = pytest.get_token(
            pytest.user_table[user_idx]["id"],
            pytest.user_table[user_idx]["role"].split(),
            pytest.user_table[user_idx]["organization_id"],
        )

    response = await async_client.get(f"/detections/{detection_id}", headers=auth)
    assert response.status_code == status_code, print(response.__dict__)
    if isinstance(status_detail, str):
        assert response.json()["detail"] == status_detail
    if response.status_code // 100 == 2:
        assert response.json() == pytest.detection_table[expected_idx]


@pytest.mark.parametrize(("scope", "expected_ids"), [("admin", [1, 2, 3, 4]), ("user", [1, 2, 3])])
@pytest.mark.asyncio
async def test_detection_pagination_applies_organization_filter_before_offset(
    async_client, detection_session, scope, expected_ids
):
    auth = pytest.get_token(1, [scope], 1)
    pages = []
    for offset in range(0, len(expected_ids), 2):
        response = await async_client.get("/detections", headers=auth, params={"limit": 2, "offset": offset})
        assert response.status_code == 200, response.text
        pages.extend(row["id"] for row in response.json())
    assert pages == expected_ids


@pytest.mark.asyncio
async def test_detection_default_page_is_bounded_and_remainder_is_accessible(async_client, detection_session):
    detection_session.add_all([
        Detection(camera_id=1, pose_id=1, bucket_key=f"page-frame-{i}", bbox="[]") for i in range(101)
    ])
    await detection_session.commit()
    auth = pytest.get_token(1, ["admin"], 1)
    first = await async_client.get("/detections", headers=auth)
    second = await async_client.get("/detections", headers=auth, params={"offset": 100})
    assert first.status_code == second.status_code == 200
    assert len(first.json()) == 100
    assert len(second.json()) == 5
    assert [row["id"] for row in first.json() + second.json()] == list(range(1, 106))


@pytest.mark.parametrize(
    ("endpoint", "query"),
    [
        ("/detections", "limit=501"),
        ("/detections", "limit=0"),
        ("/detections", "offset=-1"),
        ("/alerts/unlabeled/latest", "limit=101"),
        ("/alerts/unlabeled/latest", "offset=-1"),
        ("/alerts/all/fromdate", "from_date=2026-10-10&limit=101"),
        ("/sequences/all/fromdate", "from_date=2026-10-10&limit=101"),
        ("/sequences/all/fromdate", "from_date=2026-10-10&offset=-1"),
    ],
)
@pytest.mark.asyncio
async def test_list_endpoints_reject_unbounded_or_negative_pages(async_client, endpoint, query):
    response = await async_client.get(f"{endpoint}?{query}", headers=pytest.get_token(1, ["admin"], 1))
    assert response.status_code == 422


@pytest.mark.parametrize(
    ("user_idx", "status_code", "status_detail", "expected_result"),
    [
        (None, 401, "Not authenticated", None),
        (0, 200, None, pytest.detection_table),
        (1, 200, None, pytest.detection_table[:3]),
    ],
)
@pytest.mark.asyncio
async def test_fetch_detections(
    async_client: AsyncClient,
    detection_session: AsyncSession,
    user_idx: Union[int, None],
    status_code: int,
    status_detail: Union[str, None],
    expected_result: Union[List[Dict[str, Any]], None],
):
    auth = None
    if isinstance(user_idx, int):
        auth = pytest.get_token(
            pytest.user_table[user_idx]["id"],
            pytest.user_table[user_idx]["role"].split(),
            pytest.user_table[user_idx]["organization_id"],
        )

    response = await async_client.get("/detections", headers=auth)
    assert response.status_code == status_code, print(response.__dict__)
    if isinstance(status_detail, str):
        assert response.json()["detail"] == status_detail
    if response.status_code // 100 == 2:
        assert response.json() == expected_result


@pytest.mark.parametrize(
    ("user_idx", "detection_id", "status_code", "status_detail"),
    [
        (None, 1, 401, "Not authenticated"),
        (0, 100, 404, "Table Detection has no corresponding entry."),
        (0, 1, 200, None),
        (1, 1, 200, None),
        (2, 1, 403, "Access forbidden."),
    ],
)
@pytest.mark.asyncio
async def test_get_detection_url(
    async_client: AsyncClient,
    detection_session: AsyncSession,
    mock_img: bytes,
    user_idx: Union[int, None],
    detection_id: Union[int, None],
    status_code: int,
    status_detail: Union[str, None],
):
    auth = None
    if isinstance(user_idx, int):
        auth = pytest.get_token(
            pytest.user_table[user_idx]["id"],
            pytest.user_table[user_idx]["role"].split(),
            pytest.user_table[user_idx]["organization_id"],
        )

    response = await async_client.get(f"/detections/{detection_id}/url", headers=auth)
    assert response.status_code == status_code, print(response.__dict__)
    if isinstance(status_detail, str):
        assert response.json()["detail"] == status_detail
    if response.status_code // 100 == 2:
        assert isinstance(response.json()["url"], str)
        assert response.json()["url"].startswith("http://")


@pytest.mark.parametrize(
    ("user_idx", "detection_id", "status_code", "status_detail"),
    [
        (None, 1, 401, "Not authenticated"),
        (0, 0, 422, None),
        (0, 100, 404, "Table Detection has no corresponding entry."),
        (0, 1, 200, None),
        (0, 2, 200, None),
        (1, 1, 403, None),
        (1, 2, 403, None),
    ],
)
@pytest.mark.asyncio
async def test_delete_detection(
    async_client: AsyncClient,
    detection_session: AsyncSession,
    user_idx: Union[int, None],
    detection_id: int,
    status_code: int,
    status_detail: Union[str, None],
):
    auth = None
    if isinstance(user_idx, int):
        auth = pytest.get_token(
            pytest.user_table[user_idx]["id"],
            pytest.user_table[user_idx]["role"].split(),
            pytest.user_table[user_idx]["organization_id"],
        )

    response = await async_client.delete(f"/detections/{detection_id}", headers=auth)
    assert response.status_code == status_code, print(response.__dict__)
    if isinstance(status_detail, str):
        assert response.json()["detail"] == status_detail
    if response.status_code // 100 == 2:
        assert response.json() is None


@pytest.mark.asyncio
async def test_delete_detection_keeps_frame_until_last_reference(
    async_client: AsyncClient, detection_session: AsyncSession, mock_img: bytes
):
    cam = pytest.camera_table[1]
    cam_auth = pytest.get_token(cam["id"], ["camera"], cam["organization_id"])
    admin_auth = pytest.get_token(
        pytest.user_table[0]["id"], pytest.user_table[0]["role"].split(), pytest.user_table[0]["organization_id"]
    )
    response = await async_client.post(
        "/detections",
        data={"pose_id": 3, "bboxes": "[(0.6,0.6,0.7,0.7,0.6),(0.2,0.2,0.3,0.3,0.8)]"},
        files={"file": ("frame.jpg", mock_img, "image/jpeg")},
        headers=cam_auth,
    )
    assert response.status_code == 201, response.text
    bucket_key = response.json()["bucket_key"]
    dets = (await detection_session.exec(select(Detection).where(Detection.bucket_key == bucket_key))).all()  # type: ignore[attr-defined]
    assert len(dets) == 2
    bucket = s3_service.get_bucket(s3_service.resolve_bucket_name(cam["organization_id"]))
    # The sibling detection still uses the frame
    response = await async_client.delete(f"/detections/{dets[0].id}", headers=admin_auth)
    assert response.status_code == 200
    assert bucket.check_file_existence(bucket_key)
    response = await async_client.delete(f"/detections/{dets[1].id}", headers=admin_auth)
    assert response.status_code == 200
    assert not bucket.check_file_existence(bucket_key)


@pytest.mark.asyncio
async def test_delete_detection_keeps_camera_image(
    async_client: AsyncClient, detection_session: AsyncSession, mock_img: bytes
):
    """A detection frame and a last image with the same bytes in the same second share a key"""
    cam = pytest.camera_table[0]
    cam_auth = pytest.get_token(cam["id"], ["camera"], cam["organization_id"])
    admin_auth = pytest.get_token(
        pytest.user_table[0]["id"], pytest.user_table[0]["role"].split(), pytest.user_table[0]["organization_id"]
    )
    with patch("app.services.storage.utcnow", return_value=datetime(2026, 7, 29, 12, 0, 5)):
        response = await async_client.post(
            "/detections",
            data={"pose_id": 1, "bboxes": "[(0.6,0.6,0.7,0.7,0.6)]"},
            files={"file": ("frame.jpg", mock_img, "image/jpeg")},
            headers=cam_auth,
        )
        assert response.status_code == 201, response.text
        detection = response.json()
        response = await async_client.patch(
            "/cameras/image", files={"file": ("frame.jpg", mock_img, "image/jpeg")}, headers=cam_auth
        )
        assert response.status_code == 200
    assert response.json()["last_image"] == detection["bucket_key"]
    response = await async_client.delete(f"/detections/{detection['id']}", headers=admin_auth)
    assert response.status_code == 200
    bucket = s3_service.get_bucket(s3_service.resolve_bucket_name(cam["organization_id"]))
    assert bucket.check_file_existence(detection["bucket_key"])


@pytest.mark.asyncio
async def test_delete_detection_deletes_crop(
    async_client: AsyncClient, detection_session: AsyncSession, mock_img: bytes
):
    cam = pytest.camera_table[1]
    cam_auth = pytest.get_token(cam["id"], ["camera"], cam["organization_id"])
    admin_auth = pytest.get_token(
        pytest.user_table[0]["id"], pytest.user_table[0]["role"].split(), pytest.user_table[0]["organization_id"]
    )
    response = await async_client.post(
        "/detections",
        data={"pose_id": 3, "bboxes": "[(0.6,0.6,0.7,0.7,0.6)]"},
        files={
            "file": ("frame.jpg", mock_img, "image/jpeg"),
            "crop": ("crop.jpg", mock_img, "image/jpeg"),
        },
        headers=cam_auth,
    )
    assert response.status_code == 201, response.text
    detection = response.json()
    bucket = s3_service.get_bucket(s3_service.resolve_bucket_name(cam["organization_id"]))
    assert bucket.check_file_existence(detection["crop_bucket_key"])
    response = await async_client.delete(f"/detections/{detection['id']}", headers=admin_auth)
    assert response.status_code == 200
    assert not bucket.check_file_existence(detection["crop_bucket_key"])
    assert not bucket.check_file_existence(detection["bucket_key"])


async def _post_detection_with_crop(async_client: AsyncClient, frame: bytes, crop: bytes) -> Dict[str, Any]:
    cam = pytest.camera_table[1]
    response = await async_client.post(
        "/detections",
        data={"pose_id": 3, "bboxes": "[(0.6,0.6,0.7,0.7,0.6)]"},
        files={"file": ("frame.jpg", frame, "image/jpeg"), "crop": ("crop.jpg", crop, "image/jpeg")},
        headers=pytest.get_token(cam["id"], ["camera"], cam["organization_id"]),
    )
    assert response.status_code == 201, response.text
    return response.json()


def _admin_auth() -> Dict[str, str]:
    user = pytest.user_table[0]
    return pytest.get_token(user["id"], user["role"].split(), user["organization_id"])


@pytest.mark.asyncio
async def test_delete_detection_keeps_crop_until_last_reference(
    async_client: AsyncClient, detection_session: AsyncSession, mock_img: bytes
):
    """Two requests in the same second with the same crop share its key, whatever their frames"""
    with patch("app.services.storage.utcnow", return_value=datetime(2026, 7, 29, 12, 0, 5)):
        first = await _post_detection_with_crop(async_client, mock_img, mock_img + b"crop")
        second = await _post_detection_with_crop(async_client, mock_img + b"next", mock_img + b"crop")
    assert first["crop_bucket_key"] == second["crop_bucket_key"]
    assert first["bucket_key"] != second["bucket_key"]
    bucket = s3_service.get_bucket(s3_service.resolve_bucket_name(pytest.camera_table[1]["organization_id"]))
    response = await async_client.delete(f"/detections/{first['id']}", headers=_admin_auth())
    assert response.status_code == 200
    assert bucket.check_file_existence(first["crop_bucket_key"])
    assert not bucket.check_file_existence(first["bucket_key"])
    response = await async_client.delete(f"/detections/{second['id']}", headers=_admin_auth())
    assert response.status_code == 200
    assert not bucket.check_file_existence(second["crop_bucket_key"])


@pytest.mark.asyncio
async def test_delete_detection_deletes_own_crop_of_shared_frame(
    async_client: AsyncClient, detection_session: AsyncSession, mock_img: bytes
):
    with patch("app.services.storage.utcnow", return_value=datetime(2026, 7, 29, 12, 0, 5)):
        first = await _post_detection_with_crop(async_client, mock_img, mock_img + b"crop")
        second = await _post_detection_with_crop(async_client, mock_img, mock_img + b"other crop")
    assert first["bucket_key"] == second["bucket_key"]
    bucket = s3_service.get_bucket(s3_service.resolve_bucket_name(pytest.camera_table[1]["organization_id"]))
    response = await async_client.delete(f"/detections/{first['id']}", headers=_admin_auth())
    assert response.status_code == 200
    assert not bucket.check_file_existence(first["crop_bucket_key"])
    assert bucket.check_file_existence(second["crop_bucket_key"])
    assert bucket.check_file_existence(first["bucket_key"])


@pytest.mark.asyncio
async def test_delete_detection_keeps_objects_when_row_deletion_fails(
    async_client: AsyncClient, detection_session: AsyncSession, mock_img: bytes
):
    detection = await _post_detection_with_crop(async_client, mock_img, mock_img + b"crop")
    error = HTTPException(status_code=500, detail="Database failure.")
    with patch.object(DetectionCRUD, "delete", side_effect=error):
        response = await async_client.delete(f"/detections/{detection['id']}", headers=_admin_auth())
    assert response.status_code == 500
    bucket = s3_service.get_bucket(s3_service.resolve_bucket_name(pytest.camera_table[1]["organization_id"]))
    assert bucket.check_file_existence(detection["crop_bucket_key"])
    assert bucket.check_file_existence(detection["bucket_key"])


@pytest.mark.parametrize(
    "error",
    [
        ClientError({"Error": {"Code": "AccessDenied", "Message": "denied"}}, "DeleteObject"),
        EndpointConnectionError(endpoint_url="http://s3"),
    ],
)
@pytest.mark.asyncio
async def test_delete_detection_survives_failed_object_deletions(
    async_client: AsyncClient, detection_session: AsyncSession, mock_img: bytes, error: Exception
):
    """The row is committed before the objects are deleted: a failure only leaves objects, and one does not stop the other"""
    detection = await _post_detection_with_crop(async_client, mock_img, mock_img + b"crop")
    with patch("app.services.storage.S3Bucket.delete_file", side_effect=error) as delete_file:
        response = await async_client.delete(f"/detections/{detection['id']}", headers=_admin_auth())
    assert response.status_code == 200
    assert {call.args[0] for call in delete_file.call_args_list} == {
        detection["crop_bucket_key"],
        detection["bucket_key"],
    }
    response = await async_client.get(f"/detections/{detection['id']}", headers=_admin_auth())
    assert response.status_code == 404


@pytest.mark.parametrize(
    "error",
    [
        ClientError({"Error": {"Code": "AccessDenied", "Message": "denied"}}, "HeadBucket"),
        EndpointConnectionError(endpoint_url="http://s3"),
    ],
)
@pytest.mark.asyncio
async def test_delete_detection_survives_unreachable_uncached_bucket(
    async_client: AsyncClient, detection_session: AsyncSession, mock_img: bytes, error: Exception
):
    """A worker without the bucket in cache gets a ValueError from S3Bucket, not a botocore error"""
    detection = await _post_detection_with_crop(async_client, mock_img, mock_img + b"crop")
    with (
        patch.dict(s3_service._buckets, clear=True),
        patch.object(s3_service._s3, "head_bucket", side_effect=error) as head_bucket,
    ):
        response = await async_client.delete(f"/detections/{detection['id']}", headers=_admin_auth())
    assert response.status_code == 200
    assert head_bucket.call_count == 2
    response = await async_client.get(f"/detections/{detection['id']}", headers=_admin_auth())
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_create_detection_creates_sequence(
    async_client: AsyncClient, detection_session: AsyncSession, monkeypatch
):
    # Force sequence creation on first detection
    monkeypatch.setattr(settings, "SEQUENCE_MIN_INTERVAL_DETS", 1)
    mock_img = b"img"
    auth = pytest.get_token(pytest.camera_table[0]["id"], ["camera"], pytest.camera_table[0]["organization_id"])
    pose = Pose(camera_id=pytest.camera_table[0]["id"], azimuth=120.0)
    detection_session.add(pose)
    await detection_session.commit()
    await detection_session.refresh(pose)
    payload = {
        "pose_id": pose.id,
        "bboxes": "[(0.1,0.1,0.2,0.2,0.9)]",
    }
    resp = await async_client.post(
        "/detections", data=payload, files={"file": ("img.png", mock_img, "image/png")}, headers=auth
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["sequence_id"] is not None

    seq_res = await detection_session.get(Sequence, data["sequence_id"])
    assert seq_res is not None
    assert seq_res.sequence_azimuth is not None
    assert seq_res.cone_angle is not None
    camera = await detection_session.get(Camera, pytest.camera_table[0]["id"])
    assert camera is not None
    expected_sequence_azimuth, expected_cone_angle = resolve_cone(
        float(pose.azimuth),
        str(payload["bboxes"]),
        camera.angle_of_view,
    )
    assert seq_res.sequence_azimuth == pytest.approx(expected_sequence_azimuth)
    assert seq_res.cone_angle == pytest.approx(expected_cone_angle)
    # Detection references the sequence
    det_res = await detection_session.get(Detection, data["id"])
    assert det_res is not None
    assert det_res.sequence_id == seq_res.id


@pytest.mark.asyncio
async def test_create_detection_creates_sequence_after_threshold(
    async_client: AsyncClient,
    detection_session: AsyncSession,
    mock_img: bytes,
    monkeypatch,
):
    monkeypatch.setattr(settings, "SEQUENCE_MIN_INTERVAL_DETS", 2)
    auth = pytest.get_token(
        pytest.camera_table[0]["id"],
        ["camera"],
        pytest.camera_table[0]["organization_id"],
    )

    pose = Pose(camera_id=pytest.camera_table[0]["id"], azimuth=130.0)
    detection_session.add(pose)
    await detection_session.commit()
    await detection_session.refresh(pose)

    async def count_sequences() -> int:
        res = await detection_session.exec(select(Sequence))
        return len(res.all())

    base_seq = await count_sequences()

    resp1 = await async_client.post(
        "/detections",
        data={"pose_id": pose.id, "bboxes": "[(0.10,0.10,0.20,0.20,0.9)]"},
        files={"file": ("logo.png", mock_img, "image/png")},
        headers=auth,
    )
    assert resp1.status_code == 201, resp1.text
    det_id_1 = resp1.json()["id"]
    assert resp1.json()["sequence_id"] is None
    assert await count_sequences() == base_seq

    resp2 = await async_client.post(
        "/detections",
        data={"pose_id": pose.id, "bboxes": "[(0.12,0.12,0.22,0.22,0.9)]"},
        files={"file": ("logo.png", mock_img, "image/png")},
        headers=auth,
    )
    assert resp2.status_code == 201, resp2.text
    det_id_2 = resp2.json()["id"]
    seq_id = resp2.json()["sequence_id"]
    assert isinstance(seq_id, int)
    assert await count_sequences() == base_seq + 1

    det1_res = await detection_session.exec(
        select(Detection).where(Detection.id == det_id_1).execution_options(populate_existing=True)
    )
    det2_res = await detection_session.exec(
        select(Detection).where(Detection.id == det_id_2).execution_options(populate_existing=True)
    )
    det1 = det1_res.one()
    det2 = det2_res.one()
    assert det1.sequence_id == seq_id
    assert det2.sequence_id == seq_id


@pytest.mark.asyncio
async def test_attach_sequence_to_alert_creates_alert(detection_session: AsyncSession):
    seq_crud = SequenceCRUD(detection_session)
    alert_crud = AlertCRUD(detection_session)
    cam_crud = CameraCRUD(detection_session)
    now = utcnow()
    cam1 = await detection_session.get(Camera, 1)
    assert cam1 is not None
    cam2 = Camera(
        organization_id=1,
        name="cam-3",
        angle_of_view=90.0,
        elevation=100.0,
        lat=3.7,
        lon=-45.0,
        is_trustable=True,
        last_active_at=now,
        last_image=None,
        created_at=now,
    )
    detection_session.add(cam2)
    await detection_session.commit()
    await detection_session.refresh(cam2)

    seq1 = Sequence(
        camera_id=cam1.id,
        pose_id=None,
        camera_azimuth=0.0,
        sequence_azimuth=0.0,
        cone_angle=90.0,
        is_wildfire=None,
        is_validated=True,
        started_at=now - timedelta(seconds=30),
        last_seen_at=now - timedelta(seconds=20),
    )
    seq2 = Sequence(
        camera_id=cam2.id,
        pose_id=None,
        camera_azimuth=5.0,
        sequence_azimuth=5.0,
        cone_angle=90.0,
        is_wildfire=None,
        is_validated=True,
        started_at=now - timedelta(seconds=25),
        last_seen_at=now - timedelta(seconds=10),
    )
    detection_session.add(seq1)
    detection_session.add(seq2)
    await detection_session.commit()
    await detection_session.refresh(seq1)
    await detection_session.refresh(seq2)

    await _attach_sequence_to_alert(seq2, cam2, cam_crud, seq_crud, alert_crud)

    alerts = await alert_crud.fetch_all()
    assert len(alerts) == 1
    alert = alerts[0]
    assert alert.started_at == min(seq1.started_at, seq2.started_at)
    assert alert.last_seen_at == max(seq1.last_seen_at, seq2.last_seen_at)
    assert alert.lat is not None
    assert alert.lon is not None

    mappings_res = await detection_session.exec(select(AlertSequence))
    mappings = mappings_res.all()
    assert {(m.alert_id, m.sequence_id) for m in mappings} == {(alert.id, seq1.id), (alert.id, seq2.id)}


@pytest.mark.asyncio
async def test_relabel_back_to_wildfire_merges_into_triangulated_alert(detection_session: AsyncSession):
    """other_smoke -> wildfire_smoke, hours later: the lonely alert is absorbed back into the
    triangulated one, and the sequence is never left without an alert."""
    seq_crud = SequenceCRUD(detection_session)
    alert_crud = AlertCRUD(detection_session)
    cam_crud = CameraCRUD(detection_session)
    now = utcnow()
    # Older than SEQUENCE_RELAXATION_SECONDS: only the sequence-anchored window finds the neighbour
    past = now - timedelta(seconds=settings.SEQUENCE_RELAXATION_SECONDS + 3600)
    cam1 = await detection_session.get(Camera, 1)
    assert cam1 is not None
    cam2 = Camera(
        organization_id=1,
        name="cam-3",
        angle_of_view=90.0,
        elevation=100.0,
        lat=3.7,
        lon=-45.0,
        is_trustable=True,
        last_active_at=now,
        last_image=None,
        created_at=now,
    )
    detection_session.add(cam2)
    await detection_session.commit()
    await detection_session.refresh(cam2)

    seq1, seq2 = (
        Sequence(
            camera_id=cam.id,
            pose_id=None,
            camera_azimuth=azimuth,
            sequence_azimuth=azimuth,
            cone_angle=90.0,
            is_wildfire=None,
            is_validated=True,
            started_at=past,
            last_seen_at=past + timedelta(seconds=20),
        )
        for cam, azimuth in ((cam1, 0.0), (cam2, 5.0))
    )
    detection_session.add_all([seq1, seq2])
    await detection_session.commit()
    await detection_session.refresh(seq1)
    await detection_session.refresh(seq2)
    alert_id = await _attach_sequence_to_alert(seq2, cam2, cam_crud, seq_crud, alert_crud, anchor_on_sequence=True)
    assert alert_id is not None

    async def relabel(label: AnnotationType) -> None:
        await label_sequence(
            payload=SequenceLabel(is_wildfire=label),
            sequence_id=seq2.id,
            cameras=cam_crud,
            sequences=seq_crud,
            alerts=alert_crud,
            session=detection_session,
            token_payload=TokenPayload(sub=1, scopes=[Role.ADMIN], organization_id=1),
        )

    async def links() -> set:
        return {(m.alert_id, m.sequence_id) for m in (await detection_session.exec(select(AlertSequence))).all()}

    await relabel(AnnotationType.OTHER_SMOKE)
    lonely = {aid for aid, sid in await links() if sid == seq2.id}
    assert lonely
    assert alert_id not in lonely

    await relabel(AnnotationType.WILDFIRE_SMOKE)
    assert await links() == {(alert_id, seq1.id), (alert_id, seq2.id)}
    assert [a.id for a in await alert_crud.fetch_all()] == [alert_id]


@pytest.mark.asyncio
async def test_attach_sequence_does_not_bridge_to_distant_alert(detection_session: AsyncSession):
    """
    Regression guard for the bridging bug.

    Geometry (from the dev-API replay):
      - cam7 (48.260, 2.706) NNW + cam5 (48.379, 2.821) W  → triangulate at ~(48.39, 2.66)  [smoke A]
      - cam7 NNW + cam2 (48.478, 2.424) ENE                → triangulate at ~(48.51, 2.59)  [smoke B]

    If cam7's sequence is already linked to the smoke-A alert, adding a cam2 sequence whose
    only clique with an existing sequence is `{cam7-seq, cam2-seq}` must NOT drag the new
    sequence into the smoke-A alert — its clique barycenter sits >14 km away from A.
    """
    seq_crud = SequenceCRUD(detection_session)
    alert_crud = AlertCRUD(detection_session)
    cam_crud = CameraCRUD(detection_session)
    now = utcnow()

    cam2 = Camera(
        organization_id=1,
        name="videlles-02",
        angle_of_view=54.2,
        elevation=110.0,
        lat=48.4783,
        lon=2.4242,
        is_trustable=True,
        last_active_at=now,
        last_image=None,
        created_at=now,
    )
    cam5 = Camera(
        organization_id=1,
        name="moret-01",
        angle_of_view=54.2,
        elevation=110.0,
        lat=48.3792,
        lon=2.8208,
        is_trustable=True,
        last_active_at=now,
        last_image=None,
        created_at=now,
    )
    cam7 = Camera(
        organization_id=1,
        name="nemours-01",
        angle_of_view=54.2,
        elevation=110.0,
        lat=48.2605,
        lon=2.7064,
        is_trustable=True,
        last_active_at=now,
        last_image=None,
        created_at=now,
    )
    detection_session.add_all([cam2, cam5, cam7])
    await detection_session.commit()
    await detection_session.refresh(cam2)
    await detection_session.refresh(cam5)
    await detection_session.refresh(cam7)

    # Smoke A: cam7 NNW + cam5 W
    seq_cam7 = Sequence(
        camera_id=cam7.id,
        pose_id=1,
        camera_azimuth=0.0,
        sequence_azimuth=-17.5,
        cone_angle=1.4,
        is_wildfire=None,
        is_validated=True,
        started_at=now - timedelta(seconds=30),
        last_seen_at=now - timedelta(seconds=20),
    )
    seq_cam5 = Sequence(
        camera_id=cam5.id,
        pose_id=2,
        camera_azimuth=280.0,
        sequence_azimuth=276.5,
        cone_angle=3.0,
        is_wildfire=None,
        is_validated=True,
        started_at=now - timedelta(seconds=25),
        last_seen_at=now - timedelta(seconds=15),
    )
    detection_session.add_all([seq_cam7, seq_cam5])
    await detection_session.commit()
    await detection_session.refresh(seq_cam7)
    await detection_session.refresh(seq_cam5)

    # Step 1 — attach cam5 sequence triangulates with cam7, creates smoke-A alert.
    smoke_a_alert_id = await _attach_sequence_to_alert(seq_cam5, cam5, cam_crud, seq_crud, alert_crud)
    assert smoke_a_alert_id is not None
    smoke_a = await alert_crud.get(smoke_a_alert_id, strict=True)
    assert smoke_a.lat is not None
    assert smoke_a.lon is not None

    # Step 2 — new cam2 sequence whose cone crosses cam7's far from smoke A.
    seq_cam2 = Sequence(
        camera_id=cam2.id,
        pose_id=3,
        camera_azimuth=60.0,
        sequence_azimuth=75.2,
        cone_angle=1.4,
        is_wildfire=None,
        is_validated=True,
        started_at=now - timedelta(seconds=5),
        last_seen_at=now,
    )
    detection_session.add(seq_cam2)
    await detection_session.commit()
    await detection_session.refresh(seq_cam2)

    target_id = await _attach_sequence_to_alert(seq_cam2, cam2, cam_crud, seq_crud, alert_crud)

    # The cam2 sequence must land on a NEW alert, not the smoke-A one.
    assert target_id is not None
    assert target_id != smoke_a_alert_id

    # And it must not have been retroactively linked to smoke A.
    mappings_res = await detection_session.exec(select(AlertSequence).where(AlertSequence.alert_id == smoke_a_alert_id))
    seqs_in_a = {m.sequence_id for m in mappings_res.all()}
    assert seq_cam2.id not in seqs_in_a


@pytest.mark.asyncio
async def test_create_detection_uses_payload_recorded_at(
    async_client: AsyncClient, detection_session: AsyncSession, mock_img: bytes
):
    auth = pytest.get_token(
        pytest.camera_table[0]["id"],
        ["camera"],
        pytest.camera_table[0]["organization_id"],
    )
    recorded_at = datetime(2024, 1, 15, 10, 30, 0, 123456)
    payload = {
        "pose_id": pytest.pose_table[0]["id"],
        "bboxes": "[(0.1,0.1,0.2,0.2,0.9)]",
        "recorded_at": recorded_at.isoformat(),
    }
    response = await async_client.post(
        "/detections", data=payload, files={"file": ("logo.png", mock_img, "image/png")}, headers=auth
    )
    assert response.status_code == 201, response.text

    det = await detection_session.get(Detection, response.json()["id"])
    assert det is not None
    assert det.recorded_at == recorded_at


@pytest.mark.asyncio
async def test_create_detection_converts_aware_recorded_at_to_utc(
    async_client: AsyncClient, detection_session: AsyncSession, mock_img: bytes
):
    auth = pytest.get_token(
        pytest.camera_table[0]["id"],
        ["camera"],
        pytest.camera_table[0]["organization_id"],
    )
    # A France-local (UTC+2) capture time must be stored as the equivalent naive-UTC instant.
    aware = datetime(2024, 7, 1, 10, 30, 0, 123456, tzinfo=timezone(timedelta(hours=2)))
    payload = {
        "pose_id": pytest.pose_table[0]["id"],
        "bboxes": "[(0.1,0.1,0.2,0.2,0.9)]",
        "recorded_at": aware.isoformat(),
    }
    response = await async_client.post(
        "/detections", data=payload, files={"file": ("logo.png", mock_img, "image/png")}, headers=auth
    )
    assert response.status_code == 201, response.text

    det = await detection_session.get(Detection, response.json()["id"])
    assert det is not None
    assert det.recorded_at == datetime(2024, 7, 1, 8, 30, 0, 123456)
    assert det.recorded_at.tzinfo is None


@pytest.mark.asyncio
async def test_create_detection_defaults_recorded_at_to_now(
    async_client: AsyncClient, detection_session: AsyncSession, mock_img: bytes
):
    auth = pytest.get_token(
        pytest.camera_table[0]["id"],
        ["camera"],
        pytest.camera_table[0]["organization_id"],
    )
    payload = {"pose_id": pytest.pose_table[0]["id"], "bboxes": "[(0.1,0.1,0.2,0.2,0.9)]"}
    response = await async_client.post(
        "/detections", data=payload, files={"file": ("logo.png", mock_img, "image/png")}, headers=auth
    )
    assert response.status_code == 201, response.text

    det = await detection_session.get(Detection, response.json()["id"])
    assert det is not None
    # When the engine omits recorded_at it falls back to the server clock, lining up with created_at.
    assert abs((det.recorded_at - det.created_at).total_seconds()) < 5


@pytest.mark.asyncio
async def test_create_detection_sequence_starts_at_first_detection_capture(
    async_client: AsyncClient, detection_session: AsyncSession, mock_img: bytes, monkeypatch
):
    monkeypatch.setattr(settings, "SEQUENCE_MIN_INTERVAL_DETS", 2)
    auth = pytest.get_token(
        pytest.camera_table[0]["id"],
        ["camera"],
        pytest.camera_table[0]["organization_id"],
    )
    pose = Pose(camera_id=pytest.camera_table[0]["id"], azimuth=130.0)
    detection_session.add(pose)
    await detection_session.commit()
    await detection_session.refresh(pose)

    # Capture times deliberately far from the server clock: the sequence must start at the first
    # detection's recorded_at, not created_at, so the platform shows one consistent time.
    first_capture = datetime(2024, 1, 15, 10, 30, 0)
    for idx, recorded_at in enumerate((first_capture, first_capture + timedelta(seconds=30))):
        response = await async_client.post(
            "/detections",
            data={
                "pose_id": pose.id,
                "bboxes": f"[(0.1{idx},0.1{idx},0.2{idx},0.2{idx},0.9)]",
                "recorded_at": recorded_at.isoformat(),
            },
            files={"file": ("logo.png", mock_img, "image/png")},
            headers=auth,
        )
        assert response.status_code == 201, response.text

    seq_id = response.json()["sequence_id"]
    assert isinstance(seq_id, int)
    seq = await detection_session.get(Sequence, seq_id)
    assert seq is not None
    assert seq.started_at == first_capture


@pytest.mark.asyncio
async def test_create_detection_sequence_starts_at_earliest_capture_on_backlog_flush(
    async_client: AsyncClient, detection_session: AsyncSession, mock_img: bytes, monkeypatch
):
    monkeypatch.setattr(settings, "SEQUENCE_MIN_INTERVAL_DETS", 2)
    auth = pytest.get_token(
        pytest.camera_table[0]["id"],
        ["camera"],
        pytest.camera_table[0]["organization_id"],
    )
    pose = Pose(camera_id=pytest.camera_table[0]["id"], azimuth=130.0)
    detection_session.add(pose)
    await detection_session.commit()
    await detection_session.refresh(pose)

    # Backlog flush: uploads arrive out of capture order — the second upload carries the
    # earlier capture time. started_at must be the earliest recorded_at, not the first insert's.
    earliest_capture = datetime(2024, 1, 15, 10, 30, 0)
    for idx, recorded_at in enumerate((earliest_capture + timedelta(seconds=30), earliest_capture)):
        response = await async_client.post(
            "/detections",
            data={
                "pose_id": pose.id,
                "bboxes": f"[(0.1{idx},0.1{idx},0.2{idx},0.2{idx},0.9)]",
                "recorded_at": recorded_at.isoformat(),
            },
            files={"file": ("logo.png", mock_img, "image/png")},
            headers=auth,
        )
        assert response.status_code == 201, response.text

    seq_id = response.json()["sequence_id"]
    assert isinstance(seq_id, int)
    seq = await detection_session.get(Sequence, seq_id)
    assert seq is not None
    assert seq.started_at == earliest_capture


@pytest.mark.asyncio
async def test_create_detection_stores_engine_temporal_score(
    async_client: AsyncClient, detection_session: AsyncSession, mock_img: bytes, monkeypatch
):
    """A score computed on the device lands on the sequence with 'engine' provenance and only
    ever rises (a lower later score, or a frame without one, keeps the previous verdict)."""
    monkeypatch.setattr(settings, "SEQUENCE_MIN_INTERVAL_DETS", 2)
    auth = pytest.get_token(
        pytest.camera_table[0]["id"],
        ["camera"],
        pytest.camera_table[0]["organization_id"],
    )
    pose = Pose(camera_id=pytest.camera_table[0]["id"], azimuth=130.0)
    detection_session.add(pose)
    await detection_session.commit()
    await detection_session.refresh(pose)

    for idx, score in enumerate(("[0.15]", "[0.62]")):
        response = await async_client.post(
            "/detections",
            data={
                "pose_id": pose.id,
                "bboxes": f"[(0.1{idx},0.1{idx},0.2{idx},0.2{idx},0.9)]",
                "temporal_model_scores": score,
            },
            files={"file": ("logo.png", mock_img, "image/png")},
            headers=auth,
        )
        assert response.status_code == 201, response.text

    seq = await detection_session.get(Sequence, response.json()["sequence_id"])
    assert seq is not None
    assert seq.temporal_model_score == pytest.approx(0.62)
    assert seq.temporal_api_version == TEMPORAL_SCORE_SOURCE_ENGINE
    assert seq.temporal_model_version is None
    assert seq.validation_due_at is not None  # still queued: the worker applies the threshold

    for idx, data in enumerate(({"temporal_model_scores": "[0.3]"}, {})):
        response = await async_client.post(
            "/detections",
            data={"pose_id": pose.id, "bboxes": f"[(0.1{idx + 2},0.1{idx + 2},0.2{idx + 2},0.2{idx + 2},0.9)]", **data},
            files={"file": ("logo.png", mock_img, "image/png")},
            headers=auth,
        )
        assert response.status_code == 201, response.text
        assert response.json()["sequence_id"] == seq.id
        await detection_session.refresh(seq)
        assert seq.temporal_model_score == pytest.approx(0.62)
        assert seq.temporal_api_version == TEMPORAL_SCORE_SOURCE_ENGINE


@pytest.mark.asyncio
async def test_create_detection_scores_each_bbox_sequence(
    async_client: AsyncClient, detection_session: AsyncSession, mock_img: bytes, monkeypatch
):
    """Two objects on one frame: each sequence gets the score of its own bbox."""
    monkeypatch.setattr(settings, "SEQUENCE_MIN_INTERVAL_DETS", 1)
    auth = pytest.get_token(
        pytest.camera_table[0]["id"],
        ["camera"],
        pytest.camera_table[0]["organization_id"],
    )
    pose = Pose(camera_id=pytest.camera_table[0]["id"], azimuth=130.0)
    detection_session.add(pose)
    await detection_session.commit()
    await detection_session.refresh(pose)

    response = await async_client.post(
        "/detections",
        data={
            "pose_id": pose.id,
            "bboxes": "[(0.1,0.1,0.2,0.2,0.9),(0.6,0.6,0.7,0.7,0.8)]",
            "temporal_model_scores": "[0.62,0.15]",
        },
        files={"file": ("logo.png", mock_img, "image/png")},
        headers=auth,
    )
    assert response.status_code == 201, response.text

    res = await detection_session.exec(select(Sequence).where(Sequence.pose_id == pose.id).order_by(Sequence.id))
    assert sorted(seq.temporal_model_score for seq in res.all()) == pytest.approx([0.15, 0.62])


@pytest.mark.parametrize("scores", ["[-0.1]", "[1.5]", "[nan]", "0.5", "[0.5,0.6]", "[]"])
@pytest.mark.asyncio
async def test_create_detection_rejects_invalid_temporal_scores(
    async_client: AsyncClient, mock_img: bytes, scores: str
):
    """Out-of-range or malformed scores fail the pattern; a count mismatch with bboxes is a 422 too."""
    auth = pytest.get_token(
        pytest.camera_table[0]["id"],
        ["camera"],
        pytest.camera_table[0]["organization_id"],
    )
    response = await async_client.post(
        "/detections",
        data={
            "pose_id": pytest.pose_table[0]["id"],
            "bboxes": "[(0.1,0.1,0.2,0.2,0.9)]",
            "temporal_model_scores": scores,
        },
        files={"file": ("logo.png", mock_img, "image/png")},
        headers=auth,
    )
    assert response.status_code == 422, response.text


@pytest.mark.asyncio
async def test_attach_sequence_merges_same_event_alerts(detection_session: AsyncSession):
    """
    Regression guard for the duplicate-alert bug (prod alerts 49341/49342/49343).

    Two masts see the same fire, each mast carrying two cameras. The same-mast pairs
    must group into ONE alert per mast without a location, and once a cross-mast
    triangulation bridges the two events, the alerts must be merged into a single one.
    """
    seq_crud = SequenceCRUD(detection_session)
    alert_crud = AlertCRUD(detection_session)
    cam_crud = CameraCRUD(detection_session)
    now = utcnow()

    def make_camera(name: str, lat: float, lon: float) -> Camera:
        return Camera(
            organization_id=1,
            name=name,
            angle_of_view=54.2,
            elevation=110.0,
            lat=lat,
            lon=lon,
            is_trustable=True,
            last_active_at=now,
            last_image=None,
            created_at=now,
        )

    # Two cameras per mast: mast A (croix-augas-like) and mast B (nemours-like)
    cam_a1 = make_camera("mast-a-01", 48.4267, 2.7109)
    cam_a2 = make_camera("mast-a-02", 48.4267, 2.7109)
    cam_b1 = make_camera("mast-b-01", 48.2605, 2.7064)
    cam_b2 = make_camera("mast-b-02", 48.2605, 2.7064)
    detection_session.add_all([cam_a1, cam_a2, cam_b1, cam_b2])
    await detection_session.commit()
    for cam in (cam_a1, cam_a2, cam_b1, cam_b2):
        await detection_session.refresh(cam)

    def make_sequence(camera_id: int, azimuth: float, cone_angle: float, is_validated: bool) -> Sequence:
        return Sequence(
            camera_id=camera_id,
            pose_id=None,
            camera_azimuth=azimuth,
            sequence_azimuth=azimuth,
            cone_angle=cone_angle,
            is_wildfire=None,
            is_validated=is_validated,
            started_at=now - timedelta(seconds=30),
            last_seen_at=now,
        )

    # Mast B sequences are not validated yet: only mast A is visible to the first attaches.
    seq_a1 = make_sequence(cam_a1.id, 163.4, 1.0, is_validated=True)
    seq_a2 = make_sequence(cam_a2.id, 164.0, 2.0, is_validated=True)
    seq_b1 = make_sequence(cam_b1.id, 8.3, 0.8, is_validated=False)
    seq_b2 = make_sequence(cam_b2.id, 9.0, 0.8, is_validated=False)
    detection_session.add_all([seq_a1, seq_a2, seq_b1, seq_b2])
    await detection_session.commit()
    for seq in (seq_a1, seq_a2, seq_b1, seq_b2):
        await detection_session.refresh(seq)

    # Mast A sequences validate first: one alert, no location (same-apex, no triangulation).
    await _attach_sequence_to_alert(seq_a1, cam_a1, cam_crud, seq_crud, alert_crud)
    mast_a_alert_id = await _attach_sequence_to_alert(seq_a2, cam_a2, cam_crud, seq_crud, alert_crud)
    assert mast_a_alert_id is not None
    mast_a_alert = await alert_crud.get(mast_a_alert_id, strict=True)
    assert mast_a_alert.lat is None

    # Mast B got its own alert earlier (e.g. attached before its cones crossed mast A's).
    mast_b_alert = Alert(
        organization_id=1, lat=None, lon=None, started_at=now - timedelta(seconds=20), last_seen_at=now
    )
    seq_b1.is_validated = True
    seq_b2.is_validated = True
    detection_session.add_all([mast_b_alert, seq_b1, seq_b2])
    await detection_session.commit()
    await detection_session.refresh(mast_b_alert)
    detection_session.add(AlertSequence(alert_id=mast_b_alert.id, sequence_id=seq_b1.id))
    await detection_session.commit()

    # seq_b2 validates: the cross-mast group covers both alerts, which must merge into one.
    target_id = await _attach_sequence_to_alert(seq_b2, cam_b2, cam_crud, seq_crud, alert_crud)
    assert target_id == mast_a_alert_id

    alerts = await alert_crud.fetch_all()
    assert [a.id for a in alerts] == [mast_a_alert_id]
    merged = alerts[0]
    assert merged.lat is not None
    assert merged.lon is not None

    links_res = await detection_session.exec(select(AlertSequence))
    links = {(link.alert_id, link.sequence_id) for link in links_res.all()}
    assert links == {(mast_a_alert_id, seq.id) for seq in (seq_a1, seq_a2, seq_b1, seq_b2)}


@pytest.mark.asyncio
async def test_create_detection_persists_crop_bucket_key(
    async_client: AsyncClient, detection_session: AsyncSession, mock_img: bytes
):
    auth = pytest.get_token(
        pytest.camera_table[1]["id"],
        ["camera"],
        pytest.camera_table[1]["organization_id"],
    )
    payload = {"pose_id": 3, "bboxes": "[(0.6,0.6,0.7,0.7,0.6)]"}
    response = await async_client.post(
        "/detections",
        data=payload,
        files={
            "file": ("frame.jpg", mock_img, "image/jpeg"),
            "crop": ("crop.jpg", mock_img, "image/jpeg"),
        },
        headers=auth,
    )
    assert response.status_code == 201, response.text
    data = response.json()
    assert isinstance(data["crop_bucket_key"], str)
    assert data["crop_bucket_key"].startswith("crop_")
    assert data["crop_bucket_key"] != data["bucket_key"]

    det = await detection_session.get(Detection, data["id"])
    assert det is not None
    assert det.crop_bucket_key == data["crop_bucket_key"]


@pytest.mark.asyncio
async def test_create_detection_assigns_distinct_crop_per_bbox(
    async_client: AsyncClient, detection_session: AsyncSession, mock_img: bytes
):
    auth = pytest.get_token(
        pytest.camera_table[1]["id"],
        ["camera"],
        pytest.camera_table[1]["organization_id"],
    )
    # Each crop frames a different object, so the two crops carry distinct bytes.
    crop_0 = mock_img + b"crop-0"
    crop_1 = mock_img + b"crop-1"
    payload = {"pose_id": 3, "bboxes": "[(0.6,0.6,0.7,0.7,0.6),(0.2,0.2,0.3,0.3,0.8)]"}
    response = await async_client.post(
        "/detections",
        data=payload,
        files=[
            ("file", ("frame.jpg", mock_img, "image/jpeg")),
            ("crop", ("crop-0.jpg", crop_0, "image/jpeg")),
            ("crop", ("crop-1.jpg", crop_1, "image/jpeg")),
        ],
        headers=auth,
    )
    assert response.status_code == 201, response.text
    bucket_key = response.json()["bucket_key"]

    dets_res = await detection_session.exec(
        select(Detection)
        .where(Detection.bucket_key == bucket_key)  # type: ignore[attr-defined]
        .order_by(Detection.id)  # type: ignore[attr-defined]
    )
    dets = dets_res.all()
    assert len(dets) == 2
    crop_keys = [det.crop_bucket_key for det in dets]
    # Every detection gets its own crop, and crops are not shared across detections.
    assert all(isinstance(key, str) and key.startswith("crop_") for key in crop_keys)
    assert len(set(crop_keys)) == 2
    assert all(key != bucket_key for key in crop_keys)
    # The first bbox maps to the first crop, the second bbox to the second crop.
    bucket = s3_service.get_bucket(s3_service.resolve_bucket_name(pytest.camera_table[1]["organization_id"]))
    assert bucket.get_file_metadata(crop_keys[0])["ETag"].replace('"', "") == hashlib.md5(crop_0).hexdigest()  # ruff:ignore[hashlib-insecure-hash-function]
    assert bucket.get_file_metadata(crop_keys[1])["ETag"].replace('"', "") == hashlib.md5(crop_1).hexdigest()  # ruff:ignore[hashlib-insecure-hash-function]


@pytest.mark.asyncio
async def test_create_detection_rejects_crop_bbox_count_mismatch(
    async_client: AsyncClient, detection_session: AsyncSession, mock_img: bytes, monkeypatch
):
    upload_calls: List[str] = []

    async def fake_upload_file(  # ruff:ignore[unused-async]
        file: UploadFile, organization_id: int, camera_id: int, key_prefix: str = ""
    ) -> str:
        upload_calls.append(file.filename or "")
        return f"{key_prefix}should-never-persist"

    monkeypatch.setattr(detections_api, "upload_file", fake_upload_file)

    auth = pytest.get_token(
        pytest.camera_table[1]["id"],
        ["camera"],
        pytest.camera_table[1]["organization_id"],
    )
    payload = {"pose_id": 3, "bboxes": "[(0.6,0.6,0.7,0.7,0.6),(0.2,0.2,0.3,0.3,0.8)]"}
    response = await async_client.post(
        "/detections",
        data=payload,
        files=[
            ("file", ("frame.jpg", mock_img, "image/jpeg")),
            ("crop", ("crop-0.jpg", mock_img, "image/jpeg")),
        ],
        headers=auth,
    )
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "Number of crops must match the number of bboxes."
    # Validation runs before any upload, so no orphan S3 objects are created.
    assert upload_calls == []


@pytest.mark.asyncio
async def test_create_detection_without_crop_leaves_field_null(
    async_client: AsyncClient, detection_session: AsyncSession, mock_img: bytes
):
    auth = pytest.get_token(
        pytest.camera_table[1]["id"],
        ["camera"],
        pytest.camera_table[1]["organization_id"],
    )
    payload = {"pose_id": 3, "bboxes": "[(0.6,0.6,0.7,0.7,0.6)]"}
    response = await async_client.post(
        "/detections",
        data=payload,
        files={"file": ("frame.jpg", mock_img, "image/jpeg")},
        headers=auth,
    )
    assert response.status_code == 201, response.text
    assert response.json()["crop_bucket_key"] is None


@pytest.mark.asyncio
async def test_get_detection_url_returns_crop_url(
    async_client: AsyncClient, detection_session: AsyncSession, mock_img: bytes
):
    detection = await detection_session.get(Detection, pytest.detection_table[0]["id"])
    assert detection is not None
    bucket = s3_service.get_bucket(s3_service.resolve_bucket_name(pytest.camera_table[0]["organization_id"]))
    crop_key = "crop_for_url_test.jpg"
    bucket.upload_file(crop_key, io.BytesIO(mock_img))
    try:
        detection.crop_bucket_key = crop_key
        detection.native_crop_bucket_key = f"native_{crop_key}"
        detection_session.add(detection)
        await detection_session.commit()

        auth = pytest.get_token(
            pytest.user_table[0]["id"],
            pytest.user_table[0]["role"].split(),
            pytest.user_table[0]["organization_id"],
        )
        response = await async_client.get(f"/detections/{detection.id}/url", headers=auth)
        assert response.status_code == 200, response.text
        body = response.json()
        assert isinstance(body["url"], str)
        assert body["url"].startswith("http://")
        assert isinstance(body["crop_url"], str)
        assert body["crop_url"].startswith("http://")
        assert body["crop_url"] != body["url"]
        # verify_exists=False: the native crop URL is presigned without the object
        assert body["native_crop_url"].startswith("http://")
        assert f"native_{crop_key}" in body["native_crop_url"]
    finally:
        bucket.delete_file(crop_key)


@pytest.mark.asyncio
async def test_get_detection_url_crop_url_null_without_crop(async_client: AsyncClient, detection_session: AsyncSession):
    auth = pytest.get_token(
        pytest.user_table[0]["id"],
        pytest.user_table[0]["role"].split(),
        pytest.user_table[0]["organization_id"],
    )
    detection_id = pytest.detection_table[0]["id"]
    response = await async_client.get(f"/detections/{detection_id}/url", headers=auth)
    assert response.status_code == 200, response.text
    assert response.json()["crop_url"] is None
    assert response.json()["native_crop_url"] is None


@pytest.mark.asyncio
async def test_create_detection_with_identical_crop_bytes_produces_distinct_keys(
    async_client: AsyncClient, detection_session: AsyncSession, mock_img: bytes
):
    auth = pytest.get_token(
        pytest.camera_table[1]["id"],
        ["camera"],
        pytest.camera_table[1]["organization_id"],
    )
    payload = {"pose_id": 3, "bboxes": "[(0.6,0.6,0.7,0.7,0.6)]"}
    # Same bytes for frame and crop must not collide on the same bucket key.
    response = await async_client.post(
        "/detections",
        data=payload,
        files={
            "file": ("frame.jpg", mock_img, "image/jpeg"),
            "crop": ("crop.jpg", mock_img, "image/jpeg"),
        },
        headers=auth,
    )
    assert response.status_code == 201, response.text
    data = response.json()
    assert data["bucket_key"] != data["crop_bucket_key"]
    assert data["crop_bucket_key"].startswith("crop_")


@pytest.mark.asyncio
async def test_create_detection_authorizes_pose_before_uploading(
    async_client: AsyncClient, detection_session: AsyncSession, mock_img: bytes, monkeypatch
):
    upload_calls: List[str] = []

    async def fake_upload_file(file: UploadFile, organization_id: int, camera_id: int) -> str:  # ruff:ignore[unused-async]
        upload_calls.append(file.filename or "")
        return "should-never-persist"

    monkeypatch.setattr(detections_api, "upload_file", fake_upload_file)

    # Camera 1's token paired with pose 3 (owned by camera 2) must 403 before any upload.
    auth = pytest.get_token(
        pytest.camera_table[0]["id"],
        ["camera"],
        pytest.camera_table[0]["organization_id"],
    )
    payload = {"pose_id": 3, "bboxes": "[(0.6,0.6,0.7,0.7,0.6)]"}
    response = await async_client.post(
        "/detections",
        data=payload,
        files={
            "file": ("frame.jpg", mock_img, "image/jpeg"),
            "crop": ("crop.jpg", mock_img, "image/jpeg"),
        },
        headers=auth,
    )
    assert response.status_code == 403, response.text
    assert response.json()["detail"] == "Access forbidden."
    assert upload_calls == []


@pytest.mark.asyncio
async def test_ingestion_rolls_back_on_late_queue_failure(async_client, detection_session, monkeypatch):
    sequence = await detection_session.get(Sequence, 1)
    sequence.last_seen_at, sequence.max_conf, sequence.is_validated = utcnow(), 0.1, False
    await detection_session.commit()
    before = sequence.model_dump()
    original_ids = (await detection_session.exec(select(Detection.id))).all()
    enqueue = SequenceCRUD.enqueue_validation

    async def fail_enqueue(self, sequence_id, **kwargs):
        await enqueue(self, sequence_id, **kwargs)
        raise RuntimeError("late queue failure")

    monkeypatch.setattr(detections_api, "upload_file", AsyncMock(return_value="new-frame"))
    monkeypatch.setattr(SequenceCRUD, "enqueue_validation", fail_enqueue)
    with pytest.raises(RuntimeError, match="late queue failure"):
        await async_client.post(
            "/detections",
            headers=pytest.get_token(1, ["camera"], 1),
            data={"pose_id": 1, "bboxes": "[(0.1,0.1,0.2,0.2,0.9)]"},
            files={"file": ("frame.jpg", b"frame", "image/jpeg")},
        )
    async with session_factory() as observer:
        assert (await observer.exec(select(Detection.id))).all() == original_ids
        assert (await observer.get(Sequence, 1)).model_dump() == before
        await observer.exec(text("SET LOCAL lock_timeout = '1s'"))
        await SequenceCRUD(observer).lock_pose(1)  # Rollback released the transaction lock.


@pytest.mark.parametrize(
    "second_boxes",
    [
        "[(0.8,0.8,0.9,0.9,0.8),(0.1,0.1,0.2,0.2,0.9)]",
        "[(0.8,0.8,0.9,0.9,0.8)]",
        "[]",
    ],
    ids=["opposite-order", "matched-and-continuity", "empty-continuity"],
)
@pytest.mark.asyncio
async def test_concurrent_ingestion_serializes_only_the_same_pose(
    async_client, detection_session, monkeypatch, second_boxes
):
    sequence = await detection_session.get(Sequence, 1)
    sequence.last_seen_at, sequence.is_validated = utcnow(), False
    other = Sequence(**(sequence.model_dump() | {"id": None}))
    detection_session.add(other)
    await detection_session.flush()
    detection_session.add(
        Detection(
            camera_id=1,
            pose_id=1,
            sequence_id=other.id,
            bucket_key="other-seed",
            bbox="[(0.8,0.8,0.9,0.9,0.8)]",
        )
    )
    await detection_session.commit()
    monkeypatch.setattr(settings, "SEQUENCE_BBOX_TOLERANCE", 0.0)
    monkeypatch.setattr(
        detections_api,
        "upload_file",
        AsyncMock(side_effect=["first-frame", "second-frame", "other-pose"]),
    )
    paused, resume = asyncio.Event(), asyncio.Event()
    update_sequence = SequenceCRUD.update
    holder_pid = 0

    async def pause_after_first_update(self, sequence_id, payload, **kwargs):
        nonlocal holder_pid
        result = await update_sequence(self, sequence_id, payload, **kwargs)
        if sequence_id == 1 and not paused.is_set():
            holder_pid = (await self.session.exec(text("SELECT pg_backend_pid()"))).scalar_one()
            paused.set()
            await resume.wait()
        return result

    monkeypatch.setattr(SequenceCRUD, "update", pause_after_first_update)

    async def post(boxes, pose_id=1):
        return await async_client.post(
            "/detections",
            headers=pytest.get_token(1, ["camera"], 1),
            data={"pose_id": pose_id, "bboxes": boxes},
            files={"file": ("frame.jpg", b"frame", "image/jpeg")},
        )

    tasks = []
    try:
        async with asyncio.timeout(10):
            tasks.append(asyncio.create_task(post("[(0.1,0.1,0.2,0.2,0.9),(0.8,0.8,0.9,0.9,0.8)]")))
            await paused.wait()  # First request holds sequence A while the second starts with B.
            tasks.append(asyncio.create_task(post(second_boxes)))
            async with session_factory() as observer:
                # Wait for a real database lock wait, not a scheduler-dependent sleep.
                while not (
                    await observer.exec(
                        text(
                            "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' "
                            "AND NOT granted AND :holder = ANY(pg_blocking_pids(pid)))"
                        ),
                        params={"holder": holder_pid},
                    )
                ).scalar_one():
                    pass
                assert not tasks[1].done()
                assert (await post("[(0.1,0.1,0.2,0.2,0.9)]", pose_id=2)).status_code == 201
            resume.set()
            assert [r.status_code for r in await asyncio.gather(*tasks)] == [201, 201]
    finally:
        resume.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async with session_factory() as observer:
        for key in ("first-frame", "second-frame"):
            rows = (await observer.exec(select(Detection).where(Detection.bucket_key == key))).all()
            assert len(rows) == 2
            assert {row.sequence_id for row in rows} == {1, other.id}


@pytest.mark.asyncio
async def test_create_detection_stores_native_crop_per_bbox(
    async_client: AsyncClient, detection_session: AsyncSession, mock_img: bytes
):
    cam = pytest.camera_table[1]
    cam_auth = pytest.get_token(cam["id"], ["camera"], cam["organization_id"])
    admin_auth = pytest.get_token(
        pytest.user_table[0]["id"], pytest.user_table[0]["role"].split(), pytest.user_table[0]["organization_id"]
    )
    native_0 = mock_img + b"native-0"
    native_1 = mock_img + b"native-1"
    response = await async_client.post(
        "/detections",
        data={
            "pose_id": 3,
            "bboxes": "[(0.6,0.6,0.7,0.7,0.6),(0.2,0.2,0.3,0.3,0.8)]",
            "native_crop_windows": "[(0.483333,0.483333,0.816667,0.816667),(0.201,0.083333,0.416667,0.416667)]",
        },
        files=[
            ("file", ("frame.jpg", mock_img, "image/jpeg")),
            ("native_crop", ("native-0.jpg", native_0, "image/jpeg")),
            ("native_crop", ("native-1.jpg", native_1, "image/jpeg")),
        ],
        headers=cam_auth,
    )
    assert response.status_code == 201, response.text
    assert response.json()["crop_bucket_key"] is None

    dets_res = await detection_session.exec(
        select(Detection)
        .where(Detection.bucket_key == response.json()["bucket_key"])  # type: ignore[attr-defined]
        .order_by(Detection.id)  # type: ignore[attr-defined]
    )
    dets = dets_res.all()
    # The first bbox maps to the first native crop and window, the second to the second.
    # (the second bbox sticks out of its window by a rounding step, which is accepted)
    assert [det.native_crop_window for det in dets] == [
        "(0.483333,0.483333,0.816667,0.816667)",
        "(0.201,0.083333,0.416667,0.416667)",
    ]
    keys = [str(det.native_crop_bucket_key) for det in dets]
    assert all(key.startswith(f"native_crop_{idx}_") for idx, key in enumerate(keys))
    bucket = s3_service.get_bucket(s3_service.resolve_bucket_name(cam["organization_id"]))
    assert bucket.get_file_metadata(keys[0])["ETag"].replace('"', "") == hashlib.md5(native_0).hexdigest()  # ruff:ignore[hashlib-insecure-hash-function]
    assert bucket.get_file_metadata(keys[1])["ETag"].replace('"', "") == hashlib.md5(native_1).hexdigest()  # ruff:ignore[hashlib-insecure-hash-function]

    # Deleting a detection deletes its own native crop only
    response = await async_client.delete(f"/detections/{dets[0].id}", headers=admin_auth)
    assert response.status_code == 200
    assert not bucket.check_file_existence(keys[0])
    assert bucket.check_file_existence(keys[1])


@pytest.mark.parametrize(
    ("native_crop_count", "windows", "detail"),
    [
        # One native crop for two bboxes
        (1, "[(0.1,0.1,0.4,0.4)]", "Number of native crops and of native crop windows must match"),
        # Native crops without their windows, and the other way around
        (2, None, "Number of native crops and of native crop windows must match"),
        (0, "[(0.1,0.1,0.4,0.4),(0.5,0.5,0.8,0.8)]", "Number of native crops and of native crop windows must match"),
        (2, "[(0.1,0.1,0.4,0.4)]", "Number of native crops and of native crop windows must match"),
        # Empty window
        (2, "[(0.4,0.1,0.4,0.4),(0.5,0.5,0.8,0.8)]", "xmin & ymin of a native crop window"),
        # Not relative coordinates
        (2, "[(0.1,0.1,1.4,0.4),(0.5,0.5,0.8,0.8)]", None),
        # Windows in another order than the bboxes
        (
            2,
            "[(0.083333,0.083333,0.416667,0.416667),(0.483333,0.483333,0.816667,0.816667)]",
            "A native crop window is expected to contain its bbox.",
        ),
        # A bbox sticking out of its window by more than the rounding tolerance
        (
            2,
            "[(0.603,0.483333,0.816667,0.816667),(0.083333,0.083333,0.416667,0.416667)]",
            "A native crop window is expected to contain its bbox.",
        ),
    ],
)
@pytest.mark.asyncio
async def test_create_detection_rejects_invalid_native_crops(
    async_client: AsyncClient,
    detection_session: AsyncSession,
    mock_img: bytes,
    monkeypatch,
    native_crop_count: int,
    windows: Union[str, None],
    detail: Union[str, None],
):
    upload_calls: List[str] = []

    async def fake_upload_file(  # ruff:ignore[unused-async]
        file: UploadFile, organization_id: int, camera_id: int, key_prefix: str = ""
    ) -> str:
        upload_calls.append(file.filename or "")
        return f"{key_prefix}should-never-persist"

    monkeypatch.setattr(detections_api, "upload_file", fake_upload_file)

    cam = pytest.camera_table[1]
    data = {"pose_id": 3, "bboxes": "[(0.6,0.6,0.7,0.7,0.6),(0.2,0.2,0.3,0.3,0.8)]"}
    if windows is not None:
        data["native_crop_windows"] = windows
    files = [("file", ("frame.jpg", mock_img, "image/jpeg"))]
    files.extend(("native_crop", (f"native-{idx}.jpg", mock_img, "image/jpeg")) for idx in range(native_crop_count))
    response = await async_client.post(
        "/detections",
        data=data,
        files=files,
        headers=pytest.get_token(cam["id"], ["camera"], cam["organization_id"]),
    )
    assert response.status_code == 422, response.text
    if detail is not None:
        assert response.json()["detail"].startswith(detail)
    # Rejected before any upload: no orphan object
    assert upload_calls == []


@pytest.mark.parametrize(
    ("bboxes", "native_crop_size", "status_code", "detail"),
    [
        # 6 bboxes, short enough to fit in the length limit of the field
        ("[" + ",".join(["(0,0,1,1,.5)"] * 6) + "]", None, 422, "A detection holds at most 5 bboxes."),
        ("[(0.6,0.6,0.7,0.7,0.6)]", 1024 * 1024 + 1, 413, "A native crop is at most 1048576 bytes."),
    ],
)
@pytest.mark.asyncio
async def test_create_detection_rejects_oversized_requests(
    async_client: AsyncClient,
    detection_session: AsyncSession,
    mock_img: bytes,
    monkeypatch,
    bboxes: str,
    native_crop_size: Union[int, None],
    status_code: int,
    detail: str,
):
    upload_calls: List[str] = []

    async def fake_upload_file(  # ruff:ignore[unused-async]
        file: UploadFile, organization_id: int, camera_id: int, key_prefix: str = ""
    ) -> str:
        upload_calls.append(file.filename or "")
        return f"{key_prefix}should-never-persist"

    monkeypatch.setattr(detections_api, "upload_file", fake_upload_file)

    cam = pytest.camera_table[1]
    data = {"pose_id": 3, "bboxes": bboxes}
    files = [("file", ("frame.jpg", mock_img, "image/jpeg"))]
    if native_crop_size is not None:
        data["native_crop_windows"] = "[(0.5,0.5,0.8,0.8)]"
        files.append(("native_crop", ("native.jpg", bytes(native_crop_size), "image/jpeg")))
    response = await async_client.post(
        "/detections",
        data=data,
        files=files,
        headers=pytest.get_token(cam["id"], ["camera"], cam["organization_id"]),
    )
    assert response.status_code == status_code, response.text
    assert response.json()["detail"] == detail
    assert upload_calls == []


@pytest.mark.asyncio
async def test_create_detection_stores_camera_shift(
    async_client: AsyncClient, detection_session: AsyncSession, mock_img: bytes
):
    """The camera shift measured on the device is stored on every detection of the frame."""
    auth = pytest.get_token(
        pytest.camera_table[0]["id"],
        ["camera"],
        pytest.camera_table[0]["organization_id"],
    )
    response = await async_client.post(
        "/detections",
        data={
            "pose_id": pytest.pose_table[0]["id"],
            "bboxes": "[(0.1,0.1,0.2,0.2,0.9),(0.6,0.6,0.7,0.7,0.8)]",
            "shift_x": "0.0125",
            "shift_y": "-0.004",
            "shift_score": "0.83",
            "shift_reference": f"{pytest.camera_table[0]['id']}-20261201120000-abcd1234.jpg",
        },
        files={"file": ("logo.png", mock_img, "image/png")},
        headers=auth,
    )
    assert response.status_code == 201, response.text
    res = await detection_session.exec(select(Detection).where(Detection.bucket_key == response.json()["bucket_key"]))
    rows = res.all()
    assert len(rows) == 2
    reference = f"{pytest.camera_table[0]['id']}-20261201120000-abcd1234.jpg"
    assert all(
        (row.shift_x, row.shift_y, row.shift_score, row.shift_reference) == (0.0125, -0.004, 0.83, reference)
        for row in rows
    )


@pytest.mark.parametrize(
    "shift",
    [
        {"shift_x": "0.01"},
        {"shift_x": "0.01", "shift_y": "0.01"},
        {"shift_x": "0.01", "shift_y": "0", "shift_score": "0.9"},
        {"shift_x": "1.5", "shift_y": "0", "shift_score": "0.9", "shift_reference": "1-20261201120000-abcd1234.jpg"},
        {"shift_x": "nan", "shift_y": "0", "shift_score": "0.9", "shift_reference": "1-20261201120000-abcd1234.jpg"},
        # another camera's image
        {"shift_x": "0.01", "shift_y": "0", "shift_score": "0.9", "shift_reference": "2-20261201120000-abcd1234.jpg"},
    ],
)
@pytest.mark.asyncio
async def test_create_detection_rejects_invalid_camera_shift(
    async_client: AsyncClient, mock_img: bytes, shift: Dict[str, str]
):
    """A partial or out-of-range shift is a 422."""
    auth = pytest.get_token(
        pytest.camera_table[0]["id"],
        ["camera"],
        pytest.camera_table[0]["organization_id"],
    )
    response = await async_client.post(
        "/detections",
        data={"pose_id": pytest.pose_table[0]["id"], "bboxes": "[(0.1,0.1,0.2,0.2,0.9)]", **shift},
        files={"file": ("logo.png", mock_img, "image/png")},
        headers=auth,
    )
    assert response.status_code == 422, response.text


@pytest.mark.asyncio
async def test_others_bboxes_filters_device_and_api_rejected_siblings(
    async_client: AsyncClient, detection_session: AsyncSession
):
    """others_bboxes only exposes siblings from validated sequences across all read endpoints."""
    now = utcnow()
    cam_id = pytest.camera_table[0]["id"]
    pose_id = pytest.pose_table[0]["id"]
    bucket_key = "1-20260501120000-siblings.jpg"

    seq_primary = Sequence(
        camera_id=cam_id,
        pose_id=pose_id,
        camera_azimuth=10.0,
        sequence_azimuth=10.0,
        started_at=now,
        last_seen_at=now,
        is_validated=True,
    )
    seq_validated_sibling = Sequence(
        camera_id=cam_id,
        pose_id=pose_id,
        camera_azimuth=10.0,
        started_at=now,
        last_seen_at=now,
        is_validated=True,
    )
    seq_device_rejected = Sequence(
        camera_id=cam_id,
        pose_id=pose_id,
        camera_azimuth=10.0,
        started_at=now,
        last_seen_at=now,
        is_validated=False,
        temporal_model_score=0.1,
        temporal_api_version=TEMPORAL_SCORE_SOURCE_ENGINE,
        validation_status=None,
    )
    seq_api_rejected = Sequence(
        camera_id=cam_id,
        pose_id=pose_id,
        camera_azimuth=10.0,
        started_at=now,
        last_seen_at=now,
        is_validated=False,
        temporal_model_score=0.1,
        temporal_api_version="1.4.0",
        validation_status=WINDOW_EXHAUSTED,
    )
    seq_continuity = Sequence(
        camera_id=cam_id,
        pose_id=pose_id,
        camera_azimuth=10.0,
        started_at=now,
        last_seen_at=now,
        is_validated=True,
    )
    detection_session.add_all([
        seq_primary,
        seq_validated_sibling,
        seq_device_rejected,
        seq_api_rejected,
        seq_continuity,
    ])
    await detection_session.commit()
    for seq in (seq_primary, seq_validated_sibling, seq_device_rejected, seq_api_rejected, seq_continuity):
        await detection_session.refresh(seq)

    box_primary = "(0.1,0.1,0.2,0.2,0.9)"
    box_valid_sib = "(0.3,0.3,0.4,0.4,0.8)"
    box_device_rej = "(0.5,0.5,0.6,0.6,0.7)"
    box_api_rej = "(0.7,0.7,0.8,0.8,0.6)"
    box_unassigned = "(0.8,0.1,0.9,0.2,0.5)"
    stale_others = f"[{box_valid_sib},{box_device_rej},{box_api_rej},{box_unassigned}]"

    det_primary = Detection(
        camera_id=cam_id,
        pose_id=pose_id,
        sequence_id=seq_primary.id,
        bucket_key=bucket_key,
        bbox=f"[{box_primary}]",
        others_bboxes=stale_others,
        created_at=now,
        recorded_at=now,
    )
    det_valid_sib = Detection(
        camera_id=cam_id,
        pose_id=pose_id,
        sequence_id=seq_validated_sibling.id,
        bucket_key=bucket_key,
        bbox=f"[{box_valid_sib}]",
        others_bboxes=f"[{box_primary}]",
        created_at=now,
        recorded_at=now,
    )
    det_device_rej = Detection(
        camera_id=cam_id,
        pose_id=pose_id,
        sequence_id=seq_device_rejected.id,
        bucket_key=bucket_key,
        bbox=f"[{box_device_rej}]",
        others_bboxes=f"[{box_primary}]",
        created_at=now,
        recorded_at=now,
    )
    det_api_rej = Detection(
        camera_id=cam_id,
        pose_id=pose_id,
        sequence_id=seq_api_rejected.id,
        bucket_key=bucket_key,
        bbox=f"[{box_api_rej}]",
        others_bboxes=f"[{box_primary}]",
        created_at=now,
        recorded_at=now,
    )
    det_unassigned = Detection(
        camera_id=cam_id,
        pose_id=pose_id,
        sequence_id=None,
        bucket_key=bucket_key,
        bbox=f"[{box_unassigned}]",
        others_bboxes=f"[{box_primary}]",
        created_at=now,
        recorded_at=now,
    )
    det_continuity = Detection(
        camera_id=cam_id,
        pose_id=pose_id,
        sequence_id=seq_continuity.id,
        bucket_key=bucket_key,
        bbox="[]",
        others_bboxes=None,
        created_at=now,
        recorded_at=now,
    )
    detection_session.add_all([
        det_primary,
        det_valid_sib,
        det_device_rej,
        det_api_rej,
        det_unassigned,
        det_continuity,
    ])
    await detection_session.commit()
    await detection_session.refresh(det_primary)

    admin_auth = pytest.get_token(
        pytest.user_table[0]["id"],
        pytest.user_table[0]["role"].split(),
        pytest.user_table[0]["organization_id"],
    )
    agent_auth = pytest.get_token(
        pytest.user_table[1]["id"],
        pytest.user_table[1]["role"].split(),
        pytest.user_table[1]["organization_id"],
    )

    # Only the validated sibling's box is returned across all read endpoints.
    seq_resp = await async_client.get(f"/sequences/{seq_primary.id}/detections", headers=agent_auth)
    assert seq_resp.status_code == 200, seq_resp.text
    assert seq_resp.json()[0]["others_bboxes"] == f"[{box_valid_sib}]"

    for auth in (admin_auth, agent_auth):
        det_resp = await async_client.get(f"/detections/{det_primary.id}", headers=auth)
        assert det_resp.status_code == 200, det_resp.text
        assert det_resp.json()["others_bboxes"] == f"[{box_valid_sib}]"

    list_resp = await async_client.get("/detections", headers=agent_auth)
    assert list_resp.status_code == 200, list_resp.text
    by_id = {row["id"]: row for row in list_resp.json()}
    assert by_id[det_primary.id]["others_bboxes"] == f"[{box_valid_sib}]"

    # When no sibling sequence is validated, others_bboxes becomes None dynamically.
    seq_validated_sibling.is_validated = False
    detection_session.add(seq_validated_sibling)
    await detection_session.commit()

    seq_resp = await async_client.get(f"/sequences/{seq_primary.id}/detections", headers=agent_auth)
    assert seq_resp.status_code == 200, seq_resp.text
    assert seq_resp.json()[0]["others_bboxes"] is None

    # When the device-scored sibling later passes validation, its box appears without backfilling.
    seq_device_rejected.is_validated = True
    detection_session.add(seq_device_rejected)
    await detection_session.commit()

    seq_resp = await async_client.get(f"/sequences/{seq_primary.id}/detections", headers=agent_auth)
    assert seq_resp.status_code == 200, seq_resp.text
    assert seq_resp.json()[0]["others_bboxes"] == f"[{box_device_rej}]"


@pytest.mark.asyncio
async def test_others_bboxes_excludes_rejected_siblings_in_webhook(detection_session: AsyncSession, monkeypatch):
    """Webhook payloads filter others_bboxes to validated siblings only."""
    now = utcnow()
    cam_id = pytest.camera_table[0]["id"]
    pose_id = pytest.pose_table[0]["id"]
    bucket_key = "1-20260501120001-webhook-siblings.jpg"

    seq_primary = Sequence(
        camera_id=cam_id,
        pose_id=pose_id,
        camera_azimuth=10.0,
        sequence_azimuth=10.0,
        started_at=now,
        last_seen_at=now,
        is_validated=True,
    )
    seq_rejected = Sequence(
        camera_id=cam_id,
        pose_id=pose_id,
        camera_azimuth=10.0,
        started_at=now,
        last_seen_at=now,
        is_validated=False,
        temporal_model_score=0.1,
        temporal_api_version=TEMPORAL_SCORE_SOURCE_ENGINE,
    )
    detection_session.add_all([seq_primary, seq_rejected])
    await detection_session.commit()
    await detection_session.refresh(seq_primary)
    await detection_session.refresh(seq_rejected)

    box_primary = "(0.1,0.1,0.2,0.2,0.9)"
    box_rejected = "(0.5,0.5,0.6,0.6,0.7)"
    detection_session.add_all([
        Detection(
            camera_id=cam_id,
            pose_id=pose_id,
            sequence_id=seq_primary.id,
            bucket_key=bucket_key,
            bbox=f"[{box_primary}]",
            others_bboxes=f"[{box_rejected}]",
            created_at=now,
            recorded_at=now,
        ),
        Detection(
            camera_id=cam_id,
            pose_id=pose_id,
            sequence_id=seq_rejected.id,
            bucket_key=bucket_key,
            bbox=f"[{box_rejected}]",
            others_bboxes=f"[{box_primary}]",
            created_at=now,
            recorded_at=now,
        ),
        Webhook(url="http://example.com/webhook-others-bboxes"),
    ])
    await detection_session.commit()

    dispatched: List[Detection] = []
    monkeypatch.setattr(
        validation_service,
        "dispatch_webhook",
        AsyncMock(side_effect=lambda _url, det: dispatched.append(det)),
    )
    await validation_service._notify_for_sequence(seq_primary.id, pytest.camera_table[0]["organization_id"], None)

    assert len(dispatched) == 1
    assert dispatched[0].others_bboxes is None
