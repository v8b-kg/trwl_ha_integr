"""Services für den Check-in direkt aus Home Assistant.

Die Check-in-Karte ruft diese Services mit `return_response` auf. So bleibt
der Träwelling-Token in Home Assistant und landet nie im Browser.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util

from .api import (
    TraewellingAuthError,
    TraewellingCheckinError,
    TraewellingError,
    TraewellingRateLimitError,
)
from .const import DOMAIN
from .coordinator import TraewellingCoordinator
from .helpers import (
    arrival,
    checkin_of,
    delay_minutes,
    departure,
    destination_of,
    distance_m,
    first,
    origin_of,
    parse_dt,
    stop_name,
    stop_station_id,
    user_of,
)

_LOGGER = logging.getLogger(__name__)

ATTR_ENTRY = "config_entry_id"

TRAVEL_TYPES = [
    "express",
    "regional",
    "suburban",
    "bus",
    "ferry",
    "subway",
    "tram",
    "taxi",
    "plane",
]
VISIBILITY = {
    "public": 0,
    "unlisted": 1,
    "followers": 2,
    "private": 3,
    "authenticated": 4,
    "trusted": 5,
}
BUSINESS = {"private": 0, "business": 1, "commute": 2}

SCOPE_HINT = (
    "Träwelling hat den Zugriff abgelehnt. Für den Check-in braucht Home Assistant "
    "die Berechtigung 'write-statuses' – bitte das Konto unter Integration → ⋮ → "
    "Neu konfigurieren neu verbinden."
)

SEARCH_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY): cv.string,
        vol.Optional("query"): cv.string,
        vol.Optional("latitude"): vol.Coerce(float),
        vol.Optional("longitude"): vol.Coerce(float),
    }
)
DEPARTURES_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY): cv.string,
        vol.Required("station_id"): vol.Coerce(int),
        vol.Optional("when"): cv.string,
        vol.Optional("travel_type"): vol.In(TRAVEL_TYPES),
    }
)
TRIP_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY): cv.string,
        vol.Required("trip_id"): cv.string,
        vol.Required("line_name"): cv.string,
    }
)
CHECKIN_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY): cv.string,
        vol.Required("trip_id"): cv.string,
        vol.Required("line_name"): cv.string,
        vol.Required("start_id"): vol.Coerce(int),
        vol.Required("destination_id"): vol.Coerce(int),
        vol.Required("departure"): cv.string,
        vol.Required("arrival"): cv.string,
        vol.Optional("body"): vol.All(cv.string, vol.Length(max=280)),
        vol.Optional("visibility", default="public"): vol.In(list(VISIBILITY)),
        vol.Optional("business", default="private"): vol.In(list(BUSINESS)),
        vol.Optional("toot", default=False): cv.boolean,
        vol.Optional("ticket_id"): vol.Any(None, cv.string),
    }
)
LIKE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY): cv.string,
        vol.Required("status_id"): vol.Coerce(int),
        vol.Optional("like", default=True): cv.boolean,
    }
)
LIKE_SCOPE_HINT = (
    "Träwelling hat das Liken abgelehnt. Home Assistant braucht dafür die "
    "Berechtigung 'write-likes' – bitte das Konto unter Integration → ⋮ → Neu "
    "konfigurieren neu verbinden."
)
RECENT_SCHEMA = vol.Schema({vol.Optional(ATTR_ENTRY): cv.string})
_UUID = vol.All(cv.string, vol.Coerce(UUID), vol.Coerce(str))
GET_CHECKIN_SCHEMA = vol.Schema(
    {vol.Optional(ATTR_ENTRY): cv.string, vol.Required("status_uuid"): _UUID}
)
UPDATE_CHECKIN_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY): cv.string,
        vol.Required("status_uuid"): _UUID,
        vol.Optional("origin_stop"): _UUID,
        vol.Optional("destination_stop"): _UUID,
        vol.Optional("body"): vol.All(cv.string, vol.Length(max=280)),
        vol.Optional("visibility"): vol.In(list(VISIBILITY)),
        vol.Optional("business"): vol.In(list(BUSINESS)),
        # Leerer Text = Angabe entfernen.
        vol.Optional("manual_departure"): vol.Any("", cv.datetime),
        vol.Optional("manual_arrival"): vol.Any("", cv.datetime),
        vol.Optional("ticket_id"): vol.Any("", _UUID),
    }
)
# „Zuletzt eingecheckt“ zum Bearbeiten: so viele, Abfahrt höchstens so lange her.
RECENT_LIMIT = 5
RECENT_PERIOD = timedelta(days=7)
TICKETS_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY): cv.string,
        vol.Optional("date"): cv.string,  # YYYY-MM-DD, Standard: heute
    }
)


# --------------------------------------------------------------------------- #
# Aufbereitung – schlanke Dicts für die Karte
# --------------------------------------------------------------------------- #


def _station(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or raw.get("id") is None:
        return None
    return {
        "id": raw.get("id"),
        "name": raw.get("name"),
        "latitude": raw.get("latitude"),
        "longitude": raw.get("longitude"),
    }


def _departure(raw: dict[str, Any]) -> dict[str, Any]:
    line = raw.get("line") or {}
    station = raw.get("station") or raw.get("stop") or {}
    return {
        "trip_id": raw.get("tripId"),
        "line_name": first(line, "name", "productName", "id"),
        "number": line.get("fahrtNr"),
        "product": first(line, "product", "mode"),
        "color": line.get("color"),
        "text_color": line.get("textColor"),
        "direction": first(raw, "direction", default=None)
        or (raw.get("destination") or {}).get("name"),
        "planned": raw.get("plannedWhen"),
        "real": raw.get("when"),
        "delay": delay_minutes(
            parse_dt(raw.get("plannedWhen")), parse_dt(raw.get("when"))
        ),
        "platform": first(raw, "platform", "plannedPlatform"),
        "planned_platform": raw.get("plannedPlatform"),
        "cancelled": bool(raw.get("cancelled")),
        "station_id": station.get("id"),
        "station_name": station.get("name"),
    }


# „In der Nähe": Träwelling sucht serverseitig nur in einem kleinen Umkreis
# (Standard ~200 m). Findet es nichts, fragen wir Punkte auf immer größeren
# Ringen um den Standort ab und sortieren die Treffer nach echter Entfernung.
NEARBY_RINGS: tuple[tuple[int, int], ...] = (
    (400, 4),
    (1000, 6),
    (2000, 8),
)  # (Meter, Punkte)


def _ring(
    lat: float, lon: float, meters: int, points: int
) -> list[tuple[float, float]]:
    out = []
    for i in range(points):
        angle = 2 * math.pi * i / points
        dlat = meters * math.cos(angle) / 111320.0
        dlon = (
            meters
            * math.sin(angle)
            / (111320.0 * max(0.01, math.cos(math.radians(lat))))
        )
        out.append((lat + dlat, lon + dlon))
    return out


async def _nearby(api: Any, lat: float, lon: float) -> dict[str, Any]:
    """Nächste Station; bei Bedarf Suchradius stufenweise vergrößern."""
    found: dict[Any, dict[str, Any]] = {}

    def add(raw: Any) -> None:
        st = _station(raw)
        if st and st["id"] not in found:
            if isinstance(st.get("latitude"), (int, float)) and isinstance(
                st.get("longitude"), (int, float)
            ):
                st["distance_m"] = round(
                    distance_m(lat, lon, st["latitude"], st["longitude"])
                )
            found[st["id"]] = st

    async def probe(plat: float, plon: float) -> Any:
        try:
            return await api.async_nearby_station(plat, plon)
        except (TraewellingRateLimitError, TraewellingAuthError):
            raise  # → _guard: verständliche Fehlermeldung
        except TraewellingError:
            return None  # Serverfehler an diesem Punkt → nächster Punkt

    add(await probe(lat, lon))
    radius = 200
    if not found:
        for meters, points in NEARBY_RINGS:
            for plat, plon in _ring(lat, lon, meters, points):
                add(await probe(plat, plon))
            radius = meters
            if found:
                break

    stations = sorted(found.values(), key=lambda s: s.get("distance_m", 1e12))
    return {"stations": stations[:6], "radius_m": radius, "expanded": radius > 200}


def _ticket(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or not raw.get("id"):
        return None
    return {
        "id": raw.get("id"),
        "name": raw.get("name"),
        "valid_from": raw.get("validFrom"),
        "valid_until": raw.get("validUntil"),
        "trip_count": raw.get("tripCount"),
    }


def _stop(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": stop_station_id(raw),
        "name": stop_name(raw),
        "arrival_planned": first(raw, "arrivalPlanned", "arrival"),
        "arrival_real": raw.get("arrivalReal"),
        "departure_planned": first(raw, "departurePlanned", "departure"),
        "departure_real": raw.get("departureReal"),
        "platform": first(
            raw, "arrivalPlatformReal", "arrivalPlatformPlanned", "platform"
        ),
        "cancelled": bool(raw.get("cancelled")),
    }


def _key_of(mapping: dict[str, int], value: Any) -> str | None:
    return next((k for k, v in mapping.items() if v == value), None)


def _recent_checkin(status: dict[str, Any]) -> dict[str, Any]:
    """Zeile in der Liste „Letzte Check-ins“."""
    checkin = checkin_of(status) or {}
    dep, arr = departure(status), arrival(status)
    return {
        "status_uuid": status.get("uuid"),
        "line_name": first(checkin, "lineName", "number"),
        "category": checkin.get("category"),
        "origin": stop_name(origin_of(status)),
        "destination": stop_name(destination_of(status)),
        "departure": dep.isoformat() if dep else None,
        "arrival": arr.isoformat() if arr else None,
    }


def _edit_stop(raw: dict[str, Any]) -> dict[str, Any]:
    return {"uuid": raw.get("uuid"), **_stop(raw)}


def _recent(statuses: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """Die zuletzt angelegten Check-ins der letzten Tage, neueste Abfahrt zuerst."""
    epoch = dt_util.utc_from_timestamp(0)
    hits = [
        s
        for s in statuses
        if s.get("uuid") and (departure(s) or epoch) >= now - RECENT_PERIOD
    ]
    hits.sort(key=lambda s: parse_dt(s.get("createdAt")) or epoch, reverse=True)
    return sorted(
        hits[:RECENT_LIMIT], key=lambda s: departure(s) or epoch, reverse=True
    )


def _update_body(
    status: dict[str, Any], changes: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Bisheriger und neuer Inhalt für PUT /v2/statuses/{uuid}.

    Träwelling ersetzt immer alle Felder, deshalb wird alles Ungenannte aus dem
    aktuellen Status übernommen (auch Veranstaltung und manuelle Zeiten).
    """
    old = {
        "body": (status.get("body") or {}).get("text"),
        "business": status.get("business"),
        "visibility": status.get("visibility"),
        "eventId": (status.get("event") or {}).get("id"),
        "originStopoverId": (status.get("origin") or {}).get("id"),
        "destinationStopoverId": (status.get("destination") or {}).get("id"),
        "manualDeparture": status.get("manualDeparture"),
        "manualArrival": status.get("manualArrival"),
    }
    new = dict(old)
    if "body" in changes:
        new["body"] = changes["body"].strip() or None
    if "visibility" in changes:
        new["visibility"] = VISIBILITY[changes["visibility"]]
    if "business" in changes:
        new["business"] = BUSINESS[changes["business"]]
    for stop_key, stop_field, time_key, time_field in (
        ("origin_stop", "originStopoverId", "manual_departure", "manualDeparture"),
        (
            "destination_stop",
            "destinationStopoverId",
            "manual_arrival",
            "manualArrival",
        ),
    ):
        if stop_key in changes and changes[stop_key] != old[stop_field]:
            new[stop_field] = changes[stop_key]
            # Die manuelle Zeit galt für den alten Halt.
            new[time_field] = None
        if time_key in changes:
            value = changes[time_key]
            new[time_field] = dt_util.as_utc(value).isoformat() if value else None
    return old, new


# --------------------------------------------------------------------------- #
# Registrierung
# --------------------------------------------------------------------------- #


def _coordinator(hass: HomeAssistant, call: ServiceCall) -> TraewellingCoordinator:
    """Coordinator des gewählten (bzw. ersten) geladenen Träwelling-Kontos."""
    coordinators = {
        entry.entry_id: entry.runtime_data
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.state is ConfigEntryState.LOADED
    }
    if not coordinators:
        raise ServiceValidationError("Träwelling ist nicht eingerichtet.")
    entry_id = call.data.get(ATTR_ENTRY)
    if entry_id:
        if entry_id not in coordinators:
            raise ServiceValidationError(f"Unbekannter Config-Entry {entry_id}.")
        return coordinators[entry_id]
    return next(iter(coordinators.values()))


def _rate_limited(err: TraewellingRateLimitError) -> HomeAssistantError:
    return HomeAssistantError(
        f"Träwelling bremst gerade (Rate-Limit). Bitte in {err.retry_after} s erneut versuchen."
    )


async def _guard(coro, rejected: str = "Check-in abgelehnt"):
    """API-Fehler in verständliche HA-Fehler übersetzen."""
    try:
        return await coro
    except TraewellingRateLimitError as err:
        raise _rate_limited(err) from err
    except TraewellingAuthError as err:
        raise HomeAssistantError(SCOPE_HINT) from err
    except TraewellingCheckinError as err:
        raise HomeAssistantError(f"{rejected}: {err}") from err
    except TraewellingError as err:
        raise HomeAssistantError(f"Träwelling meldet: {err}") from err


def async_setup_services(hass: HomeAssistant) -> None:
    """Services einmalig registrieren."""
    if hass.services.has_service(DOMAIN, "search_stations"):
        return

    async def search_stations(call: ServiceCall) -> ServiceResponse:
        coord = _coordinator(hass, call)
        api = coord.api
        query = (call.data.get("query") or "").strip()
        lat, lon = call.data.get("latitude"), call.data.get("longitude")

        if query:
            stations = await _guard(api.async_search_stations(query))
            return {"stations": [s for s in map(_station, stations) if s]}

        if lat is not None and lon is not None:
            return await _guard(_nearby(api, lat, lon))

        # Ohne Suche: Heimatbahnhof + zuletzt genutzte Stationen.
        history = await _guard(api.async_station_history())
        user = (coord.data or {}).get("user") or {}
        home = _station(user.get("home"))
        return {
            "home": home,
            "stations": [s for s in map(_station, history) if s],
        }

    async def get_departures(call: ServiceCall) -> ServiceResponse:
        api = _coordinator(hass, call).api
        payload = await _guard(
            api.async_departures(
                call.data["station_id"],
                call.data.get("when"),
                call.data.get("travel_type"),
            )
        )
        meta = payload.get("meta") or {}
        items = payload.get("data") or []
        return {
            "station": _station(meta.get("station")),
            "times": meta.get("times") or {},
            # Verkehrsmittel, die es an der Station laut Datenquelle gibt
            # (leer = unbekannt) – die Karte blendet die übrigen Filter aus.
            "available_travel_types": [
                t for t in meta.get("availableTravelTypes") or [] if isinstance(t, str)
            ],
            "departures": [_departure(d) for d in items if isinstance(d, dict)],
        }

    async def get_trip(call: ServiceCall) -> ServiceResponse:
        api = _coordinator(hass, call).api
        trip = await _guard(
            api.async_trip(call.data["trip_id"], call.data["line_name"])
        )
        stops = trip.get("stopovers") or []
        return {
            "line_name": trip.get("lineName"),
            "category": trip.get("category"),
            "origin": (trip.get("origin") or {}).get("name"),
            "destination": (trip.get("destination") or {}).get("name"),
            "stops": [_stop(s) for s in stops if isinstance(s, dict)],
        }

    async def checkin(call: ServiceCall) -> ServiceResponse:
        coord = _coordinator(hass, call)
        body: dict[str, Any] = {
            "tripId": call.data["trip_id"],
            "lineName": call.data["line_name"],
            "start": call.data["start_id"],
            "destination": call.data["destination_id"],
            "departure": call.data["departure"],
            "arrival": call.data["arrival"],
            "visibility": VISIBILITY[call.data["visibility"]],
            "business": BUSINESS[call.data["business"]],
            "toot": call.data["toot"],
        }
        if call.data.get("body"):
            body["body"] = call.data["body"]

        result = await _guard(coord.api.async_checkin(body))
        status = result.get("status") or {}
        coord.remember_checkin(status)

        # Fahrkarte nachträglich zuordnen. Schlägt das fehl, bleibt der
        # Check-in trotzdem bestehen – die Karte zeigt dann einen Hinweis.
        ticket_id = call.data.get("ticket_id")
        ticket_ok: bool | None = None
        ticket_error: str | None = None
        if ticket_id and status.get("id"):
            try:
                await coord.api.async_assign_ticket(status["id"], ticket_id)
                ticket_ok = True
                coord.last_ticket = {"id": ticket_id}
            except TraewellingError as err:
                ticket_ok = False
                ticket_error = str(err)
                _LOGGER.warning("Fahrkarte konnte nicht zugeordnet werden: %s", err)

        # Sofort neu laden, damit Sensoren und Karte die neue Fahrt zeigen.
        await coord.async_request_refresh()

        points = result.get("points") or {}
        return {
            "ticket_assigned": ticket_ok,
            "ticket_error": ticket_error,
            "status_id": status.get("id"),
            "url": f"https://traewelling.de/status/{status['id']}"
            if status.get("id")
            else None,
            "points": points.get("points") if isinstance(points, dict) else points,
            "also_on_this_connection": [
                first(user_of(s), "displayName", "username")
                for s in (result.get("alsoOnThisConnection") or [])
                if isinstance(s, dict)
            ],
        }

    async def like(call: ServiceCall) -> ServiceResponse:
        """Status eines Freundes liken bzw. Like zurücknehmen."""
        coord = _coordinator(hass, call)
        status_id = call.data["status_id"]
        want = call.data["like"]
        try:
            result = await coord.api.async_like(status_id, want)
        except TraewellingAuthError as err:
            raise HomeAssistantError(LIKE_SCOPE_HINT) from err
        except TraewellingCheckinError:
            result = {}  # 409 = war schon (nicht) geliked → Zielzustand ist erreicht
        except TraewellingRateLimitError as err:
            raise _rate_limited(err) from err
        except TraewellingError as err:
            raise HomeAssistantError(f"Like fehlgeschlagen: {err}") from err
        count = result.get("count") if isinstance(result.get("count"), int) else None
        coord.set_like(status_id, want, count)
        return {"status_id": status_id, "liked": want, "likes": count}

    hass.services.async_register(
        DOMAIN,
        "like",
        like,
        LIKE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )

    async def get_tickets(call: ServiceCall) -> ServiceResponse:
        """Am Tag gültige Fahrkarten + Vorschlag (zuletzt genutzte, falls gültig)."""
        coord = _coordinator(hass, call)
        valid_on = call.data.get("date") or dt_util.now().date().isoformat()
        try:
            raw = await coord.api.async_tickets(valid_on)
        except TraewellingAuthError:
            # Funktion für das Konto nicht verfügbar oder Scope fehlt → Feld ausblenden.
            return {"available": False, "tickets": [], "suggested": None}
        except TraewellingRateLimitError as err:
            raise _rate_limited(err) from err
        except TraewellingError as err:
            raise HomeAssistantError(f"Fahrkarten nicht abrufbar: {err}") from err

        tickets = [t for t in map(_ticket, raw) if t]
        last_id = (coord.last_ticket or {}).get("id")
        suggested = last_id if any(t["id"] == last_id for t in tickets) else None
        return {
            "available": True,
            "date": valid_on,
            "tickets": tickets,
            "last_used": last_id,
            "suggested": suggested,
        }

    hass.services.async_register(
        DOMAIN,
        "get_tickets",
        get_tickets,
        TICKETS_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )

    async def get_recent_checkins(call: ServiceCall) -> ServiceResponse:
        """Die letzten eigenen Check-ins – zur Auswahl fürs Bearbeiten."""
        coord = _coordinator(hass, call)
        user = (coord.data or {}).get("user") or {}
        if not isinstance(user.get("id"), int):
            user = await _guard(coord.api.async_get_self())
        now = dt_util.utcnow()
        statuses = await _guard(
            coord.api.async_get_own_statuses(
                user["id"], (now - RECENT_PERIOD).date().isoformat()
            )
        )
        return {"checkins": [_recent_checkin(s) for s in _recent(statuses, now)]}

    async def load_status(api: Any, status_uuid: str) -> dict[str, Any]:
        status = await _guard(api.async_get_status_v2(status_uuid))
        if not status:
            raise ServiceValidationError("Diesen Check-in gibt es nicht mehr.")
        return status

    async def get_checkin(call: ServiceCall) -> ServiceResponse:
        """Ein Check-in mit allen Halten der Fahrt."""
        api = _coordinator(hass, call).api
        status = await load_status(api, call.data["status_uuid"])
        trip = status.get("trip") or {}
        stops = (
            await _guard(api.async_trip_stopovers(trip["id"])) if trip.get("id") else []
        )
        old, _ = _update_body(status, {})
        return {
            "status_uuid": status.get("id"),
            "url": f"https://traewelling.de/status/{status.get('id')}",
            "line_name": trip.get("lineName"),
            "category": trip.get("category"),
            "origin_stop": old["originStopoverId"],
            "destination_stop": old["destinationStopoverId"],
            "body": old["body"] or "",
            "visibility": _key_of(VISIBILITY, old["visibility"]),
            "visibility_locked": bool(
                (status.get("moderation") or {}).get("lockVisibility")
            ),
            "business": _key_of(BUSINESS, old["business"]),
            "manual_departure": old["manualDeparture"],
            "manual_arrival": old["manualArrival"],
            "ticket": _ticket(status.get("ticket")),
            "stops": [_edit_stop(s) for s in stops if s.get("uuid")],
        }

    async def update_checkin(call: ServiceCall) -> ServiceResponse:
        """Check-in ändern; nicht genannte Angaben bleiben, wie sie sind."""
        coord = _coordinator(hass, call)
        api = coord.api
        uuid = call.data["status_uuid"]
        status = await load_status(api, uuid)
        old, new = _update_body(status, call.data)
        changed = new != old
        if changed:
            status = (
                await _guard(api.async_update_status(uuid, new), "Änderung abgelehnt")
                or status
            )

        ticket_error: str | None = None
        ticket_id = call.data.get("ticket_id")
        if ticket_id is not None and (ticket_id or None) != (
            status.get("ticket") or {}
        ).get("id"):
            try:
                await api.async_assign_ticket(uuid, ticket_id or None)
                changed = True
                if ticket_id:
                    coord.last_ticket = {"id": ticket_id}
            except TraewellingError as err:
                ticket_error = str(err)
                _LOGGER.warning("Fahrkarte konnte nicht zugeordnet werden: %s", err)

        if changed:
            # Sensoren und Reisekette gleich mit dem neuen Stand versorgen.
            try:
                if fresh := await api.async_get_status(uuid):
                    coord.remember_checkin(fresh)
            except TraewellingError as err:
                _LOGGER.debug("Geänderter Check-in nicht abrufbar: %s", err)
            await coord.async_request_refresh()
        return {
            "changed": changed,
            "ticket_error": ticket_error,
            "origin": stop_name(status.get("origin")),
            "destination": stop_name(status.get("destination")),
            "distance_m": status.get("distance"),
            "points": status.get("points"),
        }

    for name, handler, schema, response in (
        (
            "get_recent_checkins",
            get_recent_checkins,
            RECENT_SCHEMA,
            SupportsResponse.ONLY,
        ),
        ("get_checkin", get_checkin, GET_CHECKIN_SCHEMA, SupportsResponse.ONLY),
        (
            "update_checkin",
            update_checkin,
            UPDATE_CHECKIN_SCHEMA,
            SupportsResponse.OPTIONAL,
        ),
    ):
        hass.services.async_register(
            DOMAIN, name, handler, schema, supports_response=response
        )
    hass.services.async_register(
        DOMAIN,
        "search_stations",
        search_stations,
        SEARCH_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        "get_departures",
        get_departures,
        DEPARTURES_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        "get_trip",
        get_trip,
        TRIP_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        "checkin",
        checkin,
        CHECKIN_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
