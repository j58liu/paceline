"""Run with: uv run python -m unittest. Every transcript here is made up."""
import json
import os
import stat
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from paceline import core, issues, watch
from paceline.adapters import ADAPTERS, claude, codex
from paceline.redact import redact, redact_all
from paceline.store import Store, home

KEY = "sk-ant-api03-" + "Zz9" * 12


def iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts)) + f".{int(ts % 1 * 1000):03d}Z"


class Case(unittest.TestCase):
    """A private home folder, project and store for each test, with no background process."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(os.path.realpath(self.tmp.name))
        self.root = self.home / "work" / "heron"
        self.root.mkdir(parents=True)
        keep = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "PACELINE_HOME")}
        for patch in (mock.patch.dict(os.environ, {**keep, "HOME": str(self.home)}, clear=True),
                      mock.patch.object(watch, "ensure_running"), mock.patch.object(watch, "notify")):
            patch.start()
            self.addCleanup(patch.stop)
        issues._seen.clear()
        self.store = Store()
        self.addCleanup(self.store.close)
        self.now = time.time()

    # --- made-up sessions

    def claude_file(self, *records, name="s1", cwd=None, folder=None):
        cwd = str(cwd or self.root)
        path = Path(folder or self.home / ".claude") / "projects" / claude.slug(cwd) / f"{name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a") as f:
            for i, (role, content, *extra) in enumerate(records):
                n = getattr(self, "n", 0)
                self.n = n + 1
                f.write(json.dumps({"type": role, "uuid": f"u{n}", "timestamp": iso(self.now - 100 + n), "cwd": cwd, "sessionId": name,
                                    "message": {"role": role, "content": content}, **(extra[0] if extra else {})}) + "\n")
        return path

    def codex_file(self, *payloads, name="c1", cwd=None, folder=None, source="cli"):
        path = Path(folder or self.home / ".codex") / "sessions/2026/12/22" / f"rollout-2026-12-22T00-00-00-{name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [] if path.exists() else [("session_meta", {"id": name, "cwd": str(cwd or self.root), "source": source})]
        with open(path, "a") as f:
            for outer, payload in lines + [p if isinstance(p, tuple) else ("response_item", p) for p in payloads]:
                n = getattr(self, "n", 0)
                self.n = n + 1
                f.write(json.dumps({"type": outer, "ordinal": n, "timestamp": iso(self.now - 100 + n), "payload": payload}) + "\n")
        return path

    def events(self, *kinds):
        rows = self.store.all("SELECT * FROM events ORDER BY ts, id")
        return [r["text"] for r in rows if not kinds or r["kind"] in kinds]


def message(role, text, kind=None):
    block = {"type": "output_text" if role == "assistant" else "input_text", "text": text}
    return {"type": "message", "role": role, "content": [block],
            "internal_chat_message_metadata_passthrough": {"content_item_kinds": [kind or ("user.text" if role == "user" else "unknown")]}}


class Redaction(unittest.TestCase):
    def test_secrets_are_removed(self):
        for text in (KEY, f"key={KEY}", "AKIA" + "A1B2" * 4, "ghp_" + "a1" * 18, 'password = "hunter22"', "API_KEY=abc123def456",
                     '{"client_secret": "q8Rz-77abc"}', json.dumps(json.dumps({"api_key": "q8Rz77abcd"})), "PASSWORD=12345678",
                     "Authorization: Bearer abcdef123456", "curl -H 'Authorization: Basic dXNlcjpwYXNz'", "postgres://bob:s3cr3tpw@db/x",
                     "-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----", "eyJhbGciOiJI.eyJzdWIiOiIx.sflKxwRJ"):
            with self.subTest(text):
                out = redact(text)
                self.assertIn("[redacted:", out)
                for secret in ("Zz9Zz9", "A1B2A1B2", "a1a1a1", "hunter22", "123def", "q8Rz", "12345678", "123456", "dXNlcj", "s3cr3t", "MIIabc", "sflKxw"):
                    self.assertNotIn(secret, out)
                self.assertEqual(redact(out), out, "redacting twice must change nothing")

    def test_ordinary_code_is_kept(self):
        for text in ("token = get_token()", "max_tokens: 40960000", "def reset_password(user):", "The secret is to keep it simple.",
                     "https://example.com/a:b@c", "tokens = tokenizer.encode(text)", "const token = response.data.token2;"):
            with self.subTest(text):
                self.assertEqual(redact(text), text)

    def test_a_pair_is_a_secret_even_when_the_value_alone_is_not(self):
        self.assertEqual(redact_all({"password": "correct horse", "path": "a.py"}), {"password": "[redacted:secret]", "path": "a.py"})

    def test_long_input_is_fast(self):
        start = time.time()
        for text in ("a" * 400_000, "a." * 200_000, "token" * 80_000, "a-" * 200_000, "x://" * 100_000, "password=" * 40_000, '\\"' * 200_000):
            redact(text)
        self.assertLess(time.time() - start, 10)


class Capture(Case):
    def test_claude_records(self):
        self.claude_file(
            ("user", "Count the herons <system-reminder>noise</system-reminder>"), ("user", "hidden", {"isMeta": True}),
            ("assistant", [{"type": "thinking", "thinking": "hm"}, {"type": "text", "text": "Writing it."},
                           {"type": "tool_use", "id": "t1", "name": "Write", "input": {"file_path": "/x/count.py", "content": "1"}}]),
            ("user", [{"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": "ok"}]}]),
            ("user", "<command-name>/clear</command-name><command-args>now</command-args>"), ("user", "Earlier work", {"isCompactSummary": True}))
        core.enable(self.store, self.root)
        self.assertEqual(self.events("user"), ["Count the herons", "/clear now"])
        self.assertEqual(self.events("assistant", "result", "summary", "reasoning"), ["hm", "Writing it.", "ok", "Earlier work"])
        tool = self.store.one("SELECT meta FROM events WHERE kind = 'tool'")
        self.assertEqual(json.loads(tool["meta"])["files"], ["/x/count.py"])

    def test_messages_typed_while_the_agent_works_are_kept(self):
        def queued(text, origin):
            return ("attachment", "", {"attachment": {"type": "queued_command", "prompt": [{"type": "text", "text": text}], "origin": {"kind": origin}}})

        self.claude_file(("user", "start"), queued("also make it easy to use", "human"), queued("agent report", "peer"))
        core.enable(self.store, self.root)
        self.assertEqual(self.events(), ["start", "also make it easy to use"])

    def test_codex_records(self):
        self.codex_file(
            message("developer", "rules"), message("user", "<environment_context>x", "environments.environment_context"), message("user", "Count herons"),
            ("event_msg", {"type": "task_started", "model_context_window": 272000}),
            {"type": "function_call", "name": "exec", "arguments": "ls", "call_id": "1"},
            {"type": "function_call_output", "call_id": "1", "output": [{"type": "input_text", "text": "count.py"}]},
            ("event_msg", {"type": "item_completed", "item": {"type": "FileChange", "changes": {"/x/a.py": {"type": "update", "move_path": None}}}}),
            message("assistant", "Done"))
        self.codex_file(message("user", "review"), name="guardian", source={"subagent": {"other": "guardian"}})
        core.enable(self.store, self.root)
        self.assertEqual(self.events(), ["Count herons", "ls", "count.py", "/x/a.py", "Done"])
        self.assertEqual(self.store.one("SELECT window FROM sessions")["window"], 272000)

    def test_only_enabled_projects_are_recorded(self):
        other = self.home / "work" / "heron-private"
        other.mkdir()
        self.claude_file(("user", "public"))
        self.claude_file(("user", "private"), name="s2", cwd=other)
        self.codex_file(message("user", "private"), cwd=other)
        core.enable(self.store, self.root)
        self.assertEqual(self.events(), ["public"])

    def test_home_folder_is_refused(self):
        with self.assertRaises(core.Problem):
            core.enable(self.store, self.home)

    def test_half_written_line_is_read_once_complete(self):
        path = self.claude_file(("user", "one"))
        project = core.enable(self.store, self.root)
        project = self.store.project_for(project["root"])
        line = json.dumps({"type": "user", "uuid": "z", "timestamp": iso(self.now), "cwd": str(self.root), "message": {"content": "two"}})
        with open(path, "a") as f:
            f.write(line[:30])
        self.assertEqual(watch.catch_up(self.store, project), [])
        with open(path, "a") as f:
            f.write(line[30:] + "\n")
        watch.catch_up(self.store, project)
        self.assertEqual(self.events(), ["one", "two"])

    def test_rewritten_file_adds_no_duplicates(self):
        path = self.claude_file(("user", "one"), ("user", "two"), ("user", "three"))
        core.enable(self.store, self.root)
        lines = path.read_text().splitlines(keepends=True)
        path.unlink()
        path.write_text("".join(lines[1:]))
        self.claude_file(("user", "four"))
        watch.catch_up(self.store, self.store.project_for(self.root))
        self.assertEqual(self.events(), ["one", "two", "three", "four"])

    def test_pause_leaves_a_gap(self):
        self.claude_file(("user", "before"))
        core.enable(self.store, self.root)
        project = self.store.project_for(self.root)
        self.store.db.execute("INSERT INTO pauses VALUES (?, ?, ?)", (project["id"], self.now - 99.5, self.now - 98.5))
        self.claude_file(("user", "during"), ("user", "after"))
        watch.catch_up(self.store, project)
        self.assertEqual(self.events(), ["before", "after"])

    def test_secrets_never_reach_the_disk(self):
        self.claude_file(("user", f"use {KEY}"), ("assistant", [{"type": "tool_use", "id": "1", "name": "Bash", "input": {"command": f"curl -H 'x-api-key: {KEY}'"}}]))
        core.enable(self.store, self.root)
        self.store.save_state(self.store.project_for(self.root)["id"], {"goal": f"rotate {KEY}"}, "test")
        issues.log("test", f"failed with {KEY}")
        for path in home().iterdir():
            self.assertNotIn(KEY.encode(), path.read_bytes(), path.name)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode) & 0o077, 0, f"{path.name} is readable by others")

    def test_remove_deletes_the_data(self):
        self.claude_file(("user", "ephemeral heron"))
        core.enable(self.store, self.root)
        core.forget(self.store, self.store.project_for(self.root))
        self.store.close()
        for path in home().iterdir():
            self.assertNotIn(b"ephemeral heron", path.read_bytes(), path.name)

    def test_search_accepts_any_text(self):
        self.claude_file(("user", 'why does "foo(bar)" AND NOT fail?'))
        core.enable(self.store, self.root)
        pid = self.store.project_for(self.root)["id"]
        self.assertEqual(len(self.store.search(pid, 'foo(bar)" AND')), 1)
        self.assertEqual(self.store.search(pid, "  "), [])


class Limits(Case):
    def limit(self, **quota):
        return ("assistant", [{"type": "text", "text": "You've hit your limit"}],
                {"isApiErrorMessage": True, "error": "rate_limit", "apiError": "usage_limit_reached", "quotaLimits": {"status": "rejected", **quota}})

    def test_claude_limit_is_reported_until_it_resets_or_works_again(self):
        self.claude_file(("user", "go"), self.limit(resetsAt=self.now + 900))
        core.enable(self.store, self.root)
        self.assertEqual([x["harness"] for x in watch.active_limits(self.store)], ["claude"])
        self.claude_file(("assistant", [{"type": "text", "text": "back"}]))
        watch.catch_up(self.store, self.store.project_for(self.root))
        self.assertEqual(watch.active_limits(self.store), [])

    def test_brief_throttling_is_not_a_limit(self):
        self.claude_file(("assistant", [{"type": "text", "text": "429"}], {"isApiErrorMessage": True, "error": "rate_limit"}))
        core.enable(self.store, self.root)
        self.assertEqual(self.events("limit"), [])

    def test_codex_limit(self):
        used = {"type": "token_count", "rate_limits": {"rate_limit_reached_type": "primary", "primary": {"used_percent": 100.0, "resets_at": self.now + 60}}}
        self.codex_file(message("user", "go"), ("event_msg", {"type": "token_count", "rate_limits": {"rate_limit_reached_type": None}}), ("event_msg", used))
        core.enable(self.store, self.root)
        self.assertEqual(watch.active_limits(self.store)[0]["resets_at"], self.now + 60)

    def test_notified_once(self):
        self.claude_file(("user", "go"))
        core.enable(self.store, self.root)
        project = self.store.project_for(self.root)
        self.now = time.time()
        for _ in range(2):
            self.claude_file(self.limit(resetsAt=int(self.now) + 900))
            watch.announce_limits(self.store, watch.catch_up(self.store, project))
        self.assertEqual(watch.notify.call_count, 1)
        self.assertIn("Claude Code reached its limit", watch.notify.call_args[0][0])


if __name__ == "__main__":
    unittest.main()
