"""Claude Code: ~/.claude/projects/<project>/<session>.jsonl"""
import json
import os
import re
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .. import issues
from ..store import Event
from . import Unsupported, run, text_of, version, when

TITLE = "Claude Code"
COMMAND = "claude"
LOGIN = "claude auth login"
ENV = "CLAUDE_CONFIG_DIR"
WINDOW = 200_000
NOTE = "Type \"continue\" to carry on."  # shown just before it opens

_EDITS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
_NOISE = re.compile(r"\s*<(?:local-command-|task-notification|bash-std)")
_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
_COMMAND = re.compile(r"<command-name>(.*?)</command-name>.*?(?:<command-args>(.*?)</command-args>)?\s*$", re.S)
# Bookkeeping records that carry no conversation.
_KNOWN = {
    "attachment", "last-prompt", "atis-latch", "ai-title", "api-request", "api-request-blob", "api-request-route",
    "api-request-shape", "mode", "permission-mode", "session-owner", "data-flow-records", "data-flow-incomplete",
    "queue-operation", "system", "call-started", "file-history-snapshot", "file-history-delta", "tools-used",
    "cost-state", "custom-title", "derived-from", "agent-name", "summary", "progress", "pr-link", "tag",
}


def default_folder() -> Path:
    return Path.home() / ".claude"


def slug(path: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def files(folder, root):
    projects = Path(folder) / "projects"
    # The prefix also matches siblings such as paceline-old; describe() checks the recorded folder.
    prefix = slug(root)[:180]
    try:
        folders = [d for d in projects.iterdir() if d.name.startswith(prefix)]
    except OSError:
        return
    for d in folders:
        yield from d.glob("*.jsonl")
        yield from d.glob("*/subagents/*.jsonl")


def describe(path):
    path = Path(path)
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for _, line in zip(range(200), f):
                if '"cwd"' not in line:
                    continue
                try:
                    cwd = json.loads(line).get("cwd")
                except (ValueError, AttributeError):
                    continue
                if cwd:
                    return {"native_id": path.stem, "cwd": cwd, "side": "subagents" in path.parts, "window": None}
    except OSError:
        pass
    return None


def parse(record, key):
    kind = record.get("type")
    note = record.get("attachment")
    if kind == "attachment" and isinstance(note, dict) and note.get("type") == "queued_command":
        # What the person typed while the agent was still working. Agents and tasks use the same record.
        text = _REMINDER.sub("", text_of(note.get("prompt"))).strip()
        typed = (note.get("origin") or {}).get("kind", "human") == "human" and not _NOISE.match(text)
        return [Event(record.get("uuid") or key, when(record.get("timestamp")), "user", text)] if text and typed else []
    if kind not in ("user", "assistant"):
        if kind not in _KNOWN:
            issues.log("claude", f"Unknown record type: {kind}", once=True, version=record.get("version"))
        return []
    message = record.get("message") or {}
    key = record.get("uuid") or key
    ts = when(record.get("timestamp"))
    content = message.get("content")
    blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content or []

    if record.get("isApiErrorMessage"):
        if record.get("error") != "rate_limit":
            return []
        quota = record.get("quotaLimits") or {}
        # A plain 429 is brief throttling. Only a rejected quota means the plan's limit was reached.
        if record.get("apiError") != "usage_limit_reached" and quota.get("status") != "rejected":
            return []
        return [Event(key, ts, "limit", text_of(blocks), {"resets_at": quota.get("resetsAt")})]
    if record.get("isMeta"):
        return []

    events = []
    for i, block in enumerate(blocks):
        if not isinstance(block, dict):
            continue
        k, t = f"{key}:{i}", block.get("type")
        if t == "text":
            text = block.get("text") or ""
            if kind == "assistant":
                events.append(Event(k, ts, "assistant", text))
                continue
            if record.get("isCompactSummary"):
                events.append(Event(k, ts, "summary", text))
                continue
            command = _COMMAND.search(text) if "<command-name>" in text else None
            if command:
                text = " ".join(p.strip() for p in command.groups() if p)
            elif _NOISE.match(text):
                continue
            events.append(Event(k, ts, "user", _REMINDER.sub("", text).strip()))
        elif t == "image" and kind == "user":
            events.append(Event(k, ts, "user", "[image]"))
        elif t == "thinking":
            events.append(Event(k, ts, "reasoning", block.get("thinking") or ""))
        elif t == "tool_use":
            args = block.get("input") or {}
            meta = {"name": block.get("name"), "call": block.get("id")}
            if block.get("name") in _EDITS:
                meta["files"] = [p for p in (args.get("file_path"), args.get("notebook_path")) if p]
            events.append(Event(k, ts, "tool", json.dumps(args, ensure_ascii=False), meta))
        elif t == "tool_result":
            meta = {"call": block.get("tool_use_id"), "error": bool(block.get("is_error"))}
            events.append(Event(k, ts, "result", text_of(block.get("content")), meta))
    return [e for e in events if e.text.strip() or e.kind in ("tool", "result")]


def signed_in(folder):
    done = run(sys.modules[__name__], folder, "auth", "status", "--json")
    if done is None:
        return None
    try:
        return bool(json.loads(done.stdout).get("loggedIn"))
    except (ValueError, AttributeError):
        return done.returncode == 0


def create(packet, root, folder, started) -> dict:
    """Write a new session file in Claude Code's own format. Existing sessions are never touched."""
    name = slug(root)
    if len(name) > 200:
        raise Unsupported("This folder's path is too long for a native Claude Code session.")
    session, parent, start = str(uuid.uuid4()), None, time.time() - len(packet.turns) / 1000 - 1
    base = {"isSidechain": False, "userType": "external", "cwd": root, "sessionId": session, "version": version(sys.modules[__name__]), "gitBranch": ""}
    lines = []

    def add(role, content, stop="end_turn"):
        nonlocal parent
        message = {"role": role, "content": content}
        if role == "assistant":
            message = {"id": f"msg_{uuid.uuid4().hex[:24]}", "type": "message", "role": role, "model": "<synthetic>", "content": content,
                       "stop_reason": stop, "stop_sequence": None, "usage": {"input_tokens": 0, "output_tokens": 0}}
        record = {"parentUuid": parent, **base, "type": role, "message": message, "uuid": str(uuid.uuid4()),
                  "timestamp": datetime.fromtimestamp(start + len(lines) / 1000, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")}
        parent = record["uuid"]
        lines.append(json.dumps(record, ensure_ascii=False))

    add("user", packet.header)
    for i, turn in enumerate(packet.turns):
        if turn["kind"] == "tool":
            call = f"toolu_paceline_{i}"
            add("assistant", [{"type": "tool_use", "id": call, "name": "recorded_tool", "input": {"tool": turn["name"], "input": turn["input"]}}], "tool_use")
            add("user", [{"type": "tool_result", "tool_use_id": call, "content": turn["output"] or "(empty)"}])
        elif turn["kind"] == "assistant":
            add("assistant", [{"type": "text", "text": turn["text"]}])
        else:
            add("user", turn["text"])
    path = Path(folder) / "projects" / name / f"{session}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    started(session, str(path))
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return {"native_id": session, "path": str(path), "arguments": ["--resume", session], "warnings": []}


def fallback(packet_file) -> dict:
    """A fresh session that gets the packet as extra instructions. Uses only documented options."""
    session = str(uuid.uuid4())
    return {"native_id": session, "arguments": ["--session-id", session, "--append-system-prompt-file", str(packet_file)]}
