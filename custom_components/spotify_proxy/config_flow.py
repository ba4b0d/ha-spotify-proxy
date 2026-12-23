"""Configuration, proxy options and Spotify authorization flows."""

from __future__ import annotations

from collections.abc import Mapping
from ipaddress import ip_address
import logging
import re
from typing import Any

import probatio
from spotifyaio import SpotifyClient, SpotifyError
from yarl import URL

from homeassistant.config_entries import (
    SOURCE_REAUTH,
    SOURCE_RECONFIGURE,
    ConfigEntry,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_ACCESS_TOKEN, CONF_NAME, CONF_TOKEN
from homeassistant.core import callback
from homeassistant.helpers import config_entry_oauth2_flow, selector

from .application_credentials import SpotifyOAuthImplementation
from .cast_auth import (
    PkceChallenge,
    async_exchange_code,
    create_pkce_challenge,
    parse_callback,
)
from .const import CAST_TOKEN, DEFAULT_DEVICE, DOMAIN, SPOTIFY_SCOPES
from .transport import (
    DEFAULTS,
    RequestError,
    async_test_connection,
    create_session,
    settings_for,
)

_LOGGER = logging.getLogger(__name__)


def proxy_schema(values: Mapping[str, Any]) -> probatio.Schema:
    """Build the setup and options form without pre-filling the password."""
    return probatio.Schema(
        {
            probatio.Required(CONF_NAME, default=values[CONF_NAME]): str,
            probatio.Optional(
                DEFAULT_DEVICE, default=values.get(DEFAULT_DEVICE, "")
            ): str,
            probatio.Required("proxy_enabled", default=values["proxy_enabled"]): bool,
            probatio.Required("proxy_type", default=values["proxy_type"]): probatio.In(
                {"socks5": "SOCKS5", "http": "HTTP"}
            ),
            probatio.Required("proxy_host", default=values["proxy_host"]): str,
            probatio.Required("proxy_port", default=values["proxy_port"]): probatio.All(
                probatio.Coerce(int), probatio.Range(min=1, max=65535)
            ),
            probatio.Required("remote_dns", default=values["remote_dns"]): bool,
            probatio.Optional("proxy_username", default=values["proxy_username"]): str,
            probatio.Optional(probatio.Secret("proxy_password")): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
            ),
            probatio.Optional("clear_proxy_password", default=False): bool,
            probatio.Required("timeout", default=values["timeout"]): probatio.All(
                probatio.Coerce(int), probatio.Range(min=1, max=25)
            ),
            probatio.Optional("test_connection", default=True): bool,
        }
    )


async def async_validate_input(
    user_input: dict[str, Any], current_password: str = ""
) -> dict[str, Any]:
    """Normalize proxy settings and optionally check both endpoints."""
    settings = settings_for(user_input)
    host = settings["proxy_host"].strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        ip_address(host)
    except ValueError:
        if len(host) > 253 or not all(
            re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
            for label in host.removesuffix(".").split(".")
        ):
            raise RequestError("invalid_proxy_host") from None
    settings["proxy_host"] = host
    settings[CONF_NAME] = user_input[CONF_NAME].strip()
    settings[DEFAULT_DEVICE] = user_input.get(DEFAULT_DEVICE, "").strip()
    if not settings[CONF_NAME]:
        raise RequestError("invalid_name")
    if user_input.get("clear_proxy_password"):
        settings["proxy_password"] = ""
    elif not settings["proxy_password"]:
        settings["proxy_password"] = current_password
    if (
        settings["proxy_enabled"]
        and settings["proxy_password"]
        and not settings["proxy_username"]
    ):
        raise RequestError("proxy_username_required")
    if user_input.get("test_connection", True):
        await async_test_connection(settings)
    return settings


class SpotifyFlowHandler(
    config_entry_oauth2_flow.AbstractOAuth2FlowHandler, domain=DOMAIN
):
    """Configure the proxy before starting Home Assistant's OAuth flow."""

    DOMAIN = DOMAIN
    VERSION = 1

    @property
    def logger(self) -> logging.Logger:
        """Return the flow logger."""
        return _LOGGER

    @property
    def extra_authorize_data(self) -> dict[str, str]:
        """Request the official Spotify integration's scopes."""
        return {"scope": " ".join(SPOTIFY_SCOPES), "show_dialog": "true"}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> SpotifyOptionsFlow:
        """Return the proxy options flow."""
        return SpotifyOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose and test proxy settings before OAuth."""
        values = {**DEFAULTS, CONF_NAME: "Spotify Proxy"}
        errors: dict[str, str] = {}
        if user_input is not None:
            values.update(user_input)
            try:
                self._settings = await async_validate_input(user_input)
            except RequestError as err:
                errors["base"] = err.reason
            else:
                return await self.async_step_pick_implementation()
        return self.async_show_form(
            step_id="user", data_schema=proxy_schema(values), errors=errors
        )

    async def async_generate_authorize_url(self) -> str:
        """Check that the Home Assistant callback is suitable for Spotify."""
        url = await super().async_generate_authorize_url()
        redirect = URL(URL(url).query["redirect_uri"])
        if redirect.scheme != "https" and (
            redirect.scheme != "http" or redirect.host not in ("127.0.0.1", "::1")
        ):
            raise RequestError("invalid_redirect_uri")
        return url

    async def async_step_auth(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Continue the official browser-based authorization."""
        try:
            return await super().async_step_auth(user_input)
        except RequestError as err:
            return self.async_abort(reason=err.reason)

    async def async_step_creation(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Bind a temporary session for token exchange and profile lookup."""
        if not isinstance(self.flow_impl, SpotifyOAuthImplementation):
            return self.async_abort(reason="oauth_error")
        if self.source == SOURCE_REAUTH:
            self._settings = settings_for(self._get_reauth_entry().options)
        elif self.source == SOURCE_RECONFIGURE:
            self._settings = settings_for(self._get_reconfigure_entry().options)

        try:
            async with create_session(self._settings) as session:
                self.flow_impl.session = session
                return await super().async_step_creation(user_input)
        except RequestError as err:
            return self.async_abort(reason=err.reason)
        finally:
            self.flow_impl.session = None

    async def async_step_authorize_rejected(
        self, data: None = None
    ) -> ConfigFlowResult:
        """Show a fixed message when the browser returns an OAuth error."""
        return self.async_abort(reason="authorization_denied")

    async def async_oauth_create_entry(self, data: dict[str, Any]) -> ConfigFlowResult:
        """Read the account via the same proxy before saving credentials."""
        implementation = self.flow_impl
        assert isinstance(implementation, SpotifyOAuthImplementation)
        assert implementation.session is not None
        token = data[CONF_TOKEN]
        if not set(token.get("scope", "").split()).issuperset(SPOTIFY_SCOPES):
            return self.async_abort(reason="missing_scopes")
        client = SpotifyClient(
            implementation.session, request_timeout=self._settings["timeout"] + 1
        )
        client.authenticate(token[CONF_ACCESS_TOKEN])
        try:
            user = await client.get_current_user()
        except RequestError:
            raise
        except (SpotifyError, ValueError):
            return self.async_abort(reason="connection_error")

        await self.async_set_unique_id(user.user_id)
        if self.source == SOURCE_REAUTH:
            self._abort_if_unique_id_mismatch(reason="reauth_account_mismatch")
            reauth_entry = self._get_reauth_entry()
            return self.async_update_reload_and_abort(
                reauth_entry, data={**reauth_entry.data, **data}
            )
        if self.source == SOURCE_RECONFIGURE:
            self._abort_if_unique_id_mismatch()
            reconfigure_entry = self._get_reconfigure_entry()
            return self.async_update_reload_and_abort(
                reconfigure_entry, data={**reconfigure_entry.data, **data}
            )

        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=self._settings[CONF_NAME], data=data, options=self._settings
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Ask the user to start the authorization flow again."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm reauthentication."""
        entry = self._get_reauth_entry()
        if user_input is None:
            return self.async_show_form(
                step_id="reauth_confirm",
                description_placeholders={"account": entry.title},
            )
        return await self.async_step_pick_implementation(
            {"implementation": entry.data["auth_implementation"]}
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user choose stored application credentials again."""
        return await self.async_step_pick_implementation(user_input)


class SpotifyOptionsFlow(OptionsFlowWithReload):
    """Edit proxy settings or manage optional Cast wake-up authorization."""

    def __init__(self) -> None:
        self._pkce: PkceChallenge | None = None

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the options menu."""
        menu_options = ["settings", "cast_auth"]
        if CAST_TOKEN in self.config_entry.data:
            menu_options.append("clear_cast_auth")
        return self.async_show_menu(step_id="init", menu_options=menu_options)

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Save options and reload the entry with a fresh session."""
        values = {
            **settings_for(self.config_entry.options),
            CONF_NAME: self.config_entry.title,
            DEFAULT_DEVICE: self.config_entry.options.get(DEFAULT_DEVICE, ""),
        }
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                settings = await async_validate_input(
                    user_input, values["proxy_password"]
                )
            except RequestError as err:
                values.update(user_input)
                errors["base"] = err.reason
            else:
                self.hass.config_entries.async_update_entry(
                    self.config_entry, title=settings[CONF_NAME]
                )
                return self.async_create_entry(
                    title="", data={**self.config_entry.options, **settings}
                )
        return self.async_show_form(
            step_id="settings", data_schema=proxy_schema(values), errors=errors
        )

    async def async_step_cast_auth(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Authorize optional first-party PKCE Cast wake-up through the proxy."""
        if self._pkce is None:
            self._pkce = create_pkce_challenge()
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                code = parse_callback(
                    user_input.get("callback_url", ""), self._pkce.state
                )
                async with create_session(
                    settings_for(self.config_entry.options)
                ) as session:
                    cast_token = await async_exchange_code(
                        session, code, self._pkce.code_verifier
                    )
            except RequestError as err:
                errors["base"] = err.reason
            else:
                self.hass.config_entries.async_update_entry(
                    self.config_entry,
                    data={**self.config_entry.data, CAST_TOKEN: cast_token},
                )
                self._pkce = None
                return self.async_create_entry(
                    title="", data=dict(self.config_entry.options)
                )
        return self.async_show_form(
            step_id="cast_auth",
            data_schema=probatio.Schema(
                {probatio.Required("callback_url"): str}
            ),
            description_placeholders={"authorize_url": self._pkce.authorize_url},
            errors=errors,
        )

    async def async_step_clear_cast_auth(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Remove stored Cast wake-up credentials."""
        if user_input is not None:
            updated_data = {
                key: value
                for key, value in self.config_entry.data.items()
                if key != CAST_TOKEN
            }
            self.hass.config_entries.async_update_entry(
                self.config_entry, data=updated_data
            )
            return self.async_create_entry(
                title="", data=dict(self.config_entry.options)
            )
        return self.async_show_form(
            step_id="clear_cast_auth", data_schema=probatio.Schema({})
        )
