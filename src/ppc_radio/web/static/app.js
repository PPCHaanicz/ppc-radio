(() => {
	"use strict";

	const state = {
		player: null,
		tracks: [],
		folders: [{ path: "", track_count: 0 }],
		selectedFolder: null, // null = All, "" = Root, "sub/dir" = specific folder
		playlists: [],
		activeTab: "channels",
		expandedPlaylists: new Set(),
		editingPlaylist: null, // { id, mode: "rename" | "add-folder" }
		isScrubbing: false,
		serverOffsetSec: 0,
	};

	const els = {
		connBadge: document.getElementById("conn-badge"),
		toast: document.getElementById("toast"),
		channelButtons: document.getElementById("channel-buttons"),
		nowPlayingCard: document.getElementById("now-playing-card"),
		statusBadge: document.getElementById("status-badge"),
		channelBadge: document.getElementById("channel-badge"),
		tierBadge: document.getElementById("tier-badge"),
		npTitle: document.getElementById("np-title"),
		npArtist: document.getElementById("np-artist"),
		btnToggle: document.getElementById("btn-toggle"),
		btnSkip: document.getElementById("btn-skip"),
		btnStop: document.getElementById("btn-stop"),
		timeCurrent: document.getElementById("time-current"),
		timeDuration: document.getElementById("time-duration"),
		scrubSlider: document.getElementById("scrub-slider"),
		btnMute: document.getElementById("btn-mute"),
		volumeSlider: document.getElementById("volume-slider"),
		volumeLabel: document.getElementById("volume-label"),
		tabButtons: document.querySelectorAll(".tab-btn"),
		queueTabCount: document.getElementById("queue-tab-count"),
		panels: {
			channels: document.getElementById("panel-channels"),
			queue: document.getElementById("panel-queue"),
			library: document.getElementById("panel-library"),
		},
		channelPlaylistList: document.getElementById("channel-playlist-list"),
		customPlaylistList: document.getElementById("custom-playlist-list"),
		createPlaylistForm: document.getElementById("create-playlist-form"),
		newPlaylistName: document.getElementById("new-playlist-name"),
		priorityQueueSection: document.getElementById("priority-queue-section"),
		priorityQueueList: document.getElementById("priority-queue-list"),
		normalQueueList: document.getElementById("normal-queue-list"),
		btnShuffleQueue: document.getElementById("btn-shuffle-queue"),
		btnClearNormal: document.getElementById("btn-clear-normal"),
		btnClearPriority: document.getElementById("btn-clear-priority"),
		btnRescan: document.getElementById("btn-rescan"),
		folderChips: document.getElementById("folder-chips"),
		folderBulkBar: document.getElementById("folder-bulk-bar"),
		folderBulkLabel: document.getElementById("folder-bulk-label"),
		folderBulkPlaylist: document.getElementById("folder-bulk-playlist"),
		btnFolderBulkAdd: document.getElementById("btn-folder-bulk-add"),
		createFolderForm: document.getElementById("create-folder-form"),
		newFolderPath: document.getElementById("new-folder-path"),
		uploadFolderSelect: document.getElementById("upload-folder-select"),
		dropzone: document.getElementById("dropzone"),
		fileInput: document.getElementById("file-input"),
		uploadStatus: document.getElementById("upload-status"),
		trackCount: document.getElementById("track-count"),
		trackList: document.getElementById("track-list"),
	};

	let toastTimer = null;
	function showToast(message, isError = false) {
		els.toast.textContent = message;
		els.toast.classList.remove("hidden");
		els.toast.classList.toggle("error", isError);
		clearTimeout(toastTimer);
		toastTimer = setTimeout(() => {
			els.toast.classList.add("hidden");
			els.toast.classList.remove("error");
		}, 3600);
	}

	function formatTime(sec) {
		const s = Math.max(0, Math.floor(Number(sec) || 0));
		const mins = Math.floor(s / 60);
		const rem = s % 60;
		return `${mins}:${String(rem).padStart(2, "0")}`;
	}

	function folderLabel(path) {
		return path ? `/${path}` : "/ (Root)";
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

	function patchJson(path, body = {}) {
		return api(path, {
			method: "PATCH",
			headers: { "Content-Type": "application/json" },
			body: JSON.stringify(body),
		});
	}

	function closeAllMenus(except = null) {
		document.querySelectorAll("details.action-menu[open]").forEach((d) => {
			if (d !== except) d.removeAttribute("open");
		});
	}

	document.addEventListener("click", (e) => {
		const inside = e.target.closest("details.action-menu");
		if (!inside) closeAllMenus();
	});

	// ------------------------------------------------------------------
	// Tabs
	// ------------------------------------------------------------------

	function setActiveTab(tab) {
		state.activeTab = tab;
		els.tabButtons.forEach((btn) => {
			btn.classList.toggle("active", btn.dataset.tab === tab);
		});
		Object.entries(els.panels).forEach(([key, panel]) => {
			panel.classList.toggle("active", key === tab);
		});
	}

	els.tabButtons.forEach((btn) => {
		btn.addEventListener("click", () => setActiveTab(btn.dataset.tab));
	});

	// ------------------------------------------------------------------
	// Rendering: Radio Tuner & Now Playing
	// ------------------------------------------------------------------

	function interpolatedPosition() {
		const p = state.player;
		if (!p || !p.current_item) return 0;
		if (p.status !== "playing") return p.position_sec || 0;
		const nowServer = Date.now() / 1000 + state.serverOffsetSec;
		const elapsed = Math.max(0, nowServer - (p.server_timestamp || nowServer));
		return Math.min(p.duration_sec || 0, (p.position_sec || 0) + elapsed);
	}

	function getChannels() {
		return state.playlists
			.filter((p) => p.channel_slot !== null && p.channel_slot !== undefined)
			.sort((a, b) => a.channel_slot - b.channel_slot);
	}

	function renderChannelTuner() {
		const channels = getChannels();
		const activeSlot = state.player ? state.player.active_channel : null;
		els.channelButtons.innerHTML = "";

		for (const ch of channels) {
			const isActive = activeSlot === ch.channel_slot;
			const btn = document.createElement("button");
			btn.type = "button";
			btn.className = `channel-btn${isActive ? " active" : ""}`;
			btn.onclick = async () => {
				await postJson(`/api/channels/${ch.channel_slot}/select`);
				if (ch.track_count === 0) {
					showToast(`CH ${ch.channel_slot} (${ch.name}) is empty`);
				} else {
					showToast(`Tuned to CH ${ch.channel_slot}: ${ch.name}`);
				}
			};

			const head = document.createElement("div");
			head.className = "channel-btn-head";
			const slot = document.createElement("span");
			slot.className = "channel-slot-label";
			slot.textContent = `CH ${ch.channel_slot}`;
			head.appendChild(slot);
			if (isActive && state.player && state.player.status === "playing") {
				const dot = document.createElement("span");
				dot.className = "channel-onair";
				dot.title = "On Air";
				head.appendChild(dot);
			}

			const name = document.createElement("div");
			name.className = "channel-btn-name";
			name.textContent = ch.name;

			const meta = document.createElement("div");
			meta.className = "channel-btn-meta";
			meta.textContent = `${ch.track_count} track${ch.track_count === 1 ? "" : "s"}`;

			btn.append(head, name, meta);
			els.channelButtons.appendChild(btn);
		}
	}

	function renderPlayback() {
		const p = state.player;
		if (!p) return;

		const isPriority = p.active_tier === "priority";
		els.nowPlayingCard.classList.toggle("priority-active", isPriority);
		els.statusBadge.textContent = (p.status || "stopped").toUpperCase();
		els.statusBadge.classList.toggle("badge-ok", p.status === "playing");
		els.tierBadge.classList.toggle("hidden", !isPriority);

		if (p.active_channel) {
			const ch = getChannels().find((c) => c.channel_slot === p.active_channel);
			els.channelBadge.textContent = ch
				? `CH ${ch.channel_slot} · ${ch.name}`
				: `CH ${p.active_channel}`;
			els.channelBadge.classList.remove("hidden");
		} else {
			els.channelBadge.classList.add("hidden");
		}

		if (p.current_item && p.current_item.track) {
			const t = p.current_item.track;
			els.npTitle.textContent = t.title;
			els.npArtist.textContent =
				[t.artist, t.album].filter(Boolean).join(" — ") || t.original_filename;
			els.scrubSlider.disabled = false;
			els.scrubSlider.max = String(p.duration_sec || 0);
			if (!state.isScrubbing) {
				const pos = interpolatedPosition();
				els.scrubSlider.value = String(pos);
				els.timeCurrent.textContent = formatTime(pos);
			}
			els.timeDuration.textContent = formatTime(p.duration_sec);
		} else {
			els.npTitle.textContent = "Radio Off";
			els.npArtist.textContent = "Select a channel or track to begin.";
			els.scrubSlider.disabled = true;
			els.scrubSlider.value = "0";
			els.timeCurrent.textContent = "0:00";
			els.timeDuration.textContent = "0:00";
		}

		els.btnToggle.textContent = p.status === "playing" ? "Pause" : "Play";
		els.volumeSlider.value = String(p.volume ?? 70);
		els.volumeLabel.textContent = `${p.volume ?? 70}%`;
		els.btnMute.textContent = p.muted ? "Unmute" : "Mute";

		const priorityQueue = p.priority_queue || [];
		const normalQueue = p.normal_queue || [];
		const totalQueued = priorityQueue.length + normalQueue.length;
		els.queueTabCount.textContent = String(totalQueued);
		els.queueTabCount.classList.toggle("hidden", totalQueued === 0);

		renderQueueList(els.priorityQueueList, priorityQueue, true);
		els.priorityQueueSection.classList.toggle(
			"hidden",
			priorityQueue.length === 0,
		);
		els.btnClearPriority.classList.toggle("hidden", priorityQueue.length === 0);
		renderQueueList(els.normalQueueList, normalQueue, false);

		renderChannelTuner();
	}

	function renderQueueList(container, items, isPriority) {
		container.innerHTML = "";
		if (!items.length) {
			const li = document.createElement("li");
			li.className = "muted small";
			li.textContent = isPriority ? "No queued alerts." : "Queue is empty.";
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
			btnRemove.type = "button";
			btnRemove.className = "btn btn-sm";
			btnRemove.textContent = "×";
			btnRemove.title = "Remove from queue";
			btnRemove.onclick = () =>
				api(`/api/queue/${item.uid}`, { method: "DELETE" });

			li.append(meta, btnRemove);
			container.appendChild(li);
		}
	}

	// ------------------------------------------------------------------
	// Rendering: Channels & Custom Playlists
	// ------------------------------------------------------------------

	function buildPlaylistCard(pl) {
		const activeSlot = state.player ? state.player.active_channel : null;
		const isChannel = pl.channel_slot !== null && pl.channel_slot !== undefined;
		const isActiveChannel = isChannel && activeSlot === pl.channel_slot;

		const li = document.createElement("li");
		li.className = `playlist-card${isActiveChannel ? " active-channel-card" : ""}`;

		const header = document.createElement("div");
		header.className = "playlist-header";

		const titleWrap = document.createElement("div");
		titleWrap.className = "playlist-title-wrap";

		const nameRow = document.createElement("div");
		nameRow.className = "playlist-name-row";
		if (isChannel) {
			const chTag = document.createElement("span");
			chTag.className = "badge badge-channel";
			chTag.textContent = `CH ${pl.channel_slot}`;
			nameRow.appendChild(chTag);
		}
		const nameEl = document.createElement("span");
		nameEl.className = "playlist-name";
		nameEl.textContent = pl.name;
		nameRow.appendChild(nameEl);

		const sub = document.createElement("div");
		sub.className = "item-sub";
		sub.textContent = `${pl.track_count} track${pl.track_count === 1 ? "" : "s"}`;
		titleWrap.append(nameRow, sub);

		const actions = document.createElement("div");
		actions.className = "item-actions";

		const btnPrimary = document.createElement("button");
		btnPrimary.type = "button";
		btnPrimary.className = "btn btn-sm btn-primary";
		if (isChannel) {
			btnPrimary.textContent = "Tune";
			btnPrimary.title = "Switch to this radio channel (shuffled)";
			btnPrimary.onclick = async () => {
				await postJson(`/api/channels/${pl.channel_slot}/select`);
				showToast(`Tuned to CH ${pl.channel_slot}: ${pl.name}`);
			};
		} else {
			btnPrimary.textContent = "Shuffle";
			btnPrimary.title = "Play playlist shuffled";
			btnPrimary.onclick = () =>
				postJson(`/api/playlists/${pl.id}/play`, {
					replace: true,
					shuffle: true,
				});
		}
		actions.appendChild(btnPrimary);

		// Overflow submenu (keeps card uncluttered on mobile)
		const menu = document.createElement("details");
		menu.className = "action-menu";
		menu.addEventListener("toggle", () => {
			if (menu.open) closeAllMenus(menu);
		});

		const summary = document.createElement("summary");
		summary.className = "btn btn-icon";
		summary.textContent = "⋯";
		summary.setAttribute("aria-label", `More actions for ${pl.name}`);
		menu.appendChild(summary);

		const panel = document.createElement("div");
		panel.className = "menu-panel";

		const addMenuItem = (label, onClick, isDanger = false) => {
			const b = document.createElement("button");
			b.type = "button";
			b.className = `menu-item${isDanger ? " danger" : ""}`;
			b.textContent = label;
			b.onclick = () => {
				menu.removeAttribute("open");
				onClick();
			};
			panel.appendChild(b);
		};

		addMenuItem("Play in Order", () =>
			postJson(`/api/playlists/${pl.id}/play`, {
				replace: true,
				shuffle: false,
			}),
		);
		if (!isChannel) {
			addMenuItem("+ Append to Queue", () =>
				postJson(`/api/playlists/${pl.id}/play`, {
					replace: false,
					shuffle: false,
				}),
			);
		} else {
			addMenuItem("+ Append to Queue", () =>
				postJson(`/api/playlists/${pl.id}/play`, {
					replace: false,
					shuffle: false,
				}),
			);
		}

		const div1 = document.createElement("div");
		div1.className = "menu-divider";
		panel.appendChild(div1);

		addMenuItem("Rename...", () => {
			state.editingPlaylist = { id: pl.id, mode: "rename" };
			renderPlaylists();
		});

		addMenuItem("Add Folder...", () => {
			state.editingPlaylist = { id: pl.id, mode: "add-folder" };
			renderPlaylists();
		});

		addMenuItem(
			"Clear All Tracks",
			async () => {
				if (pl.track_count === 0) {
					showToast("Playlist is already empty");
					return;
				}
				await api(`/api/playlists/${pl.id}/tracks`, { method: "DELETE" });
				showToast(`Cleared all tracks from "${pl.name}"`);
				await refreshPlaylists();
			},
			true,
		);

		if (!pl.is_permanent) {
			addMenuItem(
				"Delete Playlist",
				async () => {
					await api(`/api/playlists/${pl.id}`, { method: "DELETE" });
					showToast(`Deleted "${pl.name}"`);
					await refreshPlaylists();
				},
				true,
			);
		}

		menu.appendChild(panel);
		actions.appendChild(menu);

		header.append(titleWrap, actions);
		li.appendChild(header);

		// Inline editor (Rename or Add Folder)
		if (state.editingPlaylist && state.editingPlaylist.id === pl.id) {
			const editor = document.createElement("div");
			editor.className = "inline-editor";

			if (state.editingPlaylist.mode === "rename") {
				const form = document.createElement("form");
				form.className = "inline-form compact-form";
				const input = document.createElement("input");
				input.type = "text";
				input.value = pl.name;
				input.required = true;
				input.setAttribute("aria-label", "New playlist name");

				const btnSave = document.createElement("button");
				btnSave.type = "submit";
				btnSave.className = "btn btn-primary btn-sm";
				btnSave.textContent = "Save";

				const btnCancel = document.createElement("button");
				btnCancel.type = "button";
				btnCancel.className = "btn btn-sm";
				btnCancel.textContent = "Cancel";
				btnCancel.onclick = () => {
					state.editingPlaylist = null;
					renderPlaylists();
				};

				form.onsubmit = async (e) => {
					e.preventDefault();
					const newName = input.value.trim();
					if (!newName) return;
					await patchJson(`/api/playlists/${pl.id}`, { name: newName });
					state.editingPlaylist = null;
					showToast(`Renamed to "${newName}"`);
					await refreshPlaylists();
				};

				form.append(input, btnSave, btnCancel);
				editor.appendChild(form);
				setTimeout(() => input.focus(), 0);
			} else if (state.editingPlaylist.mode === "add-folder") {
				const form = document.createElement("form");
				form.className = "inline-form compact-form";
				const select = document.createElement("select");
				select.setAttribute("aria-label", "Select folder to add");
				for (const f of state.folders) {
					const opt = document.createElement("option");
					opt.value = f.path;
					opt.textContent = `${folderLabel(f.path)} (${f.track_count})`;
					select.appendChild(opt);
				}

				const btnAdd = document.createElement("button");
				btnAdd.type = "submit";
				btnAdd.className = "btn btn-primary btn-sm";
				btnAdd.textContent = "Add All";

				const btnCancel = document.createElement("button");
				btnCancel.type = "button";
				btnCancel.className = "btn btn-sm";
				btnCancel.textContent = "Cancel";
				btnCancel.onclick = () => {
					state.editingPlaylist = null;
					renderPlaylists();
				};

				form.onsubmit = async (e) => {
					e.preventDefault();
					const folder = select.value;
					const res = await postJson(`/api/playlists/${pl.id}/folders`, {
						folder,
						recursive: Boolean(folder),
					});
					state.editingPlaylist = null;
					showToast(
						`Added ${res.added_count} track${res.added_count === 1 ? "" : "s"} to "${pl.name}"`,
					);
					await refreshPlaylists();
				};

				form.append(select, btnAdd, btnCancel);
				editor.appendChild(form);
			}

			li.appendChild(editor);
		}

		// Collapsible tracks list (keeps mobile cards scannable)
		if (pl.tracks && pl.tracks.length) {
			const isExpanded = state.expandedPlaylists.has(pl.id);
			const toggleBtn = document.createElement("button");
			toggleBtn.type = "button";
			toggleBtn.className = "playlist-tracks-toggle";
			toggleBtn.textContent = isExpanded
				? `▾ Hide tracks (${pl.tracks.length})`
				: `▸ Show tracks (${pl.tracks.length})`;
			toggleBtn.onclick = () => {
				if (isExpanded) state.expandedPlaylists.delete(pl.id);
				else state.expandedPlaylists.add(pl.id);
				renderPlaylists();
			};
			li.appendChild(toggleBtn);

			if (isExpanded) {
				const ul = document.createElement("ul");
				ul.className = "playlist-tracks";
				pl.tracks.forEach((t, idx) => {
					const row = document.createElement("li");
					row.className = "playlist-track-row";
					const label = document.createElement("span");
					label.className = "playlist-track-label";
					label.textContent = `${idx + 1}. ${t.title} (${formatTime(t.duration_sec)})`;
					const rm = document.createElement("button");
					rm.type = "button";
					rm.className = "btn btn-sm";
					rm.textContent = "×";
					rm.title = "Remove from playlist";
					rm.onclick = () =>
						api(`/api/playlists/${pl.id}/tracks/${idx}`, { method: "DELETE" });
					row.append(label, rm);
					ul.appendChild(row);
				});
				li.appendChild(ul);
			}
		}

		return li;
	}

	function renderPlaylists() {
		const channels = getChannels();
		const custom = state.playlists.filter((p) => !p.is_permanent);

		els.channelPlaylistList.innerHTML = "";
		for (const ch of channels) {
			els.channelPlaylistList.appendChild(buildPlaylistCard(ch));
		}

		els.customPlaylistList.innerHTML = "";
		if (!custom.length) {
			const li = document.createElement("li");
			li.className = "muted small";
			li.textContent = "No custom playlists yet.";
			els.customPlaylistList.appendChild(li);
		} else {
			for (const pl of custom) {
				els.customPlaylistList.appendChild(buildPlaylistCard(pl));
			}
		}

		renderChannelTuner();
		renderFolderBulkBar();
	}

	// ------------------------------------------------------------------
	// Rendering: Library & Subfolders
	// ------------------------------------------------------------------

	function renderFolderBulkBar() {
		if (state.selectedFolder === null || !state.playlists.length) {
			els.folderBulkBar.classList.add("hidden");
			return;
		}

		const folder = state.selectedFolder;
		const matchCount = state.tracks.filter((t) => {
			const tf = t.folder || "";
			if (!folder) return tf === "";
			return tf === folder || tf.startsWith(folder + "/");
		}).length;

		if (matchCount === 0) {
			els.folderBulkBar.classList.add("hidden");
			return;
		}

		els.folderBulkBar.classList.remove("hidden");
		els.folderBulkLabel.textContent = `Add all ${matchCount} track${matchCount === 1 ? "" : "s"} in ${folderLabel(folder)} to:`;

		const prev = els.folderBulkPlaylist.value;
		els.folderBulkPlaylist.innerHTML = "";
		for (const pl of state.playlists) {
			const opt = document.createElement("option");
			opt.value = pl.id;
			opt.textContent = pl.channel_slot
				? `CH ${pl.channel_slot}: ${pl.name}`
				: pl.name;
			els.folderBulkPlaylist.appendChild(opt);
		}
		if (state.playlists.some((p) => p.id === prev)) {
			els.folderBulkPlaylist.value = prev;
		}
	}

	function renderFolders() {
		els.folderChips.innerHTML = "";
		const totalCount = state.tracks.length;

		const allChip = document.createElement("button");
		allChip.type = "button";
		allChip.className = `chip${state.selectedFolder === null ? " active" : ""}`;
		allChip.textContent = `All (${totalCount})`;
		allChip.onclick = () => {
			state.selectedFolder = null;
			renderFolders();
			renderTracks();
		};
		els.folderChips.appendChild(allChip);

		const prevUploadVal = els.uploadFolderSelect.value;
		els.uploadFolderSelect.innerHTML = "";

		for (const f of state.folders) {
			const label = folderLabel(f.path);

			const chip = document.createElement("button");
			chip.type = "button";
			chip.className = `chip${state.selectedFolder === f.path ? " active" : ""}`;
			chip.textContent = `${label} (${f.track_count})`;
			chip.onclick = () => {
				state.selectedFolder = f.path;
				els.uploadFolderSelect.value = f.path;
				renderFolders();
				renderTracks();
			};
			els.folderChips.appendChild(chip);

			const opt = document.createElement("option");
			opt.value = f.path;
			opt.textContent = label;
			els.uploadFolderSelect.appendChild(opt);
		}

		if (state.selectedFolder !== null) {
			els.uploadFolderSelect.value = state.selectedFolder;
		} else if (state.folders.some((f) => f.path === prevUploadVal)) {
			els.uploadFolderSelect.value = prevUploadVal;
		} else {
			els.uploadFolderSelect.value = "";
		}

		renderFolderBulkBar();
	}

	function renderTracks() {
		const visibleTracks =
			state.selectedFolder === null
				? state.tracks
				: state.tracks.filter((t) => (t.folder || "") === state.selectedFolder);

		els.trackCount.textContent = `${visibleTracks.length} track${visibleTracks.length === 1 ? "" : "s"}`;
		els.trackList.innerHTML = "";

		if (!visibleTracks.length) {
			const li = document.createElement("li");
			li.className = "muted small";
			li.textContent =
				state.selectedFolder === null
					? "No audio files in library yet. Open 'Upload Audio & Folders' above or drop files into data/audio and tap Rescan."
					: "No audio files in this folder.";
			els.trackList.appendChild(li);
			return;
		}

		for (const track of visibleTracks) {
			const li = document.createElement("li");
			li.className = "item-row";

			const meta = document.createElement("div");
			meta.className = "item-meta";
			const title = document.createElement("div");
			title.className = "item-title";
			title.textContent = track.title;
			if (track.folder) {
				const tag = document.createElement("span");
				tag.className = "folder-tag";
				tag.textContent = `/${track.folder}`;
				title.appendChild(tag);
			}
			const sub = document.createElement("div");
			sub.className = "item-sub";
			const sizeMb = (track.size_bytes / (1024 * 1024)).toFixed(1);
			sub.textContent = [
				formatTime(track.duration_sec),
				track.artist,
				`${sizeMb} MB`,
			]
				.filter(Boolean)
				.join(" · ");
			meta.append(title, sub);

			const actions = document.createElement("div");
			actions.className = "item-actions";

			const btnPlay = document.createElement("button");
			btnPlay.type = "button";
			btnPlay.className = "btn btn-sm btn-primary";
			btnPlay.textContent = "Play";
			btnPlay.onclick = () =>
				postJson("/api/playback/play", { track_id: track.id });

			const btnPriority = document.createElement("button");
			btnPriority.type = "button";
			btnPriority.className = "btn btn-sm btn-priority";
			btnPriority.textContent = "Alert";
			btnPriority.title = "Play immediately as priority interrupt";
			btnPriority.onclick = () =>
				postJson("/api/queue/priority", { track_id: track.id });

			// Overflow submenu for secondary track actions (mobile friendly)
			const menu = document.createElement("details");
			menu.className = "action-menu";
			menu.addEventListener("toggle", () => {
				if (menu.open) closeAllMenus(menu);
			});

			const summary = document.createElement("summary");
			summary.className = "btn btn-icon";
			summary.textContent = "⋯";
			summary.setAttribute("aria-label", `More actions for ${track.title}`);
			menu.appendChild(summary);

			const panel = document.createElement("div");
			panel.className = "menu-panel";

			const btnQueue = document.createElement("button");
			btnQueue.type = "button";
			btnQueue.className = "menu-item";
			btnQueue.textContent = "+ Add to Queue";
			btnQueue.onclick = () => {
				menu.removeAttribute("open");
				postJson("/api/queue", { track_id: track.id });
				showToast(`Queued "${track.title}"`);
			};
			panel.appendChild(btnQueue);

			if (state.playlists.length) {
				const wrap = document.createElement("div");
				wrap.className = "menu-select-wrap";
				const lbl = document.createElement("label");
				lbl.textContent = "Add to Channel / Playlist";
				const select = document.createElement("select");
				const ph = document.createElement("option");
				ph.value = "";
				ph.textContent = "Choose...";
				select.appendChild(ph);
				for (const pl of state.playlists) {
					const opt = document.createElement("option");
					opt.value = pl.id;
					opt.textContent = pl.channel_slot
						? `CH ${pl.channel_slot}: ${pl.name}`
						: pl.name;
					select.appendChild(opt);
				}
				select.onchange = async () => {
					const plId = select.value;
					select.value = "";
					if (!plId) return;
					menu.removeAttribute("open");
					await postJson(`/api/playlists/${plId}/tracks`, {
						track_id: track.id,
					});
					showToast(`Added "${track.title}"`);
				};
				wrap.append(lbl, select);
				panel.appendChild(wrap);
			}

			if (state.folders.length > 1) {
				const wrap = document.createElement("div");
				wrap.className = "menu-select-wrap";
				const lbl = document.createElement("label");
				lbl.textContent = "Move to Folder";
				const moveSelect = document.createElement("select");
				const ph = document.createElement("option");
				ph.value = "__none__";
				ph.textContent = "Choose...";
				moveSelect.appendChild(ph);
				for (const f of state.folders) {
					if (f.path === (track.folder || "")) continue;
					const opt = document.createElement("option");
					opt.value = f.path;
					opt.textContent = folderLabel(f.path);
					moveSelect.appendChild(opt);
				}
				moveSelect.onchange = async () => {
					const dest = moveSelect.value;
					moveSelect.value = "__none__";
					if (dest === "__none__") return;
					menu.removeAttribute("open");
					await patchJson(`/api/tracks/${track.id}`, { folder: dest });
					showToast(`Moved "${track.title}" to ${folderLabel(dest)}`);
				};
				wrap.append(lbl, moveSelect);
				panel.appendChild(wrap);
			}

			const div = document.createElement("div");
			div.className = "menu-divider";
			panel.appendChild(div);

			const btnDel = document.createElement("button");
			btnDel.type = "button";
			btnDel.className = "menu-item danger";
			btnDel.textContent = "Delete Track";
			btnDel.onclick = async () => {
				menu.removeAttribute("open");
				await api(`/api/tracks/${track.id}`, { method: "DELETE" });
				showToast(`Deleted "${track.title}"`);
			};
			panel.appendChild(btnDel);

			menu.appendChild(panel);
			actions.append(btnPlay, btnPriority, menu);

			li.append(meta, actions);
			els.trackList.appendChild(li);
		}
	}

	// ------------------------------------------------------------------
	// Data Fetching & SSE
	// ------------------------------------------------------------------

	async function refreshTracks() {
		const [tracksData, foldersData] = await Promise.all([
			api("/api/tracks"),
			api("/api/folders"),
		]);
		state.tracks = tracksData.tracks || [];
		state.folders = foldersData.folders || [
			{ path: "", track_count: state.tracks.length },
		];
		if (
			state.selectedFolder !== null &&
			!state.folders.some((f) => f.path === state.selectedFolder)
		) {
			state.selectedFolder = null;
		}
		renderFolders();
		renderTracks();
	}

	async function refreshPlaylists() {
		const data = await api("/api/playlists");
		state.playlists = data.playlists || [];
		renderPlaylists();
		renderTracks();
		renderPlayback();
	}

	function connectSSE() {
		const source = new EventSource("/api/events");

		source.onopen = () => {
			els.connBadge.textContent = "Live";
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
		const targetFolder = els.uploadFolderSelect.value || "";
		let uploaded = 0;
		for (const file of files) {
			els.uploadStatus.textContent = `Uploading ${file.name}...`;
			try {
				await api("/api/tracks/upload", {
					method: "POST",
					headers: {
						"X-Filename": encodeURIComponent(file.name),
						"X-Folder": encodeURIComponent(targetFolder),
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
		showToast(
			`Uploaded ${uploaded} file${uploaded === 1 ? "" : "s"} to ${folderLabel(targetFolder)}`,
		);
		await refreshTracks();
	}

	// ------------------------------------------------------------------
	// Event Bindings & Client-Side Scrub Interpolation
	// ------------------------------------------------------------------

	els.btnToggle.onclick = () => postJson("/api/playback/toggle");
	els.btnSkip.onclick = () => postJson("/api/playback/skip");
	els.btnStop.onclick = () => postJson("/api/playback/stop");
	els.btnShuffleQueue.onclick = async () => {
		await postJson("/api/queue/shuffle");
		showToast("Shuffled queue");
	};
	els.btnClearNormal.onclick = () =>
		api("/api/queue?tier=normal", { method: "DELETE" });
	els.btnClearPriority.onclick = () =>
		api("/api/queue?tier=priority", { method: "DELETE" });

	els.btnRescan.onclick = async () => {
		const report = await postJson("/api/library/scan");
		showToast(
			`Scan: +${report.imported_tracks} added, -${report.removed_stale_db_rows} removed`,
		);
		await refreshTracks();
	};

	els.btnFolderBulkAdd.onclick = async () => {
		const folder = state.selectedFolder;
		const plId = els.folderBulkPlaylist.value;
		if (folder === null || !plId) return;
		const res = await postJson(`/api/playlists/${plId}/folders`, {
			folder,
			recursive: Boolean(folder),
		});
		showToast(
			`Added ${res.added_count} track${res.added_count === 1 ? "" : "s"} to "${res.playlist.name}"`,
		);
		await refreshPlaylists();
	};

	els.createFolderForm.onsubmit = async (e) => {
		e.preventDefault();
		const path = els.newFolderPath.value.trim();
		if (!path) return;
		const created = await postJson("/api/folders", { path });
		els.newFolderPath.value = "";
		state.selectedFolder = created.path;
		showToast(`Created folder /${created.path}`);
		await refreshTracks();
	};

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
		showToast(`Created playlist "${name}"`);
		await refreshPlaylists();
	};

	// Client-side scrub bar interpolation (250 ms timer, zero server polling)
	setInterval(() => {
		if (!state.player || state.player.status !== "playing" || state.isScrubbing)
			return;
		const pos = interpolatedPosition();
		els.scrubSlider.value = String(pos);
		els.timeCurrent.textContent = formatTime(pos);
	}, 250);

	// Boot
	Promise.all([refreshTracks(), refreshPlaylists()]).catch(() => {});
	connectSSE();
})();
