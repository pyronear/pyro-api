import socket
import threading
from datetime import datetime
from unittest.mock import Mock

import pytest
import requests
from requests.exceptions import ConnectionError as ConnError
from requests.exceptions import ReadTimeout

from pyroclient.client import Client, _dump_bbox_to_json
from pyroclient.exceptions import HTTPRequestError


def test_dump_bbox_to_json_rounds_near_bounds():
    assert _dump_bbox_to_json([(0.0004, 0.099, 0.9996, 0.278, 0.5)]) == "[(0,0.099,1,0.278,0.500)]"


def test_client_forwards_detection_pagination(monkeypatch):
    get = Mock(return_value=Mock(status_code=200))
    monkeypatch.setattr("pyroclient.client.requests.get", get)
    client = Client("test-token", host="http://api.test")
    client.fetch_detections(limit=25, offset=50)
    assert get.call_args.kwargs["params"] == {"limit": 25, "offset": 50}


@pytest.mark.parametrize(
    ("token", "host", "expected_error"),
    [
        ("invalid_token", "http://localhost:5050", HTTPRequestError),
        (pytest.admin_token, "http://localhost:8003", ConnError),
        (pytest.admin_token, "http://localhost:5050", None),
    ],
)
def test_client_constructor(token, host, expected_error):
    if expected_error is None:
        Client(token, host, timeout=10)
    else:
        with pytest.raises(expected_error):
            Client(token, host, timeout=10)


@pytest.fixture
def silent_host():
    """URL of a local socket that queues connections and never responds.

    Nothing calls accept(): the kernel completes the handshake and queues the connection, so a client always connects,
    then waits for a response that never comes.
    """
    with socket.create_server(("127.0.0.1", 0)) as server:
        # Should the client lose its timeout, closing the socket fails the test instead of hanging the job
        guard = threading.Timer(10, server.close)
        guard.start()
        yield f"http://127.0.0.1:{server.getsockname()[1]}"
        guard.cancel()


def test_client_constructor_read_timeout(silent_host):
    # A real server can answer within the shortest timeout a socket can wait (1 ms), so it cannot be relied on to be late
    with pytest.raises(ReadTimeout):
        Client("any-token", silent_host, timeout=0.1)


def test_create_detection_forwards_recorded_at(monkeypatch):
    """The client forwards recorded_at as form data; when omitted the field is absent so the API defaults it."""

    class _Resp:
        status_code = 200
        text = "ok"

    captured: dict = {}

    def fake_post(url, headers=None, data=None, timeout=None, files=None):
        captured["data"] = data
        resp = _Resp()
        resp.status_code = 201
        return resp

    # Stub the constructor's token-validation GET and the create_detection POST (no network / DB).
    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: _Resp())
    monkeypatch.setattr(requests, "post", fake_post)

    api_client = Client("tok", "http://testserver", timeout=1)

    ts = "2026-07-21T14:30:00.123456+02:00"
    api_client.create_detection(b"img", [(0.1, 0.1, 0.5, 0.8, 0.5)], pose_id=1, recorded_at=ts)
    assert captured["data"]["recorded_at"] == ts

    captured.clear()
    api_client.create_detection(b"img", [(0.1, 0.1, 0.5, 0.8, 0.5)], pose_id=1)
    assert "recorded_at" not in captured["data"]
    assert "temporal_model_scores" not in captured["data"]

    captured.clear()
    api_client.create_detection(
        b"img", [(0.1, 0.1, 0.5, 0.8, 0.5), (0.6, 0.6, 0.7, 0.7, 0.4)], pose_id=1, temporal_model_scores=[0.6234, 0.15]
    )
    assert captured["data"]["temporal_model_scores"] == "[0.623,0.150]"

    captured.clear()
    api_client.create_detection(b"img", [(0.1, 0.1, 0.5, 0.8, 0.5)], pose_id=1, temporal_model_scores=[0.9996])
    assert captured["data"]["temporal_model_scores"] == "[1]"  # rounded before dumping: "1.000" fails the API pattern

    with pytest.raises(ValueError, match="probabilities"):
        api_client.create_detection(
            b"img", [(0.1, 0.1, 0.5, 0.8, 0.5)], pose_id=1, temporal_model_scores=[float("nan")]
        )

    with pytest.raises(ValueError, match="same length"):
        api_client.create_detection(b"img", [(0.1, 0.1, 0.5, 0.8, 0.5)], pose_id=1, temporal_model_scores=[0.6, 0.1])

    captured.clear()
    api_client.create_detection(
        b"img", [(0.1, 0.1, 0.5, 0.8, 0.5)], pose_id=1, shift=(0.0125, -0.004, 0.83, "1-ref.jpg")
    )
    assert [captured["data"][k] for k in ("shift_x", "shift_y", "shift_score", "shift_reference")] == [
        "0.012500",
        "-0.004000",
        "0.830000",
        "1-ref.jpg",
    ]

    for shift in ((float("nan"), 0, 0.9, "1-ref.jpg"), (0.01, 0, 0.9), (0.01, 0, 0.9, "")):
        with pytest.raises(ValueError, match="shift"):
            api_client.create_detection(b"img", [(0.1, 0.1, 0.5, 0.8, 0.5)], pose_id=1, shift=shift)


def test_get_current_poses_camera(cam_token, cam_pose_id):
    cam_client = Client(cam_token, "http://localhost:5050", timeout=10)
    response = cam_client.get_current_poses()
    assert response.status_code == 200, response.__dict__
    poses = response.json()
    assert isinstance(poses, list)
    assert any(pose["id"] == cam_pose_id for pose in poses)


def test_get_current_poses_admin(cam_id, cam_pose_id):
    admin_client = Client(pytest.admin_token, "http://localhost:5050", timeout=10)
    response = admin_client.get_current_poses(camera_id=cam_id)
    assert response.status_code == 200, response.__dict__
    payload = response.json()
    assert isinstance(payload.get("poses"), list)
    assert any(pose["id"] == cam_pose_id for pose in payload["poses"])


def test_create_pose_with_patrol_id(cam_id):
    admin_client = Client(pytest.admin_token, "http://localhost:5050", timeout=10)
    response = admin_client.create_pose(camera_id=cam_id, azimuth=42.0, patrol_id=7)
    assert response.status_code == 201, response.__dict__
    pose = response.json()
    assert pose["azimuth"] == pytest.approx(42.0)
    assert pose["patrol_id"] == 7
    assert pose["active"] is True


def test_create_pose_without_patrol_id(cam_id):
    admin_client = Client(pytest.admin_token, "http://localhost:5050", timeout=10)
    response = admin_client.create_pose(camera_id=cam_id, azimuth=55.0)
    assert response.status_code == 201, response.__dict__
    pose = response.json()
    assert pose["azimuth"] == pytest.approx(55.0)
    assert pose["patrol_id"] is None
    assert pose["active"] is True


def test_update_pose_camera(cam_token, cam_pose_id):
    cam_client = Client(cam_token, "http://localhost:5050", timeout=10)
    with pytest.raises(ValueError, match="At least one of azimuth, patrol_id, or active must be provided"):
        cam_client.update_pose(cam_pose_id)
    response = cam_client.update_pose(cam_pose_id, azimuth=123.4)
    assert response.status_code == 200, response.__dict__
    assert response.json()["azimuth"] == pytest.approx(123.4)


def test_update_pose_image_camera(cam_token, cam_pose_id, mock_img):
    cam_client = Client(cam_token, "http://localhost:5050", timeout=10)
    response = cam_client.update_pose_image(cam_pose_id, mock_img)
    assert response.status_code == 200, response.__dict__
    assert isinstance(response.json()["image"], str)
    assert response.json()["image"] != ""


def test_update_pose_reference_image(cam_token, cam_pose_id, mock_img):
    admin_client = Client(pytest.admin_token, "http://localhost:5050", timeout=10)
    response = admin_client.update_pose_reference_image(cam_pose_id, mock_img)
    assert response.status_code == 200, response.__dict__
    assert isinstance(response.json()["reference_image"], str)
    assert "http" in response.json()["reference_image_url"]
    cam_client = Client(cam_token, "http://localhost:5050", timeout=10)
    assert cam_client.update_pose_reference_image(cam_pose_id, mock_img).status_code == 403


@pytest.fixture(scope="session")
def test_cam_workflow(cam_token, cam_pose_id, mock_img):
    cam_client = Client(cam_token, "http://localhost:5050", timeout=10)
    response = cam_client.heartbeat()
    assert response.status_code == 200
    # Check that last_image gets changed
    assert response.json()["last_image"] is None
    response = cam_client.update_last_image(mock_img)
    assert response.status_code == 200, response.__dict__
    assert isinstance(response.json()["last_image"], str)
    # Check that adding bboxes works
    with pytest.raises(ValueError, match="bboxes must be a list of tuples"):
        cam_client.create_detection(mock_img, None, pose_id=cam_pose_id)
    # An empty frame with no recently-seen sequence is not stored
    response = cam_client.create_detection(mock_img, [], pose_id=cam_pose_id)
    assert response.status_code == 204, response.__dict__
    response = cam_client.create_detection(mock_img, [(0, 0, 1.0, 0.9, 0.5)], pose_id=cam_pose_id)
    assert response.status_code == 201, response.__dict__
    response = cam_client.create_detection(
        mock_img,
        [(0, 0, 1.0, 0.9, 0.5), (0.2, 0.2, 0.7, 0.7, 0.8)],
        pose_id=cam_pose_id,
    )
    assert response.status_code == 201, response.__dict__
    # One crop per bbox is accepted over HTTP
    response = cam_client.create_detection(mock_img, [(0, 0, 1.0, 0.9, 0.5)], pose_id=cam_pose_id, crops=[mock_img])
    assert response.status_code == 201, response.__dict__
    # A crop/bbox count mismatch is rejected client-side before any request
    with pytest.raises(ValueError, match="crops must have the same length as bboxes"):
        cam_client.create_detection(
            mock_img,
            [(0, 0, 1.0, 0.9, 0.5), (0.2, 0.2, 0.7, 0.7, 0.8)],
            pose_id=cam_pose_id,
            crops=[mock_img],
        )
    # One native crop per bbox, with its window, is accepted over HTTP
    response = cam_client.create_detection(
        mock_img,
        [(0.1, 0.2, 0.3, 0.9, 0.5)],
        pose_id=cam_pose_id,
        native_crops=[mock_img],
        native_crop_windows=[(0, 0.1234567, 1 / 3, 1.0)],
    )
    assert response.status_code == 201, response.__dict__
    assert response.json()["native_crop_window"] == "(0,0.123457,0.333333,1)"
    # Native crops without windows, or not one per bbox, are rejected client-side before any request
    with pytest.raises(ValueError, match="must be given together"):
        cam_client.create_detection(mock_img, [(0, 0, 1.0, 0.9, 0.5)], pose_id=cam_pose_id, native_crops=[mock_img])
    with pytest.raises(ValueError, match="must have the same length as bboxes"):
        cam_client.create_detection(
            mock_img,
            [(0, 0, 1.0, 0.9, 0.5), (0.2, 0.2, 0.7, 0.7, 0.8)],
            pose_id=cam_pose_id,
            native_crops=[mock_img],
            native_crop_windows=[(0, 0, 0.5, 0.5)],
        )
    with pytest.raises(ValueError, match="native_crops must be at most"):
        cam_client.create_detection(
            mock_img,
            [(0, 0, 1.0, 0.9, 0.5)],
            pose_id=cam_pose_id,
            native_crops=[bytes(1024 * 1024 + 1)],
            native_crop_windows=[(0, 0, 0.5, 0.5)],
        )
    detection_id = response.json()["id"]
    # An empty frame extends the freshly created sequence with a continuity detection
    response = cam_client.create_detection(mock_img, [], pose_id=cam_pose_id)
    assert response.status_code == 201, response.__dict__
    assert response.json()["bbox"] == "[]"
    assert isinstance(response.json()["sequence_id"], int)
    return detection_id


def test_agent_workflow(test_cam_workflow, agent_token, cam_token, cam_pose_id, mock_img):
    # Agent workflow
    agent_client = Client(agent_token, "http://localhost:5050", timeout=10)
    response = agent_client.fetch_latest_sequences().json()
    assert len(response) == 1
    response = agent_client.label_sequence(response[0]["id"], "wildfire_smoke")
    assert response.status_code == 200, response.__dict__
    # A point is placed on the pose reference image, set by the first pose image
    assert (
        Client(cam_token, "http://localhost:5050", timeout=10).update_pose_image(cam_pose_id, mock_img).status_code
        == 200
    )
    response = agent_client.create_occlusion_mask(pose_id=cam_pose_id, x=0.5, y=0.4)
    assert response.status_code == 201, response.__dict__
    response = agent_client.delete_occlusion_mask(mask_id=response.json()["id"])  # occlusion mask deletion
    assert response.status_code == 200, response.__dict__


def test_unmatch_alert_sequence_not_found(agent_token):
    agent_client = Client(agent_token, "http://localhost:5050", timeout=10)
    response = agent_client.unmatch_alert_sequence(alert_id=999999, sequence_id=999999)
    assert response.status_code == 404, response.__dict__


def test_user_workflow(test_cam_workflow, user_token):
    # User workflow
    user_client = Client(user_token, "http://localhost:5050", timeout=10)
    response = user_client.get_detection_url(test_cam_workflow)
    assert response.status_code == 200, response.__dict__
    response = user_client.fetch_detections()
    assert response.status_code == 200, response.__dict__
    response = user_client.fetch_sequences_from_date("2018-06-06")
    assert len(response.json()) == 0
    assert response.status_code == 200, response.__dict__
    response = user_client.fetch_latest_sequences()
    assert response.status_code == 200, response.__dict__
    assert len(response.json()) == 0  # Sequence was labeled by agent
    response = user_client.fetch_sequences_from_date(datetime.utcnow().date().isoformat())
    assert len(response.json()) == 1
    sequence_id = response.json()[0]["id"]
    response = user_client.fetch_sequences_detections(sequence_id)
    assert response.status_code == 200, response.__dict__
    # 5 real detections + the continuity row added by the empty frame in test_cam_workflow
    detections = response.json()
    assert len(detections) == 6
    assert sum(det["bbox"] == "[]" for det in detections) == 1
    # An explicit limit is forwarded, an omitted one is left to the API.
    response = user_client.fetch_sequences_detections(sequence_id, limit=2)
    assert response.status_code == 200, response.__dict__
    assert len(response.json()) == 2
    # With sampling and no limit, the API sizes the response to span the sampled set.
    response = user_client.fetch_sequences_detections(sequence_id, sampling=2)
    assert response.status_code == 200, response.__dict__
    assert len(response.json()) == 3  # ceil(6 / 2)
    assert response.headers["x-sampled-total"] == "3"
    assert response.headers["x-sampled-truncated"] == "false"


def test_heartbeat_timeout_override(monkeypatch):
    """heartbeat() uses the client timeout unless an explicit per-call timeout is given."""

    class _Resp:
        status_code = 200
        text = "ok"

    captured: list = []

    def fake_patch(url, headers=None, timeout=None):
        captured.append(timeout)
        return _Resp()

    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: _Resp())
    monkeypatch.setattr(requests, "patch", fake_patch)

    api_client = Client("tok", "http://testserver", timeout=10)
    api_client.heartbeat()
    api_client.heartbeat(timeout=3)
    assert captured == [10, 3]
