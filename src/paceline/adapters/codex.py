"""Codex CLI and editor extension: ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl"""
import json
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

from .. import __version__, issues
from ..store import Event
from . import Unsupported, environment, executable, run, text_of, when

TITLE = "Codex"
COMMAND = "codex"
LOGIN = "codex login"
ENV = "CODEX_HOME"
WINDOW = 200_000
NOTE = "The earlier conversation won't appear on screen, but Codex has it. Type \"continue\" to carry on."  # shown just before it opens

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


def create(packet, root, folder, started) -> dict:
    """Start a thread and add the history through Codex's own app-server. No model is called."""
    message = lambda role, kind, text: {"type": "message", "role": role, "content": [{"type": kind, "text": text}]}
    items = [message("user", "input_text", packet.header)]
    for i, turn in enumerate(packet.turns):
        if turn["kind"] == "tool":
            call = f"call_paceline_{i}"
            items.append({"type": "function_call", "name": "recorded_tool", "call_id": call, "arguments": json.dumps({"tool": turn["name"], "input": turn["input"]})})
            items.append({"type": "function_call_output", "call_id": call, "output": turn["output"] or "(empty)"})
        elif turn["kind"] == "assistant":
            items.append(message("assistant", "output_text", turn["text"]))
        else:
            items.append(message("user", "input_text", turn["text"]))
    warnings = []
    with AppServer(folder, root) as server:
        # Without read-only, Codex marks the project as trusted in the person's config if their usual sandbox allows writing.
        # It applies to this start only: `codex resume` goes back to their own settings.
        reply = server.call("thread/start", {"cwd": root, "sandbox": "read-only"})
        thread = reply["thread"]
        started(thread["id"], thread.get("path"))
        for i in range(0, len(items), 200):
            server.call("thread/inject_items", {"threadId": thread["id"], "items": items[i:i + 200]})
        try:
            models = {m["model"] for m in server.call("model/list", {"includeHidden": True, "limit": 200})["data"]}
            if models and reply.get("model") not in models:
                warnings.append(f"Codex is set to use {reply['model']}, which your account doesn't list. If Codex reports an error, choose another model with /model.")
        except (Unsupported, KeyError, TypeError):
            pass  # only a courtesy check
    path = thread.get("path")
    if not path or not Path(path).exists():
        raise Unsupported("Codex accepted the history but didn't save the session.")
    return {"native_id": thread["id"], "path": path, "arguments": ["resume", thread["id"]], "warnings": warnings}


def fallback(packet_file) -> dict:
    prompt = f"Read {packet_file} first. It holds the context of work you are continuing. Then say in two sentences where things stand and wait."
    return {"native_id": None, "arguments": [prompt]}


class AppServer:
    """The few JSON-RPC calls needed, over standard input and output."""

    def __init__(self, folder, root, timeout=30):
        exe = executable(sys.modules[__name__])
        if not exe:
            raise Unsupported("Codex isn't installed.")
        self.timeout, self.lines, self.next_id = timeout, queue.Queue(), 0
        self.process = subprocess.Popen([exe, "app-server"], cwd=root, env=environment(sys.modules[__name__], folder), text=True,
                                        encoding="utf-8", stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.process.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def __enter__(self):
        try:
            self.call("initialize", {"clientInfo": {"name": "paceline", "title": "Paceline", "version": __version__}})
            self._send({"method": "initialized"})
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_):
        try:
            self.process.stdin.close()
            self.process.wait(10)
        except (OSError, subprocess.TimeoutExpired):
            self.process.kill()
            self.process.wait()
        self.process.stdout.close()

    def _send(self, message):
        try:
            self.process.stdin.write(json.dumps(message) + "\n")
            self.process.stdin.flush()
        except OSError as e:
            raise Unsupported(f"Codex's app-server stopped: {e}") from e

    def call(self, method, params):
        self.next_id += 1
        self._send({"id": self.next_id, "method": method, "params": params})
        end = time.monotonic() + self.timeout
        while True:
            try:
                line = self.lines.get(timeout=max(0.01, end - time.monotonic()))
            except queue.Empty:
                raise Unsupported(f"Codex didn't answer {method} in {self.timeout} seconds.") from None
            if line is None:
                raise Unsupported(f"Codex's app-server stopped during {method}.")
            try:
                reply = json.loads(line)
            except ValueError:
                continue
            if reply.get("id") == self.next_id and "method" not in reply:
                if "error" in reply:
                    raise Unsupported(f"Codex refused {method}: {reply['error'].get('message')}")
                return reply["result"]
