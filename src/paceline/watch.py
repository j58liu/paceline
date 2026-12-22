"""Copies new transcript records into the store, once per command and continuously in the background."""
import contextlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import issues
from .adapters import ADAPTERS, read_records
from .store import Store, home

IDLE_EXIT = 30 * 60
BATCH = 500


def catch_up(store: Store, project, full: bool = True) -> list:
    """Read everything new for one project. full also looks for sessions not seen before."""
    if store.paused(project["id"]):
        return []
    started, new = time.time(), []
    tracked = store.all("SELECT * FROM sessions WHERE project_id = ? AND path IS NOT NULL", project["id"])
    for session in tracked:
        new += read_session(store, session)
    if full:
        known = {s["path"] for s in tracked}
        for profile in store.profiles():
            for path in ADAPTERS[profile["harness"]].files(profile["folder"], project["root"]):
                try:
                    if str(path) in known or path.stat().st_mtime < project["scanned"] - 5:
                        continue
                except OSError:
                    continue
                session = register(store, profile, path, only=project["id"])
                if session:
                    new += read_session(store, session)
        store.db.execute("UPDATE projects SET scanned = ? WHERE id = ?", (started, project["id"]))
    return new


def register(store: Store, profile, path, only=None):
    """Start tracking a transcript if it belongs to an enabled project."""
    info = ADAPTERS[profile["harness"]].describe(path)
    project = store.project_for(info["cwd"]) if info else None
    if not project or (only and project["id"] != only):
        return None
    native = info["native_id"]
    old = store.one("SELECT path FROM sessions WHERE project_id = ? AND harness = ? AND native_id = ?",
                    project["id"], profile["harness"], native)
    if old and old["path"] and old["path"] != str(path) and os.path.exists(old["path"]):
        native = f"{native}:{Path(path).parent.name}"  # the same session continued from another folder
    session = store.session(project["id"], profile["harness"], native, path=str(path), profile_id=profile["id"], side=int(info["side"]))
    if not old and not info["side"] and time.time() - os.stat(path).st_mtime < 600:
        store.claim(session)
    return session


def read_session(store: Store, session) -> list:
    adapter = ADAPTERS[session["harness"]]
    try:
        stat = os.stat(session["path"])
    except OSError:
        return []
    offset = session["offset"]
    if stat.st_size < offset or (session["inode"] and stat.st_ino != session["inode"]):
        offset = 0  # the file was rewritten; events already stored are recognised by their key
    if stat.st_size == offset:
        return []
    pauses = store.all("SELECT start, end FROM pauses WHERE project_id = ?", session["project_id"])
    window_of = getattr(adapter, "window", lambda record: None)
    new, batch, position = [], [], {"inode": stat.st_ino}

    def save():
        new.extend((session, e) for e in store.add_events(session["id"], batch, **position))
        batch.clear()

    try:
        for count, (key, record, after) in enumerate(read_records(session["path"], offset), 1):
            position["offset"] = after
            if record is not None:
                try:
                    events = adapter.parse(record, key)
                    window = window_of(record)
                except Exception as e:  # one odd record must not stop capture
                    issues.log(session["harness"], "Could not parse a record", once=True, error=repr(e), type=str(record.get("type")))
                    events, window = [], None
                if window:
                    position["window"] = window
                for e in events:
                    e.ts = e.ts or stat.st_mtime
                    if e.ts > session["seeded"] and not any(p["start"] <= e.ts and (p["end"] is None or e.ts <= p["end"]) for p in pauses):
                        batch.append(e)
            if count % BATCH == 0:
                save()
        save()
    except OSError as e:
        issues.log("capture", "Could not read a transcript", once=True, error=str(e))
    return new


# --- limits

def active_limits(store: Store) -> list[dict]:
    """Profiles that have reached a usage limit and haven't been used successfully since."""
    out, now = [], time.time()
    for p in store.profiles():
        last = store.one("SELECT e.ts, e.text, e.meta FROM events e JOIN sessions s ON s.id = e.session_id "
                         "WHERE s.profile_id = ? AND e.kind = 'limit' ORDER BY e.ts DESC LIMIT 1", p["id"])
        if not last:
            continue
        resets = json.loads(last["meta"]).get("resets_at")
        if now > (resets or last["ts"] + 3600):
            continue
        if store.one("SELECT 1 FROM events e JOIN sessions s ON s.id = e.session_id "
                     "WHERE s.profile_id = ? AND e.kind = 'assistant' AND e.ts > ? LIMIT 1", p["id"], last["ts"]):
            continue
        out.append({"harness": p["harness"], "profile": p["label"], "profile_id": p["id"], "ts": last["ts"], "resets_at": resets})
    return out


def announce_limits(store: Store, new: list) -> None:
    from .adapters import executable

    for session, event in new:
        if event.kind != "limit" or time.time() - event.ts > 300:
            continue
        key, mark = f"notified:{session['profile_id']}", event.meta.get("resets_at") or 0
        last = store.get_meta(key)
        if last and (last["resets_at"] == mark and mark or time.time() - last["ts"] < 3600):
            continue
        store.set_meta(key, {"resets_at": mark, "ts": time.time()})
        if time.time() - store.get_meta(f"editor_seen:{session['project_id']}", 0) < 20:
            continue  # an editor has this project open and shows its own notification, with buttons
        others = [a.TITLE for name, a in ADAPTERS.items() if name != session["harness"] and executable(a)]
        where = f"Continue in {' or '.join(others)}: open Paceline." if others else "Open Paceline to see your options."
        notify(f"{ADAPTERS[session['harness']].TITLE} reached its limit", f"Your context is saved. {where}")


def notify(title: str, text: str) -> bool:
    if sys.platform == "darwin":
        # Passed as arguments, so nothing in the text is run as a script.
        script = "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run"
        command = ["osascript", "-e", script, title, text]
    elif shutil.which("notify-send"):
        command = ["notify-send", "--", title, text]
    else:
        issues.log("notifications", f"Desktop notifications aren't supported on {sys.platform}", once=True)
        return False
    try:
        return subprocess.run(command, capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired) as e:
        issues.log("notifications", "Could not show a notification", error=str(e))
        return False


# --- background process

@contextlib.contextmanager
def single_instance():
    """Yields True if this process holds the watcher lock. The system releases it if the process dies."""
    with open(home() / "watch.lock", "a+") as f:
        try:
            if os.name == "nt":
                import msvcrt

                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


def running() -> bool:
    with single_instance() as free:
        return not free


def ensure_running() -> None:
    if running():
        return
    options = {"creationflags": 0x00000208} if os.name == "nt" else {"start_new_session": True}
    subprocess.Popen([sys.executable, "-m", "paceline", "watch"], cwd=home(), stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **options)


def loop(interval: float = 1.0, idle_exit: float = IDLE_EXIT) -> None:
    for _ in range(5):  # running() holds the lock for a moment, so one refusal doesn't mean another watcher exists
        with single_instance() as free:
            if free:
                return _loop(interval, idle_exit)
        time.sleep(0.2)


def _loop(interval, idle_exit):
    store, last_activity, last_full, failures = Store(), time.time(), 0.0, 0
    while time.time() - last_activity < idle_exit:
        try:
            full = time.time() - last_full >= 5
            for project in store.all("SELECT * FROM projects"):
                new = catch_up(store, project, full)
                if new:
                    last_activity = time.time()
                    announce_limits(store, new)
            if full:
                last_full = time.time()
            failures = 0
        except Exception as e:
            failures += 1
            issues.log("watcher", "Capture pass failed", error=repr(e))
            if failures >= 10:
                issues.log("watcher", "Stopped after repeated failures", fix="The next session or Paceline command starts it again.")
                break
        time.sleep(interval * (1 + failures))
    store.close()
