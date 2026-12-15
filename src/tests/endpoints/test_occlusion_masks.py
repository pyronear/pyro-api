from typing import Any, Dict, Union

import pytest
from httpx import AsyncClient
from sqlmodel.ext.asyncio.session import AsyncSession

from app.services.storage import s3_service


@pytest.mark.parametrize(
    ("user_idx", "payload", "status_code", "status_detail"),
    [
        (None, {"pose_id": 1, "mask": "(0.1,0.1,0.9,0.9)"}, 401, "Not authenticated"),
        (2, {"pose_id": 1, "mask": "(0.1,0.1,0.9,0.9)"}, 403, "Incompatible token scope."),
        (0, {"pose_id": 0, "mask": "(0.1,0.1,0.9,0.9)"}, 422, None),
        (0, {"pose_id": 999, "mask": "(0.1,0.1,0.9,0.9)"}, 404, "Table Pose has no corresponding entry."),
        (1, {"pose_id": 3, "mask": "(0.1,0.1,0.9,0.9)"}, 403, "Access forbidden."),  # agent org 1, camera org 2
        (0, {"pose_id": 1, "mask": "invalid"}, 422, None),
        (0, {"pose_id": 1, "mask": "(0.1,0.1,0.9,0.9)"}, 201, None),
        (1, {"pose_id": 1, "mask": "(0.1,0.1,0.9,0.9)"}, 201, None),
    ],
)
@pytest.mark.asyncio
async def test_create_occlusion_mask(
    async_client: AsyncClient,
    pose_session: AsyncSession,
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

    response = await async_client.post("/occlusion_masks", json=payload, headers=auth)

    assert response.status_code == status_code, print(response.__dict__)

    if isinstance(status_detail, str):
        assert response.json()["detail"] == status_detail

    if response.status_code == 201:
        json_resp = response.json()
        assert "id" in json_resp
        assert json_resp["pose_id"] == payload["pose_id"]
        assert json_resp["mask"] == payload["mask"]
        assert "created_at" in json_resp


@pytest.mark.parametrize(
    ("user_idx", "mask_id", "status_code", "status_detail"),
    [
        (None, 1, 401, "Not authenticated"),
        (2, 1, 403, "Incompatible token scope."),
        (0, 0, 422, None),
        (0, 999, 404, "Table OcclusionMask has no corresponding entry."),
        (1, 4, 403, "Access forbidden."),  # agent wrong org
        (1, 1, 200, None),
        (0, 2, 200, None),
    ],
)
@pytest.mark.asyncio
async def test_get_occlusion_mask(
    async_client: AsyncClient,
    occlusion_mask_session: AsyncSession,
    user_idx: Union[int, None],
    mask_id: int,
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

    response = await async_client.get(f"/occlusion_masks/{mask_id}", headers=auth)

    assert response.status_code == status_code, print(response.__dict__)

    if isinstance(status_detail, str):
        assert response.json()["detail"] == status_detail

    if response.status_code == 200:
        json_resp = response.json()
        assert json_resp["id"] == mask_id
        assert "pose_id" in json_resp
        assert "mask" in json_resp
        assert "created_at" in json_resp


@pytest.mark.parametrize(
    ("user_idx", "mask_id", "payload", "status_code", "status_detail"),
    [
        (None, 1, {"mask": "(0.2,0.2,0.8,0.8)"}, 401, "Not authenticated"),
        (2, 1, {"mask": "(0.2,0.2,0.8,0.8)"}, 403, "Incompatible token scope."),
        (0, 0, {"mask": "(0.2,0.2,0.8,0.8)"}, 422, None),
        (0, 999, {"mask": "(0.2,0.2,0.8,0.8)"}, 404, "Table OcclusionMask has no corresponding entry."),
        (1, 4, {"mask": "(0.2,0.2,0.8,0.8)"}, 403, "Access forbidden."),  # agent org mismatch
        (0, 1, {"mask": "bad_format"}, 422, None),
        (0, 1, {"mask": "(0.2,0.2,0.8,0.8)"}, 200, None),
        (1, 1, {"mask": "(0.3,0.3,0.7,0.7)"}, 200, None),
    ],
)
@pytest.mark.asyncio
async def test_update_occlusion_mask(
    async_client: AsyncClient,
    occlusion_mask_session: AsyncSession,
    user_idx: Union[int, None],
    mask_id: int,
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

    response = await async_client.patch(f"/occlusion_masks/{mask_id}", json=payload, headers=auth)

    assert response.status_code == status_code, print(response.__dict__)

    if isinstance(status_detail, str):
        assert response.json()["detail"] == status_detail

    if response.status_code == 200:
        json_resp = response.json()
        assert json_resp["id"] == mask_id
        assert json_resp["mask"] == payload["mask"]


@pytest.mark.parametrize(
    ("user_idx", "mask_id", "status_code", "status_detail"),
    [
        (None, 1, 401, "Not authenticated"),
        (2, 1, 403, "Incompatible token scope."),
        (0, 0, 422, None),
        (0, 999, 404, "Table OcclusionMask has no corresponding entry."),
        (1, 4, 403, "Access forbidden."),  # agent wrong org
        (1, 1, 200, None),
        (0, 2, 200, None),
    ],
)
@pytest.mark.asyncio
async def test_delete_occlusion_mask(
    async_client: AsyncClient,
    occlusion_mask_session: AsyncSession,
    user_idx: Union[int, None],
    mask_id: int,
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

    response = await async_client.delete(f"/occlusion_masks/{mask_id}", headers=auth)

    assert response.status_code == status_code, print(response.__dict__)

    if isinstance(status_detail, str):
        assert response.json()["detail"] == status_detail


def _stored(organization_id: int, bucket_key: str) -> bool:
    return s3_service.get_bucket(s3_service.resolve_bucket_name(organization_id)).check_file_existence(bucket_key)


@pytest.mark.asyncio
async def test_occlusion_mask_keeps_its_pose_image(
    async_client: AsyncClient,
    pose_session: AsyncSession,
    mock_img: bytes,
):
    """A mask keeps the pose image it was drawn on through the daily pose image upload, until it is redrawn"""
    cam = pytest.camera_table[0]
    org = cam["organization_id"]
    cam_auth = pytest.get_token(cam["id"], ["camera"], org)
    user = pytest.user_table[0]
    user_auth = pytest.get_token(user["id"], user["role"].split(), user["organization_id"])

    async def upload(payload: bytes) -> str:
        response = await async_client.patch(
            "/poses/1/image", files={"file": ("image.jpg", payload, "image/jpeg")}, headers=cam_auth
        )
        assert response.status_code == 200
        return response.json()["image"]

    drawn_on = await upload(mock_img)
    response = await async_client.post(
        "/occlusion_masks", json={"pose_id": 1, "mask": "(0.1,0.1,0.9,0.9)"}, headers=user_auth
    )
    assert response.status_code == 201
    mask = response.json()
    assert mask["image"] == drawn_on
    assert isinstance(mask["image_url"], str)

    # The daily upload replaces the pose image, the mask keeps its own
    redrawn_on = await upload(mock_img + b"next")
    assert _stored(org, drawn_on)
    response = await async_client.get("/poses/1/occlusion_masks", headers=cam_auth)
    assert response.status_code == 200
    listed = next(m for m in response.json() if m["id"] == mask["id"])
    assert listed["image"] == drawn_on
    assert isinstance(listed["image_url"], str)

    # Redrawn on the current pose image: the previous one is no longer referenced
    response = await async_client.patch(
        f"/occlusion_masks/{mask['id']}", json={"mask": "(0.2,0.2,0.8,0.8)"}, headers=user_auth
    )
    assert response.status_code == 200
    assert response.json()["image"] == redrawn_on
    assert not _stored(org, drawn_on)

    # Once the pose moves on and the mask is deleted, nothing references the image anymore
    await upload(mock_img + b"later")
    assert _stored(org, redrawn_on)
    response = await async_client.delete(f"/occlusion_masks/{mask['id']}", headers=user_auth)
    assert response.status_code == 200
    assert not _stored(org, redrawn_on)
