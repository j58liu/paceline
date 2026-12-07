# Paceline

**Rotate your AI coding agents without losing pace.**

In a cycling paceline, riders take turns at the front. When the leader tires, they peel off, the next rider takes over, and the group never slows down. Paceline does that for AI coding harnesses: when Claude Code hits its usage limit, Codex or Antigravity takes the front with the same context, and the work keeps moving.

## The problem

You hit the limit in one harness. You open another on a different subscription, and it knows nothing: not the goal, not the plan, not the three approaches you already ruled out. A `handoff.md` helps, but it is usually stale, and it can't be written at the moment you need it most, because the agent that would write it was just cut off.

Paceline is a local hub that records what happens in each harness *while it happens*, keeps a small always-current summary of the work, and rebuilds that context in whichever harness you switch to.

> **Status:** design stage. No code yet. Read the [design doc](docs/DESIGN.md) and weigh in on the open questions.

## How it will work

![Architecture: harnesses feed capture adapters, which feed a local hub with an event log, a state record and a packet builder, served through an MCP server and a CLI](docs/architecture.png)

- **Capture continuously.** One adapter per harness tails its native transcript files and listens to its hooks, so nothing depends on a final summary being written.
- **Keep a living state record.** Goal, plan, decisions and why, files touched, open problems, next step. It updates during the session, so it is current even after an abrupt cutoff.
- **Serve it everywhere through MCP.** A local MCP server, registered in every harness, lets any agent read the state, update it, and search the full history.
- **Switch with one command.** `paceline switch codex` builds a context packet sized to the target's window and writes a native resumable session where the harness supports it, or a bootstrap instructions file where it does not.

## Planned harness support

| Harness | Capture | Receive a switch | Milestone |
| --- | --- | --- | --- |
| Claude Code | Transcript watcher + hooks | Native session, then resume | M1 to M3 |
| Codex CLI | Transcript watcher + notify hook | Native rollout or official import, then resume | M1 to M3 |
| Antigravity | Hooks + MCP, transcripts best effort | Bootstrap rules file + MCP pull | M4 |

## Principles

- **Local only.** All data stays on your machine. No telemetry, no network listener.
- **Secrets redacted before storage.**
- **Not an account tool.** Paceline never touches logins or credentials, and it is not meant for rotating several accounts of the same service to dodge its limits. Which subscription you use is your call, within each vendor's terms.

## Design

The full design (data model, capture per harness, switch flow, context budgeting, risks, milestones) is in [docs/DESIGN.md](docs/DESIGN.md).

## License

[MIT](LICENSE)
