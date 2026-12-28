from typing import Any, Dict, Union

import pytest
from httpx import AsyncClient
from sqlmodel import text
from sqlmodel.ext.asyncio.session import AsyncSession


async def _set_reference(session: AsyncSession, pose_id: int, key: str) -> None:
    await session.exec(text("UPDATE poses SET reference_image = :key WHERE id = :id").bindparams(key=key, id=pose_id))
    await session.commit()


@pytest.mark.parametrize(
    ("user_idx", "payload", "status_code", "status_detail"),
    [
        (None, {"pose_id": 1, "x": 0.5, "y": 0.4}, 401, "Not authenticated"),
        (2, {"pose_id": 1, "x": 0.5, "y": 0.4}, 403, "Incompatible token scope."),
        (0, {"pose_id": 0, "x": 0.5, "y": 0.4}, 422, None),
        (0, {"pose_id": 999, "x": 0.5, "y": 0.4}, 404, "Table Pose has no corresponding entry."),
        (1, {"pose_id": 3, "x": 0.5, "y": 0.4}, 403, "Access forbidden."),  # agent org 1, camera org 2
        (0, {"pose_id": 1, "x": 1.5, "y": 0.4}, 422, None),
        (0, {"pose_id": 1, "x": 0.5}, 422, None),
        (0, {"pose_id": 2, "x": 0.5, "y": 0.4}, 422, "The pose has no reference image yet."),
        (0, {"pose_id": 1, "x": 0.5, "y": 0.4}, 201, None),
        (1, {"pose_id": 1, "x": 0, "y": 1}, 201, None),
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
    await _set_reference(pose_session, 1, "1-ref.jpg")

    response = await async_client.post("/occlusion_masks", json=payload, headers=auth)

    assert response.status_code == status_code, print(response.__dict__)

    if isinstance(status_detail, str):
        assert response.json()["detail"] == status_detail

    if response.status_code == 201:
        json_resp = response.json()
        assert "id" in json_resp
        assert json_resp["pose_id"] == payload["pose_id"]
        assert (json_resp["x"], json_resp["y"]) == (payload["x"], payload["y"])
        assert json_resp["reference_image"] == "1-ref.jpg"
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
        assert {"x", "y", "reference_image", "created_at"} <= json_resp.keys()


@pytest.mark.parametrize(
    ("user_idx", "mask_id", "payload", "status_code", "status_detail"),
    [
        (None, 1, {"x": 0.2, "y": 0.3}, 401, "Not authenticated"),
        (2, 1, {"x": 0.2, "y": 0.3}, 403, "Incompatible token scope."),
        (0, 0, {"x": 0.2, "y": 0.3}, 422, None),
        (0, 999, {"x": 0.2, "y": 0.3}, 404, "Table OcclusionMask has no corresponding entry."),
        (1, 4, {"x": 0.2, "y": 0.3}, 403, "Access forbidden."),  # agent org mismatch
        (0, 1, {"x": 0.2}, 422, None),
        (0, 1, {"x": 0.2, "y": -0.1}, 422, None),
        (0, 1, {"x": 0.2, "y": 0.3}, 200, None),
        (1, 1, {"x": 0.3, "y": 0.35}, 200, None),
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

    # The pose was recalibrated since the point was placed: a moved point is placed on the new reference
    await _set_reference(occlusion_mask_session, 1, "1-new-ref.jpg")
    response = await async_client.patch(f"/occlusion_masks/{mask_id}", json=payload, headers=auth)

    assert response.status_code == status_code, print(response.__dict__)

    if isinstance(status_detail, str):
        assert response.json()["detail"] == status_detail

    if response.status_code == 200:
        json_resp = response.json()
        assert json_resp["id"] == mask_id
        assert (json_resp["x"], json_resp["y"]) == (payload["x"], payload["y"])
        assert json_resp["reference_image"] == "1-new-ref.jpg"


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
