# Changelog

## 1.3.2

- Fixed `aiohttp` JSON decoding for `spclient` responses with non-`application/json` `Content-Type` headers (`content_type=None`).
- Added safe diagnostic warning logs (without tokens or secrets) for every Cast wake-up failure branch.

## 1.3.1

- Fixed Chromecast Spotify wake-up wire protocol to match `spclient` (`clientId`/`deviceId` camelCase JSON with `text/plain;charset=UTF-8`) and `CC32E753` (`md5(friendly_name)` device ID, `controller.launch()`, `tokenType: "accessToken"`, and `addUserResponse`/`addUserError` handling).

## 1.3.0

- Added optional Chromecast wake-up (cold-start) using a refreshable first-party PKCE Cast authorization flow routed through the configured SOCKS5/HTTP proxy.
- Added `CastWaker` and `SpotifyCastController` (`CC32E753` / `getInfo` + `addUser`) reusing Home Assistant's Google Cast discovery to wake idle speakers (such as Xiaomi Smart Speaker) into Spotify Connect.
- Integrated wakeable Cast speakers into `Playback`, `SpotifyMediaPlayer` (`source_list` and `supported_features`), `spotify_proxy.get_devices`, and the Lovelace dashboard card.
- Preserved stored Cast authorization across primary account reauthentication and reconfiguration.

## 1.2.0

- Added Spotify catalog search, play-by-name, play-by-URI, device selection and transfer, and queue actions.
- Added local Cast inventory through Home Assistant and playback on idle devices reachable through Spotify Connect.
- Added a default playback device option, native media search, and an optional dashboard card for discovery and controls.
- Added Core 2026.11.1 coverage and verified existing configuration entries, proxy settings, and media-player IDs load in place.
- Documented upgrade, rollback, and the Spotify public API limits for signed-out Chromecast receivers.

## 1.0.0

- Ported Spotify playback and media browsing from Home Assistant Core 2026.12.3.
- Added entry-scoped SOCKS5 and HTTP CONNECT transport, including OAuth exchange and refresh.
- Added configuration and options flows, connection checks, and specific proxy and Spotify errors.
