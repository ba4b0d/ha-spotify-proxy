// Optional Lovelace card for Spotify Proxy. Uses authenticated Home Assistant actions.
const FEATURES = { pause: 1, seek: 2, volume: 4, previous: 16, next: 32, play: 16384, shuffle: 32768, repeat: 262144, queue: 2097152 };
const PLAYER = "media_player";

class SpotifyProxyCard extends HTMLElement {
  setConfig(config) {
    if (!/^media_player\.[a-z0-9_]+$/.test(config.entity ?? "")) {
      throw new Error("Set entity to a Spotify Proxy media player.");
    }
    const changed = this.config?.entity !== config.entity;
    this.config = config;
    if (!this.shadowRoot) this.attachShadow({ mode: "open" });
    if (changed) {
      this.build();
      this.updatePlayer();
    }
  }

  set hass(hass) {
    this._hass = hass;
    this.updatePlayer();
  }

  getCardSize() { return 7; }

  build() {
    // All dynamic values are assigned via DOM properties or textContent.
    this.shadowRoot.innerHTML = `
      <style>
        :host { display:block; font-family: var(--paper-font-body1_-_font-family, system-ui); }
        ha-card { background:var(--card-background-color,#fff); color:var(--primary-text-color,#20232b);
          --accent:#6756a8; overflow:hidden; }
        .body { padding:18px; display:grid; gap:16px; }
        .playing { display:grid; grid-template-columns: minmax(72px,104px) 1fr; gap:16px; align-items:center; min-width:0; }
        .cover { display:grid; place-items:center; aspect-ratio:1; background:#28253d; color:#e7ddff; border-radius:12px; }
        .cover img { width:100%; height:100%; object-fit:cover; border-radius:inherit; }
        h2 { font-size:clamp(18px,4vw,25px); margin:0 0 4px; line-height:1.13; overflow-wrap:anywhere; }
        p { margin:0; color:var(--secondary-text-color,#565866); font-size:.88rem; overflow-wrap:anywhere; }
        .group { display:flex; flex-wrap:wrap; gap:7px; align-items:center; }
        .library { border-top:1px solid var(--divider-color,#d9d7e1); padding-top:14px; display:grid; gap:12px; }
        form { display:flex; flex-wrap:wrap; gap:7px; }
        button,input,select { font:inherit; color:inherit; min-width:0; }
        button,select,input[type=search] { border:1px solid var(--divider-color,#d9d7e1); border-radius:8px;
          background:transparent; min-height:36px; box-sizing:border-box; padding:6px 9px; }
        button { cursor:pointer; }
        button:disabled,input:disabled { opacity:.42; cursor:default; }
        button:focus-visible,input:focus-visible,select:focus-visible { outline:2px solid var(--accent); outline-offset:2px; }
        button.primary { background:var(--accent); border-color:var(--accent); color:#fff; }
        input[type=search] { flex:1 1 11rem; }
        input[type=range] { accent-color:var(--accent); max-width:110px; }
        label { display:flex; gap:6px; align-items:center; font-size:.85rem; }
        select { max-width:100%; text-overflow:ellipsis; }
        .results { list-style:none; margin:0; padding:0; max-height:330px; overflow:auto; }
        .results li { display:flex; align-items:center; gap:8px; padding:7px 0; border-top:1px solid var(--divider-color,#d9d7e1); }
        .results img { width:36px; height:36px; object-fit:cover; border-radius:5px; }
        .meta { flex:1; min-width:0; overflow-wrap:anywhere; }
        .status:empty { display:none; }
      </style>
      <ha-card><div class="body">
        <div class="playing">
          <div class="cover"><span aria-hidden="true">♫</span><img hidden alt="" /></div>
          <div><h2>Spotify Proxy</h2><p id="subtitle"></p></div>
        </div>
        <div class="group" id="transport">
          <button data-control="previous">Previous</button>
          <button class="primary" data-control="toggle">Play</button>
          <button data-control="next">Next</button>
          <button data-control="shuffle" aria-pressed="false">Shuffle</button>
          <button data-control="repeat">Repeat</button>
        </div>
        <div class="group">
          <label>Seek <input id="seek" type="range" min="0" max="1" step="1" disabled /></label>
          <label>Volume <input id="volume" type="range" min="0" max="1" step=".01" disabled /></label>
        </div>
        <div class="group">
          <label>Device <select id="device"><option value="">Default or active</option></select></label>
          <button id="devices">Find devices</button><button id="transfer" disabled>Transfer</button>
        </div>
        <div class="library">
          <form id="search">
            <input id="query" type="search" dir="auto" maxlength="250" required aria-label="Search Spotify" placeholder="Search Spotify" />
            <select id="type" aria-label="Media type">
              <option value="">All types</option><option value="track">Tracks</option><option value="artist">Artists</option>
              <option value="album">Albums</option><option value="playlist">Playlists</option>
            </select>
            <button type="submit" class="primary">Search</button>
          </form>
          <div class="group"><button id="playlists">Playlists</button><button id="queue">Queue</button></div>
          <p id="status" class="status" aria-live="polite"></p>
          <ul id="results" class="results" aria-label="Spotify results"></ul>
        </div>
      </div></ha-card>`;
    this.$ = (selector) => this.shadowRoot.querySelector(selector);
    this.resultSequence = 0;
    this.$("#transport").addEventListener("click", (event) => {
      const control = event.target.dataset.control;
      if (control) this.run(() => this.transport(control));
    });
    this.$("#volume").addEventListener("change", (event) =>
      this.run(() => this.player("volume_set", { volume_level: Number(event.target.value) })));
    this.$("#seek").addEventListener("change", (event) =>
      this.run(() => this.player("media_seek", { seek_position: Number(event.target.value) })));
    this.$("#devices").addEventListener("click", () => this.run(() => this.loadDevices()));
    this.$("#device").addEventListener("change", () => this.$("#transfer").disabled = !this.device);
    this.$("#transfer").addEventListener("click", () =>
      this.run(() => this.action("transfer_playback", { device: this.device })));
    this.$("#search").addEventListener("submit", (event) => {
      event.preventDefault();
      const query = this.$("#query").value.trim();
      const type = this.$("#type").value;
      if (query) this.loadResults(async () => (await this.action("search", { query, ...(type ? { types: [type] } : {}) }, true)).results, "No matching results.");
    });
    this.$("#queue").addEventListener("click", () => {
      this.loadResults(async () => (await this.action("get_queue", {}, true)).queue, "The queue is empty.");
    });
    this.$("#playlists").addEventListener("click", () => this.loadResults(async () => {
      const browse = await this._hass.callWS({
        type: "media_player/browse_media", entity_id: this.config.entity,
        media_content_type: "spotify://current_user_playlists",
        media_content_id: "current_user_playlists",
      });
      return (browse.children ?? []).map((item) => ({
        title: item.title, artwork: item.thumbnail, type: "playlist",
        uri: item.media_content_id,
      }));
    }, "No playlists available."));
  }

  get device() { return this.$("#device").value; }

  updatePlayer() {
    if (!this.config || !this.$) return;
    this.state = this._hass?.states[this.config.entity];
    const attributes = this.state?.attributes ?? {};
    const available = !!this.state && !["unknown", "unavailable"].includes(this.state.state);
    const features = available ? attributes.supported_features ?? 0 : 0;
    const playing = this.state?.state === "playing";
    this.$("h2").textContent = attributes.media_title ?? attributes.friendly_name ?? "Spotify Proxy";
    this.$("#subtitle").textContent = available ? [attributes.media_artist, attributes.source].filter(Boolean).join(" · ") || "Nothing playing" : "Player unavailable";
    const image = this.$(".cover img");
    const picture = attributes.entity_picture;
    const hasPicture = typeof picture === "string" && picture.startsWith("/api/");
    if (hasPicture && image.getAttribute("src") !== picture) image.src = picture;
    if (!hasPicture) image.removeAttribute("src");
    image.hidden = !hasPicture;
    this.$(".cover span").hidden = hasPicture;
    const toggle = this.$('[data-control="toggle"]');
    toggle.textContent = playing ? "Pause" : "Play";
    toggle.disabled = !(features & (playing ? FEATURES.pause : FEATURES.play));
    for (const control of ["previous", "next", "shuffle", "repeat"]) {
      this.$('[data-control="' + control + '"]').disabled = !(features & FEATURES[control]);
    }
    this.$('[data-control="shuffle"]').setAttribute("aria-pressed", String(!!attributes.shuffle));
    this.$('[data-control="repeat"]').textContent = "Repeat: " + (attributes.repeat ?? "off");
    const volume = this.$("#volume");
    const seek = this.$("#seek");
    volume.disabled = !(features & FEATURES.volume);
    seek.disabled = !(features & FEATURES.seek) || !attributes.media_duration;
    if (!volume.matches(":focus")) volume.value = attributes.volume_level ?? 0;
    if (!seek.matches(":focus")) {
      seek.max = attributes.media_duration ?? 1;
      seek.value = attributes.media_position ?? 0;
    }
  }

  async transport(control) {
    const attributes = this.state?.attributes ?? {};
    if (control === "repeat") {
      const repeat = { off: "all", all: "one", one: "off" }[attributes.repeat] ?? "all";
      return this.player("repeat_set", { repeat });
    }
    if (control === "shuffle") return this.player("shuffle_set", { shuffle: !attributes.shuffle });
    if (control === "toggle") return this.player(this.state?.state === "playing" ? "media_pause" : "media_play");
    return this.player(control === "next" ? "media_next_track" : "media_previous_track");
  }

  player(service, data = {}) { return this.call(PLAYER, service, data); }
  action(service, data = {}, response = false) { return this.call("spotify_proxy", service, data, response); }

  async call(domain, service, data, response = false) {
    const result = await this._hass.callWS({
      type: "call_service", domain, service,
      service_data: { ...data, entity_id: this.config.entity },
      return_response: response,
    });
    return result?.response;
  }

  async run(operation) {
    this.$("#status").textContent = "";
    try {
      await operation();
    } catch (error) {
      this.$("#status").textContent = error?.message ?? "The Spotify action failed.";
    }
  }

  async loadDevices() {
    const { spotify_connect, chromecast, cast_wake_configured } = await this.action("get_devices", {}, true);
    const select = this.$("#device");
    const selected = this.device;
    select.replaceChildren(new Option("Default or active", ""));
    const connectNames = new Set();
    for (const device of spotify_connect) {
      if (device.controllable) {
        select.add(new Option(device.label, device.id));
        connectNames.add(device.name.toLowerCase());
      }
    }
    if (cast_wake_configured) {
      for (const device of chromecast) {
        if (device.wakeable && !connectNames.has(device.name.toLowerCase())) {
          select.add(new Option(`${device.name} (Cast)`, device.entity_id || device.name));
        }
      }
    }
    select.value = [...select.options].some((option) => option.value === selected) ? selected : "";
    this.$("#transfer").disabled = !this.device;
    if (select.options.length === 1) {
      this.$("#status").textContent = chromecast.some((device) => device.available)
        ? (cast_wake_configured
          ? "No wakeable Chromecast or Spotify Connect devices found."
          : "Cast devices found on the LAN. Authorize Cast wake-up in Spotify Proxy options or start Spotify on the speaker.")
        : "No available Spotify Connect devices.";
    }
  }

  async loadResults(operation, emptyMessage) {
    const request = ++this.resultSequence;
    const list = this.$("#results");
    const status = this.$("#status");
    list.replaceChildren();
    status.textContent = "Loading…";
    try {
      const results = await operation();
      if (request !== this.resultSequence) return;
      for (const result of results) list.append(this.resultRow(result));
      status.textContent = results.length ? "" : emptyMessage;
    } catch (error) {
      if (request === this.resultSequence) status.textContent = error?.message ?? "Could not load Spotify results.";
    }
  }

  resultRow(item) {
    const row = document.createElement("li");
    const meta = document.createElement("div");
    const title = document.createElement("div");
    const subtitle = document.createElement("p");
    const play = document.createElement("button");
    meta.className = "meta";
    title.dir = "auto";
    title.textContent = item.title;
    subtitle.dir = "auto";
    subtitle.textContent = [item.type, item.artists?.join(", "), item.owner].filter(Boolean).join(" · ");
    meta.append(title, subtitle);
    if (typeof item.artwork === "string" && item.artwork.startsWith("https://")) {
      const img = document.createElement("img");
      img.alt = "";
      img.loading = "lazy";
      img.referrerPolicy = "no-referrer";
      img.src = item.artwork;
      row.append(img);
    }
    play.textContent = "Play";
    play.setAttribute("aria-label", "Play " + item.title);
    play.addEventListener("click", () => this.run(() =>
      this.action("play_uri", { uri: item.uri, ...(this.device ? { device: this.device } : {}) })));
    row.append(meta, play);
    if (["track", "episode"].includes(item.type)) {
      const enqueue = document.createElement("button");
      enqueue.textContent = "Queue";
      enqueue.setAttribute("aria-label", "Queue " + item.title);
      enqueue.addEventListener("click", () => this.run(() => this.action("add_to_queue", { uri: item.uri })));
      row.append(enqueue);
    }
    return row;
  }
}

if (!customElements.get("spotify-proxy-card")) customElements.define("spotify-proxy-card", SpotifyProxyCard);
