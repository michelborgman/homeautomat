(() => {
  "use strict";
  const card = document.querySelector('[data-widget="energy"]');
  if (!card) return;
  const chart = document.querySelector("#energy-chart");
  const table = document.querySelector("#energy-table-body");
  const status = document.querySelector("#energy-status");
  const svgNS = "http://www.w3.org/2000/svg";
  const hourFormat = new Intl.DateTimeFormat("en-GB", {
    timeZone: "Europe/Amsterdam", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  });
  const detailFormat = new Intl.DateTimeFormat("en-GB", {
    timeZone: "Europe/Amsterdam", weekday: "short", day: "numeric", month: "short",
    hour: "2-digit", minute: "2-digit", hourCycle: "h23", timeZoneName: "short",
  });
  const formatPrice = (value) => value.toLocaleString("en-GB", { maximumFractionDigits: 2 });
  const numeric = (value) => typeof value === "number" && Number.isFinite(value);
  let pending = false;

  const svg = (tag, attributes, text) => {
    const node = document.createElementNS(svgNS, tag);
    for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, String(value));
    if (text !== undefined) node.textContent = text;
    return node;
  };
  const cutoff = (hours, utility) => {
    const values = hours.map((hour) => hour[utility]).filter(numeric).sort((a, b) => a - b);
    return values.length ? values[Math.min(3, values.length - 1)] : null;
  };
  const render = (data) => {
    const hours = data.hours;
    if (!Array.isArray(hours) || hours.length !== 24 || !data.errors || typeof data.errors !== "object") {
      throw new Error("Invalid energy price data.");
    }
    const first = new Date(hours[0].start).getTime();
    if (!Number.isFinite(first) || hours.some((hour, index) =>
      new Date(hour.start).getTime() !== first + index * 3600000 ||
      !["electricity", "gas"].every((key) => hour[key] === null || numeric(hour[key])))) {
      throw new Error("Invalid energy price data.");
    }
    const keys = ["electricity", "gas"];
    const cutoffs = Object.fromEntries(keys.map((key) => [key, cutoff(hours, key)]));
    const hasNegative = hours.some((hour) => keys.some((key) => numeric(hour[key]) && hour[key] < 0));
    const extent = Object.fromEntries(keys.map((key) => {
      const values = hours.map((hour) => hour[key]).filter(numeric);
      return [key, values.length ? Math.max(...values.map(Math.abs), 1) : null];
    }));
    const top = 25, bottom = 205, left = 55, right = 905;
    const zero = hasNegative ? (top + bottom) / 2 : bottom;
    const range = zero - top;
    const yFor = (value, key) => zero - value / extent[key] * range;
    const cheapest = (value, key) => numeric(value) && cutoffs[key] !== null && value <= cutoffs[key];
    const children = [
      svg("title", { id: "energy-chart-title" }, "Hourly electricity and gas prices"),
      svg("desc", { id: "energy-chart-desc" },
        "Current hour and the next 23 hours, Amsterdam time. Electricity uses the left axis and the first bar of each hour; gas uses the right axis and the second bar. Lighter bars indicate the four lowest published prices per utility, including ties. An hourly price table follows the chart."),
      svg("text", { x: 2, y: 13, class: "energy-chart-label" }, "ct/kWh"),
      svg("text", { x: 958, y: 13, class: "energy-chart-label", "text-anchor": "end" }, "ct/m³"),
    ];
    for (const y of [top, (top + bottom) / 2, bottom]) {
      children.push(svg("line", { x1: left, x2: right, y1: y, y2: y,
        class: `energy-chart-grid${y === zero ? " energy-chart-zero" : ""}` }));
      for (const [key, x, anchor] of [["electricity", left - 8, "end"], ["gas", right + 8, "start"]]) {
        const value = extent[key] === null ? "—" : formatPrice((zero - y) / range * extent[key]);
        children.push(svg("text", { x, y: y + 4, "text-anchor": anchor, class: "energy-chart-label" }, value));
      }
    }
    const rows = [];
    hours.forEach((hour, index) => {
      const instant = new Date(hour.start);
      const center = left + (index + 0.5) * (right - left) / 24;
      if (index % 3 === 0 || index === 23) {
        children.push(svg("text", { x: center, y: 229, "text-anchor": "middle",
          class: "energy-chart-label" }, hourFormat.format(instant)));
      }
      const row = document.createElement("tr");
      const time = document.createElement("th");
      time.setAttribute("scope", "row");
      time.textContent = detailFormat.format(instant);
      row.append(time);
      keys.forEach((key, seriesIndex) => {
        const value = hour[key];
        const x = center + (seriesIndex === 0 ? -13 : 1);
        const cell = document.createElement("td");
        cell.textContent = numeric(value) ? formatPrice(value) : "Unavailable";
        if (cheapest(value, key)) {
          cell.className = "is-cheapest";
          cell.textContent += " · cheapest";
        }
        row.append(cell);
        if (!numeric(value)) {
          children.push(svg("line", { x1: x, x2: x + 12, y1: zero, y2: zero, class: "energy-chart-missing" }));
          return;
        }
        const y = yFor(value, key);
        const bar = svg("rect", { x, y: Math.min(y, zero), width: 12, height: Math.max(Math.abs(zero - y), 1),
          rx: 2, class: `energy-bar ${key}${cheapest(value, key) ? " cheapest" : ""}` });
        bar.append(svg("title", {}, `${detailFormat.format(instant)} · ${key}: ${formatPrice(value)} ${key === "gas" ? "ct/m³" : "ct/kWh"}${cheapest(value, key) ? " · cheapest" : ""}`));
        children.push(bar);
      });
      rows.push(row);
    });
    chart.replaceChildren(...children);
    table.replaceChildren(...rows);
    const notices = [];
    for (const key of keys) {
      const label = key === "gas" ? "Gas" : "Electricity";
      const missing = hours.filter((hour) => hour[key] === null).length;
      if (data.errors[key]) notices.push(`${label} prices are unavailable.`);
      else if (missing) notices.push(`${label}: ${missing} hour${missing === 1 ? "" : "s"} not yet published.`);
    }
    status.textContent = notices.length ? notices.join(" ") : "Current hour and next 23 · all-in prices.";
  };

  const refresh = async () => {
    if (pending || document.hidden || card.classList.contains("hidden")) return;
    pending = true;
    try {
      const response = await fetch("/api/v1/controller/energy", { cache: "no-store" });
      if (!response.ok) throw new Error("Energy prices are unavailable.");
      render(await response.json());
    } catch {
      chart.replaceChildren();
      table.replaceChildren();
      status.textContent = "Energy prices are unavailable. Try again later.";
    } finally {
      pending = false;
    }
  };
  new MutationObserver(refresh).observe(card, { attributes: true, attributeFilter: ["class"] });
  document.addEventListener("visibilitychange", refresh);
  setInterval(refresh, 300000);
  refresh();
})();
