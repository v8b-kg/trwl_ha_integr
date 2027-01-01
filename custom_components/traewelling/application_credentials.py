"""OAuth-2.0-Anwendung (Client-ID/Secret), die der Nutzer bei Träwelling anlegt."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from homeassistant.components.application_credentials import ClientCredential
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.config_entry_oauth2_flow import (
    LocalOAuth2ImplementationWithPkce,
    async_get_redirect_uri,
)
from homeassistant.loader import async_get_integration

from .api import TIMEOUT, build_user_agent
from .const import APPLICATIONS_URL, AUTHORIZE_URL, DOMAIN, SCOPES, TOKEN_URL

_LOGGER = logging.getLogger(__name__)


class TraewellingOAuth2Implementation(LocalOAuth2ImplementationWithPkce):
    """Authorization Code mit PKCE und den Scopes der Integration."""

    def __init__(
        self,
        hass: HomeAssistant,
        auth_domain: str,
        credential: ClientCredential,
        user_agent: str,
    ) -> None:
        super().__init__(
            hass,
            auth_domain,
            credential.client_id,
            AUTHORIZE_URL,
            TOKEN_URL,
            credential.client_secret,
        )
        self._name = credential.name
        self._user_agent = user_agent

    @property
    def name(self) -> str:
        """Name der Anwendung (Auswahl bei mehreren Anmeldedaten)."""
        return self._name or self.client_id

    @property
    def extra_authorize_data(self) -> dict[str, Any]:
        """Scopes zusätzlich zur PKCE-Challenge."""
        return {**super().extra_authorize_data, "scope": " ".join(SCOPES)}

    async def _token_request(self, data: dict[str, Any]) -> dict[str, Any]:
        """Wie in Home Assistant, aber mit eigenem User-Agent.

        Träwelling weist Anfragen ohne identifizierbaren User-Agent mit 403 ab.
        """
        data = {**data, "client_id": self.client_id}
        if self.client_secret:
            data["client_secret"] = self.client_secret
        headers = {"Accept": "application/json", "User-Agent": self._user_agent}
        async with (
            asyncio.timeout(TIMEOUT),
            async_get_clientsession(self.hass).post(
                self.token_url, data=data, headers=headers
            ) as resp,
        ):
            if resp.status >= 400:
                _LOGGER.debug(
                    "Token-Anfrage abgelehnt (%s): %s",
                    resp.status,
                    (await resp.text())[:200],
                )
            resp.raise_for_status()
            return await resp.json()


async def async_get_auth_implementation(
    hass: HomeAssistant, auth_domain: str, credential: ClientCredential
) -> TraewellingOAuth2Implementation:
    """Von Home Assistant für alle hinterlegten Anmeldedaten aufgerufen."""
    version = (await async_get_integration(hass, DOMAIN)).version
    return TraewellingOAuth2Implementation(
        hass, auth_domain, credential, build_user_agent(version)
    )


async def async_get_description_placeholders(hass: HomeAssistant) -> dict[str, str]:
    """Angaben für den Dialog „Anmeldedaten hinzufügen“."""
    try:
        redirect_url = async_get_redirect_uri(hass)
    except RuntimeError:  # ohne „My Home Assistant“ und außerhalb einer Anfrage
        redirect_url = "https://<home-assistant>/auth/external/callback"
    return {"applications_url": APPLICATIONS_URL, "redirect_url": redirect_url}
