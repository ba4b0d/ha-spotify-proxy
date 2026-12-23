"""Spotify Web API endpoints used by actions and the media player."""

import json
import re
from typing import Any

from spotifyaio import SpotifyClient, SpotifyNotFoundError
from yarl import URL

from .transport import RequestError

SEARCH_TYPES = ("track", "artist", "album", "playlist")
ITEM_TYPES = {"track", "episode"}
CONTEXT_TYPES = {"album", "artist", "playlist", "show"}
URI_PATTERN = re.compile(r"spotify:([a-z]+):([A-Za-z0-9]{22})")


def spotify_uri(value: str) -> tuple[str, str]:
    """Accept an official share URL or a Spotify URI."""
    value = value.strip()
    if value.startswith("https://"):
        url = URL(value)
        parts = url.path.strip("/").split("/")
        if url.host == "open.spotify.com" and len(parts) == 2:
            value = f"spotify:{parts[0]}:{parts[1]}"
    if (match := URI_PATTERN.fullmatch(value)) and match[
        1
    ] in ITEM_TYPES | CONTEXT_TYPES:
        return match[1], value
    raise RequestError("invalid_spotify_uri")


def catalog_item(item: Any) -> dict[str, Any] | None:
    """Return display and playback metadata from either catalog tier."""
    if not isinstance(item, dict):
        return None
    try:
        kind, uri = spotify_uri(item.get("uri") or "")
    except (RequestError, TypeError, AttributeError):
        return None
    album = item.get("album") or {}
    show = item.get("show") or {}
    images = item.get("images") or album.get("images") or show.get("images") or []
    artist_names = [
        artist["name"]
        for artist in item.get("artists") or []
        if isinstance(artist, dict) and isinstance(artist.get("name"), str)
    ]
    artwork = next(
        (
            image["url"]
            for image in images
            if isinstance(image, dict)
            and isinstance(image.get("url"), str)
            and image["url"].startswith("https://")
        ),
        None,
    )
    return {
        "uri": uri,
        "type": kind,
        "title": item.get("name") or uri,
        "artists": artist_names,
        "album": album.get("name"),
        "owner": (item.get("owner") or {}).get("display_name"),
        "duration_ms": item.get("duration_ms"),
        "artwork": artwork,
    }


class SpotifyProxyClient(SpotifyClient):
    """Reuse spotifyaio's proxied session and OAuth refresh for every endpoint."""

    async def _get_json(self, path: str, params: dict | None = None) -> dict:
        raw = await self._get(path, params)
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            raise RequestError("unexpected_response") from None
        if not isinstance(data, dict):
            raise RequestError("unexpected_response")
        return data

    async def search_catalog(
        self, query: str, types: list[str], limit: int
    ) -> list[dict]:
        """Search public catalog metadata while tolerating omitted tier-specific fields."""
        result = await self._get_json(
            "v1/search", {"q": query, "type": ",".join(types), "limit": limit}
        )
        return [
            mapped
            for kind in types
            for item in (result.get(f"{kind}s") or {}).get("items", [])
            if (mapped := catalog_item(item)) is not None
        ]

    async def get_playback_queue(self) -> dict:
        """Read the public queue for the current player."""
        try:
            result = await self._get_json("v1/me/player/queue")
        except SpotifyNotFoundError:
            raise RequestError("no_playback_device") from None
        return {
            "currently_playing": catalog_item(result.get("currently_playing")),
            "queue": [
                mapped
                for item in result.get("queue") or []
                if (mapped := catalog_item(item)) is not None
            ],
        }

    async def transfer_to(self, device_id: str, *, play: bool) -> None:
        """Transfer context and optionally start playback on a Connect device."""
        await self._put("v1/me/player", {"device_ids": [device_id], "play": play})

    async def resume_on(self, device_id: str) -> None:
        """Resume without resetting playback position."""
        await self._put("v1/me/player/play", params={"device_id": device_id})
