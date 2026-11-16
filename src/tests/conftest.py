import asyncio
import io
import os
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, AsyncGenerator, Dict, Iterable, Union, cast
from urllib.parse import parse_qsl

import httpx
import jwt
import pytest
import pytest_asyncio
import requests
from botocore.exceptions import ClientError
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, update
from sqlalchemy.orm import sessionmaker
from sqlmodel import SQLModel, select, text
from sqlmodel.ext.asyncio.session import AsyncSession

from app.api.api_v1.endpoints import login, users
from app.core import keycloak
from app.core.config import settings
from app.core.security import create_access_token, hash_share_token
from app.core.time import utcnow
from app.db import engine, session_factory
from app.main import app
from app.models import (
    Alert,
    AlertSequence,
    AlertShare,
    Camera,
    Detection,
    OcclusionMask,
    Organization,
    Pose,
    Sequence,
    User,
    Webhook,
)
from app.services import storage
from app.services.storage import s3_service
from app.services.validation import process_next_due_validation

dt_format = "%Y-%m-%dT%H:%M:%S.%f"

USER_TABLE = [
    {
        "id": 1,
        "organization_id": 1,
        "role": "admin",
        "login": "first_login",
        "hashed_password": "hashed_first_pwd",
        "created_at": datetime.strptime("2024-02-23T08:18:45.447773", dt_format),
    },
    {
        "id": 2,
        "organization_id": 1,
        "role": "agent",
        "login": "second_login",
        "hashed_password": "hashed_second_pwd",
        "created_at": datetime.strptime("2024-02-23T08:18:45.447774", dt_format),
    },
    {
        "id": 3,
        "organization_id": 2,
        "role": "user",
        "login": "third_login",
        "hashed_password": "hashed_third_pwd",
        "created_at": datetime.strptime("2024-02-23T08:18:45.447774", dt_format),
    },
]

ORGANIZATION_TABLE = [
    {
        "id": 1,
        "name": "organization-1",
        "telegram_id": None,
        "slack_hook": None,
    },
    {
        "id": 2,
        "name": "organization-2",
        "telegram_id": None,
        "slack_hook": os.environ["SLACK_HOOK"],
    },
]

CAM_TABLE = [
    {
        "id": 1,
        "organization_id": 1,
        "name": "cam-1",
        "angle_of_view": 91.3,
        "elevation": 110.6,
        "lat": 3.6,
        "lon": -45.2,
        "is_trustable": True,
        "last_active_at": datetime.strptime("2023-11-07T15:07:19.226673", dt_format),
        "last_image": None,
        "created_at": datetime.strptime("2023-11-07T15:07:19.226673", dt_format),
    },
    {
        "id": 2,
        "organization_id": 2,
        "name": "cam-2",
        "angle_of_view": 91.3,
        "elevation": 110.6,
        "lat": 3.6,
        "lon": -45.2,
        "is_trustable": False,
        "last_active_at": None,
        "last_image": None,
        "created_at": datetime.strptime("2023-11-07T15:07:19.226673", dt_format),
    },
]

POSE_TABLE = [
    {
        "id": 1,
        "camera_id": 1,
        "azimuth": 45.0,
        "patrol_id": 1,
        "active": True,
    },
    {
        "id": 2,
        "camera_id": 1,
        "azimuth": 90.0,
        "patrol_id": 1,
        "active": True,
    },
    {
        "id": 3,
        "camera_id": 2,
        "azimuth": 180.0,
        "patrol_id": 1,
        "active": True,
    },
]

OCCLUSION_MASK_TABLE = [
    {
        "id": 1,
        "pose_id": 1,
        "mask": "(0.1,0.1,0.9,0.9)",
        "created_at": datetime.strptime("2025-01-01T00:00:00.000000", dt_format),
    },
    {
        "id": 2,
        "pose_id": 1,
        "mask": "(0.1,0.1,0.9,0.9)",
        "created_at": datetime.strptime("2025-01-02T00:00:00.000000", dt_format),
    },
    {
        "id": 3,
        "pose_id": 2,
        "mask": "(1,0.1,0.9,0.9)",
        "created_at": datetime.strptime("2025-01-03T00:00:00.000000", dt_format),
    },
    {
        "id": 4,
        "pose_id": 3,
        "mask": "(1,0.1,0.1,0.9)",
        "created_at": datetime.strptime("2025-01-03T00:00:00.000000", dt_format),
    },
]

DET_TABLE = [
    {
        "id": 1,
        "camera_id": 1,
        "pose_id": 1,
        "sequence_id": 1,
        "bucket_key": "my_file",
        "crop_bucket_key": None,
        "native_crop_bucket_key": None,
        "native_crop_window": None,
        "shift_x": None,
        "shift_y": None,
        "shift_score": None,
        "shift_reference": None,
        "bbox": "[(.1,.1,.7,.8,.9)]",
        "others_bboxes": None,
        "created_at": datetime.strptime("2023-11-07T15:08:19.226673", dt_format),
        "recorded_at": datetime.strptime("2023-11-07T15:08:19.226673", dt_format),
    },
    {
        "id": 2,
        "camera_id": 1,
        "pose_id": 1,
        "sequence_id": 1,
        "bucket_key": "my_file",
        "crop_bucket_key": None,
        "native_crop_bucket_key": None,
        "native_crop_window": None,
        "shift_x": None,
        "shift_y": None,
        "shift_score": None,
        "shift_reference": None,
        "bbox": "[(.1,.1,.7,.8,.9)]",
        "others_bboxes": None,
        "created_at": datetime.strptime("2023-11-07T15:18:19.226673", dt_format),
        "recorded_at": datetime.strptime("2023-11-07T15:18:19.226673", dt_format),
    },
    {
        "id": 3,
        "camera_id": 1,
        "pose_id": 1,
        "sequence_id": 1,
        "bucket_key": "my_file",
        "crop_bucket_key": None,
        "native_crop_bucket_key": None,
        "native_crop_window": None,
        "shift_x": None,
        "shift_y": None,
        "shift_score": None,
        "shift_reference": None,
        "bbox": "[(.1,.1,.7,.8,.9)]",
        "others_bboxes": None,
        "created_at": datetime.strptime("2023-11-07T15:28:19.226673", dt_format),
        "recorded_at": datetime.strptime("2023-11-07T15:28:19.226673", dt_format),
    },
    {
        "id": 4,
        "camera_id": 2,
        "pose_id": 3,
        "sequence_id": 2,
        "bucket_key": "my_file",
        "crop_bucket_key": None,
        "native_crop_bucket_key": None,
        "native_crop_window": None,
        "shift_x": None,
        "shift_y": None,
        "shift_score": None,
        "shift_reference": None,
        "bbox": "[(.1,.1,.7,.8,.9)]",
        "others_bboxes": None,
        "created_at": datetime.strptime("2023-11-07T16:08:19.226673", dt_format),
        "recorded_at": datetime.strptime("2023-11-07T16:08:19.226673", dt_format),
    },
]

SEQ_TABLE = [
    {
        "id": 1,
        "camera_id": 1,
        "pose_id": 1,
        "camera_azimuth": 43.7,
        "is_wildfire": "wildfire_smoke",
        "sequence_azimuth": 34.6,
        "cone_angle": 54.8,
        "started_at": datetime.strptime("2023-11-07T15:08:19.226673", dt_format),
        "last_seen_at": datetime.strptime("2023-11-07T15:28:19.226673", dt_format),
        "max_conf": None,
        "temporal_model_score": None,
        "temporal_model_version": None,
        "temporal_api_version": None,
        "is_validated": True,
    },
    {
        "id": 2,
        "camera_id": 2,
        "pose_id": 3,
        "camera_azimuth": 74.8,
        "is_wildfire": None,
        "sequence_azimuth": 65.7,
        "cone_angle": 54.8,
        "started_at": datetime.strptime("2023-11-07T16:08:19.226673", dt_format),
        "last_seen_at": datetime.strptime("2023-11-07T16:08:19.226673", dt_format),
        "max_conf": None,
        "temporal_model_score": None,
        "temporal_model_version": None,
        "temporal_api_version": None,
        "is_validated": True,
    },
]

ALERT_TABLE = [
    {
        "id": 1,
        "organization_id": 1,
        "lat": 3.7,
        "lon": -45.1,
        "started_at": datetime.strptime("2023-11-07T15:08:19.226673", dt_format),
        "last_seen_at": datetime.strptime("2023-11-07T15:28:19.226673", dt_format),
    },
    {
        "id": 2,
        "organization_id": 2,
        "lat": None,
        "lon": None,
        "started_at": datetime.strptime("2023-11-07T16:08:19.226673", dt_format),
        "last_seen_at": datetime.strptime("2023-11-07T16:08:19.226673", dt_format),
    },
]

ALERT_SEQUENCE_TABLE = [
    {"alert_id": 1, "sequence_id": 1},
    {"alert_id": 2, "sequence_id": 2},
]

# Plaintext tokens of the seeded share links: only their hashes are stored
SHARE_TOKENS = ["active-token-org-1", "expired-token-org-1", "revoked-token-org-1", "active-token-org-2"]

SHARE_TABLE = [
    {
        "id": 1,
        "alert_id": 1,
        "organization_id": 1,
        "created_by": "2",
        "token_hash": hash_share_token(SHARE_TOKENS[0]),
        "created_at": datetime.strptime("2023-11-07T15:30:00.000000", dt_format),
        "expires_at": datetime.strptime("2100-01-01T00:00:00.000000", dt_format),
        "revoked_at": None,
    },
    {
        "id": 2,
        "alert_id": 1,
        "organization_id": 1,
        "created_by": "2",
        "token_hash": hash_share_token(SHARE_TOKENS[1]),
        "created_at": datetime.strptime("2023-11-07T15:31:00.000000", dt_format),
        "expires_at": datetime.strptime("2023-11-09T15:31:00.000000", dt_format),
        "revoked_at": None,
    },
    {
        "id": 3,
        "alert_id": 1,
        "organization_id": 1,
        "created_by": "1",
        "token_hash": hash_share_token(SHARE_TOKENS[2]),
        "created_at": datetime.strptime("2023-11-07T15:32:00.000000", dt_format),
        "expires_at": datetime.strptime("2100-01-01T00:00:00.000000", dt_format),
        "revoked_at": datetime.strptime("2023-11-07T15:40:00.000000", dt_format),
    },
    {
        "id": 4,
        "alert_id": 2,
        "organization_id": 2,
        "created_by": "3",
        "token_hash": hash_share_token(SHARE_TOKENS[3]),
        "created_at": datetime.strptime("2023-11-07T16:10:00.000000", dt_format),
        "expires_at": datetime.strptime("2100-01-01T00:00:00.000000", dt_format),
        "revoked_at": None,
    },
]

WEBHOOK_TABLE = [
    {
        "id": 1,
        "url": f"http://localhost:8050{settings.API_V1_STR}",
    },
    {
        "id": 2,
        "url": "http://localhost:9999",
    },
]


@pytest_asyncio.fixture(loop_scope="session")
async def async_client() -> AsyncGenerator[AsyncClient, None]:
    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport,
        base_url=f"http://api.localhost:8050{settings.API_V1_STR}",
        follow_redirects=True,
        timeout=5,
    ) as client:
        yield client


@pytest_asyncio.fixture(autouse=True, loop_scope="session")
async def _drain_detached_notifications():
    """Detached notification tasks must finish inside the test's event loop."""
    from app.services import validation as validation_service

    yield
    pending = list(validation_service._pending_notifications)
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


async def drain_validation_queue(timeout_seconds: float = 30.0) -> None:
    """Synchronously drain the validation queue (the worker loop is not running in tests).

    A bare claim-until-empty loop is racy under CI load: the claim query only picks rows
    with ``validation_due_at <= utcnow()`` and no active lease, so a retry backoff, a
    leftover lease, or a clock step on the runner can hide a still-pending job and end
    the drain while a sequence is left unprocessed. Each round therefore backdates every
    pending due time (and clears leases) before claiming, so the loop only stops once the
    queue is provably empty. The deadline guards against a job that keeps re-queueing.
    """
    due_col = cast(Any, Sequence.validation_due_at)
    deadline = time.monotonic() + timeout_seconds
    while True:
        async with session_factory() as session:
            stmt: Any = (
                update(Sequence)
                .where(due_col.is_not(None))
                .values(validation_due_at=utcnow() - timedelta(seconds=60), validation_lease_until=None)
            )
            await session.exec(stmt)
            await session.commit()
        if not await process_next_due_validation():
            return
        if time.monotonic() > deadline:
            async with session_factory() as session:
                res = await session.exec(select(Sequence).where(due_col.is_not(None)))
                pending = [
                    (seq.id, seq.validation_due_at, seq.validation_lease_until, seq.validation_attempts)
                    for seq in res.all()
                ]
            # The last claim may have emptied the queue right as the deadline passed:
            # only fail when jobs actually remain, else let the next claim confirm.
            if pending:
                pytest.fail(f"Validation queue not drained after {timeout_seconds}s; still pending: {pending}")


@pytest_asyncio.fixture(loop_scope="session")
async def async_session() -> AsyncSession:
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)

    async_session_maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with async_session_maker() as session:
        async with session.begin():
            for table in reversed(SQLModel.metadata.sorted_tables):
                await session.exec(table.delete())
                if hasattr(table.c, "id"):
                    await session.exec(text(f"ALTER SEQUENCE {table.name}_id_seq RESTART WITH 1"))

        yield session
        await session.rollback()


def mock_verify_password(plain_password, hashed_password):
    return hashed_password == f"hashed_{plain_password}"


def mock_hash_password(password):
    return f"hashed_{password}"


@pytest.fixture(scope="session")
def mock_img():
    # Get Pyronear logo
    return requests.get("https://avatars.githubusercontent.com/u/61667887?s=200&v=4", timeout=5).content


@pytest.fixture
def pinned_url_window(monkeypatch):
    """Freeze the presigned-URL cache window so a test cannot straddle a rollover."""
    monkeypatch.setattr(storage, "_url_cache_window", lambda _url_expiration: 10**9)
    for bucket in storage.s3_service._buckets.values():
        # Otherwise whichever consumer runs second starts warm off the first one's entries.
        bucket._url_cache.clear()


@pytest_asyncio.fixture(loop_scope="session")
async def organization_session(async_session: AsyncSession):
    for entry in ORGANIZATION_TABLE:
        async_session.add(Organization(**entry))
    await async_session.commit()
    await async_session.exec(
        text(
            f"ALTER SEQUENCE {Organization.__tablename__}_id_seq RESTART WITH {max(entry['id'] for entry in ORGANIZATION_TABLE) + 1}"
        )
    )
    await async_session.commit()
    # Create buckets
    for entry in ORGANIZATION_TABLE:
        s3_service.create_bucket(s3_service.resolve_bucket_name(entry["id"]))
    yield async_session
    await async_session.rollback()
    # Delete buckets
    try:
        for entry in ORGANIZATION_TABLE:
            await s3_service.delete_bucket(s3_service.resolve_bucket_name(entry["id"]))
    except ValueError:
        pass


@pytest_asyncio.fixture(loop_scope="session")
async def webhook_session(async_session: AsyncSession):
    for entry in WEBHOOK_TABLE:
        async_session.add(Webhook(**entry))
    await async_session.commit()
    await async_session.exec(
        text(
            f"ALTER SEQUENCE {Webhook.__tablename__}_id_seq RESTART WITH {max(entry['id'] for entry in WEBHOOK_TABLE) + 1}"
        )
    )
    await async_session.commit()
    yield async_session
    await async_session.rollback()


@pytest_asyncio.fixture(loop_scope="session")
async def user_session(organization_session: AsyncSession, monkeypatch):
    monkeypatch.setattr(users, "hash_password", mock_hash_password)
    monkeypatch.setattr(login, "verify_password", mock_verify_password)
    for entry in USER_TABLE:
        organization_session.add(User(**entry))
    await organization_session.commit()
    await organization_session.exec(
        text(f"ALTER SEQUENCE {User.__tablename__}_id_seq RESTART WITH {max(entry['id'] for entry in USER_TABLE) + 1}")
    )
    await organization_session.commit()
    yield organization_session
    await organization_session.rollback()


@pytest_asyncio.fixture(loop_scope="session")
async def camera_session(user_session: AsyncSession, organization_session: AsyncSession):
    for entry in CAM_TABLE:
        user_session.add(Camera(**entry))
    await user_session.commit()
    await user_session.exec(
        text(f"ALTER SEQUENCE {Camera.__tablename__}_id_seq RESTART WITH {max(entry['id'] for entry in CAM_TABLE) + 1}")
    )
    await user_session.commit()
    yield user_session
    await user_session.rollback()


@pytest_asyncio.fixture(loop_scope="session")
async def pose_session(camera_session: AsyncSession):
    for entry in POSE_TABLE:
        camera_session.add(Pose(**entry))
    await camera_session.commit()
    await camera_session.exec(
        text(f"ALTER SEQUENCE {Pose.__tablename__}_id_seq RESTART WITH {max(entry['id'] for entry in POSE_TABLE) + 1}")
    )
    await camera_session.commit()
    yield camera_session
    await camera_session.rollback()


@pytest_asyncio.fixture(loop_scope="session")
async def occlusion_mask_session(pose_session: AsyncSession):
    for entry in OCCLUSION_MASK_TABLE:
        pose_session.add(OcclusionMask(**entry))
    await pose_session.commit()
    await pose_session.exec(
        text(
            f"ALTER SEQUENCE {OcclusionMask.__tablename__}_id_seq RESTART WITH {max(entry['id'] for entry in OCCLUSION_MASK_TABLE) + 1}"
        )
    )
    await pose_session.commit()
    yield pose_session
    await pose_session.rollback()


@pytest_asyncio.fixture(loop_scope="session")
async def sequence_session(pose_session: AsyncSession):
    for entry in SEQ_TABLE:
        pose_session.add(Sequence(**entry))
    await pose_session.commit()
    await pose_session.exec(
        text(
            f"ALTER SEQUENCE {Sequence.__tablename__}_id_seq RESTART WITH {max(entry['id'] for entry in SEQ_TABLE) + 1}"
        )
    )
    await pose_session.commit()
    yield pose_session
    await pose_session.rollback()


@pytest_asyncio.fixture(loop_scope="session")
async def detection_session(pose_session: AsyncSession, sequence_session: AsyncSession):
    for entry in DET_TABLE:
        sequence_session.add(Detection(**entry))
    await sequence_session.commit()
    # Update the detection index count
    await sequence_session.exec(
        text(
            f"ALTER SEQUENCE {Detection.__tablename__}_id_seq RESTART WITH {max(entry['id'] for entry in DET_TABLE) + 1}"
        )
    )
    await sequence_session.commit()
    # Create bucket files
    for entry in DET_TABLE:
        bucket = s3_service.get_bucket(s3_service.resolve_bucket_name(entry["camera_id"]))
        bucket.upload_file(entry["bucket_key"], io.BytesIO(b""))
    yield sequence_session
    await sequence_session.rollback()
    # Delete bucket files
    try:
        for entry in DET_TABLE:
            bucket = s3_service.get_bucket(s3_service.resolve_bucket_name(entry["camera_id"]))
            bucket.delete_file(entry["bucket_key"])
    except ClientError:
        pass


@pytest_asyncio.fixture(loop_scope="session")
async def alert_session(detection_session: AsyncSession):
    for entry in ALERT_TABLE:
        detection_session.add(Alert(**entry))
    await detection_session.commit()
    for entry in ALERT_SEQUENCE_TABLE:
        detection_session.add(AlertSequence(**entry))
    await detection_session.commit()
    await detection_session.exec(
        text(
            f"ALTER SEQUENCE {Alert.__tablename__}_id_seq RESTART WITH {max(entry['id'] for entry in ALERT_TABLE) + 1}"
        )
    )
    await detection_session.commit()
    yield detection_session
    await detection_session.rollback()


@pytest_asyncio.fixture(loop_scope="session")
async def share_session(alert_session: AsyncSession):
    for entry in SHARE_TABLE:
        alert_session.add(AlertShare(**entry))
    await alert_session.commit()
    await alert_session.exec(
        text(
            f"ALTER SEQUENCE {AlertShare.__tablename__}_id_seq RESTART WITH {max(entry['id'] for entry in SHARE_TABLE) + 1}"
        )
    )
    await alert_session.commit()
    yield alert_session
    await alert_session.rollback()


def get_token(access_id: int, scopes: str, organizationid: int) -> Dict[str, str]:
    token_data = {"sub": str(access_id), "scopes": scopes, "organization_id": organizationid}
    token = create_access_token(token_data)
    return {"Authorization": f"Bearer {token}"}


KEYCLOAK_ISSUER = "http://keycloak.test/realms/pyronear"
KEYCLOAK_KID = "test-signing-key"
KEYCLOAK_PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
KEYCLOAK_JWKS = {
    "keys": [
        {**jwt.algorithms.RSAAlgorithm.to_jwk(KEYCLOAK_PRIVATE_KEY.public_key(), as_dict=True), "kid": KEYCLOAK_KID}
    ]
}


class StaticJWKSClient:
    def get_signing_key(self, kid: Union[str, None]) -> SimpleNamespace:
        if kid != KEYCLOAK_KID:
            raise jwt.PyJWKClientError("Unable to find a signing key that matches the token")
        return SimpleNamespace(key=KEYCLOAK_PRIVATE_KEY.public_key())


KEYCLOAK_CLIENT_SECRET = "pyro-api-test-secret"  # ruff:ignore[hardcoded-password-string]


class FakeIntrospection:
    """Keycloak's introspection endpoint: tokens are active until revoked."""

    def __init__(self) -> None:
        self.revoked: set = set()
        self.calls: list = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        form = dict(parse_qsl(request.content.decode()))
        self.calls.append(form)
        if (form.get("client_id"), form.get("client_secret")) != (settings.KEYCLOAK_CLIENT_ID, KEYCLOAK_CLIENT_SECRET):
            return httpx.Response(401, json={"error": "invalid_client"})
        return httpx.Response(200, json={"active": form.get("token") not in self.revoked})


@pytest.fixture(autouse=True)
def keycloak_realm(monkeypatch):
    introspection = FakeIntrospection()
    monkeypatch.setattr(settings, "KEYCLOAK_ISSUER", KEYCLOAK_ISSUER)
    monkeypatch.setattr(settings, "KEYCLOAK_CLIENT_SECRET", KEYCLOAK_CLIENT_SECRET)
    monkeypatch.setattr(keycloak, "get_jwks_client", StaticJWKSClient)
    monkeypatch.setattr(keycloak, "_unavailable_until", 0.0)
    # A contended asyncio lock binds to the running loop, and each test runs its own
    monkeypatch.setattr(keycloak, "_fetch_lock", asyncio.Lock())
    monkeypatch.setattr(
        keycloak, "_http_client", httpx.AsyncClient(transport=httpx.MockTransport(introspection.handler))
    )
    return introspection


def make_keycloak_token(
    roles: Iterable[str] = ("viewer",),
    organization_id: Union[int, str, None] = 1,
    sub: Union[str, None] = "8f14e45f-ceea-467a-9575-2b5a1e3e1a11",
    expires_in: int = 300,
    signing_key: Union[rsa.RSAPrivateKey, None] = None,
    headers: Union[Dict[str, Any], None] = None,
    **claims: object,
) -> str:
    """Access token shaped like the envdev realm's. Pass a claim as None to leave it out."""
    now = int(time.time())
    payload = {
        "iss": KEYCLOAK_ISSUER,
        "aud": [settings.KEYCLOAK_CLIENT_ID, "account"],
        "sub": sub,
        "iat": now,
        "exp": now + expires_in,
        "azp": "new-pyro-platform",
        "roles": list(roles),
        "organization_id": organization_id,
        **claims,
    }
    return jwt.encode(
        {k: v for k, v in payload.items() if v is not None},
        signing_key or KEYCLOAK_PRIVATE_KEY,
        algorithm="RS256",
        headers={"kid": KEYCLOAK_KID, **(headers or {})},
    )


def get_keycloak_token(roles: Iterable[str], organization_id: int, **kwargs: object) -> Dict[str, str]:
    return {"Authorization": f"Bearer {make_keycloak_token(roles, organization_id, **kwargs)}"}


def pytest_configure():
    # api.security patching
    pytest.get_token = get_token
    pytest.get_keycloak_token = get_keycloak_token
    pytest.make_keycloak_token = make_keycloak_token
    pytest.keycloak_issuer = KEYCLOAK_ISSUER
    pytest.keycloak_private_key = KEYCLOAK_PRIVATE_KEY
    pytest.keycloak_jwks = KEYCLOAK_JWKS
    pytest.StaticJWKSClient = StaticJWKSClient
    pytest.drain_validation_queue = drain_validation_queue
    # Table
    pytest.organization_table = [
        {k: datetime.strftime(v, dt_format) if isinstance(v, datetime) else v for k, v in entry.items()}
        for entry in ORGANIZATION_TABLE
    ]
    pytest.user_table = [
        {k: datetime.strftime(v, dt_format) if isinstance(v, datetime) else v for k, v in entry.items()}
        for entry in USER_TABLE
    ]
    pytest.camera_table = [
        {k: datetime.strftime(v, dt_format) if isinstance(v, datetime) else v for k, v in entry.items()}
        for entry in CAM_TABLE
    ]
    pytest.pose_table = [
        {k: datetime.strftime(v, dt_format) if isinstance(v, datetime) else v for k, v in entry.items()}
        for entry in POSE_TABLE
    ]
    pytest.occlusion_mask_table = [
        {k: datetime.strftime(v, dt_format) if isinstance(v, datetime) else v for k, v in entry.items()}
        for entry in OCCLUSION_MASK_TABLE
    ]
    pytest.detection_table = [
        {k: datetime.strftime(v, dt_format) if isinstance(v, datetime) else v for k, v in entry.items()}
        for entry in DET_TABLE
    ]
    pytest.sequence_table = [
        {k: datetime.strftime(v, dt_format) if isinstance(v, datetime) else v for k, v in entry.items()}
        for entry in SEQ_TABLE
    ]
    pytest.alert_table = [
        {k: datetime.strftime(v, dt_format) if isinstance(v, datetime) else v for k, v in entry.items()}
        for entry in ALERT_TABLE
    ]
    pytest.share_table = [
        {k: datetime.strftime(v, dt_format) if isinstance(v, datetime) else v for k, v in entry.items()}
        for entry in SHARE_TABLE
    ]
    pytest.share_tokens = SHARE_TOKENS
    pytest.webhook_table = [
        {k: datetime.strftime(v, dt_format) if isinstance(v, datetime) else v for k, v in entry.items()}
        for entry in WEBHOOK_TABLE
    ]


@pytest.fixture
def select_queries():
    """Record SQL and result sizes without changing how the queries execute."""
    queries = []

    def capture(_conn, cursor, statement, _params, _context, _many):
        if statement.startswith("SELECT"):
            queries.append((statement, cursor.rowcount))

    event.listen(engine.sync_engine, "after_cursor_execute", capture)
    yield queries
    event.remove(engine.sync_engine, "after_cursor_execute", capture)
