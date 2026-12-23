"""Wake idle Google Cast receivers into Spotify Connect via pychromecast."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import logging
import threading
import time
from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .cast_auth import CastAuthManager
from .client import SpotifyProxyClient
from .transport import RequestError

_LOGGER = logging.getLogger(__name__)
SPOTIFY_CAST_APP_ID = "CC32E753"
SPOTIFY_CAST_NAMESPACE = "urn:x-cast:com.spotify.chromecast.secure.v1"

DEFAULT_HANDSHAKE_TIMEOUT = 10.0
DEFAULT_POLL_INTERVAL = 1.0
DEFAULT_POLL_TIMEOUT = 12.0


@dataclass(frozen=True)
class CastTarget:
    """A discovered local Google Cast receiver."""

    entity_id: str | None
    uuid: str
    friendly_name: str
    cast_info: Any
    display_name: str | None = None


def _load_pychromecast() -> tuple[Any, Any]:
    """Lazily import pychromecast and Home Assistant's shared Cast Zeroconf."""
    try:
        import pychromecast
        from homeassistant.components.cast.helpers import ChromeCastZeroconf
    except ImportError:
        raise RequestError("cast_not_configured") from None
    zconf = ChromeCastZeroconf.get_zeroconf()
    if zconf is None:
        raise RequestError("cast_not_configured")
    return pychromecast, zconf


def discover_cast_targets(hass: HomeAssistant) -> list[CastTarget]:
    """Read discovered CastInfo targets from Home Assistant's Cast integration."""
    entity_by_uuid: dict[str, tuple[str, str | None]] = {}
    excluded_uuids: set[str] = set()
    registry = er.async_get(hass)
    for entry in registry.entities.values():
        if entry.platform != "cast" or entry.domain != "media_player":
            continue
        uuid_key = str(entry.unique_id).casefold() if entry.unique_id else None
        state = hass.states.get(entry.entity_id)
        unavailable = state is not None and state.state in (
            STATE_UNAVAILABLE,
            STATE_UNKNOWN,
        )
        if entry.disabled or entry.hidden or unavailable:
            if uuid_key:
                excluded_uuids.add(uuid_key)
            continue
        if uuid_key:
            display = state.name if state is not None else entry.name or entry.original_name
            entity_by_uuid[uuid_key] = (entry.entity_id, display)

    targets: list[CastTarget] = []
    seen_uuids: set[str] = set()
    for cast_entry in hass.config_entries.async_entries("cast"):
        entry_state = getattr(cast_entry, "state", None)
        if entry_state is not None and entry_state is not ConfigEntryState.LOADED and getattr(entry_state, "name", None) != "LOADED":
            continue
        runtime = getattr(cast_entry, "runtime_data", None)
        browser = getattr(runtime, "browser", None)
        devices = getattr(browser, "devices", None)
        if not isinstance(devices, dict):
            continue
        for uuid_obj, cast_info in list(devices.items()):
            uuid_str = str(uuid_obj)
            key = uuid_str.casefold()
            if key in seen_uuids or key in excluded_uuids:
                continue
            seen_uuids.add(key)
            friendly_name = getattr(cast_info, "friendly_name", None) or uuid_str
            entity_id, display_name = entity_by_uuid.get(key, (None, None))
            targets.append(
                CastTarget(
                    entity_id=entity_id,
                    uuid=uuid_str,
                    friendly_name=friendly_name,
                    cast_info=cast_info,
                    display_name=display_name,
                )
            )
    return sorted(
        targets, key=lambda item: (item.friendly_name.casefold(), item.uuid.casefold())
    )


def resolve_cast_target(hass: HomeAssistant, selection: str) -> CastTarget | None:
    """Resolve a selection string to a local CastTarget by entity_id, display_name, or friendly_name."""
    query = selection.strip()
    if not query:
        return None
    lowered = query.casefold()
    targets = discover_cast_targets(hass)
    for target in targets:
        if target.entity_id and target.entity_id.casefold() == lowered:
            return target
    matches = [
        target
        for target in targets
        if target.friendly_name.casefold() == lowered
        or (target.display_name is not None and target.display_name.casefold() == lowered)
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise RequestError("ambiguous_device")
    return None


def _build_spotify_controller(base_controller_cls: type) -> Any:
    """Construct a pychromecast BaseController for Spotify's secure Cast namespace."""

    class SpotifyCastController(base_controller_cls):
        """Manage getInfo and addUser messages with the CC32E753 Cast receiver."""

        def __init__(self) -> None:
            super().__init__(SPOTIFY_CAST_NAMESPACE, SPOTIFY_CAST_APP_ID)
            self._info_event = threading.Event()
            self._add_user_event = threading.Event()
            self.device_info: dict[str, Any] | None = None
            self.add_user_ok: bool = False

        def receive_message(self, _message: Any, data: dict[str, Any]) -> bool:
            msg_type = data.get("type")
            if msg_type == "getInfoResponse":
                payload = data.get("payload")
                self.device_info = payload if isinstance(payload, dict) else data
                self._info_event.set()
                return True
            if msg_type == "addUserResponse":
                self.add_user_ok = True
                self._add_user_event.set()
                return True
            if msg_type in ("addUserError", "transferError"):
                _LOGGER.warning("Cast receiver returned %s", msg_type)
                self.add_user_ok = False
                self._add_user_event.set()
                return True
            return False

        def request_info(
            self, timeout: float, *, remote_name: str, device_id: str, is_group: bool = False
        ) -> dict[str, Any]:
            self._info_event.clear()
            self.device_info = None
            payload = {
                "type": "getInfo",
                "payload": {
                    "remoteName": remote_name,
                    "deviceID": device_id,
                    "deviceAPI_isGroup": is_group,
                },
            }
            if is_group:
                time.sleep(3.0)
            deadline = time.monotonic() + timeout
            while True:
                try:
                    self.send_message(payload)
                    break
                except Exception:
                    if time.monotonic() >= deadline:
                        _LOGGER.warning("Cast getInfo send timed out for %s", remote_name)
                        raise RequestError("cast_wake_failed") from None
                    time.sleep(0.2)
            remaining = max(0.1, deadline - time.monotonic())
            if not self._info_event.wait(remaining) or not self.device_info:
                _LOGGER.warning("Cast getInfoResponse timed out for %s", remote_name)
                raise RequestError("cast_wake_failed")
            return self.device_info

        def add_user(self, auth_payload: dict[str, Any], timeout: float) -> None:
            self._add_user_event.clear()
            self.add_user_ok = False
            token_value = (
                auth_payload.get("accessToken")
                or auth_payload.get("access_token")
                or auth_payload.get("blob")
            )
            if not isinstance(token_value, str) or not token_value:
                _LOGGER.warning("Cast device-auth response missing accessToken")
                raise RequestError("cast_wake_failed")
            self.send_message(
                {
                    "type": "addUser",
                    "payload": {
                        "blob": token_value,
                        "tokenType": "accessToken",
                    },
                }
            )
            if not self._add_user_event.wait(timeout) or not self.add_user_ok:
                _LOGGER.warning("Cast addUser failed or timed out")
                raise RequestError("cast_wake_failed")

    return SpotifyCastController()


def _match_connect_device(
    devices: list[Any],
    *,
    device_id: str | None,
    names: tuple[str, ...],
) -> str | None:
    """Return a controllable Spotify Connect device ID matching the woken receiver."""
    controllable_devices = [
        d for d in devices if getattr(d, "device_id", None) and not d.is_restricted
    ]
    if device_id:
        for device in controllable_devices:
            if device.device_id == device_id:
                return device.device_id
    lowered = {name.casefold() for name in names if name}
    for device in controllable_devices:
        if device.name.casefold() in lowered:
            return device.device_id
    return None


class CastWaker:
    """Coordinate local Cast wake-up and Spotify Connect registration polling."""

    def __init__(
        self,
        hass: HomeAssistant,
        auth: CastAuthManager,
        client: SpotifyProxyClient,
        *,
        handshake_timeout: float = DEFAULT_HANDSHAKE_TIMEOUT,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        poll_timeout: float = DEFAULT_POLL_TIMEOUT,
    ) -> None:
        self._hass = hass
        self._auth = auth
        self._client = client
        self._handshake_timeout = handshake_timeout
        self._poll_interval = poll_interval
        self._poll_timeout = poll_timeout
        self._locks: dict[str, asyncio.Lock] = {}

    @property
    def configured(self) -> bool:
        """Return whether Cast wake-up authorization is configured."""
        return self._auth.configured

    def available_targets(self) -> list[CastTarget]:
        """Return currently discovered local Cast targets."""
        return discover_cast_targets(self._hass)

    def resolve_target(self, selection: str) -> CastTarget | None:
        """Resolve a device name or Cast entity_id to a local CastTarget."""
        return resolve_cast_target(self._hass, selection)

    def _lock_for(self, uuid_str: str) -> asyncio.Lock:
        lock = self._locks.get(uuid_str)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[uuid_str] = lock
        return lock

    async def async_wake(self, target: CastTarget) -> str:
        """Launch Spotify on the Cast target and return its Spotify Connect device ID."""
        if not self._auth.configured:
            raise RequestError("cast_auth_required")

        lock = self._lock_for(target.uuid)
        async with lock:
            # Fast re-check in case another concurrent caller just woke this speaker.
            existing = _match_connect_device(
                await self._client.get_devices(),
                device_id=None,
                names=(target.friendly_name,),
            )
            if existing:
                return existing

            pychromecast_mod, zconf = _load_pychromecast()
            cast = None
            try:
                cast, controller, info = await self._hass.async_add_executor_job(
                    self._connect_and_get_info,
                    pychromecast_mod,
                    target.cast_info,
                    zconf,
                )
                cast_client_id = info.get("clientID") or info.get("client_id")
                cast_device_id = info.get("deviceID") or info.get("device_id")
                if not isinstance(cast_client_id, str) or not isinstance(
                    cast_device_id, str
                ):
                    _LOGGER.warning(
                        "Cast getInfoResponse missing clientID/deviceID (keys=%s)",
                        sorted(info.keys()),
                    )
                    raise RequestError("cast_wake_failed")

                auth_payload = await self._auth.async_get_device_auth_token(
                    cast_client_id, cast_device_id
                )
                await self._hass.async_add_executor_job(
                    controller.add_user, auth_payload, self._handshake_timeout
                )
            except RequestError:
                raise
            except Exception as err:
                _LOGGER.warning("Cast wake unexpected error: %s", type(err).__name__)
                raise RequestError("cast_wake_failed") from None
            finally:
                if cast is not None:
                    await self._hass.async_add_executor_job(cast.disconnect)

            names = (info.get("remoteName") or "", target.friendly_name)
            deadline = time.monotonic() + self._poll_timeout
            while True:
                matched = _match_connect_device(
                    await self._client.get_devices(),
                    device_id=cast_device_id,
                    names=names,
                )
                if matched:
                    return matched
                if time.monotonic() >= deadline:
                    raise RequestError("cast_connect_timeout")
                await asyncio.sleep(self._poll_interval)

    def _connect_and_get_info(
        self, pychromecast_mod: Any, cast_info: Any, zconf: Any
    ) -> tuple[Any, Any, dict[str, Any]]:
        """Run blocking LAN Cast connection, app launch, and getInfo in executor."""
        cast = pychromecast_mod.get_chromecast_from_cast_info(cast_info, zconf)
        try:
            cast.wait(timeout=self._handshake_timeout)
            controller = _build_spotify_controller(
                pychromecast_mod.controllers.BaseController
            )
            cast.register_handler(controller)
            cast.start_app(SPOTIFY_CAST_APP_ID)
            cast.wait(timeout=self._handshake_timeout)
            remote_name = (
                getattr(cast_info, "friendly_name", None)
                or str(getattr(cast_info, "uuid", ""))
            )
            is_group = getattr(cast_info, "cast_type", None) == "group"
            device_id = hashlib.md5(remote_name.encode("utf-8")).hexdigest()
            if hasattr(controller, "launch"):
                ready = threading.Event()
                controller.launch(callback_function=lambda *_: ready.set())
                ready.wait(self._handshake_timeout)
            info = controller.request_info(
                self._handshake_timeout,
                remote_name=remote_name,
                device_id=device_id,
                is_group=is_group,
            )
            return cast, controller, info
        except Exception:
            try:
                cast.disconnect()
            except Exception:
                pass
            raise
