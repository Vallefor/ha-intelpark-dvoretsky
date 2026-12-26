"""Config flow for Дворецкий (Интеллект-Парк) integration."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import (
    IntelparkApiClient,
    IntelparkAuthError,
    IntelparkConnectionError,
    IntelparkError,
    normalize_phone,
)
from .const import (
    CONF_CODE,
    CONF_ENABLE_HLS,
    CONF_ENABLE_SYNTHETIC_STREAM,
    CONF_HASH,
    CONF_PHID,
    CONF_PHONE,
    CONF_SNAPSHOT_INTERVAL,
    DEFAULT_ENABLE_HLS,
    DEFAULT_ENABLE_SYNTHETIC_STREAM,
    DEFAULT_SNAPSHOT_INTERVAL,
    DOMAIN,
    MAX_SNAPSHOT_INTERVAL,
    MIN_SNAPSHOT_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)


class IntelparkConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Дворецкий (Интеллект-Парк)."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow handler."""
        return IntelparkOptionsFlow()

    def __init__(self) -> None:
        self._phone: str = ""
        self._success_message: str = ""

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 1: Enter phone number (and optionally an existing hash)."""
        errors: dict[str, str] = {}

        if user_input is not None:
            phone = normalize_phone(user_input[CONF_PHONE])
            manual_hash = str(user_input.get(CONF_HASH) or "").strip()

            if len(phone) < 10:
                errors[CONF_PHONE] = "invalid_phone"
            else:
                client = IntelparkApiClient(async_get_clientsession(self.hass))
                if manual_hash:
                    try:
                        await client.async_get_gates(phone, manual_hash, "")
                    except IntelparkAuthError:
                        errors["base"] = "invalid_auth"
                    except IntelparkConnectionError:
                        errors["base"] = "cannot_connect"
                    except IntelparkError:
                        errors["base"] = "unknown"
                    else:
                        await self.async_set_unique_id(phone)
                        self._abort_if_unique_id_configured()
                        return self.async_create_entry(
                            title=f"Дворецкий (+{phone})",
                            data={
                                CONF_PHONE: phone,
                                CONF_HASH: manual_hash,
                                CONF_PHID: "",
                            },
                        )
                else:
                    try:
                        result = await client.async_get_auth_code(phone)
                    except IntelparkAuthError:
                        errors["base"] = "code_send_failed"
                    except IntelparkConnectionError:
                        errors["base"] = "cannot_connect"
                    except IntelparkError:
                        errors["base"] = "unknown"
                    else:
                        self._phone = phone
                        self._success_message = result.get("success_message", "")
                        return await self.async_step_code()

        schema = vol.Schema(
            {
                vol.Required(CONF_PHONE, default=self._phone): str,
                vol.Optional(CONF_HASH, default=""): str,
            }
        )
        return self.async_show_form(
            step_id="user",
            data_schema=schema,
            errors=errors,
        )

    async def async_step_code(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 2: Enter the confirmation code received via SMS/call."""
        errors: dict[str, str] = {}

        if user_input is not None:
            code = str(user_input[CONF_CODE]).strip()
            client = IntelparkApiClient(async_get_clientsession(self.hass))
            try:
                confirmed_phone, auth_hash = await client.async_get_auth_hash(
                    self._phone, code
                )
            except IntelparkAuthError:
                errors["base"] = "invalid_code"
            except IntelparkConnectionError:
                errors["base"] = "cannot_connect"
            except IntelparkError:
                errors["base"] = "unknown"
            else:
                await self.async_set_unique_id(confirmed_phone)
                if self.source == "reauth":
                    reauth_entry = self._get_reauth_entry()
                    return self.async_update_reload_and_abort(
                        reauth_entry,
                        data_updates={
                            CONF_PHONE: confirmed_phone,
                            CONF_HASH: auth_hash,
                            CONF_PHID: "",
                        },
                    )
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=f"Дворецкий (+{confirmed_phone})",
                    data={
                        CONF_PHONE: confirmed_phone,
                        CONF_HASH: auth_hash,
                        CONF_PHID: "",
                    },
                )

        schema = vol.Schema({vol.Required(CONF_CODE): str})
        return self.async_show_form(
            step_id="code",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "phone": f"+{self._phone}",
                "message": self._success_message or "Код отправлен на ваш номер.",
            },
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Handle reauthentication when stored hash expires."""
        self._phone = str(entry_data.get(CONF_PHONE, ""))
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm sending a new code for reauthentication."""
        errors: dict[str, str] = {}

        if user_input is not None:
            client = IntelparkApiClient(async_get_clientsession(self.hass))
            try:
                result = await client.async_get_auth_code(self._phone)
            except IntelparkAuthError:
                errors["base"] = "code_send_failed"
            except IntelparkConnectionError:
                errors["base"] = "cannot_connect"
            except IntelparkError:
                errors["base"] = "unknown"
            else:
                self._success_message = result.get("success_message", "")
                return await self.async_step_code()

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({}),
            errors=errors,
            description_placeholders={"phone": f"+{self._phone}"},
        )


class IntelparkOptionsFlow(OptionsFlow):
    """Handle options for Дворецкий (Интеллект-Парк)."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage camera stream and snapshot refresh options."""
        if user_input is not None:
            return self.async_create_entry(
                title="",
                data={
                    CONF_ENABLE_SYNTHETIC_STREAM: bool(
                        user_input[CONF_ENABLE_SYNTHETIC_STREAM]
                    ),
                    CONF_ENABLE_HLS: bool(user_input[CONF_ENABLE_HLS]),
                    CONF_SNAPSHOT_INTERVAL: float(user_input[CONF_SNAPSHOT_INTERVAL]),
                },
            )

        current_synthetic = bool(
            self.config_entry.options.get(
                CONF_ENABLE_SYNTHETIC_STREAM, DEFAULT_ENABLE_SYNTHETIC_STREAM
            )
        )
        current_enable_hls = bool(
            self.config_entry.options.get(CONF_ENABLE_HLS, DEFAULT_ENABLE_HLS)
        )
        current_interval = float(
            self.config_entry.options.get(
                CONF_SNAPSHOT_INTERVAL, DEFAULT_SNAPSHOT_INTERVAL
            )
        )

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_ENABLE_SYNTHETIC_STREAM, default=current_synthetic
                ): bool,
                vol.Required(CONF_ENABLE_HLS, default=current_enable_hls): bool,
                vol.Required(
                    CONF_SNAPSHOT_INTERVAL, default=current_interval
                ): vol.All(
                    vol.Coerce(float),
                    vol.Range(min=MIN_SNAPSHOT_INTERVAL, max=MAX_SNAPSHOT_INTERVAL),
                ),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
