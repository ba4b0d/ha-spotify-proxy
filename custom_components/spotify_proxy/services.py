"""Home Assistant actions for Spotify Proxy."""

from typing import Any

import probatio

from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er

from .client import SEARCH_TYPES
from .const import DOMAIN
from .playback import cast_devices, controllable, device_label
from .transport import RequestError

BASE = {probatio.Optional("entity_id"): str}
QUERY = probatio.All(str, probatio.Strip, probatio.Length(min=1, max=250))
SEARCH = {
    probatio.Required("query"): QUERY,
    probatio.Optional("types", default=lambda: list(SEARCH_TYPES)): probatio.All(
        [probatio.In(SEARCH_TYPES)], probatio.Length(min=1, max=4)
    ),
    probatio.Optional("limit", default=5): probatio.All(
        probatio.Coerce(int), probatio.Range(min=1, max=10)
    ),
}
DEVICE = {
    probatio.Required("device"): probatio.All(
        str, probatio.Strip, probatio.Length(min=1)
    )
}
OPTIONAL_DEVICE = {
    probatio.Optional("device"): probatio.All(
        str, probatio.Strip, probatio.Length(min=1)
    )
}
URI = {probatio.Required("uri"): str}


@callback
def async_register_actions(hass: HomeAssistant) -> None:
    """Register actions once for all config entries."""

    async def runtime(call: ServiceCall):
        entries = [
            entry
            for entry in hass.config_entries.async_entries(DOMAIN)
            if entry.state is ConfigEntryState.LOADED
        ]
        if entity_id := call.data.get("entity_id"):
            entity = er.async_get(hass).async_get(entity_id)
            if entity and entity.platform == DOMAIN and entity.domain == "media_player":
                entries = [
                    entry
                    for entry in entries
                    if entry.entry_id == entity.config_entry_id
                ]
            else:
                entries = []
        if len(entries) != 1:
            raise RequestError(
                "select_account" if len(entries) > 1 else "account_unavailable"
            )
        if user_id := call.context.user_id:
            user = await hass.auth.async_get_user(user_id)
            entities = er.async_entries_for_config_entry(
                er.async_get(hass), entries[0].entry_id
            )
            if not user or not any(
                entity.domain == "media_player"
                and entity.platform == DOMAIN
                and user.permissions.check_entity(entity.entity_id, POLICY_CONTROL)
                for entity in entities
            ):
                raise RequestError("account_unavailable")
        return entries[0].runtime_data.playback

    async def search(call: ServiceCall) -> dict:
        playback = await runtime(call)
        return {
            "results": await playback.client.search_catalog(
                call.data["query"],
                list(dict.fromkeys(call.data["types"])),
                call.data["limit"],
            )
        }

    async def play_by_name(call: ServiceCall) -> None:
        playback = await runtime(call)
        results = await playback.client.search_catalog(
            call.data["query"], [call.data["type"]], 1
        )
        if not results:
            raise RequestError("no_search_results")
        await playback.play(results[0]["uri"], call.data.get("device"))

    async def play_uri(call: ServiceCall) -> None:
        playback = await runtime(call)
        await playback.play(call.data["uri"], call.data.get("device"))

    async def select_device(call: ServiceCall) -> None:
        playback = await runtime(call)
        await playback.transfer(call.data["device"], play=False)

    async def transfer_playback(call: ServiceCall) -> None:
        playback = await runtime(call)
        await playback.transfer(call.data["device"], play=call.data["play"])

    async def add_to_queue(call: ServiceCall) -> None:
        playback = await runtime(call)
        await playback.enqueue(call.data["uri"], call.data.get("device"))

    async def get_queue(call: ServiceCall) -> dict:
        playback = await runtime(call)
        return await playback.client.get_playback_queue()

    async def get_devices(call: ServiceCall) -> dict:
        playback = await runtime(call)
        devices = await playback.client.get_devices()
        eligible = controllable(devices)
        wake_configured = bool(playback.cast_waker and playback.cast_waker.configured)
        return {
            "default_device": playback.default_device,
            "cast_wake_configured": wake_configured,
            "spotify_connect": [
                {
                    "id": device.device_id,
                    "name": device.name,
                    "label": device_label(device, eligible),
                    "type": device.device_type,
                    "active": device.is_active,
                    "controllable": device in eligible,
                }
                for device in devices
            ],
            "chromecast": cast_devices(hass, wake_configured=wake_configured),
        }

    actions: tuple[tuple[str, Any, dict, SupportsResponse], ...] = (
        ("search", search, SEARCH, SupportsResponse.ONLY),
        (
            "play_by_name",
            play_by_name,
            {
                probatio.Required("query"): QUERY,
                probatio.Optional("type", default="track"): probatio.In(SEARCH_TYPES),
                **OPTIONAL_DEVICE,
            },
            SupportsResponse.NONE,
        ),
        ("play_uri", play_uri, {**URI, **OPTIONAL_DEVICE}, SupportsResponse.NONE),
        ("select_device", select_device, DEVICE, SupportsResponse.NONE),
        (
            "transfer_playback",
            transfer_playback,
            {
                **DEVICE,
                probatio.Optional("play", default=True): bool,
            },
            SupportsResponse.NONE,
        ),
        (
            "add_to_queue",
            add_to_queue,
            {**URI, **OPTIONAL_DEVICE},
            SupportsResponse.NONE,
        ),
        ("get_queue", get_queue, {}, SupportsResponse.ONLY),
        ("get_devices", get_devices, {}, SupportsResponse.ONLY),
    )

    def translate_errors(handler):
        async def run(call: ServiceCall):
            try:
                return await handler(call)
            except RequestError as err:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key=err.reason
                ) from None

        return run

    for name, handler, fields, response in actions:
        hass.services.async_register(
            DOMAIN,
            name,
            translate_errors(handler),
            schema=probatio.Schema({**BASE, **fields}),
            supports_response=response,
        )
