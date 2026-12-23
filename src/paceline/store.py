"""SQLite store in ~/.paceline, readable only by its owner."""
import json
import os
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

from .redact import redact, redact_all

SCHEMA = """
CREATE TABLE IF NOT EXISTS profiles(
  id INTEGER PRIMARY KEY, harness TEXT NOT NULL, label TEXT NOT NULL, folder TEXT NOT NULL,
  UNIQUE(harness, label), UNIQUE(harness, folder));
CREATE TABLE IF NOT EXISTS projects(
  id INTEGER PRIMARY KEY, root TEXT NOT NULL UNIQUE, scanned REAL NOT NULL DEFAULT 0, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS pauses(
  project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE, start REAL NOT NULL, end REAL);
CREATE TABLE IF NOT EXISTS sessions(
  id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  profile_id INTEGER REFERENCES profiles(id) ON DELETE SET NULL,
  harness TEXT NOT NULL, native_id TEXT NOT NULL, path TEXT, side INTEGER NOT NULL DEFAULT 0,
  offset INTEGER NOT NULL DEFAULT 0, inode INTEGER NOT NULL DEFAULT 0, window INTEGER,
  parent_id INTEGER REFERENCES sessions(id) ON DELETE SET NULL, parent_event INTEGER,
  seeded REAL NOT NULL DEFAULT 0,  -- Paceline wrote everything up to this time, so it is already stored
  UNIQUE(project_id, harness, native_id));
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  key TEXT NOT NULL, ts REAL NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL, meta TEXT NOT NULL,
  UNIQUE(session_id, key));
CREATE INDEX IF NOT EXISTS events_by_time ON events(session_id, ts, id);
CREATE INDEX IF NOT EXISTS events_user ON events(session_id, ts) WHERE kind = 'user';  -- hooks count these on every prompt
CREATE INDEX IF NOT EXISTS events_limit ON events(ts) WHERE kind = 'limit';  -- the watcher checks these every second
CREATE INDEX IF NOT EXISTS events_kind ON events(session_id, kind);  -- the panel counts these every few seconds
CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(text, content='events', content_rowid='id');
CREATE TRIGGER IF NOT EXISTS events_ai AFTER INSERT ON events BEGIN
  INSERT INTO events_fts(rowid, text) VALUES (new.id, new.text); END;
CREATE TRIGGER IF NOT EXISTS events_ad AFTER DELETE ON events BEGIN
  INSERT INTO events_fts(events_fts, rowid, text) VALUES ('delete', old.id, old.text); END;
CREATE TABLE IF NOT EXISTS state(
  id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  ts REAL NOT NULL, source TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS switches(
  id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  profile_id INTEGER REFERENCES profiles(id) ON DELETE CASCADE, ts REAL NOT NULL,
  parent_id INTEGER, parent_event INTEGER, native_id TEXT, native TEXT, packet TEXT NOT NULL,  -- native: arguments, or NULL to use the packet
  claimed INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

EMPTY_STATE = {"goal": "", "plan": [], "decisions": [], "ruled_out": [], "open_problems": [], "next_step": ""}


@dataclass
class Event:
    key: str
    ts: float
    kind: str  # user, assistant, tool, result, summary, reasoning, limit
    text: str
    meta: dict = field(default_factory=dict)


def home() -> Path:
    path = Path(os.environ.get("PACELINE_HOME") or Path.home() / ".paceline")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


class Store:
    def __init__(self, path: Path | None = None):
        path = path or home() / "paceline.db"
        # Create it private first; SQLite copies these permissions to its -wal and -shm files.
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        self.db = sqlite3.connect(path, timeout=15, isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA secure_delete=ON")
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    def one(self, sql, *args):
        return self.db.execute(sql, args).fetchone()

    def all(self, sql, *args):
        return self.db.execute(sql, args).fetchall()

    # --- profiles and projects

    def profiles(self):
        from .adapters import ADAPTERS

        for name, adapter in ADAPTERS.items():
            self.db.execute("INSERT OR IGNORE INTO profiles(harness, label, folder) VALUES (?, 'default', ?)",
                            (name, str(adapter.default_folder())))
        return self.all("SELECT * FROM profiles ORDER BY harness, id")

    def project_for(self, cwd) -> sqlite3.Row | None:
        """The enabled project that contains cwd; the innermost one if they are nested."""
        if not cwd:
            return None
        path = os.path.realpath(os.path.expanduser(str(cwd)))
        found = [p for p in self.all("SELECT * FROM projects") if path == p["root"] or path.startswith(p["root"].rstrip(os.sep) + os.sep)]
        return max(found, key=lambda p: len(p["root"]), default=None)

    def enable(self, root) -> sqlite3.Row:
        root = os.path.realpath(os.path.expanduser(str(root)))
        self.db.execute("INSERT OR IGNORE INTO projects(root, created) VALUES (?, ?)", (root, time.time()))
        return self.one("SELECT * FROM projects WHERE root = ?", root)

    def forget(self, project_id: int):
        self.db.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        self.db.execute("INSERT INTO events_fts(events_fts) VALUES ('optimize')")
        self.db.execute("VACUUM")
        self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def paused_since(self, project_id: int) -> float | None:
        return self.one("SELECT max(start) since FROM pauses WHERE project_id = ? AND end IS NULL", project_id)["since"]

    def paused(self, project_id: int) -> bool:
        return self.paused_since(project_id) is not None

    def set_paused(self, project_id: int, on: bool):
        if on and not self.paused(project_id):
            self.db.execute("INSERT INTO pauses VALUES (?, ?, NULL)", (project_id, time.time()))
        elif not on:
            self.db.execute("UPDATE pauses SET end = ? WHERE project_id = ? AND end IS NULL", (time.time(), project_id))

    # --- sessions and events

    def session(self, project_id, harness, native_id, **values) -> sqlite3.Row:
        self.db.execute("INSERT OR IGNORE INTO sessions(project_id, harness, native_id) VALUES (?, ?, ?)",
                        (project_id, harness, native_id))
        if values:
            sets = ", ".join(f"{k} = ?" for k in values)
            self.db.execute(f"UPDATE sessions SET {sets} WHERE project_id = ? AND harness = ? AND native_id = ?",
                            (*values.values(), project_id, harness, native_id))
        return self.one("SELECT * FROM sessions WHERE project_id = ? AND harness = ? AND native_id = ?",
                        project_id, harness, native_id)

    def add_events(self, session_id: int, events: list[Event], **position) -> list[Event]:
        """Redact and store events, moving the file position in the same transaction. Returns the new ones."""
        new = []
        self.db.execute("BEGIN IMMEDIATE")
        try:
            for e in events:
                done = self.db.execute(
                    "INSERT OR IGNORE INTO events(session_id, key, ts, kind, text, meta) VALUES (?, ?, ?, ?, ?, ?)",
                    (session_id, e.key, e.ts, e.kind, redact(e.text), json.dumps(redact_all(e.meta))))
                if done.rowcount:
                    new.append(e)
            if position:
                sets = ", ".join(f"{k} = ?" for k in position)
                self.db.execute(f"UPDATE sessions SET {sets} WHERE id = ?", (*position.values(), session_id))
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        return new

    def search(self, project_id: int, query: str, limit: int = 20):
        """Events with all the words, best first. If there are none, events with any of them, so one wrong word doesn't cost another search."""
        words = ['"' + w.replace('"', '""') + '"' for w in query.split()]
        sql = ("SELECT e.id, e.ts, e.kind, s.harness, snippet(events_fts, 0, '', '', ' … ', 40) AS snippet "
               "FROM events_fts JOIN events e ON e.id = events_fts.rowid JOIN sessions s ON s.id = e.session_id "
               "WHERE events_fts MATCH ? AND s.project_id = ? ORDER BY rank LIMIT ?")
        return words and (self.all(sql, " ".join(words), project_id, limit) or self.all(sql, " OR ".join(words), project_id, limit))

    def claim(self, session):
        """Link a session that just appeared to the switch that started it, when its id wasn't known in advance."""
        switch = self.one("SELECT * FROM switches WHERE project_id = ? AND profile_id = ? AND claimed = 0 AND native_id IS NULL AND ts > ? "
                          "ORDER BY id DESC LIMIT 1", session["project_id"], session["profile_id"], time.time() - 600)
        if switch and session["id"] != switch["parent_id"] and not session["parent_id"]:
            self.db.execute("UPDATE switches SET claimed = 1 WHERE id = ?", (switch["id"],))
            self.db.execute("UPDATE sessions SET parent_id = ?, parent_event = ? WHERE id = ?", (switch["parent_id"], switch["parent_event"], session["id"]))
        return switch

    # --- state

    def state(self, project_id: int) -> tuple[dict, float]:
        row = self.one("SELECT * FROM state WHERE project_id = ? ORDER BY id DESC LIMIT 1", project_id)
        return ({**EMPTY_STATE, **json.loads(row["data"])}, row["ts"]) if row else (dict(EMPTY_STATE), 0.0)

    def save_state(self, project_id: int, changes: dict, source: str) -> dict:
        """Decisions and ruled-out approaches accumulate; the other fields are replaced."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            data, _ = self.state(project_id)
            for key, value in redact_all({k: v for k, v in changes.items() if k in EMPTY_STATE and v is not None}).items():
                if key in ("decisions", "ruled_out"):
                    data[key] = data[key] + [v for v in value if v not in data[key]]
                else:
                    data[key] = value
            self.db.execute("INSERT INTO state(project_id, ts, source, data) VALUES (?, ?, ?, ?)",
                            (project_id, time.time(), source, json.dumps(data)))
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        return data

    def get_meta(self, key: str, default=None):
        row = self.one("SELECT value FROM meta WHERE key = ?", key)
        return json.loads(row["value"]) if row else default

    def set_meta(self, key: str, value):
        self.db.execute("INSERT INTO meta VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (key, json.dumps(value)))
