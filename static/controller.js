(() => {
  const body = document.body;
  const errorBox = document.querySelector("#app-error");
  const nameByType = {
    weather: "Weather",
    news: "News",
    waste: "Waste collection",
    energy: "Energy prices",
    calendar: "Calendar",
    homey: "Homey",
    volumio: "Music",
    grafana: "Insights",
  };
  let layout = null;
  let editing = false;
  let saving = false;
  let drag = null;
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

  const requestFeed = async (path) => {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 30000);
    try {
      return await request(path, { signal: controller.signal });
    } finally {
      clearTimeout(timeout);
    }
  };
  const refreshFeed = (load) => {
    let pending = false;
    let timer = null;
    const refresh = async () => {
      if (document.hidden || pending) return;
      if (timer !== null) clearTimeout(timer);
      timer = null;
      pending = true;
      let success = false;
      try {
        success = await load();
      } finally {
        pending = false;
        if (!document.hidden) timer = setTimeout(refresh, success ? 300000 : 30000);
      }
    };
    document.addEventListener("visibilitychange", refresh);
    refresh();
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
    const isHalf = (block) => block?.size === "small" || block?.size === "medium";
    cards.get("news")?.classList.toggle("spans-rows", layout.blocks.some((block, index) =>
      block.type === "news" && [layout.blocks[index - 1], block, layout.blocks[index + 1]].every(isHalf)));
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
      const handle = document.createElement("button");
      handle.type = "button";
      handle.className = "drag-handle";
      handle.textContent = "⠿";
      handle.setAttribute("aria-label", `Reorder ${nameByType[block.type]}`);
      handle.setAttribute("aria-describedby", "layout-instructions");
      handle.addEventListener("pointerdown", (event) => startDrag(event, index, handle));
      handle.addEventListener("pointermove", updateDrag);
      handle.addEventListener("pointerup", (event) => finishDrag(event, false));
      handle.addEventListener("pointercancel", (event) => finishDrag(event, true));
      handle.addEventListener("lostpointercapture", (event) => finishDrag(event, true));
      handle.addEventListener("keydown", (event) => {
        if (!editing || saving || drag || !["ArrowUp", "ArrowDown"].includes(event.key)) return;
        event.preventDefault();
        const target = index + (event.key === "ArrowUp" ? -1 : 1);
        if (target < 0 || target >= layout.blocks.length) return;
        reorder(index, target);
        editor.children[target].children[0].focus();
      });
      const width = document.createElement("button");
      width.type = "button";
      const half = block.size === "small" || block.size === "medium";
      width.textContent = half ? "Half width" : "Full width";
      width.setAttribute("aria-label",
        `${nameByType[block.type]}: ${width.textContent}. Change to ${half ? "full" : "half"} width`);
      width.addEventListener("click", () => {
        if (!editing || saving || drag) return;
        block.size = half ? "large" : "medium";
        applyLayout(layout);
        editor.children[index].children[2].focus();
      });
      const remove = document.createElement("button");
      remove.type = "button";
      remove.textContent = "Remove";
      remove.setAttribute("aria-label", `Remove ${nameByType[block.type]}`);
      remove.addEventListener("click", () => {
        if (!editing || saving || drag) return;
        layout.blocks.splice(index, 1);
        applyLayout(layout);
      });
      row.append(handle, title, width, remove);
      editor.append(row);
    });
    document.querySelector("#add-block-button").disabled = layout.blocks.length >= 12;
  };

  const reorder = (index, target) => {
    const [block] = layout.blocks.splice(index, 1);
    layout.blocks.splice(target, 0, block);
    applyLayout(layout);
    document.querySelector("#layout-status").textContent =
      `${nameByType[block.type]} moved to position ${target + 1} of ${layout.blocks.length}. Save layout to share.`;
  };

  const markDrop = () => {
    const rows = [...document.querySelector("#layout-editor").children];
    rows.forEach((row) => {
      row.classList.remove("drop-before", "drop-after");
    });
    const row = rows[Math.min(drag.slot, rows.length - 1)];
    if (row) row.classList.add(drag.slot === rows.length ? "drop-after" : "drop-before");
  };
  const locateDrop = () => {
    const rows = [...document.querySelector("#layout-editor").children];
    const index = rows.findIndex((row) => {
      const rect = row.getBoundingClientRect();
      return drag.y < rect.top + rect.height / 2;
    });
    drag.slot = index < 0 ? rows.length : index;
    markDrop();
  };
  const scrollDrag = () => {
    if (!drag) return;
    const speed = drag.y < 60 ? -14 : drag.y > window.innerHeight - 60 ? 14 : 0;
    if (speed) {
      window.scrollBy(0, speed);
      locateDrop();
    }
    drag.frame = window.requestAnimationFrame(scrollDrag);
  };
  const startDrag = (event, index, handle) => {
    if (!editing || saving || drag || (event.pointerType === "mouse" && event.button !== 0)) return;
    event.preventDefault();
    drag = { pointerId: event.pointerId, index, slot: index, y: event.clientY, handle };
    handle.setPointerCapture(event.pointerId);
    document.querySelector("#layout-editor").children[index].classList.add("dragging");
    document.querySelector("#layout-status").textContent = `Dragging ${nameByType[layout.blocks[index].type]}.`;
    locateDrop();
    drag.frame = window.requestAnimationFrame(scrollDrag);
  };
  const updateDrag = (event) => {
    if (!drag || drag.pointerId !== event.pointerId) return;
    drag.y = event.clientY;
    locateDrop();
  };
  const finishDrag = (event, cancelled) => {
    if (!drag || drag.pointerId !== event.pointerId) return;
    const active = drag;
    drag = null;
    window.cancelAnimationFrame(active.frame);
    if (active.handle.hasPointerCapture(event.pointerId)) active.handle.releasePointerCapture(event.pointerId);
    const target = active.slot > active.index ? active.slot - 1 : active.slot;
    if (!cancelled && target !== active.index) {
      reorder(active.index, target);
    } else {
      applyLayout(layout);
      document.querySelector("#layout-status").textContent = cancelled ? "Reordering cancelled." : "Position unchanged.";
    }
    document.querySelector("#layout-editor").children[cancelled ? active.index : target].children[0].focus();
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
    if (saving || drag) return;
    editing = !editing;
    document.querySelector("#edit-panel").classList.toggle("hidden", !editing);
    event.currentTarget.setAttribute("aria-pressed", String(editing));
    event.currentTarget.textContent = editing ? "Done arranging" : "Edit layout";
  });
  document.querySelector("#save-layout").addEventListener("click", async () => {
    if (!editing || saving || drag || !layout) return;
    saving = true;
    document.querySelector("#save-layout").disabled = true;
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
      document.querySelector("#edit-toggle").textContent = "Edit layout";
    } catch (error) {
      showError("Layout was not saved. " + error.message);
    } finally {
      saving = false;
      document.querySelector("#save-layout").disabled = false;
    }
  });
  document.querySelector("#add-block-button").addEventListener("click", () => {
    const selector = document.querySelector("#add-block");
    const type = selector.value;
    if (!editing || saving || drag || !layout || !type || layout.blocks.some((block) => block.type === type) || layout.blocks.length >= 12) return;
    const id = `${type}-${Date.now().toString(36)}`;
    layout.blocks.push({ id, type, size: ["calendar", "homey", "energy"].includes(type) ? "large" : "medium" });
    selector.value = "";
    applyLayout(layout);
  });

  const forecastSymbol = (description) => {
    if (typeof description !== "string" || !description.trim()) return ["?", "Conditions unknown"];
    const text = description.toLocaleLowerCase("nl");
    if (/\b(geen|zonder|niet)\b/.test(text)) return ["?", `Conditions unknown: ${description}`];
    if (/\bonweer|onweers/.test(text)) return ["⛈", description];
    if (/sneeuw|ijzel|hagel/.test(text)) return ["🌨", description];
    if (/regen|buien|bui\b/.test(text)) return ["🌧", description];
    if (/mist|nevel/.test(text)) return ["🌫", description];
    if (/onbewolkt/.test(text)) return ["☀", description];
    if (/bewolkt|bewolking|wolken/.test(text)) {
      return [/zon|opklaring|half|licht|afwisselend/.test(text) ? "🌤" : "☁", description];
    }
    if (/zonnig|zonovergoten|helder/.test(text)) return ["☀", description];
    return ["?", `Conditions unknown: ${description}`];
  };
  let hasWeatherData = false;
  const describeWeather = async () => {
    const status = document.querySelector("#weather-status");
    try {
      const data = await requestFeed("/api/v1/controller/weather");
      const station = data.station || {};
      const temperature = station.temperature ?? station.temperaturefeel;
      document.querySelector("#temperature").textContent =
        typeof temperature === "number" ? `${Math.round(temperature)}°` : "—°";
      document.querySelector("#weather-description").textContent =
        station.weatherdescription || station.icon || "Local conditions";
      const current = document.querySelector("#weather-symbol");
      if (current) {
        const [symbol, description] = forecastSymbol(station.weatherdescription);
        current.textContent = symbol;
        current.setAttribute("aria-label", description);
      }
      document.querySelector("#weather-station").textContent =
        `${station.stationname || "Nearest station"} · Buienradar`;
      const forecast = document.querySelector("#forecast");
      forecast.replaceChildren();
      for (const day of data.forecast || []) {
        const item = document.createElement("div");
        item.className = "forecast-day";
        const label = document.createElement("span");
        const date = typeof day.day === "string" && /^(\d{4})-(\d{2})-(\d{2})/.exec(day.day);
        const format = (options) => new Intl.DateTimeFormat(undefined, options)
          .format(new Date(Number(date[1]), Number(date[2]) - 1, Number(date[3])));
        // Half-width cards show the line break; full-width ones collapse it to a space.
        label.textContent = date
          ? `${format({ weekday: "short" })}\n${format({ day: "numeric", month: "short" }).replace(/ /g, "\u00a0")}`
          : day.weekday || day.day || "Day";
        const icon = document.createElement("span");
        const [symbol, description] = forecastSymbol(day.weatherdescription);
        icon.className = "forecast-icon";
        icon.textContent = symbol;
        icon.setAttribute("role", "img");
        icon.setAttribute("aria-label", description);
        const range = document.createElement("b");
        const low = day.mintemperature ?? day.minTemperature;
        const high = day.maxtemperature ?? day.maxTemperature;
        range.textContent = low != null && high != null ? `${Math.round(low)}° / ${Math.round(high)}°` : "—";
        item.append(label, icon, range);
        forecast.append(item);
      }
      hasWeatherData = true;
      if (status) status.textContent = "";
      return true;
    } catch {
      const message = hasWeatherData
        ? "Weather update failed; showing last reading. Retrying shortly."
        : "Weather unavailable. Retrying shortly.";
      if (status) status.textContent = message;
      else if (!hasWeatherData) document.querySelector("#weather-description").textContent = message;
      return false;
    }
  };

  let hasNewsData = false;
  const loadNews = async () => {
    const list = document.querySelector("#news-list");
    if (!list) return false;
    const status = document.querySelector("#news-status");
    try {
      const data = await requestFeed("/api/v1/controller/news");
      list.replaceChildren(...(data.items || []).map((item) => {
        const row = document.createElement("li");
        const link = document.createElement("a");
        link.href = item.link;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        link.textContent = item.title;
        const published = document.createElement("time");
        const date = item.published ? new Date(item.published) : null;
        published.textContent = date && !Number.isNaN(date.getTime())
          ? new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" }).format(date)
          : "";
        row.append(published, link);
        return row;
      }));
      status.textContent = "";
      hasNewsData = true;
      return true;
    } catch {
      status.textContent = hasNewsData
        ? "News update failed; showing last headlines. Retrying shortly."
        : "Headlines are unavailable right now. Retrying shortly.";
      return false;
    }
  };

  const loadWaste = async () => {
    const list = document.querySelector("#waste-list");
    if (!list || document.hidden) return;
    const status = document.querySelector("#waste-status");
    try {
      const data = await request("/api/v1/controller/waste");
      const now = new Date();
      const today = Date.UTC(now.getFullYear(), now.getMonth(), now.getDate());
      let soon = "";
      list.replaceChildren(...(data.items || []).map((item) => {
        const [year, month, day] = item.date.split("-").map(Number);
        const days = (Date.UTC(year, month - 1, day) - today) / 86400000;
        const relative = days === 0 ? "Today" : days === 1 ? "Tomorrow" : "";
        const date = new Date(year, month - 1, day);
        const row = document.createElement("li");
        const icon = document.createElement("img");
        icon.src = `${list.dataset.icons}${item.type}.svg`;
        icon.alt = item.title;
        icon.title = item.title;
        const when = document.createElement("span");
        when.textContent = relative || new Intl.DateTimeFormat(undefined, { weekday: "short" }).format(date);
        const label = document.createElement("b");
        label.textContent = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short" }).format(date);
        if (relative) {
          row.className = "is-soon";
          soon ||= `${relative}: ${data.items.filter((other) => other.date === item.date).map((other) => other.title).join(", ")}`;
        }
        row.append(icon, when, label);
        return row;
      }));
      status.textContent = soon || (data.items?.length ? "No collection today or tomorrow" : "No collections planned");
      status.classList.toggle("is-soon", Boolean(soon));
    } catch (error) {
      list.replaceChildren();
      status.textContent = error.message;
      status.classList.remove("is-soon");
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

  const timeFormat = new Intl.DateTimeFormat(undefined, {
    hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  });
  const dateFormat = new Intl.DateTimeFormat(undefined, {
    weekday: "long", month: "long", day: "numeric",
  });
  const updateClock = () => {
    const now = new Date();
    const clock = document.querySelector("#clock-time");
    clock.textContent = timeFormat.format(now);
    clock.setAttribute("datetime", now.toISOString());
    document.querySelector("#today-label").textContent = dateFormat.format(now);
  };
  updateClock();
  setInterval(updateClock, 1000);
  initializeLayout();
  refreshFeed(describeWeather);
  loadMusic();
  refreshFeed(loadNews);
  loadWaste();
  // Keeps "Today"/"Tomorrow" current; the server only asks ROVA once an hour.
  setInterval(loadWaste, 300000);
})();
