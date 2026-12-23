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
| `spotify_proxy.get_devices` | None beyond `entity_id` | Returns `spotify_connect`, `chromecast` and `default_device`. Cast entries describe local discovery. Use Connect entries with `controllable: true` as playback targets. |
| `spotify_proxy.get_queue` | None beyond `entity_id` | Returns `currently_playing` and the upcoming `queue`. |

Use an exact Spotify Connect name (case-insensitive) or device ID. If names repeat, use the ID from `get_devices`. IDs can change when Spotify reconnects a device. New playback chooses an explicit target, then your configured default, then the active or sole usable device. If a configured target has disappeared, Spotify Proxy reports the failure and leaves other devices alone. Native Play resumes the active or sole usable device.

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
