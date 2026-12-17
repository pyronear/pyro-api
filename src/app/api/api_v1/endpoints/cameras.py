# Copyright (C) 2020-2026, Pyronear.

# This program is licensed under the Apache License 2.0.
# See LICENSE or go to <https://www.apache.org/licenses/LICENSE-2.0> for full license details.

import asyncio
from typing import Any, List, cast

from anyio import CapacityLimiter, to_thread
from fastapi import APIRouter, Depends, File, HTTPException, Path, Security, UploadFile, status
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.api.dependencies import get_alert_crud, get_camera_crud, get_detection_crud, get_jwt, get_pose_crud
from app.core.config import settings
from app.core.security import create_access_token
from app.core.time import utcnow
from app.crud import AlertCRUD, CameraCRUD, DetectionCRUD
from app.crud.crud_pose import PoseCRUD
from app.db import get_session
from app.models import AlertSequence, Camera, Detection, OcclusionMask, Pose, Role, Sequence, UserRole
from app.schemas.cameras import (
    CameraAngleOfView,
    CameraCreate,
    CameraDeviceConfig,
    CameraEdit,
    CameraName,
    CameraOut,
    CameraRead,
    CameraTrustable,
    LastActive,
    LastImage,
)
from app.schemas.login import Token, TokenPayload
from app.schemas.poses import PoseReadWithoutImgInfo
from app.services.alerts import refresh_alert_state
from app.services.images import delete_objects, delete_unreferenced_image
from app.services.storage import s3_service, upload_file
from app.services.telemetry import telemetry_client
from app.services.validation import _organization_alert_lock

router = APIRouter()
_image_url_limiter = CapacityLimiter(8)


async def _last_image_url(organization_id: int, last_image: str | None) -> str | None:
    if not last_image:
        return None
    bucket = await to_thread.run_sync(
        s3_service.get_bucket, s3_service.resolve_bucket_name(organization_id), limiter=_image_url_limiter
    )
    exists = await to_thread.run_sync(bucket.check_file_existence, last_image, limiter=_image_url_limiter)
    if not exists:
        return None
    # Presigning is local; keep its mutable URL cache on the event loop.
    return bucket.get_public_url(last_image, verify_exists=False)


@router.post("/", status_code=status.HTTP_201_CREATED, summary="Register a new camera")
async def register_camera(
    payload: CameraCreate,
    cameras: CameraCRUD = Depends(get_camera_crud),
    token_payload: TokenPayload = Security(get_jwt, scopes=[UserRole.ADMIN, UserRole.AGENT]),
) -> CameraOut:
    telemetry_client.capture(token_payload.sub, event="cameras-create", properties={"device_login": payload.name})
    if token_payload.organization_id != payload.organization_id and not token_payload.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access forbidden.")
    camera = await cameras.create(payload)
    return CameraOut(**camera.model_dump())


@router.get(
    "/{camera_id}",
    status_code=status.HTTP_200_OK,
    summary="Fetch the information of a specific camera",
    description="Returns camera details including a presigned S3 URL for the last captured image. `last_image_url` is null if no image has been uploaded yet or if the image is temporarily unavailable in storage.",
)
async def get_camera(
    camera_id: int = Path(..., gt=0),
    cameras: CameraCRUD = Depends(get_camera_crud),
    poses: PoseCRUD = Depends(get_pose_crud),
    token_payload: TokenPayload = Security(get_jwt, scopes=[UserRole.ADMIN, UserRole.AGENT, UserRole.USER]),
) -> CameraRead:
    telemetry_client.capture(token_payload.sub, event="cameras-get", properties={"camera_id": camera_id})
    camera = cast(Camera, await cameras.get(camera_id, strict=True))
    if token_payload.organization_id != camera.organization_id and not token_payload.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access forbidden.")

    cam_poses = await poses.fetch_all(
        filters=[("camera_id", camera_id), ("active", True)],
        order_by="id",
    )
    pose_reads = [PoseReadWithoutImgInfo(**p.model_dump()) for p in cam_poses]

    last_image_url = await _last_image_url(camera.organization_id, camera.last_image)
    return CameraRead(**camera.model_dump(), last_image_url=last_image_url, poses=pose_reads)


@router.get(
    "/",
    status_code=status.HTTP_200_OK,
    summary="Fetch all the cameras",
    description="Returns all cameras accessible to the current user. `last_image_url` is null for a given camera if no image has been uploaded yet or if the image is temporarily unavailable in storage.",
)
async def fetch_cameras(
    include_non_trustable: bool = False,
    cameras: CameraCRUD = Depends(get_camera_crud),
    poses: PoseCRUD = Depends(get_pose_crud),
    token_payload: TokenPayload = Security(get_jwt, scopes=[UserRole.ADMIN, UserRole.AGENT, UserRole.USER]),
) -> List[CameraRead]:
    telemetry_client.capture(token_payload.sub, event="cameras-fetch")
    filters: list[tuple[str, Any]] = []
    if not include_non_trustable:
        filters.append(("is_trustable", True))
    if not token_payload.is_admin:
        filters.append(("organization_id", token_payload.organization_id))
    cams = await cameras.fetch_all(order_by="id", filters=filters)
    if not cams:
        return []

    # One query for every camera; an AsyncSession cannot run concurrent pose queries.
    active_poses = await poses.fetch_all(
        filters=("active", True), in_pair=("camera_id", [cam.id for cam in cams]), order_by="id"
    )
    poses_by_camera: dict[int, list[PoseReadWithoutImgInfo]] = {}
    for pose in active_poses:
        poses_by_camera.setdefault(pose.camera_id, []).append(PoseReadWithoutImgInfo(**pose.model_dump()))

    # S3 existence checks are blocking I/O; keep them off the event loop and cap concurrency.
    urls = await asyncio.gather(*[_last_image_url(cam.organization_id, cam.last_image) for cam in cams])
    return [
        CameraRead(**cam.model_dump(), last_image_url=url, poses=poses_by_camera.get(cam.id, []))
        for cam, url in zip(cams, urls, strict=True)
    ]


@router.patch("/heartbeat", status_code=status.HTTP_200_OK, summary="Update last ping of a camera")
async def heartbeat(
    cameras: CameraCRUD = Depends(get_camera_crud),
    token_payload: TokenPayload = Security(get_jwt, scopes=[Role.CAMERA]),
) -> CameraOut:
    # telemetry_client.capture(f"camera|{token_payload.sub}", event="cameras-heartbeat")
    camera = await cameras.update(token_payload.sub, LastActive(last_active_at=utcnow()))
    return CameraOut(**camera.model_dump())


@router.patch("/image", status_code=status.HTTP_200_OK, summary="Update last image of a camera")
async def update_image(
    file: UploadFile = File(..., alias="file"),
    cameras: CameraCRUD = Depends(get_camera_crud),
    poses: PoseCRUD = Depends(get_pose_crud),
    detections: DetectionCRUD = Depends(get_detection_crud),
    token_payload: TokenPayload = Security(get_jwt, scopes=[Role.CAMERA]),
) -> CameraOut:
    # telemetry_client.capture(f"camera|{token_payload.sub}", event="cameras-image")
    cam = cast(Camera, await cameras.get(token_payload.sub, strict=True))
    # Read before the update, which mutates the same instance
    previous_image = cam.last_image
    bucket_key = await upload_file(file, token_payload.organization_id, token_payload.sub)
    # Update the DB entry
    camera = await cameras.update(token_payload.sub, LastImage(last_image=bucket_key, last_active_at=utcnow()))
    # Then delete the previous image, unless the key is still in use (same key re-sent, pose image, detection frame)
    if isinstance(previous_image, str):
        await delete_unreferenced_image(token_payload.organization_id, previous_image, cameras, poses, detections)
    return CameraOut(**camera.model_dump())


@router.post("/{camera_id}/token", status_code=status.HTTP_200_OK, summary="Request an access token for the camera")
async def create_camera_token(
    camera_id: int = Path(..., gt=0),
    cameras: CameraCRUD = Depends(get_camera_crud),
    token_payload: TokenPayload = Security(get_jwt, scopes=[UserRole.ADMIN]),
) -> Token:
    telemetry_client.capture(token_payload.sub, event="cameras-token", properties={"camera_id": camera_id})
    camera = cast(Camera, await cameras.get(camera_id, strict=True))
    # create access token using user user_id/user_scopes
    token_data = {"sub": str(camera_id), "scopes": ["camera"], "organization_id": camera.organization_id}
    token = create_access_token(token_data, settings.JWT_UNLIMITED)
    return Token(access_token=token, token_type="bearer")  # ruff:ignore[hardcoded-password-func-arg]


@router.patch("/{camera_id}/location", status_code=status.HTTP_200_OK, summary="Update the location of a camera")
async def update_camera_location(
    payload: CameraEdit,
    camera_id: int = Path(..., gt=0),
    cameras: CameraCRUD = Depends(get_camera_crud),
    token_payload: TokenPayload = Security(get_jwt, scopes=[UserRole.ADMIN]),
) -> CameraOut:
    telemetry_client.capture(token_payload.sub, event="cameras-update-location", properties={"camera_id": camera_id})
    camera = await cameras.update(camera_id, payload)
    return CameraOut(**camera.model_dump())


@router.patch("/{camera_id}/name", status_code=status.HTTP_200_OK, summary="Update the name of a camera")
async def update_camera_name(
    payload: CameraName,
    camera_id: int = Path(..., gt=0),
    cameras: CameraCRUD = Depends(get_camera_crud),
    token_payload: TokenPayload = Security(get_jwt, scopes=[UserRole.ADMIN]),
) -> CameraOut:
    telemetry_client.capture(token_payload.sub, event="cameras-update-name", properties={"camera_id": camera_id})
    camera = await cameras.update(camera_id, payload)
    return CameraOut(**camera.model_dump())


@router.patch(
    "/{camera_id}/angle_of_view", status_code=status.HTTP_200_OK, summary="Update the angle of view of a camera"
)
async def update_camera_angle_of_view(
    payload: CameraAngleOfView,
    camera_id: int = Path(..., gt=0),
    cameras: CameraCRUD = Depends(get_camera_crud),
    token_payload: TokenPayload = Security(get_jwt, scopes=[UserRole.ADMIN]),
) -> CameraOut:
    telemetry_client.capture(
        token_payload.sub,
        event="cameras-update-angle-of-view",
        properties={"camera_id": camera_id, "angle_of_view": payload.angle_of_view},
    )
    camera = await cameras.update(camera_id, payload)
    return CameraOut(**camera.model_dump())


@router.patch(
    "/{camera_id}/trustable", status_code=status.HTTP_200_OK, summary="Update the trustable status of a camera"
)
async def update_camera_trustable(
    payload: CameraTrustable,
    camera_id: int = Path(..., gt=0),
    cameras: CameraCRUD = Depends(get_camera_crud),
    token_payload: TokenPayload = Security(get_jwt, scopes=[UserRole.ADMIN]),
) -> CameraOut:
    telemetry_client.capture(
        token_payload.sub,
        event="cameras-update-trustable",
        properties={"camera_id": camera_id, "is_trustable": payload.is_trustable},
    )
    camera = await cameras.update(camera_id, payload)
    return CameraOut(**camera.model_dump())


@router.delete("/{camera_id}", status_code=status.HTTP_200_OK, summary="Delete a camera")
async def delete_camera(
    camera_id: int = Path(..., gt=0),
    cameras: CameraCRUD = Depends(get_camera_crud),
    alerts: AlertCRUD = Depends(get_alert_crud),
    session: AsyncSession = Depends(get_session),
    token_payload: TokenPayload = Security(get_jwt, scopes=[UserRole.ADMIN]),
) -> None:
    telemetry_client.capture(token_payload.sub, event="cameras-deletion", properties={"camera_id": camera_id})
    camera = cast(Camera, await cameras.get(camera_id, strict=True))
    # Serialized with alert attachment: otherwise a validation run could attach a sequence of the camera
    # to a new alert after the read below, and the deletion would leave that alert empty
    async with _organization_alert_lock(camera.organization_id):
        # Read before the deletion: the alerts holding a sequence of the camera, and the keys of its stored objects
        alerts_stmt: Any = (
            select(AlertSequence.alert_id)
            .join(Sequence, cast(Any, Sequence.id == AlertSequence.sequence_id))
            .where(Sequence.camera_id == camera_id)
            .distinct()
        )
        alert_ids = list((await session.exec(alerts_stmt)).all())
        bucket_keys = [camera.last_image] if camera.last_image else []
        images: Any = select(Pose.image).where(Pose.camera_id == camera_id, cast(Any, Pose.image).is_not(None))
        references: Any = select(Pose.reference_image).where(
            Pose.camera_id == camera_id, cast(Any, Pose.reference_image).is_not(None)
        )
        # Occlusion masks keep the reference image their point was placed on, after the pose's reference changed
        mask_references: Any = (
            select(OcclusionMask.reference_image)
            .join(Pose, cast(Any, Pose.id == OcclusionMask.pose_id))
            .where(Pose.camera_id == camera_id)
            .distinct()
        )
        frames: Any = select(
            Detection.bucket_key,
            Detection.crop_bucket_key,
            Detection.native_crop_bucket_key,
            Detection.shift_reference,
        ).where(Detection.camera_id == camera_id)
        bucket_keys.extend((await session.exec(images)).all())
        bucket_keys.extend(key for key in (await session.exec(references)).all() if key not in bucket_keys)
        bucket_keys.extend((await session.exec(mask_references)).all())
        for detection_keys in (await session.exec(frames)).all():
            bucket_keys.extend(key for key in detection_keys if key)
        # The database deletes its poses, sequences and detections, their occlusion masks and alert links
        # (ON DELETE CASCADE)
        await cameras.delete(camera_id, commit=False)
        # Alerts left without sequences are deleted, the others are recomputed from the sequences of other cameras
        for alert_id in alert_ids:
            await refresh_alert_state(alert_id, session, alerts, commit=False)
        await session.commit()
    # Then delete the stored objects, once the rows referencing them are gone
    await delete_objects(camera.organization_id, bucket_keys)


@router.patch(
    "/{camera_id}/device_config", status_code=status.HTTP_200_OK, summary="Update camera device connection config"
)
async def update_camera_device_config(
    payload: CameraDeviceConfig,
    camera_id: int = Path(..., gt=0),
    cameras: CameraCRUD = Depends(get_camera_crud),
    token_payload: TokenPayload = Security(get_jwt, scopes=[UserRole.ADMIN]),
) -> CameraOut:
    telemetry_client.capture(
        token_payload.sub, event="cameras-update-device-config", properties={"camera_id": camera_id}
    )
    camera = await cameras.update(camera_id, payload)
    return CameraOut(**camera.model_dump())
