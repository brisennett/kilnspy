// Run with node tests/test_history_refresh.js. Deliberately complete requests
// out of order to reproduce a slow 24h response overwriting a 1h selection.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const html = fs.readFileSync(path.join(__dirname, "../ui/dashboard.html"), "utf8");
const start = html.indexOf("    function refreshHistory()");
const end = html.indexOf("    alertTabButtons.forEach", start);
assert.ok(start >= 0 && end > start);

function element(dataset = {}) {
  const handlers = {};
  return {
    dataset, value: "", active: false, handlers,
    classList: { toggle(name, active) { this.element.active = active; } },
    addEventListener(name, handler) { handlers[name] = handler; },
  };
}
const buttons = ["1h", "24h", "7d"].map(range => element({ range }));
buttons.forEach(button => { button.classList.element = button; });
const controls = {
  smooth: element(), resolutionSelect: element(), historyStart: element(),
  historyEnd: element(), applyHistoryFilterButton: element(), clearHistoryFilterButton: element(),
};

const queued = [];
const draws = [];
const events = [];
const diagnostics = [];
let savedSelection = null;
let statusRequests = 0;
const context = {
  URLSearchParams, AbortController, Object, JSON, Date,
  selectedRange: "24h", selectedResolution: "auto", customHistoryRange: null,
  activeHistoryRequest: null, refreshAllInFlight: false, smoothingEnabled: true,
  HISTORY_BUCKET_PRESETS: { "1h": [2, 10, 30, 60, 300], "24h": [60, 300, 600, 900, 1800], "7d": [300, 600, 1800, 3600, 10800] },
  document: {
    querySelectorAll: () => buttons,
    getElementById: () => controls.smooth,
  },
  ...controls,
  sessionStorage: {
    getItem: () => savedSelection,
    setItem: (_, value) => { savedSelection = value; },
  },
  populateResolutionOptions() {},
  fetch(url, options) {
    // Ignore AbortSignal deliberately: a late response can still complete.
    return new Promise((resolve, reject) => queued.push({
      url, signal: options.signal, resolve, reject,
    }));
  },
  drawChart(points) { draws.push(points); },
  renderEventList(items) { events.push(items); },
  renderDiagnostics(items) { diagnostics.push(items); },
  chartMeta: {}, chartState: { points: ["cached"] },
  formatTimestamp: value => value,
  refreshStatus: async () => { statusRequests++; },
  refreshProfiles: async () => {},
  refreshCameraStatus: async () => {},
  rulesTableBody: null, deliveriesTableBody: null, channelHealth: null, banner: {},
};
vm.createContext(context);
vm.runInContext(html.slice(start, end), context);

function finish(index, label) {
  queued[index].resolve({
    ok: true,
    json: async () => ({
      samples: [label], events: [label], diagnostics: label,
      meta: { bucket_seconds: 2, returned_samples: 1, raw_rows: 1 },
    }),
  });
}
const click = range => buttons.find(button => button.dataset.range === range).handlers.click();

(async () => {
  // Start a 24h poll, select 1h, and finish the 1h request first.
  const old = context.refreshHistory();
  const current = click("1h");
  assert.equal(queued.length, 2);
  assert.ok(queued[0].signal.aborted);
  assert.match(queued[1].url, /range=1h/);
  assert.equal(buttons[0].active, true);
  const shared = context.refreshHistory();
  assert.equal(queued.length, 2, "Repeated polls must share the pending 1h request");
  finish(1, "1h");
  await Promise.all([current, shared]);
  finish(0, "24h");
  await old;
  assert.deepEqual(draws, [["1h"]]);
  assert.deepEqual(events, [["1h"]]);
  assert.deepEqual(diagnostics, ["1h"]);
  assert.match(context.chartMeta.textContent, /1 plotted/);

  // A late error from an obsolete request must not replace current status.
  const older = click("24h");
  const newer = click("1h");
  finish(3, "fresh");
  await newer;
  queued[2].reject(new Error("obsolete network error"));
  await older;
  assert.deepEqual(draws.at(-1), ["fresh"]);
  assert.doesNotMatch(context.chartMeta.textContent, /failed/);

  // Reload uses the same tab's saved range and resolution, not the 24h default.
  context.selectedRange = "24h";
  context.selectedResolution = "auto";
  context.loadHistorySelection();
  context.syncHistoryRangeButtons();
  assert.equal(context.selectedRange, "1h");
  assert.equal(buttons[0].active, true);

  // Resizing repaints cached data, without opening a new history request.
  context.redrawHistoryChart();
  assert.deepEqual(draws.at(-1), ["cached"]);
  assert.equal(queued.length, 4);

  // Pending custom filters are applied only by clicking Apply.
  controls.historyStart.value = "2026-12-26T09:00";
  controls.historyEnd.value = "2026-12-26T10:00";
  const custom = controls.applyHistoryFilterButton.handlers.click();
  assert.ok(buttons.every(button => !button.active));
  const applied = queued[4].url;
  assert.match(applied, /start=/);
  controls.historyStart.value = "2026-12-25T09:00";
  const stillCustom = context.refreshHistory();
  assert.equal(queued.length, 5, "Editing unapplied dates must not change an active filter");
  finish(4, "custom");
  await Promise.all([custom, stillCustom]);
  const nextPoll = context.refreshHistory();
  assert.equal(queued[5].url, applied);
  finish(5, "custom again");
  await nextPoll;
  const cleared = controls.clearHistoryFilterButton.handlers.click();
  assert.doesNotMatch(queued[6].url, /start=/);
  assert.equal(buttons[0].active, true);
  finish(6, "cleared");
  await cleared;

  // Slow polls must not overlap or schedule duplicate dashboard requests.
  const poll = context.refreshAll();
  await context.refreshAll();
  assert.equal(statusRequests, 1);
  assert.equal(queued.length, 8);
  finish(7, "poll");
  await poll;
  const next = context.refreshAll();
  assert.equal(statusRequests, 2);
  finish(8, "next poll");
  await next;

  console.log("History refresh regression tests passed");
})().catch(error => { console.error(error); process.exitCode = 1; });
