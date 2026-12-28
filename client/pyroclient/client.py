# Copyright (C) 2020-2026, Pyronear.

# This program is licensed under the Apache License 2.0.
# See LICENSE or go to <https://opensource.org/licenses/Apache-2.0> for full license details.

import math
from enum import Enum
from typing import Any, Dict, List, MutableMapping, Tuple, Union
from urllib.parse import urljoin

import requests
from requests.models import Response

from .exceptions import HTTPRequestError

__all__ = ["Client"]


class ClientRoute(str, Enum):
    # LOGIN
    LOGIN_VALIDATE = "login/validate"
    # CAMERAS
    CAMERAS_HEARTBEAT = "cameras/heartbeat"
    CAMERAS_IMAGE = "cameras/image"
    CAMERAS_FETCH = "cameras/"
    CAMERAS_BY_ID = "cameras/{camera_id}"
    # POSES
    POSES_CREATE = "poses/"
    POSES_BY_ID = "poses/{pose_id}"
    POSES_IMAGE = "poses/{pose_id}/image"
    POSES_REFERENCE_IMAGE = "poses/{pose_id}/reference_image"
    POSES_MASKS_BY_ID = "poses/{pose_id}/occlusion_masks"
    # OCCLUSION MASKS
    OCCLUSION_MASKS_CREATE = "occlusion_masks"
    OCCLUSION_MASKS_BY_ID = "occlusion_masks/{mask_id}"
    # DETECTIONS
    DETECTIONS_CREATE = "detections/"
    DETECTIONS_FETCH = "detections"
    DETECTIONS_URL = "detections/{det_id}/url"
    # SEQUENCES
    SEQUENCES_LABEL = "sequences/{seq_id}/label"
    SEQUENCES_FETCH_DETECTIONS = "sequences/{seq_id}/detections"
    SEQUENCES_FETCH_LATEST = "sequences/unlabeled/latest"
    SEQUENCES_FETCH_FROMDATE = "sequences/all/fromdate"
    # ALERTS
    ALERTS_UNMATCH_SEQUENCE = "alerts/{alert_id}/sequences/{seq_id}/unmatch"
    # ORGS
    ORGS_FETCH = "organizations"


# Same limit as the API: a native crop is a region of the frame, far lighter than the frame itself
MAX_NATIVE_CROP_BYTES = 1024 * 1024


def _to_str(coord: float, ndigits: int = 3) -> str:
    """Format string conditionally"""
    # Round first so values like 0.9996 dump as "1", not "1.000" (rejected by the API pattern)
    coord = round(coord, ndigits)
    return f"{coord:.0f}" if coord == round(coord) else f"{coord:.{ndigits}f}"


def _dump_bbox_to_json(
    bboxes: List[Tuple[float, float, float, float, float]],
) -> str:
    """Performs a custom JSON dump for list of coordinates

    Args:
        bboxes: list of tuples where each tuple is a relative coordinate in order xmin, ymin, xmax, ymax, conf
    Returns:
        the JSON string dump with 3 decimal precision
    """
    if any(coord > 1 or coord < 0 for bbox in bboxes for coord in bbox):
        raise ValueError("coordinates are expected to be relative")
    if any(len(bbox) != 5 for bbox in bboxes):
        raise ValueError("Each bbox is expected to be in format xmin, ymin, xmax, ymax, conf")
    box_strs = (
        f"({_to_str(xmin)},{_to_str(ymin)},{_to_str(xmax)},{_to_str(ymax)},{_to_str(conf)})"
        for xmin, ymin, xmax, ymax, conf in bboxes
    )
    return f"[{','.join(box_strs)}]"


class Client:
    """Isometric Python client for Pyronear wildfire detection API

    Args:
        token: your personal API token
        endpoint: the host for your instance of pyronear API
        timeout (int): number of seconds before request timeout
        kwargs: optional parameters of `requests.post`
    """

    def __init__(
        self,
        token: str,
        host: str = "https://api.pyronear.org",
        timeout: int = 10,
        **kwargs,
    ) -> None:
        # Check host
        if requests.get(urljoin(host, "status"), timeout=timeout, **kwargs).status_code != 200:
            raise ValueError(f"unable to reach host {host}")
        # Prepend API url to each route
        self._route_prefix = urljoin(host, "api/v1/")
        # Check token
        response = requests.get(
            urljoin(self._route_prefix, ClientRoute.LOGIN_VALIDATE),
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout,
            **kwargs,
        )
        if response.status_code != 200:
            raise HTTPRequestError(response.status_code, response.text)
        self.token = token
        self.timeout = timeout

    @property
    def headers(self) -> MutableMapping[str, Union[str, bytes]]:
        return {"Authorization": f"Bearer {self.token}"}

    # CAMERAS
    def fetch_cameras(self) -> Response:
        """List the cameras accessible to the authenticated user. By default, only trustable cameras are returned.

        >>> from pyroclient import client
        >>> api_client = Client("MY_USER_TOKEN")
        >>> response = api_client.fetch_cameras()

        Returns:
            HTTP response
        """
        return requests.get(
            urljoin(self._route_prefix, ClientRoute.CAMERAS_FETCH),
            headers=self.headers,
            timeout=self.timeout,
        )

    def heartbeat(self, timeout: int | None = None) -> Response:
        """Update the last ping of the camera

        >>> from pyroclient import Client
        >>> api_client = Client("MY_CAM_TOKEN")
        >>> response = api_client.heartbeat()

        Args:
            timeout: request timeout in seconds for this call only; defaults to the client timeout

        Returns:
            HTTP response containing the update device info
        """
        return requests.patch(
            urljoin(self._route_prefix, ClientRoute.CAMERAS_HEARTBEAT),
            headers=self.headers,
            timeout=self.timeout if timeout is None else timeout,
        )

    def update_last_image(self, media: bytes) -> Response:
        """Update the last image of the camera

        >>> from pyroclient import Client
        >>> api_client = Client("MY_CAM_TOKEN")
        >>> with open("path/to/my/file.ext", "rb") as f: data = f.read()
        >>> response = api_client.update_last_image(data)

        Returns:
            HTTP response containing the update device info
        """
        return requests.patch(
            urljoin(self._route_prefix, ClientRoute.CAMERAS_IMAGE),
            headers=self.headers,
            files={"file": ("logo.jpg", media, "image/jpeg")},
            timeout=self.timeout,
        )

    # POSES
    def create_pose(
        self,
        camera_id: int,
        azimuth: float,
        patrol_id: int | None = None,
        active: bool = True,
    ) -> Response:
        """Create a pose for a camera

        >>> api_client.create_pose(camera_id=1, azimuth=120.5, patrol_id=3)
        """
        payload: Dict[str, Any] = {
            "camera_id": camera_id,
            "azimuth": azimuth,
            "active": active,
        }
        if patrol_id is not None:
            payload["patrol_id"] = patrol_id

        return requests.post(
            urljoin(self._route_prefix, ClientRoute.POSES_CREATE),
            headers=self.headers,
            json=payload,
            timeout=self.timeout,
        )

    def get_current_poses(self, camera_id: int | None = None) -> Response:
        """Fetch poses for the authenticated camera.

        For admin/agent tokens, provide camera_id to retrieve poses via the camera endpoint.
        """
        if camera_id is not None:
            return requests.get(
                urljoin(self._route_prefix, ClientRoute.CAMERAS_BY_ID.format(camera_id=camera_id)),
                headers=self.headers,
                timeout=self.timeout,
            )
        return requests.get(
            urljoin(self._route_prefix, ClientRoute.POSES_CREATE),
            headers=self.headers,
            timeout=self.timeout,
        )

    def update_pose(
        self,
        pose_id: int,
        azimuth: float | None = None,
        patrol_id: int | None = None,
        active: bool | None = None,
    ) -> Response:
        """Update a pose

        >>> api_client.update_pose(pose_id=1, azimuth=90.0)
        """
        if azimuth is None and patrol_id is None and active is None:
            raise ValueError("At least one of azimuth, patrol_id, or active must be provided")
        payload: Dict[str, Any] = {}
        if azimuth is not None:
            payload["azimuth"] = azimuth
        if patrol_id is not None:
            payload["patrol_id"] = patrol_id
        if active is not None:
            payload["active"] = active

        return requests.patch(
            urljoin(self._route_prefix, ClientRoute.POSES_BY_ID.format(pose_id=pose_id)),
            headers=self.headers,
            json=payload,
            timeout=self.timeout,
        )

    # Backward compatibility alias
    patch_pose = update_pose

    def update_pose_image(self, pose_id: int, media: bytes) -> Response:
        """Update the image of a pose

        >>> from pyroclient import Client
        >>> api_client = Client("MY_TOKEN")
        >>> with open("path/to/my/file.ext", "rb") as f: data = f.read()
        >>> response = api_client.update_pose_image(pose_id=1, media=data)

        Args:
            pose_id: ID of the pose
            media: byte data of the image

        Returns:
            HTTP response containing the updated pose info
        """
        return requests.patch(
            urljoin(self._route_prefix, ClientRoute.POSES_IMAGE.format(pose_id=pose_id)),
            headers=self.headers,
            files={"file": ("image.jpg", media, "image/jpeg")},
            timeout=self.timeout,
        )

    def update_pose_reference_image(self, pose_id: int, media: bytes) -> Response:
        """Replace the reference image of a pose, from which the device measures how much the camera moved

        >>> from pyroclient import Client
        >>> api_client = Client("MY_USER_TOKEN")
        >>> with open("path/to/my/file.ext", "rb") as f: data = f.read()
        >>> response = api_client.update_pose_reference_image(pose_id=1, media=data)

        Args:
            pose_id: ID of the pose
            media: byte data of the image

        Returns:
            HTTP response containing the updated pose info
        """
        return requests.patch(
            urljoin(self._route_prefix, ClientRoute.POSES_REFERENCE_IMAGE.format(pose_id=pose_id)),
            headers=self.headers,
            files={"file": ("image.jpg", media, "image/jpeg")},
            timeout=self.timeout,
        )

    def delete_pose(self, pose_id: int) -> Response:
        """Delete a pose

        >>> api_client.delete_pose(pose_id=1)
        """
        return requests.delete(
            urljoin(self._route_prefix, ClientRoute.POSES_BY_ID.format(pose_id=pose_id)),
            headers=self.headers,
            timeout=self.timeout,
        )

    def list_pose_masks(self, pose_id: int) -> Response:
        """List occlusion masks for a pose (given its pose_id)

        >>> api_client.list_pose_masks(pose_id=1)
        """
        return requests.get(
            urljoin(self._route_prefix, ClientRoute.POSES_MASKS_BY_ID.format(pose_id=pose_id)),
            headers=self.headers,
            timeout=self.timeout,
        )

    # OCCLUSION MASKS

    def create_occlusion_mask(
        self,
        pose_id: int,
        x: float,
        y: float,
    ) -> Response:
        """Place an occlusion point on the source of a recurring false positive, in relative coordinates of the
        pose reference image

        >>> api_client.create_occlusion_mask(pose_id=1, x=0.42, y=0.61)
        """
        payload: Dict[str, Any] = {"pose_id": pose_id, "x": x, "y": y}

        return requests.post(
            urljoin(self._route_prefix, ClientRoute.OCCLUSION_MASKS_CREATE),
            headers=self.headers,
            json=payload,
            timeout=self.timeout,
        )

    def patch_occlusion_mask(
        self,
        mask_id: int,
        x: float,
        y: float,
    ) -> Response:
        """Move an occlusion point, placed again on the current reference image of its pose

        >>> api_client.patch_occlusion_mask(mask_id=1, x=0.42, y=0.6)
        """
        payload = {"x": x, "y": y}

        return requests.patch(
            urljoin(self._route_prefix, ClientRoute.OCCLUSION_MASKS_BY_ID.format(mask_id=mask_id)),
            headers=self.headers,
            json=payload,
            timeout=self.timeout,
        )

    def get_occlusion_mask(
        self,
        mask_id: int,
    ) -> Response:
        """get mask from occlusion mask

        >>> api_client.get_occlusion_mask(mask_id=1")
        """
        return requests.get(
            urljoin(self._route_prefix, ClientRoute.OCCLUSION_MASKS_BY_ID.format(mask_id=mask_id)),
            headers=self.headers,
            timeout=self.timeout,
        )

    def delete_occlusion_mask(self, mask_id: int) -> Response:
        """Delete an occlusion mask

        >>> api_client.delete_occlusion_mask(mask_id=1)
        """
        return requests.delete(
            urljoin(self._route_prefix, ClientRoute.OCCLUSION_MASKS_BY_ID.format(mask_id=mask_id)),
            headers=self.headers,
            timeout=self.timeout,
        )

    # DETECTIONS

    def create_detection(
        self,
        media: bytes,
        bboxes: List[Tuple[float, float, float, float, float]],
        pose_id: int,
        crops: List[bytes] | None = None,
        recorded_at: str | None = None,
        temporal_model_scores: List[float] | None = None,
        native_crops: List[bytes] | None = None,
        native_crop_windows: List[Tuple[float, float, float, float]] | None = None,
        shift: Tuple[float, float, float, str] | None = None,
    ) -> Response:
        """Notify the detection of a wildfire on the picture taken by a camera.

        >>> from pyroclient import Client
        >>> api_client = Client("MY_CAM_TOKEN")
        >>> with open("path/to/my/file.ext", "rb") as f: data = f.read()
        >>> response = api_client.create_detection(data, bboxes=[(.1,.1,.5,.8,.5)], pose_id=12)

        Args:
            media: byte data of the picture
            bboxes: list of tuples where each tuple is a relative coordinate in order xmin, ymin, xmax, ymax, conf.
                An empty list reports a frame with no detection: the API attaches it to recently
                seen sequences of the pose (keeping their frame timeline continuous) and stores
                nothing otherwise (204).
            pose_id: pose_id of the detection
            crops: optional list of cropped pictures, one per bbox (must align with `bboxes`).
                Each crop frames a single object, so its length must equal that of `bboxes`.
            recorded_at: optional ISO 8601 timestamp of when the image was captured on-device.
                Timezone-aware values are converted to UTC server-side; defaults to server now if omitted.
            temporal_model_scores: optional smoke probabilities (0 to 1) from the temporal model run on the
                device, one per bbox (must align with `bboxes`). When given, the API applies its own
                threshold to them instead of scoring the sequences itself.
            native_crops: optional list of regions of the camera frame at its native resolution (not
                downscaled like `media`), one per bbox (must align with `bboxes`), of at most 1 MB each.
            native_crop_windows: position of each native crop in the full frame, as relative coordinates
                in order xmin, ymin, xmax, ymax. Required with `native_crops`, one per native crop. The API
                rejects a window that does not contain its bbox.
            shift: optional camera shift measured on the device, as (dx, dy, score, reference): offset of the
                frame from the reference image of the pose, relative to the frame width and height, the
                registration score, and the bucket key of the reference image it was measured from.

        Returns:
            HTTP response
        """
        if not isinstance(bboxes, (list, tuple)) or len(bboxes) > 5:
            raise ValueError("bboxes must be a list of tuples with a maximum of 5 boxes")
        if crops is not None and len(crops) != len(bboxes):
            raise ValueError("crops must have the same length as bboxes")
        if (native_crops is None) != (native_crop_windows is None):
            raise ValueError("native_crops and native_crop_windows must be given together")
        if native_crops is not None and native_crop_windows is not None:
            if not len(native_crops) == len(native_crop_windows) == len(bboxes):
                raise ValueError("native_crops and native_crop_windows must have the same length as bboxes")
            if any(len(window) != 4 or min(window) < 0 or max(window) > 1 for window in native_crop_windows):
                raise ValueError("native_crop_windows are expected to be relative xmin, ymin, xmax, ymax")
            # Checked before the request: the point is to not send them
            if any(len(crop) > MAX_NATIVE_CROP_BYTES for crop in native_crops):
                raise ValueError(f"native_crops must be at most {MAX_NATIVE_CROP_BYTES} bytes each")
        if temporal_model_scores is not None:
            if len(temporal_model_scores) != len(bboxes):
                raise ValueError("temporal_model_scores must have the same length as bboxes")
            # NaN passes both comparisons, so check finiteness explicitly
            if any(not math.isfinite(score) or score > 1 or score < 0 for score in temporal_model_scores):
                raise ValueError("temporal_model_scores are expected to be probabilities")
        if shift is not None and (
            len(shift) != 4
            or not all(math.isfinite(v) and -1 <= v <= 1 for v in shift[:3])
            or not isinstance(shift[3], str)
            or not shift[3]
        ):
            raise ValueError("shift is expected to be (dx, dy, score, reference) with dx, dy, score in [-1, 1]")
        data: Dict[str, str] = {
            "bboxes": _dump_bbox_to_json(bboxes),
        }
        data["pose_id"] = str(pose_id)
        if recorded_at is not None:
            data["recorded_at"] = recorded_at
        if shift is not None:
            data.update(zip(("shift_x", "shift_y", "shift_score"), (f"{v:.6f}" for v in shift[:3]), strict=True))
            data["shift_reference"] = shift[3]
        if temporal_model_scores is not None:
            data["temporal_model_scores"] = f"[{','.join(_to_str(score) for score in temporal_model_scores)}]"
        # Use a list of tuples (not a dict) so the repeated "crop" key is preserved per bbox.
        files: List[Tuple[str, Tuple[str, bytes, str]]] = [("file", ("frame.jpg", media, "image/jpeg"))]
        if crops is not None:
            files.extend(("crop", ("crop.jpg", crop, "image/jpeg")) for crop in crops)
        if native_crops is not None and native_crop_windows is not None:
            # 6 decimals: 3 would be about 4 px on a 4K frame
            windows = (f"({','.join(_to_str(coord, 6) for coord in window)})" for window in native_crop_windows)
            data["native_crop_windows"] = f"[{','.join(windows)}]"
            files.extend(("native_crop", ("native_crop.jpg", crop, "image/jpeg")) for crop in native_crops)
        return requests.post(
            urljoin(self._route_prefix, ClientRoute.DETECTIONS_CREATE),
            headers=self.headers,
            data=data,
            timeout=self.timeout,
            files=files,
        )

    def get_detection_url(self, detection_id: int) -> Response:
        """Retrieve the URL of the media linked to a detection

        >>> from pyroclient import client
        >>> api_client = Client("MY_USER_TOKEN")
        >>> response = api_client.get_detection_url(1)

        Args:
            detection_id: ID of the associated detection entry

        Returns:
            HTTP response
        """
        return requests.get(
            urljoin(self._route_prefix, ClientRoute.DETECTIONS_URL.format(det_id=detection_id)),
            headers=self.headers,
            timeout=self.timeout,
        )

    def fetch_detections(self, limit: int = 100, offset: int = 0) -> Response:
        """List a page of detections accessible to the authenticated user.

        Pages default to 100 rows (maximum 500), ordered by ID. Advance offset to fetch more.

        >>> from pyroclient import client
        >>> api_client = Client("MY_USER_TOKEN")
        >>> response = api_client.fetch_detections()

        Returns:
            HTTP response
        """
        return requests.get(
            urljoin(self._route_prefix, ClientRoute.DETECTIONS_FETCH),
            params={"limit": limit, "offset": offset},
            headers=self.headers,
            timeout=self.timeout,
        )

    def label_sequence(self, sequence_id: int, is_wildfire: str) -> Response:
        """Update the label of a sequence made by a camera

        >>> from pyroclient import client
        >>> api_client = Client("MY_USER_TOKEN")
        >>> response = api_client.label_sequence(1, is_wildfire="wildfire_smoke")

        Args:
            sequence_id: ID of the associated sequence entry
            is_wildfire: whether this sequence is confirmed as a wildfire

        Returns:
            HTTP response
        """
        return requests.patch(
            urljoin(self._route_prefix, ClientRoute.SEQUENCES_LABEL.format(seq_id=sequence_id)),
            headers=self.headers,
            json={"is_wildfire": is_wildfire},
            timeout=self.timeout,
        )

    def fetch_sequences_from_date(self, from_date: str, limit: int = 15, offset: int = 0) -> Response:
        """List the sequences accessible to the authenticated user for a specific date

        >>> from pyroclient import client
        >>> api_client = Client("MY_USER_TOKEN")
        >>> response = api_client.fetch_sequences_from_date("2023-07-04")

        Args:
            from_date: date of the sequences to fetch
            limit: maximum number of sequences to fetch
            offset: number of sequences to skip before starting to fetch

        Returns:
            HTTP response
        """
        params: Dict[str, str | int] = {"from_date": from_date, "limit": limit, "offset": offset}
        return requests.get(
            urljoin(self._route_prefix, ClientRoute.SEQUENCES_FETCH_FROMDATE),
            headers=self.headers,
            params=params,
            timeout=self.timeout,
        )

    def fetch_latest_sequences(self) -> Response:
        """List the latest sequences accessible to the authenticated user

        >>> from pyroclient import client
        >>> api_client = Client("MY_USER_TOKEN")
        >>> response = api_client.fetch_latest_sequences()

        Returns:
            HTTP response
        """
        return requests.get(
            urljoin(self._route_prefix, ClientRoute.SEQUENCES_FETCH_LATEST),
            headers=self.headers,
            timeout=self.timeout,
        )

    def fetch_sequences_detections(
        self,
        sequence_id: int,
        limit: Union[int, None] = None,
        desc: bool = True,
        with_crop: bool = True,
        sampling: int = 1,
        offset: int = 0,
    ) -> Response:
        """List the detections of a sequence

        >>> from pyroclient import client
        >>> api_client = Client("MY_USER_TOKEN")
        >>> response = api_client.fetch_sequences_detections(1)

        Args:
            sequence_id: ID of the associated sequence entry
            limit: maximum number of detections to fetch. Unset (the default) lets the API pick:
                10, or the size of the whole sampled span capped at 500 when sampling is set
            desc: whether to order the detections by created_at in descending order
            with_crop: whether to include the crop_url for detections that have a crop
            sampling: keep one detection every N (1 = all, max 10000). The kept frames do not
                depend on desc. Leave limit unset to span the sequence, and read the
                X-Sampled-Total / X-Sampled-Truncated response headers
            offset: raw detections to skip, from the oldest end when sampling. Page by advancing
                it in multiples of sampling

        Returns:
            HTTP response
        """
        params: Dict[str, Any] = {
            "desc": desc,
            "with_crop": with_crop,
            "sampling": sampling,
            "offset": offset,
        }
        # Omitted rather than defaulted client-side, so the API can size it from the sampled set.
        if limit is not None:
            params["limit"] = limit
        return requests.get(
            urljoin(self._route_prefix, ClientRoute.SEQUENCES_FETCH_DETECTIONS.format(seq_id=sequence_id)),
            headers=self.headers,
            params=params,
            timeout=self.timeout,
        )

    # ALERTS

    def unmatch_alert_sequence(self, alert_id: int, sequence_id: int) -> Response:
        """Detach a sequence from an alert. If the sequence is no longer linked to any alert,
        a new alert is created for it.

        >>> from pyroclient import client
        >>> api_client = Client("MY_USER_TOKEN")
        >>> response = api_client.unmatch_alert_sequence(1, 2)

        Args:
            alert_id: ID of the alert the sequence should be detached from
            sequence_id: ID of the sequence to detach

        Returns:
            HTTP response
        """
        return requests.post(
            urljoin(
                self._route_prefix,
                ClientRoute.ALERTS_UNMATCH_SEQUENCE.format(alert_id=alert_id, seq_id=sequence_id),
            ),
            headers=self.headers,
            timeout=self.timeout,
        )

    # ORGANIZATIONS

    def fetch_organizations(self) -> Response:
        """List the organizations accessible to the authenticated user

        >>> from pyroclient import client
        >>> api_client = Client("MY_USER_TOKEN")
        >>> response = api_client.fetch_organizations()

        Returns:
            HTTP response
        """
        return requests.get(
            urljoin(self._route_prefix, ClientRoute.ORGS_FETCH),
            headers=self.headers,
            timeout=self.timeout,
        )
