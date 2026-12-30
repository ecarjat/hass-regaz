"""REGAZ API client for Home Assistant integration runtime."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import math
from typing import Any

import aiohttp
from homeassistant.util import dt as dt_util

from .const import DEFAULT_BASE_URL

_LOGGER = logging.getLogger(__name__)

_PROFILE_PATH = "api/authentication/me"
_AUTH_HEADERS = {"X-Requested-With": "XMLHttpRequest"}


class RegazApiError(Exception):
    """Base REGAZ API error."""


class RegazAuthError(RegazApiError):
    """Authentication failed or session expired."""


class RegazInvalidCodeError(RegazAuthError):
    """The email code or its challenge was rejected."""


class RegazRateLimitError(RegazApiError):
    """REGAZ has temporarily limited sign-in attempts."""


class RegazForbiddenError(RegazApiError):
    """Request forbidden."""


class RegazDayValidationError(RegazApiError):
    """Day-level endpoint contract validation failed."""


@dataclass(slots=True)
class RegazRequestError(RegazApiError):
    """HTTP request failed."""

    status: int
    message: str
    url: str

    def __str__(self) -> str:
        return f"Regaz API error {self.status} for {self.url}: {self.message}"


class RegazApiClient:
    """Cookie-session client for monespace.regaz.fr."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout_seconds: int = 20,
    ) -> None:
        self._session = session
        self._base_url = base_url.rstrip("/")
        self._timeout = aiohttp.ClientTimeout(total=timeout_seconds)

    def _url(self, path: str) -> str:
        return f"{self._base_url}/{path.lstrip('/')}"

    async def _decode_payload(self, response: aiohttp.ClientResponse) -> Any:
        try:
            return await response.json(content_type=None)
        except Exception:
            return await response.text()

    async def async_start_login(self, username: str, password: str) -> str | None:
        """Submit credentials and return an email challenge if required."""
        url = self._url("api/authentication/login_check")
        async with self._session.post(
            url,
            json={"username": username, "password": password},
            headers=_AUTH_HEADERS,
            allow_redirects=False,
            timeout=self._timeout,
        ) as response:
            if response.status == 204:
                return None
            if response.status == 200:
                payload = await self._decode_payload(response)
                if isinstance(payload, dict) and payload.get("mfa") is True:
                    challenge = payload.get("challenge")
                    if isinstance(challenge, str) and challenge:
                        return challenge
            if response.status == 401:
                raise RegazAuthError("Invalid REGAZ credentials")
            if response.status == 429:
                raise RegazRateLimitError("REGAZ temporarily limited sign-in attempts")
            raise RegazRequestError(response.status, "REGAZ sign-in failed", url)

    async def async_verify_code(self, challenge: str, code: str) -> None:
        """Complete email verification and receive the authenticated cookies."""
        url = self._url("api/authentication/mfa/verify")
        async with self._session.post(
            url,
            json={"challenge": challenge, "code": code},
            headers=_AUTH_HEADERS,
            allow_redirects=False,
            timeout=self._timeout,
        ) as response:
            if response.status == 204:
                return
            if response.status in (400, 401, 403, 422):
                raise RegazInvalidCodeError("REGAZ rejected the email code")
            raise RegazRequestError(
                response.status, "REGAZ email verification failed", url
            )

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> Any:
        url = self._url(path)
        async with self._session.request(
            method,
            url,
            params=params,
            timeout=self._timeout,
        ) as response:
            if response.status == 401 or (
                path == _PROFILE_PATH and response.status == 403
            ):
                raise RegazAuthError("REGAZ session is no longer valid")
            if response.status == 403:
                raise RegazForbiddenError("REGAZ denied access to this resource")

            if response.status >= 400:
                payload = await self._decode_payload(response)
                message = (
                    payload.get("message", "Request failed")
                    if isinstance(payload, dict)
                    else str(payload)
                )
                raise RegazRequestError(response.status, message, url)

            if response.status == 204:
                return None
            return await self._decode_payload(response)

    async def async_get_me(self, *, extra: bool = True) -> dict[str, Any]:
        payload = await self._request_json(
            "GET",
            _PROFILE_PATH,
            params={"extra": str(extra).lower()},
        )
        if (
            not isinstance(payload, dict)
            or not isinstance(payload.get("uuid"), str)
            or not payload["uuid"]
        ):
            raise RegazRequestError(
                200, "Invalid REGAZ account response", self._url(_PROFILE_PATH)
            )
        return payload

    async def async_get_pce(self, home_uuid: str) -> dict[str, Any]:
        payload = await self._request_json(
            "GET",
            f"api/home/{home_uuid}/home-consumption-point/pce",
        )
        return payload if isinstance(payload, dict) else {}

    async def async_get_meter_info(self, home_uuid: str) -> dict[str, Any]:
        payload = await self._request_json(
            "GET",
            f"api/home/{home_uuid}/home-consumption-point/meter/info",
        )
        return payload if isinstance(payload, dict) else {}

    async def async_get_indicators(self, home_uuid: str) -> dict[str, Any]:
        payload = await self._request_json(
            "GET",
            f"api/home/{home_uuid}/home-consumption-point/consumption/indicators",
        )
        return payload if isinstance(payload, dict) else {}

    async def async_get_statistics(
        self,
        home_uuid: str,
        level: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if level == "day":
            year = (params or {}).get("year")
            month = (params or {}).get("month")
            if year is None or month is None:
                raise RegazDayValidationError(
                    "The day statistics endpoint requires both 'year' and 'month' query params"
                )

        payload = await self._request_json(
            "GET",
            f"api/home/{home_uuid}/home-consumption-point/consumption/statistics/level/{level}",
            params=params,
        )
        return payload if isinstance(payload, dict) else {}

    async def async_resolve_current_home_uuid(self) -> str:
        me = await self.async_get_me(extra=True)
        homes = me.get("homes") or []
        if not homes:
            raise RegazRequestError(
                404, "No homes found on account", self._url("api/authentication/me")
            )

        home_uuid = homes[0].get("uuid")
        if not home_uuid:
            raise RegazRequestError(
                500,
                "Missing home uuid in /api/authentication/me response",
                self._url("api/authentication/me"),
            )
        return str(home_uuid)

    async def async_get_home_snapshot(
        self, *, home_uuid: str | None = None
    ) -> dict[str, Any]:
        """Fetch consolidated payload used by Home Assistant coordinator."""
        me = await self.async_get_me(extra=True)
        homes = me.get("homes") or []

        if home_uuid is None:
            if not homes:
                raise RegazRequestError(
                    404, "No homes found on account", self._url("api/authentication/me")
                )
            if not homes[0].get("uuid"):
                raise RegazRequestError(
                    500, "Missing home UUID", self._url("api/authentication/me")
                )
            home_uuid = str(homes[0]["uuid"])

        home = next(
            (item for item in homes if str(item.get("uuid")) == home_uuid), None
        )

        now = dt_util.now()
        results = await asyncio.gather(
            self.async_get_pce(home_uuid),
            self.async_get_meter_info(home_uuid),
            self.async_get_indicators(home_uuid),
            self.async_get_statistics(home_uuid, "all"),
            self.async_get_statistics(
                home_uuid, "day", params={"year": now.year, "month": now.month}
            ),
            return_exceptions=True,
        )
        sections = dict(
            zip(
                ("pce", "meter_info", "indicators", "statistics_all", "statistics_day"),
                results,
            )
        )
        meter = sections["meter_info"]
        if not isinstance(meter, BaseException):
            try:
                value = float(meter["valeurPrecise"])
                if not math.isfinite(value) or value < 0:
                    raise ValueError
            except (KeyError, TypeError, ValueError, OverflowError):
                sections["meter_info"] = RegazApiError(
                    "Meter data is missing or invalid"
                )
        stats = sections["statistics_all"]
        if not isinstance(stats, BaseException) and (
            not isinstance(stats, dict)
            or not isinstance(stats.get("data"), dict)
            or not all(
                isinstance(stats["data"].get(key), list) for key in ("month", "year")
            )
        ):
            sections["statistics_all"] = RegazApiError(
                "Consumption statistics are missing"
            )
        daily = sections["statistics_day"]
        if not isinstance(daily, BaseException) and (
            not isinstance(daily, dict) or not isinstance(daily.get("data"), list)
        ):
            sections["statistics_day"] = RegazApiError("Daily statistics are missing")
        failures = [
            key for key, value in sections.items() if isinstance(value, BaseException)
        ]
        if all(key in failures for key in ("meter_info", "statistics_all")):
            # Preserve auth errors when neither useful data source is accessible.
            for value in sections.values():
                if isinstance(value, RegazAuthError):
                    raise value
            failure = sections["meter_info"]
            assert isinstance(failure, BaseException)
            raise failure
        for key in failures:
            _LOGGER.debug(
                "REGAZ %s endpoint failed (%s)", key, type(sections[key]).__name__
            )
            sections[key] = None

        return {
            "account": me,
            "home": home,
            "home_uuid": home_uuid,
            **sections,
            "failed_sections": failures,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
        }
