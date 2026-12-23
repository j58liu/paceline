"""What Paceline can do, as plain functions. The terminal, the editor panel and the window all call these."""
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import issues, watch
from .adapters import ADAPTERS, Unsupported, environment, executable, version
from .store import Store, home

NEVER = 1e12  # a time that doesn't come


class Problem(Exception):
    """Something the person can fix. The message says what happened, and fix says what to do."""

    def __init__(self, message: str, fix: str = ""):
        super().__init__(message)
        self.fix = fix


class NeedsConfirmation(Problem):
    """The person has to agree first, because context would move to a different account."""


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
    count = lambda: store.one("SELECT count(DISTINCT s.id) sessions, count(*) events FROM events e JOIN sessions s ON s.id = e.session_id "
                              "WHERE s.project_id = ?", project["id"])
    before = count()["events"]
    watch.ensure_running()  # first, so a long import goes on even if this process is stopped
    watch.catch_up(store, project, wait=600)
    now = count()
    return {"root": project["root"], "already": bool(already), "imported": now["events"] - before, "sessions": now["sessions"]}


def pause(store: Store, project, on: bool) -> dict:
    if on:
        watch.catch_up(store, project)  # keep what happened before the pause
    store.set_paused(project["id"], on)
    if not on:
        watch.ensure_running()
    return {"root": project["root"], "paused": on}


def forget(store: Store, project) -> dict:
    for packet in (home() / "packets").glob(f"{project['id']}-*"):
        shutil.rmtree(packet, ignore_errors=True)
    with watch.lock(f"project-{project['id']}", 60):  # not while its history is still being read
        store.forget(project["id"])
    store.db.execute("DELETE FROM meta WHERE key = ?", (f"opened:{project['id']}",))  # a later project can get the same number
    return {"root": project["root"], "removed": True}


def source_session(store: Store, project_id: int):
    """The conversation with the newest recorded message, which is what a switch carries over."""
    return store.one(
        "SELECT s.*, e.ts last FROM sessions s JOIN events e ON e.session_id = s.id "
        "WHERE s.project_id = ? AND s.side = 0 AND e.kind IN ('user', 'assistant', 'limit') "
        "ORDER BY e.ts DESC, e.id DESC LIMIT 1", project_id)


def mark_opened(store: Store, switch_id: int, project_id: int | None = None) -> None:
    """Remember where the person went. The session they opened has nothing recorded yet, so nothing else says so."""
    row = store.one("SELECT project_id, profile_id FROM switches WHERE id = ?", switch_id)
    if row and project_id in (None, row["project_id"]):
        store.set_meta(f"opened:{row['project_id']}", {"profile": row["profile_id"], "ts": time.time()})


def current_profile(store: Store, project_id: int):
    """The account the person is in: the one they last switched to, unless another conversation was used after that."""
    source, opened = source_session(store, project_id), store.get_meta(f"opened:{project_id}")
    profile = opened["profile"] if opened and (not source or opened["ts"] > source["last"]) else source and source["profile_id"]
    return store.one("SELECT * FROM profiles WHERE id = ?", profile) if profile else None


def status(store: Store, cwd=None) -> dict:
    project = store.project_for(cwd or os.getcwd())
    out = {"enabled": bool(project), "root": project["root"] if project else os.path.realpath(cwd or os.getcwd()),
           "projects": [p["root"] for p in store.all("SELECT root FROM projects ORDER BY root")],
           "limits": [], "limited": False}
    if not project:
        return out
    watch.catch_up(store, project)
    if not store.paused(project["id"]):
        watch.ensure_running()
    counts = store.one("SELECT count(DISTINCT e.session_id) sessions, count(e.id) events, max(e.ts) saved FROM sessions s "
                       "LEFT JOIN events e ON e.session_id = s.id WHERE s.project_id = ?", project["id"])
    kinds = store.one("SELECT count(DISTINCT s.id) conversations, sum(e.kind = 'user') messages, sum(e.kind = 'assistant') replies, sum(e.kind = 'tool') actions "
                      "FROM sessions s JOIN events e ON e.session_id = s.id WHERE s.project_id = ? AND s.side = 0", project["id"])
    state, updated = store.state(project["id"])
    source = source_session(store, project["id"])
    account = current_profile(store, project["id"])
    out.update(paused=store.paused(project["id"]), sessions=counts["sessions"], events=counts["events"],
               counts={k: kinds[k] or 0 for k in kinds.keys()}, recent=recent(store, project),
               saved=counts["saved"], state=state, state_updated=updated or None, now=time.time(),
               source=name_of(account) if account else ADAPTERS[source["harness"]].TITLE if source else None, issues=len(issues.read(1000)))
    # Only the agent in use calls for a switch. After moving on, an earlier agent's limit is just a detail.
    used = account and account["id"]
    out["limits"] = sorted(watch.active_limits(store), key=lambda x: x["profile_id"] != used)
    out["limited"] = any(x["profile_id"] == used for x in out["limits"])
    return out


_DID = {"Bash": "ran a command", "exec": "ran a command", "exec_command": "ran a command", "shell": "ran a command", "run_command": "ran a command",
        "Read": "read a file", "Grep": "searched the files", "Glob": "searched the files", "WebSearch": "searched the web", "web_search": "searched the web",
        "WebFetch": "read a web page", "Agent": "started a helper", "Task": "started a helper"}
_SAYS_WHAT = ("description", "file_path", "path", "pattern", "query", "url", "command", "cmd")
EDITOR_NOTE = re.compile(r"<(ide_\w+|system-reminder)>.*?</\1>", re.S)  # added by the agent's editor, not typed by the person


def recent(store: Store, project, limit: int = 20) -> list[dict]:
    """What was just saved, newest first, in words anyone can follow. "saved" is the stored text itself."""
    found = []
    for s in store.all("SELECT s.id, s.harness, s.side, p.label, (SELECT max(ts) FROM events WHERE session_id = s.id) last FROM sessions s "
                       "LEFT JOIN profiles p ON p.id = s.profile_id WHERE s.project_id = ? ORDER BY last DESC LIMIT ?", project["id"], limit):
        agent = ADAPTERS[s["harness"]].TITLE + (f" ({s['label']})" if s["label"] not in (None, "default") else "") + (" helper" if s["side"] else "")
        for e in store.all("SELECT id, ts, kind, text, meta FROM events WHERE session_id = ? "
                           "AND kind IN ('user', 'assistant', 'tool', 'limit') ORDER BY ts DESC, id DESC LIMIT ?", s["id"], limit):
            who, text, icon = agent, e["text"], s["harness"]
            if e["kind"] == "user":
                if s["side"]:
                    continue  # the main agent wrote this, not the person
                who, text, icon = "You", EDITOR_NOTE.sub("", text), "you"
            elif e["kind"] == "limit":
                who, icon = f"{agent} reached its usage limit", "pause"
            elif e["kind"] == "tool":
                who, text, icon = _action(agent, project["root"], e)
            text = " ".join(text.split())
            if text:
                found.append({"id": e["id"], "ts": e["ts"], "who": who, "icon": icon, "text": text[:200], "saved": e["text"][:1500], "cut": len(e["text"]) > 1500})
    return sorted(found, key=lambda x: (x["ts"], x["id"]), reverse=True)[:limit]


def _action(agent: str, root: str, event) -> tuple[str, str, str]:
    meta, folder = json.loads(event["meta"]), root.rstrip(os.sep) + os.sep
    name, files = str(meta.get("name") or "a tool"), meta.get("files") or []
    if files:
        return f"{agent} changed {'a file' if len(files) == 1 else f'{len(files)} files'}", ", ".join(f.removeprefix(folder) for f in files), "edit"
    text = event["text"]
    try:
        given = json.loads(text)
        text = next((given[k] for k in _SAYS_WHAT if isinstance(given.get(k), str) and given[k]), name)
    except (ValueError, AttributeError):
        pass  # not every agent sends its input as JSON
    return f"{agent} {_DID.get(name, f'used {name}')}", text.replace(folder, "") or name, "terminal"


# --- profiles: one per account, each with its own config folder

def name_of(profile) -> str:
    title = ADAPTERS[profile["harness"]].TITLE
    return title if profile["label"] == "default" else f"{title} ({profile['label']})"


def list_profiles(store: Store) -> list[dict]:
    return [{"id": p["harness"] if p["label"] == "default" else f"{p['harness']}:{p['label']}", "title": name_of(p), "folder": p["folder"]} for p in store.profiles()]


def add_profile(store: Store, harness: str, label: str, folder: str = "") -> dict:
    """Without a folder, one is made for the account, such as ~/.claude-work."""
    if harness not in ADAPTERS:
        raise Problem(f"Paceline doesn't know '{harness}'.", f"Choose one of: {', '.join(ADAPTERS)}.")
    adapter = ADAPTERS[harness]
    if not adapter.ENV:
        raise Problem(f"{adapter.TITLE} has no documented way to keep a second account in its own folder.", "Paceline supports one account for it.")
    if not re.fullmatch(r"[\w-]{1,30}", label):
        raise Problem("A profile name can only use letters, numbers, - and _.", "Pick a short name such as work.")
    path = os.path.realpath(os.path.expanduser(folder or f"~/.{harness}-{label}"))
    if folder and not os.path.isdir(path):
        raise Problem(f"There is no folder at {path}.", f"Sign in there first by running: {adapter.ENV}={shlex.quote(path)} {adapter.LOGIN}")
    store.profiles()  # makes sure the default ones exist
    for old in store.all("SELECT * FROM profiles WHERE harness = ?", harness):
        if old["label"] == label:
            raise Problem(f"There is already a profile called {name_of(old)}.", "Choose another name.")
        if os.path.realpath(old["folder"]) == path:
            raise Problem(f"{path} already belongs to {name_of(old)}.", "Each profile needs its own folder.")
    os.makedirs(path, mode=0o700, exist_ok=True)
    store.db.execute("INSERT INTO profiles(harness, label, folder) VALUES (?, ?, ?)", (harness, label, path))
    store.db.execute("UPDATE projects SET scanned = 0")  # look for earlier sessions in the new folder too
    return {"id": f"{harness}:{label}", "title": f"{adapter.TITLE} ({label})", "folder": path}


def remove_profile(store: Store, target: str) -> dict:
    from . import setup

    profile = profile_for(store, target)
    if profile["label"] == "default":
        raise Problem("The default profile can't be removed.", "Run `paceline uninstall` to disconnect it.")
    setup.uninstall(store, only=profile["id"])
    store.db.execute("DELETE FROM profiles WHERE id = ?", (profile["id"],))
    return {"title": name_of(profile), "folder": profile["folder"]}


def sign_in(store: Store, target: str) -> int:
    """Run the agent's own sign-in for one account. Paceline never sees the credentials."""
    profile = profile_for(store, target)
    adapter = ADAPTERS[profile["harness"]]
    exe = executable(adapter)
    if not exe:
        raise Problem(*blocker(profile))
    return subprocess.run([exe, *adapter.LOGIN.split()[1:]], env=environment(adapter, profile["folder"])).returncode


# --- switching

def profile_for(store: Store, target: str):
    """'codex' or 'claude:work'."""
    harness, _, label = target.partition(":")
    if harness not in ADAPTERS:
        raise Problem(f"Paceline doesn't know '{harness}'.", f"Choose one of: {', '.join(ADAPTERS)}.")
    found = [p for p in store.profiles() if p["harness"] == harness and p["label"] == (label or "default")]
    if not found:
        raise Problem(f"There is no {ADAPTERS[harness].TITLE} profile called '{label}'.", "Run `paceline profile list` to see your profiles.")
    return found[0]


def blocker(profile) -> tuple[str, str]:
    """What stops a switch to this profile, and the one step that fixes it."""
    adapter = ADAPTERS[profile["harness"]]
    if not executable(adapter):
        return f"{adapter.TITLE} isn't installed.", f"Install it so that the `{adapter.COMMAND}` command works, then try again."
    if adapter.signed_in(profile["folder"]) is False:
        prefix = f"{adapter.ENV}={shlex.quote(profile['folder'])} " if profile["label"] != "default" else ""
        return f"{adapter.TITLE} isn't signed in.", f"Run `{prefix}{adapter.LOGIN}` in a terminal, then try again."
    return "", ""


def targets(store: Store, project) -> list[dict]:
    """Where the person could continue, best choices first."""
    here = current_profile(store, project["id"])
    limited = {x["profile_id"] for x in watch.active_limits(store)}
    limit_here = bool(here and here["id"] in limited)
    profiles = [p for p in store.profiles() if not (here and p["id"] == here["id"])
                # At a limit, only offer a different service. Another account can still be named explicitly.
                and not (limit_here and p["harness"] == here["harness"])]
    with ThreadPoolExecutor(max_workers=4) as pool:
        blocked = list(pool.map(blocker, profiles))
    out = []
    for p, (problem, fix) in zip(profiles, blocked):
        installed = executable(ADAPTERS[p["harness"]])
        out.append({"id": p["harness"] if p["label"] == "default" else f"{p['harness']}:{p['label']}", "title": name_of(p),
                    "ready": not problem, "problem": problem, "fix": fix, "sign_in": bool(problem and installed), "limited": p["id"] in limited})
    return sorted(out, key=lambda t: (not t["ready"], t["limited"]))


def size_for(store: Store, size=None) -> str:
    """The size asked for, or the one the person chose last."""
    from . import packet

    size = size or store.get_meta("size", "short")
    if size not in packet.SIZES:
        raise Problem(f"There is no handoff size called '{size}'.", f"Choose one of: {', '.join(packet.SIZES)}.")
    return size


def preview(store: Store, project, target: str, budget=None, session=None, size=None) -> dict:
    from . import packet

    profile, size = profile_for(store, target), size_for(store, size)
    watch.catch_up(store, project, wait=60)
    sizes = {s: packet.build(store, project, profile["harness"], None, session, s) for s in packet.SIZES}
    p = packet.build(store, project, profile["harness"], budget, session) if budget else sizes[size]
    state, updated = store.state(project["id"])
    messages = sum(t["kind"] != "tool" for t in p.turns)
    return {"target": target, "title": name_of(profile), "source": p.source, "tokens": p.used, "window": p.window,
            "percent": round(100 * p.used / p.window), "account_change": account_change(store, project, profile, session), "messages": messages, "tools": len(p.turns) - messages, "left_out": p.left_out,
            "size": size, "sizes": {s: built.used for s, built in sizes.items()},
            "state": state, "state_updated": updated or None, "files": files_touched(store, project, 60), "text": p.markdown()}


def edit_state(store: Store, project, goal=None, next_step=None) -> dict:
    return store.save_state(project["id"], {"goal": goal, "next_step": next_step}, "person")


def account_change(store: Store, project, profile, session=None) -> str:
    """Describe the move if it crosses accounts, so work code can't end up in a personal account by accident."""
    source = store.one("SELECT * FROM sessions WHERE id = ?", session) if session else source_session(store, project["id"])
    if not source:
        return ""
    origin = store.one("SELECT * FROM profiles WHERE id = ?", source["profile_id"])
    if not origin:
        return f"This moves the conversation to {name_of(profile)}. It came from an account that was removed from Paceline, so it may be a different one."
    if origin["label"] == profile["label"]:
        return ""
    return f"This moves the conversation from {name_of(origin)} to {name_of(profile)}, which is a different account."


def prepare(store: Store, project, target: str, budget=None, session=None, confirmed=False, size=None) -> dict:
    """Create the target session without opening it. A size chosen here is used again next time."""
    from . import packet

    profile, chosen, size = profile_for(store, target), size, size_for(store, size)
    watch.catch_up(store, project, wait=60)  # before asking, so the question is about what will really move
    source = source_session(store, project["id"])
    session = session or (source and source["id"])
    crossing = account_change(store, project, profile, session)
    if crossing and not confirmed:
        raise NeedsConfirmation(crossing, "Add --yes if that is what you want.")
    problem, fix = blocker(profile)
    if problem:
        raise Problem(problem, fix)
    built = packet.build(store, project, profile["harness"], budget, session, size)
    adapter, made = ADAPTERS[profile["harness"]], None

    def started(native_id, path):
        """Known from the first moment, so the watcher records nothing from it while the history is being written.
        If that fails halfway, it stays this way and the unfinished session is never mistaken for work."""
        store.session(project["id"], profile["harness"], native_id, path=path, profile_id=profile["id"], seeded=NEVER,
                      parent_id=built.session, parent_event=built.last_event)
    try:
        made = adapter.create and adapter.create(built, project["root"], profile["folder"], started)
    except (Unsupported, OSError, KeyError, TypeError) as e:
        issues.log(profile["harness"], "Could not create a native session, so the context packet is used instead", error=str(e), version=version(adapter))
    now = time.time()
    if made:
        stat = os.stat(made["path"])
        store.session(project["id"], profile["harness"], made["native_id"], offset=stat.st_size, inode=stat.st_ino, seeded=now)
    row = store.db.execute(
        "INSERT INTO switches(project_id, profile_id, ts, parent_id, parent_event, native_id, native, packet) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (project["id"], profile["id"], now, built.session, built.last_event, made and made["native_id"], made and json.dumps(made["arguments"]), built.markdown()))
    if chosen:
        store.set_meta("size", chosen)
    paused = store.paused_since(project["id"])
    return {"switch": row.lastrowid, "title": name_of(profile), "harness": profile["harness"], "note": adapter.NOTE if made or profile["harness"] == "antigravity" else "",
            # An editor extension reads the default folder only, so another account always opens in a terminal.
            "session": made["native_id"] if made and profile["label"] == "default" else "", "source": built.source, "native": bool(made), "tokens": built.used, "window": built.window,
            "left_out": built.left_out, "warnings": (made["warnings"] if made else []) + ([f"Recording is paused, so work since {stamp(paused)} wasn't carried over."] if paused else []), "command": f"paceline open {row.lastrowid}"}


def open_switch(store: Store, switch_id: int) -> int:
    """Run the target harness in this terminal. If the native session won't open, start a fresh one with the packet."""
    row = store.one("SELECT w.*, p.harness, p.folder, p.label, j.root FROM switches w JOIN profiles p ON p.id = w.profile_id "
                    "JOIN projects j ON j.id = w.project_id WHERE w.id = ?", switch_id)
    if not row:
        raise Problem(f"There is no prepared switch number {switch_id}.", "Run `paceline switch` again.")
    adapter = ADAPTERS[row["harness"]]
    mark_opened(store, switch_id)
    print(f"Opening {adapter.TITLE}. {adapter.NOTE if row['native'] or row['harness'] == 'antigravity' else ''}\n", flush=True)
    if row["native"]:
        started = time.monotonic()
        code = _foreground(adapter, row, json.loads(row["native"]))
        # A session that can't be resumed fails at once. Anything later is the person closing it.
        if code == 0 or time.monotonic() - started > 8:
            return code
        issues.log(row["harness"], "The native session didn't open, so the context packet is used instead", exit_code=code, version=version(adapter))
        print(f"\n{adapter.TITLE} couldn't open the prepared session. Starting a new one with the same context.\n")
    packets = home() / "packets"
    packets.mkdir(mode=0o700, exist_ok=True)
    for old in packets.iterdir():
        if time.time() - old.stat().st_mtime > 86400:
            shutil.rmtree(old, ignore_errors=True)
    # Its own folder, so an agent that is given access to it sees this packet and no other.
    folder = packets / f"{row['project_id']}-{switch_id}"
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / "context.md"
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        f.write(row["packet"])
    fresh = adapter.fallback(path)
    store.db.execute("UPDATE switches SET ts = ?, native_id = ?, claimed = 0 WHERE id = ?", (time.time(), fresh["native_id"], switch_id))
    if fresh["native_id"]:
        store.session(row["project_id"], row["harness"], fresh["native_id"], profile_id=row["profile_id"], parent_id=row["parent_id"], parent_event=row["parent_event"])
    return _foreground(adapter, row, fresh["arguments"])


def _foreground(adapter, row, arguments) -> int:
    exe = executable(adapter)
    if not exe:
        raise Problem(*blocker(row))
    # Ctrl+C belongs to the harness while it runs. A handler, unlike SIG_IGN, isn't inherited by it.
    before = signal.signal(signal.SIGINT, lambda *_: None)
    try:
        return subprocess.run([exe, *arguments], cwd=row["root"], env=environment(adapter, row["folder"])).returncode
    finally:
        signal.signal(signal.SIGINT, before)
