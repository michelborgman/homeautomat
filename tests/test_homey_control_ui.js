const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync("static/homey-control.js", "utf8");
const flush = () => new Promise((resolve) => setImmediate(resolve));

function harness({ failing = false } = {}) {
  class Element {
    constructor(tag) {
      this.tag = tag;
      this.children = [];
      this.listeners = {};
      this.textContent = "";
      this.disabled = false;
      this.style = {};
    }
    append(...children) { this.children.push(...children); }
    replaceChildren(...children) { this.children = children; }
    get childNodes() { return this.children; }
    querySelector() { return null; }
    setAttribute(name, value) { this[name] = value; }
    addEventListener(name, callback) { this.listeners[name] = callback; }
    setPointerCapture(id) { this.pointer = id; }
    getBoundingClientRect() { return { left: 100, width: 200 }; }
  }
  const widget = new Element("article");
  const header = new Element("header");
  widget.querySelector = (selector) => selector === ".card-head" ? header : null;
  const listeners = {};
  const intervals = [];
  const timeouts = [];
  const calls = [];
  let state = { onoff: true, dim: 0.5 };
  let catalogRequest = null;
  let catalogFails = failing;
  const document = {
    body: { dataset: { csrf: "fixture" } },
    hidden: false,
    activeElement: null,
    querySelector: () => widget,
    createElement: (tag) => new Element(tag),
    createTextNode: (text) => ({ textContent: text }),
    addEventListener: (name, callback) => { listeners[name] = callback; },
  };
  const catalog = () => ({
    devices: [{ id: "light", name: "Light", available: true, values: { ...state } }],
    flows: [{ id: "evening", kind: "flow", name: "Evening" }],
    favorites: { devices: ["light"], flows: ["flow:evening"] },
  });
  const fetch = async (path, options) => {
    calls.push({ path, options });
    const reads = path.endsWith("/catalog") || path.endsWith("/devices");
    if (reads && catalogRequest) return catalogRequest();
    if (reads && catalogFails) throw new Error("offline");
    if (path.endsWith("/device/light")) {
      const body = JSON.parse(options.body);
      state = { ...state, [body.capability]: body.value };
    }
    const data = path.endsWith("/status") ? { status: "connected" } :
      path.endsWith("/catalog") || path.endsWith("/devices") ? catalog() : { ok: true };
    return { ok: true, status: 200, json: async () => data };
  };
  vm.runInNewContext(source, {
    document, fetch, URL, window: { location: {} },
    setInterval: (callback, delay) => intervals.push({ callback, delay }),
    setTimeout: (callback, delay) => timeouts.push({ callback, delay }),
  });
  const nodes = () => {
    const result = [];
    const visit = (node) => {
      result.push(node);
      for (const child of node.children || []) visit(child);
    };
    visit(widget);
    return result;
  };
  return {
    document, intervals, timeouts, listeners, calls, nodes, header,
    button: (label) => nodes().find((node) => node.tag === "button" && node.textContent === label),
    tile: () => nodes().find((node) => node.tag === "button" && node.className?.startsWith("device-toggle")),
    stateText: () => nodes().find((node) => node.className === "device-state").textContent,
    writes: () => calls.filter(({ path }) => path.endsWith("/device/light"))
      .map(({ options }) => JSON.parse(options.body)),
    setState: (value) => { state = value; },
    setCatalogRequest: (value) => { catalogRequest = value; },
    setCatalogFails: (value) => { catalogFails = value; },
  };
}

test("Homey refreshes device state without discarding brightness or favorites edits", async () => {
  const ui = harness();
  await flush();
  assert.equal(ui.intervals[0].delay, 15000);
  const tile = ui.tile();
  assert.ok(tile, JSON.stringify(ui.nodes().map((node) => [node.tag, node.textContent])));
  assert.ok(ui.nodes().includes(ui.header));
  assert.equal(tile["aria-label"], "Light, On · 50%");
  assert.equal(tile["aria-pressed"], "true");
  assert.equal(ui.button("Set brightness"), undefined);
  const dim = ui.nodes().find((node) => node.type === "range");
  const fill = ui.nodes().find((node) => node.className === "device-fill");
  const settings = ui.nodes().find((node) => node.tag === "details");
  const checkbox = ui.nodes().find((node) => node.type === "checkbox");
  dim.value = "75";
  dim.listeners.input();
  assert.equal(fill.style.width, "75%");
  settings.open = true;
  checkbox.checked = false;

  ui.setState({ onoff: false, dim: 0.2 });
  await ui.intervals[0].callback();
  assert.equal(tile["aria-pressed"], "false");
  assert.equal(dim.value, "75");
  assert.equal(ui.stateText(), "Off · 75%");
  assert.equal(settings.open, true);
  assert.equal(checkbox.checked, false);

  await tile.listeners.click({ detail: 1 });
  assert.deepEqual(ui.writes(), [{ capability: "onoff", value: true }]);
  assert.equal(tile["aria-pressed"], "true");
  assert.equal(ui.timeouts[0].delay, 1500);

  ui.document.hidden = true;
  const count = ui.calls.length;
  await ui.intervals[0].callback();
  assert.equal(ui.calls.length, count);
  ui.document.hidden = false;
  ui.setState({ onoff: false, dim: 0.3 });
  await ui.listeners.visibilitychange();
  assert.equal(tile["aria-pressed"], "false");
});

test("swiping a tile sets brightness without toggling it", async () => {
  const ui = harness();
  await flush();
  const tile = ui.tile();
  const at = (clientX, clientY = 0) => ({ pointerId: 1, pointerType: "touch", clientX, clientY });

  tile.listeners.pointerdown(at(200));
  tile.listeners.pointermove(at(204, 40));
  await tile.listeners.pointerup(at(204, 40));
  assert.deepEqual(ui.writes(), []);

  tile.listeners.pointerdown(at(200));
  tile.listeners.pointermove(at(250));
  assert.equal(ui.stateText(), "On · 75%");
  tile.listeners.pointercancel(at(250));
  assert.equal(ui.stateText(), "On · 50%");
  assert.deepEqual(ui.writes(), []);

  tile.listeners.pointerdown(at(200));
  tile.listeners.pointermove(at(150));
  await tile.listeners.pointerup(at(150));
  await tile.listeners.click({ detail: 1 });
  assert.deepEqual(ui.writes(), [{ capability: "dim", value: 0.25 }]);
  assert.equal(ui.stateText(), "On · 25%");

  await tile.listeners.click({ detail: 0 });
  assert.deepEqual(ui.writes().at(-1), { capability: "onoff", value: false });
});

test("brightness changes made during a write are coalesced to the latest value", async () => {
  const ui = harness();
  await flush();
  const dim = ui.nodes().find((node) => node.type === "range");
  const pending = ["60", "70", "80"].map((value) => {
    dim.value = value;
    return dim.listeners.change();
  });
  await Promise.all(pending);
  await flush();
  assert.deepEqual(ui.writes().map((write) => write.value), [0.6, 0.8]);
  assert.equal(ui.stateText(), "On · 80%");
});

test("Homey ignores stale poll responses and reports refresh failures", async () => {
  const ui = harness();
  await flush();
  let resolveOld;
  ui.setCatalogRequest(() => new Promise((resolve) => { resolveOld = resolve; }));
  const oldPoll = ui.intervals[0].callback();
  await flush();
  ui.setCatalogRequest(null);
  await ui.tile().listeners.click();
  resolveOld({
    ok: true, status: 200,
    json: async () => ({ devices: [{ id: "light", available: true, values: { onoff: true, dim: 0.5 } }] }),
  });
  await oldPoll;
  assert.equal(ui.tile()["aria-pressed"], "false");

  ui.setCatalogFails(true);
  await ui.intervals[0].callback();
  assert.ok(ui.nodes().some((node) => node.textContent.includes("Homey state could not be refreshed")));
  ui.setCatalogFails(false);
  await ui.intervals[0].callback();
  assert.ok(!ui.nodes().some((node) => node.textContent.includes("Homey state could not be refreshed")));
});

test("a failed first load is retried and an action keeps the tiles in place", async () => {
  const ui = harness({ failing: true });
  await flush();
  assert.equal(ui.tile(), undefined);
  ui.setCatalogFails(false);
  await ui.intervals[0].callback();
  const toggle = ui.tile();
  const count = ui.calls.length;
  await toggle.listeners.click();
  assert.equal(ui.tile(), toggle);
  assert.equal(toggle["aria-pressed"], "false");
  assert.equal(ui.calls.length, count + 1);
});

test("a started Flow schedules a state refresh without repeating the action", async () => {
  const ui = harness();
  await flush();
  await ui.button("Run Evening").listeners.click();
  assert.ok(ui.nodes().some((node) => node.textContent === "Flow started."));
  ui.setState({ onoff: false, dim: 0.1 });
  await ui.timeouts[0].callback();
  assert.equal(ui.tile()["aria-pressed"], "false");
  assert.equal(ui.calls.filter(({ path }) => path.endsWith("/flow/flow/evening")).length, 1);
});
