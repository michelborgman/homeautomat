const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync("static/energy.js", "utf8");
const flush = () => new Promise((resolve) => setImmediate(resolve));

function harness(initial, hidden = false) {
  class Element {
    constructor(tag) {
      this.tag = tag;
      this.attributes = {};
      this.children = [];
      this.textContent = "";
      this.className = "";
    }
    setAttribute(name, value) { this.attributes[name] = value; }
    append(...children) { this.children.push(...children); }
    replaceChildren(...children) { this.children = children; }
  }
  const elements = new Map();
  const get = (selector) => {
    if (!elements.has(selector)) elements.set(selector, new Element(selector));
    return elements.get(selector);
  };
  const card = get('[data-widget="energy"]');
  card.classList = { contains: () => hidden };
  let response = initial;
  let observer;
  let calls = 0;
  const intervals = [];
  const document = {
    hidden: false, querySelector: get,
    createElement: (tag) => new Element(tag),
    createElementNS: (_ns, tag) => new Element(tag),
    addEventListener() {},
  };
  class MutationObserver {
    constructor(callback) { observer = callback; }
    observe() {}
  }
  vm.runInNewContext(source, {
    document, MutationObserver, Intl, Date, Number, Object, Math,
    fetch: async () => { calls++; return response; },
    setInterval: (callback, delay) => intervals.push({ callback, delay }),
  });
  return {
    get, intervals, calls: () => calls,
    show: () => { hidden = false; observer(); },
    setResponse: (value) => { response = value; },
  };
}

function hours() {
  const start = Date.parse("2026-10-25T00:00:00Z");
  return Array.from({ length: 24 }, (_, index) => ({
    start: new Date(start + index * 3600000).toISOString(),
    electricity: index - 5, gas: 160,
  }));
}

test("plots two scales, negative prices, cutoff ties and repeated DST hours", async () => {
  const ui = harness({ ok: true, json: async () => ({ hours: hours(), errors: {} }) });
  await flush();
  const nodes = ui.get("#energy-chart").children;
  const description = nodes.find((node) => node.attributes.id === "energy-chart-desc");
  assert.match(description.textContent, /first bar of each hour; gas uses the right axis and the second bar/);
  assert.match(description.textContent, /Lighter bars indicate the four lowest published prices/);
  const bars = nodes.filter((node) => node.tag === "rect");
  assert.equal(bars.length, 48);
  assert.equal(bars.filter((bar) => bar.attributes.class === "energy-bar electricity cheapest").length, 4);
  assert.equal(bars.filter((bar) => bar.attributes.class === "energy-bar gas cheapest").length, 24);
  const zero = nodes.find((node) => node.attributes.class === "energy-chart-grid energy-chart-zero");
  assert.ok(Number(bars[0].attributes.y) >= Number(zero.attributes.y1));
  assert.ok(Number(bars[12].attributes.y) < Number(zero.attributes.y1));
  const rows = ui.get("#energy-table-body").children;
  assert.equal(rows.length, 24);
  assert.notEqual(rows[0].children[0].textContent, rows[1].children[0].textContent);
  assert.match(rows[0].children[1].textContent, /-5 · cheapest/);
  assert.match(rows[0].children[2].textContent, /160 · cheapest/);
});

test("hidden blocks wait until shown; partial and total failures are explicit", async () => {
  const partial = hours().map((hour, index) => ({
    ...hour, electricity: index === 23 ? null : hour.electricity, gas: null,
  }));
  const ui = harness({ ok: true, json: async () => ({
    hours: partial, errors: { gas: "Price data is unavailable." },
  }) }, true);
  await flush();
  assert.equal(ui.calls(), 0);
  ui.show();
  await flush();
  assert.equal(ui.calls(), 1);
  assert.match(ui.get("#energy-status").textContent, /Electricity: 1 hour not yet published/);
  assert.match(ui.get("#energy-status").textContent, /Gas prices are unavailable/);
  assert.equal(ui.get("#energy-table-body").children[23].children[1].textContent, "Unavailable");
  assert.equal(ui.get("#energy-chart").children.filter((node) => node.tag === "rect").length, 23);
  ui.setResponse({ ok: false });
  await ui.intervals.find(({ delay }) => delay === 300000).callback();
  assert.match(ui.get("#energy-status").textContent, /unavailable/i);
  assert.equal(ui.get("#energy-chart").children.length, 0);
  assert.equal(ui.get("#energy-table-body").children.length, 0);
});
