# Paceline

**Rotate your AI coding agents without losing pace.**

In a cycling paceline, riders take turns at the front. When the leader tires, they peel off, the next rider takes over, and the group never slows down. Paceline does that for AI coding agents: when Claude Code hits its usage limit, Codex or Antigravity takes the front with the same context, and the work keeps moving.

> **Status:** first version, tested on macOS only. Switching between Claude Code and Codex works. Antigravity is built from its documentation and hasn't been tested with a signed-in account. See [what has been tested](docs/COMPATIBILITY.md).

## The problem

You hit the limit in one agent. You open another on a different subscription, and it knows nothing: not the goal, not the plan, not the three approaches you already ruled out. A `handoff.md` helps, but it is usually stale, and it can't be written at the moment you need it most, because the agent that would write it was just cut off.

Paceline records what happens in each agent *while it happens*, keeps a short summary of the work, and rebuilds that context in whichever agent you switch to.

## Get started

You need at least two of Claude Code, Codex and the Antigravity CLI.

### In VS Code

The extension isn't in the marketplace yet, so build it once from a copy of this repository. This needs [uv](https://docs.astral.sh/uv/) and Node.

```sh
cd vscode
npx @vscode/vsce package --no-dependencies
```

In the Extensions view, choose **… > Install from VSIX** and pick `vscode/paceline-0.5.1.vsix`. Everything after that is a button in the Paceline side bar:

1. **Install Paceline**
2. **Connect…** shows each change to your agents' settings and asks first
3. **Start recording this project**

### In a terminal

You need [uv](https://docs.astral.sh/uv/).

```sh
uv tool install git+https://github.com/j58liu/paceline
paceline setup            # connects Paceline to your agents, and shows every change first
cd your-project
paceline init             # starts recording this project and imports its earlier sessions
```

If you use Codex, do one more thing: open it, type `/hooks`, and trust Paceline's two hooks. Codex skips new hooks until you do.

Then work as usual. Only projects you turn on are recorded. To see what is being saved, look at **Recorded just now** in the side bar or window, or run `paceline status`.

## Switch agents

When an agent reaches its limit, Paceline tells you and offers the others. It never switches by itself.

| Where you work | What to use |
| --- | --- |
| VS Code | Choose **Continue in Codex** in the notification, or choose an agent in the Paceline side bar |
| Any other editor | `paceline app` opens the same panel in its own window |
| Terminal or remote | `paceline` opens a menu, or run `paceline switch codex` |

The new session opens in a terminal. In VS Code it opens in a tab of the Claude Code or Codex extension if you have it. Type "continue" to carry on. To see what will move before you switch, use **Preview** in the panel or run `paceline preview codex`.

A switch carries a short version, usually under 8,000 tokens: the goal and decisions, the conversation, and the last few actions. The next agent looks up anything else in Paceline when it needs it. You can change how much is carried in the preview, or with `--size`:

| Size | What moves | Tokens |
| --- | --- | --- |
| `smallest` | The goal and decisions, your own messages and the last reply | About 2,000 |
| `short` | Also the agent's replies and the last few actions | Up to 8,000 |
| `everything` | Also earlier commands and their output, as much as fits in half of the next agent's window | Often over 100,000 |

Paceline remembers the size you chose and uses it next time.

If the saved goal or next step is wrong, correct it in the preview or with `paceline edit`.

## How it works

```mermaid
flowchart LR
  A["The agent you're using"] -- "session files" --> W["Watcher: removes secrets"]
  W --> D[("History and saved state")]
  A <-- "read, update, search (MCP)" --> D
  D --> P["Context packet"]
  P -- "new session" --> N["The agent you switch to"]
```

- **It records continuously.** A background process copies new records from each agent's own session files, so nothing depends on a final summary being written.
- **It keeps the state of the work.** Goal, plan, decisions and why, ruled-out approaches, open problems and next step. The agent you are working with updates it through a local MCP server. Paceline makes no model calls of its own.
- **It rebuilds the context.** The packet holds the state, the files changed, Git status and the recent conversation. The next agent can search the rest.

| Agent | What is recorded | How a switch arrives |
| --- | --- | --- |
| Claude Code | Session files | A new session that already holds the conversation |
| Codex | Session files | A new session that already holds the conversation. It isn't shown on screen, but Codex has it |
| Antigravity CLI | Transcripts, once its hooks report them | A new session that starts by reading the packet |

If a prepared session can't be created or opened, Paceline starts a fresh one with the packet instead.

## More than one account

Give each extra account a name. Choose **Add another account** in the side bar or the `paceline` menu, or run:

```sh
paceline profile add claude work
```

Paceline makes a separate config folder for it, such as `~/.claude-work`, and offers to run the agent's own sign-in and `paceline setup`. If you already keep the account in its own folder, add that folder to the end of the command. Then `paceline switch claude:work` moves work to it.

Signing out and into another account in the same folder also works, but Paceline then sees one account and can't ask before moving a conversation.

Paceline asks before it moves a conversation to a different account. Antigravity supports one account only.

The saved state and history belong to the project, not to an account. Any agent you use in a project can read and search what was saved there, whichever account it came from.

## Principles

- **Local only.** All data stays in `~/.paceline`, readable only by you. No telemetry, no network listener. A switch sends the context to the agent you choose, as if you had typed it there.
- **Secrets removed before storage.** Paceline recognises common key formats, passwords and tokens. It can't recognise every secret.
- **Not an account tool.** Paceline never touches logins or credentials, and it is not meant for rotating several accounts of the same service to dodge its limits. Which subscription you use is your call, within each vendor's terms. Profiles keep separate accounts apart. At a limit, Paceline only suggests a different service.

## Undo and remove

| To | Run |
| --- | --- |
| Stop recording for a while | `paceline pause`, then `paceline resume` |
| Delete what was saved for a project | `paceline remove` |
| Disconnect Paceline from your agents | `paceline uninstall` |
| See errors and unsupported features | `paceline issues` |

`paceline uninstall` puts your config files back as they were, except for changes made since, which it keeps. Your recorded history stays. Delete `~/.paceline` to remove that too.

The recorded history takes up a bit more space than the sessions it was copied from, about 1.4 times as much in a test.

## Development

```sh
uv run python -m unittest discover tests
node --test tests/panel.test.js    # the panel and the VS Code extension, needs Node 22 or later
```

- [How it is designed](docs/DESIGN.md)
- [What works, what doesn't, and what hasn't been tested](docs/COMPATIBILITY.md)

## License

[MIT](LICENSE)
