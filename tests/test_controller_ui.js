const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync("static/controller.js", "utf8");
const flush = () => new Promise((resolve) => setImmediate(resolve));

function harness({ oldTemplate = false, blocks = [], forecast = [], station = {}, now, feedRequests = {} } = {}) {
  class Element {
    constructor() {
      this.dataset = {};
      this.listeners = {};
      this.children = [];
      const classes = new Set();
      this.classList = {
        add: (...names) => names.forEach((name) => classes.add(name)),
        remove: (...names) => names.forEach((name) => classes.delete(name)),
        toggle: (name, force) => force ? classes.add(name) : classes.delete(name),
        contains: (name) => classes.has(name),
      };
      this.style = {};
      this.textContent = "";
      this.disabled = false;
    }
    addEventListener(name, callback) { this.listeners[name] = callback; }
    setAttribute(name, value) { this[name] = value; }
    replaceChildren(...children) { this.children = children; }
    append(...children) { this.children.push(...children); }
    querySelectorAll() { return []; }
    focus() { this.focused = true; }
    setPointerCapture(id) { this.pointer = id; }
    hasPointerCapture(id) { return this.pointer === id; }
    releasePointerCapture() { this.pointer = null; }
    getBoundingClientRect() { return this.rect || { top: 0, height: 40 }; }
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
  let currentTime = now;
  class ClockDate extends Date {
    constructor(...args) { super(...(args.length ? args : [currentTime])); }
  }
  const document = {
    body,
    hidden: false,
    querySelector: (selector) => oldTemplate && selector === "#track-progress" ? null : get(selector),
    querySelectorAll: (selector) => selector === "[data-command]" ? [toggle, next] : [],
    createElement: () => new Element(),
    addEventListener: (name, callback) => {
      const previous = listeners[name];
      listeners[name] = (...args) => { previous?.(...args); callback(...args); };
    },
  };
  const fetch = async (path, options) => {
    calls.push({ path, options });
    const feed = Object.entries(feedRequests).find(([suffix]) => path.endsWith(suffix));
    if (feed) return feed[1](options);
    if (path.endsWith("/state") && stateRequest) return stateRequest();
    if (path.endsWith("/command") && commandError) throw new Error("Network error");
    const data = path.endsWith("/state") ? { ...state } :
      path.includes("/browse") ? { navigation: { lists: [{ items: [
        { title: "Song", uri: "spotify:track:sample", service: "spop", type: "song" },
      ] }] } } :
      path.endsWith("/layout") ? (options.method === "PUT" ? JSON.parse(options.body) :
        { version: 1, blocks: structuredClone(blocks) }) :
      path.endsWith("/weather") ? { station, forecast } : {};
    return { ok: true, json: async () => data };
  };
  vm.runInNewContext(source, {
    document, fetch, Intl, AbortController, Date: now === undefined ? Date : ClockDate,
    window: { innerHeight: 600, scrollBy() {}, requestAnimationFrame: () => 1, cancelAnimationFrame() {} },
    setInterval: (callback, delay) => intervals.push({ callback, delay }),
    setTimeout: (callback, delay) => {
      const timer = { callback, delay, cancelled: false };
      timeouts.push(timer);
      return timer;
    },
    clearTimeout: (timer) => { timer.cancelled = true; },
  });
  return {
    document, get, toggle, next, listeners, intervals, timeouts, calls,
    setState: (value) => { state = value; },
    setStateRequest: (value) => { stateRequest = value; },
    setCommandError: (value) => { commandError = value; },
    setTime: (value) => { currentTime = value; },
  };
}

test("weather and news retry independently and retain visibly stale data", async () => {
  let weatherResolve;
  let weatherResponse = () => new Promise((resolve) => { weatherResolve = resolve; });
  let newsResponse = () => Promise.resolve({ ok: true, json: async () => ({
    items: [{ title: "Headline", link: "https://www.volkskrant.nl/test" }],
  }) });
  const ui = harness({ feedRequests: {
    "/weather": () => weatherResponse(),
    "/news": () => newsResponse(),
  } });
  await flush();
  assert.equal(ui.get("#news-list").children[0].children[1].textContent, "Headline");
  assert.equal(ui.get("#temperature").textContent, "");
  weatherResolve({ ok: true, json: async () => ({ station: { temperature: 12 }, forecast: [] }) });
  await flush();
  assert.equal(ui.get("#temperature").textContent, "12°");
  const timers = ui.timeouts.filter((timer) => timer.delay === 300000 && !timer.cancelled);
  assert.equal(timers.length, 2);

  weatherResponse = () => Promise.reject(new Error("offline"));
  await timers[1].callback();
  assert.equal(ui.get("#temperature").textContent, "12°");
  assert.match(ui.get("#weather-status").textContent, /showing last reading/i);
  weatherResponse = () => Promise.resolve({ ok: true, json: async () => ({
    station: { temperature: 14 }, forecast: [],
  }) });
  await ui.timeouts.find((timer) => timer.delay === 30000 && !timer.cancelled).callback();
  assert.equal(ui.get("#temperature").textContent, "14°");
  assert.equal(ui.get("#weather-status").textContent, "");

  newsResponse = () => Promise.reject(new Error("offline"));
  await timers[0].callback();
  assert.equal(ui.get("#news-list").children[0].children[1].textContent, "Headline");
  assert.match(ui.get("#news-status").textContent, /showing last headlines/i);
  newsResponse = () => Promise.resolve({ ok: true, json: async () => ({
    items: [{ title: "Updated", link: "https://www.volkskrant.nl/updated" }],
  }) });
  await ui.timeouts.filter((timer) => timer.delay === 30000 && !timer.cancelled).at(-1).callback();
  assert.equal(ui.get("#news-list").children[0].children[1].textContent, "Updated");
  assert.equal(ui.get("#news-status").textContent, "");
});

test("a hung weather request times out without overlapping and retries when visible", async () => {
  const ui = harness({ feedRequests: {
    "/weather": ({ signal }) => new Promise((_resolve, reject) => {
      signal.addEventListener("abort", () => reject(new Error("aborted")));
    }),
  } });
  await flush();
  ui.listeners.visibilitychange();
  assert.equal(ui.calls.filter(({ path }) => path.endsWith("/weather")).length, 1);
  const timeout = ui.timeouts.find((timer) => timer.delay === 30000 && !timer.cancelled);
  timeout.callback();
  await flush();
  assert.match(ui.get("#weather-status").textContent, /unavailable/i);
  const retry = ui.timeouts.find((timer) => timer.delay === 30000 && !timer.cancelled);
  ui.document.hidden = true;
  await retry.callback();
  assert.equal(ui.calls.filter(({ path }) => path.endsWith("/weather")).length, 1);
  ui.document.hidden = false;
  ui.listeners.visibilitychange();
  assert.equal(ui.calls.filter(({ path }) => path.endsWith("/weather")).length, 2);
});

test("header clock follows local time and updates the date across midnight", () => {
  const before = new Date(2026, 11, 31, 23, 59, 59);
  const after = new Date(2027, 0, 1, 0, 0, 1);
  const ui = harness({ now: before.getTime() });
  assert.equal(ui.get("#clock-time").textContent, "23:59");
  assert.equal(ui.get("#clock-time").datetime, before.toISOString());
  const previousDate = ui.get("#today-label").textContent;
  ui.setTime(after.getTime());
  ui.intervals.find(({ delay }) => delay === 1000).callback();
  assert.equal(ui.get("#clock-time").textContent, "00:00");
  assert.equal(ui.get("#clock-time").datetime, after.toISOString());
  assert.notEqual(ui.get("#today-label").textContent, previousDate);
  assert.equal(ui.get("#today-label").textContent,
    new Intl.DateTimeFormat(undefined, { weekday: "long", month: "long", day: "numeric" }).format(after));
});

test("current conditions pictogram follows the station description", async () => {
  for (const [weatherdescription, symbol] of [
    ["Zwaar bewolkt", "☁"],
    ["Mix van opklaringen en middelbare of lage bewolking", "🌤"],
    ["Half bewolkt", "🌤"],
  ]) {
    const ui = harness({ station: { weatherdescription } });
    await flush();
    assert.equal(ui.get("#weather-symbol").textContent, symbol);
    assert.equal(ui.get("#weather-symbol")["aria-label"], weatherdescription);
  }
});

test("forecast uses provider descriptions for distinct accessible pictograms and unknown conditions", async () => {
  const ui = harness({ forecast: [
    { day: "2026-12-29T00:00:00", weatherdescription: "Zonnig", mintemperature: "1", maxtemperature: "5" },
    { weatherdescription: "Zwaar bewolkt en regen" },
    { weatherdescription: "Bewolkt met sneeuw" },
    { weatherdescription: "Zwaar bewolkt" },
    { weatherdescription: "Geen regen" },
  ] });
  await flush();
  const icons = ui.get("#forecast").children.map((day) => day.children[1]);
  assert.deepEqual(icons.map((icon) => icon.textContent), ["☀", "🌧", "🌨", "☁", "?"]);
  assert.equal(icons[1]["aria-label"], "Zwaar bewolkt en regen");
  assert.equal(icons[4]["aria-label"], "Conditions unknown: Geen regen");
  const missing = harness({ forecast: [{}] });
  await flush();
  assert.equal(missing.get("#forecast").children[0].children[1]["aria-label"], "Conditions unknown");
});

test("layout supports pointer drop, cancel, keyboard reorder and persists the draft", async () => {
  const blocks = ["weather", "calendar", "homey"].map((type) => ({ id: `${type}-id`, type, size: "medium" }));
  const ui = harness({ blocks });
  await flush();
  const editor = ui.get("#layout-editor");
  const open = ui.get("#edit-toggle");
  open.listeners.click({ currentTarget: open });
  const rows = () => editor.children;
  const arrangeRects = () => rows().forEach((row, i) => { row.rect = { top: i * 100, height: 80 }; });
  const pointer = (id, y) => ({ pointerId: id, pointerType: "touch", clientY: y, preventDefault() {} });
  arrangeRects();
  let handle = rows()[0].children[0];
  handle.listeners.pointerdown(pointer(1, 10));
  handle.listeners.pointermove(pointer(1, 290));
  assert.ok(rows()[2].classList.contains("drop-after"));
  handle.listeners.pointercancel(pointer(1, 290));
  assert.deepEqual(rows().map((row) => row.children[1].textContent), ["Weather", "Calendar", "Homey"]);
  arrangeRects();
  handle = rows()[0].children[0];
  handle.listeners.pointerdown(pointer(2, 10));
  handle.listeners.pointermove(pointer(2, 290));
  handle.listeners.pointerup(pointer(2, 290));
  assert.deepEqual(rows().map((row) => row.children[1].textContent), ["Calendar", "Homey", "Weather"]);
  handle = rows()[2].children[0];
  handle.listeners.keydown({ key: "ArrowUp", preventDefault() {} });
  assert.deepEqual(rows().map((row) => row.children[1].textContent), ["Calendar", "Weather", "Homey"]);
  assert.ok(rows()[1].children[0].focused);
  open.listeners.click({ currentTarget: open });
  open.listeners.click({ currentTarget: open });
  assert.deepEqual(rows().map((row) => row.children[1].textContent), ["Calendar", "Weather", "Homey"]);
  await ui.get("#save-layout").listeners.click();
  const save = ui.calls.find((call) => call.path.endsWith("/layout") && call.options.method === "PUT");
  assert.deepEqual(JSON.parse(save.options.body).blocks.map((block) => block.id), ["calendar-id", "weather-id", "homey-id"]);
  assert.equal(JSON.parse(save.options.body).blocks[1].size, "medium");
});

test("news spans two rows only when half blocks sit before and after it", async () => {
  const blocks = ["weather", "news", "waste"].map((type) => ({ id: type, type, size: "medium" }));
  const ui = harness({ blocks });
  const cards = blocks.map(({ type }) => Object.assign(ui.document.createElement(), { dataset: { widget: type } }));
  ui.get("#layout").querySelectorAll = () => cards;
  await flush();
  const spans = () => cards[1].classList.contains("spans-rows");
  assert.ok(spans());
  const open = ui.get("#edit-toggle");
  open.listeners.click({ currentTarget: open });
  ui.get("#layout-editor").children[2].children[2].listeners.click();
  assert.equal(spans(), false);
});

test("a block can switch between half and full width", async () => {
  const ui = harness({ blocks: [{ id: "weather", type: "weather", size: "medium" }] });
  await flush();
  const open = ui.get("#edit-toggle");
  open.listeners.click({ currentTarget: open });
  const width = () => ui.get("#layout-editor").children[0].children[2];
  assert.equal(width().textContent, "Half width");
  width().listeners.click();
  assert.equal(width().textContent, "Full width");
  await ui.get("#save-layout").listeners.click();
  const save = ui.calls.find((call) => call.path.endsWith("/layout") && call.options.method === "PUT");
  assert.equal(JSON.parse(save.options.body).blocks[0].size, "large");
});

test("energy prices can be added as a full-width block", async () => {
  const ui = harness();
  await flush();
  const open = ui.get("#edit-toggle");
  open.listeners.click({ currentTarget: open });
  ui.get("#add-block").value = "energy";
  ui.get("#add-block-button").listeners.click();
  assert.equal(ui.get("#layout-editor").children[0].children[1].textContent, "Energy prices");
  assert.equal(ui.get("#layout-editor").children[0].children[2].textContent, "Full width");
  await ui.get("#save-layout").listeners.click();
  const save = ui.calls.find((call) => call.path.endsWith("/layout") && call.options.method === "PUT");
  assert.equal(JSON.parse(save.options.body).blocks[0].type, "energy");
});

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
  const delayedRefresh = ui.timeouts.find(({ delay }) => delay === 1500);
  assert.ok(delayedRefresh);
  ui.setState({ title: "Delayed update", status: "play" });
  delayedRefresh.callback();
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
