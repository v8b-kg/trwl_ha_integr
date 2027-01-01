"""Config Flow für Träwelling."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    SOURCE_RECONFIGURE,
    ConfigEntry,
    ConfigFlowResult,
    OptionsFlow,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_TOKEN
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.config_entry_oauth2_flow import AbstractOAuth2FlowHandler
from homeassistant.loader import async_get_integration

from .api import (
    TraewellingApi,
    TraewellingAuthError,
    TraewellingError,
    static_token,
)
from .const import (
    CONF_ACTIVE_INTERVAL,
    CONF_STATS_FROM,
    CONF_STATS_INTERVAL,
    DEFAULT_ACTIVE_INTERVAL,
    DEFAULT_STATS_FROM,
    DEFAULT_STATS_INTERVAL,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)


class TraewellingConfigFlow(AbstractOAuth2FlowHandler, domain=DOMAIN):
    """Einrichtung über die UI: Anmeldung bei Träwelling per OAuth 2.0."""

    DOMAIN = DOMAIN
    VERSION = 1

    @property
    def logger(self) -> logging.Logger:
        return _LOGGER

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Anmeldung abgelaufen – oder der alte Access Token gilt nicht mehr."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is None:
            return self.async_show_form(
                step_id="reauth_confirm",
                description_placeholders={"title": self._get_reauth_entry().title},
            )
        return await self.async_step_pick_implementation()

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Konto neu verbinden, z. B. um von einem Access Token umzustellen."""
        return await self.async_step_pick_implementation()

    async def async_oauth_create_entry(self, data: dict[str, Any]) -> ConfigFlowResult:
        """Nach der Anmeldung: Konto ermitteln, Eintrag anlegen oder umstellen."""
        version = (await async_get_integration(self.hass, DOMAIN)).version
        api = TraewellingApi(
            async_get_clientsession(self.hass),
            static_token(data[CONF_TOKEN]["access_token"]),
            version=str(version or "0"),
        )
        try:
            user = await api.async_get_self()
        except TraewellingAuthError:
            return self.async_abort(reason="invalid_auth")
        except TraewellingError as err:
            _LOGGER.debug("Profil nicht abrufbar: %s", err)
            return self.async_abort(reason="cannot_connect")

        # Ältere Einträge können statt der UUID die numerische ID tragen.
        ids = [str(user[key]) for key in ("uuid", "id") if user.get(key)]
        if not ids:
            return self.async_abort(reason="cannot_connect")

        if self.source == SOURCE_REAUTH:
            entry = self._get_reauth_entry()
        elif self.source == SOURCE_RECONFIGURE:
            entry = self._get_reconfigure_entry()
        else:
            # Konto schon eingerichtet → dessen Anmeldung erneuern. Hier landet man
            # auch beim Umstellen: Legt man die Anmeldedaten erst während „Neu
            # konfigurieren“ an, startet Home Assistant danach eine neue Einrichtung.
            entry = next(
                (e for e in self._async_current_entries() if e.unique_id in ids), None
            )

        if entry is None:
            await self.async_set_unique_id(ids[0])
            self._abort_if_unique_id_configured()
            return self.async_create_entry(
                title=f"Träwelling ({user.get('username') or 'Träwelling'})", data=data
            )

        if entry.unique_id not in ids:
            return self.async_abort(
                reason="wrong_account",
                description_placeholders={"title": entry.title},
            )
        # Gleicher Eintrag → Entitäten, Verlauf und Optionen bleiben erhalten.
        return self.async_update_reload_and_abort(
            entry, unique_id=ids[0], data=data, reason="reauth_successful"
        )

    @staticmethod
    @callback
    def async_get_options_flow(entry: ConfigEntry) -> OptionsFlow:
        return TraewellingOptionsFlow()


class TraewellingOptionsFlow(OptionsFlowWithReload):
    """Abfrageintervalle und Statistik-Zeitraum anpassen."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        current = {**self.config_entry.data, **self.config_entry.options}
        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_ACTIVE_INTERVAL,
                    default=current.get(CONF_ACTIVE_INTERVAL, DEFAULT_ACTIVE_INTERVAL),
                ): vol.All(int, vol.Range(min=30, max=3600)),
                vol.Optional(
                    CONF_STATS_INTERVAL,
                    default=current.get(CONF_STATS_INTERVAL, DEFAULT_STATS_INTERVAL),
                ): vol.All(int, vol.Range(min=5, max=1440)),
                vol.Optional(
                    CONF_STATS_FROM,
                    default=current.get(CONF_STATS_FROM, DEFAULT_STATS_FROM),
                ): str,
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
