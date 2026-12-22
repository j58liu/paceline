"""Log of errors, unsupported parts and fallbacks: ~/.paceline/issues.jsonl."""
import json
import time

from .redact import redact_all

_seen: set = set()


def log(area: str, problem: str, *, fix: str = "", once: bool = False, **detail) -> None:
    from .store import home

    if once:
        key = (area, problem, json.dumps(detail, sort_keys=True, default=str))
        if key in _seen:
            return
        _seen.add(key)
    entry = {"ts": time.time(), "area": area, "problem": problem, "fix": fix, **detail}
    try:
        path = home() / "issues.jsonl"
        # ponytail: one old file kept, real rotation if anyone needs more than ~2 MB of issues
        if path.exists() and path.stat().st_size > 1_000_000:
            path.replace(path.with_suffix(".old.jsonl"))
        with open(path, "a", opener=_private) as f:
            f.write(json.dumps(redact_all(entry), default=str) + "\n")
    except OSError:
        pass  # logging must never be the thing that fails


def _private(path, flags):
    import os

    return os.open(path, flags, 0o600)


def read(limit: int = 50) -> list[dict]:
    from .store import home

    try:
        lines = (home() / "issues.jsonl").read_text().splitlines()[-limit:]
    except FileNotFoundError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out
