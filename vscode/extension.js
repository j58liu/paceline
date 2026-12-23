"use strict";
// Hosts the panel that ships with the paceline command, adds a status bar item, and offers a switch at a usage limit.
const vscode = require("vscode");
const { execFile } = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");

const VERSION = require("./package.json").version;
const NAMES = { claude: "Claude Code", codex: "Codex", antigravity: "Antigravity" };
// The paceline command comes with the extension, so both are always the same version.
const WHEEL = path.join(__dirname, "dist", `paceline-${VERSION}-py3-none-any.whl`);
const UV = process.platform === "win32" ? 'powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"' : "curl -LsSf https://astral.sh/uv/install.sh | sh";
// How to show one conversation in each agent's own extension. Codex's way isn't documented, so a terminal is always offered too.
const CHATS = {
  claude: { extension: "anthropic.claude-code", open: (id) => vscode.commands.executeCommand("claude-vscode.primaryEditor.open", id) },
  codex: { extension: "openai.chatgpt", open: (id) => vscode.commands.executeCommand("vscode.openWith", vscode.Uri.from({ scheme: "openai-codex", authority: "route", path: `/local/${id}` }), "chatgpt.conversationEditor") },
};
let view = null, bar = null, context = null;

/** Editors started from the Dock don't share the shell's PATH, so look in the usual places too. */
function find(command) {
  const name = process.platform === "win32" ? `${command}.exe` : command;
  const folders = [...(process.env.PATH || "").split(path.delimiter), path.join(os.homedir(), ".local", "bin"), "/opt/homebrew/bin", "/usr/local/bin"];
  return folders.filter(path.isAbsolute).map((f) => path.join(f, name)).find((f) => fs.existsSync(f)) || null;
}

function program() { return vscode.workspace.getConfiguration("paceline").get("path") || find("paceline"); }

function folder() {
  const active = vscode.window.activeTextEditor && vscode.workspace.getWorkspaceFolder(vscode.window.activeTextEditor.document.uri);
  const chosen = active || (vscode.workspace.workspaceFolders || [])[0];
  return chosen && chosen.uri.scheme === "file" ? chosen.uri.fsPath : null;
}

/** Ask paceline for something. The request goes through standard input, so nothing in it can be read as a command. */
function call(name, params = {}) {
  // ponytail: one short process per request, a long-lived one if 0.2 s per refresh ever matters
  return new Promise((resolve) => {
    const exe = program(), project = params.project || folder();
    if (!exe) return resolve({ error: "Paceline isn't installed.", fix: "Install it here. It runs on this computer only.", button: "Install Paceline" });
    const child = execFile(exe, ["call"], { cwd: project || os.homedir(), timeout: name === "enable" ? 900000 : 120000, maxBuffer: 64 * 1024 * 1024 }, (error, out) => {
      try { resolve(JSON.parse(out)); } catch { resolve({ error: "Paceline didn't respond.", fix: "Try again, or run `paceline status` in a terminal to see why." }); }
    });
    child.stdin.on("error", () => {});
    child.stdin.end(JSON.stringify({ name, params: { ...params, project } }));
  });
}

function terminal(name, cwd, args) {
  const exe = program();
  const quoted = process.platform === "win32" ? `& "${exe}"` : `'${exe.replace(/'/g, "'\\''")}'`;
  const t = vscode.window.createTerminal({ name, cwd });
  t.show();
  t.sendText(`${quoted} ${args}`);
  return { opened: true };
}

/** Show a prepared session in the agent's own extension if it has one, or else in a terminal. */
async function open(p) {
  if (p.login) return /^[a-z]+(:[\w-]{1,30})?$/.test(p.login) ? terminal("Sign in", folder() || os.homedir(), `login ${p.login}`) : { error: "That account name isn't valid.", fix: "" };
  const chat = CHATS[p.harness], first = (vscode.workspace.workspaceFolders || [])[0], settings = (name) => vscode.workspace.getConfiguration(name);
  // Those extensions only show conversations that belong to the folder that is open.
  const here = first && first.uri.scheme === "file" && real(first.uri.fsPath) === real(p.root);
  if (chat && here && !p.terminal && /^[\w-]+$/.test(p.session || "") && vscode.extensions.getExtension(chat.extension)
      && settings("paceline").get("openIn") !== "terminal" && !(p.harness === "claude" && settings("claudeCode").get("useTerminal"))) {
    try { await chat.open(p.session); return { opened: true, tab: true }; } catch { /* that extension changed: use the terminal */ }
  }
  return terminal(p.title, p.root, `open ${Number(p.switch)}`);
}

function real(f) { try { return fs.realpathSync(f); } catch { return f; } }

/** Install or update the command that came with this extension. */
async function install() {
  const uv = find("uv");
  if (!uv) {
    const t = vscode.window.createTerminal({ name: "Install uv" });
    t.show();
    t.sendText(UV, false); // typed but not run, so the person decides
    return { error: "One free tool is needed first: uv.", fix: `It installs Paceline and keeps it separate from your other software. Its official install command is typed in the terminal below. Press Enter there, wait until it finishes, then choose Install again.`, button: "Install Paceline" };
  }
  const failed = await vscode.window.withProgress({ location: vscode.ProgressLocation.Notification, title: "Installing Paceline…" }, () => new Promise((done) =>
    execFile(uv, ["tool", "install", "--force", "--reinstall-package", "paceline", WHEEL], { timeout: 600000 }, (e, out, err) => done(e && (String(err).trim().split("\n").pop() || e.message)))));
  return failed ? { error: "Paceline couldn't be installed.", fix: failed, button: "Try again" } : null;
}

// --- panel

const provider = {
  async resolveWebviewView(v) {
    view = v;
    v.onDidDispose(() => { view = null; });
    v.webview.options = { enableScripts: true, localResourceRoots: [] };
    v.webview.onDidReceiveMessage(async ({ id, name, params }) => {
      if (name === "retry") return load(v);
      if (name === "install") { const page = await install(); poll(); return page ? void (v.webview.html = trouble(page)) : load(v); }
      const result = name === "open" ? await open(params) : await call(name, params);
      v.webview.postMessage({ reply: id, result });
      if (["enable", "pause", "remove"].includes(name)) poll();
    });
    await load(v);
  },
};

async function load(v) {
  let page = folder() ? await call("panel") : { error: "No folder is open.", fix: "Open a project folder to use Paceline." };
  if (page.html && (page.version || "0").localeCompare(VERSION, "en", { numeric: true }) < 0 && fs.existsSync(WHEEL))
    page = { error: "Paceline has an update.", fix: "Update the part that runs on this computer, so it matches this extension. Nothing you recorded changes.", button: "Update Paceline" };
  v.webview.html = page.html || trouble(page);
}

function trouble({ error, fix, button }) {
  const safe = (s) => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/`([^`]*)`/g, "<code>$1</code>");
  const nonce = require("crypto").randomBytes(16).toString("base64");
  return `<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Paceline</title>
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'nonce-${nonce}'; script-src 'nonce-${nonce}'">
<style nonce="${nonce}">body{padding:16px;line-height:1.5;overflow-wrap:anywhere}button{min-height:32px;padding:5px 14px;border:0;border-radius:4px;background:var(--vscode-button-background);color:var(--vscode-button-foreground);font:inherit}</style></head>
<body><main><h1>Paceline</h1><p role="alert"><strong>${safe(error)}</strong></p><p>${safe(fix)}</p><button type="button">${button || "Try again"}</button></main>
<script nonce="${nonce}">const a=acquireVsCodeApi();document.querySelector("button").onclick=(e)=>{e.target.disabled=true;a.postMessage({name:"${button ? "install" : "retry"}"})}</script></body></html>`;
}

async function showPanel() {
  await vscode.commands.executeCommand("paceline.panel.focus");
}

/** Hand the switch to the panel, so confirmation, progress and errors look the same wherever it starts. */
async function inPanel(command, target, project) {
  const fresh = !view;
  await showPanel();
  for (let i = 0; i < 50 && !view; i++) await new Promise((r) => setTimeout(r, 100));
  if (fresh) await new Promise((r) => setTimeout(r, 1500)); // let a panel that just opened finish loading
  if (view) view.webview.postMessage({ command, target: target.id, title: target.title, project });
}

async function pickAgent() {
  const project = folder();
  if (!project) return vscode.window.showInformationMessage("Open a project folder to use Paceline.");
  const reply = await call("targets", { project });
  if (reply.error) return showPanel();
  const picked = await vscode.window.showQuickPick(
    reply.targets.map((t) => ({ label: t.title, description: t.ready ? (t.limited ? "at its usage limit" : "ready") : t.problem, detail: t.ready ? undefined : t.fix.replace(/`/g, ""), target: t })),
    { title: "Continue in", placeHolder: "Choose an agent. It gets everything saved so far." });
  if (picked && picked.target.ready) inPanel("switch", picked.target, project);
}

// --- status bar and usage limits

async function poll() {
  const project = folder();
  if (!project || !program()) return bar.hide();
  // Telling Paceline that someone is looking at this project stops it from also showing a desktop notification.
  const editor = vscode.window.state.focused;
  const s = await call("status", { project, editor });
  if (s.error) return bar.hide();
  const limit = s.enabled && !s.paused && s.limited && s.limits[0];
  const [icon, words] = !s.enabled ? ["circle-outline", "Not recording"] : s.paused ? ["debug-pause", "Paused"] : limit ? ["warning", "Limit reached"] : ["record", "Recording"];
  bar.text = `$(${icon}) Paceline: ${words}`;
  bar.tooltip = `${words}. Select to open Paceline.`;
  bar.accessibilityInformation = { label: `Paceline: ${words}` };
  bar.show();
  if (limit && editor) announce(limit, s.root);
}

async function announce(limit, project) {
  const mark = `${limit.profile_id}:${limit.resets_at || Math.floor(limit.ts)}`, seen = context.globalState.get("announced", []);
  if (seen.includes(mark)) return;
  await context.globalState.update("announced", [...seen, mark].slice(-20));
  const { targets = [] } = await call("targets", { project });
  const ready = targets.filter((t) => t.ready && !t.limited).slice(0, 2);
  const words = ready.map((t) => `Continue in ${t.title}`);
  const chosen = await vscode.window.showWarningMessage(`${NAMES[limit.harness]} reached its usage limit. Your context is saved.`, ...words, "Show Paceline");
  if (chosen === "Show Paceline") showPanel();
  else if (chosen) inPanel("switch", ready[words.indexOf(chosen)], project);
}

function activate(c) {
  context = c;
  bar = vscode.window.createStatusBarItem("paceline.status", vscode.StatusBarAlignment.Right, 90);
  bar.name = "Paceline";
  bar.command = "paceline.open";
  const timer = setInterval(() => { if (vscode.window.state.focused) poll(); }, 10000);
  c.subscriptions.push(bar, { dispose: () => clearInterval(timer) },
    vscode.window.registerWebviewViewProvider("paceline.panel", provider, { webviewOptions: { retainContextWhenHidden: true } }),
    vscode.commands.registerCommand("paceline.open", showPanel), vscode.commands.registerCommand("paceline.switch", pickAgent),
    vscode.window.onDidChangeWindowState((s) => { if (s.focused) poll(); }),
    vscode.workspace.onDidChangeWorkspaceFolders(() => { if (view) load(view); poll(); }));
  poll();
  return { call, poll, state: () => ({ bar: bar.text, hasView: !!view }) }; // used by the tests
}

module.exports = { activate, deactivate() {} };
