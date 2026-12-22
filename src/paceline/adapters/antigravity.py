"""Antigravity CLI: <folder>/antigravity-cli/brain/<conversation>/.system_generated/logs/transcript.jsonl

The paths, hooks and MCP format come from Antigravity's documentation. Its record format isn't documented,
so parse() follows third-party descriptions and accepts missing fields.
"""
import json
import sys
from pathlib import Path

from .. import issues
from ..store import Event
from . import Unsupported, run, text_of, when

TITLE = "Antigravity"
COMMAND = "agy"
LOGIN = "agy login"
ENV = ""  # no documented way to point it at another folder
WINDOW = 200_000
NOTE = "It reads the saved context first, then waits for you."  # shown just before it opens

_LIMIT = ("RESOURCE_EXHAUSTED", "quota exceeded", "exceeded your current quota", "usage limit reached")


def default_folder() -> Path:
    return Path.home() / ".gemini"


def files(folder, root):
    # Transcripts don't say which project they belong to. Hooks report that, so sessions are registered there.
    return ()


def describe(path):
    return None


def best_file(path: str) -> str:
    """The full transcript sits beside the shortened one that hooks point to."""
    path = Path(path).expanduser()
    full = path.with_name("transcript_full.jsonl")
    return str(full if full.exists() else path)


def parse(record, key):
    if "step_index" not in record:
        issues.log("antigravity", "Transcript record without step_index", once=True, fields=sorted(record))
        return []
    key, ts = str(record["step_index"]), when(record.get("created_at"))
    source, kind, text = record.get("source"), record.get("type"), text_of(record.get("content"))
    events = []
    if kind == "USER_INPUT" or source == "USER_EXPLICIT":
        return [Event(key, ts, "user", text)] if text.strip() else []
    if kind == "PLANNER_RESPONSE":
        if text_of(record.get("thinking")).strip():
            events.append(Event(f"{key}:t", ts, "reasoning", text_of(record["thinking"])))
        if text.strip():
            events.append(Event(key, ts, "assistant", text))
        for i, call in enumerate(record.get("tool_calls") or []):
            if isinstance(call, dict):
                args = call.get("args") or call.get("arguments") or call.get("input") or {}
                meta = {"name": call.get("name"), "call": call.get("id") or f"{key}:{i}"}
                if isinstance(args, dict) and args.get("TargetFile"):
                    meta["files"] = [args["TargetFile"]]
                events.append(Event(f"{key}:c{i}", ts, "tool", args if isinstance(args, str) else json.dumps(args), meta))
        return events
    if "ERROR" in str(kind) or str(record.get("status")) == "ERROR":
        if is_limit(text):
            return [Event(key, ts, "limit", text, {"resets_at": None})]
    if source == "SYSTEM":
        return []
    if text.strip():  # RUN_COMMAND, VIEW_FILE and other tool steps carry their output as content
        meta = {"name": str(kind).lower(), "call": None, "cut": bool(record.get("truncated_fields"))}
        events.append(Event(key, ts, "result", text, meta))
    return events


def signed_in(folder):
    done = run(sys.modules[__name__], folder, "login", "--status")
    return None if done is None else done.returncode == 0


def is_limit(text) -> bool:
    return any(mark.lower() in str(text or "").lower() for mark in _LIMIT)


def create(packet, root, folder, started) -> dict:
    raise Unsupported("Antigravity has no documented way to add history to a session.")


def fallback(packet_file) -> dict:
    """Start with a prompt that points to the packet. Its folder is added so reading it needs no extra permission."""
    prompt = f"Read {packet_file} first. It holds the context of work you are continuing. Then say in two sentences where things stand and wait."
    return {"native_id": None, "arguments": ["--add-dir", str(Path(packet_file).parent), "--prompt-interactive", prompt]}
