"""The paceline command."""
import argparse
import json
import os
import sys
import time

from . import __version__, core, issues
from .core import Problem
from .store import Store, home


def ago(ts) -> str:
    if not ts:
        return "never"
    seconds = max(0, int(time.time() - ts))
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size:
            n = seconds // size
            return f"{n} {unit}{'s' if n != 1 else ''} ago"
    return "just now" if seconds < 5 else f"{seconds} seconds ago"


def count(n: int, noun: str) -> str:
    return f"{n:,} {noun}{'' if n == 1 else 's'}"


def show_status(s: dict) -> None:
    from .adapters import ADAPTERS

    if not s["enabled"]:
        print(f"Not recording  {s['root']}\nRun `paceline init` to start recording this project.")
        return
    print(f"{'Paused' if s['paused'] else 'Recording'}  {s['root']}")
    print(f"Last saved {ago(s['saved'])}: {count(s['events'], 'event')} from {count(s['sessions'], 'session')}")
    for limit in s["limits"]:
        until = f" until {time.strftime('%H:%M', time.localtime(limit['resets_at']))}" if limit["resets_at"] else ""
        print(f"Limit reached: {ADAPTERS[limit['harness']].TITLE}{until}")
    if s["state"]["goal"]:
        print(f"Goal: {s['state']['goal']}")
    if s["state"]["next_step"]:
        print(f"Next step: {s['state']['next_step']}")
    if s["paused"]:
        print("Run `paceline resume` to record again.")


def cmd_status(store, args):
    result = core.status(store, args.project)
    return result, lambda: show_status(result)


def cmd_init(store, args):
    r = core.enable(store, args.project)

    def show():
        print(f"{'Already recording' if r['already'] else 'Now recording'}  {r['root']}")
        if r["imported"]:
            print(f"Imported {count(r['imported'], 'event')} from {count(r['sessions'], 'earlier session')}.")
    return r, show


def cmd_pause(store, args):
    r = core.pause(store, core.project_at(store, args.project), True)
    return r, lambda: print(f"Paused  {r['root']}\nNothing is recorded until you run `paceline resume`.")


def cmd_resume(store, args):
    r = core.pause(store, core.project_at(store, args.project), False)
    return r, lambda: print(f"Recording  {r['root']}\nWhat happened while paused was not saved.")


def cmd_remove(store, args):
    project = core.project_at(store, args.project)
    if not args.yes:
        if args.json or not sys.stdin.isatty():
            raise Problem("Removing a project deletes everything Paceline saved for it.", "Add --yes to confirm.")
        print(f"This permanently deletes what Paceline saved for {project['root']}.")
        print("Your code and your Claude Code, Codex and Antigravity sessions are not touched.")
        if input("Delete it? [y/N] ").strip().lower() not in ("y", "yes"):
            return {"removed": False}, lambda: print("Nothing was deleted.")
    r = core.forget(store, project)
    return r, lambda: print(f"Deleted Paceline's data for {r['root']}.")


def cmd_issues(store, args):
    found = issues.read(args.limit)

    def show():
        if not found:
            print("No issues logged.")
        for i in found:
            print(f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(i.get('ts', 0)))}  {i.get('area')}: {i.get('problem')}")
            rest = {k: v for k, v in i.items() if k not in ("ts", "area", "problem", "fix") and v not in ("", None)}
            if rest:
                print("    " + ", ".join(f"{k}: {v}" for k, v in rest.items()))
            if i.get("fix"):
                print(f"    What to do: {i['fix']}")
    return found, show


def ask(question: str) -> bool:
    return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")


def cmd_setup(store, args):
    from . import setup

    found, missing = setup.profiles_to_set_up(store)
    planned = setup.changes(store)
    if args.json:
        if args.yes:
            planned = [{**c, "done": setup.apply(store, c)} for c in planned]
        return {"changes": planned, "missing": missing}, None
    if not found:
        raise Problem("No supported coding agent is installed.", "Install Claude Code, Codex or the Antigravity CLI, then run `paceline setup` again.")
    print("Found: " + ", ".join(dict.fromkeys(_titles()[p["harness"]] for p in found)))
    if missing:
        print("Not installed: " + ", ".join(missing))
    if not planned:
        print("Everything is already set up.")
    else:
        print("\nPaceline needs to make these changes. Existing files are backed up first.")
        for c in planned:
            print(f"  - {c['text']}")
        if args.dry_run:
            return {}, lambda: print("\nNothing was changed.")
        if not args.yes and not sys.stdin.isatty():
            raise Problem("Setup needs your confirmation.", "Run it in a terminal, or add --yes.")
        if not args.yes and not ask("\nMake these changes?"):
            return {}, lambda: print("Nothing was changed.")
        failed = [c for c in planned if not setup.apply(store, c)]
        for c in failed:
            print(f"Didn't work: {c['text']}. Run `paceline issues` for details.")
        if len(failed) < len(planned):
            print("Done. Run `paceline uninstall` to undo this at any time.")
        if any(c["harness"] == "codex" and c["kind"] == "hooks" for c in planned):
            print("\nOne step only you can do: open Codex, type /hooks, and trust the two Paceline hooks.\nCodex skips new hooks until you do. Recording works either way.")
    if not store.project_for(os.getcwd()) and sys.stdin.isatty() and not args.yes and ask(f"\nStart recording this folder now? {os.getcwd()}"):
        cmd_init(store, args)[1]()
    if store.project_for(os.getcwd()):
        print()
        return {}, cmd_status(store, args)[1]
    return {}, lambda: print("\nNext: go to a project folder and run `paceline init` to start recording it.")


def cmd_uninstall(store, args):
    from . import setup

    if not args.yes:
        if args.json or not sys.stdin.isatty():
            raise Problem("Uninstalling removes Paceline's hooks and MCP server.", "Add --yes to confirm.")
        if not ask("Remove Paceline's hooks and MCP server from your coding agents? What it recorded is kept."):
            return {"removed": []}, lambda: print("Nothing was changed.")
    done = setup.uninstall(store)

    def show():
        print("\n".join(done) or "There was nothing to remove.")
        print(f"Your recorded history is still in {home()}. Delete that folder to remove it too.")
    return {"removed": done}, show


def _titles() -> dict:
    from .adapters import ADAPTERS

    return {name: a.TITLE for name, a in ADAPTERS.items()}


def cmd_watch(store, args):
    from . import watch

    store.close()
    watch.loop()
    return {}, lambda: None


def parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="print machine-readable output")
    common.add_argument("--project", metavar="FOLDER", help="project folder (default: the current one)")
    p = argparse.ArgumentParser(prog="paceline", description="Switch between AI coding agents without losing context.")
    p.add_argument("--version", action="version", version=f"paceline {__version__}")
    sub = p.add_subparsers(dest="command", metavar="COMMAND")

    def add(name, run, text, **kw):
        c = sub.add_parser(name, parents=[common], help=text, description=text, **kw)
        c.set_defaults(run=run)
        return c

    add("init", cmd_init, "start recording this project and import its earlier sessions")
    add("status", cmd_status, "show whether this project is being recorded")
    add("pause", cmd_pause, "stop recording this project for now")
    add("resume", cmd_resume, "record this project again")
    add("remove", cmd_remove, "delete everything Paceline saved for this project").add_argument("--yes", action="store_true", help="don't ask")
    add("issues", cmd_issues, "show errors and unsupported features").add_argument("--limit", type=int, default=50)
    c = add("setup", cmd_setup, "connect Paceline to your coding agents")
    c.add_argument("--yes", action="store_true", help="don't ask")
    c.add_argument("--dry-run", action="store_true", help="show the changes without making them")
    add("uninstall", cmd_uninstall, "disconnect Paceline from your coding agents").add_argument("--yes", action="store_true", help="don't ask")
    sub.add_parser("hook").add_argument("harness", choices=("claude", "codex", "antigravity"))  # internal
    sub.add_parser("mcp")  # internal
    sub.add_parser("watch", parents=[common]).set_defaults(run=cmd_watch)  # internal
    return p


def main(argv=None) -> None:
    args = parser().parse_args(argv)
    if not args.command:
        args = parser().parse_args(["status"])
    if args.command == "hook":
        from . import hooks

        return hooks.run(args.harness)
    if args.command == "mcp":
        from . import mcp_server

        return mcp_server.serve()
    store = Store()
    try:
        result, show = args.run(store, args)
        print(json.dumps(result)) if args.json else show()
    except Problem as e:
        if args.json:
            print(json.dumps({"error": str(e), "fix": e.fix}))
        else:
            print(e, file=sys.stderr)
            if e.fix:
                print(e.fix, file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
