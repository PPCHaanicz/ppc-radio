(() => {
  "use strict";

  const state = {
    player: null,
    tracks: [],
    playlists: [],
    isScrubbing: false,
    serverOffsetSec: 0,
  };

  const els = {
    connBadge: document.getElementById("conn-badge"),
    toast: document.getElementById("toast"),
    nowPlayingCard: document.getElementById("now-playing-card"),
    statusBadge: document.getElementById("status-badge"),
    tierBadge: document.getElementById("tier-badge"),
    npTitle: document.getElementById("np-title"),
    npArtist: document.getElementById("np-artist"),
    interruptedBanner: document.getElementById("interrupted-banner"),
    interruptedTitle: document.getElementById("interrupted-title"),
    btnToggle: document.getElementById("btn-toggle"),
    btnSkip: document.getElementById("btn-skip"),
    btnStop: document.getElementById("btn-stop"),
    timeCurrent: document.getElementById("time-current"),
    timeDuration: document.getElementById("time-duration"),
    scrubSlider: document.getElementById("scrub-slider"),
    btnMute: document.getElementById("btn-mute"),
    volumeSlider: document.getElementById("volume-slider"),
    volumeLabel: document.getElementById("volume-label"),
    dropzone: document.getElementById("dropzone"),
    fileInput: document.getElementById("file-input"),
    uploadStatus: document.getElementById("upload-status"),
    trackCount: document.getElementById("track-count"),
    trackList: document.getElementById("track-list"),
    priorityQueueSection: document.getElementById("priority-queue-section"),
    priorityQueueList: document.getElementById("priority-queue-list"),
    normalQueueList: document.getElementById("normal-queue-list"),
    btnClearNormal: document.getElementById("btn-clear-normal"),
    btnClearPriority: document.getElementById("btn-clear-priority"),
    createPlaylistForm: document.getElementById("create-playlist-form"),
    newPlaylistName: document.getElementById("new-playlist-name"),
    playlistList: document.getElementById("playlist-list"),
  };

  let toastTimer = null;
  function showToast(message, isError = false) {
    els.toast.textContent = message;
    els.toast.classList.toggle("error", isError);
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      els.toast.textContent = "";
      els.toast.classList.remove("error");
    }, 4000);
  }

  function formatTime(sec) {
    const s = Math.max(0, Math.floor(Number(sec) || 0));
    const mins = Math.floor(s / 60);
    const rem = s % 60;
    return `${mins}:${String(rem).padStart(2, "0")}`;
  }

  async function api(path, options = {}) {
    const resp = await fetch(path, options);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      const msg = data.error || `Request failed (${resp.status})`;
      showToast(msg, true);
      throw new Error(msg);
    }
    return data;
  }

  function postJson(path, body = {}) {
    return api(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
  }

  // ------------------------------------------------------------------
  // Rendering
  // ------------------------------------------------------------------

  function interpolatedPosition() {
    const p = state.player;
    if (!p || !p.current_item) return 0;
    if (p.status !== "playing") return p.position_sec || 0;
    const nowServer = Date.now() / 1000 + state.serverOffsetSec;
    const elapsed = Math.max(0, nowServer - (p.server_timestamp || nowServer));
    return Math.min(p.duration_sec || 0, (p.position_sec || 0) + elapsed);
  }

  function renderPlayback() {
    const p = state.player;
    if (!p) return;

    const isPriority = p.active_tier === "priority";
    els.nowPlayingCard.classList.toggle("priority-active", isPriority);
    els.statusBadge.textContent = (p.status || "stopped").toUpperCase();
    els.statusBadge.classList.toggle("badge-ok", p.status === "playing");
    els.tierBadge.classList.toggle("hidden", !isPriority);

    if (p.current_item && p.current_item.track) {
      const t = p.current_item.track;
      els.npTitle.textContent = t.title;
      els.npArtist.textContent = [t.artist, t.album].filter(Boolean).join(" — ") || t.original_filename;
      els.scrubSlider.disabled = false;
      els.scrubSlider.max = String(p.duration_sec || 0);
      if (!state.isScrubbing) {
        const pos = interpolatedPosition();
        els.scrubSlider.value = String(pos);
        els.timeCurrent.textContent = formatTime(pos);
      }
      els.timeDuration.textContent = formatTime(p.duration_sec);
    } else {
      els.npTitle.textContent = "Nothing Playing";
      els.npArtist.textContent = "Upload or select a track to begin playback.";
      els.scrubSlider.disabled = true;
      els.scrubSlider.value = "0";
      els.timeCurrent.textContent = "0:00";
      els.timeDuration.textContent = "0:00";
    }

    if (p.interrupted && p.interrupted_track) {
      els.interruptedTitle.textContent = p.interrupted_track.title;
      els.interruptedBanner.classList.remove("hidden");
    } else {
      els.interruptedBanner.classList.add("hidden");
    }

    els.btnToggle.textContent = p.status === "playing" ? "Pause" : "Play";
    els.volumeSlider.value = String(p.volume ?? 70);
    els.volumeLabel.textContent = `${p.volume ?? 70}%`;
    els.btnMute.textContent = p.muted ? "Unmute" : "Mute";

    renderQueueList(els.priorityQueueList, p.priority_queue || [], true);
    els.priorityQueueSection.classList.toggle("hidden", !(p.priority_queue && p.priority_queue.length));
    renderQueueList(els.normalQueueList, p.normal_queue || [], false);
  }

  function renderQueueList(container, items, isPriority) {
    container.innerHTML = "";
    if (!items.length) {
      const li = document.createElement("li");
      li.className = "muted small";
      li.textContent = isPriority ? "No queued priority tracks." : "Queue is empty.";
      container.appendChild(li);
      return;
    }

    for (const item of items) {
      const li = document.createElement("li");
      li.className = `item-row${isPriority ? " priority-row" : ""}`;

      const meta = document.createElement("div");
      meta.className = "item-meta";
      const title = document.createElement("div");
      title.className = "item-title";
      title.textContent = item.track.title;
      const sub = document.createElement("div");
      sub.className = "item-sub";
      sub.textContent = `${formatTime(item.track.duration_sec)}${item.track.artist ? " · " + item.track.artist : ""}`;
      meta.append(title, sub);

      const btnRemove = document.createElement("button");
      btnRemove.className = "btn btn-sm";
      btnRemove.textContent = "Remove";
      btnRemove.onclick = () => api(`/api/queue/${item.uid}`, { method: "DELETE" });

      li.append(meta, btnRemove);
      container.appendChild(li);
    }
  }

  function renderTracks() {
    els.trackCount.textContent = `${state.tracks.length} track${state.tracks.length === 1 ? "" : "s"}`;
    els.trackList.innerHTML = "";

    if (!state.tracks.length) {
      const li = document.createElement("li");
      li.className = "muted small";
      li.textContent = "No audio files uploaded yet.";
      els.trackList.appendChild(li);
      return;
    }

    for (const track of state.tracks) {
      const li = document.createElement("li");
      li.className = "item-row";

      const meta = document.createElement("div");
      meta.className = "item-meta";
      const title = document.createElement("div");
      title.className = "item-title";
      title.textContent = track.title;
      const sub = document.createElement("div");
      sub.className = "item-sub";
      const sizeMb = (track.size_bytes / (1024 * 1024)).toFixed(1);
      sub.textContent = [formatTime(track.duration_sec), track.artist, `${sizeMb} MB`]
        .filter(Boolean)
        .join(" · ");
      meta.append(title, sub);

      const actions = document.createElement("div");
      actions.className = "item-actions";

      const btnPlay = document.createElement("button");
      btnPlay.className = "btn btn-sm btn-primary";
      btnPlay.textContent = "Play";
      btnPlay.onclick = () => postJson("/api/playback/play", { track_id: track.id });

      const btnQueue = document.createElement("button");
      btnQueue.className = "btn btn-sm";
      btnQueue.textContent = "+ Queue";
      btnQueue.onclick = () => postJson("/api/queue", { track_id: track.id });

      const btnPriority = document.createElement("button");
      btnPriority.className = "btn btn-sm btn-priority";
      btnPriority.textContent = "Interrupt";
      btnPriority.title = "Play immediately as priority interrupt";
      btnPriority.onclick = () => postJson("/api/queue/priority", { track_id: track.id });

      actions.append(btnPlay, btnQueue, btnPriority);

      if (state.playlists.length) {
        const select = document.createElement("select");
        select.ariaLabel = "Add track to playlist";
        const placeholder = document.createElement("option");
        placeholder.value = "";
        placeholder.textContent = "+ Playlist";
        select.appendChild(placeholder);
        for (const pl of state.playlists) {
          const opt = document.createElement("option");
          opt.value = pl.id;
          opt.textContent = pl.name;
          select.appendChild(opt);
        }
        select.onchange = async () => {
          const plId = select.value;
          select.value = "";
          if (!plId) return;
          await postJson(`/api/playlists/${plId}/tracks`, { track_id: track.id });
          showToast(`Added "${track.title}" to playlist`);
        };
        actions.appendChild(select);
      }

      const btnDel = document.createElement("button");
      btnDel.className = "btn btn-sm btn-danger-outline";
      btnDel.textContent = "Del";
      btnDel.onclick = async () => {
        await api(`/api/tracks/${track.id}`, { method: "DELETE" });
        showToast(`Deleted "${track.title}"`);
      };
      actions.appendChild(btnDel);

      li.append(meta, actions);
      els.trackList.appendChild(li);
    }
  }

  function renderPlaylists() {
    els.playlistList.innerHTML = "";
    if (!state.playlists.length) {
      const li = document.createElement("li");
      li.className = "muted small";
      li.textContent = "No playlists yet.";
      els.playlistList.appendChild(li);
      return;
    }

    for (const pl of state.playlists) {
      const li = document.createElement("li");
      li.className = "playlist-card";

      const header = document.createElement("div");
      header.className = "playlist-header";

      const title = document.createElement("div");
      title.innerHTML = `<strong>${escapeHtml(pl.name)}</strong> <span class="muted small">(${pl.track_count})</span>`;

      const btns = document.createElement("div");
      btns.className = "btn-group";

      const btnPlay = document.createElement("button");
      btnPlay.className = "btn btn-sm btn-primary";
      btnPlay.textContent = "Play";
      btnPlay.onclick = () => postJson(`/api/playlists/${pl.id}/play`, { replace: true });

      const btnEnq = document.createElement("button");
      btnEnq.className = "btn btn-sm";
      btnEnq.textContent = "+ Queue";
      btnEnq.onclick = () => postJson(`/api/playlists/${pl.id}/play`, { replace: false });

      const btnDel = document.createElement("button");
      btnDel.className = "btn btn-sm btn-danger-outline";
      btnDel.textContent = "Del";
      btnDel.onclick = () => api(`/api/playlists/${pl.id}`, { method: "DELETE" });

      btns.append(btnPlay, btnEnq, btnDel);
      header.append(title, btns);
      li.appendChild(header);

      if (pl.tracks && pl.tracks.length) {
        const ul = document.createElement("ul");
        ul.className = "playlist-tracks";
        pl.tracks.forEach((t, idx) => {
          const row = document.createElement("li");
          row.className = "playlist-track-row";
          const label = document.createElement("span");
          label.textContent = `${idx + 1}. ${t.title} (${formatTime(t.duration_sec)})`;
          const rm = document.createElement("button");
          rm.className = "btn btn-sm";
          rm.textContent = "×";
          rm.title = "Remove from playlist";
          rm.onclick = () => api(`/api/playlists/${pl.id}/tracks/${idx}`, { method: "DELETE" });
          row.append(label, rm);
          ul.appendChild(row);
        });
        li.appendChild(ul);
      }

      els.playlistList.appendChild(li);
    }
  }

  function escapeHtml(str) {
    return String(str)
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;");
  }

  // ------------------------------------------------------------------
  // Data Fetching & SSE
  // ------------------------------------------------------------------

  async function refreshTracks() {
    const data = await api("/api/tracks");
    state.tracks = data.tracks || [];
    renderTracks();
  }

  async function refreshPlaylists() {
    const data = await api("/api/playlists");
    state.playlists = data.playlists || [];
    renderPlaylists();
    renderTracks(); // refresh "+ Playlist" dropdown options
  }

  function connectSSE() {
    const source = new EventSource("/api/events");

    source.onopen = () => {
      els.connBadge.textContent = "Live (LAN)";
      els.connBadge.className = "badge badge-ok";
    };

    source.onerror = () => {
      els.connBadge.textContent = "Reconnecting...";
      els.connBadge.className = "badge badge-muted";
    };

    source.addEventListener("state", (ev) => {
      const snap = JSON.parse(ev.data);
      if (snap.server_timestamp) {
        state.serverOffsetSec = snap.server_timestamp - Date.now() / 1000;
      }
      state.player = snap;
      renderPlayback();
    });

    source.addEventListener("library", () => {
      refreshTracks().catch(() => {});
    });

    source.addEventListener("playlists", () => {
      refreshPlaylists().catch(() => {});
    });
  }

  // ------------------------------------------------------------------
  // Streaming Uploads
  // ------------------------------------------------------------------

  async function uploadFiles(files) {
    if (!files || !files.length) return;
    let uploaded = 0;
    for (const file of files) {
      els.uploadStatus.textContent = `Uploading ${file.name}...`;
      try {
        await api("/api/tracks/upload", {
          method: "POST",
          headers: {
            "X-Filename": encodeURIComponent(file.name),
            "Content-Type": file.type || "application/octet-stream",
          },
          body: file,
        });
        uploaded += 1;
      } catch (err) {
        els.uploadStatus.textContent = `Failed uploading ${file.name}: ${err.message}`;
        return;
      }
    }
    els.uploadStatus.textContent = `Uploaded ${uploaded} file${uploaded === 1 ? "" : "s"}.`;
    showToast(`Uploaded ${uploaded} audio file${uploaded === 1 ? "" : "s"}`);
    await refreshTracks();
  }

  // ------------------------------------------------------------------
  // Event Bindings & Client-Side Scrub Interpolation
  // ------------------------------------------------------------------

  els.btnToggle.onclick = () => postJson("/api/playback/toggle");
  els.btnSkip.onclick = () => postJson("/api/playback/skip");
  els.btnStop.onclick = () => postJson("/api/playback/stop");
  els.btnClearNormal.onclick = () => api("/api/queue?tier=normal", { method: "DELETE" });
  els.btnClearPriority.onclick = () => api("/api/queue?tier=priority", { method: "DELETE" });

  els.btnMute.onclick = () => {
    const muted = !(state.player && state.player.muted);
    postJson("/api/playback/volume", { muted });
  };

  let volTimer = null;
  els.volumeSlider.oninput = () => {
    const val = Number(els.volumeSlider.value);
    els.volumeLabel.textContent = `${val}%`;
    clearTimeout(volTimer);
    volTimer = setTimeout(() => {
      postJson("/api/playback/volume", { volume: val });
    }, 80);
  };

  els.scrubSlider.oninput = () => {
    state.isScrubbing = true;
    els.timeCurrent.textContent = formatTime(els.scrubSlider.value);
  };

  els.scrubSlider.onchange = async () => {
    const target = Number(els.scrubSlider.value);
    state.isScrubbing = false;
    await postJson("/api/playback/seek", { position_sec: target });
  };

  els.fileInput.onchange = () => {
    uploadFiles(els.fileInput.files);
    els.fileInput.value = "";
  };

  els.dropzone.addEventListener("dragover", (e) => {
    e.preventDefault();
    els.dropzone.classList.add("dragover");
  });
  els.dropzone.addEventListener("dragleave", () => {
    els.dropzone.classList.remove("dragover");
  });
  els.dropzone.addEventListener("drop", (e) => {
    e.preventDefault();
    els.dropzone.classList.remove("dragover");
    uploadFiles(e.dataTransfer.files);
  });

  els.createPlaylistForm.onsubmit = async (e) => {
    e.preventDefault();
    const name = els.newPlaylistName.value.trim();
    if (!name) return;
    await postJson("/api/playlists", { name });
    els.newPlaylistName.value = "";
    await refreshPlaylists();
  };

  // Client-side scrub bar interpolation (250 ms timer, zero server polling)
  setInterval(() => {
    if (!state.player || state.player.status !== "playing" || state.isScrubbing) return;
    const pos = interpolatedPosition();
    els.scrubSlider.value = String(pos);
    els.timeCurrent.textContent = formatTime(pos);
  }, 250);

  // Boot
  Promise.all([refreshTracks(), refreshPlaylists()]).catch(() => {});
  connectSSE();
})();
