// Exercise the actual saved-report canvas function, including a missing bucket.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const html = fs.readFileSync(path.join(__dirname, "../ui/logs.html"), "utf8");
const start = html.indexOf("    function drawReportChart()");
const end = html.indexOf('    window.addEventListener("resize", drawReportChart)', start);
assert.ok(start >= 0 && end > start);
const paths = [];
let active = [];
const ctx = {
  scale() {}, fillRect() {}, fillText() {}, setLineDash() {},
  beginPath() { active = []; },
  moveTo(x, y) { active.push({ op: "M", x, y }); },
  lineTo(x, y) { active.push({ op: "L", x, y }); },
  stroke() { paths.push({ color: this.strokeStyle, commands: active }); },
};
const stamp = minute => new Date(Date.UTC(2026, 11, 26, 9, minute)).toISOString();
const report = {
  started_at_utc: stamp(0), ended_at_utc: stamp(5),
  samples: [0, 1, 3, 4].map(i => ({
    minute_index: i, timestamp_utc: stamp(i),
    avg_temp_c: 20 + i * 10, min_temp_c: 19 + i * 10, max_temp_c: 21 + i * 10,
  })),
  summary: { planned_runs: [{ points: [
    { timestamp_utc: stamp(0), temp_c: 20 },
    { timestamp_utc: stamp(5), temp_c: 90 },
  ] }] },
};
const context = {
  currentReport: report, window: { devicePixelRatio: 1 },
  reportChart: { hidden: false, clientWidth: 800, getContext: () => ctx },
  fahrenheit: c => c * 1.8 + 32,
  formatReportDuration: seconds => String(seconds),
};
vm.createContext(context);
vm.runInContext(html.slice(start, end), context);
context.drawReportChart();
const actual = paths.find(p => p.color === "#38bdf8").commands;
assert.equal(actual.filter(p => p.op === "M").length, 2, "Missing minute must break the actual path");
const planned = paths.find(p => p.color === "#e2e8f0").commands;
assert.equal(planned[0].x, 60);
assert.equal(planned[1].x, 786);
console.log("Permanent firing chart regression passed");
