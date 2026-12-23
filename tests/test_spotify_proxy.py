"""Verify the integration against Home Assistant and a local TLS proxy."""

import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
import json
import socket
import ssl
import time
from types import SimpleNamespace

from aiohttp_socks import ProxyConnector
from urllib.parse import parse_qs

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
import pytest
from pytest_homeassistant.common import MockConfigEntry
from yarl import URL

from homeassistant import config_entries
from homeassistant.components.application_credentials import (
    ClientCredential,
    async_import_client_credential,
)
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import config_entry_oauth2_flow, http
from homeassistant.setup import async_setup_component

from custom_components.spotify_proxy import transport
from custom_components.spotify_proxy.application_credentials import (
    async_get_auth_implementation,
)
from custom_components.spotify_proxy.const import DOMAIN, SPOTIFY_SCOPES


@pytest.fixture
def tls_contexts(tmp_path):
    """Trust a test certificate for the synthetic Spotify endpoints."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "spotify-proxy-test")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName(transport.API_HOST),
                    x509.DNSName("accounts.spotify.com"),
                ]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_file, key_file = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(cert_file, key_file)
    return server, ssl.create_default_context(cafile=cert_file)


TOKEN = {
    "access_token": "initial",
    "refresh_token": "refresh",
    "expires_in": 3600,
    "scope": " ".join(SPOTIFY_SCOPES),
}
PROFILE = {
    "id": "test-user",
    "display_name": "Test user",
    "images": [],
    "type": "user",
    "uri": "spotify:user:test-user",
}


class SpotifyEndpoint:
    """Serve synthetic Spotify replies through an HTTP CONNECT or SOCKS5 handshake."""

    def __init__(self, tls: ssl.SSLContext) -> None:
        self.tls = tls
        self.targets = []
        self.requests = []
        self.failure = None
        self.http_status = None

    async def handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            prefix = await reader.readexactly(1)
            if prefix == b"\x05":
                count = (await reader.readexactly(1))[0]
                await reader.readexactly(count)
                writer.write(b"\x05\x00")
                await writer.drain()
                version, command, reserved, address_type = await reader.readexactly(4)
                assert (version, command, reserved) == (5, 1, 0)
                if address_type == 3:
                    size = (await reader.readexactly(1))[0]
                    target = (await reader.readexactly(size)).decode()
                else:
                    assert address_type == 1
                    target = socket.inet_ntoa(await reader.readexactly(4))
                assert int.from_bytes(await reader.readexactly(2)) == 443
                writer.write(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            else:
                header = prefix + await reader.readuntil(b"\r\n\r\n")
                target = header.split()[1].decode().removesuffix(":443")
                if self.failure:
                    writer.write(
                        f"HTTP/1.1 {self.failure} Proxy Error\r\n\r\n".encode()
                    )
                    await writer.drain()
                    return
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            self.targets.append(target)
            await writer.drain()
            await writer.start_tls(self.tls)
            raw_headers = (await reader.readuntil(b"\r\n\r\n")).decode().split("\r\n")
            method, path, _ = raw_headers[0].split()
            headers = {
                key.lower(): value
                for key, value in (
                    line.split(": ", 1) for line in raw_headers[1:] if line
                )
            }
            body = parse_qs(
                (
                    await reader.readexactly(int(headers.get("content-length", "0")))
                ).decode()
            )
            self.requests.append(
                (target, method, path, headers.get("authorization"), body)
            )
            status, response = self.reply(path, headers, body)
            content = json.dumps(response).encode() if status != 204 else b""
            writer.write(
                f"HTTP/1.1 {status} Test\r\nConnection: close\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(content)}\r\n\r\n".encode()
                + content
            )
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, ssl.SSLError):
            pass
        finally:
            writer.close()

    def reply(
        self, path: str, headers: Mapping[str, str], body: dict
    ) -> tuple[int, dict]:
        if path == "/api/token":
            if not headers.get("authorization"):
                return 401, {"error": "invalid_client"}
            if body["grant_type"] == ["refresh_token"]:
                return 200, {"access_token": "refreshed", "expires_in": 3600}
            return 200, TOKEN
        if self.http_status:
            return self.http_status
        if not headers.get("authorization"):
            return 401, {"error": {"message": "No token provided"}}
        if path == "/v1/me":
            return 200, PROFILE
        if path == "/v1/me/player/devices":
            return 200, {"devices": []}
        if path == "/v1/me/playlists?limit=48":
            return 200, {
                "href": "",
                "items": [],
                "limit": 48,
                "next": None,
                "offset": 0,
                "previous": None,
                "total": 0,
            }
        if path == "/v1/me/tracks?limit=48":
            return 200, {"items": []}
        return 204, {}


@pytest.fixture
async def proxy(tls_contexts, monkeypatch, socket_enabled):
    """Start the synthetic endpoint and retain certificate validation."""
    server_tls, client_tls = tls_contexts
    endpoint = SpotifyEndpoint(server_tls)
    constructor = transport.ProxyConnector
    monkeypatch.setattr(
        transport,
        "ProxyConnector",
        lambda **kwargs: constructor(**kwargs, ssl=client_tls),
    )
    async with await asyncio.start_server(endpoint.handle, "127.0.0.1", 0) as server:
        yield (
            endpoint,
            {
                **transport.DEFAULTS,
                "proxy_host": "127.0.0.1",
                "proxy_port": server.sockets[0].getsockname()[1],
                "timeout": 5,
            },
        )


@pytest.mark.parametrize("protocol", ["http", "socks5"])
async def test_proxy_exchange_refresh_and_api(hass, proxy, protocol):
    """Use both proxy protocols for exchange, refresh, and the authenticated API."""
    endpoint, settings = proxy
    settings["proxy_type"] = protocol
    await transport.async_test_connection(settings)
    impl = await async_get_auth_implementation(
        hass, "test-app", ClientCredential("client", "secret")
    )

    async with transport.create_session(settings) as session:
        impl.session = session
        token = await impl.async_resolve_external_data(
            {
                "code": "authorization-code",
                "state": {
                    "redirect_uri": "https://my.home-assistant.io/redirect/oauth"
                },
            }
        )
        refreshed = await impl.async_refresh_token(token)
        async with session.get(
            transport.PROFILE_URL, headers={"Authorization": "Bearer refreshed"}
        ) as response:
            assert await response.json() == PROFILE

    assert session.closed
    assert refreshed["refresh_token"] == "refresh"
    assert refreshed["access_token"] == "refreshed"
    assert endpoint.targets == [
        "api.spotify.com",
        "accounts.spotify.com",
        "accounts.spotify.com",
        "accounts.spotify.com",
        "api.spotify.com",
    ]
    assert endpoint.requests[2][4]["code"] == ["authorization-code"]
    assert endpoint.requests[2][3] == "Basic Y2xpZW50OnNlY3JldA=="
    assert endpoint.requests[3][4]["refresh_token"] == ["refresh"]


async def test_proxy_fail_closed_and_auth_error(proxy):
    """An HTTP proxy authentication failure never reaches the origin."""
    endpoint, settings = proxy
    settings["proxy_type"] = "http"
    endpoint.failure = 407
    with pytest.raises(transport.RequestError, match="proxy_auth_failed"):
        await transport.async_test_connection(settings)
    assert endpoint.targets == []
    assert endpoint.requests == []


async def test_socks_local_dns(proxy, monkeypatch):
    """SOCKS5 delegates the TCP connection while resolving the destination locally."""
    endpoint, settings = proxy
    settings["remote_dns"] = False
    loop = asyncio.get_running_loop()
    original = loop.getaddrinfo

    async def getaddrinfo(host, port, **kwargs):
        if host == transport.API_HOST:
            host = "127.0.0.2"
        return await original(host, port, **kwargs)

    monkeypatch.setattr(loop, "getaddrinfo", getaddrinfo)
    async with transport.create_session(settings) as session:
        async with session.get(transport.PROFILE_URL) as response:
            assert response.status == 401
    assert endpoint.targets == ["127.0.0.2"]


async def test_proxy_keeps_tls_verification(proxy, monkeypatch):
    """An untrusted origin certificate prevents any authenticated request."""
    endpoint, settings = proxy
    monkeypatch.setattr(transport, "ProxyConnector", ProxyConnector)
    async with transport.create_session(settings) as session:
        with pytest.raises(transport.RequestError, match="tls_failed"):
            await session.get(
                transport.PROFILE_URL, headers={"Authorization": "Bearer initial"}
            )
    assert endpoint.targets == [transport.API_HOST]
    assert not endpoint.requests


@pytest.mark.parametrize(
    ("detail", "reason"),
    [
        ("Forbidden", "spotify_forbidden"),
        ("PREMIUM_REQUIRED", "premium_required"),
        ("Restriction: country restriction", "region_restricted"),
    ],
)
async def test_forbidden_response_is_classified(proxy, detail, reason):
    """Use Spotify response details while keeping the response out of errors."""
    endpoint, settings = proxy
    endpoint.http_status = (
        403,
        {"error": {"reason": detail, "message": "sensitive payload"}},
    )
    with pytest.raises(transport.RequestError, match=reason) as caught:
        await transport.async_test_connection(settings)
    assert "sensitive payload" not in str(caught.value)


async def test_rate_limit_pauses_api_requests(proxy):
    """A later API request observes the rate-limit delay without opening a tunnel."""
    endpoint, settings = proxy
    endpoint.http_status = (429, {})
    async with transport.create_session(settings) as session:
        for _ in range(2):
            with pytest.raises(transport.RequestError, match="rate_limited") as caught:
                await session.get(transport.PROFILE_URL)
            assert caught.value.retry_after > 0
    assert len(endpoint.requests) == 1


async def test_config_flow_callback_and_entry_setup(hass, proxy):
    """Exercise Core's OAuth browser callback contract and unload the media player."""
    endpoint, settings = proxy
    assert await async_setup_component(hass, "application_credentials", {})
    await async_import_client_credential(
        hass, DOMAIN, ClientCredential("client", "secret"), "test-app"
    )
    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert flow["step_id"] == "user"
    request_context = http.current_request.set(
        SimpleNamespace(headers={"HA-Frontend-Base": "https://ha.example"})
    )
    try:
        external = await hass.config_entries.flow.async_configure(
            flow["flow_id"], {**settings, "name": "Living room"}
        )
    finally:
        http.current_request.reset(request_context)
    assert external["type"] is FlowResultType.EXTERNAL_STEP
    signed_state = URL(external["url"]).query["state"]
    state = config_entry_oauth2_flow._decode_jwt(hass, signed_state)
    callback = config_entry_oauth2_flow.OAuth2AuthorizeCallbackView()
    result = await callback.get(
        SimpleNamespace(
            query={"code": "authorization-code", "state": signed_state},
            app={http.KEY_HASS: hass},
        )
    )
    assert result.status == 200
    assert state["redirect_uri"] == "https://ha.example/auth/external/callback"
    created = await hass.config_entries.flow.async_configure(flow["flow_id"])
    assert created["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    entry = created["result"]
    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert entry.title == "Living room"
    assert hass.states.async_entity_ids("media_player")
    assert (
        "api.spotify.com",
        "GET",
        "/v1/me/player/devices",
        "Bearer initial",
        {},
    ) in endpoint.requests

    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            "token": {**entry.data["token"], "expires_at": time.time() - 1},
        },
    )
    await entry.runtime_data.coordinator.client.get_current_user()
    assert entry.data["token"]["access_token"] == "refreshed"
    assert (
        "api.spotify.com",
        "GET",
        "/v1/me",
        "Bearer refreshed",
        {},
    ) in endpoint.requests
    client = entry.runtime_data.coordinator.client
    await client.pause_playback()
    assert await client.get_playlists_for_current_user() == []
    assert await client.get_saved_tracks() == []
    assert (
        "api.spotify.com",
        "PUT",
        "/v1/me/player/pause",
        "Bearer refreshed",
        {},
    ) in endpoint.requests

    session = entry.runtime_data.http_session
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert session.closed


async def test_options_preserve_password_and_rename(hass):
    """An options save keeps existing proxy authentication unless cleared."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Old name",
        options={
            **transport.DEFAULTS,
            "proxy_username": "proxy-user",
            "proxy_password": "stored",
        },
        disabled_by=config_entries.ConfigEntryDisabler.USER,
    )
    entry.add_to_hass(hass)
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    assert flow["step_id"] == "init"
    result = await hass.config_entries.options.async_configure(
        flow["flow_id"],
        {
            **transport.DEFAULTS,
            "name": "New name",
            "proxy_username": "proxy-user",
            "proxy_password": "",
            "test_connection": False,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.title == "New name"
    assert entry.options["proxy_password"] == "stored"
