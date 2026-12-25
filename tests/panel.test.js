// Runs the real panel and extension against small stand-ins for the page and for VS Code: node --test tests/panel.test.js
"use strict";
const test = require("node:test"), assert = require("node:assert"), fs = require("node:fs"), path = require("node:path"), vm = require("node:vm"), Module = require("node:module");
const root = path.join(__dirname, "..");
const wait = (ms = 5) => new Promise((r) => setTimeout(r, ms));
const EMPTY = { goal: "", next_step: "", plan: [], decisions: [], ruled_out: [], open_problems: [] };
const status = (folder, more = {}) => ({ enabled: true, paused: false, limited: false, limits: [], root: folder, name: folder, projects: ["/A", "/B"], source: "Claude Code", state: EMPTY, saved: 1, events: 1, sessions: 1, connect: [], accounts: [], recent: [], counts: { conversations: 1, messages: 1, replies: 0, actions: 0 }, ...more });
const target = (ready) => ({ targets: [{ id: "codex", title: "Codex", ready, problem: "Codex isn't signed in.", fix: "Run `codex login`.", limited: false }] });

function element() {
  const listeners = {};
  const e = {
    textContent: "", hidden: false, dataset: {}, value: "", returnValue: "", open: false, disabled: false, kids: [],
    classList: { toggle() {}, add() {} }, setAttribute() {}, append: (...k) => e.kids.push(...k), replaceChildren: (...k) => { e.kids = k; },
    reset() {}, get children() { return e.kids; }, remove() { e.parent.kids.splice(e.parent.kids.indexOf(e), 1); },
    insertBefore(n, at) { n.parent = e; e.kids.splice(at ? e.kids.indexOf(at) : e.kids.length, 0, n); }, showModal() { e.open = true; }, addEventListener: (name, f) => (listeners[name] ??= []).push(f),
    close(value) { if (!e.open) return; e.open = false; if (value !== undefined) e.returnValue = value; (listeners.close || []).splice(0).forEach((f) => f()); },
  };
  return e;
}
const words = (n) => (typeof n === "string" ? n : n.textContent + n.kids.map(words).join(""));

/** Start the panel as the window does. answer(name, params) stands in for Paceline. */
async function panel(answer) {
  const page = {}, calls = [], timers = [];
  const api = { call: async (name, params) => { calls.push([name, params]); return answer(name, params); } };
  const context = vm.createContext({
    console, Map, setInterval: (f, ms) => timers.push([f, ms]), window: { pywebview: { api }, addEventListener() {} },
    document: { hidden: false, getElementById: (id) => (page[id] ??= element()), createElement: () => element() },
  });
  vm.runInContext(fs.readFileSync(path.join(root, "src/paceline/panel/panel.js"), "utf8"), context);
  await wait();
  const ticks = async (n) => { for (let i = 0; i < n; i++) { timers.filter((t) => t[1] === 4000).forEach((t) => t[0]()); await wait(1); } };
  return { page, get: (id) => (page[id] ??= element()), ticks, sent: (name) => calls.filter((c) => c[0] === name).map((c) => c[1]) };
}

test("the panel keeps refreshing after a switch", async () => {
  const p = await panel((n) => (n === "status" ? status("/A") : n === "targets" ? target(true) : n === "switch" ? { switch: 1, root: "/A", title: "Codex", warnings: [] } : {}));
  p.page.targets.kids[0].kids[0].onclick();
  await wait();
  assert.equal(p.sent("open").length, 1);
  assert.deepEqual(p.sent("opened").map((a) => a.switch), [1], "so the panel can show the agent that was just opened");
  const before = p.sent("status").length;
  await p.ticks(3);
  assert.equal(p.sent("status").length, before + 3);
});

test("delete removes the project named in the question", async () => {
  const p = await panel(async (n, a) => { if (n === "status") { if (a.project === "/B") await wait(50); return status(a.project || "/A"); } return { targets: [] }; });
  p.page.projects.value = "/B";
  p.page.projects.onchange(); // B's status isn't back yet, so A is still on screen
  p.page.remove.onclick();
  await wait();
  assert.match(p.page["confirm-text"].textContent, /for \/A\./);
  p.page.confirm.close("yes");
  await wait(80);
  assert.deepEqual(p.sent("remove").map((a) => a.project), ["/A"]);
});

test("an agent that was fixed becomes available", async () => {
  let ready = false;
  const p = await panel((n) => (n === "status" ? status("/A") : target(ready)));
  assert.match(words(p.page.targets.kids[0]), /isn't signed in/);
  assert.deepEqual([p.page["targets-from"].textContent, p.page["targets-note"].textContent], ["You're in Claude Code now.", ""], "no preview to explain yet");
  ready = true;
  await p.ticks(9);
  assert.equal(words(p.page.targets.kids[0]), "CodexPreview", "two buttons, no problem");
  assert.match(p.page["targets-note"].textContent, /carries the short version/);
  const before = p.sent("targets").length;
  await p.ticks(20);
  assert.equal(p.sent("targets").length, before, "no more checks once everything is ready");
});

test("nothing else is asked for during a long import", async () => {
  let done, on = false;
  const p = await panel((n) => (n === "enable" ? new Promise((r) => { done = r; }) : n === "status" ? status("/A", { enabled: on, source: null }) : { targets: [] }));
  const before = p.sent("status").length;
  p.page.enable.onclick();
  await p.ticks(15);
  assert.equal(p.sent("status").length, before);
  assert.match(p.page.enable.textContent, /Importing/);
  on = true;
  done({ root: "/A" });
  await wait();
  assert.equal(p.page.on.hidden, false);
});

test("a passing connection problem doesn't stay on screen", async () => {
  let broken = true;
  const p = await panel((n) => (n === "status" ? (broken ? { error: "No answer", fix: "" } : status("/A")) : { targets: [] }));
  assert.deepEqual([p.page.problem.hidden, p.page.problem.dataset.kind], [false, ""]);
  broken = false;
  await p.ticks(1);
  assert.equal(p.page.problem.hidden, true);
});

test("agents are checked again when the first check failed", async () => {
  let broken = true;
  const p = await panel((n) => (n === "status" ? status("/A") : broken ? { error: "No answer", fix: "" } : target(true)));
  assert.equal(p.page.problem.hidden, false);
  broken = false;
  await p.ticks(8);
  assert.equal(p.page.problem.hidden, true);
  assert.equal(words(p.page.targets.kids[0]), "CodexPreview");
});

test("a paused project says so at the top, with a way to record again", async () => {
  let paused = true;
  const p = await panel((n, a) => { if (n === "pause") paused = a.on; return n === "status" ? status("/A", { paused }) : { targets: [] }; });
  assert.equal(p.page.paused.hidden, false);
  p.page.resume.onclick();
  await wait();
  assert.deepEqual(p.sent("pause").map((a) => [a.project, a.on]), [["/A", false]]);
  assert.equal(p.page.paused.hidden, true);
  p.page.pause.onclick();
  await wait();
  assert.deepEqual([p.sent("pause").at(-1).on, p.page.paused.hidden], [true, false]);
});

test("a switch that opened with a warning isn't shown as all clear", async () => {
  const p = await panel((n) => (n === "status" ? status("/A", { paused: true }) : n === "targets" ? target(true) : n === "switch" ? { switch: 1, root: "/A", title: "Codex", warnings: ["Recording is paused, so work since 22:03 wasn't carried over."] } : {}));
  p.page.targets.kids[0].kids[0].onclick();
  await wait();
  assert.deepEqual([p.page.problem.dataset.kind, /wasn't carried over/.test(words(p.page["problem-fix"]))], ["warn", true]);
});

test("the extension reports a limit once, for the right project, and only while someone is looking", async () => {
  const requests = [], shown = [], posted = [], polls = [];
  let editor = "/A", focused = false, view;
  const folder = (f) => ({ uri: { scheme: "file", fsPath: f } });
  const reply = ({ name, params }) => (name === "status" ? status(params.project, { limited: true, limits: [{ harness: "claude", profile_id: 1, resets_at: 9, ts: 1 }] }) : name === "targets" ? target(true) : { html: "<p>" });
  const code = {
    workspace: { getConfiguration: () => ({ get: () => "/bin/paceline" }), workspaceFolders: [folder("/A"), folder("/B")], getWorkspaceFolder: () => folder(editor), onDidChangeWorkspaceFolders() {} },
    window: {
      state: { get focused() { return focused; } }, activeTextEditor: { document: { uri: {} } }, createStatusBarItem: () => ({ show() {}, hide() {} }), onDidChangeWindowState: (f) => polls.push(f),
      registerWebviewViewProvider: (_, p) => { view = p; }, showWarningMessage: async (text) => { shown.push(text); editor = "/B"; return "Continue in Codex"; },
    },
    commands: { registerCommand() {}, executeCommand: async () => {} }, StatusBarAlignment: { Right: 1 },
  };
  const child_process = { execFile: (_, args, options, done) => ({ stdin: { on() {}, end: (text) => { const r = JSON.parse(text); requests.push(r); done(null, JSON.stringify(reply(r))); } } }) };
  const load = Module._load, every = global.setInterval;
  Module._load = (name, ...rest) => ({ vscode: code, child_process }[name] || load(name, ...rest));
  global.setInterval = () => 0;
  try {
    const seen = {};
    require(path.join(root, "vscode/extension.js")).activate({ subscriptions: [], globalState: { get: (k, or) => seen[k] ?? or, update: async (k, v) => { seen[k] = v; } } });
    await view.resolveWebviewView({ onDidDispose() {}, webview: { onDidReceiveMessage() {}, postMessage: (m) => posted.push(m) } });
    await wait();
    assert.deepEqual([shown.length, requests.some((r) => r.params.editor)], [0, false], "nobody is looking, so the desktop notification has to do it");
    focused = true;
    polls[0]({ focused: true });
    await wait(20);
    editor = "/A";
    polls[0]({ focused: true });
    await wait(20);
    assert.equal(shown.length, 1);
    assert.deepEqual(posted.map((m) => [m.command, m.target, m.project]), [["switch", "codex", "/A"]], "not the folder that became active meanwhile");
  } finally {
    Module._load = load;
    global.setInterval = every;
  }
});

test("connecting shows the changes first, and does nothing without a yes", async () => {
  const p = await panel((n) => (n === "status" ? status("/A", { connect: ["Codex"] }) : n === "setup_plan" ? { changes: ["Codex: add 2 hooks"] } : n === "setup" ? { failed: [], trust_codex: true } : { targets: [] }));
  assert.equal(p.page.connect.hidden, false);
  p.page["connect-go"].onclick();
  await wait();
  assert.match(p.page["confirm-text"].textContent, /• Codex: add 2 hooks/);
  p.page.confirm.close("cancel");
  await wait();
  assert.equal(p.sent("setup").length, 0);
  p.page["connect-go"].onclick();
  await wait();
  p.page.confirm.close("yes");
  await wait();
  assert.equal(p.sent("setup").length, 1);
  assert.match(words(p.page["problem-fix"]), /\/hooks/);
});

test("new entries appear above the one being read, which stays in place", async () => {
  const entry = (id) => ({ id, ts: 1, who: "You", icon: "you", text: `message ${id}`, saved: `message ${id} in full`, cut: false });
  let recent = [entry(2), entry(1)];
  const p = await panel((n) => (n === "status" ? status("/A", { recent }) : { targets: [] }));
  const reading = p.page.recent.kids[0];
  assert.match(words(reading), /Youmessage 2message 2 in full|You.*message 2/);
  recent = [entry(3), entry(2)];
  await p.ticks(1);
  assert.deepEqual(p.page.recent.kids.map((k) => k.dataset.id), ["3", "2"]);
  assert.equal(p.page.recent.kids[1], reading, "the same element, so it keeps focus and stays open");
});

test("an account is added, then signed in to", async () => {
  const p = await panel((n) => (n === "status" ? status("/A") : n === "add_account" ? { id: "claude:work", title: "Claude Code (work)" } : { targets: [] }));
  p.page.add.onclick();
  p.get("account-agent").value = "claude";
  p.get("account-name").value = " work ";
  p.page.account.close("add");
  await wait();
  assert.deepEqual(p.sent("add_account").map((a) => [a.agent, a.name]), [["claude", "work"]]);
  assert.deepEqual(p.sent("open").map((a) => a.login), ["claude:work"]);
});

test("a switch that opened in a tab can be opened in a terminal instead", async () => {
  const p = await panel((n, a) => (n === "status" ? status("/A") : n === "targets" ? target(true) : n === "switch" ? { switch: 1, root: "/A", title: "Codex", harness: "codex", session: "s1", note: "Codex has it all.", warnings: [] } : n === "open" ? { opened: true, tab: !a.terminal } : {}));
  p.page.targets.kids[0].kids[0].onclick();
  await wait();
  assert.match(p.page["problem-text"].textContent, /open in a new tab/);
  assert.equal(p.page.problem.dataset.kind, "done", "what worked isn't shown as a problem");
  assert.match(words(p.page["problem-fix"]), /^Codex has it all\.$/);
  p.page["problem-more"].onclick();
  await wait();
  assert.deepEqual(p.sent("open").map((a) => [a.session, a.terminal]), [["s1", false], ["s1", true]]);
  assert.match(p.page["problem-text"].textContent, /open in a terminal/);
  assert.equal(p.page["problem-more"].hidden, true);
});

test("the extension opens a switch in the agent's own tab, or a terminal when it can't", async () => {
  const ran = [], typed = [], replies = [];
  let installed = true, choice = "extension", broken = false, view, receive;
  const home = fs.realpathSync(require("node:os").tmpdir());
  const code = {
    workspace: { getConfiguration: () => ({ get: (k) => ({ path: "/bin/pace line", openIn: choice }[k]) }), workspaceFolders: [{ uri: { scheme: "file", fsPath: home } }], onDidChangeWorkspaceFolders() {} },
    window: { state: { focused: false }, createStatusBarItem: () => ({ show() {}, hide() {} }), onDidChangeWindowState() {}, registerWebviewViewProvider: (_, p) => { view = p; }, createTerminal: () => ({ show() {}, sendText: (s) => typed.push(s) }) },
    commands: { registerCommand() {}, executeCommand: async (...a) => { if (broken) throw new Error("gone"); ran.push(a); } }, StatusBarAlignment: { Right: 1 },
    extensions: { getExtension: () => installed || undefined }, Uri: { from: (u) => `${u.scheme}://${u.authority}${u.path}` },
  };
  const child_process = { execFile: (_, args, options, done) => ({ stdin: { on() {}, end: () => done(null, "{}") } }) };
  const load = Module._load, every = global.setInterval, file = path.join(root, "vscode/extension.js");
  Module._load = (name, ...rest) => ({ vscode: code, child_process }[name] || load(name, ...rest));
  global.setInterval = () => 0;
  delete require.cache[file];
  try {
    require(file).activate({ subscriptions: [], globalState: { get: (k, or) => or, update: async () => {} } });
    await view.resolveWebviewView({ onDidDispose() {}, webview: { onDidReceiveMessage: (f) => { receive = f; }, postMessage: (m) => replies.push(m.result) } });
    const open = (more) => receive({ id: 1, name: "open", params: { switch: 7, root: home, title: "Codex", harness: "codex", session: "abc-1", ...more } });
    await open();
    await open({ harness: "claude" });
    assert.deepEqual(ran, [["vscode.openWith", "openai-codex://route/local/abc-1", "chatgpt.conversationEditor"], ["claude-vscode.primaryEditor.open", "abc-1"]]);
    assert.deepEqual([replies.every((r) => r.tab), typed.length], [true, 0]);
    for (const more of [{ session: "" }, { terminal: true }, { root: "/elsewhere" }, { harness: "antigravity" }]) await open(more);
    installed = false; await open(); installed = true;
    choice = "terminal"; await open(); choice = "extension";
    broken = true; await open();
    assert.deepEqual([ran.length, typed], [2, Array(7).fill("'/bin/pace line' open 7")]);
    await open({ login: "claude:work" });
    assert.equal(typed.at(-1), "'/bin/pace line' login claude:work");
    await open({ login: "claude; rm -rf ~" });
    assert.match(replies.at(-1).error, /isn't valid/);
    assert.equal(typed.length, 8);
  } finally {
    Module._load = load;
    global.setInterval = every;
  }
});
