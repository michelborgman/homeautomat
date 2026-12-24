(() => {
  "use strict";
  const card = document.querySelector('[data-widget="calendar"]');
  if (!card) return;
  const api = "/api/v1/controller/calendar";
  const heading = document.createElement("h2");
  heading.textContent = "Google Calendar";
  const message = document.createElement("p");
  message.className = "muted";
  message.setAttribute("role", "status");
  const controls = document.createElement("div");
  const settings = document.createElement("div");
  const events = document.createElement("ul");
  events.setAttribute("aria-label", "Upcoming Google Calendar events");
  const header = card.querySelector(".card-head");
  card.replaceChildren(...(header ? [header] : []), heading, message, controls, events, settings);

  const request = async (path, options = {}) => {
    const response = await fetch(api + path, {
      cache: "no-store", credentials: "same-origin", ...options,
      headers: {
        ...(options.body ? { "Content-Type": "application/json" } : {}),
        ...(options.method ? { "X-CSRF-Token": document.body.dataset.csrf || "" } : {}),
      },
    });
    const data = await response.json();
    if (!response.ok) {
      const error = new Error(data.error || "Google Calendar is unavailable.");
      error.reconnect = data.reconnect_required;
      throw error;
    }
    return data;
  };
  const button = (label, action) => {
    const node = document.createElement("button");
    node.type = "button";
    node.textContent = label;
    node.addEventListener("click", async () => {
      node.disabled = true;
      try {
        await action();
      } catch (error) {
        message.textContent = error.message;
        if (error.reconnect) {
          controls.replaceChildren(connectButton());
          events.replaceChildren();
          settings.replaceChildren();
        }
      } finally {
        node.disabled = false;
      }
    });
    return node;
  };
  const connectButton = () => button("Connect Google Calendar (read-only)", async () => {
    const data = await request("/authorize", { method: "POST" });
    const destination = new URL(data.authorization_url);
    if (destination.origin !== "https://accounts.google.com" ||
        destination.pathname !== "/o/oauth2/v2/auth" ||
        destination.username || destination.password) {
      throw new Error("Google authorization address is invalid.");
    }
    window.location.assign(destination.href);
  });
  const displayEvents = async () => {
    const data = await request("/events");
    events.replaceChildren();
    for (const event of data.events) {
      const item = document.createElement("li");
      const title = document.createElement("strong");
      title.textContent = event.summary;
      const when = document.createElement("span");
      const start = new Date(event.all_day ? `${event.start}T00:00:00` : event.start);
      when.textContent = event.all_day
        ? ` · ${start.toLocaleDateString()} · All day`
        : ` · ${start.toLocaleString(undefined, { weekday: "short", month: "short",
          day: "numeric", hour: "numeric", minute: "2-digit" })}`;
      item.append(title, when);
      if (event.location) {
        const location = document.createElement("p");
        location.textContent = event.location;
        item.append(location);
      }
      events.append(item);
    }
    message.textContent = data.events.length
      ? "Next 7 days · Up to 50 events · Read-only"
      : "No upcoming events in the selected calendars during the next 7 days.";
  };
  const load = async () => {
    controls.replaceChildren();
    events.replaceChildren();
    settings.replaceChildren();
    message.textContent = "Checking Google Calendar…";
    const status = await request("/status");
    if (status.setup_needed) {
      message.textContent = status.configuration_invalid
        ? "Google Calendar configuration is invalid. Ask the dashboard administrator to check setup."
        : "Google Calendar setup is required. Ask the dashboard administrator to configure a read-only OAuth client.";
      return;
    }
    if (!status.connected) {
      message.textContent = "Connect one Google account to share selected calendars with this household dashboard.";
      controls.append(connectButton());
      return;
    }
    const data = await request("/calendars");
    const disclosure = document.createElement("details");
    disclosure.open = status.selected_calendars.length === 0;
    const summary = document.createElement("summary");
    summary.textContent = "Calendar settings";
    const selection = document.createElement("fieldset");
    const legend = document.createElement("legend");
    legend.textContent = "Shared calendars (up to 20)";
    selection.append(legend);
    const inputs = [];
    for (const calendar of data.calendars) {
      const label = document.createElement("label");
      const input = document.createElement("input");
      input.type = "checkbox";
      input.value = calendar.id;
      input.checked = calendar.selected;
      inputs.push(input);
      const name = document.createElement("span");
      name.textContent = calendar.name;
      label.append(input, name);
      selection.append(label);
    }
    disclosure.append(summary, selection, button("Save shared calendars", async () => {
      const calendarIds = inputs.filter((input) => input.checked).map((input) => input.value);
      await request("/calendars", { method: "PUT",
        body: JSON.stringify({ calendar_ids: calendarIds }) });
      disclosure.open = calendarIds.length === 0;
      await displayEvents();
    }), button("Disconnect from dashboard", async () => {
      await request("/connection", { method: "DELETE" });
      await load();
    }));
    controls.append(button("Refresh events", displayEvents));
    settings.append(disclosure);
    if (status.selected_calendars.length) await displayEvents();
    else message.textContent = "Select calendars to show upcoming events. Selection is shared across dashboard browsers.";
  };
  load().catch((error) => {
    message.textContent = error.message;
    if (error.reconnect) {
      controls.replaceChildren(connectButton());
      settings.replaceChildren();
    }
  });
})();
