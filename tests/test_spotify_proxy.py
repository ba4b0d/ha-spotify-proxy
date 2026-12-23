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
from urllib.parse import parse_qs, urlsplit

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
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_entry_oauth2_flow, http
from homeassistant.helpers import entity_registry as er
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
CATALOG_ITEMS = {
    kind: {"uri": f"spotify:{kind}:{str(index) * 22}", "name": f"Test {kind}"}
    for index, kind in enumerate(("track", "artist", "album", "playlist"), 1)
}
TEST_DEVICE = {
    "id": "speaker-test",
    "name": "Xiaomi speaker",
    "type": "CastAudio",
    "is_active": False,
    "is_private_session": False,
    "is_restricted": False,
    "volume_percent": 45,
    "supports_volume": True,
}


class SpotifyEndpoint:
    """Serve synthetic Spotify replies through an HTTP CONNECT or SOCKS5 handshake."""

    def __init__(self, tls: ssl.SSLContext) -> None:
        self.tls = tls
        self.targets = []
        self.requests = []
        self.failure = None
        self.http_status = None
        self.devices = []
        self.playback = None
        self.library = []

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
            raw_body = await reader.readexactly(int(headers.get("content-length", "0")))
            body = (
                json.loads(raw_body)
                if raw_body and headers.get("content-type") == "application/json"
                else parse_qs(raw_body.decode())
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
            return 200, {"devices": self.devices}
        if path.startswith("/v1/me/player?additional_types=") and self.playback:
            return 200, self.playback
        if path == "/v1/me/player/queue":
            return 200, {
                "currently_playing": CATALOG_ITEMS["track"],
                "queue": [CATALOG_ITEMS["track"]],
            }
        if path.startswith("/v1/search?"):
            query = parse_qs(urlsplit(path).query)
            return 200, {
                f"{kind}s": {"items": [None, CATALOG_ITEMS[kind]]}
                for kind in query["type"][0].split(",")
            }
        if path == "/v1/me/playlists?limit=48":
            return 200, {
                "href": "",
                "items": self.library,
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
    assert flow["type"] is FlowResultType.MENU
    flow = await hass.config_entries.options.async_configure(
        flow["flow_id"],
        {"next_step_id": "settings"},
    )
    assert flow["step_id"] == "settings"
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


@pytest.fixture
async def upgraded_entry(hass, proxy):
    """Load unchanged v1.0.0 entry data and options against the 1.2.0 code."""
    endpoint, settings = proxy
    assert await async_setup_component(hass, "application_credentials", {})
    await async_import_client_credential(
        hass, DOMAIN, ClientCredential("client", "secret"), "test-app"
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Spotify Proxy",
        unique_id="test-user",
        version=1,
        data={
            "auth_implementation": "test-app",
            "token": {**TOKEN, "expires_at": time.time() + 3600},
        },
        options=settings,
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    previous = registry.async_get_or_create(
        "media_player",
        DOMAIN,
        "test-user",
        suggested_object_id="existing_spotify",
        config_entry=entry,
    )
    endpoint.devices = [dict(TEST_DEVICE)]
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    yield entry, endpoint, previous.entity_id, settings
    if entry.state is config_entries.ConfigEntryState.LOADED:
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_upgrade_preserves_registry_and_native_browse(hass, upgraded_entry):
    """The old registry entry and settings load and expose Spotify's playlists."""
    entry, endpoint, entity_id, settings = upgraded_entry
    assert hass.states.get(entity_id)
    assert entry.options == settings
    assert entry.unique_id == "test-user"
    endpoint.library = [
        {
            **CATALOG_ITEMS["playlist"],
            "id": "4" * 22,
            "type": "playlist",
            "collaborative": False,
            "description": None,
            "external_urls": {},
            "images": [],
            "owner": {
                "display_name": "Test Owner",
                "external_urls": {},
                "href": "",
                "id": "owner",
                "type": "user",
                "uri": "spotify:user:owner",
            },
            "public": True,
        }
    ]
    result = await hass.services.async_call(
        "media_player",
        "browse_media",
        {
            "entity_id": entity_id,
            "media_content_type": "spotify://current_user_playlists",
            "media_content_id": "current_user_playlists",
        },
        blocking=True,
        return_response=True,
    )
    assert result[entity_id].children[0].title == "Test playlist"
    assert result[entity_id].children[0].can_play


async def test_search_play_and_transfer(hass, upgraded_entry):
    """Public Web API can start content on an idle, available Connect receiver."""
    _, endpoint, entity_id, _ = upgraded_entry

    async def call(service, data, response=False):
        return await hass.services.async_call(
            DOMAIN,
            service,
            {"entity_id": entity_id, **data},
            blocking=True,
            return_response=response,
        )

    result = await call("search", {"query": "آهنگ", "limit": 4}, True)
    assert [item["type"] for item in result["results"]] == [
        "track",
        "artist",
        "album",
        "playlist",
    ]
    searched = next(
        path for _, _, path, _, _ in endpoint.requests if path.startswith("/v1/search?")
    )
    assert parse_qs(urlsplit(searched).query)["q"] == ["آهنگ"]

    await call("play_by_name", {"query": "Test song", "device": "Xiaomi speaker"})
    await call(
        "play_uri",
        {"uri": "https://open.spotify.com/album/" + "3" * 22 + "?si=ignored"},
    )
    await call("play_uri", {"uri": CATALOG_ITEMS["playlist"]["uri"]})
    starts = [
        (path, body)
        for _, method, path, _, body in endpoint.requests
        if method == "PUT"
    ]
    assert starts == [
        (
            "/v1/me/player/play?device_id=speaker-test",
            {"position_ms": 0, "uris": [CATALOG_ITEMS["track"]["uri"]]},
        ),
        (
            "/v1/me/player/play?device_id=speaker-test",
            {"position_ms": 0, "context_uri": CATALOG_ITEMS["album"]["uri"]},
        ),
        (
            "/v1/me/player/play?device_id=speaker-test",
            {"position_ms": 0, "context_uri": CATALOG_ITEMS["playlist"]["uri"]},
        ),
    ]
    await call("select_device", {"device": "speaker-test"})
    await call("transfer_playback", {"device": "Xiaomi speaker"})
    assert [
        body
        for _, method, path, _, body in endpoint.requests
        if method == "PUT" and path == "/v1/me/player"
    ] == [
        {"device_ids": ["speaker-test"], "play": False},
        {"device_ids": ["speaker-test"], "play": True},
    ]
    native = await hass.services.async_call(
        "media_player",
        "search_media",
        {
            "entity_id": entity_id,
            "search_query": "Album",
            "media_content_type": "album",
        },
        blocking=True,
        return_response=True,
    )
    assert native[entity_id].result[0].media_content_id == CATALOG_ITEMS["album"]["uri"]


async def test_cast_inventory_and_disconnected_device(hass, upgraded_entry):
    """Discovered local Cast hardware is not treated as an authenticated Connect target."""
    _, endpoint, entity_id, _ = upgraded_entry
    registry = er.async_get(hass)
    cast = registry.async_get_or_create("media_player", "cast", "xiaomi-uuid")
    hass.states.async_set(cast.entity_id, "idle", {"friendly_name": "Xiaomi speaker"})
    endpoint.devices = []
    data = {"entity_id": entity_id}
    result = await hass.services.async_call(
        DOMAIN, "get_devices", data, blocking=True, return_response=True
    )
    assert result["cast_wake_configured"] is False
    assert result["chromecast"] == [
        {
            "entity_id": cast.entity_id,
            "name": "Xiaomi speaker",
            "available": True,
            "wakeable": False,
        }
    ]
    assert result["spotify_connect"] == []
    before = len(endpoint.requests)
    with pytest.raises(ServiceValidationError) as error:
        await hass.services.async_call(
            DOMAIN,
            "play_uri",
            {**data, "uri": CATALOG_ITEMS["track"]["uri"], "device": "Xiaomi speaker"},
            blocking=True,
        )
    assert error.value.translation_key == "device_not_available"
    assert len(endpoint.requests) == before + 1
    assert endpoint.requests[-1][2] == "/v1/me/player/devices"


async def test_native_player_controls_and_queue(hass, upgraded_entry, monkeypatch):
    """Home Assistant entity controls and queue management use the proxied Web API."""
    entry, endpoint, entity_id, _ = upgraded_entry
    monkeypatch.setattr(
        "custom_components.spotify_proxy.media_player.AFTER_REQUEST_SLEEP", 0
    )
    active = {**TEST_DEVICE, "is_active": True}
    endpoint.devices = [active]
    endpoint.playback = {
        "context": None,
        "progress_ms": 5000,
        "is_playing": True,
        "item": None,
        "currently_playing_type": "track",
        "device": active,
        "shuffle_state": False,
        "repeat_state": "off",
    }
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()
    for service, data in (
        ("media_play", {}),
        ("media_pause", {}),
        ("media_next_track", {}),
        ("media_previous_track", {}),
        ("media_seek", {"seek_position": 30}),
        ("volume_set", {"volume_level": 0.6}),
        ("shuffle_set", {"shuffle": True}),
        ("repeat_set", {"repeat": "all"}),
    ):
        await hass.services.async_call(
            "media_player", service, {"entity_id": entity_id, **data}, blocking=True
        )
    queued = await hass.services.async_call(
        DOMAIN,
        "get_queue",
        {"entity_id": entity_id},
        blocking=True,
        return_response=True,
    )
    assert queued["queue"][0]["uri"] == CATALOG_ITEMS["track"]["uri"]
    await hass.services.async_call(
        DOMAIN,
        "add_to_queue",
        {"entity_id": entity_id, "uri": CATALOG_ITEMS["track"]["uri"]},
        blocking=True,
    )
    paths = {
        urlsplit(path).path.rsplit("/", 1)[-1]
        for _, method, path, _, _ in endpoint.requests
        if method in {"POST", "PUT"}
    }
    assert {
        "play",
        "pause",
        "next",
        "previous",
        "seek",
        "volume",
        "shuffle",
        "repeat",
        "queue",
    } <= paths
    assert (
        next(
            body
            for _, method, path, _, body in endpoint.requests
            if method == "PUT" and path.endswith("play?device_id=speaker-test")
        )
        == {}
    )
