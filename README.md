# Spotify Proxy for Home Assistant

Spotify Proxy 1.3.0 is a standalone custom integration for Home Assistant Core 2026.11.1 or later. Search the Spotify catalog, browse your library, and start playback on an available Spotify Connect device from Home Assistant. The integration uses a dedicated async HTTP session for the Spotify Web API, OAuth token exchange and refresh, and current-track artwork fetched by Home Assistant. When enabled, the proxy is required for those connections.

The browser opens Spotify's normal sign-in page and follows Home Assistant's OAuth callback. Spotify Connect devices stream through their own network connections, and media browser thumbnails returned as external URLs load in the frontend.

## Existing installations

Follow the [upgrade and rollback guide](docs/upgrade.md) to update the existing integration in place. Your config entry, player entity and proxy settings carry forward.

## Installation

**Manual.** Extract the release ZIP into Home Assistant's configuration directory. Confirm that `/config/custom_components/spotify_proxy/manifest.json` exists, then restart Home Assistant.

**HACS.** In HACS, open **Custom repositories**, enter the GitHub URL where this repository is hosted, and select **Integration**. Download **Spotify Proxy**, then restart Home Assistant. HACS installs the component from the repository tree. [HACS custom repositories](https://hacs.xyz/docs/faq/custom_repositories/)

## Configure Spotify and the proxy

1. In the [Spotify Developer Dashboard](https://developer.spotify.com/dashboard), create or select a Web API app. Add `https://my.home-assistant.io/redirect/oauth` as a redirect URI when My Home Assistant is enabled. Otherwise register the exact HTTPS Home Assistant frontend URL followed by `/auth/external/callback`. A LAN HTTP URL is invalid with Spotify. [Redirect URI rules](https://developer.spotify.com/documentation/web-api/concepts/redirect_uri)
2. In Home Assistant, open **Settings → Devices & services → ⋮ → Application credentials** and add the Spotify app's client ID and secret for **Spotify Proxy**. Authorize the intended Spotify account for the app in the Spotify dashboard if required by its access tier.
3. Add **Spotify Proxy** from **Settings → Devices & services → Add integration**. The defaults are SOCKS5, `192.168.100.67:10808`, remote DNS enabled and a 15-second timeout. Use **HTTP** for an HTTP CONNECT proxy. Enter proxy authentication only if the proxy requires it.
4. Leave **Test connection** checked to verify both Spotify HTTPS endpoints before proceeding. This uses no Spotify credentials. Continue to Spotify in the browser and authorize the requested scopes.
5. Use **Configure → Proxy and device settings** on the integration entry to update its name, proxy or timeout. Blank proxy password preserves the saved value. Choose **Clear saved proxy password** to remove it. A successful options save reloads the entry using the new settings.
6. To start playback on a specific device by default, enter a Spotify Connect device name/ID or a Chromecast name/`entity_id` in **Default Spotify Connect or Cast device**. Find available targets with the `spotify_proxy.get_devices` action. To see and wake local Chromecast speakers, configure Home Assistant's built-in Google Cast integration and run **Configure → Cast wake-up authorization** (open the link, approve access, and paste the redirected `127.0.0.1` URL back into Home Assistant).

Spotify and proxy credentials are stored in Home Assistant's config storage. Protect Home Assistant backups. TLS verification stays enabled. The browser receives Spotify sign-in credentials directly, and this integration never asks for a Spotify account password.

## Playback and troubleshooting

- Use the media player entity in dashboards, scripts and automations. See the [action reference](docs/actions.md) and [dashboard examples](docs/dashboard.md). Playback, volume, queue and library access depend on your Spotify account, app tier and device capabilities.
- To cold-start an idle Chromecast speaker (such as a Xiaomi Smart Speaker) directly from Home Assistant, complete **Configure → Cast wake-up authorization**. The speaker still streams audio over its own network connection and needs direct access to Spotify. See [Spotcast reference and receiver limits](docs/reference.md).
- For a proxy connection or authentication error, verify the mixed port, protocol, reachability from the HA VM and proxy credentials. Remote DNS changes SOCKS5 destination resolution. An HTTP proxy resolves the destination when processing CONNECT.
- If the test succeeds but authorization fails in the browser, confirm the exact callback URL and the client ID. For an invalid client error during token exchange, check the Application Credentials entry. If the configured client secret changed, add the updated credentials and use **Reconfigure** to authorize with them.
- When Spotify rejects the access or refresh token, use the reauthentication prompt. When Spotify rate-limits Web API requests, the integration pauses them for the retry interval.
- An ambiguous Spotify 403 indicates an app/account/API access issue. Check the app's access tier and authorized users. A response that explicitly identifies a region restriction or Premium requirement is reported separately. Some playback or library endpoints are tier-dependent. [Spotify Web API changes](https://developer.spotify.com/business/documentation/web-api/references/changes/december-2026)

## Development

Python 3.14 is required for the pinned Home Assistant test release.

```sh
python -m pip install -r requirements-test.txt
python -m pytest
python scripts/build_release.py
```

The workflow runs against Core 2026.11.1 and 2026.12.3. The tests use a local proxy with synthetic Spotify and Cast data. Live Spotify authorization and playback require your Home Assistant instance, Spotify app and proxy.

The manifest uses the official Spotify integration documentation and Home Assistant Community as public references. Set the manifest URLs to your project documentation and issue tracker when publishing the repository.

Based on the [Home Assistant Core 2026.12.3 Spotify integration](https://github.com/home-assistant/core/tree/2026.12.3/homeassistant/components/spotify), copyright Home Assistant contributors, distributed under the Apache License 2.0. The component includes its upstream license and attribution.
