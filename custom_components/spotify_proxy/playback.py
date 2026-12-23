"""Resolve available Spotify Connect playback targets and report local Cast devices."""

from collections.abc import Iterable, Mapping
from typing import Any

from spotifyaio import Device, SpotifyNotFoundError

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .client import ITEM_TYPES, SpotifyProxyClient, spotify_uri
from .const import DEFAULT_DEVICE
from .transport import RequestError


def controllable(devices: Iterable[Device]) -> list[Device]:
    """Return devices the Web API can address."""
    return [
        device for device in devices if device.device_id and not device.is_restricted
    ]


def device_label(device: Device, devices: list[Device]) -> str:
    """Expose a unique source label even with duplicate device names."""
    if sum(other.name.casefold() == device.name.casefold() for other in devices) > 1:
        return f"{device.name} ({device.device_id})"
    return device.name


def resolve_device(devices: list[Device], selection: str | None) -> Device:
    """Choose an exact target, an active device, or the sole eligible device."""
    available = controllable(devices)
    if selection:
        if match := next(
            (device for device in available if device.device_id == selection), None
        ):
            return match
        matches = [
            device
            for device in available
            if selection.casefold()
            in (device.name.casefold(), device_label(device, available).casefold())
        ]
        if len(matches) == 1:
            return matches[0]
        raise RequestError("ambiguous_device" if matches else "device_not_available")
    if active := next((device for device in available if device.is_active), None):
        return active
    if len(available) == 1:
        return available[0]
    raise RequestError("choose_playback_device" if available else "no_playback_device")


def cast_devices(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Read Google Cast discovery from Home Assistant's local Cast integration."""
    result = []
    for entry in er.async_get(hass).entities.values():
        if (
            entry.platform != "cast"
            or entry.domain != "media_player"
            or entry.disabled
            or entry.hidden
        ):
            continue
        state = hass.states.get(entry.entity_id)
        result.append(
            {
                "entity_id": entry.entity_id,
                "name": state.name
                if state is not None
                else entry.name or entry.original_name or entry.entity_id,
                "available": state is not None
                and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN),
            }
        )
    return sorted(result, key=lambda item: (item["name"].casefold(), item["entity_id"]))


class Playback:
    """Playback operations shared by native entities and actions."""

    def __init__(self, client: SpotifyProxyClient, options: Mapping[str, Any]) -> None:
        self.client = client
        self.default_device = options.get(DEFAULT_DEVICE) or None

    async def target_id(
        self, selection: str | None = None, *, use_default: bool = True
    ) -> str:
        """Refresh device discovery immediately before choosing a target."""
        device = resolve_device(
            await self.client.get_devices(),
            selection or (self.default_device if use_default else None),
        )
        assert device.device_id
        return device.device_id

    async def play(self, uri: str, selection: str | None = None) -> None:
        kind, uri = spotify_uri(uri)
        await self.start(
            selection,
            **({"uris": [uri]} if kind in ITEM_TYPES else {"context_uri": uri}),
        )

    async def start(self, selection: str | None = None, **kwargs: Any) -> None:
        """Start new content on a reachable device, including an idle one."""
        device_id = await self.target_id(selection)
        try:
            await self.client.start_playback(device_id=device_id, **kwargs)
        except SpotifyNotFoundError:
            raise RequestError("device_or_media_unavailable") from None

    async def resume(self) -> None:
        device_id = await self.target_id(use_default=False)
        try:
            await self.client.resume_on(device_id)
        except SpotifyNotFoundError:
            raise RequestError("device_or_media_unavailable") from None

    async def transfer(self, selection: str, *, play: bool) -> None:
        device_id = await self.target_id(selection)
        try:
            await self.client.transfer_to(device_id, play=play)
        except SpotifyNotFoundError:
            raise RequestError("device_not_available") from None

    async def enqueue(self, uri: str, selection: str | None = None) -> None:
        kind, uri = spotify_uri(uri)
        if kind not in ITEM_TYPES:
            raise RequestError("queue_item_required")
        # A queue belongs to the existing playback context. Do not select the
        # default or the only listed idle device when no queue is active.
        devices = await self.client.get_devices()
        active = [device for device in controllable(devices) if device.is_active]
        target = resolve_device(active, selection)
        try:
            await self.client.add_to_queue(uri, target.device_id)
        except SpotifyNotFoundError:
            raise RequestError("no_playback_device") from None
