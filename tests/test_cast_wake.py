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

    async def json(self, *, content_type="application/json"):
        if content_type is not None and getattr(self, "content_type", "application/json") != content_type:
            from aiohttp import ClientError
            raise ClientError(f"Attempt to decode JSON with unexpected mimetype: {self.content_type}")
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
    """Verify Cast 401/400 refresh failures raise cast_auth_required without touching primary token or reauth."""
    session = _FakeSession([_FakeResponse(401, {"error": "invalid_grant"})])
    hass, entry = _fake_hass_and_entry(
        {
            "access_token": "expired",
            "refresh_token": "revoked",
            "expires_at": time.time() - 10,
            "client_id": CAST_CLIENT_ID,
        }
    )
    entry.data["token"] = {"access_token": "primary-still-valid"}
    entry.async_start_reauth_if_available = MagicMock()
    manager = cast_auth.CastAuthManager(hass, entry, session)

    with pytest.raises(RequestError) as err:
        await manager.async_get_access_token()
    assert err.value.reason == "cast_auth_required"
    assert entry.data["token"]["access_token"] == "primary-still-valid"
    entry.async_start_reauth_if_available.assert_not_called()


@pytest.mark.asyncio
async def test_cast_auth_device_token_request():
    """Verify spclient device-auth POST payload, bearer header, text/plain response, and 401 handling."""
    ok_resp = _FakeResponse(200, {"accessToken": "receiver-blob-token", "expires_in": 3600})
    ok_resp.content_type = "text/plain;charset=UTF-8"
    session = _FakeSession(
        [
            ok_resp,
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
    assert payload["accessToken"] == "receiver-blob-token"
    url, kwargs = session.calls[0]
    assert url == DEVICE_AUTH_URL
    assert kwargs["headers"]["authorization"] == "Bearer valid-desktop-token"
    assert kwargs["headers"]["content-type"] == "text/plain;charset=UTF-8"
    assert kwargs["data"] == '{"clientId": "cast-client-1", "deviceId": "cast-dev-1"}'

    with pytest.raises(RequestError) as err:
        await manager.async_get_device_auth_token("cast-client-1", "cast-dev-1")
    assert err.value.reason == "cast_auth_required"


# ---------------------------------------------------------------------------
# Task 2: Cast discovery & CastWaker tests
# ---------------------------------------------------------------------------


def _make_cast_info(uuid_str: str, friendly_name: str):
    return SimpleNamespace(uuid=uuid_str, friendly_name=friendly_name)


def _make_fake_cast_hass(
    cast_infos: list,
    registry_entries: list | None = None,
):
    browser = SimpleNamespace(devices={info.uuid: info for info in cast_infos})
    cast_entry = SimpleNamespace(
        state=SimpleNamespace(name="LOADED"),
        runtime_data=SimpleNamespace(browser=browser),
    )

    async def async_add_executor_job(func, *args):
        return func(*args)

    hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_entries=lambda domain: [cast_entry] if domain == "cast" else []
        ),
        async_add_executor_job=async_add_executor_job,
        states=SimpleNamespace(get=lambda entity_id: SimpleNamespace(state="idle", name=entity_id)),
    )
    registry = SimpleNamespace(
        entities={e.entity_id: e for e in (registry_entries or [])}
    )
    return hass, registry


class _FakeBaseController:
    def __init__(self, namespace: str, app_id: str) -> None:
        self.namespace = namespace
        self.app_id = app_id
        self.sent_messages: list[dict] = []
        self._cast = None

    def send_message(self, data: dict) -> None:
        self.sent_messages.append(data)
        if self._cast is not None:
            self._cast._on_message(self, data)


class _FakeChromecast:
    def __init__(self, *, get_info_response=None, add_user_response=None, fail_wait=False):
        self.controller = None
        self.disconnected = False
        self.launched_app = None
        self._get_info_response = get_info_response
        self._add_user_response = add_user_response
        self._fail_wait = fail_wait

    def wait(self, timeout=None):
        if self._fail_wait:
            raise TimeoutError("cast wait timeout")

    def register_handler(self, controller):
        self.controller = controller
        controller._cast = self

    def start_app(self, app_id: str):
        self.launched_app = app_id

    def _on_message(self, controller, data: dict):
        msg_type = data.get("type")
        if msg_type == "getInfo" and self._get_info_response is not None:
            controller.receive_message(None, self._get_info_response)
        elif msg_type == "addUser" and self._add_user_response is not None:
            controller.receive_message(None, self._add_user_response)

    def disconnect(self):
        self.disconnected = True


def _install_fake_pychromecast(monkeypatch, cast_factory):
    from custom_components.spotify_proxy import cast_wake

    fake_mod = SimpleNamespace(
        controllers=SimpleNamespace(BaseController=_FakeBaseController),
        get_chromecast_from_cast_info=lambda info, zconf: cast_factory(info, zconf),
    )
    monkeypatch.setattr(cast_wake, "_load_pychromecast", lambda: (fake_mod, object()))


def test_resolve_cast_target_by_entity_id_and_name(monkeypatch):
    """Resolve Cast targets by entity_id or case-insensitive friendly_name."""
    from custom_components.spotify_proxy import cast_wake
    from homeassistant.helpers import entity_registry as er

    info1 = _make_cast_info("uuid-1", "Xiaomi Smart Speaker")
    info2 = _make_cast_info("uuid-2", "Kitchen Speaker")
    reg_entries = [
        SimpleNamespace(
            entity_id="media_player.xiaomi_smart_speaker",
            platform="cast",
            domain="media_player",
            unique_id="uuid-1",
            disabled=False,
            hidden=False,
        ),
        SimpleNamespace(
            entity_id="media_player.kitchen",
            platform="cast",
            domain="media_player",
            unique_id="uuid-2",
            disabled=False,
            hidden=False,
        ),
    ]
    hass, registry = _make_fake_cast_hass([info1, info2], reg_entries)
    monkeypatch.setattr(er, "async_get", lambda _h: registry)

    by_entity = cast_wake.resolve_cast_target(hass, "media_player.xiaomi_smart_speaker")
    assert by_entity is not None
    assert by_entity.uuid == "uuid-1"

    by_name = cast_wake.resolve_cast_target(hass, "xiaomi smart speaker")
    assert by_name is not None
    assert by_name.uuid == "uuid-1"

    assert cast_wake.resolve_cast_target(hass, "Unknown Speaker") is None

    # Duplicate friendly names raise ambiguous_device
    dup_info = _make_cast_info("uuid-3", "Xiaomi Smart Speaker")
    hass_dup, reg_dup = _make_fake_cast_hass([info1, dup_info], reg_entries)
    monkeypatch.setattr(er, "async_get", lambda _h: reg_dup)
    with pytest.raises(RequestError) as err:
        cast_wake.resolve_cast_target(hass_dup, "Xiaomi Smart Speaker")
    assert err.value.reason == "ambiguous_device"


@pytest.mark.asyncio
async def test_cast_waker_happy_path(monkeypatch):
    """Launch Spotify Cast app, run getInfo/addUser, disconnect, and return Connect device ID."""
    from custom_components.spotify_proxy import cast_wake
    from homeassistant.helpers import entity_registry as er

    info = _make_cast_info("uuid-xiaomi", "Xiaomi Smart Speaker")
    hass, registry = _make_fake_cast_hass([info], [])
    monkeypatch.setattr(er, "async_get", lambda _h: registry)

    fake_cast = _FakeChromecast(
        get_info_response={
            "type": "getInfoResponse",
            "payload": {
                "deviceID": "connect-xiaomi-123",
                "clientID": "cast-client-id",
                "remoteName": "Xiaomi Smart Speaker",
            },
        },
        add_user_response={"type": "addUserResponse"},
    )
    _install_fake_pychromecast(monkeypatch, lambda _info, _zconf: fake_cast)

    auth = SimpleNamespace(
        configured=True,
        async_get_device_auth_token=AsyncMock(
            return_value={"access_token": "receiver-token-xyz"}
        ),
    )
    connect_device = SimpleNamespace(
        device_id="connect-xiaomi-123",
        name="Xiaomi Smart Speaker",
        is_restricted=False,
        is_active=False,
    )
    get_devices_calls = 0

    async def fake_get_devices():
        nonlocal get_devices_calls
        get_devices_calls += 1
        # First call (pre-check): not awake; second call (after addUser): awake
        return [] if get_devices_calls == 1 else [connect_device]

    client = SimpleNamespace(get_devices=fake_get_devices)
    waker = cast_wake.CastWaker(hass, auth, client, poll_interval=0.01, poll_timeout=1.0)
    target = cast_wake.CastTarget("media_player.xiaomi", "uuid-xiaomi", "Xiaomi Smart Speaker", info)

    device_id = await waker.async_wake(target)
    assert device_id == "connect-xiaomi-123"
    assert fake_cast.launched_app == cast_wake.SPOTIFY_CAST_APP_ID
    assert fake_cast.disconnected is True
    auth.async_get_device_auth_token.assert_awaited_once_with(
        "cast-client-id", "connect-xiaomi-123"
    )
    assert [m["type"] for m in fake_cast.controller.sent_messages] == ["getInfo", "addUser"]
    assert fake_cast.controller.sent_messages[0]["payload"]["remoteName"] == "Xiaomi Smart Speaker"
    assert fake_cast.controller.sent_messages[0]["payload"]["deviceID"] == hashlib.md5(b"Xiaomi Smart Speaker").hexdigest()
    assert fake_cast.controller.sent_messages[1]["payload"]["tokenType"] == "accessToken"


@pytest.mark.asyncio
async def test_cast_waker_disconnects_and_releases_lock_on_failure(monkeypatch):
    """Ensure cast.disconnect() runs and lock is released when handshake fails."""
    from custom_components.spotify_proxy import cast_wake

    info = _make_cast_info("uuid-fail", "Xiaomi Smart Speaker")
    hass, _ = _make_fake_cast_hass([info], [])

    fake_cast = _FakeChromecast(
        get_info_response={
            "type": "getInfoResponse",
            "payload": {"deviceID": "d1", "clientID": "c1"},
        },
        add_user_response={"type": "addUserError", "payload": {"statusString": "ERROR"}},
    )
    _install_fake_pychromecast(monkeypatch, lambda _info, _zconf: fake_cast)

    auth = SimpleNamespace(
        configured=True,
        async_get_device_auth_token=AsyncMock(return_value={"access_token": "tok"}),
    )
    client = SimpleNamespace(get_devices=AsyncMock(return_value=[]))
    waker = cast_wake.CastWaker(
        hass, auth, client, handshake_timeout=0.1, poll_interval=0.01, poll_timeout=0.1
    )
    target = cast_wake.CastTarget(None, "uuid-fail", "Xiaomi Smart Speaker", info)

    with pytest.raises(RequestError) as err:
        await waker.async_wake(target)
    assert err.value.reason == "cast_wake_failed"
    assert fake_cast.disconnected is True
    # Lock must be released after failure
    assert not waker._locks["uuid-fail"].locked()


@pytest.mark.asyncio
async def test_cast_waker_deduplicates_concurrent_wake(monkeypatch):
    """Second concurrent wake for the same UUID reuses Connect device without a second Cast launch."""
    import asyncio
    from custom_components.spotify_proxy import cast_wake

    info = _make_cast_info("uuid-concurrent", "Xiaomi Smart Speaker")
    hass, _ = _make_fake_cast_hass([info], [])

    cast_launches = 0

    def cast_factory(_info, _zconf):
        nonlocal cast_launches
        cast_launches += 1
        return _FakeChromecast(
            get_info_response={
                "type": "getInfoResponse",
                "payload": {
                    "deviceID": "connect-concurrent-1",
                    "clientID": "c1",
                    "remoteName": "Xiaomi Smart Speaker",
                },
            },
            add_user_response={"type": "addUserResponse", "status": 101},
        )

    _install_fake_pychromecast(monkeypatch, cast_factory)

    awake = False

    async def slow_token(_cid, _did):
        nonlocal awake
        await asyncio.sleep(0.05)
        awake = True
        return {"access_token": "tok"}

    auth = SimpleNamespace(configured=True, async_get_device_auth_token=slow_token)
    connect_device = SimpleNamespace(
        device_id="connect-concurrent-1",
        name="Xiaomi Smart Speaker",
        is_restricted=False,
        is_active=False,
    )
    client = SimpleNamespace(
        get_devices=AsyncMock(side_effect=lambda: [connect_device] if awake else [])
    )
    waker = cast_wake.CastWaker(hass, auth, client, poll_interval=0.01, poll_timeout=1.0)
    target = cast_wake.CastTarget(None, "uuid-concurrent", "Xiaomi Smart Speaker", info)

    res1, res2 = await asyncio.gather(waker.async_wake(target), waker.async_wake(target))
    assert res1 == "connect-concurrent-1"
    assert res2 == "connect-concurrent-1"
    assert cast_launches == 1


@pytest.mark.asyncio
async def test_cast_waker_connect_timeout(monkeypatch):
    """Raise cast_connect_timeout if speaker never registers in Spotify Connect after addUser."""
    from custom_components.spotify_proxy import cast_wake

    info = _make_cast_info("uuid-timeout", "Xiaomi Smart Speaker")
    hass, _ = _make_fake_cast_hass([info], [])

    fake_cast = _FakeChromecast(
        get_info_response={
            "type": "getInfoResponse",
            "payload": {"deviceID": "never-appears", "clientID": "c1"},
        },
        add_user_response={"type": "addUserResponse"},
    )
    _install_fake_pychromecast(monkeypatch, lambda _info, _zconf: fake_cast)

    auth = SimpleNamespace(
        configured=True,
        async_get_device_auth_token=AsyncMock(return_value={"access_token": "tok"}),
    )
    client = SimpleNamespace(get_devices=AsyncMock(return_value=[]))
    waker = cast_wake.CastWaker(hass, auth, client, poll_interval=0.01, poll_timeout=0.05)
    target = cast_wake.CastTarget(None, "uuid-timeout", "Xiaomi Smart Speaker", info)

    with pytest.raises(RequestError) as err:
        await waker.async_wake(target)
    assert err.value.reason == "cast_connect_timeout"


# ---------------------------------------------------------------------------
# Task 3: Options Flow Cast Authorization tests
# ---------------------------------------------------------------------------


def _make_options_flow(entry_data=None, entry_options=None):
    from custom_components.spotify_proxy.config_flow import SpotifyOptionsFlow
    from custom_components.spotify_proxy.transport import DEFAULTS

    entry = SimpleNamespace(
        entry_id="entry-opt-1",
        title="Spotify Proxy",
        data=dict(entry_data or {}),
        options={**DEFAULTS, **(entry_options or {})},
    )

    reloaded: list[str] = []

    def update_entry(target, *, data=None, options=None, title=None):
        if data is not None:
            target.data = dict(data)
        if options is not None:
            target.options = dict(options)
        if title is not None:
            target.title = title

    async def async_reload(entry_id: str):
        reloaded.append(entry_id)

    hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_update_entry=update_entry,
            async_reload=async_reload,
            async_get_known_entry=lambda _eid: entry,
        )
    )
    flow = SpotifyOptionsFlow()
    flow.hass = hass
    flow.handler = entry.entry_id
    return flow, entry, reloaded


@pytest.mark.asyncio
async def test_options_flow_menu_and_cast_auth_success(monkeypatch):
    """Options init shows menu; cast_auth exchanges PKCE callback and saves cast_token."""
    from custom_components.spotify_proxy import config_flow
    from homeassistant.data_entry_flow import FlowResultType

    flow, entry, _ = _make_options_flow(entry_data={"token": {"access_token": "pub"}})
    init_res = await flow.async_step_init()
    assert init_res["type"] == FlowResultType.MENU
    assert "settings" in init_res["menu_options"]
    assert "cast_auth" in init_res["menu_options"]
    assert "clear_cast_auth" not in init_res["menu_options"]

    form_res = await flow.async_step_cast_auth()
    assert form_res["type"] == FlowResultType.FORM
    assert form_res["step_id"] == "cast_auth"
    auth_url = form_res["description_placeholders"]["authorize_url"]
    state = parse_qs(urlsplit(auth_url).query)["state"][0]

    fake_session = _FakeSession(
        [
            _FakeResponse(
                200,
                {
                    "access_token": "cast-access-1",
                    "refresh_token": "cast-refresh-1",
                    "expires_in": 3600,
                },
            )
        ]
    )

    class _SessionCM:
        async def __aenter__(self):
            return fake_session

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(config_flow, "create_session", lambda _s: _SessionCM())

    done = await flow.async_step_cast_auth(
        {"callback_url": f"{CAST_REDIRECT_URI}?code=pkce-code&state={state}"}
    )
    assert done["type"] == FlowResultType.CREATE_ENTRY
    assert entry.data[CAST_TOKEN]["access_token"] == "cast-access-1"
    assert entry.data["token"]["access_token"] == "pub"


@pytest.mark.asyncio
async def test_options_flow_cast_auth_invalid_callback():
    """Mismatched state re-shows cast_auth form with invalid_cast_callback error."""
    from homeassistant.data_entry_flow import FlowResultType

    flow, entry, _ = _make_options_flow()
    await flow.async_step_cast_auth()
    res = await flow.async_step_cast_auth(
        {"callback_url": f"{CAST_REDIRECT_URI}?code=abc&state=wrong"}
    )
    assert res["type"] == FlowResultType.FORM
    assert res["errors"]["base"] == "invalid_cast_callback"
    assert CAST_TOKEN not in entry.data


@pytest.mark.asyncio
async def test_options_flow_clear_cast_auth():
    """When cast_token is present, menu exposes clear_cast_auth and removes token."""
    from homeassistant.data_entry_flow import FlowResultType

    flow, entry, _ = _make_options_flow(
        entry_data={
            "token": {"access_token": "pub"},
            CAST_TOKEN: {"access_token": "cast-1", "refresh_token": "ref-1"},
        }
    )
    init_res = await flow.async_step_init()
    assert "clear_cast_auth" in init_res["menu_options"]

    confirm_form = await flow.async_step_clear_cast_auth()
    assert confirm_form["type"] == FlowResultType.FORM
    done = await flow.async_step_clear_cast_auth({})
    assert done["type"] == FlowResultType.CREATE_ENTRY
    assert CAST_TOKEN not in entry.data
    assert entry.data["token"]["access_token"] == "pub"


@pytest.mark.asyncio
async def test_options_flow_settings_preserves_cast_token():
    """Updating proxy settings via settings step preserves entry.data[CAST_TOKEN]."""
    from custom_components.spotify_proxy.transport import DEFAULTS
    from homeassistant.const import CONF_NAME
    from homeassistant.data_entry_flow import FlowResultType

    flow, entry, _ = _make_options_flow(
        entry_data={CAST_TOKEN: {"access_token": "keep", "refresh_token": "ref"}}
    )
    res = await flow.async_step_settings(
        {**DEFAULTS, CONF_NAME: "Renamed", "test_connection": False}
    )
    assert res["type"] == FlowResultType.CREATE_ENTRY
    assert entry.title == "Renamed"
    assert entry.data[CAST_TOKEN]["access_token"] == "keep"


# ---------------------------------------------------------------------------
# Task 4: Playback, SpotifyMediaPlayer, and get_devices integration tests
# ---------------------------------------------------------------------------


def _make_fake_waker(targets: list, *, configured: bool = True, wake_device_id: str = "woken-1"):
    from custom_components.spotify_proxy.cast_wake import CastTarget

    cast_targets = [
        t if isinstance(t, CastTarget) else CastTarget(t[0], t[1], t[2], None)
        for t in targets
    ]

    def resolve_target(selection: str):
        q = selection.strip().casefold()
        for t in cast_targets:
            if t.entity_id and t.entity_id.casefold() == q:
                return t
        matches = [t for t in cast_targets if t.friendly_name.casefold() == q]
        return matches[0] if len(matches) == 1 else None

    async def async_wake(target):
        if not configured:
            raise RequestError("cast_auth_required")
        return wake_device_id

    return SimpleNamespace(
        configured=configured,
        available_targets=lambda: list(cast_targets),
        resolve_target=resolve_target,
        async_wake=AsyncMock(side_effect=async_wake),
    )


@pytest.mark.asyncio
async def test_playback_uses_connect_fast_path_when_awake():
    """If speaker is already in Spotify Connect, Cast wake is not invoked."""
    from custom_components.spotify_proxy.playback import Playback

    awake_device = SimpleNamespace(
        device_id="connect-1",
        name="Xiaomi Smart Speaker",
        is_restricted=False,
        is_active=False,
    )
    client = SimpleNamespace(
        get_devices=AsyncMock(return_value=[awake_device]),
        start_playback=AsyncMock(),
    )
    waker = _make_fake_waker([("media_player.xiaomi", "u1", "Xiaomi Smart Speaker")])
    playback = Playback(client, {}, cast_waker=waker)

    await playback.play("spotify:playlist:1111111111111111111111", "Xiaomi Smart Speaker")
    waker.async_wake.assert_not_awaited()
    client.start_playback.assert_awaited_once_with(
        device_id="connect-1", context_uri="spotify:playlist:1111111111111111111111"
    )


@pytest.mark.asyncio
async def test_playback_wakes_explicit_cast_target():
    """Idle Cast target is woken via CastWaker and passed to start_playback."""
    from custom_components.spotify_proxy.playback import Playback

    client = SimpleNamespace(
        get_devices=AsyncMock(return_value=[]),
        start_playback=AsyncMock(),
    )
    waker = _make_fake_waker(
        [("media_player.xiaomi", "u1", "Xiaomi Smart Speaker")],
        wake_device_id="connect-xiaomi-99",
    )
    playback = Playback(client, {}, cast_waker=waker)

    await playback.play("spotify:track:2222222222222222222222", "Xiaomi Smart Speaker")
    waker.async_wake.assert_awaited_once()
    client.start_playback.assert_awaited_once_with(
        device_id="connect-xiaomi-99", uris=["spotify:track:2222222222222222222222"]
    )


@pytest.mark.asyncio
async def test_playback_auto_wakes_sole_cast_speaker_when_unspecified():
    """With 0 Connect devices and no default_device, sole Cast speaker auto-wakes; multiple raise choose_playback_device."""
    from custom_components.spotify_proxy.playback import Playback

    client = SimpleNamespace(
        get_devices=AsyncMock(return_value=[]),
        start_playback=AsyncMock(),
    )
    sole_waker = _make_fake_waker(
        [("media_player.xiaomi", "u1", "Xiaomi Smart Speaker")],
        wake_device_id="connect-sole",
    )
    playback = Playback(client, {}, cast_waker=sole_waker)
    await playback.play("spotify:track:3333333333333333333333")
    sole_waker.async_wake.assert_awaited_once()
    client.start_playback.assert_awaited_once_with(
        device_id="connect-sole", uris=["spotify:track:3333333333333333333333"]
    )

    multi_waker = _make_fake_waker(
        [
            ("media_player.xiaomi", "u1", "Xiaomi Smart Speaker"),
            ("media_player.nest", "u2", "Nest Mini"),
        ]
    )
    playback_multi = Playback(client, {}, cast_waker=multi_waker)
    with pytest.raises(RequestError) as err:
        await playback_multi.play("spotify:track:3333333333333333333333")
    assert err.value.reason == "choose_playback_device"


@pytest.mark.asyncio
async def test_playback_raises_cast_auth_required_when_unconfigured():
    """Targeting a local Cast device without Cast auth raises cast_auth_required."""
    from custom_components.spotify_proxy.playback import Playback

    client = SimpleNamespace(get_devices=AsyncMock(return_value=[]))
    waker = _make_fake_waker(
        [("media_player.xiaomi", "u1", "Xiaomi Smart Speaker")], configured=False
    )
    playback = Playback(client, {}, cast_waker=waker)

    with pytest.raises(RequestError) as err:
        await playback.play("spotify:track:4444444444444444444444", "Xiaomi Smart Speaker")
    assert err.value.reason == "cast_auth_required"


@pytest.mark.asyncio
async def test_playback_transfer_idle_cast_handles_404_gracefully():
    """Waking an idle Cast speaker via transfer(play=False) ignores 404 when nothing is playing."""
    from spotifyaio import SpotifyNotFoundError
    from custom_components.spotify_proxy.playback import Playback

    client = SimpleNamespace(
        get_devices=AsyncMock(return_value=[]),
        transfer_to=AsyncMock(side_effect=SpotifyNotFoundError("no active playback")),
    )
    waker = _make_fake_waker(
        [("media_player.xiaomi", "u1", "Xiaomi Smart Speaker")],
        wake_device_id="connect-xiaomi-idle",
    )
    playback = Playback(client, {}, cast_waker=waker)

    # Should NOT raise when waking an idle speaker with play=False
    await playback.transfer("Xiaomi Smart Speaker", play=False)
    waker.async_wake.assert_awaited_once()
    client.transfer_to.assert_awaited_once_with("connect-xiaomi-idle", play=False)


def test_media_player_features_and_source_list_with_cast():
    """Verify source_list and supported_features when only a wakeable Cast speaker exists."""
    from homeassistant.components.media_player import MediaPlayerEntityFeature
    from spotifyaio.models import ProductType
    from custom_components.spotify_proxy.media_player import SpotifyMediaPlayer
    from custom_components.spotify_proxy.playback import Playback

    coordinator = SimpleNamespace(
        current_user=SimpleNamespace(user_id="user-1", product=ProductType.PREMIUM),
        config_entry=SimpleNamespace(title="Spotify Proxy"),
        data=SimpleNamespace(current_playback=None, position_updated_at=None, playlist=None, dj_playlist=False),
        last_update_success=True,
    )
    device_coordinator = SimpleNamespace(data=[], last_update_success=True)
    waker = _make_fake_waker(
        [("media_player.xiaomi", "u1", "Xiaomi Smart Speaker")], configured=True
    )
    playback = Playback(SimpleNamespace(), {}, cast_waker=waker)
    player = SpotifyMediaPlayer(coordinator, device_coordinator, SimpleNamespace(), playback)

    assert player.source_list == ["Xiaomi Smart Speaker"]
    features = player.supported_features
    assert MediaPlayerEntityFeature.SELECT_SOURCE in features
    assert MediaPlayerEntityFeature.PLAY_MEDIA in features
    assert MediaPlayerEntityFeature.PLAY not in features


# ---------------------------------------------------------------------------
# Final review fix-pass tests (RED -> GREEN)
# ---------------------------------------------------------------------------


def test_parse_callback_handles_non_ascii_state_and_malformed_url():
    """Non-ASCII state and malformed IPv6 URLs raise invalid_cast_callback, not TypeError/ValueError."""
    with pytest.raises(RequestError) as err1:
        cast_auth.parse_callback(
            f"{CAST_REDIRECT_URI}?code=abc&state=سلام", "expected-ascii"
        )
    assert err1.value.reason == "invalid_cast_callback"

    with pytest.raises(RequestError) as err2:
        cast_auth.parse_callback("http://[::1", "expected-ascii")
    assert err2.value.reason == "invalid_cast_callback"


@pytest.mark.asyncio
async def test_cast_waker_accepts_camelcase_access_token_and_waits_for_namespace(monkeypatch):
    """spclient camelCase accessToken, deviceAPI_isGroup, and namespace retry after start_app."""
    from custom_components.spotify_proxy import cast_wake

    class _UnsupportedNamespace(Exception):
        pass

    class _DelayedNamespaceCast(_FakeChromecast):
        def __init__(self):
            super().__init__(
                get_info_response={
                    "type": "getInfoResponse",
                    "payload": {
                        "deviceID": "connect-camel-1",
                        "clientID": "c1",
                        "remoteName": "Xiaomi Smart Speaker",
                    },
                },
                add_user_response={"type": "addUserResponse", "status": 101},
            )
            self._attempts = 0

        def _on_message(self, controller, data: dict):
            if data.get("type") == "getInfo" and self._attempts == 0:
                self._attempts += 1
                raise _UnsupportedNamespace("namespace not ready yet")
            super()._on_message(controller, data)

    info = SimpleNamespace(
        uuid="uuid-camel", friendly_name="Xiaomi Smart Speaker", cast_type="audio"
    )
    hass, _ = _make_fake_cast_hass([info], [])
    fake_cast = _DelayedNamespaceCast()
    _install_fake_pychromecast(monkeypatch, lambda _i, _z: fake_cast)

    auth = SimpleNamespace(
        configured=True,
        async_get_device_auth_token=AsyncMock(
            return_value={"accessToken": "camel-receiver-blob"}
        ),
    )
    connect_device = SimpleNamespace(
        device_id="connect-camel-1",
        name="Xiaomi Smart Speaker",
        is_restricted=False,
        is_active=False,
    )
    calls = 0

    async def fake_get_devices():
        nonlocal calls
        calls += 1
        return [] if calls == 1 else [connect_device]

    client = SimpleNamespace(get_devices=fake_get_devices)
    waker = cast_wake.CastWaker(
        hass, auth, client, handshake_timeout=1.0, poll_interval=0.01, poll_timeout=1.0
    )
    target = cast_wake.CastTarget(None, "uuid-camel", "Xiaomi Smart Speaker", info)

    device_id = await waker.async_wake(target)
    assert device_id == "connect-camel-1"
    get_info_msgs = [m for m in fake_cast.controller.sent_messages if m["type"] == "getInfo"]
    assert "deviceAPI_isGroup" in get_info_msgs[0]["payload"]
    add_user_msgs = [m for m in fake_cast.controller.sent_messages if m["type"] == "addUser"]
    assert add_user_msgs[0]["payload"]["blob"] == "camel-receiver-blob"


def test_discover_cast_targets_excludes_unavailable_disabled_hidden(monkeypatch):
    """Unavailable, disabled, or hidden Cast entities are excluded from discover_cast_targets."""
    from custom_components.spotify_proxy import cast_wake
    from homeassistant.config_entries import ConfigEntryState
    from homeassistant.helpers import entity_registry as er

    info_ok = _make_cast_info("uuid-ok", "Online Speaker")
    info_off = _make_cast_info("uuid-off", "Offline Speaker")
    info_dis = _make_cast_info("uuid-dis", "Disabled Speaker")
    reg_entries = [
        SimpleNamespace(
            entity_id="media_player.online",
            platform="cast",
            domain="media_player",
            unique_id="uuid-ok",
            disabled=False,
            hidden=False,
        ),
        SimpleNamespace(
            entity_id="media_player.offline",
            platform="cast",
            domain="media_player",
            unique_id="uuid-off",
            disabled=False,
            hidden=False,
        ),
        SimpleNamespace(
            entity_id="media_player.disabled",
            platform="cast",
            domain="media_player",
            unique_id="uuid-dis",
            disabled=True,
            hidden=False,
        ),
    ]
    states = {
        "media_player.online": SimpleNamespace(state="idle", name="Living Room Speaker"),
        "media_player.offline": SimpleNamespace(state="unavailable", name="Offline Speaker"),
    }
    browser = SimpleNamespace(
        devices={info_ok.uuid: info_ok, info_off.uuid: info_off, info_dis.uuid: info_dis}
    )
    cast_entry = SimpleNamespace(
        state=ConfigEntryState.LOADED,
        runtime_data=SimpleNamespace(browser=browser),
    )
    hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_entries=lambda domain: [cast_entry] if domain == "cast" else []
        ),
        states=SimpleNamespace(get=lambda eid: states.get(eid)),
    )
    registry = SimpleNamespace(entities={e.entity_id: e for e in reg_entries})
    monkeypatch.setattr(er, "async_get", lambda _h: registry)

    targets = cast_wake.discover_cast_targets(hass)
    assert [t.uuid for t in targets] == ["uuid-ok"]

    # Also resolves by renamed HA display name ("Living Room Speaker")
    resolved = cast_wake.resolve_cast_target(hass, "Living Room Speaker")
    assert resolved is not None
    assert resolved.uuid == "uuid-ok"


def test_load_pychromecast_raises_when_zeroconf_is_none(monkeypatch):
    """When ChromeCastZeroconf.get_zeroconf() returns None, raise cast_not_configured."""
    import sys
    from custom_components.spotify_proxy import cast_wake

    fake_helpers = SimpleNamespace(
        ChromeCastZeroconf=SimpleNamespace(get_zeroconf=lambda: None)
    )
    monkeypatch.setitem(sys.modules, "pychromecast", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "homeassistant.components.cast.helpers", fake_helpers)

    with pytest.raises(RequestError) as err:
        cast_wake._load_pychromecast()
    assert err.value.reason == "cast_not_configured"


@pytest.mark.asyncio
async def test_cast_waker_propagates_cast_auth_required_and_disconnects(monkeypatch):
    """spclient 401 during async_wake disconnects Cast and propagates cast_auth_required."""
    from custom_components.spotify_proxy import cast_wake

    info = _make_cast_info("uuid-401", "Xiaomi Smart Speaker")
    hass, _ = _make_fake_cast_hass([info], [])
    fake_cast = _FakeChromecast(
        get_info_response={
            "type": "getInfoResponse",
            "payload": {"deviceID": "d1", "clientID": "c1"},
        }
    )
    _install_fake_pychromecast(monkeypatch, lambda _i, _z: fake_cast)

    auth = SimpleNamespace(
        configured=True,
        async_get_device_auth_token=AsyncMock(
            side_effect=RequestError("cast_auth_required")
        ),
    )
    client = SimpleNamespace(get_devices=AsyncMock(return_value=[]))
    waker = cast_wake.CastWaker(hass, auth, client)
    target = cast_wake.CastTarget(None, "uuid-401", "Xiaomi Smart Speaker", info)

    with pytest.raises(RequestError) as err:
        await waker.async_wake(target)
    assert err.value.reason == "cast_auth_required"
    assert fake_cast.disconnected is True


@pytest.mark.asyncio
async def test_reauth_and_reconfigure_preserve_cast_token(monkeypatch):
    """Primary reauth and reconfigure preserve entry.data[CAST_TOKEN]."""
    from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_RECONFIGURE
    from custom_components.spotify_proxy import config_flow
    from custom_components.spotify_proxy.application_credentials import (
        SpotifyOAuthImplementation,
    )
    from custom_components.spotify_proxy.const import SPOTIFY_SCOPES
    from custom_components.spotify_proxy.transport import DEFAULTS

    class _FakeClient:
        def __init__(self, *_a, **_kw):
            pass

        def authenticate(self, _tok):
            pass

        async def get_current_user(self):
            return SimpleNamespace(user_id="user-1")

    monkeypatch.setattr(config_flow, "SpotifyClient", _FakeClient)

    for source in (SOURCE_REAUTH, SOURCE_RECONFIGURE):
        existing = SimpleNamespace(
            entry_id="entry-1",
            unique_id="user-1",
            data={
                "auth_implementation": "impl",
                "token": {"access_token": "old"},
                CAST_TOKEN: {"access_token": "cast-keep", "refresh_token": "cast-ref"},
            },
            options=dict(DEFAULTS),
        )
        captured: dict = {}

        flow = config_flow.SpotifyFlowHandler()
        flow.context = {"source": source}
        flow._settings = dict(DEFAULTS)
        impl = SpotifyOAuthImplementation.__new__(SpotifyOAuthImplementation)
        impl.session = object()
        flow.flow_impl = impl
        flow.async_set_unique_id = AsyncMock()
        flow._abort_if_unique_id_mismatch = MagicMock()
        flow._get_reauth_entry = lambda _e=existing: _e
        flow._get_reconfigure_entry = lambda _e=existing: _e

        def fake_update_reload(entry, *, data=None, **_kw):
            captured["data"] = data
            return {"type": "abort", "reason": "reauth_successful"}

        flow.async_update_reload_and_abort = fake_update_reload

        await flow.async_oauth_create_entry(
            {
                "auth_implementation": "impl",
                "token": {
                    "access_token": "new-primary",
                    "scope": " ".join(SPOTIFY_SCOPES),
                },
            }
        )
        assert captured["data"]["token"]["access_token"] == "new-primary"
        assert captured["data"][CAST_TOKEN]["access_token"] == "cast-keep"
