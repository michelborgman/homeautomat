(() => {
  "use strict";
  const open = document.querySelector("#health-open");
  const dialog = document.querySelector("#health-dialog");
  const status = document.querySelector("#health-status");
  let pending = false;
  const set = (id, value) => { document.querySelector(id).textContent = value; };
  const number = (value) => typeof value === "number" && Number.isFinite(value);
  const bytes = (value) => number(value) ? `${(value / 1024 ** 3).toFixed(1)} GiB` : "Unavailable";
  const refresh = async () => {
    if (pending || document.hidden) return;
    pending = true;
    try {
      const response = await fetch("/api/v1/controller/health", { cache: "no-store" });
      if (!response.ok) throw new Error("System health is unavailable.");
      const data = await response.json();
      const temperature = number(data.temperature_c) ? `${data.temperature_c.toFixed(1)}°C` : "Unavailable";
      const disk = number(data.disk?.used_percent) ? `${data.disk.used_percent}%` : "Unavailable";
      const database = data.database ? "Connected" : "Unavailable";
      set("#health-temperature", temperature);
      set("#health-disk", disk);
      set("#health-db", database);
      set("#detail-temperature", temperature);
      set("#detail-disk", disk);
      set("#detail-free", bytes(data.disk?.free_bytes));
      set("#detail-load", Array.isArray(data.load_average) && data.load_average.every(number)
        ? data.load_average.map((value) => value.toFixed(2)).join(" / ") : "Unavailable");
      set("#detail-uptime", number(data.uptime_seconds)
        ? `${Math.floor(data.uptime_seconds / 86400)}d ${Math.floor(data.uptime_seconds % 86400 / 3600)}h` : "Unavailable");
      set("#detail-db", database);
      set("#detail-db-size", bytes(data.database?.size_bytes));
      set("#detail-db-rows", number(data.database?.estimated_rows)
        ? data.database.estimated_rows.toLocaleString() : "Unavailable");
      set("#detail-db-version", data.database?.version || "Unavailable");
      set("#detail-version", data.version || "Unavailable");
      status.textContent = data.database ? "Updated just now." : "Database metrics are unavailable.";
    } catch {
      set("#health-temperature", "Unavailable");
      set("#health-disk", "Unavailable");
      set("#health-db", "Unavailable");
      for (const id of ["temperature", "disk", "free", "load", "uptime", "db", "db-size", "db-rows", "db-version", "version"]) {
        set(`#detail-${id}`, "Unavailable");
      }
      status.textContent = "System health is unavailable. Try again later.";
    } finally {
      pending = false;
    }
  };
  open.addEventListener("click", () => {
    dialog.showModal();
    refresh();
  });
  dialog.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      event.preventDefault();
      dialog.close();
    }
  });
  document.querySelector("#health-close").addEventListener("click", () => dialog.close());
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
  refresh();
  setInterval(refresh, 60000);
})();
