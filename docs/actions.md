# Spotify Proxy actions

Run these from Developer Tools → Actions, automations, or scripts. Use `data.entity_id` for the Spotify Proxy player, especially when multiple Spotify accounts are configured. Script and automation calls can capture read results with `response_variable`. Calls made by a Home Assistant user require control permission for that Spotify Proxy entity.

| Action | Data fields | Behavior |
| --- | --- | --- |
| `spotify_proxy.search` | `query`, optional `types` and `limit` | Returns `results` with URI, type, title, artists, album, owner, duration and artwork when Spotify supplies them. The default is five results per type. Allowed types are `track`, `artist`, `album` and `playlist`. Queries can be in Persian or any language Spotify Search supports. |
| `spotify_proxy.play_by_name` | `query`, optional `type` and `device` | Plays Spotify's first matching item of the requested type. Defaults to `track`. Search first when a name could match several recordings. |
| `spotify_proxy.play_uri` | `uri`, optional `device` | Plays a Spotify URI or `https://open.spotify.com/…` share link. Tracks and episodes are individual items. Albums, artists, playlists and shows are contexts. |
| `spotify_proxy.select_device` | `device` | Transfers current context without forcing playback to start. Spotify may continue already-playing audio. |
| `spotify_proxy.transfer_playback` | `device`, optional `play` | Transfers current or resumable playback. `play` defaults to `true`. |
| `spotify_proxy.add_to_queue` | `uri`, optional `device` | Adds a track or episode to an active queue. If provided, the device must be the active player. |
| `spotify_proxy.get_devices` | None beyond `entity_id` | Returns `spotify_connect`, `chromecast`, `cast_wake_configured` and `default_device`. When Cast wake-up authorization is enabled, available Cast entries have `wakeable: true` and can be targeted directly by friendly name or Cast `entity_id`. |
| `spotify_proxy.get_queue` | None beyond `entity_id` | Returns `currently_playing` and the upcoming `queue`. |

Use an exact Spotify Connect name (case-insensitive), device ID, or — when Cast wake-up is configured — a Chromecast friendly name or Cast `entity_id` (for example `media_player.xiaomi_smart_speaker`). If names repeat, use the ID from `get_devices` or the Cast `entity_id`. New playback chooses an explicit target, then your configured default, then the active or sole usable Connect device, or the sole wakeable Cast speaker if no Connect devices are online. If a configured target has disappeared, Spotify Proxy reports the failure and leaves other devices alone. Native Play resumes the active or sole usable Connect device.

```yaml
- action: spotify_proxy.search
  data:
    entity_id: media_player.spotify_proxy
    query: "آلبوم"
    types: [album, playlist]
    limit: 5
  response_variable: matches
- if:
    - condition: template
      value_template: "{{ matches.results | count > 0 }}"
  then:
    - action: spotify_proxy.play_uri
      data:
        entity_id: media_player.spotify_proxy
        uri: "{{ matches.results[0].uri }}"
        device: "Xiaomi Smart Speaker"
```

The existing native media-player services handle play, pause, skip, seek, volume, shuffle, repeat and source selection. Browse and search are also available through Home Assistant's media player interface. In native `media_player.play_media`, use `enqueue: add` for an individual track or episode. Spotify's public queue supports viewing and appending. Queue removal, reordering and play-next insertion are unavailable through the public API.
