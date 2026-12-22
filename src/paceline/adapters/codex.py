"""Codex CLI and editor extension: ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl"""
import json
import re
import sys
from pathlib import Path

from .. import issues
from ..store import Event
from . import run, text_of, when

TITLE = "Codex"
COMMAND = "codex"
ENV = "CODEX_HOME"
WINDOW = 200_000

_INJECTED = re.compile(r"\s*(?:<(?:environment_context|permissions instructions|user_instructions|recommended_plugins"
                       r"|turn_aborted|external_|skills?_|apps_)|# AGENTS\.md instructions)")
_KNOWN = {"session_meta", "turn_context", "world_state", "token_usage_record", "inter_agent_communication_metadata"}


def default_folder() -> Path:
    return Path.home() / ".codex"


def files(folder, root):
    yield from (Path(folder) / "sessions").glob("*/*/*/rollout-*.jsonl")


def describe(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            record = json.loads(f.readline())
    except (OSError, ValueError):
        return None
    meta = record.get("payload") or {}
    if record.get("type") != "session_meta" or not meta.get("id"):
        return None
    source = meta.get("source")
    helper = source.get("subagent") if isinstance(source, dict) else None
    if isinstance(helper, dict) and "other" in helper:
        return None  # approval reviewers replay the main conversation, which is already captured
    return {"native_id": meta["id"], "cwd": meta.get("cwd"), "side": bool(helper), "window": None}


def window(record):
    payload = record.get("payload")
    return payload.get("model_context_window") if isinstance(payload, dict) and payload.get("type") == "task_started" else None


def parse(record, key):
    outer, p = record.get("type"), record.get("payload")
    if not isinstance(p, dict):
        return []
    ts, kind = when(record.get("timestamp")), p.get("type")
    key = str(record["ordinal"]) if "ordinal" in record else key

    if outer == "compacted":
        text = p.get("message") or ""
        return [Event(key, ts, "summary", text)] if text.strip() else []
    if outer == "event_msg":
        return _event(p, kind, key, ts)
    if outer != "response_item":
        if outer not in _KNOWN:
            issues.log("codex", f"Unknown record type: {outer}", once=True)
        return []

    if kind == "message":
        role = p.get("role")
        if role == "assistant":
            text = text_of(p.get("content"))
            return [Event(key, ts, "assistant", text)] if text.strip() else []
        if role != "user":
            return []
        kinds = (p.get("internal_chat_message_metadata_passthrough") or {}).get("content_item_kinds") or []
        parts = []
        for i, block in enumerate(p.get("content") or []):
            text = text_of([block])
            typed = kinds[i] == "user.text" if i < len(kinds) and kinds[i] != "unknown" else not _INJECTED.match(text)
            if text.strip() and (typed or text == "[image]"):
                parts.append(text)
        return [Event(key, ts, "user", "\n".join(parts))] if parts else []
    if kind == "reasoning":
        text = "\n".join(filter(None, (text_of(p.get("summary")), text_of(p.get("content")))))
        return [Event(key, ts, "reasoning", text)] if text.strip() else []
    if kind in ("function_call", "custom_tool_call"):
        return [Event(key, ts, "tool", str(p.get("arguments") or p.get("input") or ""), {"name": p.get("name"), "call": p.get("call_id")})]
    if kind in ("function_call_output", "custom_tool_call_output"):
        return [Event(key, ts, "result", text_of(p.get("output")), {"call": p.get("call_id")})]
    if kind == "web_search_call":
        return [Event(key, ts, "tool", json.dumps(p.get("action") or {}), {"name": "web_search", "call": p.get("id")})]
    return []


def _event(p, kind, key, ts):
    if kind == "item_completed":
        item = p.get("item") or {}
        if item.get("type") == "FileChange":
            changed = []
            for path, change in (item.get("changes") or {}).items():
                changed += [path] + ([change["move_path"]] if isinstance(change, dict) and change.get("move_path") else [])
            return [Event(key, ts, "files", "\n".join(changed), {"files": changed})] if changed else []
    elif kind == "error":
        info = p.get("codex_error_info")
        if info in ("usage_limit_exceeded", "usageLimitExceeded"):
            return [Event(key, ts, "limit", p.get("message") or "Usage limit reached", {"resets_at": None})]
    elif kind == "token_count":
        limits = p.get("rate_limits") or {}
        if limits.get("rate_limit_reached_type") or limits.get("spend_control_reached"):
            full = [w for w in (limits.get("primary"), limits.get("secondary")) if w and (w.get("used_percent") or 0) >= 100]
            resets = max((w.get("resets_at") or 0 for w in full), default=0) or None
            return [Event(key, ts, "limit", "Usage limit reached", {"resets_at": resets})]
    return []


def signed_in(folder):
    done = run(sys.modules[__name__], folder, "login", "status")
    return None if done is None else done.returncode == 0
