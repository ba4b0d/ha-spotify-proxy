# Design: Chromecast Wake-Up (Cold-Start) for Spotify Proxy

**Date:** 2026-12-24
**Status:** Draft (pending review & approval)
**Target Integration:** `spotify_proxy` (Home Assistant Core 2026.11.1+)

## Intent and Why

`spotify_proxy` already provides full Spotify library browsing (playlists, saved tracks, catalog search) and playback control through a configured SOCKS5/HTTP proxy, and it lists local Google Cast devices from Home Assistant's built-in `cast` integration. However, Spotify's public Web API can only start playback on devices that are already active in Spotify Connect.

The user has a **Xiaomi Smart Speaker** (Google Cast / Chromecast built-in) that can stream directly from Spotify once woken up, and wants to select it and start playback (playlists, tracks, etc.) directly from `spotify_proxy` in Home Assistant without having to manually open Spotify on their phone first to wake the speaker.

## Goals

1. **Cold-start idle Chromecast speakers** (such as the Xiaomi Smart Speaker) from `spotify_proxy` so they appear in Spotify Connect and start playing requested Spotify URIs/playlists.
2. **Route all Spotify Cast auth traffic through the existing proxy** (`transport.py` SOCKS5/HTTP session with TLS verification), while keeping local Cast socket traffic on the LAN.
3. **Use a refreshable first-party OAuth (PKCE) session** for Cast receiver authentication (Spotcast v6 model) instead of brittle browser cookie (`sp_dc`) scraping.
4. **Seamless UX across HA and the Lovelace card:**
   - Selecting or playing to a Chromecast device by friendly name, Cast `entity_id`, or `default_device` works transparently across `play_uri`, `play_by_name`, `select_device`, `transfer_playback`, `media_player.play_media`, and `media_player.select_source`.
   - If the speaker is already awake in Spotify Connect, use Spotify Connect directly (fast path, no Cast launch).
   - `media_player.source_list` and `dashboard/spotify-proxy-card.js` expose wakeable Cast speakers alongside active Spotify Connect devices.
5. **Opt-in and backward-compatible:** Existing `spotify_proxy` installations keep working with zero changes if Cast wake-up is not configured.

## Non-Goals

- **Audio stream proxying:** The Cast speaker streams audio directly from Spotify over its own network connection (confirmed working on the user's Xiaomi Smart Speaker).
- **Standalone mDNS discovery:** `spotify_proxy` relies on Home Assistant's built-in `cast` integration (`after_dependencies: ["cast"]`) rather than running its own Zeroconf browser.
- **`sp_dc` cookie or password authentication:** No browser cookies or Spotify passwords are collected or stored.
- **Non-Cast cold-start protocols:** AirPlay, Sonos, DLNA, and Alexa wake-up are out of scope.

## Anti-Goals

- Breaking existing Spotify Web API OAuth entries, proxy settings, or Spotify Connect playback on upgrade.
- Triggering main Web API reauthentication (`ConfigEntryAuthFailed`) when only the optional Cast token expires or fails.
- Blocking Home Assistant's asyncio event loop with synchronous `pychromecast` network calls.
- Logging or exposing tokens, auth blobs, or proxy credentials in errors or diagnostics (maintain `RequestError` fixed translation keys).

## Constraints

- **Platform:** Home Assistant Core 2026.11.1+ on Python 3.14 (`requirements-test.txt`).
- **Proxy isolation:** All outbound HTTPS calls to `accounts.spotify.com` and `spclient.wg.spotify.com` MUST use `spotify_proxy`'s configured SOCKS5/HTTP proxy transport with TLS verification enabled. All `pychromecast` Cast protocol traffic MUST stay local on the LAN.
- **Cast dependency:** Uses HA's `cast` integration (`config_entry.runtime_data.browser.devices` and `ChromeCastZeroconf.get_zeroconf()`). If `cast` is not configured or `pychromecast` is not installed, `spotify_proxy` continues working for Spotify Connect and reports a translated error only when Cast wake-up is attempted.
- **Testability:** Full pytest suite must run offline with mocked `pychromecast` and synthetic local proxy + Spotify endpoints.

## Approaches Considered

1. **Approach 1 (Selected): Built-in Cast wake-up using refreshable first-party Desktop OAuth (PKCE) over `spotify_proxy`'s proxy (Spotcast v6 model)**
   - *How:* Add an optional Cast authorization step in Options Flow (PKCE with Spotify's first-party desktop client ID), store the refreshable Cast token in the config entry, launch the Spotify Cast app (`CC32E753`) via `pychromecast`, mint a receiver auth payload via `spclient` over the existing proxy, and hand off playback to the existing `Playback` engine once the speaker registers in Spotify Connect.
   - *Trade-offs:* Uses Spotify's unofficial first-party Cast auth endpoints (same as Spotcast v6), requiring a second one-time authorization step for Cast; in return, everything works inside `spotify_proxy` through its SOCKS5/HTTP proxy with automatic token refresh and no cookie expiration churn.
2. **Approach 2: Built-in Cast wake-up using `sp_dc` browser cookie**
   - *Trade-offs:* Simpler initial form, but fragile due to Spotify's TOTP restrictions on web-player token endpoints and periodic manual cookie rotation.
3. **Approach 3: Keep `spotify_proxy` public-API-only and delegate Cast to Music Assistant / external Spotcast**
   - *Trade-offs:* Keeps codebase strictly on Spotify's public Web API, but external tools do not share `spotify_proxy`'s per-integration SOCKS5/HTTP proxy and break the single-integration experience.

**Decision:** User selected **Approach 1**.

## Architecture and Components

### 1. Cast Authorization Flow & Token Storage (`config_flow.py`, `cast_auth.py`)

- **Storage:** Store the optional Cast OAuth token bundle (`access_token`, `refresh_token`, `expires_at`, `client_id`) under `entry.data["cast_token"]` (separate from `entry.options` so proxy edits in Options Flow never overwrite it).
- **Authorization UX (Options Flow):**
  - Add a menu or action in `SpotifyOptionsFlow` (e.g., **Proxy & Device Settings** vs. **Cast Wake-up Authorization**).
  - Because Spotify's first-party desktop OAuth client redirects to a loopback URI (e.g. `http://127.0.0.1:.../login`), HA's web redirect cannot catch it automatically. The Options Flow step:
    1. Generates PKCE `code_verifier`, `code_challenge` (S256), and `state`, and displays the authorize URL for the user to open in their browser.
    2. Prompts the user to paste the final redirected URL (or authorization code) from their browser address bar after approving.
    3. Validates `state`, exchanges the authorization code at `https://accounts.spotify.com/api/token` **through `create_session(settings)`**, and saves `cast_token` into `entry.data` (reloading the entry).
  - Also provide a **Remove Cast authorization** option to clear `cast_token` cleanly.
- **Token Refresh & Session Isolation:**
  - Create a dedicated `aiohttp.ClientSession` (or call `create_session(settings)` without the public-API `on_unauthorized` callback) for Cast auth / `spclient` requests so a 401 on the Cast token raises `RequestError("cast_auth_required")` instead of triggering reauth on the primary Spotify Web API entry.
  - Refresh `cast_token` automatically with `grant_type=refresh_token` whenever within 60 seconds of expiry, persisting updated tokens via `hass.config_entries.async_update_entry`.

### 2. Cast Discovery & Receiver Wake-Up (`cast_wake.py`)

- **Discovery Reuse:**
  - Read `CastInfo` objects from Home Assistant's loaded `cast` config entry (`cast_entry.runtime_data.browser.devices`).
  - Match a target selection string against:
    1. HA `cast` `media_player` `entity_id` (resolve `entity_id` -> entity registry `unique_id` -> `CastInfo.uuid`).
    2. `CastInfo.friendly_name` (case-insensitive exact match).
  - Handle ambiguous friendly names cleanly (`ambiguous_device`).
- **Receiver Handshake (`SpotifyCastController`):**
  - Subclass `pychromecast.controllers.BaseController` targeting App ID `CC32E753` and namespace `urn:x-cast:com.spotify.chromecast.secure.v1`.
  - Split blocking LAN Cast I/O from async proxied HTTP I/O cleanly:
    1. In executor thread: connect to `Chromecast` via `pychromecast.get_chromecast_from_cast_info(cast_info, ChromeCastZeroconf.get_zeroconf())`, `wait()`, launch `CC32E753`, send `getInfo`, and return receiver metadata (`deviceID`, `clientID`, `remoteName`, etc.).
    2. In asyncio event loop: use the proxied `ClientSession` and valid desktop `access_token` to request the receiver credential payload from Spotify's `spclient` device-auth endpoint.
    3. In executor thread: send `addUser` with the receiver credential payload on the same `SpotifyCastController`, await `addUserResponse` confirmation, and cleanly disconnect the temporary Cast client in a `finally` block.
  - Guard concurrent wake attempts for the same Cast UUID with an `asyncio.Lock` so rapid double-clicks don't race.
- **Connect Registration Wait:**
  - After `addUser` succeeds, poll `SpotifyProxyClient.get_devices()` until a controllable Spotify Connect device matching the receiver's `deviceID` or `remoteName`/`friendly_name` appears (bounded timeout, e.g., ~10–12 seconds).
  - If it does not appear in time, raise `RequestError("cast_connect_timeout")`.

### 3. Playback Resolution & Entity Integration (`playback.py`, `media_player.py`, `services.py`)

- **`Playback.target_id(selection, *, use_default=True, allow_cast_wake=True)`:**
  1. Fetch current Spotify Connect devices and try `resolve_device(devices, target)` first.
  2. If `allow_cast_wake` is True and `resolve_device` fails:
     - **Explicit target or `default_device` (`target` is non-empty, `device_not_available`):** Check if `target` resolves to an available local Cast device. If not, re-raise `device_not_available`. If Cast auth is not configured, raise `RequestError("cast_auth_required")`. Otherwise invoke `cast_wake.async_wake(target)` and return the newly active Spotify Connect `device_id`.
     - **Unspecified target (`target` is empty, `no_playback_device`) *(architectural call)*:** Mirror Spotify Connect's sole-device fallback — if Cast auth is configured and **exactly one** available Cast device exists on the LAN, auto-wake it; if multiple available Cast devices exist, raise `RequestError("choose_playback_device")`; otherwise re-raise `no_playback_device`.
  3. `play()`, `start()`, `transfer()` use `allow_cast_wake=True`; `resume()` and `enqueue()` keep `allow_cast_wake=False` (they operate on an already-active playback session).
- **`media_player.py`:**
  - `source_list`: return sorted controllable Spotify Connect device labels plus (when Cast wake is configured) available Cast device friendly names not already present in Connect.
  - `supported_features` *(architectural call)*:
    - Keep `PLAY` gated on controllable Spotify Connect devices or active playback (since `resume()` does not wake idle Cast speakers).
    - Grant `SELECT_SOURCE` whenever controllable Connect devices OR wakeable Cast devices exist.
    - Grant `PLAY_MEDIA` whenever controllable Connect devices exist, OR wakeable Cast devices exist and either `default_device` is set or there is a sole wakeable Cast device (so HA's Media Browser `can_play` matches what `play_media` can actually execute).
  - `async_select_source(source)`: delegates to `playback.transfer(source, play=False)` (or wakes the Cast speaker cleanly when idle without failing on an empty transfer).
- **`services.py` (`get_devices`):**
  - Keep existing `default_device`, `spotify_connect`, and `chromecast` keys.
  - Add `cast_wake_configured: bool` at top level and `wakeable: bool` on each `chromecast` item.

### 4. Lovelace Dashboard Card (`dashboard/spotify-proxy-card.js`)

- In `loadDevices()`:
  - Populate `#device` with controllable Spotify Connect devices.
  - When `cast_wake_configured` is true, also append available `chromecast` devices not already in `spotify_connect` (labeled clearly, e.g., `Xiaomi Smart Speaker (Cast)` with value set to the Cast `entity_id` or friendly name).
  - When `cast_wake_configured` is false and only Chromecast devices are present, show a concise status hint directing the user to **Configure → Cast Wake-up Authorization**.

### 5. Error Keys & Translations (`strings.json`, `translations/en.json`)

Add fixed translation keys (no raw upstream text):
- `cast_not_configured`
- `cast_auth_required`
- `cast_auth_failed`
- `cast_wake_failed`
- `cast_connect_timeout`
- `invalid_cast_callback`

## What's Left to the Builder

- Exact desktop OAuth client parameters (scopes, redirect URI, `spclient` device-auth request/response fields) verified against `Mincka/spotcast` 6.6.x.
- Exact polling interval, retry count, and `pychromecast` connection timeout values.
- Behavior of `async_select_source` / `select_device` when a Cast device is woken up while no Spotify playback is currently active (e.g., wake the receiver without failing on an empty `transfer_playback` call, or handle 404 gracefully).
- `manifest.json` / `requirements-test.txt` dependency handling for `pychromecast` and `pytest` mocking strategy.
- Updating `docs/reference.md`, `docs/actions.md`, and `README.md` to document Cast wake-up setup and behavior.
