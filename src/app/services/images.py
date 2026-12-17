# Copyright (C) 2026, Pyronear.

# This program is licensed under the Apache License 2.0.
# See LICENSE or go to <https://opensource.org/licenses/Apache-2.0> for full license details.

import logging
from typing import Iterable

from anyio import to_thread
from botocore.exceptions import BotoCoreError, ClientError
from sqlmodel import select

from app.crud import CameraCRUD, DetectionCRUD, PoseCRUD
from app.models import OcclusionMask
from app.services.storage import s3_service

__all__ = ["delete_objects", "delete_unreferenced_crop", "delete_unreferenced_image"]

logger = logging.getLogger("uvicorn.error")


def _delete_object(organization_id: int, bucket_key: str) -> None:
    try:
        s3_service.get_bucket(s3_service.resolve_bucket_name(organization_id)).delete_file(bucket_key)
    except (ClientError, BotoCoreError, ValueError) as e:
        # The row is already committed: a leftover object is harmless, a failed request is not.
        # ValueError: S3Bucket raises it when a bucket that is not cached yet can't be reached.
        logger.warning(f"Could not delete unreferenced object {bucket_key}: {e}")


async def delete_unreferenced_image(
    organization_id: int,
    bucket_key: str,
    cameras: CameraCRUD,
    poses: PoseCRUD,
    detections: DetectionCRUD,
) -> None:
    """Delete an image object once no camera, pose (image or reference image), detection (frame or reference of
    its shift) or occlusion mask (image its point was placed on) references its key, to call after the row update"""
    # A key only depends on the camera, the upload second and the content: the same frame sent as last image,
    # pose image or detection frame within one second is one object
    if (
        await cameras.fetch_all(filters=("last_image", bucket_key), limit=1)
        or await poses.fetch_all(filters=("image", bucket_key), limit=1)
        or await poses.fetch_all(filters=("reference_image", bucket_key), limit=1)
        or await detections.fetch_all(filters=("bucket_key", bucket_key), limit=1)
        or await detections.fetch_all(filters=("shift_reference", bucket_key), limit=1)
        or (
            await poses.session.exec(select(OcclusionMask.id).where(OcclusionMask.reference_image == bucket_key))
        ).first()
    ):
        return
    _delete_object(organization_id, bucket_key)


async def delete_unreferenced_crop(
    organization_id: int, crop_bucket_key: str, detections: DetectionCRUD, column: str = "crop_bucket_key"
) -> None:
    """Delete a crop object once no detection references its key, to call after the row deletion.

    `column` is the detection column holding the key: `crop_bucket_key` or `native_crop_bucket_key`.
    """
    # Same key format, with a prefix of its own: only another crop of the same column can share it
    if not await detections.fetch_all(filters=(column, crop_bucket_key), limit=1):
        _delete_object(organization_id, crop_bucket_key)


async def delete_objects(organization_id: int, bucket_keys: Iterable[str]) -> None:
    """Delete the objects of many keys (images and crops), to call once no row references them.

    Every key starts with the id of its camera, and ids are never reused: once a camera's rows are
    deleted, its keys are referenced nowhere.
    """
    # A frame shared by several detections is listed once per detection
    keys = sorted(set(bucket_keys))
    if not keys:
        return
    try:
        bucket = s3_service.get_bucket(s3_service.resolve_bucket_name(organization_id))
        await to_thread.run_sync(bucket.delete_files, keys)
    except (ClientError, BotoCoreError, ValueError) as e:
        # The rows are already committed: leftover objects are harmless, a failed request is not
        logger.warning(f"Could not delete {len(keys)} objects: {e}")
