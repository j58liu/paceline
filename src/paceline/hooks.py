"""Runs inside each harness at session start and on each prompt. It must be quick and must never get in the way."""
import json
import sys
import time

from . import core, issues, watch
from .adapters import ADAPTERS
from .store import Event, Store

REMIND_EVERY, REMIND_ACTIONS = 5, 150  # user turns or tool calls without a state update
LIMIT = 7000  # characters: under Claude's 10,000 and Codex's roughly 2,500 tokens

HOW = ("When the goal, the plan, a decision, a ruled-out approach, an open problem or the next step changes, call Paceline's "
       "update_state tool with project set to the folder above. Include the reason for each decision and ruled-out approach. "
       "Use search_history to look up earlier work.")


def run(harness: str) -> None:
    """Always prints valid output and never raises, so a Paceline fault can't block the agent."""
    output = {}
    try:
        data = json.loads(sys.stdin.read() or "{}")
        store = Store()
        try:
            text = respond(store, harness, data)
        finally:
            store.close()
        if text:
            output = wrap(harness, event_name(data), text)
    except Exception as e:
        issues.log("hooks", f"The {harness} hook failed", error=repr(e))
    print(json.dumps(output))


def event_name(data: dict) -> str:
    return data.get("hook_event_name") or data.get("hookEventName") or ""


def wrap(harness: str, event: str, text: str) -> dict:
    if harness == "antigravity":
        return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


def respond(store: Store, harness: str, data: dict) -> str:
    folders = [data.get("cwd"), *(data.get("workspacePaths") or [])]
    project = next(filter(None, map(store.project_for, folders)), None)
    if not project or store.paused(project["id"]):
        return ""
    watch.ensure_running()
    if harness == "antigravity":
        session = register(store, project, data)
        if session and event_name(data) == "Stop" and ADAPTERS["antigravity"].is_limit(data.get("error")):
            limit = Event(f"stop:{time.time()}", time.time(), "limit", str(data["error"]), {"resets_at": None})
            store.add_events(session["id"], [limit])
            watch.announce_limits(store)
    event = event_name(data)
    if event == "SessionStart":
        return start(store, project)
    if event == "UserPromptSubmit" or (event == "PreInvocation" and data.get("invocationNum") == 0):
        return remind(store, project)
    return ""


def register(store: Store, project, data: dict):
    """Antigravity transcripts don't name their project, so the hook is what links them."""
    if not data.get("conversationId") or not data.get("transcriptPath"):
        return None
    profile = next(p for p in store.profiles() if p["harness"] == "antigravity")
    session = store.session(project["id"], "antigravity", data["conversationId"], profile_id=profile["id"],
                            path=ADAPTERS["antigravity"].best_file(data["transcriptPath"]))
    if event_name(data) == "SessionStart":
        store.claim(session)
    return session


def start(store: Store, project) -> str:
    state, updated = store.state(project["id"])
    saved = core.state_text(state) if updated else "Nothing saved yet. Save the goal once it is clear."
    head = ("Paceline is recording this project so another coding agent can continue the work if this one stops.\n"
            f"Project folder: {project['root']}\n\n")
    return f"{head}State saved earlier, which may be out of date:\n{core.clip(saved, LIMIT - len(head) - len(HOW) - 60)}\n\n{HOW}"


def remind(store: Store, project) -> str:
    """Says so on every prompt while the state is missing or old. Once every few turns turned out to be never, in a long working session."""
    _, updated = store.state(project["id"])
    if not updated:
        return ("Paceline has no goal saved for this work yet. Save the goal and the next step now with its update_state tool, "
                f"so another agent could continue if this one stops.\nProject folder: {project['root']}")
    done = store.one("SELECT sum(e.kind = 'user') turns, sum(e.kind = 'tool') actions FROM events e JOIN sessions s ON s.id = e.session_id "
                     "WHERE s.project_id = ? AND s.side = 0 AND e.kind IN ('user', 'tool') AND e.ts > ?", project["id"], updated)
    turns, actions = done["turns"] or 0, done["actions"] or 0
    if turns < REMIND_EVERY and actions < REMIND_ACTIONS:
        return ""
    return (f"Paceline's saved state is {turns} turns and {actions} actions old. If it no longer matches the work, update it.\n"
            f"Project folder: {project['root']}\n{HOW}")
