(() => {
  const widget = document.querySelector('[data-widget="homey"]');
  if (!widget) return;
  const element = (tag, text) => {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    return node;
  };
  const root = element("div");
  const message = element("p");
  message.className = "homey-message";
  message.setAttribute("role", "status");
  const header = widget.querySelector(".card-head");
  widget.replaceChildren(...(header ? [header] : []), element("h2", "Favorites"), message, root);
  let connected = false;
  let refreshing = false;
  let polling = false;
  let revision = 0;
  let pendingWrites = 0;
  let pollFailed = false;
  let loadFailed = false;
  let deviceViews = new Map();

  const api = async (path, body) => {
    const uncertain = "Homey did not confirm the request; an action may have completed. Check its state before retrying.";
    const mutation = body !== undefined;
    if (mutation) {
      pendingWrites++;
      revision++;
    }
    let response;
    try {
      try {
        response = await fetch(`/homey-control/${path}`, {
          method: mutation ? "POST" : "GET",
          cache: "no-store",
          headers: mutation ? {
            "Content-Type": "application/json",
            "X-CSRF-Token": document.body.dataset.csrf || "",
          } : {},
          ...(mutation ? { body: JSON.stringify(body) } : {}),
        });
      } catch {
        throw new Error(mutation ? uncertain : "Homey could not be reached.");
      }
      const result = await response.json().catch(() => ({}));
      if (mutation && (response.status === 408 || response.status >= 500)) throw new Error(uncertain);
      if (!response.ok) throw new Error(result.error || (mutation ? uncertain : "Homey could not be reached."));
      if ((path.startsWith("device/") || path.startsWith("flow/")) && result.ok !== true) throw new Error(uncertain);
      return result;
    } finally {
      if (mutation) {
        pendingWrites--;
        revision++;
        setTimeout(refreshStates, 1500);
      }
    }
  };
  const button = (label, action) => {
    const node = element("button", label);
    node.type = "button";
    node.addEventListener("click", async () => {
      node.disabled = true;
      message.textContent = "";
      try { await action(); } catch (error) { message.textContent = error.message; }
      finally { node.disabled = false; }
    });
    return node;
  };
  const connect = async () => {
    const result = await api("connect", {});
    const url = new URL(result.url);
    if (url.protocol !== "https:" || url.hostname !== "api.athom.com" || url.pathname !== "/oauth2/authorise") {
      throw new Error("Invalid authorization destination.");
    }
    window.location.assign(url.href);
  };
  const refresh = async () => {
    revision++;
    refreshing = true;
    connected = false;
    try {
      await render();
      loadFailed = false;
    } catch (error) {
      loadFailed = true;
      throw error;
    } finally {
      refreshing = false;
    }
  };
  // Existing tiles stay on screen until the replacement content is ready.
  const render = async () => {
    const status = await api("status");
    if (status.status === "setup_required") {
      root.replaceChildren();
      message.textContent = "Homey controls need a separate control client configuration.";
      return;
    }
    if (status.status === "account_mismatch") {
      root.replaceChildren();
      message.textContent = "The control account does not match your signed-in account.";
      return;
    }
    if (status.status === "disconnected") {
      message.textContent = "Connect a separate Homey control account.";
      root.replaceChildren(button("Connect controls", connect));
      return;
    }
    const data = await api("catalog");
    connected = true;
    message.textContent = "";
    pollFailed = false;
    deviceViews = new Map();
    const selectedDevices = new Set(data.favorites.devices);
    const selectedFlows = new Set(data.favorites.flows);
    const panel = element("div");
    panel.className = "homey-devices";
    const flows = element("div");
    flows.className = "homey-flows";
    for (const device of data.devices.filter((item) => selectedDevices.has(item.id))) {
      const view = deviceTile(device);
      deviceViews.set(device.id, view);
      panel.append(view.tile);
    }
    for (const flow of data.flows.filter((item) => selectedFlows.has(`${item.kind}:${item.id}`))) {
      flows.append(button(`Run ${flow.name}`, async () => {
        await api(`flow/${flow.kind}/${encodeURIComponent(flow.id)}`, {});
        message.textContent = "Flow started.";
      }));
    }
    const content = [];
    if (!panel.childNodes.length && !flows.childNodes.length) content.push(element("p", "No available favorites selected."));
    if (panel.childNodes.length) content.push(panel);
    if ([...deviceViews.values()].some((view) => view.range)) {
      const hint = element("p", "Tap a tile to switch it. Swipe sideways to set brightness.");
      hint.className = "device-hint";
      content.push(hint);
    }
    if (flows.childNodes.length) {
      const title = element("span", "Flows");
      title.className = "flow-label";
      content.push(title, flows);
    }
    const settings = element("details");
    settings.append(element("summary", "Choose shared favorites"));
    const picks = { devices: [], flows: [] };
    const choices = (heading, items, type, getId, selected) => {
      settings.append(element("h3", heading));
      for (const item of items) {
        const label = element("label");
        const checkbox = element("input");
        checkbox.type = "checkbox";
        checkbox.checked = selected.has(getId(item));
        picks[type].push([getId(item), checkbox]);
        label.append(checkbox, document.createTextNode(item.name));
        settings.append(label, element("br"));
      }
    };
    choices("Devices", data.devices, "devices", (item) => item.id, selectedDevices);
    choices("Runnable Flows", data.flows, "flows", (item) => `${item.kind}:${item.id}`, selectedFlows);
    settings.append(button("Save favorites", async () => {
      const values = {};
      for (const [type, list] of Object.entries(picks)) values[type] = list.filter(([, input]) => input.checked).map(([id]) => id);
      await api("favorites", values);
      await refresh();
    }));
    const actions = element("div");
    actions.className = "homey-actions";
    actions.append(button("Refresh", refresh), button("Reconnect controls", connect));
    root.replaceChildren(...content, settings, actions);
  };
  const showState = (view) => {
    const { onoff, dim } = view.device.values;
    const available = view.device.available !== false;
    const switchable = typeof onoff === "boolean";
    const dimmable = Boolean(view.range) && typeof dim === "number";
    const percent = view.preview ?? (dimmable ? Math.round(dim * 100) : null);
    const parts = [];
    if (switchable) parts.push(onoff ? "On" : "Off");
    if (dimmable) parts.push(`${percent}%`);
    const text = !available ? "Unavailable" : parts.join(" · ") || "State unavailable";
    const on = available && onoff === true;
    view.state.textContent = text;
    view.tile.className = on ? "device-tile is-on" : "device-tile";
    view.toggle.disabled = !available || !(switchable || dimmable);
    view.toggle.setAttribute("aria-label", `${view.device.name}, ${text}`);
    if (switchable) view.toggle.setAttribute("aria-pressed", String(onoff));
    if (view.range) {
      view.range.disabled = !available || !dimmable;
      view.range.value = String(percent ?? 0);
      view.fill.style.width = available && percent !== null ? `${percent}%` : "0%";
    }
  };
  // Only one brightness write runs at a time; later changes replace the queued value.
  const setBrightness = async (view, percent) => {
    view.preview = percent;
    view.queued = percent;
    showState(view);
    if (view.sending) return;
    view.sending = true;
    message.textContent = "";
    try {
      while (view.queued !== null) {
        const value = view.queued / 100;
        view.queued = null;
        await api(`device/${encodeURIComponent(view.device.id)}`, { capability: "dim", value });
        view.device.values = { ...view.device.values, dim: value };
      }
    } catch (error) {
      view.queued = null;
      message.textContent = error.message;
    } finally {
      view.sending = false;
      if (!view.drag?.active) view.preview = null;
      showState(view);
    }
  };
  const deviceTile = (device) => {
    const tile = element("div");
    const toggle = element("button");
    toggle.type = "button";
    toggle.className = "device-toggle";
    const state = element("span");
    state.className = "device-state";
    toggle.append(element("strong", device.name), state);
    const view = {
      device, tile, toggle, state, range: null, fill: null,
      preview: null, queued: null, sending: false, switching: false, drag: null, swiped: false,
    };

    toggle.addEventListener("click", async (event) => {
      // A swipe may be followed by a click; keyboard clicks have no detail count.
      const swiped = view.swiped && event?.detail !== 0;
      view.swiped = false;
      if (swiped || view.switching || typeof view.device.values.onoff !== "boolean") return;
      view.switching = true;
      message.textContent = "";
      try {
        const value = !view.device.values.onoff;
        await api(`device/${encodeURIComponent(device.id)}`, { capability: "onoff", value });
        view.device.values = { ...view.device.values, onoff: value };
      } catch (error) {
        message.textContent = error.message;
      } finally {
        view.switching = false;
        showState(view);
      }
    });

    if (typeof device.values.dim !== "number") {
      tile.append(toggle);
      showState(view);
      return view;
    }

    view.fill = element("span");
    view.fill.className = "device-fill";
    view.fill.setAttribute("aria-hidden", "true");
    const range = element("input");
    range.type = "range";
    range.className = "device-range";
    range.min = "0";
    range.max = "100";
    range.step = "5";
    range.setAttribute("aria-label", `Brightness for ${device.name}`);
    range.addEventListener("input", () => {
      view.preview = Number(range.value);
      showState(view);
    });
    range.addEventListener("change", () => setBrightness(view, Number(range.value)));
    view.range = range;
    toggle.className = "device-toggle is-slider";

    const position = (event) => {
      const rect = toggle.getBoundingClientRect();
      return Math.round(Math.min(1, Math.max(0, (event.clientX - rect.left) / rect.width)) * 100);
    };
    const endDrag = (event, cancelled) => {
      const drag = view.drag;
      if (!drag || drag.id !== event.pointerId) return;
      view.drag = null;
      if (!drag.active) return;
      view.swiped = true;
      if (cancelled || range.disabled) {
        if (!view.sending) view.preview = null;
        showState(view);
        return;
      }
      return setBrightness(view, position(event));
    };
    toggle.addEventListener("pointerdown", (event) => {
      view.swiped = false;
      if (range.disabled || (event.pointerType === "mouse" && event.button !== 0)) return;
      view.drag = { id: event.pointerId, x: event.clientX, y: event.clientY, active: false };
    });
    toggle.addEventListener("pointermove", (event) => {
      const drag = view.drag;
      if (!drag || drag.id !== event.pointerId) return;
      if (!drag.active) {
        const across = Math.abs(event.clientX - drag.x);
        if (across < 8 || across <= Math.abs(event.clientY - drag.y)) return;
        drag.active = true;
        toggle.setPointerCapture(event.pointerId);
      }
      view.preview = position(event);
      showState(view);
    });
    toggle.addEventListener("pointerup", (event) => endDrag(event, false));
    toggle.addEventListener("pointercancel", (event) => endDrag(event, true));

    tile.append(view.fill, toggle, range);
    showState(view);
    return view;
  };
  const load = () => {
    message.textContent = "Loading Homey…";
    return refresh().catch((error) => { message.textContent = error.message; });
  };
  const refreshStates = async () => {
    if (document.hidden || refreshing || polling || pendingWrites) return;
    if (loadFailed) return load();
    if (!connected) return;
    polling = true;
    const started = revision;
    try {
      const data = await api("devices");
      if (revision !== started || refreshing || pendingWrites) return;
      const devices = new Map(data.devices.map((device) => [device.id, device]));
      for (const [id, view] of deviceViews) {
        const latest = devices.get(id);
        view.device.values = latest ? latest.values : {};
        view.device.available = latest ? latest.available : false;
        showState(view);
      }
      if (pollFailed) message.textContent = "";
      pollFailed = false;
    } catch (error) {
      if (revision === started) {
        message.textContent = `Homey state could not be refreshed. ${error.message}`;
        pollFailed = true;
      }
    } finally {
      polling = false;
    }
  };
  setInterval(refreshStates, 15000);
  document.addEventListener("visibilitychange", refreshStates);
  load();
})();
