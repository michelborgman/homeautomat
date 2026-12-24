(() => {
  const body = document.body;
  const errorBox = document.querySelector("#app-error");
  const nameByType = {
    weather: "Weather",
    calendar: "Calendar",
    homey: "Homey",
    volumio: "Music",
    grafana: "Insights",
  };
  let layout = null;
  let editing = false;
  let musicRequestId = 0;
  let musicReadInFlight = false;
  let musicActionPending = false;

  const showError = (message) => {
    errorBox.textContent = message;
    errorBox.classList.remove("hidden");
  };
  const clearError = () => {
    errorBox.textContent = "";
    errorBox.classList.add("hidden");
  };
  const request = async (path, options = {}) => {
    const response = await fetch(path, {
      cache: "no-store",
      ...options,
      headers: {
        ...(options.body ? { "Content-Type": "application/json" } : {}),
        ...(options.method ? { "X-CSRF-Token": body.dataset.csrf } : {}),
        ...options.headers,
      },
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "That request could not be completed.");
    return data;
  };

  const applyLayout = (next) => {
    layout = next;
    const grid = document.querySelector("#layout");
    const cards = new Map([...grid.querySelectorAll("[data-widget]")].map((node) => [node.dataset.widget, node]));
    for (const [index, block] of layout.blocks.entries()) {
      const card = cards.get(block.type);
      if (!card) continue;
      card.dataset.size = block.size;
      card.style.order = index;
      card.classList.remove("hidden");
    }
    for (const [type, card] of cards) {
      if (!layout.blocks.some((block) => block.type === type)) card.classList.add("hidden");
    }
    renderEditor();
  };

  const renderEditor = () => {
    const editor = document.querySelector("#layout-editor");
    editor.replaceChildren();
    layout.blocks.forEach((block, index) => {
      const row = document.createElement("div");
      row.className = "editor-item";
      const title = document.createElement("strong");
      title.textContent = nameByType[block.type];
      const up = document.createElement("button");
      up.type = "button";
      up.textContent = "Move up";
      up.setAttribute("aria-label", `Move ${nameByType[block.type]} up`);
      up.disabled = index === 0;
      up.addEventListener("click", () => moveBlock(index, -1));
      const down = document.createElement("button");
      down.type = "button";
      down.className = "move-down";
      down.textContent = "Move down";
      down.setAttribute("aria-label", `Move ${nameByType[block.type]} down`);
      down.disabled = index === layout.blocks.length - 1;
      down.addEventListener("click", () => moveBlock(index, 1));
      const size = document.createElement("select");
      size.setAttribute("aria-label", `${nameByType[block.type]} card size`);
      for (const option of ["small", "medium", "large", "wide"]) {
        const element = document.createElement("option");
        element.value = option;
        element.textContent = `${option[0].toUpperCase()}${option.slice(1)} size`;
        element.selected = block.size === option;
        size.append(element);
      }
      size.addEventListener("change", () => { block.size = size.value; applyLayout(layout); });
      const remove = document.createElement("button");
      remove.type = "button";
      remove.textContent = "Remove";
      remove.setAttribute("aria-label", `Remove ${nameByType[block.type]}`);
      remove.addEventListener("click", () => {
        layout.blocks.splice(index, 1);
        applyLayout(layout);
      });
      row.append(title, up, down, size, remove);
      editor.append(row);
    });
    document.querySelector("#add-block-button").disabled = layout.blocks.length >= 12;
  };

  const moveBlock = (index, delta) => {
    const target = index + delta;
    if (target < 0 || target >= layout.blocks.length) return;
    [layout.blocks[index], layout.blocks[target]] = [layout.blocks[target], layout.blocks[index]];
    applyLayout(layout);
  };

  const initializeLayout = async () => {
    try {
      applyLayout(await request("/api/v1/controller/layout"));
    } catch (error) {
      try {
        applyLayout(JSON.parse(body.dataset.layout));
      } catch {
        // Keep the server-rendered arrangement if saved layout data is malformed.
      }
      showError("Shared layout could not be loaded. " + error.message);
    }
  };

  document.querySelector("#edit-toggle").addEventListener("click", (event) => {
    editing = !editing;
    document.querySelector("#edit-panel").classList.toggle("hidden", !editing);
    event.currentTarget.setAttribute("aria-pressed", String(editing));
    event.currentTarget.textContent = editing ? "Done arranging" : "✦  Edit layout";
  });
  document.querySelector("#save-layout").addEventListener("click", async () => {
    try {
      clearError();
      applyLayout(await request("/api/v1/controller/layout", {
        method: "PUT",
        body: JSON.stringify(layout),
      }));
      showError("Your shared layout has been saved.");
      editing = false;
      document.querySelector("#edit-panel").classList.add("hidden");
      document.querySelector("#edit-toggle").setAttribute("aria-pressed", "false");
      document.querySelector("#edit-toggle").textContent = "✦  Edit layout";
    } catch (error) {
      showError("Layout was not saved. " + error.message);
    }
  });
  document.querySelector("#add-block-button").addEventListener("click", () => {
    const selector = document.querySelector("#add-block");
    const type = selector.value;
    if (!type || layout.blocks.some((block) => block.type === type) || layout.blocks.length >= 12) return;
    const id = `${type}-${Date.now().toString(36)}`;
    layout.blocks.push({ id, type, size: type === "calendar" || type === "homey" ? "large" : "medium" });
    selector.value = "";
    applyLayout(layout);
  });

  const describeWeather = async () => {
    try {
      const data = await request("/api/v1/controller/weather");
      const station = data.station || {};
      const temperature = station.temperature ?? station.temperaturefeel;
      document.querySelector("#temperature").textContent =
        typeof temperature === "number" ? `${Math.round(temperature)}°` : "—°";
      document.querySelector("#weather-description").textContent =
        station.weatherdescription || station.icon || "Local conditions";
      document.querySelector("#weather-station").textContent =
        `${station.stationname || "Nearest station"} · Buienradar`;
      const forecast = document.querySelector("#forecast");
      forecast.replaceChildren();
      for (const day of data.forecast || []) {
        const item = document.createElement("div");
        item.className = "forecast-day";
        const label = document.createElement("span");
        label.textContent = day.day || day.weekday || "Day";
        const range = document.createElement("b");
        const low = day.mintemperature ?? day.minTemperature;
        const high = day.maxtemperature ?? day.maxTemperature;
        range.textContent = low != null && high != null ? `${Math.round(low)}° / ${Math.round(high)}°` : "—";
        item.append(label, range);
        forecast.append(item);
      }
    } catch (error) {
      document.querySelector("#weather-description").textContent = "Weather unavailable";
      showError(error.message);
    }
  };

  const renderBrowse = async (uri = "") => {
    const container = document.querySelector("#music-browse");
    try {
      const data = await request(`/api/v1/controller/volumio/browse?uri=${encodeURIComponent(uri)}`);
      const items = (data.navigation.lists || []).flatMap((list) => list.items || [list])
        .filter((item) => (typeof item.name === "string" || typeof item.title === "string") && typeof item.uri === "string");
      container.replaceChildren();
      const row = document.createElement("div");
      row.className = "browse-row";
      for (const item of items) {
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = item.title || item.name;
        const playable = ["song", "song-with-favourites", "track", "playlist", "album", "folder", "folder-with-favourites"].includes(item.type)
          && ["spop", "qobuz"].includes(item.service);
        if (!["song", "song-with-favourites", "track"].includes(item.type)) {
          button.addEventListener("click", () => renderBrowse(item.uri));
          row.append(button);
        }
        if (playable) {
          const play = document.createElement("button");
          play.type = "button";
          play.textContent = `▶ ${item.title || item.name} (keeps queue)`;
          play.addEventListener("click", async () => {
            await musicAction("/api/v1/controller/volumio/play",
              { location: uri, uri: item.uri, service: item.service, type: item.type }, play);
          });
          row.append(play);
        } else if (["song", "song-with-favourites", "track"].includes(item.type)) {
          button.disabled = true;
          row.append(button);
        }
      }
      if (data.navigation.prev?.uri) {
        const back = document.createElement("button");
        back.type = "button";
        back.textContent = "← Back";
        back.addEventListener("click", () => renderBrowse(data.navigation.prev.uri));
        row.prepend(back);
      }
      container.append(row);
    } catch {
      container.textContent = body.dataset.volumio === "true"
        ? "Music browsing is unavailable right now."
        : "Connect the Volumio LAN address to browse music.";
    }
  };

  const loadMusic = async (refreshBrowse = true) => {
    if (body.dataset.volumio !== "true") {
      document.querySelector("#track-detail").textContent = body.dataset.volumioInvalid === "true"
        ? "Volumio address is invalid; configure a private LAN address."
        : "Volumio LAN address not configured.";
      return;
    }
    const requestId = ++musicRequestId;
    musicReadInFlight = true;
    try {
      const state = await request("/api/v1/controller/volumio/state");
      if (requestId !== musicRequestId || musicActionPending) return;
      document.querySelector("#track-title").textContent = state.title || "Nothing playing";
      document.querySelector("#track-detail").textContent =
        [state.artist, state.album, state.status].filter(Boolean).join(" · ") || "Volumio";
      const progress = document.querySelector("#track-progress");
      const validProgress = typeof state.seek === "number" && Number.isFinite(state.seek) && state.seek >= 0
        && typeof state.duration === "number" && Number.isFinite(state.duration) && state.duration > 0;
      if (progress) progress.hidden = !validProgress;
      if (progress && validProgress) {
        const elapsed = Math.min(state.seek / 1000, state.duration);
        const formatTime = (seconds) => {
          const whole = Math.floor(seconds);
          const hours = Math.floor(whole / 3600);
          const minutes = Math.floor(whole / 60) % 60;
          const remainder = String(whole % 60).padStart(2, "0");
          return hours ? `${hours}:${String(minutes).padStart(2, "0")}:${remainder}` : `${minutes}:${remainder}`;
        };
        const percent = Math.round(elapsed / state.duration * 100);
        document.querySelector("#progress-fill").style.width = `${percent}%`;
        document.querySelector("#progress-track").setAttribute("aria-valuenow", String(percent));
        document.querySelector("#progress-track").setAttribute("aria-valuetext",
          `${formatTime(elapsed)} of ${formatTime(state.duration)}`);
        document.querySelector("#track-elapsed").textContent = formatTime(elapsed);
        document.querySelector("#track-duration").textContent = formatTime(state.duration);
      }
      const play = document.querySelector('[data-command="toggle"]');
      play.textContent = state.status === "play" ? "Ⅱ" : "▶";
      play.setAttribute("aria-label", state.status === "play" ? "Pause playback" : "Start playback");
      if (refreshBrowse) await renderBrowse("");
    } catch {
      if (requestId === musicRequestId && !musicActionPending) {
        document.querySelector("#track-detail").textContent = "Volumio is not reachable.";
        const progress = document.querySelector("#track-progress");
        if (progress) progress.hidden = true;
      }
    } finally {
      if (requestId === musicRequestId) musicReadInFlight = false;
    }
  };

  const refreshMusic = () => {
    if (!document.hidden && !musicActionPending && !musicReadInFlight) loadMusic(false);
  };

  const musicAction = async (path, payload, button) => {
    if (musicActionPending) return;
    musicActionPending = true;
    ++musicRequestId;
    button.disabled = true;
    try {
      clearError();
      await request(path, { method: "POST", body: JSON.stringify(payload) });
    } catch (error) {
      showError(`${error.message} Playback may have changed; check its state before retrying.`);
    } finally {
      musicActionPending = false;
      button.disabled = false;
      await loadMusic(false);
      setTimeout(refreshMusic, 1500);
    }
  };

  document.querySelectorAll("[data-command]").forEach((button) => {
    button.addEventListener("click", async () => {
      await musicAction("/api/v1/controller/volumio/command", { command: button.dataset.command }, button);
    });
  });
  if (body.dataset.volumio === "true") {
    setInterval(refreshMusic, 5000);
    document.addEventListener("visibilitychange", refreshMusic);
  }

  document.querySelector("#today-label").textContent = new Intl.DateTimeFormat(undefined, {
    weekday: "long", month: "long", day: "numeric",
  }).format(new Date());
  initializeLayout();
  describeWeather();
  loadMusic();
})();
