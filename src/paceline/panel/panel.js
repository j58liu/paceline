"use strict";
// Everything from a transcript is shown with textContent. Never use innerHTML here.
const $ = (id) => document.getElementById(id);
const editor = typeof acquireVsCodeApi === "function" ? acquireVsCodeApi() : null;
const waiting = new Map();
let nextId = 0, project = null, status = null, targets = [], targetsKey = "", busy = null;

function send(name, params) {
  if (!editor) return window.pywebview.api.call(name, params);
  return new Promise((resolve) => {
    waiting.set(++nextId, resolve);
    editor.postMessage({ id: nextId, name, params });
  });
}

async function call(name, params = {}) {
  const reply = await send(name, { project, ...params });
  if (reply && reply.error) throw reply;
  return reply;
}

if (editor) {
  window.addEventListener("message", ({ data }) => {
    if (data.reply) { waiting.get(data.reply)?.(data.result); waiting.delete(data.reply); }
    if (data.command === "refresh") refresh(true);
    if (data.command === "switch") start(data.target, data.title);
    if (data.command === "preview") preview(data.target);
  });
}

// --- small helpers

function text(id, value) { if ($(id).textContent !== value) $(id).textContent = value; }
function show(id, on) { $(id).hidden = !on; }
function make(tag, props, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
}
/** Show `commands` as code. The parts are added as text, never as markup. */
function withCode(message) {
  return message.split("`").map((part, i) => (i % 2 ? make("code", { textContent: part }) : part));
}
function plural(n, word) { return `${n.toLocaleString()} ${word}${n === 1 ? "" : "s"}`; }
function ago(ts) {
  if (!ts) return "nothing saved yet";
  const s = Math.max(0, Date.now() / 1000 - ts);
  for (const [size, unit] of [[86400, "day"], [3600, "hour"], [60, "minute"]]) if (s >= size) return `saved ${plural(Math.floor(s / size), unit)} ago`;
  return "saved just now";
}
function say(message) { $("live").textContent = message; }
function problem(e, note = false) {
  $("problem").classList.toggle("note", note);
  text("problem-text", e.error || "Paceline didn't respond.");
  $("problem-fix").replaceChildren(...withCode(e.fix || "Try again in a moment."));
  show("problem", true);
}
function ask(title, message, yes) {
  text("confirm-title", title); text("confirm-text", message); text("confirm-yes", yes);
  const box = $("confirm");
  box.returnValue = "";
  box.showModal();
  return new Promise((done) => box.addEventListener("close", () => done(box.returnValue === "yes"), { once: true }));
}

// --- drawing. Only what changed is touched, so keyboard focus and screen readers aren't disturbed.

function draw() {
  const s = status;
  text("name", s.name);
  const atLimit = s.enabled && !s.paused && s.limited;
  const state = !s.enabled ? "off" : s.paused ? "paused" : atLimit ? "limit" : "recording";
  if ($("state").dataset.state !== state) {
    if ($("state").dataset.state !== "loading") say({ off: "Not recording", paused: "Paused", limit: "Usage limit reached", recording: "Recording" }[state]);
    $("state").dataset.state = state;
  }
  text("state-text", { off: "Not recording", paused: "Paused", limit: "Recording. Limit reached", recording: "Recording" }[state]);
  text("saved", s.enabled ? ago(s.saved) : "");
  show("off", !s.enabled);
  show("on", s.enabled);
  show("choose", !editor);
  const known = s.enabled || !s.projects.length ? s.projects : [s.root, ...s.projects];
  show("projects-row", !editor && known.length > 1);
  if ($("projects").dataset.key !== known.join("\n")) {
    $("projects").dataset.key = known.join("\n");
    $("projects").replaceChildren(...known.map((p) => make("option", { value: p, textContent: p })));
  }
  $("projects").value = s.root;
  if (!s.enabled) return;

  show("limit", atLimit);
  if (atLimit) {
    const limit = s.limits[0], names = { claude: "Claude Code", codex: "Codex", antigravity: "Antigravity" };
    const when = limit.resets_at ? ` The limit resets at ${new Date(limit.resets_at * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}.` : "";
    text("limit-title", `${names[limit.harness]} reached its usage limit`);
    text("limit-text", `Your context is saved.${when}`);
  }
  text("goal", s.state.goal || "Not saved yet");
  text("next", s.state.next_step || "Not saved yet");
  drawLists(s.state);
  text("pause", s.paused ? "Record again" : "Pause recording");
  text("folder", s.root);
  text("counts", `${plural(s.events, "event")} from ${plural(s.sessions, "session")}`);
}

function drawLists(state) {
  const key = JSON.stringify(state);
  if ($("lists").dataset.key === key) return;
  $("lists").dataset.key = key;
  const names = { plan: "Plan", decisions: "Decisions", ruled_out: "Ruled out", open_problems: "Open problems" };
  $("lists").replaceChildren(...Object.entries(names).filter(([k]) => state[k].length).map(([k, name]) =>
    make("li", {}, make("details", {}, make("summary", { textContent: `${name} (${state[k].length})` }),
      make("ul", {}, ...state[k].map((x) => make("li", { textContent: x })))))));
}

function drawTargets() {
  const key = JSON.stringify([targets, status.source]);
  if (key === targetsKey) return;
  targetsKey = key;
  let first = true;
  $("targets").replaceChildren(...targets.map((t) => {
    if (!t.ready) return make("li", {}, make("p", {}, ...withCode(`${t.problem} ${t.fix}`)));
    const go = make("button", { type: "button", className: first ? "main" : "", textContent: t.title, onclick: () => start(t.id, t.title) });
    const look = make("button", { type: "button", textContent: "Preview", onclick: () => preview(t.id) });
    look.setAttribute("aria-label", `Preview what moves to ${t.title}`);
    go.classList.add("go");
    first = false;
    return make("li", {}, go, look, ...(t.limited ? [make("p", { textContent: "At its usage limit" })] : []));
  }));
  text("targets-note", !status.source ? "Nothing to carry over yet. Work with your agent as usual, then come back." : targets.length ? "" : "No other agent is available.");
}

// --- actions

async function refresh(full = false) {
  try {
    const before = status;
    status = await call("status", { editor: !!editor });
    draw();
    const changed = !before || before.root !== status.root || before.source !== status.source || before.limited !== status.limited || before.limits.length !== status.limits.length;
    if (status.enabled && (full || changed)) await loadTargets();
  } catch (e) { problem(e); }
}
async function loadTargets() {
  if (status.source) targets = (await call("targets")).targets; else targets = [];
  drawTargets();
}

async function start(target, title, extra = {}) {
  const mine = (busy = {});
  text("busy-text", `Moving your work to ${title}…`);
  if (!$("busy").open) $("busy").showModal();
  try {
    const made = await call("switch", { target, ...extra });
    if (busy !== mine) return; // cancelled while it was being prepared
    const opened = await send("open", { switch: made.switch, root: made.root, title: made.title });
    if (opened?.error) throw opened;
    $("busy").close();
    say(`${title} opened in a terminal`);
    if (made.warnings.length) problem({ error: `${title} is open, with one thing to know.`, fix: made.warnings.join(" ") }, true);
    refresh();
  } catch (e) {
    $("busy").close();
    if (busy !== mine) return;
    if (e.confirm) {
      if (await ask("Move to a different account?", e.error, "Move it")) start(target, title, { ...extra, confirmed: true });
    } else problem(e);
  } finally {
    if (busy === mine) busy = null; // the panel refreshes itself only while nothing is being moved
  }
}

async function preview(target) {
  try {
    const p = await call("preview", { target });
    text("preview-title", `From ${p.source} to ${p.title}`);
    show("preview-account", !!p.account_change);
    text("preview-account", p.account_change);
    text("preview-size", `${plural(p.messages, "message")} and ${plural(p.tools, "tool call")}, using ${p.percent || "under 1"}% of ${p.title}'s window.`);
    $("preview-bar").value = p.percent;
    text("preview-left", p.left_out ? `${plural(p.left_out, "older event")} won't fit. The next agent can still search them.` : "Everything recorded in this conversation fits.");
    $("edit-goal").value = p.state.goal;
    $("edit-next").value = p.state.next_step;
    text("preview-files", p.files.length ? `Files changed: ${p.files.slice(0, 8).join(", ")}${p.files.length > 8 ? ` and ${p.files.length - 8} more` : ""}` : "");
    text("preview-text", p.text);
    text("preview-go", `Continue in ${p.title}`);
    $("preview-go").onclick = () => {
      const goal = $("edit-goal").value.trim(), next = $("edit-next").value.trim(), extra = { confirmed: !!p.account_change };
      if (goal !== p.state.goal) extra.goal = goal;
      if (next !== p.state.next_step) extra.next_step = next;
      $("preview").close();
      start(target, p.title, extra);
    };
    $("preview").showModal();
  } catch (e) { problem(e); }
}

async function act(button, work) {
  button.disabled = true;
  try { await work(); } catch (e) { problem(e); }
  button.disabled = false;
  await refresh(true);
}

$("problem-close").onclick = () => show("problem", false);
$("busy-cancel").onclick = () => { busy = null; $("busy").close(); say("Cancelled. Nothing was opened."); };
$("busy").addEventListener("cancel", () => { busy = null; say("Cancelled. Nothing was opened."); });
$("enable").onclick = () => act($("enable"), async () => { const r = await call("enable"); project = r.root; say("Now recording"); });
$("choose").onclick = async () => { const folder = await send("choose", {}); if (folder) { project = folder; refresh(true); } };
$("projects").onchange = () => { project = $("projects").value; refresh(true); };
$("pause").onclick = () => act($("pause"), () => call("pause", { on: !status.paused }));
$("remove").onclick = async () => {
  if (await ask("Delete this project's data?", `This permanently deletes what Paceline saved for ${status.root}. Your code and your agents' own sessions are not touched.`, "Delete"))
    act($("remove"), () => call("remove"));
};

function begin() {
  refresh(true);
  setInterval(() => { if (!document.hidden && !busy) refresh(); }, 4000);
  setInterval(() => status && text("saved", status.enabled ? ago(status.saved) : ""), 1000);
}
if (editor || window.pywebview?.api) begin(); else window.addEventListener("pywebviewready", begin);
