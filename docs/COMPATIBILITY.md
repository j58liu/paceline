# What works, what doesn't, and what hasn't been tested

Tested on 22 December 2026 with macOS 27.0.1, Claude Code 2.1.355, Codex 0.154.0, Antigravity CLI 1.6.1 and VS Code 1.151.1.

- **Works** means it ran with the real program.
- **Partly tested** means it ran with made-up data or a stand-in for part of the path.
- **Untested** means it is built but never ran for real. Treat it as unsupported until someone tries it.

## Summary

| Feature | Claude Code | Codex | Antigravity CLI |
| --- | --- | --- | --- |
| Record sessions | Works | Works | Partly tested: made-up transcripts |
| Move a conversation out | Works | Works | Partly tested: made-up transcripts |
| Move a conversation in | Works | Works | Works, by reading the packet |
| Notice a usage limit | Partly tested: made-up record in the format of a real one | Partly tested: made-up record | Partly tested: made-up message |
| Hooks | Works | Untested | Untested |
| MCP: read and update the state | Works | Works | Partly tested: added to its config, never called |
| Setup and uninstall | Works | Works | Works |
| More than one account | Partly tested: two folders, no second account | Partly tested: two folders, no second account | Not supported |

| Interface | Result |
| --- | --- |
| Terminal menu | Works |
| VS Code: panel, status bar, limit notification | Works. For the notification, the agent itself was replaced by a stand-in |
| VS Code: installing from the side bar | Works |
| VS Code: opening a switch in the Claude Code extension's tab | Works with version 2.1.354 |
| VS Code: opening a switch in the Codex extension's tab | Partly tested with version 26.1218: it opens the right conversation, but nobody asked it a question there |
| VS Code: sign-in and add account buttons | Partly tested: up to the agent's own sign-in |
| `paceline app` window | Works |
| Desktop notification on macOS | Partly tested: macOS accepted it, but nobody confirmed seeing it |
| Python 3.11, 3.12, 3.13 and 3.14 | Automated tests pass on all four |

## What was tried for real

- **Cut off, then switched.** Claude Code was killed in the middle of a command and the work moved to Codex. Codex knew the goal, the ruled-out approach, the file and the interrupted command. Moving on from Codex back to Claude Code kept the goal and the reason.
- **The short handoff.** After a 7,300-token handoff of a long session, Claude Code answered five questions about the work correctly. It then found a sixth answer, which had been left out, with `search_history`.
- **The smallest handoff.** After a 1,500-token handoff of the same session, Claude Code answered all six, with two lookups. One run.
- **Secrets.** A made-up token typed in a Claude Code session did not appear in Paceline's data or in the new session.
- **Setup and uninstall** ran with the real programs in a temporary home folder. Running setup twice changed nothing the second time, and uninstall restored Codex's config file byte for byte.
- **No open port** while the window was running.
- **A large history.** Importing 160 MB of made-up sessions took 80 seconds on a MacBook Air while other tests were running. The panel shows that it is importing.

## Doesn't work, or works differently

### Antigravity: signed-in use

- **Result:** partly tested. A switch into a signed-in session works: it read the packet and described the work correctly. Recording from a signed-in session hasn't been checked.
- **For now:** recording follows Antigravity's documentation and third-party descriptions of its transcript format. If a record looks different, `paceline issues` shows it.
- **To test:** run `paceline setup`, work in a recorded project, then check `paceline status` and `paceline issues`.

### Antigravity: sessions from before setup

- **Result:** not supported. Its transcripts don't name their project, so Paceline can't tell where they belong.

### Antigravity: receiving the full conversation

- **Result:** not supported. There is no documented way to add history to a session.
- **For now:** the new session starts by reading the packet from `~/.paceline`. Nothing is added to your repository.

### Codex: hooks need your approval

- **Result:** Codex skips new hooks until you trust them in `/hooks`. Paceline doesn't bypass this, so its hooks haven't run inside Codex yet.
- **For now:** recording doesn't need them while the watcher is running. Without them Codex isn't given the saved state at the start or reminded to update it. It can still use the MCP tools.

### Codex: earlier conversation not shown

- **Result:** after a switch, Codex's screen starts empty even though Codex has the history. Its VS Code tab does the same.
- **For now:** Paceline says so when it opens.

### Codex: the chosen model may not be available

- **Result:** a session fails to answer if the default model in Codex's config isn't available to the account.
- **For now:** Paceline warns before opening, and the model can be changed with `/model`. It doesn't edit your config.

### Claude Code: opening a prepared session on screen

- **Result:** partly tested. A prepared session resumed and answered correctly without the interactive screen (`claude --print --resume`). On screen it was tested only as far as the question about trusting the folder.

### Opening in the Claude Code or Codex extension

- **Result:** works for the default account when the project is the open folder. Extra accounts and other cases open in a terminal.
- **Risk:** neither extension documents this for other extensions, so an update can break it. The panel offers **Open in a terminal instead** each time.

### Content that can't move

- Images are replaced by `[image]`.
- Hidden or encrypted reasoning stays with the service that made it.
- Long tool output is shortened in the packet. The full text can still be searched.

### Several tasks in one folder

- **Result:** if a switch falls back to the packet, Paceline links it to the next new session of that agent in the project, for 10 minutes. If you start something unrelated first, that session gets linked instead.
- **For now:** open the new session from Paceline, as offered.

## Not tested at all

- Windows and Linux. The code has paths for both.
- Cursor, Antigravity's editor and other editors based on VS Code.
- Screen readers. The panel passes automated accessibility checks, which don't replace a person using one.
- A real usage limit reached while Paceline was running.
- Whether people find it easy to use. That needs three to five people going from install to their first switch without help.

## Reporting a problem

Run `paceline issues` and include its output. Secrets are removed from it, but read it before you share it.
