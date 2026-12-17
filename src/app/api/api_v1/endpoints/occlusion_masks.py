# Copyright (C) 2025-2026, Pyronear.

# This program is licensed under the Apache License 2.0.
# See LICENSE or go to <https://www.apache.org/licenses/LICENSE-2.0> for full license details.
from typing import cast

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Security, status

from app.api.dependencies import (
    get_camera_crud,
    get_detection_crud,
    get_jwt,
    get_occlusion_mask_crud,
    get_pose_crud,
)
from app.crud import CameraCRUD, DetectionCRUD
from app.crud.crud_occlusion_mask import OcclusionMaskCRUD
from app.crud.crud_pose import PoseCRUD
from app.models import Camera, OcclusionMask, Pose, UserRole
from app.schemas.login import TokenPayload
from app.schemas.occlusion_masks import (
    OcclusionMaskCreate,
    OcclusionMaskRead,
    OcclusionMaskStored,
    OcclusionMaskUpdate,
    OcclusionPoint,
)
from app.services.images import delete_unreferenced_image
from app.services.telemetry import telemetry_client

router = APIRouter()


def reference_of(pose: Pose) -> str:
    """The point is placed on the reference image of the pose: there must be one"""
    if pose.reference_image is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="The pose has no reference image yet."
        )
    return pose.reference_image


@router.post(
    "/",
    status_code=status.HTTP_201_CREATED,
    summary="Create an occlusion mask",
)
async def create_mask(
    payload: OcclusionMaskCreate = Body(...),
    poses: PoseCRUD = Depends(get_pose_crud),
    cameras: CameraCRUD = Depends(get_camera_crud),
    masks: OcclusionMaskCRUD = Depends(get_occlusion_mask_crud),
    token_payload: TokenPayload = Security(
        get_jwt,
        scopes=[UserRole.ADMIN, UserRole.AGENT],
    ),
) -> OcclusionMaskRead:
    pose = cast(Pose, await poses.get(payload.pose_id, strict=True))
    camera = cast(Camera, await cameras.get(pose.camera_id, strict=True))

    if not token_payload.is_admin and token_payload.organization_id != camera.organization_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access forbidden.")

    telemetry_client.capture(
        token_payload.sub,
        event="occlusion_masks-create",
        properties={"pose_id": payload.pose_id},
    )

    db_obj = await masks.create(OcclusionMaskStored(**payload.model_dump(), reference_image=reference_of(pose)))
    return OcclusionMaskRead(**db_obj.model_dump())


@router.get(
    "/{mask_id}",
    status_code=status.HTTP_200_OK,
    summary="Get info about an occlusion mask",
)
async def get_mask(
    mask_id: int = Path(..., gt=0),
    masks: OcclusionMaskCRUD = Depends(get_occlusion_mask_crud),
    poses: PoseCRUD = Depends(get_pose_crud),
    cameras: CameraCRUD = Depends(get_camera_crud),
    token_payload: TokenPayload = Security(
        get_jwt,
        scopes=[UserRole.ADMIN, UserRole.AGENT],
    ),
) -> OcclusionMaskRead:
    mask = cast(OcclusionMask, await masks.get(mask_id, strict=True))
    pose = cast(Pose, await poses.get(mask.pose_id, strict=True))
    camera = cast(Camera, await cameras.get(pose.camera_id, strict=True))

    if not token_payload.is_admin and token_payload.organization_id != camera.organization_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access forbidden.")

    telemetry_client.capture(
        token_payload.sub,
        event="occlusion_masks-get",
        properties={"mask_id": mask_id},
    )

    return OcclusionMaskRead(**mask.model_dump())


@router.patch(
    "/{mask_id}",
    status_code=status.HTTP_200_OK,
    summary="Update an occlusion mask",
)
async def update_mask(
    mask_id: int = Path(..., gt=0),
    payload: OcclusionPoint = Body(...),
    masks: OcclusionMaskCRUD = Depends(get_occlusion_mask_crud),
    poses: PoseCRUD = Depends(get_pose_crud),
    cameras: CameraCRUD = Depends(get_camera_crud),
    detections: DetectionCRUD = Depends(get_detection_crud),
    token_payload: TokenPayload = Security(
        get_jwt,
        scopes=[UserRole.ADMIN, UserRole.AGENT],
    ),
) -> OcclusionMaskRead:
    mask = cast(OcclusionMask, await masks.get(mask_id, strict=True))
    pose = cast(Pose, await poses.get(mask.pose_id, strict=True))
    camera = cast(Camera, await cameras.get(pose.camera_id, strict=True))

    if not token_payload.is_admin and token_payload.organization_id != camera.organization_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access forbidden.")

    telemetry_client.capture(
        token_payload.sub,
        event="occlusion_masks-update",
        properties={"mask_id": mask_id},
    )

    # A moved point is placed on the current reference image of the pose
    previous_reference = mask.reference_image
    db_obj = await masks.update(
        mask_id, OcclusionMaskUpdate(**payload.model_dump(), reference_image=reference_of(pose))
    )
    if previous_reference != db_obj.reference_image:
        await delete_unreferenced_image(camera.organization_id, previous_reference, cameras, poses, detections)
    return OcclusionMaskRead(**db_obj.model_dump())


@router.delete(
    "/{mask_id}",
    status_code=status.HTTP_200_OK,
    summary="Delete an occlusion mask",
)
async def delete_mask(
    mask_id: int = Path(..., gt=0),
    masks: OcclusionMaskCRUD = Depends(get_occlusion_mask_crud),
    poses: PoseCRUD = Depends(get_pose_crud),
    cameras: CameraCRUD = Depends(get_camera_crud),
    detections: DetectionCRUD = Depends(get_detection_crud),
    token_payload: TokenPayload = Security(
        get_jwt,
        scopes=[UserRole.ADMIN, UserRole.AGENT],
    ),
) -> None:
    mask = cast(OcclusionMask, await masks.get(mask_id, strict=True))
    pose = cast(Pose, await poses.get(mask.pose_id, strict=True))
    camera = cast(Camera, await cameras.get(pose.camera_id, strict=True))

    if not token_payload.is_admin and token_payload.organization_id != camera.organization_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access forbidden.")

    telemetry_client.capture(
        token_payload.sub,
        event="occlusion_masks-delete",
        properties={"mask_id": mask_id},
    )

    reference = mask.reference_image  # read before the commit expires the row
    await masks.delete(mask_id)
    await delete_unreferenced_image(camera.organization_id, reference, cameras, poses, detections)
