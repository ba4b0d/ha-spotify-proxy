# Spotify Proxy for Home Assistant

Spotify Proxy is a standalone custom integration for Home Assistant Core 2026.12.3. It uses a dedicated async HTTP session per account for the Spotify Web API, OAuth token exchange and refresh, and current-track artwork fetched by Home Assistant. When enabled, the proxy is required for those connections. Home Assistant's shared session and system networking are untouched.

The browser opens Spotify's normal sign-in page and follows Home Assistant's OAuth callback. Spotify Connect devices stream through their own network connections, and media browser thumbnails returned as external URLs load in the frontend.

## Installation

**Manual.** Extract the release ZIP into Home Assistant's configuration directory. Confirm that `/config/custom_components/spotify_proxy/manifest.json` exists, then restart Home Assistant.

**HACS.** In HACS, open **Custom repositories**, enter the GitHub URL where this repository is hosted, and select **Integration**. Download **Spotify Proxy**, then restart Home Assistant. HACS installs the component from the repository tree. [HACS custom repositories](https://hacs.xyz/docs/faq/custom_repositories/)

## Configure Spotify and the proxy

1. In the [Spotify Developer Dashboard](https://developer.spotify.com/dashboard), create or select a Web API app. Add `https://my.home-assistant.io/redirect/oauth` as a redirect URI when My Home Assistant is enabled. Otherwise register the exact HTTPS Home Assistant frontend URL followed by `/auth/external/callback`. A LAN HTTP URL is invalid with Spotify. [Redirect URI rules](https://developer.spotify.com/documentation/web-api/concepts/redirect_uri)
2. In Home Assistant, open **Settings → Devices & services → ⋮ → Application credentials** and add the Spotify app's client ID and secret for **Spotify Proxy**. Authorize the intended Spotify account for the app in the Spotify dashboard if required by its access tier.
3. Add **Spotify Proxy** from **Settings → Devices & services → Add integration**. The defaults are SOCKS5, `192.168.100.67:10808`, remote DNS enabled and a 15-second timeout. Use **HTTP** for an HTTP CONNECT proxy. Enter proxy authentication only if the proxy requires it.
4. Leave **Test connection** checked to verify both Spotify HTTPS endpoints before proceeding. This uses no Spotify credentials. Continue to Spotify in the browser and authorize the requested scopes.
5. Use **Configure** on the integration entry to update its name, proxy or timeout. Blank proxy password preserves the saved value. Choose **Clear saved proxy password** to remove it. A successful options save reloads the entry using the new settings.

Spotify and proxy credentials are stored in Home Assistant's config storage. Protect Home Assistant backups. TLS verification stays enabled. The browser receives Spotify sign-in credentials directly, and this integration never asks for a Spotify account password.

## Playback and troubleshooting

- Use the media player entity in dashboards, scripts and automations. Start playback on a Spotify Connect device if no source appears. Playback, volume and library access depend on Spotify's account and app permissions and device capabilities.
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

The workflow runs against Core 2026.12.3. The transport tests use a local test proxy with synthetic account data. Live Spotify authorization and playback require your Home Assistant instance, Spotify app and proxy.

The manifest uses the official Spotify integration documentation and Home Assistant Community as public references. Set the manifest URLs to your project documentation and issue tracker when publishing the repository.

Based on the [Home Assistant Core 2026.12.3 Spotify integration](https://github.com/home-assistant/core/tree/2026.12.3/homeassistant/components/spotify), copyright Home Assistant contributors, distributed under the Apache License 2.0. The component includes its upstream license and attribution.
