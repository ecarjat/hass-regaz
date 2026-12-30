"""Tests for integration-level REGAZ API client behavior."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

pytest.importorskip("homeassistant")

from custom_components.regaz_energy.api import (
    RegazApiClient,
    RegazAuthError,
    RegazInvalidCodeError,
    RegazRequestError,
)


class FakeResponse:
    def __init__(self, status: int, payload=None):
        self.status = status
        self._payload = payload

    async def json(self, content_type=None):
        if isinstance(self._payload, dict):
            return self._payload
        raise ValueError("Not JSON")

    async def text(self):
        return "" if self._payload is None else str(self._payload)


class FakeContextManager:
    def __init__(self, response: FakeResponse):
        self._response = response

    async def __aenter__(self):
        return self._response

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakeSession:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def _next(self):
        assert self.responses
        return FakeContextManager(self.responses.pop(0))

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs.get("json")))
        return self._next()

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs.get("json")))
        return self._next()


@pytest.mark.asyncio
async def test_authentication_success_then_get_me() -> None:
    session = FakeSession(
        [FakeResponse(204), FakeResponse(200, {"uuid": "acc", "homes": []})]
    )
    client = RegazApiClient(session)

    assert await client.async_start_login("user@example.com", "secret") is None
    payload = await client.async_get_me(extra=True)

    assert payload["uuid"] == "acc"


@pytest.mark.asyncio
async def test_authentication_failure_raises_auth_error() -> None:
    session = FakeSession([FakeResponse(401, {"message": "Identifiants invalides."})])
    client = RegazApiClient(session)

    with pytest.raises(RegazAuthError):
        await client.async_start_login("user@example.com", "bad")


@pytest.mark.asyncio
async def test_mfa_login_survives_an_incorrect_code() -> None:
    session = FakeSession(
        [
            FakeResponse(200, {"mfa": True, "challenge": "pending", "resendDelay": 60}),
            FakeResponse(400),
            FakeResponse(204),
            FakeResponse(200, {"uuid": "acc"}),
        ]
    )
    client = RegazApiClient(session)

    challenge = await client.async_start_login("user@example.com", "secret")
    assert challenge == "pending"
    with pytest.raises(RegazInvalidCodeError):
        await client.async_verify_code(challenge, "000000")
    await client.async_verify_code(challenge, "012345")
    assert await client.async_get_me() == {"uuid": "acc"}
    assert [method for method, _, _ in session.calls] == ["POST", "POST", "POST", "GET"]
    assert session.calls[2][1].endswith("/api/authentication/mfa/verify")
    assert session.calls[2][2] == {"challenge": "pending", "code": "012345"}


@pytest.mark.asyncio
async def test_get_me_server_error_maps_request_error() -> None:
    session = FakeSession([FakeResponse(500, {"message": "Internal Server Error"})])
    client = RegazApiClient(session)

    with pytest.raises(RegazRequestError):
        await client.async_get_me(extra=True)


@pytest.mark.asyncio
async def test_snapshot_preserves_meter_when_statistics_endpoint_fails() -> None:
    client = RegazApiClient(FakeSession([]))
    client.async_get_me = AsyncMock(return_value={"homes": [{"uuid": "home"}]})
    client.async_get_pce = AsyncMock(return_value={})
    client.async_get_meter_info = AsyncMock(return_value={"valeurPrecise": 123})
    client.async_get_indicators = AsyncMock(side_effect=TimeoutError())
    client.async_get_statistics = AsyncMock(side_effect=TimeoutError())
    snapshot = await client.async_get_home_snapshot()
    assert snapshot["meter_info"]["valeurPrecise"] == 123
    assert snapshot["statistics_all"] is None
    assert set(snapshot["failed_sections"]) == {
        "indicators",
        "statistics_all",
        "statistics_day",
    }


@pytest.mark.asyncio
async def test_snapshot_rejects_absent_home_uuid() -> None:
    client = RegazApiClient(FakeSession([]))
    client.async_get_me = AsyncMock(return_value={"homes": [{}]})
    with pytest.raises(RegazRequestError):
        await client.async_get_home_snapshot()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_expired_session_never_sends_a_background_code(status) -> None:
    session = FakeSession([FakeResponse(status)])
    client = RegazApiClient(session)

    with pytest.raises(RegazAuthError):
        await client.async_get_home_snapshot()

    assert [method for method, _, _ in session.calls] == ["GET"]
