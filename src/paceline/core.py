"""What Paceline can do, as plain functions. The terminal, the editor panel and the window all call these."""
import os
import subprocess
import time
from pathlib import Path

from . import issues, watch
from .adapters import ADAPTERS
from .store import Store


class Problem(Exception):
    """Something the person can fix. The message says what happened, and fix says what to do."""

    def __init__(self, message: str, fix: str = ""):
        super().__init__(message)
        self.fix = fix


def git(root, *args) -> str:
    try:
        done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=10, errors="replace")
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return done.stdout.rstrip("\n") if done.returncode == 0 else ""


def stamp(ts) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "never"


def clip(text: str, limit: int) -> str:
    """Shorten the middle: the start says what something is, and the end usually holds the result."""
    if len(text) <= limit:
        return text
    head = max(0, limit * 2 // 3)
    tail = max(0, limit - head)
    return f"{text[:head]}\n[… {len(text) - head - tail:,} characters left out …]\n{text[len(text) - tail:]}"


def state_text(state: dict) -> str:
    names = {"goal": "Goal", "plan": "Plan", "decisions": "Decisions", "ruled_out": "Ruled out", "open_problems": "Open problems", "next_step": "Next step"}
    parts = []
    for key, name in names.items():
        value = state.get(key)
        if isinstance(value, list) and value:
            parts.append(f"{name}:\n" + "\n".join(f"- {v}" for v in value))
        elif value:
            parts.append(f"{name}: {value}")
    return "\n".join(parts)


def files_touched(store: Store, project, limit: int = 100) -> list[str]:
    """Files the agents changed, most recent first, relative to the project."""
    rows = store.all("SELECT f.value path, max(e.ts) ts FROM events e JOIN sessions s ON s.id = e.session_id, json_each(e.meta, '$.files') f "
                     "WHERE s.project_id = ? GROUP BY f.value ORDER BY ts DESC LIMIT ?", project["id"], limit)
    root = project["root"].rstrip(os.sep) + os.sep
    return [r["path"].removeprefix(root) for r in rows]


def project_at(store: Store, cwd=None):
    project = store.project_for(cwd or os.getcwd())
    if not project:
        raise Problem("Paceline isn't recording this project.", "Run `paceline init` in the project folder to start.")
    return project


def enable(store: Store, cwd=None) -> dict:
    folder = os.path.realpath(os.path.expanduser(str(cwd or os.getcwd())))
    if not os.path.isdir(folder):
        raise Problem(f"There is no folder at {folder}.", "Check the path and try again.")
    personal = {os.path.realpath(Path.home()), os.path.realpath(os.sep)}
    root = git(folder, "rev-parse", "--show-toplevel")
    root = os.path.realpath(root) if root and os.path.realpath(root) not in personal else folder
    if root in personal:
        raise Problem("This folder contains all your projects, so enabling it would record everything.",
                      "Go to a single project's folder and run `paceline init` there.")
    already = store.project_for(root)
    project = already or store.enable(root)
    found = watch.catch_up(store, project)
    watch.ensure_running()
    return {"root": project["root"], "already": bool(already), "imported": len(found),
            "sessions": store.one("SELECT count(*) n FROM sessions WHERE project_id = ?", project["id"])["n"]}


def pause(store: Store, project, on: bool) -> dict:
    if on:
        watch.catch_up(store, project)  # keep what happened before the pause
    store.set_paused(project["id"], on)
    if not on:
        watch.ensure_running()
    return {"root": project["root"], "paused": on}


def forget(store: Store, project) -> dict:
    store.forget(project["id"])
    return {"root": project["root"], "removed": True}


def source_session(store: Store, project_id: int):
    """The conversation the person was last in."""
    return store.one(
        "SELECT s.* FROM sessions s JOIN events e ON e.session_id = s.id "
        "WHERE s.project_id = ? AND s.side = 0 AND e.kind IN ('user', 'assistant', 'limit') "
        "ORDER BY e.ts DESC, e.id DESC LIMIT 1", project_id)


def status(store: Store, cwd=None) -> dict:
    project = store.project_for(cwd or os.getcwd())
    out = {"enabled": bool(project), "root": project["root"] if project else os.path.realpath(cwd or os.getcwd()),
           "projects": [p["root"] for p in store.all("SELECT root FROM projects ORDER BY root")],
           "limits": watch.active_limits(store) if project else []}
    if not project:
        return out
    watch.catch_up(store, project)
    if not store.paused(project["id"]):
        watch.ensure_running()
    counts = store.one("SELECT count(DISTINCT s.id) sessions, count(e.id) events, max(e.ts) saved FROM sessions s "
                       "LEFT JOIN events e ON e.session_id = s.id WHERE s.project_id = ?", project["id"])
    state, updated = store.state(project["id"])
    source = source_session(store, project["id"])
    out.update(paused=store.paused(project["id"]), sessions=counts["sessions"], events=counts["events"],
               saved=counts["saved"], state=state, state_updated=updated or None, now=time.time(),
               source=ADAPTERS[source["harness"]].TITLE if source else None, issues=len(issues.read(1000)))
    out["limits"] = watch.active_limits(store)
    return out
