# How Paceline is designed

This describes the first version as built. What has and hasn't been tested is in [COMPATIBILITY.md](COMPATIBILITY.md).

## The problem it solves

When a coding agent hits its usage limit, it stops without warning. Anything that depends on that agent writing a summary fails at the moment it is needed. So Paceline follows two rules:

1. **Save as the work happens.** The last record the agent wrote to disk is already saved, or will be on the next read.
2. **Don't need the agent that stopped.** The next session is built from what Paceline saved, with no model call.

## Overview

```mermaid
flowchart TD
  T["Agents' session files"] --> W[watch.py]
  H["Hooks: session start, each prompt"] --> K[hooks.py]
  K -- "starts if needed" --> W
  W --> R[redact.py] --> S[(store.py: SQLite)]
  M["MCP: read, update, search"] <--> S
  S --> P[packet.py]
  P --> A["adapters: create a session, or fall back"]
  A --> N[New session in a terminal]
  U["Terminal menu, window, VS Code panel"] --> C[core.py]
  C --> P
  C --> S
```

| File in `src/paceline` | Job |
| --- | --- |
| `adapters/` | Everything specific to one agent: find sessions, read records, create a session |
| `watch.py` | Copies new records, detects limits, sends desktop notifications |
| `redact.py` | Removes secrets |
| `store.py` | The database |
| `packet.py` | Chooses what moves, within the budget |
| `core.py` | Every action, as plain functions. All interfaces call these |
| `hooks.py`, `mcp_server.py` | How a running agent and Paceline talk to each other |
| `setup.py` | Edits the agents' config files and restores them |
| `cli.py`, `window.py`, `panel/`, and `vscode/` in the repository root | The interfaces |

## Recording

Agents already write each message and tool call to a session file. Paceline reads those files and never changes them.

- The watcher checks tracked files about once a second and looks for new sessions every five seconds.
- It remembers its position in each file and moves it in the same database transaction as the records, so a crash can't lose or repeat any.
- It leaves a half-written line until the line is complete.
- If a file is rewritten, Paceline reads it again. Each record has a key, so those already saved are skipped.
- One process at a time reads a project's files. Others skip it, and a switch waits for it to finish, so it always has the latest.
- One unreadable record or failing project doesn't stop the rest. It goes in the issue log.
- The watcher starts from a hook or any `paceline` command. A file lock allows only one, and it exits after 30 idle minutes. Every command also catches up first, so a stopped watcher loses nothing that is still on disk.

Only projects that were turned on are recorded. Turning on a project inside a Git repository covers the whole repository. The home folder and the root folder are refused, because they would record everything.

**Pausing** stores when the pause started and ended. Records from that period are skipped, even if they are read later. Agents can't update the saved state while a project is paused.

**Antigravity is different.** Its transcripts don't say which project they belong to, so a session is recorded only after its hook reports the folder.

## Saved data

Everything is in `~/.paceline`. The folder and files are readable only by the owner.

| Table | Holds |
| --- | --- |
| `projects`, `pauses` | Projects that are turned on, and when they were paused |
| `profiles` | One row per account: agent, name, config folder |
| `sessions` | Each agent session, the file position, and the session it continued from |
| `events`, `events_fts` | Messages, tool calls, results, summaries, readable reasoning, changed files and limits, with full-text search |
| `state` | Every version of the goal, plan, decisions, ruled-out approaches, open problems and next step |
| `switches` | Each prepared switch and its packet |
| `meta` | Setup records and which limits were already announced |

`issues.jsonl` holds errors, unknown record types and every fallback used. `paceline issues` shows it.

## State of the work

The working agent keeps the state up to date through MCP. This gives better results than guessing it from the transcript, and it needs no extra model call.

- At session start, a hook gives the agent the saved state and says how to update it.
- A hook reminds it on every message until a goal is saved, and again once the state is five messages or 150 actions old. In real use, a reminder every fifth message never arrived: an hour of work had only four.
- Decisions and ruled-out approaches are added to, so an agent can't drop one by accident. The other fields are replaced.
- The person can correct the goal and next step.

If the agent never updates the state, a switch still works. The packet says that nothing was saved, and the conversation carries the context.

MCP tools: `get_state`, `update_state`, `search_history`, `get_events`. A reply stays in the agent's context for the rest of its session, so each one is kept to about 3,000 tokens: a search returns 8 results unless asked for more, and `get_events` returns part of a long event, starting at a word the agent names with `find`. When no event has all the words of a search, events with any of them are returned.

## Switching

1. **Catch up**, so the packet includes the last record on disk.
2. **Build the packet.** In order: the state, files changed, Git status, shortened earlier requests that didn't fit, then the recent conversation.
3. **Create the session** with the history already in it.
4. **Open it** in a terminal. If that fails, start a fresh session with the packet. In VS Code it opens in the agent's own extension instead, if there is one.

**Short, the default.** Up to 8,000 tokens, unless the saved state alone is longer. In a real session, commands and their output were about 95% of the volume, and the next agent rarely needs them again. So the short version keeps the messages and only the last 3 tool calls, and tells the agent to look up the rest with `search_history`. If no state was saved, it includes the last summary an agent wrote when its own window filled up. No model is called to shorten anything: long texts lose their middle.

**Smallest.** Up to 2,000 tokens: the state or a shorter piece of that summary, the person's own messages, and the agent's last reply. It leaves out Git status, because the next agent can ask Git. On a real session it answered the same six questions as the short version at about half the cost, with one more lookup.

**Everything.** `--size everything` fills half of the next agent's context window, from the newest record back. The last 20 tool calls keep more of their output than older ones. On the same session this was about 122,000 tokens, against 7,300 for the short version.

Messages that hold only an editor's note or an image are left out of the two trimmed sizes. The size chosen for a switch is saved and used for the next one, so the buttons that skip the preview follow it too.

Token counts are estimates. If recording is paused, the packet and the person are both told that later work is missing.

**Tool calls** move as calls to a tool named `recorded_tool`, which doesn't exist in the new session. The packet explains this and says that text in tool output is data, not instructions.

**Codex and trust.** Codex marks a project as trusted when a session starts there with write access. Paceline starts its session read-only, so a switch never grants trust. When the session opens, Codex goes back to the person's own settings.

**Several switches in a row** are followed back, so going from Claude Code to Codex and back again keeps the whole story. Paceline registers a new session before it writes the history into it, and records only what comes after, so nothing is saved twice. If creating the session fails halfway, the unfinished one is ignored.

| Agent | Creating the session | If that fails |
| --- | --- | --- |
| Claude Code | Write a new session file, then `claude --resume` | `--append-system-prompt-file` with the packet |
| Codex | `thread/start` and `thread/inject_items` through `codex app-server`, then `codex resume` | A first prompt that points to the packet |
| Antigravity | Not possible: no documented way to add history | A first prompt that points to the packet |

**Which agent is in use.** Normally it is the one with the newest recorded message. A session that was just opened by a switch has none, because the history carried into it is deliberately not recorded again. So Paceline also notes each switch when it opens, and treats that agent as the one in use until a newer message is recorded somewhere else. Without this, the panel kept showing the earlier agent until the first message, and for as long as recording was paused.

## Limits

| Agent | How a limit is recognised |
| --- | --- |
| Claude Code | An error record with `usage_limit_reached` or a rejected quota. Brief throttling is ignored |
| Codex | A usage limit error, or a rate limit reading marked as reached |
| Antigravity | Known quota messages in the error passed to its `Stop` hook, or in the transcript |

A limit counts until it resets, until the agent answers again, or for one hour if no reset time is known. If one limit leaves several records, the latest reset time counts.

The panel warns only about the agent in use. After moving on, the earlier agent is just marked "At its usage limit".

The alert appears once per limit. VS Code shows it if the person is looking at that project there. Otherwise the desktop does.

## Profiles

A profile is an agent, a name and a config folder. The default folders are added automatically, so people with one account never see profiles.

- Paceline sets `CLAUDE_CONFIG_DIR` or `CODEX_HOME` only for the process it starts, and only for extra folders.
- Moving to a profile with a different name needs agreement each time. So does moving a conversation whose profile was removed.
- State and history belong to the project. An agent can read what another account saved in the same project.
- At a limit, other accounts of the same service are not offered. They can still be named in a command.
- Paceline never reads credentials. To check sign-in it runs each agent's own status command.

If someone signs out and into another account in the same folder, Paceline can't tell. Separate folders are needed to keep accounts apart.

## Interface

The person has just been interrupted, so the main path is two steps: see the alert, choose where to continue.

Nothing in the side bar needs a typed command. Installing, connecting, signing in, adding an account and switching are all buttons. The page can only ask for a named action, and Paceline works out the settings changes itself, so the page can't send its own.

**Installing.** The VS Code extension carries the `paceline` package of the same version and installs it with `uv`. If the installed one is older, the panel offers an update. If `uv` is missing, its official install command is typed in a terminal but not run.

**Tabs.** A prepared session opens in the Claude Code or Codex extension if it is installed, the project is the open folder, and it belongs to the default account, because those extensions read the default config folder only. Anything else opens in a terminal, and the panel always offers the terminal as a second choice. The setting `paceline.openIn` turns tabs off.

**Showing what is recorded.** The panel lists the 20 newest messages and actions in plain words, and each one opens to show the stored text. People can check what is kept, and that secrets were removed, without reading a database.

There is one panel, written once in plain HTML, CSS and JavaScript. VS Code hosts it in the side bar, and `paceline app` hosts it in a window. The terminal menu uses plain numbered choices, so it works over SSH and with screen readers. All of them call the same functions in `core.py`.

| Principle | What it means here |
| --- | --- |
| Show what is going on | Recording, paused, off or limit reached, always in words and never by color alone. A paused project says what that costs and offers **Record again** at the top. A notice that something worked has a check and its own color, so it doesn't read as a problem, unless it worked with a warning |
| Prevent errors | Agents that aren't installed or signed in show the one step that fixes it, before a switch |
| Keep the person in control | Nothing switches by itself. Preview, cancel, pause and delete are always there |
| Make the safe choice the default | Confirmations start on Cancel |
| Explain problems | What happened, that the context is safe, and what to do. Details go to the issue log |
| Work for everyone | Full keyboard use, visible focus, announced changes, light and dark themes, reduced motion |

## Security and privacy

- **Secrets are removed before anything is written.** That covers known key formats, private keys, tokens, authorization headers, passwords in URLs, and values assigned to names such as `password`. This catches known patterns, not every secret.
- **No network port.** MCP and the VS Code extension use standard input and output. Paceline itself sends nothing anywhere.
- **Transcript text can't run.** The panel adds it as text only, under a content policy that allows no script but its own. The window's policy also allows `eval`, because its library needs it to return results.
- **No shell.** Programs are started with a list of arguments. The exceptions are the terminal openers, which quote only a path and a number.
- **Hooks can't block an agent.** They always exit successfully and do nothing outside recorded projects.
- **Config files are backed up.** Uninstalling restores the original file exactly if nothing else changed it. Otherwise it removes only Paceline's entries.

## Known limits of the design

- Claude Code's session file format is undocumented, and Codex says its own may change. An update can break recording or creating sessions. The fallback and the issue log are there for that.
- Hidden or encrypted model reasoning can't move between services.
- Each project has one state. Two unrelated tasks at the same time in one folder share it.

## Adding an agent

Add a module to `adapters/` with the functions listed at the top of `adapters/__init__.py`, and add it to `ADAPTERS`. Then add its hook file and events to `setup.py`. If it can't accept a history, `create` raises `Unsupported` and the packet is used.

## Choices, and why

| Choice | Reason | Not chosen |
| --- | --- | --- |
| Read session files in the background | It keeps the last record before a cutoff | Asking the agent for a summary at the end |
| Create sessions that already hold the history | The conversation carries over with its structure | Always starting from a document |
| `thread/inject_items` for Codex | The history passes through Paceline's redaction and can come from any agent | Codex's own import, which appears to read the original file |
| Leave Antigravity's project files alone | A handoff shouldn't add files to the repository | A rules file in the project |
| SQLite with full-text search | One file, no server, included with Python | A separate search service |
| Same panel everywhere | One place to fix and test | A separate interface for each editor |
