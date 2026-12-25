"use strict";
// Everything from a transcript is shown with textContent. Never use innerHTML here.
const $ = (id) => document.getElementById(id);
const editor = typeof acquireVsCodeApi === "function" ? acquireVsCodeApi() : null;
const waiting = new Map();
let nextId = 0, project = null, status = null, targets = [], targetsKey = "", busy = null;
let asked = 0, answered = 0, acting = 0, ticks = 0, lostTouch = false;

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
    if (data.command === "switch") start(data.target, data.title, { project: data.project });
  });
}

// --- small helpers

function text(id, value) { if ($(id).textContent !== value) $(id).textContent = value; }
function show(id, on) { $(id).hidden = !on; }
function make(tag, props, ...children) {
  const { icon, ...rest } = props, node = Object.assign(document.createElement(tag), rest);
  if (icon) node.dataset.icon = icon;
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
/** Something to tell the person. kind is "" for a problem, "done" for something that worked, "warn" if it worked with a catch and "note" for the rest. more is an extra button: [label, what it does]. */
function problem(e, kind = "", more = null) {
  lostTouch = false;
  show("problem-more", !!more);
  if (more) { text("problem-more", more[0]); $("problem-more").onclick = () => { show("problem", false); more[1](); }; }
  $("problem").dataset.kind = kind;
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
  show("connect", s.connect.length > 0);
  text("connect-text", `Not connected yet: ${s.connect.join(", ")}. Once connected, they save the goal and decisions as you work, and recording starts by itself.`);
  drawAccounts(s.accounts);
  const known = s.enabled || !s.projects.length ? s.projects : [s.root, ...s.projects];
  show("projects-row", !editor && known.length > 1);
  if ($("projects").dataset.key !== known.join("\n")) {
    $("projects").dataset.key = known.join("\n");
    $("projects").replaceChildren(...known.map((p) => make("option", { value: p, textContent: p })));
  }
  $("projects").value = s.root;
  if (!s.enabled) return;

  show("paused", s.paused);
  show("limit", atLimit);
  if (atLimit) {
    const limit = s.limits[0], names = { claude: "Claude Code", codex: "Codex", antigravity: "Antigravity" };
    const when = limit.resets_at ? ` The limit resets at ${new Date(limit.resets_at * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}.` : "";
    text("limit-title", `${names[limit.harness]} reached its usage limit`);
    text("limit-text", `Your context is saved.${when}`);
  }
  text("goal", s.state.goal || "Not saved yet");
  text("next", s.state.next_step || "Not saved yet");
  $("goal").classList.toggle("soft", !s.state.goal);
  $("next").classList.toggle("soft", !s.state.next_step);
  drawLists(s.state);
  text("pause", s.paused ? "Record again" : "Pause recording");
  $("pause").dataset.icon = s.paused ? "record" : "pause";
  text("folder", s.root);
  const c = s.counts;
  text("recent-title", s.paused ? "Recorded before you paused" : "Recorded just now");
  text("counts", s.recent.length ? `${plural(c.messages, "message")} from you, ${c.replies.toLocaleString()} ${c.replies === 1 ? "reply" : "replies"} and ${plural(c.actions, "action")} in ${plural(c.conversations, "conversation")} so far.` : "Nothing yet. It appears here as you work with your agent.");
  drawRecent(s.recent);
}

/** New entries are added above the others. Those already there stay put, so one being read keeps its place, focus and open state. */
function drawRecent(items) {
  const list = $("recent"), ids = new Set(items.map((i) => String(i.id)));
  show("recent", items.length > 0);
  for (const li of [...list.children]) if (!ids.has(li.dataset.id)) li.remove();
  const have = new Map([...list.children].map((li) => [li.dataset.id, li]));
  items.forEach((item, n) => {
    const li = have.get(String(item.id)) || recentItem(item);
    if (list.children[n] !== li) list.insertBefore(li, list.children[n] || null);
    const when = ago(item.ts).replace("saved ", "");
    if (li.when.textContent !== when) li.when.textContent = when;
  });
}
function recentItem(item) {
  const when = make("span", { className: "soft" });
  const li = make("li", {}, make("details", {},
    make("summary", {}, make("span", { className: "who", icon: item.icon, textContent: item.who }), when, make("span", { className: "what", textContent: item.text })),
    make("pre", { textContent: item.saved + (item.cut ? "\n…" : "") })));
  li.dataset.id = String(item.id);
  li.when = when;
  return li;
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

function drawAccounts(accounts) {
  const key = JSON.stringify(accounts);
  if ($("accounts").dataset.key === key) return;
  $("accounts").dataset.key = key;
  $("accounts").replaceChildren(...accounts.map((a) => {
    const button = make("button", { type: "button", icon: "close", textContent: "Remove…" });
    button.setAttribute("aria-label", `Remove ${a.title}`);
    button.onclick = async () => {
      if (await ask(`Remove ${a.title}?`, `Paceline stops using this account. Its folder, ${a.folder}, and its sign-in stay as they are.`, "Remove"))
        act(button, () => call("remove_account", { id: a.id }));
    };
    return make("li", {}, make("span", { textContent: a.title }), button);
  }));
}

function drawTargets() {
  const key = JSON.stringify([targets, status.source]);
  if (key === targetsKey) return;
  targetsKey = key;
  let first = true;
  $("targets").replaceChildren(...targets.map((t) => {
    if (!t.ready && t.sign_in) {
      const button = make("button", { type: "button", icon: "sign-in", textContent: "Sign in…", onclick: () => signIn(t.id, t.title) });
      button.setAttribute("aria-label", `Sign in to ${t.title}`);
      return make("li", {}, make("p", { textContent: t.problem }), button);
    }
    if (!t.ready) return make("li", {}, make("p", {}, ...withCode(`${t.problem} ${t.fix}`)));
    const go = make("button", { type: "button", icon: t.id.split(":")[0], className: first ? "main" : "", textContent: t.title, onclick: () => start(t.id, t.title) });
    const look = make("button", { type: "button", icon: "preview", textContent: "Preview", onclick: () => preview(t.id) });
    look.setAttribute("aria-label", `Preview what moves to ${t.title}`);
    go.classList.add("go");
    first = false;
    return make("li", {}, go, look, ...(t.limited ? [make("p", { textContent: "At its usage limit" })] : []));
  }));
  const carries = { smallest: "the smallest version", everything: "everything that fits" }[status.size] || "the short version";
  text("targets-from", status.source ? `You're in ${status.source} now.` : "");
  text("targets-note", !status.source ? "Nothing to carry over yet. Work with your agent as usual, then come back." : !targets.length ? "No other agent is available."
    : targets.some((t) => t.ready) ? `A switch carries ${carries} of your context. Preview shows it and lets you change that.` : "");
}

// --- actions. Each one names the project it was started for, because the one on screen can change while a question is open.

async function refresh(full = false) {
  const mine = ++asked;
  try {
    const now = await call("status"), before = status;
    answered = Math.max(answered, mine);
    if (mine !== asked) return; // a newer request, perhaps for another project, is on its way
    status = now;
    draw();
    if (lostTouch) { lostTouch = false; show("problem", false); }
    const changed = !before || before.root !== status.root || before.source !== status.source || before.limited !== status.limited || before.limits.length !== status.limits.length;
    // Someone may be signing in to an agent right now, as the panel told them to. Checking runs a command, so not every time.
    // The same goes for a first check that failed: without it the list would stay empty.
    const fixing = (!targetsKey || targets.some((t) => !t.ready)) && ++ticks % 8 === 0;
    if (status.enabled && (full || changed || fixing)) await loadTargets();
  } catch (e) {
    answered = Math.max(answered, mine);
    problem(e);
    lostTouch = true;
  }
}
async function loadTargets() {
  const root = status.root, found = status.source ? (await call("targets", { project: root })).targets : [];
  if (status.root !== root) return;
  targets = found;
  drawTargets();
}

async function start(target, title, extra = {}) {
  const mine = (busy = {});
  extra = { ...extra, project: extra.project || status?.root };
  text("busy-text", `Moving your work to ${title}…`);
  if (!$("busy").open) $("busy").showModal();
  try {
    const made = await call("switch", { target, ...extra });
    if (busy !== mine) return; // cancelled while it was being prepared
    await openMade(made);
    $("busy").close();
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

async function openMade(made, terminal = false) {
  const opened = await send("open", { switch: made.switch, root: made.root, title: made.title, harness: made.harness, session: made.session, terminal });
  if (opened?.error) throw opened;
  await call("opened", { switch: made.switch, project: made.root }); // the new session has nothing recorded yet, so this is how the panel knows
  const again = opened?.tab && ["Open in a terminal instead", () => openMade(made, true).catch(problem)];
  problem({ error: `${made.title} is open in ${opened?.tab ? "a new tab" : "a terminal"}.`, fix: [made.note, ...made.warnings].filter(Boolean).join(" ") }, made.warnings.length ? "warn" : "done", again);
}

async function signIn(id, title) {
  const opened = await send("open", { login: id, title });
  if (opened?.error) return problem(opened);
  problem({ error: `Signing in to ${title}`, fix: "Finish in the terminal and browser that opened, then come back here." }, "note");
}

async function preview(target) {
  const root = status.root;
  try {
    const p = await call("preview", { target, project: root });
    text("preview-title", `From ${p.source} to ${p.title}`);
    show("preview-account", !!p.account_change);
    text("preview-account", p.account_change);
    $("edit-goal").value = p.state.goal;
    $("edit-next").value = p.state.next_step;
    text("preview-files", p.files.length ? `Files changed: ${p.files.slice(0, 8).join(", ")}${p.files.length > 8 ? ` and ${p.files.length - 8} more` : ""}` : "");
    text("preview-go", `Continue in ${p.title}`);
    for (const amount of Object.keys(p.sizes)) {
      text(`size-${amount}`, `· about ${Number(p.sizes[amount].toPrecision(2)).toLocaleString()} tokens`);
      $(`amount-${amount}`).checked = amount === p.size;
      $(`amount-${amount}`).onchange = async () => {
        try { previewSize(await call("preview", { target, project: root, size: amount })); } catch (e) { $("preview").close(); problem(e); }
      };
    }
    previewSize(p);
    $("preview-go").onclick = () => {
      const goal = $("edit-goal").value.trim(), next = $("edit-next").value.trim();
      const extra = { project: root, confirmed: !!p.account_change, size: chosenSize() };
      if (goal !== p.state.goal) extra.goal = goal;
      if (next !== p.state.next_step) extra.next_step = next;
      $("preview").close();
      start(target, p.title, extra);
    };
    $("preview").showModal();
  } catch (e) { problem(e); }
}
/** The parts of the preview that depend on how much is carried over. */
const chosenSize = () => document.querySelector("input[name=amount]:checked").value;
function previewSize(p) {
  if (p.size !== chosenSize()) return; // an answer to an earlier choice
  text("preview-size", `${plural(p.messages, "message")} and ${plural(p.tools, "action")}, using ${p.percent || "under 1"}% of ${p.title}'s window.`);
  $("preview-bar").value = p.percent;
  text("preview-left", p.left_out ? `${p.left_out.toLocaleString()} other messages and actions stay in Paceline, where the next agent can look them up.` : "Nothing in this conversation is left out.");
  text("preview-text", p.text);
}

async function act(button, work, words = button.textContent) {
  const before = button.textContent;
  acting++;
  button.disabled = true;
  button.textContent = words;
  try { await work(); } catch (e) { problem(e); }
  button.disabled = false;
  button.textContent = before;
  acting--;
  await refresh(true);
}

$("connect-go").onclick = () => act($("connect-go"), async () => {
  const { changes } = await call("setup_plan");
  if (!(await ask("Connect your agents?", ["Paceline will make these changes. It backs up existing files first, and you can undo this under More.", ...changes.map((c) => `• ${c.replaceAll("`", "")}`)].join("\n"), "Connect"))) return;
  const { failed, trust_codex } = await call("setup");
  if (failed.length) problem({ error: "Some changes didn't work.", fix: `${failed.join(". ")}. Try again, or run \`paceline issues\` for the details.` });
  else problem({ error: "Your agents are connected.", fix: `Restart any that are open.${trust_codex ? " Codex also asks for your approval: type `/hooks` in Codex and trust Paceline's two hooks. Recording works either way." : ""}` }, "done");
}, "Checking…");
$("disconnect").onclick = async () => {
  if (await ask("Disconnect from your agents?", "This takes Paceline out of your agents' settings. What it recorded is kept, and you can connect again at any time.", "Disconnect"))
    act($("disconnect"), () => call("disconnect"), "Disconnecting…");
};
$("add").onclick = () => { $("account-form").reset(); $("account").returnValue = ""; $("account").showModal(); };
$("account").addEventListener("close", () => {
  if ($("account").returnValue !== "add") return;
  act($("add"), async () => {
    const made = await call("add_account", { agent: $("account-agent").value, name: $("account-name").value.trim() });
    await signIn(made.id, made.title);
  }, "Adding…");
});
$("problem-close").onclick = () => show("problem", false);
$("busy-cancel").onclick = () => { busy = null; $("busy").close(); say("Cancelled. Nothing was opened."); };
$("busy").addEventListener("cancel", () => { busy = null; say("Cancelled. Nothing was opened."); });
$("enable").onclick = () => act($("enable"), async () => {
  say("Importing earlier sessions");
  const r = await call("enable", { project: status.root });
  if (!editor) project = r.root; // in an editor, the panel follows the folder being worked in
  say("Now recording");
}, "Importing earlier sessions…");
$("choose").onclick = async () => { const folder = await send("choose", {}); if (folder) { project = folder; refresh(true); } };
$("projects").onchange = () => { project = $("projects").value; refresh(true); };
for (const id of ["pause", "resume"]) $(id).onclick = () => { const { root, paused } = status; act($(id), () => call("pause", { project: root, on: !paused })); };
$("remove").onclick = async () => {
  const { root } = status;
  if (await ask("Delete this project's data?", `This permanently deletes what Paceline saved for ${root}. Your code and your agents' own sessions are not touched.`, "Delete"))
    act($("remove"), () => call("remove", { project: root }));
};

function begin() {
  refresh(true);
  const free = () => !busy && !acting && answered === asked;
  setInterval(() => { if (!document.hidden && free()) refresh(); }, 4000);
  window.addEventListener("focus", () => { if (free()) refresh(true); }); // back from a terminal, perhaps after signing in
  setInterval(() => status && text("saved", status.enabled ? ago(status.saved) : ""), 1000);
}
if (editor || window.pywebview?.api) begin(); else window.addEventListener("pywebviewready", begin);
