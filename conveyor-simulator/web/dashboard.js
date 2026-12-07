"use strict";

const byId = (id) => document.getElementById(id);
const canvas = byId("conveyor");
const context = canvas.getContext("2d");
const runButton = byId("run");
const pauseButton = byId("pause");
const rate = byId("rate");
const healthyTiming = byId("healthy-timing");
const faultMode = byId("fault-mode");
const faultKind = byId("fault-kind");
const faultNames = Object.fromEntries(Array.from(faultKind.options, option => [option.value, option.text]));
const faultDuration = byId("fault-duration");
const applyFault = byId("apply-fault");
const localTime = new Intl.DateTimeFormat(undefined, {
  hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});
let state = null;
let lastUpdate = 0;
let online = false;
let commandPending = false;

const startX = 82;
const endX = 831;
const centerY = 166;
const diverterPosition = 0.63;
const sensorX = startX + (endX - startX) * 0.39;
const diverterX = startX + (endX - startX) * diverterPosition;

function strokePath(points, color, width) {
  context.beginPath();
  for (const [index, [x, y]] of points.entries()) {
    if (index === 0) context.moveTo(x, y);
    else context.lineTo(x, y);
  }
  context.lineJoin = "round";
  context.lineCap = "round";
  context.strokeStyle = color;
  context.lineWidth = width;
  context.stroke();
}

function belt(points) {
  strokePath(points, "#56736a", 46);
  strokePath(points, "#243e37", 39);
  for (let i = 1; i < points.length; i++) {
    const [x0, y0] = points[i - 1];
    const [x1, y1] = points[i];
    const length = Math.hypot(x1 - x0, y1 - y0);
    const nx = (y1 - y0) / length * 15;
    const ny = (x0 - x1) / length * 15;
    for (let d = 13; d < length - 10; d += 18) {
      const x = x0 + (x1 - x0) * d / length;
      const y = y0 + (y1 - y0) * d / length;
      strokePath([[x - nx, y - ny], [x + nx, y + ny]], "#426055", 3);
    }
  }
}

function label(text, x, y, color = "#c8dbd2") {
  context.fillStyle = color;
  context.font = "600 17px Consolas, monospace";
  context.fillText(text, x, y);
}

function draw(time) {
  context.fillStyle = "#112725";
  context.fillRect(0, 0, canvas.width, canvas.height);
  context.fillStyle = "#28413b";
  for (let x = 20; x < canvas.width; x += 22) {
    for (let y = 18; y < canvas.height; y += 22) context.fillRect(x, y, 1.6, 1.6);
  }
  const junctionEnd = 725;
  const shortY = 91;
  const tallY = 241;
  belt([[startX, centerY], [diverterX, centerY], [junctionEnd, shortY], [endX, shortY]]);
  belt([[diverterX, centerY], [junctionEnd, tallY], [endX, tallY]]);
  context.strokeStyle = state?.sensor_height ? "#a7e6be" : "#7b9d91";
  context.lineWidth = 3;
  context.strokeRect(sensorX - 10, centerY - 38, 20, 76);
  strokePath([[sensorX, 102], [sensorX, 128]], "#7b9d91", 2);
  strokePath([[diverterX, centerY], [diverterX + 30, centerY + (state?.diverter ? 18 : -18)]],
             state?.diverter ? "#ffcb82" : "#a7e6be", 5);
  label("INFEED", startX - 14, 111);
  label("HEIGHT SENSOR", sensorX - 65, 87);
  label("DIVERTER", diverterX - 35, 223);
  label("SHORT", endX + 28, shortY + 6, "#a7e6be");
  label("TALL", endX + 28, tallY + 6, "#ffcb82");

  const movement = state?.running ? Math.min((time - lastUpdate) / 1000, 0.4) * 0.18 : 0;
  for (const box of state?.boxes ?? []) {
    const position = Math.min(1, box.position + Math.max(0, movement));
    const x = startX + (endX - startX) * position;
    const laneY = box.lane === "tall" ? tallY : shortY;
    const blend = Math.min(1, Math.max(0, (x - diverterX) / (junctionEnd - diverterX)));
    const y = centerY + (laneY - centerY) * blend;
    const size = box.height > 180 ? 31 : 23;
    context.fillStyle = box.height > 180 ? "#ffcb82" : "#a7e6be";
    context.fillRect(x - size / 2, y - size / 2, size, size);
    context.fillStyle = box.height > 180 ? "#b47838" : "#498b67";
    context.fillRect(x - 2, y - size / 2, 4, size);
  }
  requestAnimationFrame(draw);
}

function clock(seconds) {
  const minutes = Math.floor(seconds / 60);
  return `${String(minutes).padStart(2, "0")}:${String(seconds % 60).padStart(2, "0")}`;
}

function changeView() {
  if (location.hash === "#content") return;
  const traffic = location.hash === "#traffic";
  byId("conveyor-view").hidden = traffic;
  byId("traffic-view").hidden = !traffic;
  byId("breadcrumb").textContent = traffic ? "Traffic log" : "Conveyor";
  for (const link of document.querySelectorAll("[data-view]")) {
    if (link.dataset.view === (traffic ? "traffic" : "conveyor")) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  window.scrollTo(0, 0);
}

function updateSidebar() {
  const label = !online ? "Offline" : state?.paused ? "Monitoring paused" : state?.running ? "Running" : "Ready";
  const mode = !online ? "offline" : state?.running && !state.paused ? "monitoring" : "waiting";
  if (byId("sidebar-state").textContent !== label) byId("sidebar-state").textContent = label;
  byId("sidebar-dot").className = `sidebar-dot ${mode}`;
}

function renderControls() {
  runButton.disabled = !online || commandPending;
  pauseButton.disabled = !online || commandPending || !state?.running || Boolean(state.fault);
  rate.disabled = !online || commandPending;
  healthyTiming.disabled = !online || commandPending || Boolean(state?.running);
  faultMode.disabled = !online || commandPending || Boolean(state?.running);
  applyFault.disabled = !online || commandPending || !state?.running || state.paused || Boolean(state.fault);
  runButton.textContent = state?.running ? "Stop and save" : "Start run";
  runButton.classList.toggle("running", Boolean(state?.running));
  pauseButton.textContent = state?.paused ? "Resume monitoring" : "Pause monitoring";
}

function renderRows(rows) {
  const table = byId("traffic-rows");
  if (!rows.length) {
    const empty = document.createElement("td");
    empty.colSpan = 5;
    empty.className = "empty";
    empty.textContent = state.running ? "Waiting for the first poll." : "Start a run to see traffic.";
    const row = document.createElement("tr");
    row.append(empty);
    table.replaceChildren(row);
    return;
  }
  const results = {ok: "OK", timeout: "Timeout", connection_error: "Connection error", protocol_error: "Protocol error"};
  const nodes = rows.map((item) => {
    const row = document.createElement("tr");
    for (const value of [
      `${(item.elapsed_ms / 1000).toFixed(2)} s`, item.transaction_id, "04 · Read inputs",
      typeof item.round_trip_ms === "number" ? `${item.round_trip_ms.toFixed(2)} ms` : "—",
    ]) {
      const cell = document.createElement("td");
      cell.textContent = value;
      row.append(cell);
    }
    const outcome = document.createElement("span");
    outcome.textContent = results[item.result] ?? item.result;
    outcome.className = Object.hasOwn(results, item.result) ? `outcome ${item.result}` : "outcome";
    row.insertCell().append(outcome);
    return row;
  });
  table.replaceChildren(...nodes);
}

function render(next) {
  const previous = state;
  state = next;
  lastUpdate = performance.now();
  byId("endpoint").textContent = `Modbus TCP · 127.0.0.1:${state.modbus_port}`;
  byId("plant-status").textContent = state.running ? "Running" : "Idle";
  byId("plant-status").classList.toggle("active", state.running);
  byId("sensor").textContent = state.sensor_height
    ? `Height sensor: ${state.sensor_height} mm` : "Height sensor clear";
  byId("short-count").textContent = state.counts.short;
  byId("tall-count").textContent = state.counts.tall;
  byId("monitoring").textContent = {idle: "Idle", waiting: "Waiting", paused: "Paused", live: "Polling"}[state.monitoring];
  byId("elapsed").textContent = clock(state.elapsed_seconds);
  updateSidebar();
  if (!commandPending) rate.value = String(state.rate);
  if (!commandPending) healthyTiming.value = state.healthy_timing;
  if (!commandPending) faultMode.value = state.fault_mode ?? "manual";
  const scenarioStatus = state.fault
    ? `${faultNames[state.fault]} active · ${state.fault_seconds_left} s left`
    : state.paused ? "Resume monitoring to apply a network fault."
    : state.fault_mode === "random" ? (state.running
      ? "Random faults enabled. Monitoring continues between faults."
      : "Start a run to introduce random faults while the conveyor sorts.")
    : state.running ? "Ready. Monitoring is active." : "Start a run to apply a timed network fault.";
  if (byId("scenario-status").textContent !== scenarioStatus) {
    byId("scenario-status").textContent = scenarioStatus;
  }
  byId("traffic-count").textContent = `${state.traffic_rows} transactions this run`;
  if (!previous || state.traffic_rows !== previous.traffic_rows || state.running !== previous.running) {
    renderRows(state.recent_traffic);
  }
  if (!previous || state.alerts !== previous.alerts) {
    byId("alert").hidden = !state.alerts;
    byId("alert").textContent = state.alerts ? "No Modbus reply for at least 3 seconds." : "";
  }
  if (state.saved && state.saved.run_id !== previous?.saved?.run_id) {
    const folder = `/download/${encodeURIComponent(state.saved.run_id)}`;
    byId("traffic-file").href = `${folder}/traffic.csv`;
    byId("events-file").href = `${folder}/events.csv`;
    byId("downloads").hidden = false;
    byId("saved-note").hidden = false;
    byId("saved-note").textContent = `Saved ${state.saved.traffic_rows} traffic records and ${state.saved.event_rows} event records.`;
  }
  renderControls();
}

async function refresh() {
  try {
    const response = await fetch("/state", {cache: "no-store"});
    if (!response.ok) throw new Error("Dashboard connection failed.");
    online = true;
    byId("endpoint").parentElement.classList.remove("offline");
    render(await response.json());
  } catch {
    online = false;
    byId("endpoint").textContent = "Simulator offline";
    byId("endpoint").parentElement.classList.add("offline");
    updateSidebar();
    renderControls();
  }
}

async function poll() {
  await refresh();
  setTimeout(poll, 250);
}

async function command(action, fields = {}) {
  commandPending = true;
  renderControls();
  byId("error").hidden = true;
  try {
    const response = await fetch("/command", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({action, ...fields}),
    });
    const body = await response.json();
    if (!response.ok) throw new Error(body.error ?? "Could not apply that action.");
  } catch (error) {
    byId("error").textContent = error.message;
    byId("error").hidden = false;
  } finally {
    commandPending = false;
    await refresh();
  }
}

runButton.addEventListener("click", () => command(state?.running ? "stop" : "start"));
pauseButton.addEventListener("click", () => command("pause"));
rate.addEventListener("change", () => command("rate", {rate: Number(rate.value)}));
healthyTiming.addEventListener("change", () => command("timing", {mode: healthyTiming.value}));
faultMode.addEventListener("change", () => command("scenario_mode", {mode: faultMode.value}));
applyFault.addEventListener("click", () => command("fault", {
  mode: faultKind.value, duration: Number(faultDuration.value),
}));
window.addEventListener("hashchange", changeView);
const tick = () => { byId("clock").textContent = localTime.format(new Date()); };
tick();
setInterval(tick, 1000);
changeView();
requestAnimationFrame(draw);
poll();
