"""Config flow for the REGAZ Energy integration."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
import logging
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant import config_entries
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigEntry,
    ConfigFlow,
    OptionsFlow,
)
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import (
    RegazApiClient,
    RegazApiError,
    RegazAuthError,
    RegazInvalidCodeError,
    RegazRateLimitError,
    RegazRequestError,
)
from .const import (
    CONF_UPDATE_INTERVAL_HOURS,
    DATA_SESSION_COOKIES,
    DEFAULT_BASE_URL,
    DEFAULT_UPDATE_INTERVAL_HOURS,
    DOMAIN,
)

_CONF_CODE = "code"
_CONF_RESTART_LOGIN = "restart_login"
_SECRET_INPUT = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
_LOGGER = logging.getLogger(__name__)


class RegazEnergyConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for REGAZ Energy."""

    VERSION = 1
    _challenge: str | None = None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle user initiated flow."""
        return await self._async_step_credentials(user_input)

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> FlowResult:
        """Start reauthentication for an existing entry."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Gather credentials for an existing entry."""
        return await self._async_step_credentials(user_input)

    @contextmanager
    def _login_api(self) -> Iterator[RegazApiClient]:
        """Use the flow's cookies with Home Assistant's shared connector."""
        session = async_create_clientsession(
            self.hass, auto_cleanup=False, cookie_jar=self._cookie_jar
        )
        try:
            yield RegazApiClient(session, base_url=self._base_url)
        finally:
            session.detach()

    async def _async_step_credentials(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Start sign-in when the user submits credentials."""
        errors: dict[str, str] = {}
        reauth_entry = (
            self._get_reauth_entry() if self.source == SOURCE_REAUTH else None
        )

        if user_input is not None:
            self._username = user_input[CONF_USERNAME]
            self._base_url = (
                reauth_entry.data.get("base_url", DEFAULT_BASE_URL)
                if reauth_entry is not None
                else DEFAULT_BASE_URL
            )
            self._cookie_jar = aiohttp.CookieJar()
            try:
                with self._login_api() as api:
                    self._challenge = await api.async_start_login(
                        self._username, user_input[CONF_PASSWORD]
                    )
                    if self._challenge is not None:
                        return await self.async_step_email_code()
                    me = await api.async_get_me()
            except RegazAuthError:
                errors["base"] = "invalid_auth"
            except RegazRateLimitError:
                errors["base"] = "rate_limited"
            except RegazRequestError as err:
                _LOGGER.warning("REGAZ sign-in failed with HTTP status %s", err.status)
                errors["base"] = "cannot_connect"
            except (RegazApiError, aiohttp.ClientError, TimeoutError) as err:
                _LOGGER.warning("REGAZ sign-in failed (%s)", type(err).__name__)
                errors["base"] = "cannot_connect"
            else:
                return await self._async_finish_login(me)

        schema = vol.Schema(
            {
                vol.Required(CONF_USERNAME): str,
                vol.Required(CONF_PASSWORD): _SECRET_INPUT,
            }
        )
        if reauth_entry is not None:
            schema = self.add_suggested_values_to_schema(
                schema, {CONF_USERNAME: reauth_entry.data.get(CONF_USERNAME, "")}
            )

        return self.async_show_form(
            step_id="reauth_confirm" if reauth_entry is not None else "user",
            data_schema=schema,
            errors=errors,
        )

    async def async_step_email_code(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Verify the code in the cookie jar that started the challenge."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get(_CONF_RESTART_LOGIN):
                self._challenge = None
                self._cookie_jar.clear()
                return await self._async_step_credentials()

            code = user_input.get(_CONF_CODE, "").strip()
            if self._challenge is not None and not code:
                errors[_CONF_CODE] = "invalid_code"
            else:
                try:
                    with self._login_api() as api:
                        if self._challenge is not None:
                            await api.async_verify_code(self._challenge, code)
                            self._challenge = None
                        me = await api.async_get_me()
                except RegazInvalidCodeError:
                    errors[_CONF_CODE] = "invalid_code"
                except RegazAuthError:
                    errors["base"] = "session_expired"
                except RegazRequestError as err:
                    _LOGGER.warning(
                        "REGAZ verification failed with HTTP status %s", err.status
                    )
                    errors["base"] = "cannot_connect"
                except (RegazApiError, aiohttp.ClientError, TimeoutError) as err:
                    _LOGGER.warning(
                        "REGAZ verification failed (%s)", type(err).__name__
                    )
                    errors["base"] = "cannot_connect"
                else:
                    return await self._async_finish_login(me)

        return self.async_show_form(
            step_id="email_code",
            data_schema=vol.Schema(
                {
                    vol.Optional(_CONF_CODE): _SECRET_INPUT,
                    vol.Optional(_CONF_RESTART_LOGIN, default=False): bool,
                }
            ),
            errors=errors,
        )

    async def _async_finish_login(self, me: dict[str, Any]) -> FlowResult:
        """Hand off the verified cookies after checking the account identity."""
        account_uuid = me["uuid"]
        await self.async_set_unique_id(account_uuid)
        data = {CONF_USERNAME: self._username}
        reauth_entry = (
            self._get_reauth_entry() if self.source == SOURCE_REAUTH else None
        )
        if reauth_entry is None:
            self._abort_if_unique_id_configured()
        else:
            self._abort_if_unique_id_mismatch(reason="wrong_account")
            data = reauth_entry.data | data
            data.pop(CONF_PASSWORD, None)

        cookie_jars = self.hass.data.setdefault(DATA_SESSION_COOKIES, {})
        cookie_jars[account_uuid] = self._cookie_jar
        if reauth_entry is not None:
            return self.async_update_reload_and_abort(reauth_entry, data=data)
        return self.async_create_entry(
            title=me.get("email") or self._username,
            data=data,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> config_entries.OptionsFlow:
        """Create options flow."""
        return RegazEnergyOptionsFlow()


class RegazEnergyOptionsFlow(OptionsFlow):
    """Options flow for REGAZ settings."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Manage options."""
        if user_input is not None:
            return self.async_create_entry(data=user_input)

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_UPDATE_INTERVAL_HOURS,
                    default=DEFAULT_UPDATE_INTERVAL_HOURS,
                ): vol.All(vol.Coerce(int), vol.Range(min=1, max=168)),
            }
        )
        schema = self.add_suggested_values_to_schema(schema, self.config_entry.options)

        return self.async_show_form(step_id="init", data_schema=schema)
