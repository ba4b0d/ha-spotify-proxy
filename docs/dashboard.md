# Dashboard

Use the native media-control card with your existing Spotify Proxy entity.

```yaml
type: media-control
entity: media_player.spotify_proxy
```

Open the media player's details for Home Assistant's native media browser. Spotify Proxy also implements native media-player search.

## Optional card

The standalone card adds a search form, one-click results, device selection and transfer, playlists, queue, and playback controls with artwork, seek and volume.

1. Copy `dashboard/spotify-proxy-card.js` to `/config/www/spotify-proxy-card.js`. If this is the first time you create the `www` directory, restart Home Assistant to make `/local/` available.
2. In dashboard resources, add `/local/spotify-proxy-card.js?v=1.2.0` as a JavaScript module.
3. Add a manual card and set `entity` to the exact entity ID of your existing Spotify Proxy player.

```yaml
type: custom:spotify-proxy-card
entity: media_player.spotify_proxy
```

Choose **Find devices** to load current Connect targets. The selected device applies to new playback from the card. **Transfer** moves the active playback context. Set the persistent default device in the integration options.

The card uses your existing Home Assistant connection for actions, search and browsing. The browser loads remote thumbnails directly from their public artwork URLs. Current-track artwork comes from the Home Assistant media-player image endpoint.
