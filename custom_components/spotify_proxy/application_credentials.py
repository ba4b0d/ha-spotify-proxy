"""Home Assistant Application Credentials support for Spotify Proxy."""

import aiohttp

from homeassistant.components.application_credentials import (
    AuthImplementation,
    AuthorizationServer,
    ClientCredential,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.oauth2 import client_auth

from .const import DOMAIN
from .transport import TOKEN_URL, RequestError, error_data, forbidden_reason

SERVER = AuthorizationServer(
    authorize_url="https://accounts.spotify.com/authorize",
    token_url=TOKEN_URL,
)


class SpotifyOAuthImplementation(AuthImplementation):
    """Retain Home Assistant's callback and send token requests on our session."""

    token_auth_method = "client_secret_basic"
    session: aiohttp.ClientSession | None = None

    @property
    def service_domain(self) -> str:
        """Return the integration domain."""
        return DOMAIN

    async def _token_request(self, data: dict) -> dict:
        """Exchange or refresh a token through the bound transport."""
        if self.session is None:
            raise RequestError("connection_error")

        body, headers = client_auth(
            data, self.client_id, self.client_secret, self.token_auth_method
        )
        try:
            async with self.session.post(
                self.token_url, data=body, headers=headers, allow_redirects=False
            ) as response:
                if response.status != 200:
                    payload = await error_data(response)
                    if response.status == 403:
                        raise RequestError(forbidden_reason(payload))
                    error = payload.get("error")
                    detail = str(payload.get("error_description", "")).lower()
                    if "redirect" in detail and "uri" in detail:
                        raise RequestError("invalid_redirect_uri")
                    if error == "invalid_client" or response.status == 401:
                        raise RequestError("invalid_credentials")
                    if error == "invalid_grant":
                        if data["grant_type"] == "refresh_token":
                            raise ConfigEntryAuthFailed(
                                translation_domain=DOMAIN,
                                translation_key="token_expired",
                            )
                        raise RequestError("authorization_expired")
                    raise RequestError("oauth_token_failed")

                token = await response.json()
                if not isinstance(token, dict):
                    raise RequestError("oauth_token_failed")
                if (
                    not isinstance(token.get("access_token"), str)
                    or not token["access_token"]
                ):
                    raise RequestError("oauth_token_failed")
                token["expires_in"] = int(token["expires_in"])
                if token["expires_in"] <= 0 or token["expires_in"] > 86400:
                    raise RequestError("oauth_token_failed")
                if data["grant_type"] == "authorization_code" and not token.get(
                    "refresh_token"
                ):
                    raise RequestError("oauth_token_failed")
                if "scope" in token and not isinstance(token["scope"], str):
                    raise RequestError("oauth_token_failed")
                return token
        except (aiohttp.ClientError, TimeoutError):
            raise RequestError("connection_error") from None
        except (KeyError, TypeError, ValueError, OverflowError):
            raise RequestError("oauth_token_failed") from None


async def async_get_auth_implementation(
    hass: HomeAssistant, auth_domain: str, credential: ClientCredential
) -> SpotifyOAuthImplementation:
    """Return a fresh implementation for the flow or config entry."""
    return SpotifyOAuthImplementation(hass, auth_domain, credential, SERVER)
