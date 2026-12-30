"""Config flow tests for REGAZ integration."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from aiohttp.resolver import ThreadedResolver
import pytest

pytest.importorskip("homeassistant")
pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_USER, OptionsFlow
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.regaz_energy.const import (
    CONF_UPDATE_INTERVAL_HOURS,
    DATA_SESSION_COOKIES,
    DEFAULT_BASE_URL,
    DOMAIN,
)

_LOGIN_URL = f"{DEFAULT_BASE_URL}/api/authentication/login_check"
_VERIFY_URL = f"{DEFAULT_BASE_URL}/api/authentication/mfa/verify"
_PROFILE_URL = f"{DEFAULT_BASE_URL}/api/authentication/me"
_CREDENTIALS = {CONF_USERNAME: "user@example.com", CONF_PASSWORD: "secret"}


@pytest.fixture(autouse=True)
def use_threaded_resolver(monkeypatch):
    """Keep the HTTP mock's unused resolver from starting a DNS worker."""
    monkeypatch.setattr("aiohttp.connector.DefaultResolver", ThreadedResolver)


@pytest.mark.asyncio
@pytest.mark.parametrize("requires_mfa", [False, True])
async def test_user_flow_success(
    recorder_mock, hass, enable_custom_integrations, aioclient_mock, requires_mfa
) -> None:
    if requires_mfa:
        aioclient_mock.post(_LOGIN_URL, json={"mfa": True, "challenge": "pending"})
        aioclient_mock.post(_VERIFY_URL, status=204)
    else:
        aioclient_mock.post(_LOGIN_URL, status=204)
    aioclient_mock.get(_PROFILE_URL, params={"extra": "true"}, json={"uuid": "acc-123"})

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] == FlowResultType.FORM

    with (
        patch(
            "custom_components.regaz_energy.async_setup_entry",
            AsyncMock(return_value=True),
        ),
        patch(
            "custom_components.regaz_energy.config_flow.async_create_clientsession",
            wraps=async_create_clientsession,
        ) as create_session,
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _CREDENTIALS
        )
        if requires_mfa:
            assert result["type"] == FlowResultType.FORM
            assert result["step_id"] == "email_code"
            assert aioclient_mock.call_count == 1
            assert DATA_SESSION_COOKIES not in hass.data
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {"code": "012345"}
            )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["title"] == "user@example.com"
    assert result["data"] == {CONF_USERNAME: "user@example.com"}
    verified_cookies = hass.data[DATA_SESSION_COOKIES]["acc-123"]
    assert create_session.call_count == (2 if requires_mfa else 1)
    assert all(
        call.kwargs["cookie_jar"] is verified_cookies
        for call in create_session.call_args_list
    )
    assert aioclient_mock.call_count == (3 if requires_mfa else 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("account_uuid", ["acc-123", "wrong-acc"])
async def test_reauth_checks_the_account_before_replacing_the_session(
    recorder_mock, hass, enable_custom_integrations, aioclient_mock, account_uuid
) -> None:
    aioclient_mock.post(_LOGIN_URL, json={"mfa": True, "challenge": "pending"})
    aioclient_mock.post(_VERIFY_URL, status=204)
    aioclient_mock.get(
        _PROFILE_URL, params={"extra": "true"}, json={"uuid": account_uuid}
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="acc-123",
        data={CONF_USERNAME: "user@example.com", CONF_PASSWORD: "old_secret"},
        options={CONF_UPDATE_INTERVAL_HOURS: 12},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_REAUTH, "entry_id": entry.entry_id},
        data=entry.data,
    )
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], _CREDENTIALS
    )
    assert result["step_id"] == "email_code"

    with patch.object(hass.config_entries, "async_reload", AsyncMock()) as reload_entry:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"code": "012345"}
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT
    assert entry.options[CONF_UPDATE_INTERVAL_HOURS] == 12
    if account_uuid == "acc-123":
        assert result["reason"] == "reauth_successful"
        assert entry.data == {CONF_USERNAME: "user@example.com"}
        assert "acc-123" in hass.data[DATA_SESSION_COOKIES]
        reload_entry.assert_awaited_once_with(entry.entry_id)
    else:
        assert result["reason"] == "wrong_account"
        assert entry.data[CONF_PASSWORD] == "old_secret"
        assert DATA_SESSION_COOKIES not in hass.data
        reload_entry.assert_not_awaited()


@pytest.mark.asyncio
async def test_rejected_email_code_leaves_the_flow_open(
    recorder_mock, hass, enable_custom_integrations, aioclient_mock
) -> None:
    aioclient_mock.post(_LOGIN_URL, json={"mfa": True, "challenge": "pending"})
    aioclient_mock.post(_VERIFY_URL, status=400)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], _CREDENTIALS
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"code": "012345"}
    )
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "email_code"
    assert result["errors"] == {"code": "invalid_code"}
    assert aioclient_mock.call_count == 2

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"restart_login": True}
    )
    assert result["step_id"] == "user"
    assert aioclient_mock.call_count == 2


@pytest.mark.asyncio
async def test_rate_limit_has_actionable_error(
    recorder_mock, hass, enable_custom_integrations, aioclient_mock
) -> None:
    aioclient_mock.post(_LOGIN_URL, status=429)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], _CREDENTIALS
    )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "rate_limited"}


@pytest.mark.asyncio
async def test_login_timeout_is_a_connection_error(
    recorder_mock, hass, enable_custom_integrations, aioclient_mock
) -> None:
    aioclient_mock.post(_LOGIN_URL, exc=TimeoutError())
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], _CREDENTIALS
    )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}


@pytest.mark.asyncio
async def test_options_flow_updates_interval(
    recorder_mock, hass, enable_custom_integrations
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_USERNAME: "user@example.com", CONF_PASSWORD: "secret"},
        options={CONF_UPDATE_INTERVAL_HOURS: 12},
    )
    entry.add_to_hass(hass)

    # Newer Home Assistant versions expose config_entry as a read-only property.
    with patch.object(
        OptionsFlow, "config_entry", property(OptionsFlow.config_entry.fget)
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["type"] == FlowResultType.FORM
        marker = next(iter(result["data_schema"].schema))
        assert marker.description["suggested_value"] == 12

        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_UPDATE_INTERVAL_HOURS: 6}
        )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_UPDATE_INTERVAL_HOURS] == 6
