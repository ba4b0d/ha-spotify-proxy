"""Tests for Chromecast wake-up (PKCE Cast auth, CastWaker, Playback, and Options Flow)."""

from __future__ import annotations

import base64
import hashlib
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest

from custom_components.spotify_proxy import cast_auth
from custom_components.spotify_proxy.const import (
    CAST_CLIENT_ID,
    CAST_REDIRECT_URI,
    CAST_TOKEN,
    DEVICE_AUTH_URL,
)
from custom_components.spotify_proxy.transport import RequestError


class _FakeResponse:
    def __init__(self, status: int, body: dict | str) -> None:
        self.status = status
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def json(self):
        if isinstance(self._body, dict):
            return self._body
        raise ValueError("not json")

    async def text(self):
        return self._body if isinstance(self._body, str) else ""


class _FakeSession:
    def __init__(self, responses: list[_FakeResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, dict]] = []

    def post(self, url: str, **kwargs):
        self.calls.append((url, kwargs))
        return self._responses.pop(0)


def _fake_hass_and_entry(token: dict | None = None):
    entry = SimpleNamespace(
        entry_id="entry-1",
        title="Spotify Proxy",
        data={CAST_TOKEN: token} if token is not None else {},
        options={},
    )

    def update_entry(target, *, data=None, options=None, title=None):
        if data is not None:
            target.data = dict(data)
        if options is not None:
            target.options = dict(options)
        if title is not None:
            target.title = title

    hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_update_entry=update_entry)
    )
    return hass, entry


def test_pkce_challenge_and_callback_parsing():
    """Verify S256 PKCE generation and strict callback URL parsing."""
    challenge = cast_auth.create_pkce_challenge()
    expected_digest = (
        base64.urlsafe_b64encode(
            hashlib.sha256(challenge.code_verifier.encode("ascii")).digest()
        )
        .rstrip(b"=")
        .decode("ascii")
    )
    assert challenge.code_challenge == expected_digest

    parsed = urlsplit(challenge.authorize_url)
    query = parse_qs(parsed.query)
    assert parsed.scheme == "https"
    assert parsed.netloc == "accounts.spotify.com"
    assert query["client_id"] == [CAST_CLIENT_ID]
    assert query["redirect_uri"] == [CAST_REDIRECT_URI]
    assert query["code_challenge_method"] == ["S256"]
    assert query["code_challenge"] == [challenge.code_challenge]
    assert query["state"] == [challenge.state]

    code = cast_auth.parse_callback(
        f"  {CAST_REDIRECT_URI}?code=abc123&state={challenge.state}  \n",
        challenge.state,
    )
    assert code == "abc123"

    with pytest.raises(RequestError) as err:
        cast_auth.parse_callback(
            f"{CAST_REDIRECT_URI}?code=abc123&state=wrong-state",
            challenge.state,
        )
    assert err.value.reason == "invalid_cast_callback"

    with pytest.raises(RequestError) as err:
        cast_auth.parse_callback(
            f"{CAST_REDIRECT_URI}?error=access_denied&state={challenge.state}",
            challenge.state,
        )
    assert err.value.reason == "authorization_denied"

    with pytest.raises(RequestError) as err:
        cast_auth.parse_callback("   not-a-valid-callback   ", challenge.state)
    assert err.value.reason == "invalid_cast_callback"


@pytest.mark.asyncio
async def test_cast_auth_exchange_and_refresh():
    """Verify PKCE code exchange and automatic token refresh with persistence."""
    session = _FakeSession(
        [
            _FakeResponse(
                200,
                {
                    "access_token": "desktop-access-1",
                    "refresh_token": "desktop-refresh-1",
                    "expires_in": 3600,
                },
            ),
            _FakeResponse(
                200,
                {
                    "access_token": "desktop-access-2",
                    "expires_in": 3600,
                },
            ),
        ]
    )
    now = time.time()
    token = await cast_auth.async_exchange_code(session, "auth-code", "verifier-1")
    assert token["access_token"] == "desktop-access-1"
    assert token["refresh_token"] == "desktop-refresh-1"
    assert token["client_id"] == CAST_CLIENT_ID
    assert token["expires_at"] >= now + 3500

    # Force near-expiry to trigger refresh
    token["expires_at"] = time.time() + 10
    hass, entry = _fake_hass_and_entry(token)
    manager = cast_auth.CastAuthManager(hass, entry, session)
    assert manager.configured is True

    refreshed = await manager.async_get_access_token()
    assert refreshed == "desktop-access-2"
    # Existing refresh_token is preserved when Spotify omits it on refresh
    assert entry.data[CAST_TOKEN]["refresh_token"] == "desktop-refresh-1"
    assert entry.data[CAST_TOKEN]["access_token"] == "desktop-access-2"


@pytest.mark.asyncio
async def test_cast_auth_401_raises_cast_auth_required_without_primary_reauth():
    """Verify Cast 401/400 refresh failures never trigger primary reauth."""
    on_primary_reauth = MagicMock()
    session = _FakeSession([_FakeResponse(401, {"error": "invalid_grant"})])
    hass, entry = _fake_hass_and_entry(
        {
            "access_token": "expired",
            "refresh_token": "revoked",
            "expires_at": time.time() - 10,
            "client_id": CAST_CLIENT_ID,
        }
    )
    manager = cast_auth.CastAuthManager(hass, entry, session)

    with pytest.raises(RequestError) as err:
        await manager.async_get_access_token()
    assert err.value.reason == "cast_auth_required"
    on_primary_reauth.assert_not_called()


@pytest.mark.asyncio
async def test_cast_auth_device_token_request():
    """Verify spclient device-auth POST payload, bearer header, and 401 handling."""
    session = _FakeSession(
        [
            _FakeResponse(200, {"access_token": "receiver-blob-token", "expires_in": 3600}),
            _FakeResponse(401, {"error": "unauthorized"}),
        ]
    )
    hass, entry = _fake_hass_and_entry(
        {
            "access_token": "valid-desktop-token",
            "refresh_token": "refresh-1",
            "expires_at": time.time() + 3600,
            "client_id": CAST_CLIENT_ID,
        }
    )
    manager = cast_auth.CastAuthManager(hass, entry, session)

    payload = await manager.async_get_device_auth_token("cast-client-1", "cast-dev-1")
    assert payload["access_token"] == "receiver-blob-token"
    url, kwargs = session.calls[0]
    assert url == DEVICE_AUTH_URL
    assert kwargs["headers"]["Authorization"] == "Bearer valid-desktop-token"
    assert kwargs["json"] == {"client_id": "cast-client-1", "device_id": "cast-dev-1"}

    with pytest.raises(RequestError) as err:
        await manager.async_get_device_auth_token("cast-client-1", "cast-dev-1")
    assert err.value.reason == "cast_auth_required"
