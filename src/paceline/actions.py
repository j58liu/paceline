"""What the panel can ask for. The window calls this directly and the editor extension runs `paceline call`."""
import os
import secrets
import time
from pathlib import Path

from . import __version__, core, issues, setup, watch
from .store import Store


def call(store: Store, name: str, params: dict) -> dict:
    """Never raises: problems come back as {"error", "fix", "confirm"} for the panel to explain."""
    try:
        if name not in ACTIONS:
            raise core.Problem(f"Unknown action: {name}", "Update Paceline and the extension to the same version.")
        return ACTIONS[name](store, params)
    except core.Problem as e:
        return {"error": str(e), "fix": e.fix, "confirm": isinstance(e, core.NeedsConfirmation)}
    except Exception as e:
        issues.log("panel", f"{name} failed", error=repr(e))
        return {"error": "Something went wrong. Your saved context is safe.", "fix": "Try again. `paceline issues` has the details.", "confirm": False}


def _project(store, params):
    return core.project_at(store, params.get("project"))


def _status(store, params):
    project = store.project_for(params.get("project"))
    if params.get("editor") and project:
        store.set_meta(f"editor_seen:{project['id']}", time.time())
    result = core.status(store, params.get("project"))
    if params.get("editor") and result["limited"] and not result["paused"]:
        watch.mark_announced(store, result["limits"][0])  # the extension shows a notification for this reply
    result["connect"] = setup.unconnected(store)
    result["accounts"] = [p for p in core.list_profiles(store) if ":" in p["id"]]
    result["name"] = os.path.basename(result["root"]) or result["root"]
    result["size"] = core.size_for(store)
    return result


def _switch(store, params):
    project = _project(store, params)
    if params.get("goal") is not None or params.get("next_step") is not None:
        core.edit_state(store, project, params.get("goal"), params.get("next_step"))
    return {**core.prepare(store, project, params["target"], confirmed=bool(params.get("confirmed")), size=params.get("size")), "root": project["root"]}


def _setup(store, params):
    """Makes the changes it finds itself, never ones sent by the page."""
    planned = setup.changes(store)
    failed = [c["text"] for c in planned if not setup.apply(store, c)]
    return {"failed": failed, "trust_codex": any(c["harness"] == "codex" and c["kind"] == "hooks" for c in planned)}


def _add_account(store, params):
    r = core.add_profile(store, params["agent"], params["name"])
    for change in setup.changes(store):
        if change["folder"] == r["folder"]:
            setup.apply(store, change)
    return r


ACTIONS = {
    "status": _status,
    "targets": lambda store, p: {"targets": core.targets(store, _project(store, p))},
    "preview": lambda store, p: core.preview(store, _project(store, p), p["target"], size=p.get("size")),
    "switch": _switch,
    "opened": lambda store, p: core.mark_opened(store, int(p["switch"]), _project(store, p)["id"]) or {},
    "enable": lambda store, p: core.enable(store, p.get("project")),
    "pause": lambda store, p: core.pause(store, _project(store, p), bool(p.get("on"))),
    "remove": lambda store, p: core.forget(store, _project(store, p)),
    "setup_plan": lambda store, p: {"changes": [c["text"] for c in setup.changes(store)]},
    "setup": _setup,
    "disconnect": lambda store, p: {"done": setup.uninstall(store)},
    "add_account": _add_account,
    "remove_account": lambda store, p: core.remove_profile(store, p["id"]),
    "panel": lambda store, p: {"html": html(), "version": __version__},
}


def html(evaluate: bool = False) -> str:
    """The whole panel as one page. Only its own script can run, so text from a transcript never can.

    evaluate is for the window: its library returns results to the page through eval()."""
    folder, nonce = Path(__file__).parent / "panel", secrets.token_urlsafe(16)
    page = (folder / "index.html").read_text(encoding="utf-8")
    for name in ("panel.css", "panel.js"):
        page = page.replace(f"/*{name}*/", (folder / name).read_text(encoding="utf-8"))
    if evaluate:
        page = page.replace("script-src 'nonce-NONCE'", "script-src 'nonce-NONCE' 'unsafe-eval'")
    return page.replace("NONCE", nonce)
