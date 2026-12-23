"""One module per harness. Each knows how to find sessions, parse records and start a session.

Every adapter module provides:
  TITLE, COMMAND, LOGIN, ENV, WINDOW, NOTE, default_folder()
  files(folder, root)      transcript files that may belong to the project
  describe(path)           {"native_id", "cwd", "side", "window"} or None if it should be ignored
  parse(record, key)       list of events for one transcript record
  signed_in(folder)        True, False, or None if it can't be told
  create(packet, root, folder, started)  start a session that already holds the history, or raise Unsupported. None if the agent has no way to.
                           Calls started(native_id, path) before it writes any of the history
  fallback(packet_file)    arguments for a fresh session that is given the packet instead
"""
import json
import os
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

from .. import issues


class Unsupported(Exception):
    """The native way isn't available, so the fallback should be used."""


def when(value) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def text_of(content) -> str:
    """Flatten the ways harnesses write content: a string, or a list of typed blocks."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                if isinstance(block.get("text"), str):
                    parts.append(block["text"])
                elif "image" in str(block.get("type", "")):
                    parts.append("[image]")
                elif block.get("type") == "tool_reference":
                    parts.append(f"[tool {block.get('tool_name', '')}]")
        return "\n".join(p for p in parts if p)
    return json.dumps(content)


def read_records(path, offset: int):
    """Yield (key, record, next_offset) for each complete line after offset. Never yields a half-written line."""
    with open(path, "rb") as f:
        if offset:
            f.seek(offset - 1)
            if f.read(1) != b"\n":  # we were pointed into the middle of a line, so that line isn't ours
                f.readline()
        while True:
            start = f.tell()
            line = f.readline()
            if not line.endswith(b"\n"):
                return
            try:
                record = json.loads(line)
            except ValueError:
                issues.log("capture", "Skipped an unreadable transcript line", once=True, file=str(path))
                record = None
            yield str(start), record if isinstance(record, dict) else None, f.tell()


def environment(adapter, folder) -> dict:
    """Environment for running a harness against one profile's folder, and only for that process."""
    env = dict(os.environ)
    # A harness started from inside another one must not think it is nested.
    for name in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT"):
        env.pop(name, None)
    if adapter.ENV:
        env.pop(adapter.ENV, None)
        # Set it only for extra folders: Claude keeps some settings elsewhere when it is set.
        if os.path.realpath(folder) != os.path.realpath(adapter.default_folder()):
            env[adapter.ENV] = str(folder)
    return env


def executable(adapter) -> str | None:
    found = shutil.which(adapter.COMMAND)
    if found:
        return found
    # Editors started from the Dock don't inherit the shell's PATH.
    for folder in (Path.home() / ".local/bin", Path("/opt/homebrew/bin"), Path("/usr/local/bin")):
        if os.access(folder / adapter.COMMAND, os.X_OK):
            return str(folder / adapter.COMMAND)
    return None


def run(adapter, folder, *args, timeout=20) -> subprocess.CompletedProcess | None:
    exe = executable(adapter)
    if not exe:
        return None
    try:
        return subprocess.run([exe, *args], env=environment(adapter, folder), stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        issues.log(adapter.COMMAND, "Command failed to run", args=list(args), error=str(e))
        return None


def version(adapter) -> str:
    done = run(adapter, adapter.default_folder(), "--version")
    match = re.search(r"\d+\.\d+[\w.\-]*", done.stdout) if done else None
    return match.group(0) if match else ""


from . import antigravity, claude, codex  # noqa: E402  (they use the helpers above)

ADAPTERS = {"claude": claude, "codex": codex, "antigravity": antigravity}
