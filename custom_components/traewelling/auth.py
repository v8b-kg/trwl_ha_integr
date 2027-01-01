"""Zugriffstoken für den API-Client: OAuth 2.0 oder (übergangsweise) fester Token."""

from __future__ import annotations

from aiohttp import ClientError, ClientResponseError
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_TOKEN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.config_entry_oauth2_flow import (
    OAuth2Session,
    async_get_config_entry_implementation,
)

from .api import TokenSource, TraewellingAuthError, TraewellingError, static_token
from .const import CONF_AUTH_IMPLEMENTATION


def is_legacy(entry: ConfigEntry) -> bool:
    """Eintrag von vor 2.0 mit von Hand eingetragenem Access Token."""
    return CONF_AUTH_IMPLEMENTATION not in entry.data


async def async_get_token_source(
    hass: HomeAssistant, entry: ConfigEntry
) -> TokenSource:
    """Liefert eine Funktion, die vor jeder Anfrage einen gültigen Token holt."""
    if is_legacy(entry):
        return static_token(entry.data[CONF_TOKEN])
    try:
        implementation = await async_get_config_entry_implementation(hass, entry)
    except ValueError as err:  # Anmeldedaten wurden gelöscht
        raise ConfigEntryAuthFailed(
            "Die Träwelling-Anmeldedaten (Client-ID/Secret) fehlen"
        ) from err
    return _oauth_token(OAuth2Session(hass, entry, implementation))


def _oauth_token(session: OAuth2Session) -> TokenSource:
    async def token() -> str:
        try:
            await session.async_ensure_token_valid()
        except ClientResponseError as err:
            if 400 <= err.status < 500 and err.status != 429:
                raise TraewellingAuthError(
                    f"Träwelling-Anmeldung abgelaufen oder widerrufen ({err.status})"
                ) from err
            raise TraewellingError(
                f"Token konnte nicht erneuert werden (HTTP {err.status})"
            ) from err
        except (ClientError, TimeoutError) as err:
            raise TraewellingError(
                f"Token konnte nicht erneuert werden: {err or type(err).__name__}"
            ) from err
        return session.token["access_token"]

    return token
