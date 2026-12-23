"""The paceline command."""
import argparse
import json
import os
import shlex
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


def count(n: int, noun: str, many: str = "") -> str:
    return f"{n:,} {noun if n == 1 else many or noun + 's'}"


def show_status(s: dict) -> None:
    from .adapters import ADAPTERS

    if not s["enabled"]:
        print(f"Not recording  {s['root']}\nRun `paceline init` to start recording this project.")
        return
    print(f"{'Paused' if s['paused'] else 'Recording'}  {s['root']}")
    c = s["counts"]
    print(f"Last saved {ago(s['saved'])}. So far: {count(c['messages'], 'message')} from you, {c['replies']:,} {'reply' if c['replies'] == 1 else 'replies'} "
          f"and {count(c['actions'], 'action')} in {count(c['conversations'], 'conversation')}")
    for e in s["recent"][:5]:
        print(f"  {ago(e['ts'])}  {e['who']}: {e['text'][:90]}{'…' if len(e['text']) > 90 else ''}")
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


def show_preview(p: dict, full: bool = False) -> None:
    if full:
        print(p["text"])
        return
    print(f"From {p['source']} to {p['title']}")
    print(f"  {count(p['messages'], 'message')} and {count(p['tools'], 'tool call')}, about {p['tokens']:,} tokens ({p['percent'] or 'under 1'}% of {p['title']}'s window)")
    if p["account_change"]:
        print(f"  {p['account_change']}")
    if p["left_out"]:
        print(f"  {count(p['left_out'], 'other message or action', 'other messages and actions')} stay in Paceline. The next agent can look them up.")
    print(f"  This is the {p['size']} size. With --size: " + ", ".join(f"{s} is about {n:,} tokens" for s, n in p["sizes"].items() if s != p["size"]) + ".")
    if p["files"]:
        print(f"  Files changed: {', '.join(p['files'][:6])}{' …' if len(p['files']) > 6 else ''}")
    s = p["state"]
    print(f"  Goal: {s['goal'] or 'not saved yet'}\n  Next step: {s['next_step'] or 'not saved yet'}")
    if s["decisions"] or s["ruled_out"]:
        print(f"  {count(len(s['decisions']), 'decision')}, {count(len(s['ruled_out']), 'ruled-out idea')}")


def cmd_preview(store, args):
    r = core.preview(store, core.project_at(store, args.project), args.agent, args.budget, args.session, args.size)
    return r, lambda: show_preview(r, args.full)


def cmd_edit(store, args):
    if args.goal is None and args.next_step is None:
        raise Problem("Nothing to change.", "Add --goal or --next-step.")
    r = core.edit_state(store, core.project_at(store, args.project), args.goal, args.next_step)
    return r, lambda: print("Saved.")


def cmd_switch(store, args):
    project = core.project_at(store, args.project)
    try:
        r = core.prepare(store, project, args.agent, args.budget, args.session, args.yes, args.size)
    except core.NeedsConfirmation as e:
        if args.json or not sys.stdin.isatty():
            raise
        if not ask(f"{e}\nContinue?"):
            return {}, lambda: print("Nothing was sent.")
        r = core.prepare(store, project, args.agent, args.budget, args.session, True, args.size)
    if args.json:
        return r, None
    print(f"Carrying over about {r['tokens']:,} tokens from {r['source']} to {r['title']}.")
    if not r["native"]:
        print(f"This starts a new {r['title']} session that reads the saved context.")
    for warning in r["warnings"]:
        print(f"Note: {warning}")
    if args.no_open:
        return r, lambda: print(f"Ready. Open it with: {r['command']}")
    sys.exit(core.open_switch(store, r["switch"]))


def cmd_profile(store, args):
    if args.action == "add":
        if not (args.agent and args.name):
            raise Problem("A profile needs an agent and a name.", "Example: paceline profile add claude work")
        r = core.add_profile(store, args.agent, args.name, args.folder or "")
        if args.json or not sys.stdin.isatty():
            return r, lambda: print(f"Added {r['title']}, using {r['folder']}.\nRun `paceline setup` to connect it.")
        return r, lambda: connect_account(store, r)
    if args.action == "remove":
        r = core.remove_profile(store, f"{args.agent}:{args.name or 'default'}")
        return r, lambda: print(f"Removed {r['title']}. Its folder and sign-in are untouched.")
    r = core.list_profiles(store)
    return r, lambda: [print(f"{p['id']}: {p['title']}, {p['folder']}") for p in r]


def connect_account(store, r: dict) -> None:
    """The rest of adding an account: sign in with the agent's own command, then set up."""
    from .adapters import ADAPTERS

    adapter = ADAPTERS[r["id"].partition(":")[0]]
    print(f"Added {r['title']}, using {r['folder']}.")
    if adapter.signed_in(r["folder"]) is False:
        print("\nNext, sign in to this account. Your browser may already be signed in to another one, so check which account it shows.")
        if ask(f"Run `{adapter.LOGIN}` for it now?"):
            core.sign_in(store, r["id"])
    print()
    cmd_setup(store, parser().parse_args(["setup"]))[1]()
    print(f"\nTo move work to it: paceline switch {r['id']}\nTo start it yourself: {adapter.ENV}={shlex.quote(r['folder'])} {adapter.COMMAND}")


def cmd_login(store, args):
    code = core.sign_in(store, args.agent)
    print("\nDone. You can close this and go back to Paceline." if code == 0 else "\nThe sign-in didn't finish. You can try again from Paceline.")
    sys.exit(code)


def cmd_open(store, args):
    sys.exit(core.open_switch(store, args.number))


def cmd_app(store, args):
    from . import window

    store.close()
    window.show(os.path.abspath(args.project or os.getcwd()))
    return {}, lambda: None


def cmd_call(store, args):
    from . import actions

    request = json.loads(sys.stdin.read())
    args.json = True
    return actions.call(store, request["name"], request.get("params") or {}), None


def cmd_targets(store, args):
    r = core.targets(store, core.project_at(store, args.project))
    return r, lambda: [print(f"{t['id']}: {'ready' if t['ready'] else t['problem']}") for t in r]


def menu(store) -> None:
    """Plain numbered choices, so it works over SSH and with screen readers."""
    if not store.project_for(os.getcwd()):
        show_status(core.status(store))
        if not ask("\nStart recording this folder now?"):
            return
        r = core.enable(store)
        print(f"Now recording  {r['root']}")
        if not r["imported"]:
            print("Work with your agent as usual. Run `paceline` again when you want to switch.")
            return
    while True:
        project = core.project_at(store)
        print()
        s = core.status(store)
        show_status(s)
        choices = core.targets(store, project) if s["source"] else []
        if choices:
            print(f"\nYou're in {s['source']} now. Continue in:")
            for i, t in enumerate(choices, 1):
                note = "ready" if t["ready"] else f"{t['problem']} {t['fix']}"
                print(f"  {i}  {t['title']}: {'at its usage limit' if t['limited'] and t['ready'] else note}")
        else:
            print("\nNothing to carry over yet. Work with your agent first." if not s["source"] else "\nNo other agent is available.")
        pause = "Record again" if s["paused"] else "Pause recording"
        print(f"\n  p  Preview what will be carried over\n  e  Correct the goal or next step\n  a  Add another account\n  s  {pause}\n  q  Quit")
        answer = input("\nChoose: ").strip().lower()
        try:
            if answer in ("q", ""):
                return
            if answer == "s":
                core.pause(store, project, not s["paused"])
            elif answer == "e":
                print("Press Enter to keep the current text.")
                goal = input(f"Goal [{s['state']['goal'] or 'none'}]: ").strip()
                step = input(f"Next step [{s['state']['next_step'] or 'none'}]: ").strip()
                if goal or step:
                    core.edit_state(store, project, goal or None, step or None)
            elif answer == "a":
                agent = input("Which agent, claude or codex? ").strip().lower()
                name = input("A short name for this account, such as work: ").strip()
                if agent and name:
                    cmd_profile(store, parser().parse_args(["profile", "add", agent, name]))[1]()
            elif answer == "p" and choices:
                print()
                show_preview(core.preview(store, project, choices[0]["id"]))
            elif answer.isdigit() and 1 <= int(answer) <= len(choices):
                chosen = choices[int(answer) - 1]
                if not chosen["ready"]:
                    print(f"\n{chosen['problem']} {chosen['fix']}")
                    continue
                return cmd_switch(store, parser().parse_args(["switch", chosen["id"]]))
            else:
                print("\nPlease choose one of the numbers or letters shown.")
        except Problem as e:
            print(f"\n{e} {e.fix}")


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
            print("\nOne step only you can do: open Codex, type /hooks, and trust Paceline's two hooks.\nCodex skips new hooks until you do. Recording works either way.")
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
    for name, run, text in (("switch", cmd_switch, "continue this work in another agent"), ("preview", cmd_preview, "show what a switch would carry over")):
        c = add(name, run, text)
        c.add_argument("agent", help="claude, codex or antigravity, or a profile such as claude:work")
        c.add_argument("--size", choices=("smallest", "short", "everything"),
                       help="how much to carry over (default: short, or the size you chose last). everything fills half of the target's window")
        c.add_argument("--budget", type=int, metavar="TOKENS", help="carry over up to this many tokens instead")
        c.add_argument("--session", type=int, help=argparse.SUPPRESS)
        if name == "switch":
            c.add_argument("--yes", action="store_true", help="agree to move the conversation to a different account")
            c.add_argument("--no-open", action="store_true", help="prepare the session without opening it")
        else:
            c.add_argument("--full", action="store_true", help="print the full text")
    c = add("profile", cmd_profile, "keep several accounts apart, such as work and personal")
    c.add_argument("action", choices=("list", "add", "remove"), nargs="?", default="list")
    c.add_argument("agent", nargs="?")
    c.add_argument("name", nargs="?")
    c.add_argument("folder", nargs="?", help="a config folder where you have already signed in (default: a new one, such as ~/.claude-work)")
    c = add("edit", cmd_edit, "correct the saved goal or next step")
    c.add_argument("--goal")
    c.add_argument("--next-step")
    add("app", cmd_app, "open the Paceline window")
    sub.add_parser("call", parents=[common]).set_defaults(run=cmd_call)  # internal: used by the editor extension
    sub.add_parser("targets", parents=[common]).set_defaults(run=cmd_targets)  # internal
    c = sub.add_parser("login", parents=[common])  # internal: the panel's Sign in button
    c.add_argument("agent")
    c.set_defaults(run=cmd_login)
    c = sub.add_parser("open", parents=[common])  # internal
    c.add_argument("number", type=int)
    c.set_defaults(run=cmd_open)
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
    guided = not args.command and sys.stdin.isatty() and sys.stdout.isatty()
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
        if guided:
            return menu(store)
        result, show = args.run(store, args)
        print(json.dumps(result)) if args.json else show()
    except Problem as e:
        if args.json:
            print(json.dumps({"error": str(e), "fix": e.fix, "confirm": isinstance(e, core.NeedsConfirmation)}))
        else:
            print(e, file=sys.stderr)
            if e.fix:
                print(e.fix, file=sys.stderr)
        sys.exit(1)
    except (KeyboardInterrupt, EOFError):
        print()
        sys.exit(130)
