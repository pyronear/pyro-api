# Copyright (C) 2025-2026, Pyronear.

# This program is licensed under the Apache License 2.0.
# See LICENSE or go to <https://www.apache.org/licenses/LICENSE-2.0> for full license details.
import re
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
    OcclusionMaskCreateWithImage,
    OcclusionMaskRead,
    OcclusionMaskUpdate,
    OcclusionMaskUpdateWithImage,
)
from app.services.images import delete_unreferenced_image
from app.services.storage import s3_service
from app.services.telemetry import telemetry_client

router = APIRouter()

FLOAT_PATTERN = r"(0?\.[0-9]{1,3}|0|1)"
MASK_PATTERN = rf"^\({FLOAT_PATTERN},{FLOAT_PATTERN},{FLOAT_PATTERN},{FLOAT_PATTERN}\)$"
mask_regex = re.compile(MASK_PATTERN)


def mask_read(mask: OcclusionMask, organization_id: int) -> OcclusionMaskRead:
    """Read schema of a mask, with a URL to the pose image it was drawn on"""
    image_url = None
    if mask.image is not None:
        bucket = s3_service.get_bucket(s3_service.resolve_bucket_name(organization_id))
        image_url = bucket.get_public_url(mask.image, verify_exists=False)
    return OcclusionMaskRead(**mask.model_dump(), image_url=image_url)


def validate_mask(mask: str) -> None:
    if not mask_regex.match(mask):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=("Invalid mask format. Expected: (xmin, ymin, xmax, ymax) with float values in [0,1]."),
        )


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
    # Validate mask format
    validate_mask(payload.mask)

    pose = cast(Pose, await poses.get(payload.pose_id, strict=True))
    camera = cast(Camera, await cameras.get(pose.camera_id, strict=True))

    if not token_payload.is_admin and token_payload.organization_id != camera.organization_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access forbidden.")

    telemetry_client.capture(
        token_payload.sub,
        event="occlusion_masks-create",
        properties={"pose_id": payload.pose_id},
    )

    # The mask is drawn on the current pose image: keep it, the daily pose image upload replaces it.
    # Locked so that a concurrent replacement either sees this mask or happens first.
    pose = await poses.lock(pose.id)
    db_obj = await masks.create(OcclusionMaskCreateWithImage(**payload.model_dump(), image=pose.image))
    return mask_read(db_obj, camera.organization_id)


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

    return mask_read(mask, camera.organization_id)


@router.patch(
    "/{mask_id}",
    status_code=status.HTTP_200_OK,
    summary="Update an occlusion mask",
)
async def update_mask(
    mask_id: int = Path(..., gt=0),
    payload: OcclusionMaskUpdate = Body(...),
    masks: OcclusionMaskCRUD = Depends(get_occlusion_mask_crud),
    poses: PoseCRUD = Depends(get_pose_crud),
    cameras: CameraCRUD = Depends(get_camera_crud),
    detections: DetectionCRUD = Depends(get_detection_crud),
    token_payload: TokenPayload = Security(
        get_jwt,
        scopes=[UserRole.ADMIN, UserRole.AGENT],
    ),
) -> OcclusionMaskRead:
    # Validate mask format
    validate_mask(payload.mask)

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

    # Read before the update, which mutates the same instance
    previous_image = mask.image
    # A redrawn mask is drawn on the current pose image (locked, as on creation)
    pose = await poses.lock(pose.id)
    db_obj = await masks.update(mask_id, OcclusionMaskUpdateWithImage(mask=payload.mask, image=pose.image))
    if isinstance(previous_image, str) and previous_image != db_obj.image:
        await delete_unreferenced_image(camera.organization_id, previous_image, cameras, poses, detections, masks)
    return mask_read(db_obj, camera.organization_id)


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

    await masks.delete(mask_id)
    if isinstance(mask.image, str):
        await delete_unreferenced_image(camera.organization_id, mask.image, cameras, poses, detections, masks)
