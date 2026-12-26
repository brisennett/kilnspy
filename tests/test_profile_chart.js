// Run with node tests/test_profile_chart.js. Verify the actual dashboard's
// canvas path, without a browser or Raspberry Pi.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const html = fs.readFileSync(path.join(__dirname, "../ui/dashboard.html"), "utf8");
const start = html.indexOf("    function drawChart(");
const end = html.indexOf("    async function refreshStatus()", start);
assert.ok(start >= 0 && end > start);

let dashed = false;
let currentPath;
let overlayPath;
const context = {
  smoothingEnabled: false,
  resizeCanvas() {},
  canvas: { getBoundingClientRect: () => ({ width: 800, height: 400 }) },
  ctx: {
    clearRect() {}, fillRect() {}, strokeRect() {}, fillText() {},
    save() {}, restore() { dashed = false; },
    setLineDash(values) { dashed = values.length > 0; },
    beginPath() { currentPath = []; },
    moveTo(x, y) { currentPath.push({ x, y }); },
    lineTo(x, y) { currentPath.push({ x, y }); },
    stroke() { if (dashed) overlayPath = currentPath; },
    measureText: () => ({ width: 100 }),
  },
  chartMeta: {},
  currentAccentColor: "#22c55e",
  displayTempFromStoredF: value => value,
  unitSuffix: () => "°F",
  formatTimestamp: value => value,
  drawHoverOverlay() {},
};

function point(minute, tempF) {
  return {
    timestamp_utc: new Date(Date.UTC(2026, 5, 17, 9, minute)).toISOString(),
    temp_f: tempF,
    status: "OK",
  };
}

context.overlay = [
  point(0, 2150),
  point(3, 2155),
  point(23, 2155),
  point(30, 2177),
];
context.actual = [point(5, 2152), point(20, 2154)];
vm.createContext(context);
vm.runInContext(html.slice(start, end), context);
vm.runInContext("drawChart(actual, overlay)", context);

assert.equal(overlayPath.length, 4);
assert.equal(overlayPath[0].x, 64);
assert.equal(overlayPath[3].x, 784);
assert.ok(overlayPath.every((point, index) => index === 0 || point.x > overlayPath[index - 1].x));
assert.equal(overlayPath[1].y, overlayPath[2].y, "Soak must be rendered as a flat line");
assert.ok(overlayPath[3].y < overlayPath[2].y, "Final ramp must rise");
console.log("Profile chart overlay test passed");
