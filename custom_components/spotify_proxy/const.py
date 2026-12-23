"""Define constants for the Spotify integration."""

import logging

from homeassistant.components.media_player import MediaType

DOMAIN = "spotify_proxy"
DEFAULT_DEVICE = "default_device"
CAST_TOKEN = "cast_token"

CAST_CLIENT_ID = "65b708073fc0480ea92a077233ca87bd"
CAST_REDIRECT_URI = "http://127.0.0.1:5588/login"
CAST_SCOPES = (
    "streaming",
    "app-remote-control",
    "user-read-playback-state",
    "user-modify-playback-state",
)
SPCLIENT_HOST = "spclient.wg.spotify.com"
DEVICE_AUTH_URL = f"https://{SPCLIENT_HOST}/device-auth/v1/refresh"

LOGGER = logging.getLogger(__package__)

SPOTIFY_SCOPES = [
    # Needed to be able to control playback
    "user-modify-playback-state",
    # Needed in order to read available devices
    "user-read-playback-state",
    # Needed to determine if the user has Spotify Premium
    "user-read-private",
    # Needed for media browsing
    "playlist-read-private",
    "playlist-read-collaborative",
    "user-library-read",
    "user-top-read",
    "user-read-playback-position",
    "user-read-recently-played",
    "user-follow-read",
]

MEDIA_PLAYER_PREFIX = "spotify://"
MEDIA_TYPE_SHOW = "show"
MEDIA_TYPE_USER_SAVED_TRACKS = "current_user_saved_tracks"

PLAYABLE_MEDIA_TYPES = [
    MediaType.PLAYLIST,
    MediaType.ALBUM,
    MediaType.ARTIST,
    MediaType.EPISODE,
    MEDIA_TYPE_SHOW,
    MediaType.TRACK,
    MEDIA_TYPE_USER_SAVED_TRACKS,
]
