const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync("static/controller.js", "utf8");
const flush = () => new Promise((resolve) => setImmediate(resolve));

function harness({ oldTemplate = false } = {}) {
  class Element {
    constructor() {
      this.dataset = {};
      this.listeners = {};
      this.children = [];
      this.classList = { add() {}, remove() {}, toggle() {} };
      this.style = {};
      this.textContent = "";
      this.disabled = false;
    }
    addEventListener(name, callback) { this.listeners[name] = callback; }
    setAttribute(name, value) { this[name] = value; }
    replaceChildren(...children) { this.children = children; }
    append(...children) { this.children.push(...children); }
    querySelectorAll() { return []; }
  }
  const elements = new Map();
  const get = (selector) => {
    if (!elements.has(selector)) elements.set(selector, new Element());
    return elements.get(selector);
  };
  const toggle = get('[data-command="toggle"]');
  toggle.dataset.command = "toggle";
  const next = new Element();
  next.dataset.command = "next";
  const body = new Element();
  body.dataset = { csrf: "fixture", volumio: "true", layout: '{"version":1,"blocks":[]}' };
  const listeners = {};
  const intervals = [];
  const timeouts = [];
  const calls = [];
  let state = { title: "First track", artist: "Artist", status: "play" };
  let stateRequest = null;
  let commandError = false;
  const document = {
    body,
    hidden: false,
    querySelector: (selector) => oldTemplate && selector === "#track-progress" ? null : get(selector),
    querySelectorAll: (selector) => selector === "[data-command]" ? [toggle, next] : [],
    createElement: () => new Element(),
    addEventListener: (name, callback) => { listeners[name] = callback; },
  };
  const fetch = async (path, options) => {
    calls.push({ path, options });
    if (path.endsWith("/state") && stateRequest) return stateRequest();
    if (path.endsWith("/command") && commandError) throw new Error("Network error");
    const data = path.endsWith("/state") ? { ...state } :
      path.includes("/browse") ? { navigation: { lists: [{ items: [
        { title: "Song", uri: "spotify:track:sample", service: "spop", type: "song" },
      ] }] } } :
      path.endsWith("/layout") ? { version: 1, blocks: [] } :
      path.endsWith("/weather") ? { station: {}, forecast: [] } : {};
    return { ok: true, json: async () => data };
  };
  vm.runInNewContext(source, {
    document, fetch, Intl, Date,
    setInterval: (callback, delay) => intervals.push({ callback, delay }),
    setTimeout: (callback, delay) => timeouts.push({ callback, delay }),
  });
  return {
    document, get, toggle, next, listeners, intervals, timeouts, calls,
    setState: (value) => { state = value; },
    setStateRequest: (value) => { stateRequest = value; },
    setCommandError: (value) => { commandError = value; },
  };
}

test("music tracks external changes and refreshes after commands without resetting browse", async () => {
  const ui = harness();
  await flush();
  assert.equal(ui.get("#track-title").textContent, "First track");
  assert.equal(ui.intervals[0].delay, 5000);
  const browseCount = ui.calls.filter(({ path }) => path.includes("/browse")).length;

  ui.setState({ title: "Changed elsewhere", status: "pause" });
  ui.intervals[0].callback();
  await flush();
  assert.equal(ui.get("#track-title").textContent, "Changed elsewhere");
  assert.equal(ui.toggle["aria-label"], "Start playback");
  assert.equal(ui.calls.filter(({ path }) => path.includes("/browse")).length, browseCount);

  ui.setState({ title: "Next track", status: "play" });
  await ui.next.listeners.click();
  assert.equal(ui.get("#track-title").textContent, "Next track");
  assert.equal(ui.toggle["aria-label"], "Pause playback");
  assert.equal(ui.calls.filter(({ path }) => path.includes("/browse")).length, browseCount);
  assert.equal(ui.timeouts[0].delay, 1500);
  ui.setState({ title: "Delayed update", status: "play" });
  ui.timeouts[0].callback();
  await flush();
  assert.equal(ui.get("#track-title").textContent, "Delayed update");

  const count = ui.calls.length;
  ui.document.hidden = true;
  ui.intervals[0].callback();
  assert.equal(ui.calls.length, count);
  ui.document.hidden = false;
  ui.setState({ title: "Resumed", status: "pause" });
  ui.listeners.visibilitychange();
  await flush();
  assert.equal(ui.get("#track-title").textContent, "Resumed");
});

test("old reads cannot overwrite post-command state and failed commands refresh without retrying", async () => {
  const ui = harness();
  await flush();
  let resolveOld;
  ui.setStateRequest(() => new Promise((resolve) => { resolveOld = resolve; }));
  ui.intervals[0].callback();
  await flush();
  ui.setStateRequest(null);
  ui.setState({ title: "New track", status: "play" });
  await ui.next.listeners.click();
  resolveOld({ ok: true, json: async () => ({ title: "Stale track", status: "pause" }) });
  await flush();
  assert.equal(ui.get("#track-title").textContent, "New track");

  ui.setCommandError(true);
  ui.setState({ title: "Actually changed", status: "pause" });
  const before = ui.calls.filter(({ path }) => path.endsWith("/command")).length;
  await ui.next.listeners.click();
  assert.equal(ui.calls.filter(({ path }) => path.endsWith("/command")).length, before + 1);
  assert.equal(ui.get("#track-title").textContent, "Actually changed");
  assert.match(ui.get("#app-error").textContent, /may have changed/);
});

test("playing a browsed item refreshes state without replacing the browse listing", async () => {
  const ui = harness();
  await flush();
  const browse = ui.get("#music-browse");
  const row = browse.children[0];
  const play = row.children[0];
  ui.setState({ title: "Selected song", status: "play" });
  await play.listeners.click();
  const request = ui.calls.find(({ path }) => path.endsWith("/play"));
  assert.deepEqual(JSON.parse(request.options.body), {
    location: "", uri: "spotify:track:sample", service: "spop", type: "song",
  });
  assert.equal(ui.get("#track-title").textContent, "Selected song");
  assert.equal(browse.children[0], row);
});

test("playback progress uses real Volumio timing and hides unavailable or invalid data", async () => {
  const ui = harness();
  await flush();
  assert.equal(ui.get("#track-progress").hidden, true);
  ui.setState({ title: "Track", status: "play", seek: 102000, duration: 250 });
  ui.intervals[0].callback();
  await flush();
  assert.equal(ui.get("#track-progress").hidden, false);
  assert.equal(ui.get("#progress-fill").style.width, "41%");
  assert.equal(ui.get("#track-elapsed").textContent, "1:42");
  assert.equal(ui.get("#track-duration").textContent, "4:10");
  assert.equal(ui.get("#progress-track")["aria-valuetext"], "1:42 of 4:10");
  ui.setState({ title: "Live stream", status: "play", seek: 1000, duration: 0 });
  ui.intervals[0].callback();
  await flush();
  assert.equal(ui.get("#track-progress").hidden, true);
});

test("player state continues to work during a template and script rollout", async () => {
  const ui = harness({ oldTemplate: true });
  await flush();
  assert.equal(ui.get("#track-title").textContent, "First track");
  assert.equal(ui.toggle["aria-label"], "Pause playback");
  ui.setState({ title: "Next track", status: "pause", seek: 1000, duration: 200 });
  ui.intervals[0].callback();
  await flush();
  assert.equal(ui.get("#track-title").textContent, "Next track");
  assert.equal(ui.toggle["aria-label"], "Start playback");
});
