# Upgrade and rollback

## Upgrade from 1.0.0

1. Create a Home Assistant backup and save the working 1.0.0 integration folder or ZIP. The source checkpoint is Git tag `v1.0.0` on this project.
2. Install the 1.2.0 version over the existing integration files in `/config/custom_components/spotify_proxy`. For HACS, download the hosted 1.2.0 release and restart. For manual installation, extract the 1.2.0 ZIP into `/config` so it updates that same folder.
3. Restart Home Assistant. Keep the existing config entry and application credentials. The domain, entry schema version, entity unique ID, and proxy settings are compatible with 1.0.0. The optional default playback device is blank on existing entries.
4. Confirm the existing player and proxy connection still work. Run `spotify_proxy.get_devices` to inspect Spotify Connect devices and any discovered Google Cast speakers. Set the default in **Configure** if desired.
5. Install the optional dashboard separately if you want it.

## Roll back to 1.0.0

1. Back up the current Home Assistant configuration. Preserve the existing Spotify Proxy config entry and credentials, including any token refresh the newer version already stored.
2. Replace the full `/config/custom_components/spotify_proxy` folder with the saved 1.0.0 copy, or restore that folder from your backup. HACS installations can select the previous version where available.
3. Restart Home Assistant. Disable or remove automations and dashboard resources that use the 1.2.0-only actions. The added default-device option is ignored by 1.0.0.
4. Confirm the old entity and Spotify playback still work. Use Home Assistant reauthentication if Spotify rejects an old token restored from a complete backup.

## Hardware verification

The automated suite uses a local test proxy and synthetic Web API responses. It verifies OAuth, refresh, request routing, idle Connect playback commands, HA's Cast inventory, search, browse, control actions and the 1.0.0 entry shape. It cannot establish that a specific receiver can sign in or stream.

For a real-device check after you choose to install, confirm that Google Cast discovers the Xiaomi speaker, then check whether `spotify_proxy.get_devices` reports it as a controllable Connect target before opening Spotify on your phone. If it does, try `spotify_proxy.play_uri` with a known track and check the receiver. If only Cast discovery sees it, the public API cannot start Spotify on that receiver in its current state. Verify transfer and queue commands once an authenticated Connect session exists.
