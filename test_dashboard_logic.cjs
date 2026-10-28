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
  series: { day: [{ i: 0, ms: 180000, n: 3 }, { i: 1, ms: 60000, n: 1 }] },
};
// The unclassified fixture is used only to check the river's exclusion rule.
const context = vm.createContext({
  document: { getElementById: () => ({ textContent: JSON.stringify({ ...fixture, artists: fixture.artists.slice(0, 2) }) }) },
  Chart: { defaults: { font: {} } },
});
const source = fs.readFileSync(path.join(__dirname, "dashboard.js"), "utf8");
new vm.Script(source); // Also validate the complete browser script's syntax.
vm.runInContext(source.replace(/\nbootstrap\(\);\s*$/, "\n") + `
  globalThis.logic = { raceSums, raceCandidates, raceTagEntities, raceColorOf,
    buildRaceData, riverGenreSeries, race, state, setMetric(v) { metric = v; } };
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
