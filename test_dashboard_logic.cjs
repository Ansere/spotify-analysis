// Run with Node.js: node test_dashboard_logic.cjs. Synthetic data; no DOM or network.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const fixture = {
  coverage: { day_epoch: "2024-01-01" },
  artists: [
    { name: "Historical", tags: ["rock", "pop"], g: 0, days: [[0, 180000, 3]] },
    { name: "Recent", tags: ["rock", "pop"], g: 0, days: [[1, 60000, 1]] },
    { name: "Unclassified", days: [[1, 900000, 9]] },
  ],
  tracks: [], albums: [],
  series: { day: [{ i: 0, ms: 180000, n: 3 }, { i: 1, ms: 60000, n: 1 }, { i: 366, ms: 120000, n: 7 }] },
};
const elements = new Map();
function element(id) {
  if (!elements.has(id)) elements.set(id, {
    innerHTML: "", textContent: "", disabled: false, clientWidth: 900, listeners: {},
    addEventListener(event, listener) { this.listeners[event] = listener; },
    setAttribute(name, value) { this[name] = value; },
    parentElement: {},
  });
  return elements.get(id);
}
// The unclassified fixture is used only to check the river's exclusion rule.
const context = vm.createContext({
  document: { documentElement: { dataset: { theme: "light" } }, getElementById: id => id === "dash-data"
    ? { textContent: JSON.stringify({ ...fixture, artists: fixture.artists.slice(0, 2) }) }
    : element(id) },
  window: { addEventListener() {} },
  Event: class { constructor(type) { this.type = type; } },
  localStorage: { setItem(key, value) { this[key] = value; } },
  getComputedStyle: () => ({ getPropertyValue: name => {
    const dark = context.document.documentElement.dataset.theme === "dark";
    return { "--card-hover": dark ? "#281c36" : "#fdf8ff", "--text": dark ? "#f3e8ff" : "#2a0a4a",
      "--muted": dark ? "#bba6cd" : "#6b4e8a", "--border-soft": dark ? "rgba(222,200,243,.13)" : "rgba(42,10,74,.1)" }[name];
  } }),
  Chart: { defaults: { font: {} } },
});
const source = fs.readFileSync(path.join(__dirname, "dashboard.js"), "utf8");
new vm.Script(source); // Also validate the complete browser script's syntax.
vm.runInContext(source.replace(/\nbootstrap\(\);\s*$/, "\n") + `
  globalThis.logic = { raceSums, raceCandidates, raceTagEntities, raceColorOf,
    buildRaceData, riverGenreSeries, renderHeatmap, wireHeatmap, heatColor,
    applyCompactSetting, selectDashboardTab, viewIsVisible, applyDashboardTheme, chartColors,
    race, state, setMetric(v) { metric = v; } };
`, context);
const logic = context.logic;
logic.state.fromDay = "2024-01-02";
logic.state.toDay = "2024-01-03";
logic.race.trail = 0;
let result = logic.buildRaceData();
assert.deepEqual(Array.from(result.artists.find(a => a.name === "Historical").v), [3, 3]);
assert.deepEqual(Array.from(result.artists.find(a => a.name === "Recent").v), [1, 1]);

logic.race.view = "share";
result = logic.buildRaceData();
assert.equal(result.artists.find(a => a.name === "Historical").v[0], 75);
assert.equal(result.artists.find(a => a.name === "Recent").v[0], 25);

logic.race.view = "value";
logic.setMetric("plays");
result = logic.buildRaceData();
assert.equal(result.artists.find(a => a.name === "Historical").v[0], 3);
logic.race.trail = 1;
result = logic.buildRaceData();
assert.deepEqual(Array.from(result.artists, a => a.name), ["Recent"]);
assert.deepEqual(Array.from(result.artists[0].v), [1, 0]);

logic.race.view = "streak";
result = logic.buildRaceData();
assert.deepEqual(Array.from(result.artists[0].v), [1, 0]);
const color = result.artists[0].color;
logic.race.filter.names.add("Recent");
assert.equal(logic.buildRaceData().artists[0].color, color);

const tags = logic.raceTagEntities(fixture.artists.slice(0, 2).reverse());
assert.deepEqual(Array.from(tags[0].days, r => r[0]), [0, 1]);
const buckets = new Int32Array([0, 1]);
for (const [col, unit, expected] of [[1, 1 / 60000, [3, 1]], [2, 1, [3, 1]]]) {
  const river = logic.riverGenreSeries(fixture.artists, ["rock"], 0, 1, buckets, 2, col, unit);
  assert.equal(river.size, 1);
  assert.deepEqual(Array.from(river.get("rock")), expected);
}
console.log("Dashboard checks passed: cumulative history, shares, plays, trailing windows, streaks, stable colors, tag ordering, and one-genre river totals.");

logic.state.fromDay = "2024-01-01";
logic.state.toDay = "2025-01-02";
logic.setMetric("minutes");
logic.renderHeatmap();
logic.wireHeatmap();
assert.equal(element("heat-year").textContent, 2025);
assert.equal(element("heat-next").disabled, true);
assert.equal((element("heat-host").innerHTML.match(/<rect /g) || []).length, 365);
assert.match(element("heat-summary").innerHTML, /2 min/);
element("heat-prev").listeners.click();
assert.equal(element("heat-year").textContent, 2024);
assert.equal(element("heat-prev").disabled, true);
assert.equal((element("heat-host").innerHTML.match(/<rect /g) || []).length, 366);
const day = element("heat-host").innerHTML.match(/<rect [^>]*data-d="2024-01-02"[^>]*>/)[0];
assert.ok(day.includes(`fill="${logic.heatColor(1 / 3)}"`), "heatmap must use a linear scale");
element("heat-next").listeners.click();
logic.setMetric("plays");
logic.renderHeatmap();
assert.equal(element("heat-title").textContent, "Plays per day");
assert.match(element("heat-summary").innerHTML, /7 plays/);
assert.match(element("heat-legend").innerHTML, /<span>plays<\/span>/);
logic.state.toDay = "2024-12-31";
logic.renderHeatmap();
assert.equal(element("heat-year").textContent, 2024);
assert.equal(element("heat-next").disabled, true);
assert.equal(element("heat-prev").disabled, true);
console.log("Heatmap checks passed: year navigation, leap years, linear shading, metric units, and date-range clamping.");

context.document.querySelectorAll = () => [];
const setting = element("fixture-setting");
let changed = 0;
setting.dispatchEvent = e => { assert.equal(e.type, "change"); changed++; };
logic.applyCompactSetting({ dataset: { setting: "fixture-setting", value: "recent" }, disabled: false });
assert.equal(setting.value, "recent");
assert.equal(changed, 1);
logic.applyCompactSetting({ dataset: { setting: "fixture-setting", value: "ever" }, disabled: true });
assert.equal(changed, 1);
const makeTab = pane => ({
  attributes: { "aria-controls": pane },
  getAttribute(k) { return this.attributes[k]; },
  setAttribute(k, v) { this.attributes[k] = v; },
});
const firstTab = makeTab("fixture-pane-a"), secondTab = makeTab("fixture-pane-b");
for (const id of ["fixture-pane-a", "fixture-pane-b"]) element(id).contains = () => false;
logic.selectDashboardTab({ querySelectorAll: () => [firstTab, secondTab] }, secondTab);
assert.equal(element("fixture-pane-a").hidden, true);
assert.equal(element("fixture-pane-b").hidden, false);
assert.equal(secondTab.attributes["aria-selected"], "true");
assert.equal(firstTab.tabIndex, -1);
assert.equal(secondTab.tabIndex, 0);
assert.equal(logic.viewIsVisible({ closest: () => null }), true);
assert.equal(logic.viewIsVisible({ closest: selector => selector.startsWith("details") ? {} : null }), false);
console.log("Interface checks passed: compact controls dispatch changes, disabled controls stay disabled, tabs switch panels, and closed Advanced views stay deferred.");
const lightHeat = logic.heatColor(1);
logic.applyDashboardTheme("dark");
assert.equal(context.document.documentElement.dataset.theme, "dark");
assert.equal(context.localStorage["spotify-dashboard-theme"], "dark");
assert.equal(logic.chartColors().bg, "#281c36");
assert.equal(context.Chart.defaults.color, "#bba6cd");
assert.equal(element("theme-toggle").textContent, "Light mode");
assert.notEqual(logic.heatColor(1), lightHeat);
logic.applyDashboardTheme("light");
assert.equal(logic.chartColors().bg, "#fdf8ff");
assert.equal(element("theme-toggle")["aria-pressed"], "false");
assert.equal(context.localStorage["spotify-dashboard-theme"], "light");
console.log("Theme checks passed: persisted selection, refreshed canvas palette, chart defaults, heatmap colours, and toggle state.");
