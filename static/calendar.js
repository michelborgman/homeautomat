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
  controls.className = "calendar-controls";
  const settings = document.createElement("div");
  const events = document.createElement("div");
  events.className = "calendar-scroll";
  events.setAttribute("role", "region");
  events.setAttribute("tabindex", "0");
  events.setAttribute("aria-label", "Google Calendar three week view");
  const header = card.querySelector(".card-head");
  card.replaceChildren(...(header ? [header] : []), heading, message, controls, events, settings);
  const weekdays = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];
  const months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  let startWeek;
  let followToday = true;
  let hasSelection = false;
  let calendarReady = false;
  let observedDay;
  let generation = 0;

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
  const dateKey = (date) => `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")}`;
  const addDays = (date, count) => new Date(date.getFullYear(), date.getMonth(), date.getDate() + count);
  const monday = (date) => addDays(date, -((date.getDay() + 6) % 7));
  startWeek = monday(new Date());
  observedDay = dateKey(new Date());
  const isoWeek = (date) => {
    const thursday = new Date(Date.UTC(date.getFullYear(), date.getMonth(), date.getDate()));
    thursday.setUTCDate(thursday.getUTCDate() + 4 - (thursday.getUTCDay() || 7));
    const yearStart = new Date(Date.UTC(thursday.getUTCFullYear(), 0, 1));
    return Math.ceil(((thursday - yearStart) / 86400000 + 1) / 7);
  };
  const gridWindow = () => [startWeek, addDays(startWeek, 21)];
  const renderGrid = (start, end, items) => {
    events.replaceChildren();
    const grid = document.createElement("div");
    grid.className = "calendar-grid";
    for (let week = start; week < end; week = addDays(week, 7)) {
      const row = document.createElement("div");
      row.className = "calendar-week";
      const weekLabel = document.createElement("div");
      weekLabel.className = "calendar-week-number";
      weekLabel.textContent = `Week ${isoWeek(week)}`;
      row.append(weekLabel);
      for (let offset = 0; offset < 7; offset++) {
        const day = addDays(week, offset);
        const next = addDays(day, 1);
        const dayCard = document.createElement("section");
        const isToday = dateKey(day) === dateKey(new Date());
        dayCard.className = "calendar-day" + (isToday ? " calendar-day-today" : "");
        if (isToday) dayCard.setAttribute("aria-current", "date");
        const label = document.createElement("h3");
        label.textContent = `${weekdays[day.getDay()]} ${String(day.getDate()).padStart(2, "0")} ${months[day.getMonth()]}`;
        dayCard.append(label);
        if (isToday) {
          const today = document.createElement("span");
          today.className = "calendar-today-label";
          today.textContent = "Today";
          dayCard.append(today);
        }
        const list = document.createElement("ul");
        for (const event of items) {
          const overlaps = event.all_day
            ? event.start < dateKey(next) && event.end > dateKey(day)
            : new Date(event.start) < next && new Date(event.end) > day;
          if (!overlaps) continue;
          const item = document.createElement("li");
          const when = document.createElement("span");
          when.textContent = event.all_day ? "All day" :
            (new Date(event.start) < day ? "Continues" :
              new Date(event.start).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" }));
          const title = document.createElement("strong");
          title.textContent = event.summary;
          item.append(when, title);
          if (event.location) {
            const location = document.createElement("p");
            location.textContent = event.location;
            item.append(location);
          }
          list.append(item);
        }
        dayCard.append(list);
        row.append(dayCard);
      }
      grid.append(row);
    }
    events.append(grid);
  };
  const displayEvents = async () => {
    const current = ++generation;
    const [start, end] = gridWindow();
    const last = addDays(end, -1);
    heading.textContent = `${start.getDate()} ${months[start.getMonth()]} ${start.getFullYear()} – ${last.getDate()} ${months[last.getMonth()]} ${last.getFullYear()}`;
    renderGrid(start, end, []);
    if (!hasSelection) {
      message.textContent = "Select calendars to show upcoming events. Selection is shared across dashboard browsers.";
      return;
    }
    message.textContent = "Loading calendar…";
    try {
      const query = new URLSearchParams({ start: start.toISOString(), end: end.toISOString() });
      const data = await request(`/events?${query}`);
      if (current !== generation) return;
      renderGrid(start, end, data.events);
      message.textContent = data.truncated
        ? `Showing up to ${data.limit} events; more events may be missing from this calendar view. Scroll sideways to see all days.`
        : "Read-only · Local time · Scroll sideways to see all days.";
    } catch (error) {
      if (current !== generation) return;
      throw error;
    }
  };
  const load = async () => {
    generation++;
    hasSelection = false;
    calendarReady = false;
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
    hasSelection = status.selected_calendars.length > 0;
    const data = await request("/calendars");
    calendarReady = true;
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
      hasSelection = calendarIds.length > 0;
      await displayEvents();
    }), button("Disconnect from dashboard", async () => {
      await request("/connection", { method: "DELETE" });
      await load();
    }));
    const navigate = (delta) => async () => {
      const next = addDays(startWeek, delta * 7);
      if (next.getFullYear() < 1900 || next.getFullYear() > 2100) return;
      startWeek = next;
      followToday = false;
      await displayEvents();
    };
    controls.append(button("Previous week", navigate(-1)), button("Today", async () => {
      startWeek = monday(new Date());
      followToday = true;
      await displayEvents();
    }), button("Next week", navigate(1)), button("Refresh events", displayEvents));
    settings.append(disclosure);
    await displayEvents();
  };
  const checkDate = () => {
    const today = new Date();
    if (dateKey(today) !== observedDay) {
      observedDay = dateKey(today);
      if (followToday) startWeek = monday(today);
      if (calendarReady) displayEvents().catch((error) => { message.textContent = error.message; });
    }
  };
  const scheduleDateCheck = () => {
    const now = new Date();
    setTimeout(() => {
      checkDate();
      scheduleDateCheck();
    }, addDays(now, 1) - now + 100);
  };
  document.addEventListener("visibilitychange", checkDate);
  scheduleDateCheck();
  load().catch((error) => {
    message.textContent = error.message;
    if (error.reconnect) {
      controls.replaceChildren(connectButton());
      settings.replaceChildren();
    }
  });
})();
