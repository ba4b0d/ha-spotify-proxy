# Chromecast Wake-Up (Cold-Start) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Enable `spotify_proxy` to cold-start idle Google Cast speakers (such as Xiaomi Smart Speaker) using a refreshable first-party Spotify desktop OAuth (PKCE) session routed through the integration's existing SOCKS5/HTTP proxy, and seamlessly play Spotify URIs/playlists on them from Home Assistant and the Lovelace card.

**Architecture:** A new `cast_auth.py` module manages the optional PKCE desktop OAuth token (`entry.data["cast_token"]`), token refresh, and `spclient.wg.spotify.com/device-auth/v1/refresh` receiver blob minting over a dedicated proxied `aiohttp.ClientSession` isolated from the primary Web API reauth callback. A new `cast_wake.py` module resolves local Cast targets from Home Assistant's built-in `cast` integration (`CastBrowser.devices`), runs the `pychromecast` `CC32E753` (`getInfo` / `addUser`) handshake off the event loop with per-UUID locking, and polls Spotify Connect until the speaker registers. `Playback`, `SpotifyMediaPlayer`, `services.py`, `config_flow.py`, and `dashboard/spotify-proxy-card.js` integrate wakeable Cast targets transparently.

**Tech Stack:** Python 3.14, Home Assistant Core 2026.11.1+, `aiohttp` / `aiohttp-socks`, `spotifyaio`, `pychromecast` (via HA `cast` integration), `probatio`, vanilla JS Lovelace card, `pytest`.

**Spec:** [2026-12-24-chromecast-wake-design.md](file:///e:/ai%20projects/spotify%20proxy%20ha/docs/superpowers/specs/2026-12-24-chromecast-wake-design.md)

## Global Constraints

- Target platform: Home Assistant Core 2026.11.1+ on Python 3.14 (`requirements-test.txt`).
- All outbound HTTPS traffic to `accounts.spotify.com` and `spclient.wg.spotify.com` MUST route through `transport.create_session(settings)` with TLS verification enabled; all `pychromecast` Cast traffic MUST remain local on the LAN.
- Cast auth errors MUST raise `RequestError` with fixed translation keys and MUST NEVER trigger primary Web API reauth (`on_unauthorized`) or log tokens/blobs/credentials.
- Synchronous `pychromecast` I/O MUST run in `hass.async_add_executor_job`, never on the asyncio event loop.
- Existing `spotify_proxy` installations without Cast auth configured MUST continue working unchanged.
- All tests MUST run offline with mocked `pychromecast` and synthetic local proxy + Spotify endpoints; `node --check dashboard/spotify-proxy-card.js` and `python scripts/build_release.py` must succeed.

## Review Focus

1. **PKCE callback parsing edge cases:** User pastes a full redirected URL with whitespace, a URL with `?error=access_denied`, a URL with a mismatched `state`, or a malformed string → must return `authorization_denied` / `invalid_cast_callback` cleanly (tested in Task 1).
2. **Cast token 401 isolation:** Expired/revoked Cast refresh token or `spclient` 401 → must raise `RequestError("cast_auth_required")` and MUST NOT call the primary entry's `on_unauthorized` callback (tested in Task 1 & Task 4).
3. **Handshake cleanup on LAN failure:** `pychromecast` connection, `getInfo`, or `addUser` fails or times out → `cast.disconnect()` MUST run in `finally`, the per-UUID lock MUST be released, and `RequestError("cast_wake_failed")` is raised (tested in Task 2).
4. **Concurrent wake deduplication:** Two simultaneous wake calls for the same Cast UUID → second caller waits on the per-UUID `asyncio.Lock` and re-checks Spotify Connect devices before launching a duplicate `pychromecast` session (tested in Task 2).
5. **Waking an idle Cast speaker via `select_source` / `select_device` with no active playback:** `transfer(source, play=False)` wakes the Cast speaker and does not crash if Spotify returns 404 because no playback context exists yet (tested in Task 4).

---

### Task 1: Cast PKCE Auth & `spclient` Device-Auth Module (`cast_auth.py`)

**Files:**
- Modify: `custom_components/spotify_proxy/const.py`
- Create: `custom_components/spotify_proxy/cast_auth.py`
- Test: `tests/test_cast_wake.py`

**Interfaces:**
- Consumes: `transport.create_session`, `transport.RequestError`, `transport.TOKEN_URL`
- Produces:
  - `const.CAST_TOKEN = "cast_token"`
  - `const.CAST_CLIENT_ID = "65b708073fc0480ea92a077233ca87bd"`
  - `const.CAST_REDIRECT_URI = "http://127.0.0.1:5588/login"`
  - `const.SPCLIENT_HOST = "spclient.wg.spotify.com"`
  - `cast_auth.PkceChallenge` dataclass (`code_verifier: str`, `code_challenge: str`, `state: str`, `authorize_url: str`)
  - `cast_auth.create_pkce_challenge() -> PkceChallenge`
  - `cast_auth.parse_callback(raw_input: str, expected_state: str) -> str` (returns auth `code`, raises `RequestError("authorization_denied" | "invalid_cast_callback")`)
  - `cast_auth.async_exchange_code(session: ClientSession, code: str, code_verifier: str) -> dict[str, Any]` (returns `{access_token, refresh_token, expires_at, client_id}`)
  - `cast_auth.CastAuthManager(hass, entry, session)` with:
    - `property configured(self) -> bool`
    - `async def async_get_access_token(self) -> str` (auto-refreshes if within 60s of expiry and persists via `hass.config_entries.async_update_entry`)
    - `async def async_get_device_auth_token(self, client_id: str, device_id: str) -> dict[str, Any]` (POSTs to `https://spclient.wg.spotify.com/device-auth/v1/refresh` with desktop bearer token)

- [ ] **Step 1: Write failing unit tests for `cast_auth`**

Create `tests/test_cast_wake.py` with tests covering:
- `test_pkce_challenge_and_callback_parsing`: verifies S256 `code_challenge`, `authorize_url` contains `CAST_CLIENT_ID`, `CAST_REDIRECT_URI`, `state`; `parse_callback` extracts `code` from full URL with whitespace, rejects mismatched `state` (`invalid_cast_callback`), rejects `?error=access_denied` (`authorization_denied`), rejects empty/garbage input (`invalid_cast_callback`).
- `test_cast_auth_exchange_and_refresh`: mocks `ClientSession.post` for `accounts.spotify.com/api/token` (both `authorization_code` and `refresh_token` grants), verifies `expires_at` calculation, auto-refresh when `< 60s` remaining, and persistence into `entry.data["cast_token"]`.
- `test_cast_auth_401_raises_cast_auth_required_without_primary_reauth`: verifies `401` on refresh or `spclient` raises `RequestError("cast_auth_required")` and never invokes a primary `on_unauthorized` callback.
- `test_cast_auth_device_token_request`: verifies `async_get_device_auth_token` POSTs `{"client_id": ..., "device_id": ...}` with `Authorization: Bearer <token>` to `https://spclient.wg.spotify.com/device-auth/v1/refresh` and returns parsed JSON.

- [ ] **Step 2: Run tests to verify they fail**

Run: `.\.venv\Scripts\python.exe -m pytest -p no:pytest_homeassistant.plugins tests/test_cast_wake.py -v`
Expected: FAIL (`ImportError` for `cast_auth` / missing constants).

- [ ] **Step 3: Add Cast constants to `const.py` and implement `cast_auth.py`**

- Add `CAST_TOKEN`, `CAST_CLIENT_ID`, `CAST_REDIRECT_URI`, `CAST_SCOPES`, `SPCLIENT_HOST`, `DEVICE_AUTH_URL = f"https://{SPCLIENT_HOST}/device-auth/v1/refresh"` to `custom_components/spotify_proxy/const.py`.
- Implement `create_pkce_challenge()`, `parse_callback()`, `async_exchange_code()`, and `CastAuthManager` in `custom_components/spotify_proxy/cast_auth.py`.
  - Use `secrets.token_urlsafe` + `hashlib.sha256` + base64url (stripped `=`) for PKCE S256.
  - On HTTP 400/401 from token refresh or `spclient`, raise `RequestError("cast_auth_required")`; on HTTP 400 from initial code exchange, raise `RequestError("cast_auth_failed")`.
  - Never log `code_verifier`, `access_token`, `refresh_token`, or response bodies.

- [ ] **Step 4: Run tests to verify they pass**

Run: `.\.venv\Scripts\python.exe -m pytest -p no:pytest_homeassistant.plugins tests/test_cast_wake.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add custom_components/spotify_proxy/const.py custom_components/spotify_proxy/cast_auth.py tests/test_cast_wake.py
git commit -m "feat: add PKCE Cast auth manager and spclient device-auth helper"
```

---

### Task 2: Cast Discovery & `pychromecast` Receiver Wake-Up (`cast_wake.py`)

**Files:**
- Create: `custom_components/spotify_proxy/cast_wake.py`
- Modify: `tests/test_cast_wake.py`

**Interfaces:**
- Consumes: `CastAuthManager.configured`, `CastAuthManager.async_get_device_auth_token`, `SpotifyProxyClient.get_devices`, `playback.controllable`, `transport.RequestError`
- Produces:
  - `cast_wake.SPOTIFY_CAST_APP_ID = "CC32E753"`
  - `cast_wake.SPOTIFY_CAST_NAMESPACE = "urn:x-cast:com.spotify.chromecast.secure.v1"`
  - `cast_wake.CastTarget` dataclass (`entity_id: str | None`, `uuid: str`, `friendly_name: str`, `cast_info: Any`)
  - `cast_wake.discover_cast_targets(hass: HomeAssistant) -> list[CastTarget]` (reads HA `cast` config entries' `runtime_data.browser.devices` and correlates `entity_id` via entity registry `unique_id`)
  - `cast_wake.resolve_cast_target(hass: HomeAssistant, selection: str) -> CastTarget | None` (matches by `entity_id` or case-insensitive `friendly_name`; raises `RequestError("ambiguous_device")` on multiple name matches)
  - `cast_wake.CastWaker(hass, auth: CastAuthManager, client: SpotifyProxyClient)` with:
    - `property configured(self) -> bool`
    - `def available_targets(self) -> list[CastTarget]`
    - `def resolve_target(self, selection: str) -> CastTarget | None`
    - `async def async_wake(self, target: CastTarget) -> str` (returns newly registered Spotify Connect `device_id`)

- [ ] **Step 1: Write failing tests for `cast_wake`**

Add tests in `tests/test_cast_wake.py` (with a lightweight fake `pychromecast` module / `Chromecast` / `BaseController` injected via monkeypatch):
- `test_resolve_cast_target_by_entity_id_and_name`: resolves by `media_player.xiaomi_smart_speaker` and by `"Xiaomi Smart Speaker"` (case-insensitive), returns `None` when unknown, raises `RequestError("ambiguous_device")` when two targets share a friendly name.
- `test_cast_waker_happy_path`: verifies `async_wake` connects via `get_chromecast_from_cast_info`, launches `CC32E753`, sends `getInfo`, calls `auth.async_get_device_auth_token(client_id, device_id)`, sends `addUser`, disconnects `cast`, polls `client.get_devices()`, and returns the Connect `device_id`.
- `test_cast_waker_disconnects_and_releases_lock_on_failure`: simulates `getInfo` timeout / `addUser` failure → asserts `cast.disconnect()` was called, raises `RequestError("cast_wake_failed")`, and a subsequent wake call can acquire the lock.
- `test_cast_waker_deduplicates_concurrent_wake`: launches two concurrent `async_wake(target)` calls for the same UUID; after the first completes and populates `client.get_devices()`, the second returns the Connect `device_id` without opening a second `Chromecast` connection.
- `test_cast_waker_connect_timeout`: `addUser` succeeds, `client.get_devices()` never lists the device → raises `RequestError("cast_connect_timeout")`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `.\.venv\Scripts\python.exe -m pytest -p no:pytest_homeassistant.plugins tests/test_cast_wake.py -v`
Expected: FAIL (`ImportError` for `cast_wake`).

- [ ] **Step 3: Implement `cast_wake.py`**

- Import `pychromecast` lazily inside the wake execution path so `spotify_proxy` still loads if `cast` / `pychromecast` is not installed; raise `RequestError("cast_not_configured")` if `pychromecast` or HA's `cast` `CastBrowser` is unavailable.
- Implement `SpotifyCastController` (dynamically subclassing `pychromecast.controllers.BaseController` when `pychromecast` is imported) with thread-safe `threading.Event` synchronization for `getInfoResponse` and `addUserResponse` over `urn:x-cast:com.spotify.chromecast.secure.v1`.
- In `CastWaker.async_wake(target)`:
  - Check `if not self.auth.configured: raise RequestError("cast_auth_required")`.
  - Acquire per-UUID `asyncio.Lock`.
  - Re-check `client.get_devices()` first (handles concurrent callers).
  - Step A (executor): connect `Chromecast`, `wait(timeout=10)`, launch `CC32E753`, call `getInfo` -> returns `(cast, controller, info)`.
  - Step B (async): call `auth.async_get_device_auth_token(info["clientID"], info["deviceID"])`.
  - Step C (executor, inside `try ... finally: cast.disconnect()`): send `addUser` with returned token/blob and wait for `addUserResponse` (`status == 101`).
  - Step D (async): poll `client.get_devices()` up to 12 seconds (1.0s interval) matching `device.device_id == info["deviceID"]` or case-insensitive `device.name in (info.get("remoteName"), target.friendly_name)`; raise `RequestError("cast_connect_timeout")` if not found.

- [ ] **Step 4: Run tests to verify they pass**

Run: `.\.venv\Scripts\python.exe -m pytest -p no:pytest_homeassistant.plugins tests/test_cast_wake.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add custom_components/spotify_proxy/cast_wake.py tests/test_cast_wake.py
git commit -m "feat: add CastWaker and SpotifyCastController for Chromecast cold-start"
```

---

### Task 3: Options Flow Cast Authorization UI & Translations (`config_flow.py`, `strings.json`, `translations/en.json`)

**Files:**
- Modify: `custom_components/spotify_proxy/config_flow.py`
- Modify: `custom_components/spotify_proxy/strings.json`
- Modify: `custom_components/spotify_proxy/translations/en.json`
- Modify: `tests/test_spotify_proxy.py` (update existing options flow test to select `"settings"` from the `init` menu)
- Modify: `tests/test_cast_wake.py`

**Interfaces:**
- Consumes: `cast_auth.create_pkce_challenge`, `cast_auth.parse_callback`, `cast_auth.async_exchange_code`, `const.CAST_TOKEN`, `transport.create_session`, `transport.settings_for`
- Produces:
  - `SpotifyOptionsFlow` menu (`init` → `settings`, `cast_auth`, and `clear_cast_auth` when `CAST_TOKEN` is stored)
  - Translation keys in `config.error`, `options.error`, `exceptions`: `cast_not_configured`, `cast_auth_required`, `cast_auth_failed`, `cast_wake_failed`, `cast_connect_timeout`, `invalid_cast_callback`.

- [ ] **Step 1: Write failing tests for `SpotifyOptionsFlow` Cast auth steps**

Add tests in `tests/test_cast_wake.py`:
- `test_options_flow_menu_and_cast_auth_success`: opens options flow (`init` returns `FlowResultType.MENU` with `settings` and `cast_auth`), enters `cast_auth`, receives `authorize_url` in `description_placeholders`, submits valid callback URL, verifies `entry.data["cast_token"]` is saved and `entry.options` are preserved.
- `test_options_flow_cast_auth_invalid_callback`: submits mismatched `state` → re-shows `cast_auth` form with `errors["base"] == "invalid_cast_callback"`.
- `test_options_flow_clear_cast_auth`: when `entry.data["cast_token"]` exists, `init` menu includes `clear_cast_auth`; confirming removes `cast_token` from `entry.data` and reloads entry.
- `test_options_flow_settings_preserves_cast_token`: updating proxy settings via `settings` step does not remove `entry.data["cast_token"]`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `.\.venv\Scripts\python.exe -m pytest -p no:pytest_homeassistant.plugins tests/test_cast_wake.py -v`
Expected: FAIL.

- [ ] **Step 3: Update `config_flow.py`, `strings.json`, and `translations/en.json`**

- Refactor `SpotifyOptionsFlow`:
  - `async_step_init`: show menu (`settings`, `cast_auth`, plus `clear_cast_auth` if `CAST_TOKEN in self.config_entry.data`).
  - `async_step_settings`: existing proxy/name/default_device form (previously `async_step_init`).
  - `async_step_cast_auth`: generate `PkceChallenge` on first render, show form with `callback_url` text field and `description_placeholders={"authorize_url": challenge.authorize_url}`; on submit parse callback, exchange code through `create_session(settings_for(self.config_entry.options))`, save `CAST_TOKEN` into `self.config_entry.data` via `async_update_entry`, and finish (triggering reload via `OptionsFlowWithReload` or `async_reload`).
  - `async_step_clear_cast_auth`: confirmation form that strips `CAST_TOKEN` from `self.config_entry.data` and reloads entry.
- Add all new step strings and the 6 error/exception translation keys to both `strings.json` and `translations/en.json` (keep both files synchronized).

- [ ] **Step 4: Run tests to verify they pass**

Run: `.\.venv\Scripts\python.exe -m pytest -p no:pytest_homeassistant.plugins tests/test_cast_wake.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add custom_components/spotify_proxy/config_flow.py custom_components/spotify_proxy/strings.json custom_components/spotify_proxy/translations/en.json tests/test_cast_wake.py
git commit -m "feat: add Cast wake-up PKCE authorization to Options Flow"
```

---

### Task 4: Wire Cast Wake-Up into Runtime, `Playback`, `SpotifyMediaPlayer`, and `services.py`

**Files:**
- Modify: `custom_components/spotify_proxy/__init__.py`
- Modify: `custom_components/spotify_proxy/coordinator.py`
- Modify: `custom_components/spotify_proxy/playback.py`
- Modify: `custom_components/spotify_proxy/media_player.py`
- Modify: `custom_components/spotify_proxy/services.py`
- Modify: `tests/test_spotify_proxy.py` (update any strict `get_devices` equality assertions for `cast_wake_configured` / `wakeable`)
- Modify: `tests/test_cast_wake.py`

**Interfaces:**
- Consumes: `CastAuthManager`, `CastWaker`, `CastTarget`, `cast_wake.discover_cast_targets`
- Produces:
  - `SpotifyData` gains `cast_http_session: ClientSession` and `cast_waker: CastWaker`
  - `Playback(client, options, cast_waker: CastWaker | None = None)`
  - `Playback.target_id(selection=None, *, use_default=True, allow_cast_wake=True) -> str`
  - `get_devices` response includes `"cast_wake_configured": bool` and `"wakeable": bool` per item in `"chromecast"`

- [ ] **Step 1: Write failing tests for `Playback`, `SpotifyMediaPlayer`, and `get_devices` integration**

Add tests in `tests/test_cast_wake.py`:
- `test_playback_uses_connect_fast_path_when_awake`: speaker is already in Spotify Connect → `cast_waker.async_wake` is NOT called.
- `test_playback_wakes_explicit_cast_target`: speaker is idle (not in Connect) → `playback.play(uri, "Xiaomi Smart Speaker")` calls `cast_waker.async_wake` and then `client.start_playback(device_id=...)`.
- `test_playback_auto_wakes_sole_cast_speaker_when_unspecified`: 0 Connect devices, no `default_device`, 1 wakeable Cast speaker → `playback.play(uri)` wakes it; with 2 wakeable Cast speakers raises `RequestError("choose_playback_device")`.
- `test_playback_raises_cast_auth_required_when_unconfigured`: target matches local Cast device but `cast_waker.configured` is False → raises `RequestError("cast_auth_required")`.
- `test_playback_transfer_idle_cast_handles_404_gracefully`: `playback.transfer("Xiaomi Smart Speaker", play=False)` wakes the Cast speaker and does not raise if `client.transfer_to(..., play=False)` returns `SpotifyNotFoundError` because no active playback exists yet.
- `test_media_player_features_and_source_list_with_cast`: when 0 Connect devices and 1 wakeable Cast speaker exist, `source_list` contains `"Xiaomi Smart Speaker"`, `supported_features` includes `SELECT_SOURCE` and `PLAY_MEDIA`, and does NOT include `PLAY` (`resume` stays Connect-only).

- [ ] **Step 2: Run tests to verify they fail**

Run: `.\.venv\Scripts\python.exe -m pytest -p no:pytest_homeassistant.plugins tests/test_cast_wake.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement wiring across `__init__.py`, `coordinator.py`, `playback.py`, `media_player.py`, `services.py`**

- `__init__.py` & `coordinator.py`:
  - Create `cast_http_session = create_session(settings)` (NO `on_unauthorized` callback) and register `close` on unload + `EVENT_HOMEASSISTANT_CLOSE`.
  - Instantiate `cast_auth = CastAuthManager(hass, entry, cast_http_session)` and `cast_waker = CastWaker(hass, cast_auth, spotify)`.
  - Pass `cast_waker` to `Playback(spotify, entry.options, cast_waker)` and store on `SpotifyData`.
- `playback.py`:
  - Update `Playback.target_id(selection, *, use_default=True, allow_cast_wake=True)`:
    - Try `resolve_device(devices, target)`.
    - On `RequestError("device_not_available")` when `allow_cast_wake` and `target` and `self.cast_waker`: resolve Cast target; if found, wake via `self.cast_waker.async_wake(cast_target)` (which raises `cast_auth_required` if unconfigured).
    - On `RequestError("no_playback_device")` when `allow_cast_wake` and not `target` and `self.cast_waker` and `self.cast_waker.configured`: check `targets = self.cast_waker.available_targets()`; if `len(targets) == 1` wake `targets[0]`; if `len(targets) > 1` raise `RequestError("choose_playback_device")`.
  - In `Playback.transfer(selection, *, play)`: track whether the target was just woken via Cast; if woken and `not play` and `transfer_to` raises `SpotifyNotFoundError`, treat wake-up as complete instead of raising `device_not_available`.
  - Keep `resume()` and `enqueue()` using `allow_cast_wake=False`.
  - Update `cast_devices(hass, *, wake_configured: bool = False)` to include `"wakeable": wake_configured and available`.
- `media_player.py`:
  - Update `source_list` to include wakeable Cast friendly names not already in Connect (case-insensitive dedup).
  - Update `supported_features`: `PLAY` remains gated on Connect/active playback; `SELECT_SOURCE` enabled if Connect or wakeable Cast targets exist; `PLAY_MEDIA` enabled if Connect exists OR (wakeable Cast targets exist AND (`playback.default_device` is set OR `len(wakeable_cast) == 1`)).
- `services.py`:
  - Update `get_devices` to return `"cast_wake_configured": bool(playback.cast_waker and playback.cast_waker.configured)` and pass `wake_configured` to `cast_devices`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `.\.venv\Scripts\python.exe -m pytest -p no:pytest_homeassistant.plugins tests/test_cast_wake.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add custom_components/spotify_proxy/__init__.py custom_components/spotify_proxy/coordinator.py custom_components/spotify_proxy/playback.py custom_components/spotify_proxy/media_player.py custom_components/spotify_proxy/services.py tests/test_cast_wake.py
git commit -m "feat: integrate Cast wake-up into Playback, media player, and get_devices"
```

---

### Task 5: Lovelace Card Updates & Documentation (`spotify-proxy-card.js`, `docs/`, `README.md`)

**Files:**
- Modify: `dashboard/spotify-proxy-card.js`
- Modify: `docs/reference.md`
- Modify: `docs/actions.md`
- Modify: `README.md`

**Interfaces:**
- Consumes: `spotify_proxy.get_devices` response (`spotify_connect`, `chromecast` with `wakeable`, `cast_wake_configured`)

- [ ] **Step 1: Update `dashboard/spotify-proxy-card.js`**

- In `loadDevices()`:
  - Read `{ spotify_connect, chromecast, cast_wake_configured }`.
  - Track Connect device names (lowercased) to avoid duplicates.
  - Append available `chromecast` devices where `device.wakeable` is true and not already in Connect as `new Option(`${device.name} (Cast)`, device.entity_id || device.name)`.
  - If no devices were added (only `"Default or active"`):
    - If `chromecast.some((d) => d.available)` and `!cast_wake_configured`, set status to `"Cast devices found on the LAN. Authorize Cast wake-up in Spotify Proxy options or start Spotify on the speaker."`
    - Otherwise `"No available Spotify Connect devices."`

- [ ] **Step 2: Validate JavaScript syntax and release build**

Run: `node --check dashboard/spotify-proxy-card.js`
Expected: Exit code 0, no syntax errors.

- [ ] **Step 3: Update documentation (`README.md`, `docs/reference.md`, `docs/actions.md`)**

- Update `docs/reference.md` to document the opt-in PKCE Cast wake-up flow, its proxy routing, and the unchanged requirement that the Cast speaker streams directly from Spotify.
- Update `docs/actions.md` to document `cast_wake_configured`, `wakeable`, and Cast target resolution in `play_uri`, `play_by_name`, `select_device`, `transfer_playback`, and `get_devices`.
- Update `README.md` setup/troubleshooting notes for **Configure → Cast Wake-up Authorization**.

- [ ] **Step 4: Run full verification suite**

Run:
- `.\.venv\Scripts\python.exe -m pytest -p no:pytest_homeassistant.plugins tests/test_cast_wake.py -v`
- `node --check dashboard/spotify-proxy-card.js`
- `.\.venv\Scripts\python.exe scripts/build_release.py`
Expected: All pass cleanly.

- [ ] **Step 5: Commit**

```bash
git add dashboard/spotify-proxy-card.js docs/reference.md docs/actions.md README.md
git commit -m "feat: expose wakeable Cast devices in card and document Cast wake-up"
```
