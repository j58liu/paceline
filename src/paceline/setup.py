"""Adds Paceline's hooks and MCP server to each harness's user-level config, and takes them out again."""
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from . import issues
from .adapters import ADAPTERS, executable, run
from .core import Problem, name_of
from .store import Store

HOOK_FILES = {"claude": "settings.json", "codex": "hooks.json", "antigravity": "config/hooks.json"}
EVENTS = {"claude": ("SessionStart", "UserPromptSubmit"), "codex": ("SessionStart", "UserPromptSubmit"),
          "antigravity": ("SessionStart", "PreInvocation", "Stop")}


def command() -> list[str]:
    """How a harness should start Paceline. An absolute path, because editors don't share the shell's PATH."""
    started = Path(sys.argv[0])
    if started.name in ("paceline", "paceline.exe") and started.exists():
        return [os.path.abspath(started)]
    found = shutil.which("paceline")
    return [found] if found else [sys.executable, "-m", "paceline"]


def _join(parts) -> str:
    return subprocess.list2cmdline(parts) if os.name == "nt" else shlex.join(parts)


# --- hooks: plain functions on the parsed file

def _ours(handler, harness) -> bool:
    text = str(handler.get("command", "")) if isinstance(handler, dict) else ""
    return "paceline" in text and text.rstrip("\"'").endswith(f"hook {harness}")


def without_hooks(harness: str, data: dict) -> dict:
    data = json.loads(json.dumps(data))
    if harness == "antigravity":
        data.pop("paceline", None)
        return data
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return data
    for event in list(hooks):
        if not isinstance(hooks[event], list):
            continue
        groups, changed = [], False
        for group in hooks[event]:
            handlers = group.get("hooks") if isinstance(group, dict) else None
            if isinstance(handlers, list) and any(_ours(h, harness) for h in handlers):
                changed = True
                group = {**group, "hooks": [h for h in handlers if not _ours(h, harness)]}
                if not group["hooks"]:
                    continue
            groups.append(group)
        if changed:
            hooks[event] = groups
            if not groups:
                del hooks[event]
    if not hooks:
        del data["hooks"]
    return data


def with_hooks(harness: str, data: dict) -> dict:
    data = without_hooks(harness, data)
    handler = {"type": "command", "command": _join([*command(), "hook", harness]), "timeout": 10}
    if harness == "antigravity":
        data["paceline"] = {event: [handler] for event in EVENTS[harness]}
        return data
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise Problem("The existing hooks setting isn't in a format Paceline understands.", "Fix the `hooks` entry in that file, then run setup again.")
    for event in EVENTS[harness]:
        hooks.setdefault(event, []).append({"hooks": [handler]})
    return data


# --- files

def _read(path: Path) -> dict:
    try:
        text = path.read_text()
    except FileNotFoundError:
        return {}
    try:
        data = json.loads(text) if text.strip() else {}
        if not isinstance(data, dict):
            raise ValueError("not an object")
    except ValueError as e:
        raise Problem(f"{path} isn't valid JSON, so Paceline left it alone ({e}).", "Fix the file, then run setup again.") from e
    return data


def _write(path: Path, content: bytes) -> None:
    """Replace the file in one step, keeping its permissions and any symlink that points to it."""
    path = Path(os.path.realpath(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.paceline-{os.getpid()}")
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    with open(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "wb") as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, path)


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else ""


def _backup(path: Path) -> Path:
    return path.with_name(path.name + ".paceline-backup")


# --- MCP, through each harness's own command

def _mcp_present(adapter, folder) -> bool:
    if adapter.COMMAND == "agy":
        config = _read(Path(folder) / "config/mcp_config.json").get("mcpServers", {}).get("paceline") or {}
        return [config.get("command"), *config.get("args", [])] == [*command(), "mcp"]
    done = run(adapter, folder, "mcp", "get", "paceline", timeout=40)
    return bool(done and done.returncode == 0 and command()[0] in done.stdout)


def _mcp(adapter, folder, add: bool) -> bool:
    scope = ["--scope", "user"] if adapter.COMMAND == "claude" else []
    run(adapter, folder, "mcp", "remove", *scope, "paceline")  # an older entry may point somewhere else
    if not add:
        return True
    done = run(adapter, folder, "mcp", "add", *scope, "paceline", "--", *command(), "mcp")
    if done is None or done.returncode:
        issues.log("setup", f"Could not add the MCP server to {adapter.TITLE}", fix=f"Run setup again, or add it with `{adapter.COMMAND} mcp add`.",
                   output=(done.stderr or done.stdout)[-400:] if done else "")
        return False
    return True


# --- setup and uninstall

def profiles_to_set_up(store: Store) -> tuple[list, list[str]]:
    found, missing = [], []
    for profile in store.profiles():
        adapter = ADAPTERS[profile["harness"]]
        if not executable(adapter):
            if adapter.TITLE not in missing:
                missing.append(adapter.TITLE)
        elif os.path.isdir(profile["folder"]) or profile["label"] == "default":
            found.append(profile)
    return found, missing


def unconnected(store: Store) -> list[str]:
    """Agents without Paceline's hooks. Only reads files, so it is quick enough for every refresh."""
    out = []
    for profile in profiles_to_set_up(store)[0]:
        try:
            data = _read(Path(profile["folder"]) / HOOK_FILES[profile["harness"]])
            connected = without_hooks(profile["harness"], data) != data
        except (Problem, OSError):
            connected = False  # connecting explains what is wrong with the file
        if not connected:
            out.append(name_of(profile))
    return out


def changes(store: Store) -> list[dict]:
    """What setup would change. Nothing is modified here."""
    out = []
    for profile in profiles_to_set_up(store)[0]:
        harness, adapter = profile["harness"], ADAPTERS[profile["harness"]]
        who = adapter.TITLE + (f" ({profile['label']})" if profile["label"] != "default" else "")
        path = Path(profile["folder"]) / HOOK_FILES[harness]
        current = _read(path)
        if with_hooks(harness, current) != current:
            out.append({"kind": "hooks", "harness": harness, "folder": profile["folder"], "path": str(path),
                        "text": f"{who}: add {len(EVENTS[harness])} hooks to {path}"})
        if not _mcp_present(adapter, profile["folder"]):
            out.append({"kind": "mcp", "harness": harness, "folder": profile["folder"],
                        "text": f"{who}: add the Paceline MCP server, using `{adapter.COMMAND} mcp add`"})
    return out


def apply(store: Store, change: dict) -> bool:
    adapter = ADAPTERS[change["harness"]]
    if change["kind"] == "mcp":
        return _mcp(adapter, change["folder"], True)
    path, key = Path(change["path"]), f"setup:{change['path']}"
    before, existed, earlier = _read(path), path.exists(), store.get_meta(key)
    # Nobody else changed the file since our last setup, so the first backup still shows what was there.
    untouched = existed and bool(earlier) and _digest(path) == earlier["wrote"]
    clean = without_hooks(change["harness"], before) == before
    if existed and not untouched:
        shutil.copy2(path, _backup(path))
    _write(path, (json.dumps(with_hooks(change["harness"], before), indent=2, ensure_ascii=False) + "\n").encode())
    # Without "wrote", uninstall takes out only our hooks and keeps the rest. Restoring the backup would undo other people's edits.
    store.set_meta(key, {"existed": earlier["existed"] if untouched else existed, "wrote": _digest(path) if untouched or clean else ""})
    return True


def uninstall(store: Store, only: int | None = None) -> list[str]:
    done = []
    for profile in store.profiles():
        if only and profile["id"] != only:
            continue
        harness, adapter = profile["harness"], ADAPTERS[profile["harness"]]
        path = Path(profile["folder"]) / HOOK_FILES[harness]
        key, backup = f"setup:{path}", _backup(path)
        try:
            record, current = store.get_meta(key), _read(path)
            clean = without_hooks(harness, current)
            if path.exists() and clean != current:
                if record and _digest(path) == record["wrote"] and (backup.exists() or not record["existed"]):
                    # Nothing else has changed since setup, so put back exactly what was there.
                    _write(path, backup.read_bytes()) if record["existed"] else path.unlink()
                else:
                    _write(path, (json.dumps(clean, indent=2, ensure_ascii=False) + "\n").encode())
                done.append(f"Removed Paceline's hooks from {path}")
            backup.unlink(missing_ok=True)
            store.db.execute("DELETE FROM meta WHERE key = ?", (key,))
        except (Problem, OSError) as e:
            issues.log("setup", f"Could not remove hooks from {path}", error=str(e))
            done.append(f"Could not change {path}: {e}")
        if executable(adapter) and os.path.isdir(profile["folder"]) and _mcp_present(adapter, profile["folder"]):
            _mcp(adapter, profile["folder"], False)
            done.append(f"Removed the MCP server from {adapter.TITLE}")
    return done
