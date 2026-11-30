"use strict";

// Render the shipped card with synthetic HA states; no browser or network needed.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const SOURCE = fs.readFileSync(
  path.join(__dirname, "..", "custom_components", "pseg", "frontend", "pseg-energy-card.js"),
  "utf8"
);
const LEGACY_KEY = "pseg_last_valid_entity";

// A frozen clock for byte-exact rendering; the card only asks for "now".
function frozenDate(nowMs) {
  return class FrozenDate extends Date {
    constructor(...args) {
      if (args.length === 0) {
        super(nowMs);
      } else {
        super(...args);
      }
    }

    static now() {
      return nowMs;
    }
  };
}

function environment({ denyStorage = false, now = null } = {}) {
  const stored = new Map([[LEGACY_KEY, JSON.stringify(reading("11112222"))]]);
  let Card;
  class Element {
    attachShadow() {
      this.shadowRoot = { innerHTML: "", getElementById: () => null };
    }
  }
  vm.runInNewContext(SOURCE, {
    ...(now === null ? {} : { Date: frozenDate(now) }),
    HTMLElement: Element,
    customElements: { get: () => null, define: (_name, type) => { Card = type; } },
    window: { customCards: [] },
    localStorage: {
      removeItem(key) {
        if (denyStorage) throw new Error("Storage denied");
        stored.delete(key);
      },
      getItem() { assert.fail("The card must not read persistent account data"); },
      setItem() { assert.fail("The card must not persist account data"); },
    },
    console: { error: (...args) => assert.fail(`Unexpected render error: ${args}`) },
  });
  return { Card, stored };
}

function reading(meter, { state = "10", cost = 2.5 } = {}) {
  const date = new Date(Date.now() - 86400000).toISOString().slice(0, 10);
  return {
    state,
    attributes: {
      meter: `Meter #${meter}`,
      latest_date: date,
      latest_cost: cost,
      history_14d: [{ date, kwh: 10 }],
    },
  };
}

function card(Card, entity, states) {
  const instance = new Card();
  instance.setConfig({ entity });
  instance.hass = { states };
  return instance;
}

test("an unavailable account never displays another card's readings or the legacy cache", () => {
  const { Card, stored } = environment();
  const a = card(Card, "sensor.a", { "sensor.a": reading("11112222") });
  assert.match(a.shadowRoot.innerHTML, /Meter \.\.\.2222/);
  const b = card(Card, "sensor.b", { "sensor.b": { state: "unavailable", attributes: {} } });
  assert.match(b.shadowRoot.innerHTML, /Waiting for initial data sync/);
  assert.doesNotMatch(b.shadowRoot.innerHTML, /2222/);
  assert.equal(stored.has(LEGACY_KEY), false);
});

test("a missing configured entity never falls back to another account's default entity", () => {
  const { Card } = environment();
  const b = card(Card, "sensor.b", {
    "sensor.pseg_electricity_consumption": reading("11112222"),
    "sensor.pseg_electricity_yesterday": reading("33334444"),
  });
  assert.match(b.shadowRoot.innerHTML, /Waiting for initial data sync/);
  assert.doesNotMatch(b.shadowRoot.innerHTML, /2222|4444/);
});

test("reconfiguring a card cannot retain the previous entity's readings", () => {
  const { Card } = environment();
  const instance = card(Card, "sensor.a", { "sensor.a": reading("11112222") });
  instance.setConfig({ entity: "sensor.b" });
  assert.match(instance.shadowRoot.innerHTML, /Waiting for initial data sync/);
  assert.doesNotMatch(instance.shadowRoot.innerHTML, /2222/);
});

test("removing an entity on a new HA state clears its old display", () => {
  const { Card } = environment();
  const instance = card(Card, "sensor.a", { "sensor.a": reading("11112222") });
  instance.hass = { states: {} };
  assert.match(instance.shadowRoot.innerHTML, /Waiting for initial data sync/);
  assert.doesNotMatch(instance.shadowRoot.innerHTML, /2222/);
});

test("HA's restored readings remain visible with an authentication warning", () => {
  const { Card } = environment();
  const instance = card(Card, "sensor.a", {
    "sensor.a": reading("11112222", { state: "unavailable" }),
  });
  assert.match(instance.shadowRoot.innerHTML, /Meter \.\.\.2222/);
  assert.match(instance.shadowRoot.innerHTML, /Re-authentication required/);
});

test("a zero estimated rate remains zero in the card", () => {
  const { Card } = environment();
  const instance = card(Card, "sensor.a", {
    "sensor.a": reading("11112222", { cost: 0 }),
    "input_boolean.pseg_display_dollars": { state: "on" },
  });
  assert.doesNotMatch(instance.shadowRoot.innerHTML, /class="stat-val">(?:0\.25|2\.47)</);
  assert.match(instance.shadowRoot.innerHTML, /class="stat-val">0\.00</);
});

test("denied browser storage does not prevent rendering", () => {
  const { Card } = environment({ denyStorage: true });
  const instance = card(Card, "sensor.a", { "sensor.a": reading("11112222") });
  assert.match(instance.shadowRoot.innerHTML, /Meter \.\.\.2222/);
});

function twoAccounts() {
  const states = {
    "sensor.pseg_electricity_consumption": reading("11112222"),
    "sensor.pseg_connection_status": { state: "auth_required", attributes: {} },
    "sensor.pseg_electricity_consumption_2": reading("33334444"),
    "sensor.pseg_connection_status_2": { state: "connected", attributes: {} },
  };
  const entities = {};
  for (const [id, device] of [
    ["sensor.pseg_electricity_consumption", "dev1"],
    ["sensor.pseg_connection_status", "dev1"],
    ["sensor.pseg_electricity_consumption_2", "dev2"],
    ["sensor.pseg_connection_status_2", "dev2"],
  ]) {
    entities[id] = { entity_id: id, device_id: device };
  }
  return { states, entities };
}

function cardWithRegistry(Card, config, hass) {
  const instance = new Card();
  instance.setConfig(config);
  instance.hass = hass;
  return instance;
}

test("a second account's card uses its own connection status, not the first account's", () => {
  const { Card } = environment();
  const hass = twoAccounts();
  const second = cardWithRegistry(Card, { entity: "sensor.pseg_electricity_consumption_2" }, hass);
  assert.match(second.shadowRoot.innerHTML, /Meter \.\.\.4444/);
  assert.doesNotMatch(second.shadowRoot.innerHTML, /Re-authentication required/);
  const first = cardWithRegistry(Card, { entity: "sensor.pseg_electricity_consumption" }, hass);
  assert.match(first.shadowRoot.innerHTML, /Re-authentication required/);
});

test("a card whose account has no status sensor never borrows another account's", () => {
  const { Card } = environment();
  const hass = twoAccounts();
  delete hass.states["sensor.pseg_connection_status_2"];
  delete hass.entities["sensor.pseg_connection_status_2"];
  const second = cardWithRegistry(Card, { entity: "sensor.pseg_electricity_consumption_2" }, hass);
  assert.doesNotMatch(second.shadowRoot.innerHTML, /Re-authentication required/);
});

test("a registry that arrives after the first render re-resolves the account's status", () => {
  const { Card } = environment();
  const { states, entities } = twoAccounts();
  const second = cardWithRegistry(Card, { entity: "sensor.pseg_electricity_consumption_2" }, { states });
  assert.match(second.shadowRoot.innerHTML, /Re-authentication required/);
  second.hass = { states, entities };
  assert.doesNotMatch(second.shadowRoot.innerHTML, /Re-authentication required/);
});

test("without the entity registry the card keeps the fixed status sensor", () => {
  const { Card } = environment();
  const { states } = twoAccounts();
  const instance = card(Card, "sensor.pseg_electricity_consumption", states);
  assert.match(instance.shadowRoot.innerHTML, /Re-authentication required/);
});

test("an explicit connection_status_entity still wins over the account lookup", () => {
  const { Card } = environment();
  const hass = twoAccounts();
  const second = cardWithRegistry(Card, {
    entity: "sensor.pseg_electricity_consumption_2",
    connection_status_entity: "sensor.pseg_connection_status",
  }, hass);
  assert.match(second.shadowRoot.innerHTML, /Re-authentication required/);
});

test("the next update time comes from the card's own account", () => {
  const { Card } = environment();
  const hass = twoAccounts();
  hass.states["sensor.pseg_next_update"] = { state: "2026-01-01T09:00:00Z", attributes: {} };
  hass.states["sensor.pseg_next_update_2"] = { state: "2026-01-01T17:00:00Z", attributes: {} };
  hass.entities["sensor.pseg_next_update"] = { entity_id: "sensor.pseg_next_update", device_id: "dev1" };
  hass.entities["sensor.pseg_next_update_2"] = { entity_id: "sensor.pseg_next_update_2", device_id: "dev2" };
  const config = (entity) => ({ entity, show_next_update: true });
  const first = cardWithRegistry(Card, config("sensor.pseg_electricity_consumption"), hass);
  const second = cardWithRegistry(Card, config("sensor.pseg_electricity_consumption_2"), hass);
  assert.match(first.shadowRoot.innerHTML, /↻/);
  assert.match(second.shadowRoot.innerHTML, /↻/);
  assert.notEqual(
    first.shadowRoot.innerHTML.match(/↻ [^<"]*/)[0],
    second.shadowRoot.innerHTML.match(/↻ [^<"]*/)[0],
  );
});

// --- Solar export views (plan B4) -------------------------------------------------

const FIXTURE = JSON.parse(
  fs.readFileSync(path.join(__dirname, "fixtures", "solar_card_history.json"), "utf8")
);
const GOLDEN_PATH = path.join(__dirname, "fixtures", "energy_card_nonsolar_golden.json");
const NOW = Date.parse("2026-10-21T15:00:00Z");

function daysAgo(n) {
  return new Date(NOW - n * 86400000).toISOString().slice(0, 10);
}

function fixtureState(name) {
  const account = FIXTURE.accounts[name];
  const history = account.history_14d.map(({ days_ago, ...fields }) => ({
    date: daysAgo(days_ago),
    ...fields,
  }));
  const latest = history[history.length - 1];
  return {
    state: String(latest.kwh),
    attributes: {
      meter: account.meter,
      latest_date: latest.date,
      latest_kwh: latest.kwh,
      latest_cost: account.latest_cost,
      history_14d: history,
    },
  };
}

function render(config, states, { entities } = {}) {
  const { Card } = environment({ now: NOW });
  const instance = new Card();
  instance.setConfig(config);
  instance.hass = entities ? { states, entities } : { states };
  return instance.shadowRoot.innerHTML;
}

const DOLLARS = { "input_boolean.pseg_display_dollars": { state: "on" } };
const SEVEN_DAYS = { "input_boolean.pseg_chart_14d": { state: "off" } };

// Non-solar inputs whose rendering must stay byte-identical to the card before
// solar views existed. Regenerate the golden only for an intended non-solar change:
// PSEG_CARD_WRITE_GOLDEN=1 node --test tests/test_energy_card.js
function nonSolarScenarios() {
  const history = [];
  for (let n = 14; n >= 1; n--) {
    if (n === 9) continue;
    const kwh = [3.2, 11.5, 7.25, 0, 18.4, 9.99, 6.1, 12, 4.75, 10.5, 8.8, 15.2, 5.5, 9.4][14 - n];
    history.push({ date: daysAgo(n), kwh, cost: Math.round(kwh * 25) / 100 });
  }
  const attributes = {
    meter: "Meter #55556666",
    latest_date: daysAgo(1),
    latest_kwh: 9.4,
    latest_cost: 2.35,
    history_14d: history,
  };
  const entity = { state: "9.4", attributes };
  return {
    kwh_14d: [{ entity: "sensor.a" }, { "sensor.a": entity }],
    dollars_7d: [{ entity: "sensor.a" }, { "sensor.a": entity, ...DOLLARS, ...SEVEN_DAYS }],
    override_projection: [
      { entity: "sensor.a", cost_per_kwh: 0.31, last_cycle_kwh: 300, cycle_days: 30 },
      { "sensor.a": entity, ...DOLLARS },
    ],
    auth_required: [{ entity: "sensor.a" }, { "sensor.a": { state: "unavailable", attributes } }],
    plain_fixture_net_config: [
      { entity: "sensor.b", solar_view: "net" },
      { "sensor.b": fixtureState("plain"), ...DOLLARS },
    ],
    plain_fixture_split_config: [
      { entity: "sensor.b", solar_view: "split" },
      { "sensor.b": fixtureState("plain") },
    ],
  };
}

test("histories without an export observation render exactly as before", () => {
  const digests = {};
  for (const [name, [config, states]] of Object.entries(nonSolarScenarios())) {
    const html = render(config, states);
    assert.doesNotMatch(html, /solar|Export|bar-up|bar-down|net-/, name);
    digests[name] = crypto.createHash("sha256").update(html).digest("hex");
  }
  if (process.env.PSEG_CARD_WRITE_GOLDEN === "1") {
    fs.writeFileSync(GOLDEN_PATH, `${JSON.stringify(digests, null, 2)}\n`);
  }
  assert.deepEqual(digests, JSON.parse(fs.readFileSync(GOLDEN_PATH, "utf8")));
});

function column(html, date) {
  const start = html.indexOf(`title="${date}:`);
  assert.notEqual(start, -1, `no column for ${date}`);
  const open = html.lastIndexOf("<div class=\"bar-col", start);
  const end = html.indexOf("<span class=\"bar-date\">", start);
  return html.slice(open, end);
}

function title(col) {
  return col.match(/title="([^"]*)"/)[1];
}

function height(col, cls) {
  const match = col.match(new RegExp(`class="${cls}"[^>]*style="height: ([0-9.]+)%`));
  return match ? Number(match[1]) : null;
}

function stats(html) {
  return [...html.matchAll(/class="stat-label">([^<]*)<\/span>\s*<div class="stat-val-row">\s*<span class="stat-val">([^<]*)</g)]
    .map(([, label, value]) => [label, value]);
}

const SOLAR = { "sensor.a": fixtureState("solar") };

test("split view draws import above and export below one zero line on one scale", () => {
  const html = render({ entity: "sensor.a" }, SOLAR);
  assert.match(html, /class="chart-row solar-chart"/);
  assert.match(html, /▲ Import ▼ Export · kWh/);
  // Scale is the largest leg in the window (12 kWh): 12 -> 50%, 2 -> 8.33%, 9 -> 37.5%.
  const big = column(html, daysAgo(5));
  assert.equal(height(big, "bar-up"), 50);
  assert.ok(Math.abs(height(big, "bar-down") - 8.333333333333332) < 1e-9);
  const dominant = column(html, daysAgo(4));
  assert.equal(height(dominant, "bar-down"), 37.5);
  assert.equal(
    title(dominant),
    `${daysAgo(4)}: In 5.00 kWh • Out 9.00 kWh • Net -4.00 kWh`
  );
  assert.deepEqual(stats(html).map(([label]) => label), [
    "Usage (kWh)", "Export (kWh)", "Avg (14d)", "Proj (Cycle)", "Rate",
  ]);
  assert.doesNotMatch(html, /NaN|Infinity|undefined/);
});

test("an observed zero export differs from an unavailable one", () => {
  const html = render({ entity: "sensor.a" }, SOLAR);
  const zero = column(html, daysAgo(3));
  assert.match(zero, /class="bar-down export-zero"/);
  assert.match(zero, /solar-val-down">0</);
  assert.match(title(zero), /Out 0\.00 kWh • Net 8\.00 kWh$/);
  const unavailable = column(html, daysAgo(1));
  assert.match(unavailable, /class="bar-down export-unavailable"/);
  assert.match(unavailable, /solar-val-down">-</);
  assert.equal(title(unavailable), `${daysAgo(1)}: In 10.00 kWh • Out unavailable • Net unknown`);
  // The latest day's export is unavailable, never shown as zero.
  assert.deepEqual(stats(html)[1], ["Export (kWh)", "-"]);
});

test("net view shows signed values and leaves a day unknown when a leg is missing", () => {
  const html = render({ entity: "sensor.a", solar_view: "net" }, SOLAR);
  assert.match(html, /Net = import - export · kWh/);
  // Scale is the largest |net| (10 kWh): -4 -> 20% below the line.
  const dominant = column(html, daysAgo(4));
  assert.match(dominant, /class="bar-down net-neg" style="height: 20%;"/);
  assert.match(dominant, /solar-val-down">-4\.0</);
  assert.equal(title(dominant), `${daysAgo(4)}: Net -4.00 kWh`);
  const positive = column(html, daysAgo(5));
  assert.match(positive, /class="bar-up net-pos" style="height: 50%;/);
  assert.match(positive, /solar-val-up">10</);
  const unknown = column(html, daysAgo(1));
  assert.match(unknown, /class="net-unknown"/);
  assert.equal(title(unknown), `${daysAgo(1)}: Net unknown (export unavailable)`);
  // Averages only days with both legs: (3 + 10 - 4 + 8 + 4.5) / 5.
  assert.deepEqual(stats(html), [["Net (kWh)", "-"], ["Avg net (14d)", "4.30"], ["Rate", "0.25"]]);
  assert.doesNotMatch(html, /Proj \(Cycle\)/);
  assert.doesNotMatch(html, /NaN|Infinity|undefined/);
});

test("split displays a known export leg when import is unavailable, and net stays unknown", () => {
  const entity = fixtureState("solar");
  entity.attributes.history_14d.at(-1).kwh = null;
  entity.attributes.history_14d.at(-1).return_kwh = 3;
  entity.attributes.history_14d.at(-1).return_cost = 0.75;
  const states = { "sensor.a": entity };
  const split = render({ entity: "sensor.a" }, states);
  const splitDay = column(split, daysAgo(1));
  assert.match(splitDay, /bar-up gross-missing/);
  assert.match(splitDay, /class="bar-down"/);
  assert.equal(title(splitDay), `${daysAgo(1)}: In unavailable • Out 3.00 kWh • Net unknown`);
  assert.deepEqual(stats(split).slice(0, 2), [["Usage (kWh)", "-"], ["Export (kWh)", "3.00"]]);

  const net = render({ entity: "sensor.a", solar_view: "net" }, { ...states, ...DOLLARS });
  assert.match(column(net, daysAgo(1)), /class="net-unknown"/);
  assert.match(title(column(net, daysAgo(1))), /Net unknown \(import unavailable\)/);
  assert.deepEqual(stats(net)[0], ["Net (est $)", "-"]);
});

test("net names both legs when import and export are both unavailable", () => {
  const entity = fixtureState("solar");
  entity.attributes.history_14d.at(-1).kwh = null;
  delete entity.attributes.history_14d.at(-1).return_kwh;
  delete entity.attributes.history_14d.at(-1).return_cost;
  const net = render({ entity: "sensor.a", solar_view: "net" }, { "sensor.a": entity });
  assert.match(column(net, daysAgo(1)), /class="net-unknown"/);
  assert.match(title(column(net, daysAgo(1))), /Net unknown \(import and export unavailable\)/);
});

test("dollar mode values export only from its own estimate, at its own rate", () => {
  const html = render({ entity: "sensor.a" }, { ...SOLAR, ...DOLLARS });
  assert.match(html, /▲ Import ▼ Export · estimated \$/);
  // Import at the card's 0.25 rate; export at the day's estimate (0.18/kWh).
  assert.equal(
    title(column(html, daysAgo(5))),
    `${daysAgo(5)}: In $3.00 • Out $0.36 • Net $2.64 (estimated)`
  );
  // Export kWh without an estimate is unknown dollars, never kWh x rate.
  const noEstimate = column(html, daysAgo(6));
  assert.match(noEstimate, /export-unavailable/);
  assert.equal(
    title(noEstimate),
    `${daysAgo(6)}: In $1.50 • Out estimate unavailable • Net unknown (estimated)`
  );
  assert.deepEqual(stats(html)[1], ["Export (est $)", "-"]);
});

test("cost_per_kwh overrides the import estimate but never export compensation", () => {
  const html = render({ entity: "sensor.a", cost_per_kwh: 0.5 }, { ...SOLAR, ...DOLLARS });
  assert.equal(
    title(column(html, daysAgo(5))),
    `${daysAgo(5)}: In $6.00 • Out $0.36 • Net $5.64 (estimated)`
  );
  const net = render({ entity: "sensor.a", cost_per_kwh: 0.5, solar_view: "net" }, { ...SOLAR, ...DOLLARS });
  assert.equal(title(column(net, daysAgo(4))), `${daysAgo(4)}: Net $0.88 (estimated)`);
  assert.equal(
    title(column(net, daysAgo(6))),
    `${daysAgo(6)}: Net unknown (export unavailable) (estimated)`
  );
  // Known dollar days only: 6 - .36, 2.5 - 1.62, 4 - 0, 4.5 - .81 over 4 days.
  assert.deepEqual(stats(net)[1], ["Avg net (14d)", "3.55"]);
});

test("switching units and range re-renders the same solar card", () => {
  const { Card } = environment({ now: NOW });
  const instance = new Card();
  instance.setConfig({ entity: "sensor.a" });
  instance.hass = { states: { ...SOLAR } };
  const count = () => instance.shadowRoot.innerHTML.match(/class="bar-col solar-col/g).length;
  assert.equal(count(), 14);
  assert.match(instance.shadowRoot.innerHTML, /Out 2\.00 kWh/);
  instance.hass = { states: { ...SOLAR, ...DOLLARS, ...SEVEN_DAYS } };
  assert.equal(count(), 7);
  assert.match(instance.shadowRoot.innerHTML, /Out \$0\.36/);
  assert.match(instance.shadowRoot.innerHTML, /Avg \(7d\)/);
  instance.hass = { states: { ...SOLAR } };
  assert.equal(count(), 14);
  assert.doesNotMatch(instance.shadowRoot.innerHTML, /\$0\.36/);
});

test("an export-dominant window scales both legs on the export peak", () => {
  const states = {
    "sensor.a": {
      state: "4",
      attributes: {
        meter: "Meter #1",
        latest_date: daysAgo(1),
        latest_kwh: 4,
        latest_cost: 1,
        history_14d: [
          { date: daysAgo(2), kwh: 12, cost: 3, return_kwh: 20, return_cost: 3.6 },
          { date: daysAgo(1), kwh: 4, cost: 1, return_kwh: 5 },
        ],
      },
    },
  };
  // One scale for both legs: the 20 kWh export peak, not the 12 kWh import peak.
  const html = render({ entity: "sensor.a" }, states);
  const peak = column(html, daysAgo(2));
  assert.equal(height(peak, "bar-down"), 50);
  assert.equal(height(peak, "bar-up"), 30);
  assert.equal(height(column(html, daysAgo(1)), "bar-down"), 12.5);
  // Net -8 and -1 kWh, scaled on the -8 peak.
  const net = render({ entity: "sensor.a", solar_view: "net" }, states);
  assert.match(column(net, daysAgo(2)), /class="bar-down net-neg" style="height: 50%;"/);
  assert.match(column(net, daysAgo(1)), /class="bar-down net-neg" style="height: 6.25%;"/);
  assert.match(column(net, daysAgo(1)), /solar-val-down">-1\.0</);
});

test("zero and missing windows keep finite scaling", () => {
  const blank = {
    state: "0",
    attributes: {
      meter: "Meter #1",
      latest_date: daysAgo(1),
      latest_cost: 0,
      history_14d: [
        { date: daysAgo(2), kwh: 0, cost: 0, return_kwh: 0, return_cost: 0 },
        { date: daysAgo(1), kwh: 0, cost: 0, return_kwh: 0 },
      ],
    },
  };
  for (const view of ["split", "net"]) {
    for (const states of [{ "sensor.a": blank }, { "sensor.a": blank, ...DOLLARS }]) {
      const html = render({ entity: "sensor.a", solar_view: view }, states);
      assert.match(html, /solar-chart/);
      assert.doesNotMatch(html, /NaN|Infinity|undefined/);
      // Only the fixed missing (4%) and unavailable (8%) markers have height.
      assert.doesNotMatch(html, /style="height: (?!4%|8%)[^"]*"/);
    }
  }
});

test("solar text stays escaped and unusable export fields stay unknown", () => {
  const hostile = fixtureState("solar");
  hostile.attributes.history_14d = hostile.attributes.history_14d.map((record, idx) => (
    idx === 1
      ? { ...record, return_cost: "<img src=x onerror=alert(1)>" }
      : idx === 2
        ? { ...record, return_kwh: "9<b>" }
        : record
  ));
  const html = render({ entity: "sensor.a", solar_view: "<script>" }, { "sensor.a": hostile, ...DOLLARS });
  assert.doesNotMatch(html, /<img|<script|<b>/);
  assert.match(html, /▲ Import ▼ Export/);
  assert.match(title(column(html, daysAgo(5))), /Out estimate unavailable/);
  assert.match(title(column(html, daysAgo(4))), /Out estimate unavailable/);
});

test("each account's card shows only its own solar history", () => {
  const states = {
    "sensor.pseg_electricity_consumption": fixtureState("solar"),
    "sensor.pseg_electricity_consumption_2": fixtureState("plain"),
  };
  const entities = {
    "sensor.pseg_electricity_consumption": { entity_id: "sensor.pseg_electricity_consumption", device_id: "dev1" },
    "sensor.pseg_electricity_consumption_2": { entity_id: "sensor.pseg_electricity_consumption_2", device_id: "dev2" },
  };
  const solar = render({ entity: "sensor.pseg_electricity_consumption" }, states, { entities });
  const plain = render({ entity: "sensor.pseg_electricity_consumption_2" }, states, { entities });
  assert.match(solar, /Meter \.\.\.2222/);
  assert.match(solar, /solar-chart/);
  assert.doesNotMatch(solar, /4444/);
  assert.match(plain, /Meter \.\.\.4444/);
  assert.doesNotMatch(plain, /solar|Export|2222/);
});
