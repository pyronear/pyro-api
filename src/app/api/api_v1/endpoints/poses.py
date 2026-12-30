# Copyright (C) 2020-2026, Pyronear.

# This program is licensed under the Apache License 2.0.
# See LICENSE or go to <https://www.apache.org/licenses/LICENSE-2.0> for full license details.
from typing import List, cast

from fastapi import APIRouter, Body, Depends, File, HTTPException, Path, Security, UploadFile, status

from app.api.dependencies import get_camera_crud, get_detection_crud, get_jwt, get_occlusion_mask_crud, get_pose_crud
from app.crud import CameraCRUD, DetectionCRUD
from app.crud.crud_occlusion_mask import OcclusionMaskCRUD
from app.crud.crud_pose import PoseCRUD
from app.models import Camera, Pose, Role, UserRole
from app.schemas.login import TokenPayload
from app.schemas.occlusion_masks import OcclusionMaskRead
from app.schemas.poses import PoseCreate, PoseImage, PoseRead, PoseReferenceImage, PoseUpdate
from app.services.images import delete_unreferenced_image
from app.services.storage import s3_service, upload_file
from app.services.telemetry import telemetry_client

router = APIRouter()


def pose_read(pose: Pose, organization_id: int, *, with_image_url: bool = True) -> PoseRead:
    """Read schema of a pose, with URLs to its stored images"""
    image_url = reference_image_url = None
    if (with_image_url and pose.image is not None) or pose.reference_image is not None:
        bucket = s3_service.get_bucket(s3_service.resolve_bucket_name(organization_id))
        if with_image_url and pose.image is not None:
            image_url = bucket.get_public_url(pose.image)
        if pose.reference_image is not None:
            reference_image_url = bucket.get_public_url(pose.reference_image, verify_exists=False)
    return PoseRead(**pose.model_dump(), image_url=image_url, reference_image_url=reference_image_url)


@router.post("/", status_code=status.HTTP_201_CREATED, summary="Create a new pose for a camera")
async def create_pose(
    payload: PoseCreate = Body(...),
    poses: PoseCRUD = Depends(get_pose_crud),
    cameras: CameraCRUD = Depends(get_camera_crud),
    token_payload: TokenPayload = Security(get_jwt, scopes=[UserRole.ADMIN, UserRole.AGENT, Role.CAMERA]),
) -> PoseRead:
    telemetry_client.capture(
        token_payload.sub,
        event="poses-create",
        properties={"camera_id": payload.camera_id, "azimuth": payload.azimuth},
    )

    camera = cast(Camera, await cameras.get(payload.camera_id, strict=True))

    if Role.CAMERA in token_payload.scopes:
        if payload.camera_id != token_payload.camera_id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access forbidden.")
    elif token_payload.organization_id != camera.organization_id and not token_payload.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access forbidden.")

    db_pose = await poses.create(payload)
    return PoseRead(**db_pose.model_dump())


@router.get("/", status_code=status.HTTP_200_OK, summary="Fetch poses for the authenticated camera")
async def list_current_poses(
    poses: PoseCRUD = Depends(get_pose_crud),
    token_payload: TokenPayload = Security(get_jwt, scopes=[Role.CAMERA]),
) -> List[PoseRead]:
    telemetry_client.capture(f"camera|{token_payload.sub}", event="poses-list")
    rows = await poses.fetch_all(filters=[("camera_id", token_payload.camera_id), ("active", True)], order_by="id")
    return [pose_read(row, token_payload.organization_id, with_image_url=False) for row in rows]


@router.get("/{pose_id}", status_code=status.HTTP_200_OK, summary="Fetch information of a specific pose")
async def get_pose(
    pose_id: int = Path(..., gt=0),
    poses: PoseCRUD = Depends(get_pose_crud),
    cameras: CameraCRUD = Depends(get_camera_crud),
    token_payload: TokenPayload = Security(get_jwt, scopes=[UserRole.ADMIN, UserRole.AGENT, UserRole.USER]),
) -> PoseRead:
    telemetry_client.capture(token_payload.sub, event="poses-get", properties={"pose_id": pose_id})

    pose = cast(Pose, await poses.get(pose_id, strict=True))
    camera = cast(Camera, await cameras.get(pose.camera_id, strict=True))

    if token_payload.organization_id != camera.organization_id and not token_payload.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access forbidden.")

    return pose_read(pose, camera.organization_id)


@router.patch("/{pose_id}", status_code=status.HTTP_200_OK, summary="Update a pose")
async def update_pose(
    pose_id: int = Path(..., gt=0),
    payload: PoseUpdate = Body(...),
    poses: PoseCRUD = Depends(get_pose_crud),
    cameras: CameraCRUD = Depends(get_camera_crud),
    token_payload: TokenPayload = Security(get_jwt, scopes=[UserRole.AGENT, UserRole.ADMIN, Role.CAMERA]),
) -> PoseRead:
    pose = cast(Pose, await poses.get(pose_id, strict=True))
    camera = cast(Camera, await cameras.get(pose.camera_id, strict=True))

    if Role.CAMERA in token_payload.scopes:
        if pose.camera_id != token_payload.camera_id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access forbidden.")
    elif token_payload.organization_id != camera.organization_id and not token_payload.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access forbidden.")

    db_pose = await poses.update(pose_id, payload)
    return PoseRead(**db_pose.model_dump())


@router.patch("/{pose_id}/image", status_code=status.HTTP_200_OK, summary="Update image of a pose")
async def update_pose_image(
    pose_id: int = Path(..., gt=0),
    file: UploadFile = File(..., alias="file"),
    poses: PoseCRUD = Depends(get_pose_crud),
    cameras: CameraCRUD = Depends(get_camera_crud),
    detections: DetectionCRUD = Depends(get_detection_crud),
    token_payload: TokenPayload = Security(get_jwt, scopes=[UserRole.ADMIN, UserRole.AGENT, Role.CAMERA]),
) -> Pose:
    # telemetry_client.capture(token_payload.sub, event="poses-update-image", properties={"pose_id": pose_id})

    pose = cast(Pose, await poses.get(pose_id, strict=True))
    camera = cast(Camera, await cameras.get(pose.camera_id, strict=True))

    # Authorization checks
    if Role.CAMERA in token_payload.scopes:
        if pose.camera_id != token_payload.camera_id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access forbidden.")
    elif token_payload.organization_id != camera.organization_id and not token_payload.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access forbidden.")

    # Read before the update, which mutates the same instance
    previous_image = pose.image
    # Upload the file using the camera_id (poses belong to cameras)
    bucket_key = await upload_file(file, camera.organization_id, pose.camera_id)

    # Update the DB entry. The first image received stays the reference of the pose
    if pose.reference_image is None:
        await poses.set_reference_image_if_missing(pose_id, bucket_key)
    updated = await poses.update(pose_id, PoseImage(image=bucket_key))
    await poses.session.refresh(updated)  # the reference may have been set by the statement above or a calibration

    # Then delete the previous image, unless the key is still in use (same key re-sent, last image, detection frame,
    # reference image)
    if isinstance(previous_image, str):
        await delete_unreferenced_image(camera.organization_id, previous_image, cameras, poses, detections)

    return updated


@router.patch(
    "/{pose_id}/reference_image",
    status_code=status.HTTP_200_OK,
    summary="Replace the reference image of a pose, e.g. when it is calibrated",
)
async def update_pose_reference_image(
    pose_id: int = Path(..., gt=0),
    file: UploadFile = File(..., alias="file"),
    poses: PoseCRUD = Depends(get_pose_crud),
    cameras: CameraCRUD = Depends(get_camera_crud),
    detections: DetectionCRUD = Depends(get_detection_crud),
    token_payload: TokenPayload = Security(get_jwt, scopes=[UserRole.ADMIN, UserRole.AGENT]),
) -> PoseRead:
    telemetry_client.capture(token_payload.sub, event="poses-update-reference-image", properties={"pose_id": pose_id})
    pose = cast(Pose, await poses.get(pose_id, strict=True))
    camera = cast(Camera, await cameras.get(pose.camera_id, strict=True))
    if token_payload.organization_id != camera.organization_id and not token_payload.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access forbidden.")

    # Read before the update, which mutates the same instance
    previous_reference = pose.reference_image
    bucket_key = await upload_file(file, camera.organization_id, pose.camera_id)
    updated = await poses.update(pose_id, PoseReferenceImage(reference_image=bucket_key))
    if isinstance(previous_reference, str):
        await delete_unreferenced_image(camera.organization_id, previous_reference, cameras, poses, detections)
    return pose_read(updated, camera.organization_id)


@router.delete("/{pose_id}", status_code=status.HTTP_200_OK, summary="Delete a pose")
async def delete_pose(
    pose_id: int = Path(..., gt=0),
    poses: PoseCRUD = Depends(get_pose_crud),
    token_payload: TokenPayload = Security(get_jwt, scopes=[UserRole.ADMIN]),
) -> None:
    telemetry_client.capture(token_payload.sub, event="poses-deletion", properties={"pose_id": pose_id})
    await poses.delete(pose_id)


@router.get(
    "/{pose_id}/occlusion_masks",
    status_code=status.HTTP_200_OK,
    summary="List occlusion masks for a pose",
)
async def list_pose_masks(
    pose_id: int = Path(..., gt=0),
    masks: OcclusionMaskCRUD = Depends(get_occlusion_mask_crud),
    poses: PoseCRUD = Depends(get_pose_crud),
    cameras: CameraCRUD = Depends(get_camera_crud),
    token_payload: TokenPayload = Security(
        get_jwt, scopes=[UserRole.ADMIN, UserRole.AGENT, UserRole.USER, Role.CAMERA]
    ),
) -> List[OcclusionMaskRead]:
    telemetry_client.capture(token_payload.sub, event="occlusion_masks-list", properties={"pose_id": pose_id})
    pose = cast(Pose, await poses.get(pose_id, strict=True))
    camera = cast(Camera, await cameras.get(pose.camera_id, strict=True))

    if token_payload.organization_id != camera.organization_id and not token_payload.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access forbidden.")

    rows = await masks.get_by_pose(pose_id)
    return [OcclusionMaskRead(**row.model_dump()) for row in rows]
