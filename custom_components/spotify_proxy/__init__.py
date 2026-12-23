"""Spotify Proxy integration based on Home Assistant's Spotify platform."""

from homeassistant.const import CONF_ACCESS_TOKEN, EVENT_HOMEASSISTANT_CLOSE, Platform
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.config_entry_oauth2_flow import (
    OAuth2Session,
    async_get_config_entry_implementation,
)
from .application_credentials import SpotifyOAuthImplementation
from .cast_auth import CastAuthManager
from .cast_wake import CastWaker
from .client import SpotifyProxyClient
from .const import DOMAIN, SPOTIFY_SCOPES
from .coordinator import (
    SpotifyConfigEntry,
    SpotifyCoordinator,
    SpotifyData,
    SpotifyDeviceCoordinator,
)
from .transport import RequestError, create_session, settings_for
from .playback import Playback
from .services import async_register_actions

PLATFORMS = [Platform.MEDIA_PLAYER]


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register actions independently of which account is currently loaded."""
    async_register_actions(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: SpotifyConfigEntry) -> None:
    """Initialize one transport for the lifetime of a config entry."""
    implementation = await async_get_config_entry_implementation(hass, entry)
    if not isinstance(implementation, SpotifyOAuthImplementation):
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN, translation_key="invalid_credentials"
        )

    settings = settings_for(entry.options)
    http_session = create_session(
        settings, on_unauthorized=lambda: entry.async_start_reauth_if_available(hass)
    )
    cast_http_session = create_session(settings)

    async def close_on_shutdown(event: Event) -> None:
        await http_session.close()
        await cast_http_session.close()

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_CLOSE, close_on_shutdown)
    )
    entry.async_on_unload(http_session.close)
    entry.async_on_unload(cast_http_session.close)
    implementation.session = http_session
    session = OAuth2Session(hass, entry, implementation)

    try:
        await session.async_ensure_token_valid()
    except RequestError as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN, translation_key=err.reason
        ) from None

    if not set(session.token.get("scope", "").split()).issuperset(SPOTIFY_SCOPES):
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN, translation_key="missing_scopes"
        )

    spotify = SpotifyProxyClient(http_session, request_timeout=settings["timeout"] + 1)
    spotify.authenticate(session.token[CONF_ACCESS_TOKEN])

    async def refresh_token() -> str:
        await session.async_ensure_token_valid()
        return session.token[CONF_ACCESS_TOKEN]

    spotify.refresh_token_function = refresh_token

    coordinator = SpotifyCoordinator(hass, entry, spotify)
    await coordinator.async_config_entry_first_refresh()
    devices = SpotifyDeviceCoordinator(hass, entry, spotify)
    await devices.async_config_entry_first_refresh()
    cast_auth = CastAuthManager(hass, entry, cast_http_session)
    cast_waker = CastWaker(hass, cast_auth, spotify)
    entry.runtime_data = SpotifyData(
        coordinator,
        session,
        devices,
        http_session,
        Playback(spotify, entry.options, cast_waker=cast_waker),
        cast_http_session,
        cast_waker,
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)


async def async_unload_entry(hass: HomeAssistant, entry: SpotifyConfigEntry) -> None:
    """Unload playback entities and let Home Assistant close the transport."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)
