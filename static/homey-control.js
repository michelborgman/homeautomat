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
  message.setAttribute("role", "status");
  widget.replaceChildren(element("h2", "Homey controls"), message, root);

  const api = async (path, body) => {
    const uncertain = "Homey did not confirm the request; an action may have completed. Check its state before retrying.";
    let response;
    try {
      response = await fetch(`/homey-control/${path}`, {
        method: body === undefined ? "GET" : "POST",
        cache: "no-store",
        headers: body === undefined ? {} : {
          "Content-Type": "application/json",
          "X-CSRF-Token": document.body.dataset.csrf || "",
        },
        ...(body === undefined ? {} : { body: JSON.stringify(body) }),
      });
    } catch {
      throw new Error(body === undefined ? "Homey could not be reached." : uncertain);
    }
    const result = await response.json().catch(() => ({}));
    if (body !== undefined && (response.status === 408 || response.status >= 500)) throw new Error(uncertain);
    if (!response.ok) throw new Error(result.error || (body === undefined ? "Homey could not be reached." : uncertain));
    if ((path.startsWith("device/") || path.startsWith("flow/")) && result.ok !== true) throw new Error(uncertain);
    return result;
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
    root.replaceChildren();
    const status = await api("status");
    if (status.status === "setup_required") {
      message.textContent = "Homey controls need a separate control client configuration.";
      return;
    }
    if (status.status === "account_mismatch") {
      message.textContent = "The control account does not match your signed-in account.";
      return;
    }
    if (status.status === "disconnected") {
      message.textContent = "Connect a separate Homey control account.";
      root.append(button("Connect controls", connect));
      return;
    }
    root.append(button("Reconnect controls", connect));
    const data = await api("catalog");
    message.textContent = "";
    const selectedDevices = new Set(data.favorites.devices);
    const selectedFlows = new Set(data.favorites.flows);
    const panel = element("div");
    for (const device of data.devices.filter((item) => selectedDevices.has(item.id))) {
      const row = element("div");
      row.append(element("strong", device.name));
      if (typeof device.values.onoff === "boolean") {
        row.append(button(device.values.onoff ? "Turn off" : "Turn on", async () => {
          await api(`device/${encodeURIComponent(device.id)}`, { capability: "onoff", value: !device.values.onoff });
          await refresh();
        }));
      } else {
        row.append(element("span", " State unavailable"));
      }
      if (typeof device.values.dim === "number") {
        const dim = element("input");
        dim.type = "range";
        dim.min = "0";
        dim.max = "100";
        dim.value = String(Math.round(device.values.dim * 100));
        dim.setAttribute("aria-label", `Brightness for ${device.name}`);
        row.append(dim, button("Set brightness", async () => {
          await api(`device/${encodeURIComponent(device.id)}`, { capability: "dim", value: Number(dim.value) / 100 });
          await refresh();
        }));
      }
      if (!device.available) row.append(element("span", " Unavailable"));
      panel.append(row);
    }
    for (const flow of data.flows.filter((item) => selectedFlows.has(`${item.kind}:${item.id}`))) {
      panel.append(button(`Run ${flow.name}`, async () => {
        await api(`flow/${flow.kind}/${encodeURIComponent(flow.id)}`, {});
        message.textContent = "Flow started.";
      }));
    }
    if (!panel.childNodes.length) panel.append(element("p", "No available favorites selected."));
    root.append(panel);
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
    root.append(settings, button("Refresh", refresh));
  };
  refresh().catch((error) => { message.textContent = error.message; });
})();
