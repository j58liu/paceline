"""The panel in its own window, for people who don't use VS Code. It opens no network port."""
import os
import re
import shlex
import shutil
import subprocess
import sys

from . import actions, issues
from .core import Problem
from .setup import command
from .store import Store, home


class Api:
    """What the page can call. pywebview exposes public methods, so the window itself stays private."""

    def __init__(self, folder: str):
        self._folder, self._window = folder, None

    def call(self, name, params):
        params = {**params, "project": params.get("project") or self._folder}
        if name == "open":
            return open_terminal(["login", str(params["login"])], self._folder) if params.get("login") else open_terminal(["open", str(int(params["switch"]))], params["root"])
        if name == "choose":
            import webview

            chosen = self._window.create_file_dialog(webview.FileDialog.FOLDER)
            return chosen[0] if chosen else None
        store = Store()  # each call runs on its own thread
        try:
            return actions.call(store, name, params)
        finally:
            store.close()


def open_terminal(arguments: list[str], root: str) -> dict:
    """Run one of Paceline's own commands, such as opening a prepared session, in the system's terminal."""
    run = [*command(), *arguments]
    try:
        if sys.platform == "darwin":
            # Opening a .command file needs no permission to control Terminal, unlike a script would.
            folder = home() / "packets"
            folder.mkdir(mode=0o700, exist_ok=True)
            script = folder / re.sub(r"[^\w-]", "-", "-".join(arguments))
            shutil.rmtree(script, ignore_errors=True)
            script.mkdir(mode=0o700)
            file = script / "Continue.command"
            with open(os.open(file, os.O_WRONLY | os.O_CREAT, 0o700), "w") as f:
                f.write(f"#!/bin/sh\ncd {shlex.quote(root)} && exec {shlex.join(run)}\n")
            subprocess.run(["open", str(file)], check=True, capture_output=True, timeout=15)
        elif os.name == "nt":
            subprocess.Popen(run, cwd=root, creationflags=subprocess.CREATE_NEW_CONSOLE)
        else:
            terminal = shutil.which("x-terminal-emulator") or shutil.which("gnome-terminal") or shutil.which("konsole") or shutil.which("xterm")
            if not terminal:
                raise OSError("no terminal application found")
            subprocess.Popen([terminal, "--" if terminal.endswith("gnome-terminal") else "-e", *run], cwd=root, start_new_session=True)
        return {"opened": True}
    except (OSError, subprocess.SubprocessError) as e:
        issues.log("window", "Could not open a terminal", error=str(e))
        return {"error": "No terminal could be opened.", "fix": f"Open a terminal and run: {shlex.join(run)}", "confirm": False}


def show(folder: str) -> None:
    try:
        import webview
    except ImportError as e:
        raise Problem("The window isn't available on this system.", "Run `paceline` for the terminal menu instead.") from e
    api = Api(folder)
    api._window = webview.create_window("Paceline", html=actions.html(evaluate=True), js_api=api, width=460, height=720, min_size=(320, 420))
    try:
        webview.start()
    except Exception as e:
        issues.log("window", "The window could not start", error=repr(e))
        raise Problem("The window couldn't start.", "Run `paceline` for the terminal menu instead.") from e
