"""Support for interacting with Spotify Connect."""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
import datetime as dt
import logging
from typing import TYPE_CHECKING, Any, Concatenate, override

from aiohttp import ClientError, ClientSession
from spotifyaio import (
    Episode,
    Item,
    ItemType,
    PlaybackState,
    RepeatMode as SpotifyRepeatMode,
    Track,
)
from spotifyaio.models import ProductType
from yarl import URL

from homeassistant.components.media_player import (
    ATTR_MEDIA_ENQUEUE,
    BrowseError,
    BrowseMedia,
    MediaClass,
    MediaPlayerEnqueue,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
    RepeatMode,
    SearchError,
    SearchMedia,
    SearchMediaQuery,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .browse_media import async_browse_media_internal
from .client import SEARCH_TYPES
from .const import (
    DOMAIN,
    MEDIA_PLAYER_PREFIX,
    MEDIA_TYPE_USER_SAVED_TRACKS,
    PLAYABLE_MEDIA_TYPES,
)
from .coordinator import (
    SpotifyConfigEntry,
    SpotifyCoordinator,
    SpotifyDeviceCoordinator,
)
from .entity import SpotifyEntity
from .playback import Playback, controllable, device_label
from .transport import RequestError

_LOGGER = logging.getLogger(__name__)

LIBRARY_FEATURES = (
    MediaPlayerEntityFeature.BROWSE_MEDIA | MediaPlayerEntityFeature.SEARCH_MEDIA
)
PLAYBACK_FEATURES = (
    MediaPlayerEntityFeature.NEXT_TRACK
    | MediaPlayerEntityFeature.PAUSE
    | MediaPlayerEntityFeature.PREVIOUS_TRACK
    | MediaPlayerEntityFeature.REPEAT_SET
    | MediaPlayerEntityFeature.SEEK
    | MediaPlayerEntityFeature.SHUFFLE_SET
    | MediaPlayerEntityFeature.MEDIA_ENQUEUE
)

REPEAT_MODE_MAPPING_TO_HA = {
    SpotifyRepeatMode.CONTEXT: RepeatMode.ALL,
    SpotifyRepeatMode.OFF: RepeatMode.OFF,
    SpotifyRepeatMode.TRACK: RepeatMode.ONE,
}

REPEAT_MODE_MAPPING_TO_SPOTIFY = {
    value: key for key, value in REPEAT_MODE_MAPPING_TO_HA.items()
}
AFTER_REQUEST_SLEEP = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SpotifyConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Spotify based on a config entry."""
    data = entry.runtime_data
    assert entry.unique_id is not None
    spotify = SpotifyMediaPlayer(
        data.coordinator,
        data.devices,
        data.http_session,
        data.playback,
    )
    async_add_entities([spotify])


def ensure_item[_R](
    func: Callable[[SpotifyMediaPlayer, Item], _R],
) -> Callable[[SpotifyMediaPlayer], _R | None]:
    """Ensure that the currently playing item is available."""

    def wrapper(self: SpotifyMediaPlayer) -> _R | None:
        if not self.currently_playing or not self.currently_playing.item:
            return None
        return func(self, self.currently_playing.item)

    return wrapper


def async_refresh_after[_T: SpotifyEntity, **_P](
    func: Callable[Concatenate[_T, _P], Awaitable[None]],
) -> Callable[Concatenate[_T, _P], Coroutine[Any, Any, None]]:
    """Define a wrapper to yield and refresh after."""

    async def _async_wrap(self: _T, *args: _P.args, **kwargs: _P.kwargs) -> None:
        await func(self, *args, **kwargs)
        await asyncio.sleep(AFTER_REQUEST_SLEEP)
        await self.coordinator.async_refresh()

    return _async_wrap


class SpotifyMediaPlayer(SpotifyEntity, MediaPlayerEntity):
    """Representation of a Spotify controller."""

    _attr_media_image_remotely_accessible = False
    _attr_name = None
    _attr_translation_key = "spotify"

    def __init__(
        self,
        coordinator: SpotifyCoordinator,
        device_coordinator: SpotifyDeviceCoordinator,
        http_session: ClientSession,
        playback: Playback,
    ) -> None:
        """Initialize."""
        super().__init__(coordinator)
        self.devices = device_coordinator
        self._http_session = http_session
        self.playback = playback
        self._attr_unique_id = coordinator.current_user.user_id

    @override
    async def _async_fetch_image(self, url: str) -> tuple[bytes | None, str | None]:
        """Fetch current artwork on the entry's transport and use HA's cache."""
        try:
            target = URL(url)
            if target.scheme != "https" or not target.host or target.user is not None:
                return None, None
            async with self._http_session.get(
                target, allow_redirects=False
            ) as response:
                if response.status != 200 or not response.content_type.startswith(
                    "image/"
                ):
                    return None, None
                content = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    content.extend(chunk)
                    if len(content) > 8 * 1024 * 1024:
                        return None, None
                return bytes(content), response.content_type
        except (ClientError, RequestError, TimeoutError, ValueError):
            return None, None

    @property
    def currently_playing(self) -> PlaybackState | None:
        """Return the current playback."""
        return self.coordinator.data.current_playback

    def _wakeable_cast_names(self) -> list[str]:
        """Return local Cast speaker names that can be cold-started."""
        waker = getattr(self.playback, "cast_waker", None)
        if waker is None or not waker.configured:
            return []
        return [target.friendly_name for target in waker.available_targets()]

    @property
    @override
    def supported_features(self) -> MediaPlayerEntityFeature:
        """Return the supported features."""
        # Spotify omits the product for some apps; only restrict known non-premium
        product = self.coordinator.current_user.product
        if product is not None and product != ProductType.PREMIUM:
            return LIBRARY_FEATURES
        features = LIBRARY_FEATURES
        playback = self.currently_playing
        available = (
            controllable(self.devices.data) if self.devices.last_update_success else []
        )
        wakeable_cast = self._wakeable_cast_names()
        if available:
            features |= (
                MediaPlayerEntityFeature.SELECT_SOURCE
                | MediaPlayerEntityFeature.PLAY
                | MediaPlayerEntityFeature.PLAY_MEDIA
            )
        elif wakeable_cast:
            features |= MediaPlayerEntityFeature.SELECT_SOURCE
            if self.playback.default_device or len(wakeable_cast) == 1:
                features |= MediaPlayerEntityFeature.PLAY_MEDIA
        if playback and not playback.device.is_restricted:
            features |= (
                PLAYBACK_FEATURES
                | MediaPlayerEntityFeature.PLAY
                | MediaPlayerEntityFeature.PLAY_MEDIA
            )
            if playback.device.supports_volume:
                features |= MediaPlayerEntityFeature.VOLUME_SET
        return features

    @property
    @override
    def state(self) -> MediaPlayerState:
        """Return the playback state."""
        if not self.currently_playing:
            return MediaPlayerState.IDLE
        if self.currently_playing.is_playing:
            return MediaPlayerState.PLAYING
        return MediaPlayerState.PAUSED

    @property
    @override
    def volume_level(self) -> float | None:
        """Return the device volume."""
        if (
            not self.currently_playing
            or (volume := self.currently_playing.device.volume_percent) is None
        ):
            return None
        return volume / 100

    @property
    @ensure_item
    @override
    def media_content_id(self, item: Item) -> str:  # noqa: PLR0206
        """Return the media URL."""
        return item.uri

    @property
    @ensure_item
    @override
    def media_content_type(self, item: Item) -> str:  # noqa: PLR0206
        """Return the media type."""
        return MediaType.PODCAST if item.type == ItemType.EPISODE else MediaType.MUSIC

    @property
    @ensure_item
    @override
    def media_duration(self, item: Item) -> int:  # noqa: PLR0206
        """Duration of current playing media in seconds."""
        return round(item.duration_ms / 1000)

    @property
    @override
    def media_position(self) -> int | None:
        """Position of current playing media in seconds."""
        if not self.currently_playing or self.currently_playing.progress_ms is None:
            return None
        return round(self.currently_playing.progress_ms / 1000)

    @property
    @override
    def media_position_updated_at(self) -> dt.datetime | None:
        """When was the position of the current playing media valid."""
        if not self.currently_playing:
            return None
        return self.coordinator.data.position_updated_at

    @property
    @ensure_item
    @override
    def media_image_url(self, item: Item) -> str | None:  # noqa: PLR0206
        """Return the media image URL."""
        if item.type == ItemType.EPISODE:
            if TYPE_CHECKING:
                assert isinstance(item, Episode)
            if item.images:
                return item.images[0].url
            if item.show.images:
                return item.show.images[0].url
            return None
        if TYPE_CHECKING:
            assert isinstance(item, Track)
        if not item.album.images:
            return None
        return item.album.images[0].url

    @property
    @ensure_item
    @override
    def media_title(self, item: Item) -> str:  # noqa: PLR0206
        """Return the media title."""
        return item.name

    @property
    @ensure_item
    @override
    def media_artist(self, item: Item) -> str:  # noqa: PLR0206
        """Return the media artist."""
        if item.type == ItemType.EPISODE:
            if TYPE_CHECKING:
                assert isinstance(item, Episode)
            return item.show.name

        if TYPE_CHECKING:
            assert isinstance(item, Track)
        return ", ".join(artist.name for artist in item.artists)

    @property
    @ensure_item
    @override
    def media_album_name(self, item: Item) -> str | None:  # noqa: PLR0206
        """Return the media album."""
        if item.type == ItemType.EPISODE:
            return None

        if TYPE_CHECKING:
            assert isinstance(item, Track)
        return item.album.name

    @property
    @ensure_item
    @override
    def media_track(self, item: Item) -> int | None:  # noqa: PLR0206
        """Track number of current playing media, music track only."""
        if item.type == ItemType.EPISODE:
            return None
        if TYPE_CHECKING:
            assert isinstance(item, Track)
        return item.track_number

    @property
    @override
    def media_playlist(self) -> str | None:
        """Title of Playlist currently playing."""
        if self.coordinator.data.dj_playlist:
            return "DJ"
        if self.coordinator.data.playlist is None:
            return None
        return self.coordinator.data.playlist.name

    @property
    @override
    def source(self) -> str | None:
        """Return the current playback device."""
        if not self.currently_playing:
            return None
        current = self.currently_playing.device
        return device_label(current, controllable(self.devices.data))

    @property
    @override
    def source_list(self) -> list[str] | None:
        """Return a list of source devices."""
        # Spotify returns the devices in no particular order. Sort them so an
        # unchanged set of devices does not read as a capability change.
        devices = (
            controllable(self.devices.data) if self.devices.last_update_success else []
        )
        labels = [device_label(device, devices) for device in devices]
        seen = {label.casefold() for label in labels} | {
            device.name.casefold() for device in devices
        }
        for name in self._wakeable_cast_names():
            if name.casefold() not in seen:
                labels.append(name)
                seen.add(name.casefold())
        return sorted(labels)

    @property
    @override
    def shuffle(self) -> bool | None:
        """Shuffling state."""
        if not self.currently_playing:
            return None
        return self.currently_playing.shuffle

    @property
    @override
    def repeat(self) -> RepeatMode | None:
        """Return current repeat mode."""
        if not self.currently_playing:
            return None
        return REPEAT_MODE_MAPPING_TO_HA.get(self.currently_playing.repeat_mode)

    @async_refresh_after
    @override
    async def async_set_volume_level(self, volume: float) -> None:
        """Set the volume level."""
        await self.coordinator.client.set_volume(int(volume * 100))

    @async_refresh_after
    @override
    async def async_media_play(self) -> None:
        """Start or resume playback."""
        await self.playback.resume()

    @async_refresh_after
    @override
    async def async_media_pause(self) -> None:
        """Pause playback."""
        await self.coordinator.client.pause_playback()

    @async_refresh_after
    @override
    async def async_media_previous_track(self) -> None:
        """Skip to previous track."""
        await self.coordinator.client.previous_track()

    @async_refresh_after
    @override
    async def async_media_next_track(self) -> None:
        """Skip to next track."""
        await self.coordinator.client.next_track()

    @async_refresh_after
    @override
    async def async_media_seek(self, position: float) -> None:
        """Send seek command."""
        await self.coordinator.client.seek_track(int(position * 1000))

    @async_refresh_after
    @override
    async def async_play_media(
        self, media_type: MediaType | str, media_id: str, **kwargs: Any
    ) -> None:
        """Play media."""
        media_type = media_type.removeprefix(MEDIA_PLAYER_PREFIX)

        enqueue: MediaPlayerEnqueue = kwargs.get(
            ATTR_MEDIA_ENQUEUE, MediaPlayerEnqueue.REPLACE
        )
        if enqueue == MediaPlayerEnqueue.NEXT:
            raise RequestError("queue_next_unsupported")

        kwargs = {}

        # Spotify can't handle URI's with query strings or anchors
        # Yet, they do generate those types of URI in their official clients.
        media_id = str(URL(media_id).with_query(None).with_fragment(None))

        if media_type in {MediaType.TRACK, MediaType.EPISODE, MediaType.MUSIC}:
            kwargs["uris"] = [media_id]
        elif media_type in PLAYABLE_MEDIA_TYPES:
            context_uri = media_id

            if media_type == MEDIA_TYPE_USER_SAVED_TRACKS:
                user_data = await self.coordinator.client.get_current_user()
                context_uri = f"spotify:user:{user_data.user_id}:collection"

            kwargs["context_uri"] = context_uri
        else:
            _LOGGER.error("Media type %s is not supported", media_type)
            return

        if enqueue == MediaPlayerEnqueue.ADD:
            if media_type not in {
                MediaType.TRACK,
                MediaType.EPISODE,
                MediaType.MUSIC,
            }:
                raise ValueError(
                    f"Media type {media_type} is not supported when enqueue is ADD"
                )
            await self.playback.enqueue(media_id)
            return

        await self.playback.start(**kwargs)

    @async_refresh_after
    @override
    async def async_select_source(self, source: str) -> None:
        """Select playback device."""
        await self.playback.transfer(source, play=False)

    @async_refresh_after
    @override
    async def async_set_shuffle(self, shuffle: bool) -> None:
        """Enable/Disable shuffle mode."""
        await self.coordinator.client.set_shuffle(state=shuffle)

    @async_refresh_after
    @override
    async def async_set_repeat(self, repeat: RepeatMode) -> None:
        """Set repeat mode."""
        if repeat not in REPEAT_MODE_MAPPING_TO_SPOTIFY:
            raise ValueError(f"Unsupported repeat mode: {repeat}")
        await self.coordinator.client.set_repeat(REPEAT_MODE_MAPPING_TO_SPOTIFY[repeat])

    @override
    async def async_browse_media(
        self,
        media_content_type: MediaType | str | None = None,
        media_content_id: str | None = None,
    ) -> BrowseMedia:
        """Implement the websocket media browsing helper."""

        try:
            result = await async_browse_media_internal(
                self.hass,
                self.coordinator.client,
                media_content_type,
                media_content_id,
            )
        except RequestError as err:
            raise BrowseError(
                translation_domain=DOMAIN, translation_key=err.reason
            ) from None
        if MediaPlayerEntityFeature.PLAY_MEDIA not in self.supported_features:
            result.can_play = False
            for item in result.children or []:
                item.can_play = False
        return result

    @override
    async def async_search_media(self, query: SearchMediaQuery) -> SearchMedia:
        """Return playable catalog results to the native Home Assistant media browser."""
        types = [
            kind
            for kind in SEARCH_TYPES
            if (not query.media_content_type or query.media_content_type == kind)
            and (
                not query.media_filter_classes
                or MediaClass(kind) in query.media_filter_classes
            )
        ]
        if not types or not query.search_query.strip():
            return SearchMedia(result=[])
        try:
            items = await self.playback.client.search_catalog(
                query.search_query.strip(), types, 5
            )
        except RequestError as err:
            raise SearchError(
                translation_domain=DOMAIN, translation_key=err.reason
            ) from None
        return SearchMedia(
            result=[
                BrowseMedia(
                    title=f"{item['title']} · {', '.join(item['artists'])}"
                    if item["artists"]
                    else item["title"],
                    media_class=MediaClass(item["type"]),
                    media_content_type=item["type"],
                    media_content_id=item["uri"],
                    can_play=MediaPlayerEntityFeature.PLAY_MEDIA
                    in self.supported_features,
                    can_expand=item["type"] != "track",
                    thumbnail=item["artwork"],
                )
                for item in items
            ]
        )

    @callback
    def _handle_devices_update(self) -> None:
        """Handle updated data from the coordinator."""
        if not self.enabled:
            return
        self.async_write_ha_state()

    @override
    async def async_added_to_hass(self) -> None:
        """When entity is added to hass."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.devices.async_add_listener(self._handle_devices_update)
        )
