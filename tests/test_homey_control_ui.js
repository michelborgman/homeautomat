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
    }
    append(...children) { this.children.push(...children); }
    replaceChildren(...children) { this.children = children; }
    get childNodes() { return this.children; }
    querySelector() { return null; }
    setAttribute(name, value) { this[name] = value; }
    addEventListener(name, callback) { this.listeners[name] = callback; }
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
    setState: (value) => { state = value; },
    setCatalogRequest: (value) => { catalogRequest = value; },
    setCatalogFails: (value) => { catalogFails = value; },
  };
}

test("Homey refreshes device state without discarding brightness or favorites edits", async () => {
  const ui = harness();
  await flush();
  assert.equal(ui.intervals[0].delay, 15000);
  assert.ok(ui.button("Turn off"), JSON.stringify(ui.nodes().map((node) => [node.tag, node.textContent])));
  assert.ok(ui.nodes().includes(ui.header));
  assert.equal(ui.button("Turn off")["aria-label"], "Turn off Light");
  const dim = ui.nodes().find((node) => node.type === "range");
  const brightness = ui.nodes().find((node) => node.className === "brightness-value");
  const settings = ui.nodes().find((node) => node.tag === "details");
  const checkbox = ui.nodes().find((node) => node.type === "checkbox");
  dim.value = "73";
  dim.listeners.input();
  assert.equal(brightness.textContent, "73%");
  settings.open = true;
  checkbox.checked = false;

  ui.setState({ onoff: false, dim: 0.2 });
  await ui.intervals[0].callback();
  assert.ok(ui.button("Turn on"));
  assert.equal(ui.button("Turn on")["aria-label"], "Turn on Light");
  assert.equal(dim.value, "73");
  assert.equal(brightness.textContent, "73%");
  assert.equal(settings.open, true);
  assert.equal(checkbox.checked, false);

  await ui.button("Turn on").listeners.click();
  const action = ui.calls.find(({ path }) => path.endsWith("/device/light"));
  assert.deepEqual(JSON.parse(action.options.body), { capability: "onoff", value: true });
  assert.ok(ui.button("Turn off"));
  assert.equal(ui.timeouts[0].delay, 1500);

  ui.document.hidden = true;
  const count = ui.calls.length;
  await ui.intervals[0].callback();
  assert.equal(ui.calls.length, count);
  ui.document.hidden = false;
  ui.setState({ onoff: false, dim: 0.3 });
  await ui.listeners.visibilitychange();
  assert.ok(ui.button("Turn on"));
});

test("Homey ignores stale poll responses and reports refresh failures", async () => {
  const ui = harness();
  await flush();
  let resolveOld;
  ui.setCatalogRequest(() => new Promise((resolve) => { resolveOld = resolve; }));
  const oldPoll = ui.intervals[0].callback();
  await flush();
  ui.setCatalogRequest(null);
  await ui.button("Turn off").listeners.click();
  resolveOld({
    ok: true, status: 200,
    json: async () => ({ devices: [{ id: "light", available: true, values: { onoff: true, dim: 0.5 } }] }),
  });
  await oldPoll;
  assert.ok(ui.button("Turn on"));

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
  assert.ok(!ui.button("Turn off"));
  ui.setCatalogFails(false);
  await ui.intervals[0].callback();
  const toggle = ui.button("Turn off");
  const count = ui.calls.length;
  await toggle.listeners.click();
  assert.equal(ui.button("Turn on"), toggle);
  assert.equal(ui.calls.length, count + 1);
});

test("a started Flow schedules a state refresh without repeating the action", async () => {
  const ui = harness();
  await flush();
  await ui.button("Run Evening").listeners.click();
  assert.ok(ui.nodes().some((node) => node.textContent === "Flow started."));
  ui.setState({ onoff: false, dim: 0.1 });
  await ui.timeouts[0].callback();
  assert.ok(ui.button("Turn on"));
  assert.equal(ui.calls.filter(({ path }) => path.endsWith("/flow/flow/evening")).length, 1);
});
