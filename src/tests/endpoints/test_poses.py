from datetime import datetime
from typing import Any, Dict, Union
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlmodel.ext.asyncio.session import AsyncSession

from app.api.api_v1.endpoints import poses as poses_endpoint
from app.services.storage import s3_service

# Every upload inside `patch(FROZEN_CLOCK, ...)` falls in the same second, as back-to-back requests do
FROZEN_CLOCK = "app.services.storage.utcnow"
FROZEN_NOW = datetime(2026, 7, 29, 12, 0, 5)


def _stored(organization_id: int, bucket_key: str) -> bool:
    return s3_service.get_bucket(s3_service.resolve_bucket_name(organization_id)).check_file_existence(bucket_key)


@pytest.mark.parametrize(
    ("user_idx", "payload", "status_code", "status_detail"),
    [
        (
            None,
            {"camera_id": 1, "azimuth": 45.0, "patrol_id": 1},
            401,
            "Not authenticated",
        ),
        (
            0,
            {"camera_id": 1, "patrol_id": 1},
            422,
            None,
        ),
        (
            0,
            {"camera_id": 999, "azimuth": 45.0, "patrol_id": 1},
            404,
            "Table Camera has no corresponding entry.",
        ),
        (
            2,  # org 2
            {"camera_id": 1, "azimuth": 45.0, "patrol_id": 1},  # camera 1 = org 1
            403,
            "Incompatible token scope.",
        ),
        (
            0,
            {"camera_id": 1, "azimuth": 45.0, "patrol_id": 1},
            201,
            None,
        ),
        (
            1,
            {"camera_id": 1, "azimuth": 90.0, "patrol_id": 120},
            201,
            None,
        ),
    ],
)
@pytest.mark.asyncio
async def test_create_pose(
    async_client: AsyncClient,
    camera_session: AsyncSession,
    user_idx: Union[int, None],
    payload: Dict[str, Any],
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

    response = await async_client.post("/poses", json=payload, headers=auth)
    assert response.status_code == status_code, print(response.__dict__)
    if isinstance(status_detail, str):
        assert response.json()["detail"] == status_detail

    if response.status_code == 201:
        json_resp = response.json()

        assert "id" in json_resp
        assert json_resp["camera_id"] == payload["camera_id"]
        assert json_resp["azimuth"] == payload["azimuth"]
        assert json_resp.get("patrol_id") == payload.get("patrol_id")


@pytest.mark.parametrize(
    ("cam_idx", "payload", "status_code", "status_detail"),
    [
        (
            0,
            {"camera_id": 1, "azimuth": 45.0, "patrol_id": 1},
            201,
            None,
        ),
        (
            0,
            {"camera_id": 2, "azimuth": 45.0, "patrol_id": 1},
            403,
            "Access forbidden.",
        ),
    ],
)
@pytest.mark.asyncio
async def test_create_pose_camera_scope(
    async_client: AsyncClient,
    camera_session: AsyncSession,
    cam_idx: int,
    payload: Dict[str, Any],
    status_code: int,
    status_detail: Union[str, None],
):
    auth = pytest.get_token(
        pytest.camera_table[cam_idx]["id"],
        ["camera"],
        pytest.camera_table[cam_idx]["organization_id"],
    )

    response = await async_client.post("/poses", json=payload, headers=auth)
    assert response.status_code == status_code, print(response.__dict__)
    if isinstance(status_detail, str):
        assert response.json()["detail"] == status_detail

    if response.status_code == 201:
        json_resp = response.json()
        assert json_resp["camera_id"] == payload["camera_id"]
        assert json_resp["azimuth"] == payload["azimuth"]
        assert json_resp.get("patrol_id") == payload.get("patrol_id")


@pytest.mark.parametrize(
    ("user_idx", "pose_id", "status_code", "status_detail", "expected_pose"),
    [
        (None, 1, 401, "Not authenticated", None),
        (0, 0, 422, None, None),
        (0, 999, 404, "Table Pose has no corresponding entry.", None),
        (2, 1, 403, "Access forbidden.", None),
        (
            0,
            1,
            200,
            None,
            {
                "id": 1,
                "camera_id": 1,
                "azimuth": 45.0,
                "patrol_id": 1,
                "active": True,
                "image": None,
                "image_url": None,
                "reference_image": None,
                "reference_image_url": None,
            },
        ),
        (
            1,
            2,
            200,
            None,
            {
                "id": 2,
                "camera_id": 1,
                "azimuth": 90.0,
                "patrol_id": 1,
                "active": True,
                "image": None,
                "image_url": None,
                "reference_image": None,
                "reference_image_url": None,
            },
        ),
    ],
)
@pytest.mark.asyncio
async def test_get_pose(
    async_client: AsyncClient,
    camera_session: AsyncSession,
    pose_session: AsyncSession,
    user_idx: Union[int, None],
    pose_id: int,
    status_code: int,
    status_detail: Union[str, None],
    expected_pose: Union[dict, None],
):
    auth = None
    if isinstance(user_idx, int):
        auth = pytest.get_token(
            pytest.user_table[user_idx]["id"],
            pytest.user_table[user_idx]["role"].split(),
            pytest.user_table[user_idx]["organization_id"],
        )

    response = await async_client.get(f"/poses/{pose_id}", headers=auth)
    assert response.status_code == status_code, print(response.__dict__)

    if isinstance(status_detail, str):
        assert response.json()["detail"] == status_detail

    if response.status_code == 200:
        json_resp = response.json()
        assert json_resp == expected_pose


@pytest.mark.parametrize(
    ("user_idx", "pose_id", "payload", "status_code", "status_detail", "expected_updated"),
    [
        (None, 1, {"azimuth": 50.0}, 401, "Not authenticated", None),
        (0, 0, {"azimuth": 50.0}, 422, None, None),
        (0, 999, {"azimuth": 50.0}, 404, "Table Pose has no corresponding entry.", None),
        (2, 1, {"azimuth": 50.0}, 403, "Incompatible token scope.", None),
        (
            0,
            1,
            {"azimuth": 123.4, "patrol_id": 123},
            200,
            None,
            {
                "id": 1,
                "camera_id": 1,
                "azimuth": 123.4,
                "patrol_id": 123,
                "active": True,
                "image": None,
                "image_url": None,
                "reference_image": None,
                "reference_image_url": None,
            },
        ),
        (
            1,
            2,
            {"patrol_id": 456},
            200,
            None,
            {
                "id": 2,
                "camera_id": 1,
                "azimuth": 90.0,
                "patrol_id": 456,
                "active": True,
                "image": None,
                "image_url": None,
                "reference_image": None,
                "reference_image_url": None,
            },
        ),
    ],
)
@pytest.mark.asyncio
async def test_update_pose(
    async_client: AsyncClient,
    camera_session: AsyncSession,
    pose_session: AsyncSession,
    user_idx: Union[int, None],
    pose_id: int,
    payload: dict,
    status_code: int,
    status_detail: Union[str, None],
    expected_updated: Union[dict, None],
):
    auth = None
    if isinstance(user_idx, int):
        auth = pytest.get_token(
            pytest.user_table[user_idx]["id"],
            pytest.user_table[user_idx]["role"].split(),
            pytest.user_table[user_idx]["organization_id"],
        )

    response = await async_client.patch(f"/poses/{pose_id}", json=payload, headers=auth)
    assert response.status_code == status_code, print(response.__dict__)

    if isinstance(status_detail, str):
        assert response.json()["detail"] == status_detail

    if response.status_code == 200:
        json_resp = response.json()
        assert json_resp == expected_updated


@pytest.mark.parametrize(
    ("cam_idx", "status_code", "expected_count"),
    [
        (0, 200, 2),
        (1, 200, 1),
    ],
)
@pytest.mark.asyncio
async def test_list_current_poses_camera(
    async_client: AsyncClient,
    camera_session: AsyncSession,
    pose_session: AsyncSession,
    cam_idx: int,
    status_code: int,
    expected_count: int,
):
    auth = pytest.get_token(
        pytest.camera_table[cam_idx]["id"],
        ["camera"],
        pytest.camera_table[cam_idx]["organization_id"],
    )

    response = await async_client.get("/poses", headers=auth)
    assert response.status_code == status_code, print(response.__dict__)
    if response.status_code == 200:
        json_resp = response.json()
        assert isinstance(json_resp, list)
        assert len(json_resp) == expected_count
        assert {pose["camera_id"] for pose in json_resp} == {pytest.camera_table[cam_idx]["id"]}


@pytest.mark.parametrize(
    ("cam_idx", "pose_id", "payload", "status_code", "status_detail"),
    [
        (0, 1, {"azimuth": 111.1}, 200, None),
        (0, 3, {"azimuth": 111.1}, 403, "Access forbidden."),
    ],
)
@pytest.mark.asyncio
async def test_update_pose_camera_scope(
    async_client: AsyncClient,
    camera_session: AsyncSession,
    pose_session: AsyncSession,
    cam_idx: int,
    pose_id: int,
    payload: dict,
    status_code: int,
    status_detail: Union[str, None],
):
    auth = pytest.get_token(
        pytest.camera_table[cam_idx]["id"],
        ["camera"],
        pytest.camera_table[cam_idx]["organization_id"],
    )

    response = await async_client.patch(f"/poses/{pose_id}", json=payload, headers=auth)
    assert response.status_code == status_code, print(response.__dict__)
    if isinstance(status_detail, str):
        assert response.json()["detail"] == status_detail
    if response.status_code == 200:
        json_resp = response.json()
        assert json_resp["id"] == pose_id
        assert json_resp["azimuth"] == payload["azimuth"]


@pytest.mark.parametrize(
    ("user_idx", "pose_id", "status_code", "status_detail"),
    [
        (None, 1, 401, "Not authenticated"),
        (0, 0, 422, None),
        (1, 1, 403, "Incompatible token scope."),
        (2, 1, 403, "Incompatible token scope."),
        (0, 999, 404, "Table Pose has no corresponding entry."),
        (0, 1, 200, None),
    ],
)
@pytest.mark.asyncio
async def test_delete_pose(
    async_client: AsyncClient,
    camera_session: AsyncSession,
    pose_session: AsyncSession,
    user_idx: Union[int, None],
    pose_id: int,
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

    response = await async_client.delete(f"/poses/{pose_id}", headers=auth)

    assert response.status_code == status_code, print(response.__dict__)

    if isinstance(status_detail, str):
        assert response.json()["detail"] == status_detail


@pytest.mark.parametrize(
    ("user_idx", "cam_idx", "pose_id", "status_code", "expected_count"),
    [
        (None, None, 1, 401, None),
        (0, None, 1, 200, 2),  # admin
        (1, None, 1, 200, 2),  # agent
        (2, None, 1, 403, 2),  # user from other org
        (None, 0, 1, 200, 2),  # cam
        (None, 1, 1, 403, 2),  # cam from other org
    ],
)
@pytest.mark.asyncio
async def test_list_pose_occlusion_masks(
    async_client: AsyncClient,
    occlusion_mask_session: AsyncSession,
    user_idx: Union[int, None],
    cam_idx: Union[int, None],
    pose_id: int,
    status_code: int,
    expected_count: Union[int, None],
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

    response = await async_client.get(f"/poses/{pose_id}/occlusion_masks", headers=auth)

    assert response.status_code == status_code, print(response.__dict__)

    if status_code == 200:
        assert isinstance(response.json(), list)
        assert len(response.json()) == expected_count


@pytest.mark.parametrize(
    ("auth_type", "auth_idx", "pose_id", "status_code", "status_detail"),
    [
        (None, None, 1, 401, "Not authenticated"),
        ("camera", 0, 1, 200, None),  # Camera updating its own pose
        ("camera", 0, 3, 403, "Access forbidden."),  # Camera updating another camera's pose
        ("user", 0, 1, 200, None),  # Admin can update
        ("user", 1, 1, 200, None),  # Agent in same org can update
        ("user", 2, 1, 403, "Incompatible token scope."),  # Agent in different org cannot update
    ],
)
@pytest.mark.asyncio
async def test_update_pose_image(
    async_client: AsyncClient,
    camera_session: AsyncSession,
    pose_session: AsyncSession,
    mock_img: bytes,
    auth_type: Union[str, None],
    auth_idx: Union[int, None],
    pose_id: int,
    status_code: int,
    status_detail: Union[str, None],
):
    """Test updating a pose image"""
    auth = None
    if auth_type == "camera":
        auth = pytest.get_token(
            pytest.camera_table[auth_idx]["id"],
            ["camera"],
            pytest.camera_table[auth_idx]["organization_id"],
        )
    elif auth_type == "user":
        auth = pytest.get_token(
            pytest.user_table[auth_idx]["id"],
            pytest.user_table[auth_idx]["role"].split(),
            pytest.user_table[auth_idx]["organization_id"],
        )

    response = await async_client.patch(
        f"/poses/{pose_id}/image",
        files={"file": ("test_image.png", mock_img, "image/png")},
        headers=auth,
    )

    assert response.status_code == status_code, print(response.__dict__)
    if isinstance(status_detail, str):
        assert response.json()["detail"] == status_detail

    if response.status_code // 100 == 2:
        json_resp = response.json()
        assert isinstance(json_resp["image"], str)
        assert json_resp["image"] != ""  # Should have a bucket key


@pytest.mark.asyncio
async def test_get_pose_after_image_upload(
    async_client: AsyncClient,
    camera_session: AsyncSession,
    pose_session: AsyncSession,
    mock_img: bytes,
):
    """Test that getting a pose after uploading an image returns a valid image_url"""
    # Get admin token
    auth = pytest.get_token(
        pytest.user_table[0]["id"],  # Admin user
        pytest.user_table[0]["role"].split(),
        pytest.user_table[0]["organization_id"],
    )

    pose_id = 1

    # First, upload an image to the pose
    upload_response = await async_client.patch(
        f"/poses/{pose_id}/image",
        files={"file": ("test_image.png", mock_img, "image/png")},
        headers=auth,
    )
    assert upload_response.status_code == 200
    assert upload_response.json()["image"] is not None

    # Then, retrieve the pose and verify image_url is generated
    get_response = await async_client.get(f"/poses/{pose_id}", headers=auth)
    assert get_response.status_code == 200

    json_resp = get_response.json()
    assert "image" in json_resp
    assert "image_url" in json_resp
    # Verify image_url is a valid string (presigned S3 URL)
    assert isinstance(json_resp["image"], str)
    assert isinstance(json_resp["image_url"], str)
    assert json_resp["image_url"] is not None
    assert len(json_resp["image_url"]) > 0
    # Verify the URL contains expected S3 components
    assert "http" in json_resp["image_url"]  # Should be a valid URL


@pytest.mark.asyncio
async def test_patch_response_does_not_include_image_url(
    async_client: AsyncClient,
    camera_session: AsyncSession,
    pose_session: AsyncSession,
    mock_img: bytes,
):
    """Test that PATCH /poses/{pose_id}/image returns Pose (not PoseRead), so no image_url"""
    # Get admin token
    auth = pytest.get_token(
        pytest.user_table[0]["id"],
        pytest.user_table[0]["role"].split(),
        pytest.user_table[0]["organization_id"],
    )

    pose_id = 1

    # Upload image
    response = await async_client.patch(
        f"/poses/{pose_id}/image",
        files={"file": ("test_image.png", mock_img, "image/png")},
        headers=auth,
    )

    assert response.status_code == 200
    json_resp = response.json()

    # CRITICAL: Verify PATCH returns Pose model (has 'image' but NOT 'image_url')
    assert "image" in json_resp
    assert json_resp["image"] is not None
    assert isinstance(json_resp["image"], str)

    # This is the key assertion: image_url should NOT be in PATCH response
    assert "image_url" not in json_resp  # ← Documents API behavior!


@pytest.mark.asyncio
async def test_update_pose_image_twice(
    async_client: AsyncClient,
    camera_session: AsyncSession,
    pose_session: AsyncSession,
    mock_img: bytes,
):
    """Test uploading image twice to cover old image deletion path"""
    auth = pytest.get_token(
        pytest.user_table[0]["id"],
        pytest.user_table[0]["role"].split(),
        pytest.user_table[0]["organization_id"],
    )

    pose_id = 1

    # First upload
    response1 = await async_client.patch(
        f"/poses/{pose_id}/image",
        files={"file": ("image1.png", mock_img, "image/png")},
        headers=auth,
    )
    assert response1.status_code == 200
    assert response1.json()["image"] is not None

    # Second upload - this covers the deletion of old image
    response2 = await async_client.patch(
        f"/poses/{pose_id}/image",
        files={"file": ("image2.png", mock_img, "image/png")},
        headers=auth,
    )
    assert response2.status_code == 200
    assert response2.json()["image"] is not None
    assert _stored(pytest.user_table[0]["organization_id"], response2.json()["image"])


@pytest.mark.asyncio
async def test_update_pose_image_same_bytes_same_second(
    async_client: AsyncClient,
    camera_session: AsyncSession,
    pose_session: AsyncSession,
    mock_img: bytes,
):
    """A retry within the same second gets the same key: it must not delete the image it just stored"""
    cam = pytest.camera_table[0]
    auth = pytest.get_token(cam["id"], ["camera"], cam["organization_id"])
    with patch(FROZEN_CLOCK, return_value=FROZEN_NOW):
        for _ in range(2):
            response = await async_client.patch(
                "/poses/1/image", files={"file": ("image.jpg", mock_img, "image/jpeg")}, headers=auth
            )
            assert response.status_code == 200
    assert _stored(cam["organization_id"], response.json()["image"])


@pytest.mark.asyncio
async def test_update_pose_image_deletes_previous_image(
    async_client: AsyncClient,
    camera_session: AsyncSession,
    pose_session: AsyncSession,
    mock_img: bytes,
):
    cam = pytest.camera_table[0]
    auth = pytest.get_token(cam["id"], ["camera"], cam["organization_id"])
    keys = []
    for payload in (mock_img, mock_img + b"next", mock_img + b"last"):
        response = await async_client.patch(
            "/poses/1/image", files={"file": ("image.jpg", payload, "image/jpeg")}, headers=auth
        )
        assert response.status_code == 200
        keys.append(response.json()["image"])
    assert len(set(keys)) == 3
    # The first image is the reference of the pose: kept
    assert _stored(cam["organization_id"], keys[0])
    assert not _stored(cam["organization_id"], keys[1])
    assert _stored(cam["organization_id"], keys[2])


@pytest.mark.asyncio
async def test_pose_images_with_same_bytes_are_independent(
    async_client: AsyncClient,
    camera_session: AsyncSession,
    pose_session: AsyncSession,
    mock_img: bytes,
):
    """Two poses of one camera given the same image in the same second: replacing one keeps the other"""
    cam = pytest.camera_table[0]
    auth = pytest.get_token(cam["id"], ["camera"], cam["organization_id"])
    with patch(FROZEN_CLOCK, return_value=FROZEN_NOW):
        for pose_id in (1, 2):
            response = await async_client.patch(
                f"/poses/{pose_id}/image", files={"file": ("image.jpg", mock_img, "image/jpeg")}, headers=auth
            )
            assert response.status_code == 200
    pose_2_key = response.json()["image"]
    response = await async_client.patch(
        "/poses/1/image", files={"file": ("image.jpg", mock_img + b"next", "image/jpeg")}, headers=auth
    )
    assert response.status_code == 200
    assert _stored(cam["organization_id"], pose_2_key)


@pytest.mark.asyncio
async def test_camera_image_update_keeps_pose_image(
    async_client: AsyncClient,
    camera_session: AsyncSession,
    pose_session: AsyncSession,
    mock_img: bytes,
):
    """The engine sends one frame as last image then as daily pose image: the next last image keeps the pose image"""
    cam = pytest.camera_table[0]
    auth = pytest.get_token(cam["id"], ["camera"], cam["organization_id"])
    # A first pose image, kept as the reference of the pose
    response = await async_client.patch(
        "/poses/1/image", files={"file": ("first.jpg", mock_img + b"first", "image/jpeg")}, headers=auth
    )
    assert response.status_code == 200
    with patch(FROZEN_CLOCK, return_value=FROZEN_NOW):
        response = await async_client.patch(
            "/cameras/image", files={"file": ("frame.jpg", mock_img, "image/jpeg")}, headers=auth
        )
        assert response.status_code == 200
        response = await async_client.patch(
            "/poses/1/image", files={"file": ("frame.jpg", mock_img, "image/jpeg")}, headers=auth
        )
        assert response.status_code == 200
    pose_key = response.json()["image"]
    response = await async_client.patch(
        "/cameras/image", files={"file": ("frame.jpg", mock_img + b"next", "image/jpeg")}, headers=auth
    )
    assert response.status_code == 200
    assert _stored(cam["organization_id"], pose_key)
    # Once the pose moves on too, nothing references the shared object anymore
    response = await async_client.patch(
        "/poses/1/image", files={"file": ("frame.jpg", mock_img + b"pose", "image/jpeg")}, headers=auth
    )
    assert response.status_code == 200
    assert not _stored(cam["organization_id"], pose_key)


@pytest.mark.asyncio
async def test_pose_keeps_its_first_image_as_reference(
    async_client: AsyncClient,
    camera_session: AsyncSession,
    pose_session: AsyncSession,
    mock_img: bytes,
):
    """The first image received stays the reference of the pose: later uploads replace the image only"""
    cam = pytest.camera_table[0]
    cam_auth = pytest.get_token(cam["id"], ["camera"], cam["organization_id"])
    admin = pytest.user_table[0]
    auth = pytest.get_token(admin["id"], admin["role"].split(), admin["organization_id"])

    first = await async_client.patch(
        "/poses/1/image", files={"file": ("a.png", mock_img, "image/png")}, headers=cam_auth
    )
    assert first.status_code == 200, first.text
    reference = first.json()["image"]
    assert first.json()["reference_image"] == reference

    second = await async_client.patch(
        "/poses/1/image", files={"file": ("b.png", mock_img + b"next", "image/png")}, headers=cam_auth
    )
    assert second.status_code == 200, second.text
    assert second.json()["image"] != reference
    assert second.json()["reference_image"] == reference
    # The replaced image is still the reference: not deleted
    assert _stored(cam["organization_id"], reference)

    pose = (await async_client.get("/poses/1", headers=auth)).json()
    assert pose["reference_image"] == reference
    assert "http" in pose["reference_image_url"]
    listed = {p["id"]: p for p in (await async_client.get("/poses", headers=cam_auth)).json()}
    assert listed[1]["reference_image"] == reference
    assert "http" in listed[1]["reference_image_url"]
    assert listed[1]["image_url"] is None


@pytest.mark.asyncio
async def test_first_image_keeps_a_concurrent_calibration(
    async_client: AsyncClient,
    camera_session: AsyncSession,
    pose_session: AsyncSession,
    mock_img: bytes,
    monkeypatch: pytest.MonkeyPatch,
):
    """A calibration committed while the first camera image uploads is not overwritten by it"""
    cam = pytest.camera_table[0]
    cam_auth = pytest.get_token(cam["id"], ["camera"], cam["organization_id"])
    real_upload = poses_endpoint.upload_file

    async def upload_during_calibration(*args, **kwargs):
        key = await real_upload(*args, **kwargs)
        # Raw SQL: the pose instance read by the endpoint still has no reference
        await pose_session.exec(text("UPDATE poses SET reference_image = 'calibrated' WHERE id = 1"))
        await pose_session.commit()
        return key

    monkeypatch.setattr(poses_endpoint, "upload_file", upload_during_calibration)
    response = await async_client.patch(
        "/poses/1/image", files={"file": ("a.png", mock_img, "image/png")}, headers=cam_auth
    )
    assert response.status_code == 200, response.text
    assert response.json()["reference_image"] == "calibrated"


@pytest.mark.parametrize(
    ("auth_type", "auth_idx", "status_code"),
    [
        ("user", 0, 200),  # Admin
        ("user", 1, 200),  # Agent of the organization
        ("user", 2, 403),  # User from another organization
        ("camera", 0, 403),  # The camera cannot set its own reference
    ],
)
@pytest.mark.asyncio
async def test_update_pose_reference_image(
    async_client: AsyncClient,
    camera_session: AsyncSession,
    pose_session: AsyncSession,
    mock_img: bytes,
    auth_type: str,
    auth_idx: int,
    status_code: int,
):
    """A calibration replaces the reference image; the daily pose image upload keeps it"""
    cam = pytest.camera_table[0]
    cam_auth = pytest.get_token(cam["id"], ["camera"], cam["organization_id"])
    first = await async_client.patch(
        "/poses/1/image", files={"file": ("a.jpg", mock_img, "image/jpeg")}, headers=cam_auth
    )
    old_reference = first.json()["reference_image"]

    if auth_type == "camera":
        auth = cam_auth
    else:
        user = pytest.user_table[auth_idx]
        auth = pytest.get_token(user["id"], user["role"].split(), user["organization_id"])
    response = await async_client.patch(
        "/poses/1/reference_image", files={"file": ("ref.jpg", mock_img + b"ref", "image/jpeg")}, headers=auth
    )
    assert response.status_code == status_code, response.text
    if status_code != 200:
        return
    reference = response.json()["reference_image"]
    assert reference != old_reference
    assert "http" in response.json()["reference_image_url"]
    assert _stored(cam["organization_id"], reference)
    # The old reference is still the pose image: kept until the next daily upload replaces it
    assert _stored(cam["organization_id"], old_reference)
    daily = await async_client.patch(
        "/poses/1/image", files={"file": ("b.jpg", mock_img + b"next", "image/jpeg")}, headers=cam_auth
    )
    assert daily.json()["reference_image"] == reference
    assert not _stored(cam["organization_id"], old_reference)


@pytest.mark.asyncio
async def test_replaced_reference_is_kept_while_shifts_cite_it(
    async_client: AsyncClient,
    camera_session: AsyncSession,
    pose_session: AsyncSession,
    mock_img: bytes,
):
    """Shifts measured from a reference stay readable after a calibration: the old image is kept while cited"""
    cam = pytest.camera_table[0]
    org = cam["organization_id"]
    cam_auth = pytest.get_token(cam["id"], ["camera"], org)
    admin = pytest.user_table[0]
    admin_auth = pytest.get_token(admin["id"], admin["role"].split(), admin["organization_id"])

    old = (
        await async_client.patch("/poses/1/image", files={"file": ("a.jpg", mock_img, "image/jpeg")}, headers=cam_auth)
    ).json()["reference_image"]
    detection = await async_client.post(
        "/detections",
        data={
            "pose_id": 1,
            "bboxes": "[(0.1,0.1,0.2,0.2,0.9)]",
            "shift_x": "0.01",
            "shift_y": "0",
            "shift_score": "0.9",
            "shift_reference": old,
        },
        files={"file": ("d.jpg", mock_img + b"alert", "image/jpeg")},
        headers=cam_auth,
    )
    assert detection.status_code == 201, detection.text
    await async_client.patch(
        "/poses/1/reference_image", files={"file": ("ref.jpg", mock_img + b"ref", "image/jpeg")}, headers=admin_auth
    )
    await async_client.patch(
        "/poses/1/image", files={"file": ("b.jpg", mock_img + b"next", "image/jpeg")}, headers=cam_auth
    )
    # Neither the pose image nor its reference any more, but a shift was measured from it
    assert _stored(org, old)

    response = await async_client.delete(f"/detections/{detection.json()['id']}", headers=admin_auth)
    assert response.status_code == 200, response.text
    assert not _stored(org, old)


@pytest.mark.asyncio
async def test_replaced_reference_is_kept_while_occlusion_points_cite_it(
    async_client: AsyncClient,
    camera_session: AsyncSession,
    pose_session: AsyncSession,
    mock_img: bytes,
):
    """Points placed on a reference stay checkable after a calibration: the old image is kept while cited"""
    cam = pytest.camera_table[0]
    org = cam["organization_id"]
    cam_auth = pytest.get_token(cam["id"], ["camera"], org)
    admin = pytest.user_table[0]
    admin_auth = pytest.get_token(admin["id"], admin["role"].split(), admin["organization_id"])

    old = (
        await async_client.patch("/poses/1/image", files={"file": ("a.jpg", mock_img, "image/jpeg")}, headers=cam_auth)
    ).json()["reference_image"]
    mask = await async_client.post("/occlusion_masks", json={"pose_id": 1, "x": 0.5, "y": 0.4}, headers=admin_auth)
    assert mask.status_code == 201, mask.text
    assert mask.json()["reference_image"] == old
    await async_client.patch(
        "/poses/1/reference_image", files={"file": ("ref.jpg", mock_img + b"ref", "image/jpeg")}, headers=admin_auth
    )
    await async_client.patch(
        "/poses/1/image", files={"file": ("b.jpg", mock_img + b"next", "image/jpeg")}, headers=cam_auth
    )
    # Neither the pose image nor its reference any more, but a point was placed on it
    assert _stored(org, old)

    response = await async_client.delete(f"/occlusion_masks/{mask.json()['id']}", headers=admin_auth)
    assert response.status_code == 200, response.text
    assert not _stored(org, old)
