"""First-party PKCE Cast authorization and spclient device-auth helper."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
import hashlib
import json
import logging
import secrets
import time
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from aiohttp import ClientError, ClientSession

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import (
    CAST_CLIENT_ID,
    CAST_REDIRECT_URI,
    CAST_SCOPES,
    CAST_TOKEN,
    DEVICE_AUTH_URL,
)
from .transport import TOKEN_URL, RequestError

_LOGGER = logging.getLogger(__name__)
AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
TOKEN_REFRESH_MARGIN_SECONDS = 60


@dataclass(frozen=True)
class PkceChallenge:
    """PKCE challenge state for one Cast authorization attempt."""

    code_verifier: str
    code_challenge: str
    state: str
    authorize_url: str


def create_pkce_challenge() -> PkceChallenge:
    """Generate a fresh S256 PKCE verifier, challenge, state, and authorize URL."""
    code_verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    state = secrets.token_urlsafe(24)
    query = urlencode(
        {
            "client_id": CAST_CLIENT_ID,
            "response_type": "code",
            "redirect_uri": CAST_REDIRECT_URI,
            "code_challenge_method": "S256",
            "code_challenge": code_challenge,
            "state": state,
            "scope": " ".join(CAST_SCOPES),
            "show_dialog": "true",
        }
    )
    return PkceChallenge(
        code_verifier=code_verifier,
        code_challenge=code_challenge,
        state=state,
        authorize_url=f"{AUTHORIZE_URL}?{query}",
    )


def parse_callback(raw_input: str, expected_state: str) -> str:
    """Extract and validate the OAuth authorization code from a pasted redirect URL."""
    cleaned = (raw_input or "").strip()
    if not cleaned:
        raise RequestError("invalid_cast_callback")

    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        raise RequestError("invalid_cast_callback") from None
    if not parsed.scheme or not parsed.query:
        raise RequestError("invalid_cast_callback")

    params = parse_qs(parsed.query, keep_blank_values=False)
    if error := params.get("error"):
        if error[0] == "access_denied":
            raise RequestError("authorization_denied")
        raise RequestError("cast_auth_failed")

    state_values = params.get("state")
    code_values = params.get("code")
    if (
        not state_values
        or not code_values
        or not secrets.compare_digest(
            state_values[0].encode("utf-8"), expected_state.encode("utf-8")
        )
        or not code_values[0].strip()
    ):
        raise RequestError("invalid_cast_callback")

    return code_values[0].strip()


async def _parse_json_object(response: Any, error_key: str) -> dict[str, Any]:
    """Read a JSON object response safely without leaking upstream content."""
    try:
        payload = await response.json(content_type=None)
    except (ValueError, ClientError) as err:
        _LOGGER.warning(
            "Cast JSON response parse failed (%s, content_type=%s)",
            type(err).__name__,
            getattr(response, "content_type", None),
        )
        raise RequestError(error_key) from None
    if not isinstance(payload, dict):
        _LOGGER.warning("Cast JSON response was not an object")
        raise RequestError(error_key)
    return payload


async def async_exchange_code(
    session: ClientSession, code: str, code_verifier: str
) -> dict[str, Any]:
    """Exchange a PKCE authorization code for a refreshable desktop token bundle."""
    try:
        async with session.post(
            TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "client_id": CAST_CLIENT_ID,
                "code": code,
                "redirect_uri": CAST_REDIRECT_URI,
                "code_verifier": code_verifier,
            },
        ) as response:
            if response.status in (400, 401):
                raise RequestError("cast_auth_failed")
            if response.status != 200:
                raise RequestError("unexpected_response")
            payload = await _parse_json_object(response, "cast_auth_failed")
    except RequestError:
        raise
    except (ClientError, TimeoutError):
        raise RequestError("connection_error") from None

    access_token = payload.get("access_token")
    refresh_token = payload.get("refresh_token")
    expires_in = payload.get("expires_in", 3600)
    if (
        not isinstance(access_token, str)
        or not access_token
        or not isinstance(refresh_token, str)
        or not refresh_token
    ):
        raise RequestError("cast_auth_failed")
    try:
        ttl = max(60, int(expires_in))
    except (TypeError, ValueError):
        ttl = 3600

    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_at": time.time() + ttl,
        "client_id": CAST_CLIENT_ID,
    }


class CastAuthManager:
    """Manage the optional Cast PKCE token and mint spclient receiver tokens."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        session: ClientSession,
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._session = session
        self._refresh_lock = asyncio.Lock()

    @property
    def configured(self) -> bool:
        """Return whether a Cast token bundle is stored on the config entry."""
        token = self._entry.data.get(CAST_TOKEN)
        return (
            isinstance(token, dict)
            and isinstance(token.get("access_token"), str)
            and bool(token["access_token"])
            and isinstance(token.get("refresh_token"), str)
            and bool(token["refresh_token"])
        )

    async def async_get_access_token(self) -> str:
        """Return a valid desktop access token, refreshing through the proxy if needed."""
        if not self.configured:
            raise RequestError("cast_auth_required")

        token = self._entry.data[CAST_TOKEN]
        if float(token.get("expires_at", 0)) - time.time() > TOKEN_REFRESH_MARGIN_SECONDS:
            return token["access_token"]

        async with self._refresh_lock:
            token = self._entry.data.get(CAST_TOKEN)
            if not isinstance(token, dict) or not token.get("refresh_token"):
                raise RequestError("cast_auth_required")
            if (
                float(token.get("expires_at", 0)) - time.time()
                > TOKEN_REFRESH_MARGIN_SECONDS
            ):
                return token["access_token"]
            updated = await self._async_refresh(token)
            self._hass.config_entries.async_update_entry(
                self._entry,
                data={**self._entry.data, CAST_TOKEN: updated},
            )
            return updated["access_token"]

    async def _async_refresh(self, token: dict[str, Any]) -> dict[str, Any]:
        """Refresh the desktop OAuth token through the dedicated proxied session."""
        client_id = token.get("client_id") or CAST_CLIENT_ID
        try:
            async with self._session.post(
                TOKEN_URL,
                data={
                    "grant_type": "refresh_token",
                    "client_id": client_id,
                    "refresh_token": token["refresh_token"],
                },
            ) as response:
                if response.status in (400, 401):
                    raise RequestError("cast_auth_required")
                if response.status != 200:
                    raise RequestError("unexpected_response")
                payload = await _parse_json_object(response, "cast_auth_required")
        except RequestError:
            raise
        except (ClientError, TimeoutError):
            raise RequestError("connection_error") from None

        access_token = payload.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise RequestError("cast_auth_required")
        try:
            ttl = max(60, int(payload.get("expires_in", 3600)))
        except (TypeError, ValueError):
            ttl = 3600

        return {
            "access_token": access_token,
            "refresh_token": payload.get("refresh_token") or token["refresh_token"],
            "expires_at": time.time() + ttl,
            "client_id": client_id,
        }

    async def async_get_device_auth_token(
        self, client_id: str, device_id: str
    ) -> dict[str, Any]:
        """Request a per-device Cast receiver credential payload from spclient."""
        access_token = await self.async_get_access_token()
        try:
            async with self._session.post(
                DEVICE_AUTH_URL,
                headers={
                    "authorization": f"Bearer {access_token}",
                    "content-type": "text/plain;charset=UTF-8",
                },
                data=json.dumps({"clientId": client_id, "deviceId": device_id}),
            ) as response:
                if response.status in (401, 403):
                    _LOGGER.warning("Cast device-auth rejected with HTTP %s", response.status)
                    raise RequestError("cast_auth_required")
                if response.status != 200:
                    _LOGGER.warning("Cast device-auth failed with HTTP %s", response.status)
                    raise RequestError("cast_wake_failed")
                return await _parse_json_object(response, "cast_wake_failed")
        except RequestError:
            raise
        except (ClientError, TimeoutError):
            raise RequestError("connection_error") from None
