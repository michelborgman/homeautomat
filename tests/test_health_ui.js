const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync("static/health.js", "utf8");
const flush = () => new Promise((resolve) => setImmediate(resolve));

function harness(initial) {
  const elements = new Map();
  const get = (selector) => {
    if (!elements.has(selector)) elements.set(selector, {
      listeners: {}, textContent: "",
      addEventListener(name, callback) { this.listeners[name] = callback; },
      showModal() { this.open = true; },
      close() { this.open = false; },
    });
    return elements.get(selector);
  };
  let response = initial;
  const intervals = [];
  const document = { hidden: false, querySelector: get, addEventListener() {} };
  vm.runInNewContext(source, {
    document, Number,
    fetch: async () => response,
    setInterval: (callback, delay) => intervals.push({ callback, delay }),
  });
  return { get, intervals, setResponse: (value) => { response = value; } };
}

test("health summary and dialog render measurements and report failures", async () => {
  const ui = harness({ ok: true, json: async () => ({
    temperature_c: 42.5, disk: { used_percent: 67.2, free_bytes: 10 * 1024 ** 3 },
    uptime_seconds: 90000, load_average: [0.2, 0.3, 0.4], version: "0.1.0",
    database: { size_bytes: 2 * 1024 ** 3, version: "16.2", estimated_rows: 123 },
  }) });
  await flush();
  assert.equal(ui.get("#health-temperature").textContent, "42.5°C");
  assert.equal(ui.get("#health-disk").textContent, "67.2%");
  assert.equal(ui.get("#health-db").textContent, "Connected");
  assert.equal(ui.get("#detail-db-size").textContent, "2.0 GiB");
  assert.equal(ui.get("#detail-db-rows").textContent, "123");
  assert.equal(ui.get("#detail-uptime").textContent, "1d 1h");
  assert.equal(ui.get("#detail-version").textContent, "0.1.0");
  ui.get("#health-open").listeners.click();
  assert.equal(ui.get("#health-dialog").open, true);
  let prevented = false;
  ui.get("#health-dialog").listeners.keydown({ key: "Escape", preventDefault() { prevented = true; } });
  assert.equal(prevented, true);
  assert.equal(ui.get("#health-dialog").open, false);
  ui.get("#health-open").listeners.click();
  ui.get("#health-close").listeners.click();
  assert.equal(ui.get("#health-dialog").open, false);
  await flush();
  ui.setResponse({ ok: false });
  assert.equal(ui.intervals[0].delay, 60000);
  await ui.intervals[0].callback();
  assert.equal(ui.get("#health-db").textContent, "Unavailable");
  assert.equal(ui.get("#detail-version").textContent, "Unavailable");
  assert.match(ui.get("#health-status").textContent, /unavailable/i);
});

test("partial readings stay available when database or temperature is unavailable", async () => {
  const ui = harness({ ok: true, json: async () => ({
    temperature_c: null, disk: { used_percent: 50, free_bytes: 1024 ** 3 },
    load_average: null, uptime_seconds: null, version: null, database: null,
  }) });
  await flush();
  assert.equal(ui.get("#health-temperature").textContent, "Unavailable");
  assert.equal(ui.get("#health-disk").textContent, "50%");
  assert.equal(ui.get("#health-db").textContent, "Unavailable");
  assert.equal(ui.get("#detail-version").textContent, "Unavailable");
  assert.match(ui.get("#health-status").textContent, /database metrics are unavailable/i);
});
