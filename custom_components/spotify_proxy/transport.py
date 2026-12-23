"""Dedicated HTTP transport for Spotify Proxy."""

from collections.abc import Callable, Mapping
import json
from ssl import SSLError
from time import monotonic
from typing import Any

import aiohttp
from aiohttp_socks import (
    ProxyConnectionError,
    ProxyConnector,
    ProxyError,
    ProxyTimeoutError,
    ProxyType,
)

from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN

API_HOST = "api.spotify.com"
PROFILE_URL = f"https://{API_HOST}/v1/me"
TOKEN_URL = "https://accounts.spotify.com/api/token"

DEFAULTS = {
    "proxy_enabled": True,
    "proxy_type": "socks5",
    "proxy_host": "192.168.100.67",
    "proxy_port": 10808,
    "remote_dns": True,
    "proxy_username": "",
    "proxy_password": "",
    "timeout": 15,
}


class RequestError(HomeAssistantError):
    """A Spotify or proxy error with a fixed, safe message key."""

    def __init__(self, reason: str, *, retry_after: float | None = None) -> None:
        """Keep server-supplied text and request data out of errors."""
        super().__init__(reason, translation_domain=DOMAIN, translation_key=reason)
        self.reason = reason
        self.retry_after = retry_after


async def error_data(response: aiohttp.ClientResponse) -> dict:
    """Read a small error response without retaining it in exceptions."""
    try:
        chunks = bytearray()
        async for chunk in response.content.iter_chunked(4096):
            chunks.extend(chunk)
            if len(chunks) > 16384:
                return {}
        result = json.loads(chunks)
    except ValueError:
        return {}
    return result if isinstance(result, dict) else {}


def forbidden_reason(body: dict) -> str:
    """Interpret known 403 reasons from Spotify's response."""
    error = body.get("error")
    if not isinstance(error, dict):
        error = body
    detail = f"{error.get('reason', '')} {error.get('message', '')}".lower()
    detail = detail.replace("_", " ").replace("-", " ")
    if any(
        word in detail
        for word in (
            "premium required",
            "requires premium",
            "premium account",
            "premium users",
            "premium subscription",
        )
    ):
        return "premium_required"
    if any(
        word in detail
        for word in (
            "country restriction",
            "market restriction",
            "geographic",
            "region restriction",
            "geo restricted",
            "not available in your country",
            "not available in your region",
            "not available in your market",
        )
    ):
        return "region_restricted"
    return "spotify_forbidden"


def create_session(
    settings: Mapping[str, Any], *, on_unauthorized: Callable[[], None] | None = None
) -> aiohttp.ClientSession:
    """Create a session that routes every connection through one connector."""
    enabled = settings["proxy_enabled"]
    connector = None
    if enabled:
        socks = settings["proxy_type"] == "socks5"
        connector = ProxyConnector(
            host=settings["proxy_host"],
            port=settings["proxy_port"],
            proxy_type=ProxyType.SOCKS5 if socks else ProxyType.HTTP,
            username=settings["proxy_username"] or None,
            password=settings["proxy_password"] or None,
            rdns=settings["remote_dns"] if socks else None,
        )

    retry_at = 0.0

    async def request(
        req: aiohttp.ClientRequest, handler: aiohttp.ClientHandlerType
    ) -> aiohttp.ClientResponse:
        nonlocal retry_at
        if req.url.scheme != "https":
            raise RequestError("connection_error")
        api = req.url.host == API_HOST
        if api and (remaining := retry_at - monotonic()) > 0:
            raise RequestError("rate_limited", retry_after=remaining)
        try:
            response = await handler(req)
            if api and response.status == 403:
                reason = forbidden_reason(await error_data(response))
                response.release()
                raise RequestError(reason)
            if api and response.status < 300:
                await response.read()
        except ProxyError as err:
            if err.error_code == 407 or "auth" in str(err).lower():
                raise RequestError("proxy_auth_failed") from None
            raise RequestError("proxy_connection_failed") from None
        except (aiohttp.ClientSSLError, SSLError):
            raise RequestError("tls_failed") from None
        except (
            ProxyConnectionError,
            ProxyTimeoutError,
            aiohttp.ClientError,
            TimeoutError,
            OSError,
        ):
            raise RequestError(
                "proxy_connection_failed" if enabled else "connection_error"
            ) from None
        if 300 <= response.status < 400:
            response.release()
            raise RequestError("unexpected_response")
        if response.status == 429:
            value = response.headers.get("Retry-After", "")
            delay = (
                max(1, int(value))
                if value.isascii() and value.isdecimal() and len(value) <= 9
                else 30
            )
            if api:
                retry_at = max(retry_at, monotonic() + delay)
            response.release()
            raise RequestError("rate_limited", retry_after=delay)
        if api and response.status == 401 and "Authorization" in req.headers:
            response.release()
            if on_unauthorized is not None:
                on_unauthorized()
            raise RequestError("token_expired")
        if api and 400 <= response.status < 500 and response.status not in (401, 404):
            response.release()
            raise RequestError("unexpected_response")
        if response.status >= 500:
            response.release()
            raise RequestError("unexpected_response")
        return response

    timeout = settings["timeout"]
    return aiohttp.ClientSession(
        connector=connector,
        timeout=aiohttp.ClientTimeout(
            total=timeout, sock_connect=timeout, ceil_threshold=26
        ),
        cookie_jar=aiohttp.DummyCookieJar(),
        trust_env=False,
        middlewares=(request,),
    )


async def async_test_connection(settings: Mapping[str, Any]) -> None:
    """Probe both Spotify hosts without disclosing account credentials."""
    try:
        async with create_session(settings) as session:
            async with session.get(PROFILE_URL) as response:
                if response.status != 401:
                    raise RequestError("unexpected_response")
            async with session.post(
                TOKEN_URL, data={"grant_type": "authorization_code"}
            ) as response:
                if response.status not in (400, 401):
                    reason = (
                        forbidden_reason(await error_data(response))
                        if response.status == 403
                        else "unexpected_response"
                    )
                    raise RequestError(reason)
    except (aiohttp.ClientError, TimeoutError):
        raise RequestError(
            "proxy_connection_failed"
            if settings["proxy_enabled"]
            else "connection_error"
        ) from None


def settings_for(options: Mapping[str, Any]) -> dict[str, Any]:
    """Return saved transport settings with defaults for missing fields."""
    return {key: options.get(key, value) for key, value in DEFAULTS.items()}
