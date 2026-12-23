"""Run with: uv run python -m unittest. Every transcript here is made up."""
import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from paceline import actions, cli, core, hooks, issues, packet, setup, watch
from paceline.adapters import claude, codex
from paceline.redact import redact, redact_all
from paceline.store import Event, Store, home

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

    def test_secrets_inside_json_text_are_removed(self):
        key, basic = "sk-ant-" + "api03-" + "Ab1" * 12, "dXNlcjpwYXNzd29yZA=="
        text = json.dumps({"content": f"keys:\n{key}\n{'ghp_' + 'a1' * 15}\tAKIA{'A1' * 8}\nAuthorization: Basic {basic}\n"})
        for level in (text, json.dumps(text), text.replace("\\n", "\\u000a")):
            for secret in (key, "ghp_a1", "AKIAA1", basic):
                self.assertNotIn(secret, redact(level))
        self.assertNotIn("def12345", redact(json.dumps({"password": "abc'def12345"})))
        for level in (json.dumps({"password": 'abc"def12345'}), json.dumps(json.dumps({"password": 'abc"def12345'}))):
            self.assertNotIn("def12345", redact(level))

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

    def test_half_an_emoji_does_not_stop_recording(self):
        self.claude_file(("user", "one"), ("assistant", [{"type": "text", "text": "cut \ud83d"}]), ("user", "after"))
        core.enable(self.store, self.root)
        self.assertEqual(self.events(), ["one", "cut ?", "after"])

    def test_one_failing_project_does_not_stop_the_others(self):
        for name in ("bad", "good"):
            (self.home / name).mkdir()
            self.store.enable(self.home / name)
        seen, real = [], watch.catch_up

        def odd(store, project, *args, **kw):
            seen.append(os.path.basename(project["root"]))
            if seen[-1] == "bad":
                raise ValueError("odd")
            return real(store, project, *args, **kw)
        with mock.patch.object(watch, "catch_up", odd):
            watch.loop(interval=0.001, idle_exit=0.3)
        self.assertGreater(seen.count("good"), 12)
        self.assertEqual(len([i for i in issues.read() if i["area"] == "watcher"]), 1)

    def test_only_one_process_imports_at_a_time(self):
        self.claude_file(("user", "go"))
        project = self.store.enable(self.root)
        with watch.lock(f"project-{project['id']}"):
            self.assertEqual(watch.catch_up(self.store, project), [])
        self.assertEqual(len(watch.catch_up(self.store, project)), 1)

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

    def test_search_prefers_all_the_words_and_settles_for_some(self):
        self.claude_file(("user", "herons nest in March"), ("user", "egrets nest in April"))
        core.enable(self.store, self.root)
        found = lambda query: [r["snippet"] for r in self.store.search(self.store.project_for(self.root)["id"], query)]
        self.assertEqual(found("herons nest"), ["herons nest in March"])
        self.assertEqual(found("herons hatch"), ["herons nest in March"], "one wrong word shouldn't cost another search")
        self.assertEqual(found("hatch"), [])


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

    def test_a_reset_time_is_kept_when_a_later_record_has_none(self):
        at = self.now + 3 * 86400
        used = {"type": "token_count", "rate_limits": {"rate_limit_reached_type": "secondary", "secondary": {"used_percent": 100.0, "resets_at": at}}}
        self.now -= 7200
        self.codex_file(message("user", "go"), ("event_msg", used), ("event_msg", {"type": "error", "codex_error_info": "usage_limit_exceeded", "message": "limit"}))
        core.enable(self.store, self.root)
        self.assertEqual([x["resets_at"] for x in watch.active_limits(self.store)], [at])

    def test_announced_even_if_another_process_read_it_first(self):
        self.claude_file(("user", "go"), self.limit(resetsAt=self.now + 900))
        core.enable(self.store, self.root)
        core.status(self.store, self.root)
        watch.announce_limits(self.store)
        self.assertEqual(watch.notify.call_count, 1)

    def test_notified_once(self):
        self.claude_file(("user", "go"))
        core.enable(self.store, self.root)
        project = self.store.project_for(self.root)
        self.now = time.time()
        for _ in range(2):
            self.claude_file(self.limit(resetsAt=int(self.now) + 900))
            watch.catch_up(self.store, project)
            watch.announce_limits(self.store)
        self.assertEqual(watch.notify.call_count, 1)
        self.assertIn("Claude Code reached its limit", watch.notify.call_args[0][0])


class State(Case):
    def setUp(self):
        super().setUp()
        self.project = self.store.enable(self.root)

    def test_decisions_accumulate_and_the_rest_is_replaced(self):
        save = lambda **changes: self.store.save_state(self.project["id"], changes, "test")
        save(goal="count herons", plan=["a", "b"], decisions=["CSV, because it is simple"])
        save(plan=["b"], decisions=["CSV, because it is simple", "UTC, because of travel"], goal=None)
        state, _ = self.store.state(self.project["id"])
        self.assertEqual((state["goal"], state["plan"]), ("count herons", ["b"]))
        self.assertEqual(state["decisions"], ["CSV, because it is simple", "UTC, because of travel"])

    def hook(self, harness, **data):
        return hooks.respond(self.store, harness, {"cwd": str(self.root / "src"), **data})

    def test_session_start_supplies_the_state(self):
        self.store.save_state(self.project["id"], {"goal": "count herons", "decisions": ["x" * 20_000]}, "test")
        text = self.hook("claude", hook_event_name="SessionStart")
        self.assertIn("count herons", text)
        self.assertIn(str(self.root), text)
        self.assertLessEqual(len(text), hooks.LIMIT + 100)

    def test_other_folders_and_paused_projects_get_nothing(self):
        self.assertEqual(hooks.respond(self.store, "claude", {"cwd": str(self.home), "hook_event_name": "SessionStart"}), "")
        self.store.set_paused(self.project["id"], True)
        self.assertEqual(self.hook("claude", hook_event_name="SessionStart"), "")

    def test_reminded_until_the_state_is_saved_and_again_when_it_is_old(self):
        remind = lambda: self.hook("codex", hook_event_name="UserPromptSubmit")
        self.assertIn("no goal saved", remind(), "from the first prompt, because a working session has few of them")
        self.store.save_state(self.project["id"], {"goal": "count herons"}, "test")
        self.now = time.time() + 200
        for turn in range(1, 7):
            self.claude_file(("user", f"turn {turn}"))
            watch.catch_up(self.store, self.project)
            self.assertEqual(bool(remind()), turn >= 5, turn)
        self.store.save_state(self.project["id"], {"next_step": "parse"}, "test")
        self.store.db.execute("UPDATE state SET ts = ? WHERE id = (SELECT max(id) FROM state)", (self.now,))  # after the made-up turns above
        self.assertEqual(remind(), "")
        self.now += 400
        self.claude_file(*[("assistant", [{"type": "tool_use", "id": f"t{i}", "name": "Bash", "input": {}}]) for i in range(hooks.REMIND_ACTIONS)])
        watch.catch_up(self.store, self.project)
        self.assertIn(f"{hooks.REMIND_ACTIONS} actions old", remind(), "a long stretch of work without a message from the person")

    def test_antigravity_session_is_linked_by_its_hook(self):
        path = self.home / "brain/x/transcript.jsonl"
        path.parent.mkdir(parents=True)
        steps = [{"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "Count herons"},
                 {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "On it", "thinking": "hm", "tool_calls": [{"name": "run_command", "args": {"c": "ls"}}]},
                 {"step_index": 2, "source": "MODEL", "type": "RUN_COMMAND", "content": "count.py"}]
        path.write_text("".join(json.dumps(s) + "\n" for s in steps))
        out = hooks.respond(self.store, "antigravity", {"workspacePaths": [str(self.root)], "conversationId": "a1", "transcriptPath": str(path), "hookEventName": "SessionStart"})
        self.assertIn("Paceline is recording", out)
        watch.catch_up(self.store, self.project)
        self.assertEqual(self.events(), ["Count herons", "hm", "On it", '{"c": "ls"}', "count.py"])

    def test_a_broken_hook_still_answers(self):
        for stdin in ("not json", "", '{"cwd": 5}'):
            with self.subTest(stdin):
                done = subprocess.run([sys.executable, "-m", "paceline", "hook", "claude"], input=stdin, capture_output=True, text=True)
                self.assertEqual((done.returncode, done.stdout.strip()), (0, "{}"), done.stderr)

    def test_mcp_server(self):
        self.claude_file(("user", "herons nest in March"), ("assistant", [{"type": "text", "text": "z" * 30_000 + " needle " + "z" * 30_000}]))
        watch.catch_up(self.store, self.project)
        project, calls = str(self.root), []
        call = lambda name, **a: calls.append(("tools/call", {"name": name, "arguments": {"project": project, **a}}))
        call("update_state", goal="count herons", decisions=["CSV, because it is simple"])
        call("get_state")
        call("search_history", query="nest herons")
        call("get_events", event_id=2, offset=1000)
        call("get_events", event_id=2, find="NEEDLE")
        calls.append(("tools/call", {"name": "get_state", "arguments": {"project": str(self.home)}}))
        messages = [{"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
                    {"jsonrpc": "2.0", "method": "notifications/initialized"}]
        process = subprocess.Popen([sys.executable, "-m", "paceline", "mcp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: [process.kill(), process.communicate()])
        send = lambda m: (process.stdin.write(json.dumps(m) + "\n"), process.stdin.flush())
        for m in messages:
            send(m)
        self.assertIn("result", json.loads(process.stdout.readline()))
        replies = []
        for i, (method, params) in enumerate(calls, 1):
            send({"jsonrpc": "2.0", "id": i, "method": method, "params": params})
            replies.append(json.loads(json.loads(process.stdout.readline())["result"]["content"][0]["text"]))
        self.assertEqual(replies[1]["goal"], "count herons")
        self.assertIn("nest", replies[2]["results"][0]["text"])
        chosen = next(e for e in replies[3]["events"] if e["id"] == 2)
        self.assertIn("offset=7000", chosen["more"])
        around = next(e for e in replies[4]["events"] if e["id"] == 2)
        self.assertIn("needle", around["text"])
        self.assertLess(len(json.dumps(replies[4])), 12_500, "a reply stays in the agent's context, so it has to be small")
        self.assertIn("character 28501 of 60008", around["from"])
        self.assertIn("isn't recording", replies[5]["error"])

    def test_nothing_is_saved_while_paused(self):
        from paceline import mcp_server
        self.store.set_paused(self.project["id"], True)
        self.assertIn("paused", mcp_server.update_state(str(self.root), goal="typed while paused")["error"])
        self.assertEqual(self.store.state(self.project["id"])[0]["goal"], "")


class Switch(Case):
    def setUp(self):
        super().setUp()
        for name, value in (("blocker", ("", "")), ("version", "1.0")):
            patch = mock.patch.object(core, name, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)
        self.tool = lambda i, out="ok": [("assistant", [{"type": "tool_use", "id": f"t{i}", "name": "Bash", "input": {"command": f"step {i}"}}]),
                                         ("user", [{"type": "tool_result", "tool_use_id": f"t{i}", "content": out}])]

    def record(self, *records):
        self.claude_file(*records)
        core.enable(self.store, self.root)
        self.project = self.store.project_for(self.root)

    def test_packet_keeps_order_and_pairs_tools(self):
        self.record(("user", "count herons"), *self.tool(1, "4182"), ("assistant", [{"type": "text", "text": "4182 herons"}]),
                    ("assistant", [{"type": "tool_use", "id": "t9", "name": "Bash", "input": {"command": "cut off"}}]))
        p = packet.build(self.store, self.project, "codex")
        self.assertEqual([t.get("text") or t["output"] for t in p.turns], ["count herons", "4182", "4182 herons", "(no output was recorded)"])
        self.assertEqual(p.left_out, 0)

    def test_a_short_handoff_leaves_tool_output_in_the_history(self):
        big = "x" * 3000
        records = [("user", "count herons, never egrets")]
        for i in range(30):
            records += self.tool(i, big) + [("assistant", f"finished part {i}")]
        self.record(*records)
        short, everything = (packet.build(self.store, self.project, "codex", size=s) for s in ("short", "everything"))
        self.assertLessEqual(short.used, packet.BUDGET["short"])
        self.assertLess(short.used * 3, everything.used)
        self.assertEqual([t["name"] for t in short.turns if t["kind"] == "tool"], ["Bash"] * packet.LIMITS["short"][2])
        said = [t["text"] for t in short.turns if t["kind"] != "tool"]
        self.assertEqual((said[0], said[-1], len(said)), ("count herons, never egrets", "finished part 29", 31))
        self.assertEqual(short.left_out, 30 - packet.LIMITS["short"][2])
        self.assertIn("search_history", short.header)
        self.assertNotIn("short version", everything.header)

    def test_the_smallest_handoff_is_the_persons_messages_and_the_last_reply(self):
        records = [("user", "count herons, never egrets")]
        for i in range(30):
            records += self.tool(i, "x" * 3000) + [("assistant", f"finished part {i} " + "y" * 900)]
        note = "<ide_opened_file>The user opened the file /x in the IDE.</ide_opened_file>"
        self.record(*records, ("user", note), ("user", note + "now the egrets after all"), ("assistant", "starting on egrets"))
        (self.root / "notes.txt").write_text("x")
        core.git(self.root, "init")
        smallest, short = (packet.build(self.store, self.project, "codex", size=s) for s in ("smallest", "short"))
        self.assertEqual([(t["kind"], t["text"]) for t in smallest.turns],
                         [("user", "count herons, never egrets"), ("user", "now the egrets after all"), ("assistant", "starting on egrets")])
        self.assertLessEqual(smallest.used, packet.BUDGET["smallest"])
        self.assertLess(smallest.used * 3, short.used)
        self.assertEqual(smallest.left_out, 30 * 2 + 1)
        self.assertIn("smallest version", smallest.header)
        self.assertIn("search_history", smallest.header)
        self.assertNotIn("Git now", smallest.header, "the next agent can ask Git itself")
        self.assertIn("Git now", short.header)

    def test_the_size_chosen_for_a_switch_is_used_next_time(self):
        self.record(("user", "count herons"), *self.tool(1, "x" * 9000), ("assistant", "done " + "y" * 3000))
        preview = lambda **kw: core.preview(self.store, self.project, "antigravity", **kw)
        first = preview()
        self.assertEqual((first["size"], list(first["sizes"])), ("short", ["smallest", "short", "everything"]))
        self.assertLess(first["sizes"]["smallest"], first["sizes"]["short"])
        self.assertEqual(preview(size="smallest")["tokens"], first["sizes"]["smallest"])
        self.assertEqual(preview()["size"], "short", "looking is not choosing")
        chosen = core.prepare(self.store, self.project, "antigravity", size="smallest")
        self.assertEqual((chosen["tokens"], preview()["size"]), (first["sizes"]["smallest"], "smallest"))
        self.assertEqual(core.prepare(self.store, self.project, "antigravity")["tokens"], chosen["tokens"])
        with self.assertRaises(core.Problem):
            preview(size="huge")

    def test_a_summary_stands_in_for_a_missing_state(self):
        self.record(("user", "old"), ("assistant", "ok"))
        source = core.source_session(self.store, self.project["id"])
        self.store.add_events(source["id"], [Event("s1", time.time(), "summary", "We ruled out regex."), Event("u2", time.time() + 1, "user", "go on")])
        short = packet.build(self.store, self.project, "codex")
        self.assertIn("We ruled out regex.", short.header)
        self.assertNotIn("We ruled out regex.", json.dumps(short.turns))
        core.edit_state(self.store, self.project, "count herons")
        self.assertNotIn("We ruled out regex.", packet.build(self.store, self.project, "codex").header, "the saved state is newer and shorter")

    def test_a_handoff_made_while_paused_says_what_it_misses(self):
        self.record(("user", "go"))
        self.assertNotIn("paused", packet.build(self.store, self.project, "codex").header)
        core.pause(self.store, self.project, True)
        self.assertIn("Recording was paused on", packet.build(self.store, self.project, "codex").header)
        self.assertIn("Recording is paused", core.prepare(self.store, self.project, "antigravity")["warnings"][0])

    def test_budget_is_respected_and_what_is_left_out_is_named(self):
        self.record(*[r for i in range(300) for r in (("user", f"request {i} " + "x" * 300), *self.tool(i, "y" * 3000))])
        p = packet.build(self.store, self.project, "codex", budget=20_000)
        self.assertLessEqual(p.used, 20_000)
        self.assertGreater(p.used, 12_000)
        self.assertIn("request 299", p.markdown())
        kept = len([t for t in p.turns])
        self.assertEqual(kept + p.left_out, 600)
        first = self.store.one("SELECT id FROM sessions")["id"]
        self.claude_file(*[("user", f"later {i} " + "y" * 2000) for i in range(60)], name="s2")
        watch.catch_up(self.store, self.project)
        self.store.db.execute("UPDATE sessions SET parent_id = ?, parent_event = 1 << 40 WHERE native_id = 's2'", (first,))
        p = packet.build(self.store, self.project, "claude", 8000)
        self.assertEqual(sum(t["kind"] != "tool" for t in p.turns) + p.left_out, 660, "earlier sessions count too")
        self.assertIn("Earlier requests from the person", p.header)

    def test_claude_session_file(self):
        self.codex_file(message("user", "count herons"), {"type": "function_call", "name": "exec", "arguments": "ls", "call_id": "1"},
                        {"type": "function_call_output", "call_id": "1", "output": "a.py"}, message("assistant", "Found it"))
        core.enable(self.store, self.root)
        self.project = self.store.project_for(self.root)
        r = core.prepare(self.store, self.project, "claude")
        self.assertTrue(r["native"])
        path = Path(self.store.one("SELECT path FROM sessions WHERE harness = 'claude'")["path"])
        records = [json.loads(x) for x in path.read_text().splitlines()]
        self.assertEqual([x["parentUuid"] for x in records], [None] + [x["uuid"] for x in records[:-1]])
        self.assertEqual([x["type"] for x in records], ["user", "user", "assistant", "user", "assistant"])
        self.assertEqual(records[2]["message"]["content"][0]["id"], records[3]["message"]["content"][0]["tool_use_id"])
        self.assertEqual(path.parent.name, claude.slug(str(self.root)))
        return path

    def test_codex_is_started_without_gaining_trust(self):
        self.record(("user", "count herons"), *self.tool(1))
        calls, saved = {}, self.home / "rollout.jsonl"
        saved.write_text("{}")

        class Server:
            __init__ = lambda *_: None
            __enter__ = lambda self: self
            __exit__ = lambda *_: None

            def call(self, method, params):
                calls[method] = params
                return {"thread": {"id": "t", "path": str(saved)}, "model": "m", "data": [{"model": "m"}]}
        with mock.patch.object(codex, "AppServer", Server):
            made = codex.create(packet.build(self.store, self.project, "codex"), str(self.root), str(self.home), lambda *found: calls.update(started=found))
        self.assertEqual(calls["started"], ("t", str(saved)))
        self.assertEqual(calls["thread/start"], {"cwd": str(self.root), "sandbox": "read-only"})
        self.assertEqual([i["type"] for i in calls["thread/inject_items"]["items"]], ["message", "message", "function_call", "function_call_output"])
        self.assertEqual((made["arguments"], made["warnings"]), (["resume", "t"], []))

    def test_carried_history_is_not_recorded_twice(self):
        path = self.test_claude_session_file()
        self.now = time.time() + 100
        with open(path, "a") as f:
            f.write(json.dumps({"type": "user", "uuid": "new", "timestamp": iso(self.now), "cwd": str(self.root), "message": {"content": "next request"}}) + "\n")
        path.write_text(path.read_text())  # even if the file is read from the start again
        self.store.db.execute("UPDATE sessions SET offset = 0 WHERE harness = 'claude'")
        watch.catch_up(self.store, self.project)
        self.assertEqual(self.events("user"), ["count herons", "next request"])
        text = [t.get("text") for t in packet.build(self.store, self.project, "codex").turns if t["kind"] != "tool"]
        self.assertIn("in order: Codex, then Claude Code.", packet.build(self.store, self.project, "codex").header)
        self.assertEqual(text, ["count herons", "Found it", "next request"], "a later switch carries the whole story")

    def test_a_failed_native_session_falls_back_to_the_packet(self):
        self.record(("user", "count herons"))
        with mock.patch.object(codex, "create", side_effect=core.Unsupported("no")):
            r = core.prepare(self.store, self.project, "codex")
        self.assertFalse(r["native"])
        self.assertIn("packet is used instead", issues.read()[-1]["problem"])
        ran = []
        with mock.patch.object(core, "_foreground", side_effect=lambda a, row, args: ran.append(args) or 0):
            core.open_switch(self.store, r["switch"])
        saved = next((home() / "packets").glob("*/context.md"))
        self.assertIn(str(saved), ran[0][0])
        self.assertIn("count herons", saved.read_text())
        self.codex_file(message("user", "Read the file"), name="fresh")
        watch.catch_up(self.store, self.project)
        fresh = self.store.one("SELECT * FROM sessions WHERE harness = 'codex'")
        self.assertIsNotNone(fresh["parent_id"], "the fresh session is linked to the one it continues")

    def test_an_abandoned_codex_thread_does_not_replace_the_story(self):
        self.record(("user", "count herons"))

        def half(packet, root, folder, started):
            path = self.codex_file(message("user", "count herons"), name="abandoned")
            started("abandoned", str(path))
            raise core.Unsupported("refused")
        with mock.patch.object(codex, "create", half):
            made = core.prepare(self.store, self.project, "codex")
        with mock.patch.object(core, "_foreground", return_value=0):
            core.open_switch(self.store, made["switch"])
        watch.catch_up(self.store, self.project)  # finds the abandoned file first
        self.now = time.time() + 100
        self.codex_file(message("user", "Read the packet"), message("assistant", "ready"), name="fresh")
        watch.catch_up(self.store, self.project)
        p = packet.build(self.store, self.project, "claude")
        self.assertEqual([t["text"] for t in p.turns], ["count herons", "Read the packet", "ready"])

    def test_history_being_copied_is_never_recorded(self):
        self.record(("user", "count herons"), ("assistant", [{"type": "text", "text": "4182"}]))

        def slow(packet, root, folder, started):
            self.now = time.time() + 99
            path = self.codex_file(name="copy")
            started("copy", str(path))
            self.codex_file(message("user", "count herons"), message("assistant", "4182"), name="copy")
            watch.catch_up(self.store, self.project)
            return {"native_id": "copy", "path": str(path), "arguments": [], "warnings": []}
        with mock.patch.object(codex, "create", slow):
            core.prepare(self.store, self.project, "codex")
        self.now = time.time() + 200
        self.codex_file(message("user", "continue"), name="copy")
        watch.catch_up(self.store, self.project)
        self.assertEqual(self.events(), ["count herons", "4182", "continue"])

    def test_native_session_that_fails_to_open_falls_back(self):
        path = self.test_claude_session_file()
        switch, ran = self.store.one("SELECT max(id) id FROM switches")["id"], []
        with mock.patch.object(core, "_foreground", side_effect=lambda a, row, args: ran.append(args) or (1 if "--resume" in args else 0)):
            self.assertEqual(core.open_switch(self.store, switch), 0)
        self.assertEqual([a[0] for a in ran], ["--resume", "--session-id"])
        self.assertTrue(path.exists())

    def test_at_a_limit_only_other_services_are_offered(self):
        self.record(("user", "go"))
        self.store.db.execute("INSERT INTO profiles(harness, label, folder) VALUES ('claude', 'personal', '/x')")
        ids = lambda: [t["id"] for t in core.targets(self.store, self.project)]
        self.assertIn("claude:personal", ids())
        self.claude_file(Limits.limit(self, resetsAt=self.now + 900))
        watch.catch_up(self.store, self.project)
        self.assertEqual(sorted(ids()), ["antigravity", "codex"])

    def test_the_agent_just_switched_to_is_the_one_in_use(self):
        self.record(("user", "count herons"), ("assistant", "ok"))
        self.store.db.execute("INSERT INTO profiles(harness, label, folder) VALUES ('claude', 'personal', ?)", (str(self.home / ".claude-personal"),))
        now = lambda: (core.status(self.store, self.root)["source"], sorted(t["id"] for t in core.targets(self.store, self.project)))
        self.assertEqual(now(), ("Claude Code", ["antigravity", "claude:personal", "codex"]))
        core.pause(self.store, self.project, True)  # as when this was reported: nothing new is recorded, so only the switch itself can say
        made = core.prepare(self.store, self.project, "claude:personal", confirmed=True)
        self.assertEqual(now()[0], "Claude Code", "prepared, but not opened yet")
        self.assertEqual(actions.call(self.store, "opened", {"project": str(self.root), "switch": made["switch"]}), {})
        self.assertEqual(now(), ("Claude Code (personal)", ["antigravity", "claude", "codex"]))
        core.pause(self.store, self.project, False)
        self.now = time.time() + 200
        self.claude_file(("user", "back here"))
        watch.catch_up(self.store, self.project)
        self.assertEqual(now()[0], "Claude Code", "the person went back and typed there")
        with mock.patch.object(core, "_foreground", return_value=0), contextlib.redirect_stdout(io.StringIO()), \
                mock.patch("time.time", return_value=self.now + 50):  # after the made-up message above
            core.open_switch(self.store, core.prepare(self.store, self.project, "codex")["switch"])
        self.assertEqual(now()[0], "Codex", "opened from a terminal")
        core.forget(self.store, self.project)
        self.assertIsNone(self.store.get_meta(f"opened:{self.project['id']}"))

    def test_nothing_to_carry_over(self):
        self.record()
        with self.assertRaises(core.Problem):
            core.preview(self.store, self.project, "codex")


class Antigravity(Case):
    """Checked against the documented hook and MCP formats, not against a signed-in Antigravity."""

    def setUp(self):
        super().setUp()
        self.project = self.store.enable(self.root)
        self.log = self.home / "brain/a1/.system_generated/logs/transcript.jsonl"
        self.log.parent.mkdir(parents=True)

    def write(self, *steps, path=None):
        with open(path or self.log, "a") as f:
            for step in steps:
                f.write(json.dumps({"created_at": iso(self.now), **step}) + "\n")

    def hook(self, event, **data):
        return hooks.respond(self.store, "antigravity", {"workspacePaths": [str(self.root)], "conversationId": "a1", "transcriptPath": str(self.log),
                                                         "hookEventName": event, **data})

    def test_full_transcript_is_preferred(self):
        self.write({"step_index": 0, "type": "RUN_COMMAND", "content": "short", "truncated_fields": ["content"]})
        self.write({"step_index": 0, "type": "RUN_COMMAND", "content": "short and the rest"}, path=self.log.with_name("transcript_full.jsonl"))
        self.hook("SessionStart")
        watch.catch_up(self.store, self.project)
        self.assertEqual(self.events(), ["short and the rest"])

    def test_compacted_transcript_loses_nothing(self):
        step = lambda i: {"step_index": i, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": f"request {i}"}
        self.write(*map(step, range(5)))
        self.hook("SessionStart")
        watch.catch_up(self.store, self.project)
        self.log.unlink()
        self.write(*map(step, range(3, 7)))
        watch.catch_up(self.store, self.project)
        self.assertEqual(self.events(), [f"request {i}" for i in range(7)])

    def test_limit_from_the_stop_hook(self):
        self.hook("Stop", terminationReason="NO_TOOL_CALL")
        self.assertEqual(watch.active_limits(self.store), [])
        self.hook("Stop", terminationReason="ERROR", error="RESOURCE_EXHAUSTED: quota exceeded")
        self.assertEqual([x["harness"] for x in watch.active_limits(self.store)], ["antigravity"])
        self.assertEqual(watch.notify.call_count, 1)

    def test_switching_to_and_from(self):
        self.claude_file(("user", "count herons"), ("assistant", [{"type": "text", "text": "Reading the file"}]))
        watch.catch_up(self.store, self.project)
        ran = []
        with mock.patch.object(core, "blocker", return_value=("", "")), mock.patch.object(core, "version", return_value="1.6.1"), \
                mock.patch.object(core, "_foreground", side_effect=lambda a, row, args: ran.append(args) or 0):
            core.open_switch(self.store, core.prepare(self.store, self.project, "antigravity")["switch"])
        self.assertEqual((ran[0][0], ran[0][2]), ("--add-dir", "--prompt-interactive"))
        self.assertEqual(issues.read(), [], "starting from the packet is Antigravity's normal path, not a problem")
        self.assertIn("count herons", (Path(ran[0][1]) / "context.md").read_text())
        self.hook("SessionStart")
        self.now = time.time() + 5
        self.write({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "Read the file"},
                   {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Counted 4182"})
        watch.catch_up(self.store, self.project)
        back = packet.build(self.store, self.project, "codex")
        self.assertEqual([t["text"] for t in back.turns], ["count herons", "Reading the file", "Read the file", "Counted 4182"])
        self.assertIn("in order: Claude Code, then Antigravity.", back.header)

    def test_hook_output_format(self):
        self.assertEqual(hooks.wrap("antigravity", "SessionStart", "hi"), {"injectSteps": [{"systemMessage": {"systemMessage": "hi"}}]})


class Profiles(Case):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(core, "blocker", return_value=("", ""))
        patch.start()
        self.addCleanup(patch.stop)
        self.work = self.home / ".claude-work"
        self.work.mkdir()
        core.add_profile(self.store, "claude", "work", str(self.work))

    def test_sessions_are_filed_under_their_profile(self):
        self.claude_file(("user", "from work"), folder=self.work, name="w")
        self.claude_file(("user", "from home"), name="h")
        core.enable(self.store, self.root)
        rows = self.store.all("SELECT p.label, e.text FROM events e JOIN sessions s ON s.id = e.session_id JOIN profiles p ON p.id = s.profile_id ORDER BY e.id")
        self.assertEqual({tuple(r) for r in rows}, {("work", "from work"), ("default", "from home")})

    def test_adding_a_profile_later_imports_its_history(self):
        core.enable(self.store, self.root)
        other = self.home / "cx"
        self.codex_file(message("user", "old work"), folder=other)
        os.utime(next(other.rglob("*.jsonl")), (1, 1))
        core.add_profile(self.store, "codex", "work", str(other))
        watch.catch_up(self.store, self.store.project_for(self.root))
        self.assertEqual(self.events(), ["old work"])

    def test_another_account_needs_agreement(self):
        self.claude_file(("user", "secret work"), folder=self.work)
        core.enable(self.store, self.root)
        project = self.store.project_for(self.root)
        with self.assertRaises(core.NeedsConfirmation) as caught:
            core.prepare(self.store, project, "claude")
        self.assertIn("from Claude Code (work) to Claude Code", str(caught.exception))
        self.assertEqual(list((self.home / ".claude").rglob("*.jsonl")), [], "nothing is written before agreeing")
        self.assertTrue(core.prepare(self.store, project, "claude", confirmed=True)["native"])
        self.assertEqual(len(list((self.home / ".claude").rglob("*.jsonl"))), 1)

    def test_agreement_is_needed_for_work_not_read_yet(self):
        self.claude_file(("user", "at home"), name="h")
        core.enable(self.store, self.root)
        project = self.store.project_for(self.root)
        self.claude_file(("user", "secret work"), folder=self.work, name="w")
        with self.assertRaises(core.NeedsConfirmation):
            core.prepare(self.store, project, "antigravity")

    def test_agreement_is_needed_after_the_profile_is_removed(self):
        self.claude_file(("user", "secret work"), folder=self.work)
        core.enable(self.store, self.root)
        core.remove_profile(self.store, "claude:work")
        with self.assertRaises(core.NeedsConfirmation):
            core.prepare(self.store, self.store.project_for(self.root), "codex")

    def test_environment_is_set_only_for_extra_folders(self):
        from paceline.adapters import environment
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "/elsewhere", "CLAUDECODE": "1"}):
            self.assertNotIn("CLAUDE_CONFIG_DIR", environment(claude, claude.default_folder()))
            env = environment(claude, self.work)
        self.assertEqual(env["CLAUDE_CONFIG_DIR"], str(self.work))
        self.assertNotIn("CLAUDECODE", env)

    def test_the_agent_in_use_is_named_with_its_account(self):
        self.claude_file(("user", "from work"), folder=self.work)
        core.enable(self.store, self.root)
        self.assertEqual(core.status(self.store, self.root)["source"], "Claude Code (work)")
        self.assertIn("claude", [t["id"] for t in core.targets(self.store, self.store.project_for(self.root))])

    def test_the_menu_adds_an_account_and_signs_in_to_its_own_folder(self):
        self.claude_file(("user", "hello"))
        core.enable(self.store, self.root)
        folder = self.home / ".claude-second"
        shown = io.StringIO()
        with mock.patch("builtins.input", side_effect=["a", "claude", "second", "y", "q"]), contextlib.redirect_stdout(shown), \
             mock.patch("os.getcwd", return_value=str(self.root)), mock.patch.object(cli.sys, "stdin", mock.Mock(isatty=lambda: True)), \
             mock.patch.object(core, "executable", return_value="/bin/claude"), mock.patch.object(claude, "signed_in", return_value=False), \
             mock.patch.object(cli, "cmd_setup", return_value=({}, lambda: None)) as setup, mock.patch.object(core.subprocess, "run") as run:
            cli.menu(self.store)
        self.assertEqual(run.call_args.args[0], ["/bin/claude", "auth", "login"])
        self.assertEqual(run.call_args.kwargs["env"]["CLAUDE_CONFIG_DIR"], os.path.realpath(folder))
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        setup.assert_called_once()
        self.assertIn("You're in Claude Code now. Continue in:", shown.getvalue())
        self.assertIn("Claude Code (second): ready", shown.getvalue())

    def test_bad_profiles_are_refused(self):
        for args in (("claude", "work", str(self.home)), ("claude", "again", str(self.work)), ("claude", "x", "/missing"), ("claude", "a b", str(self.home)),
                     ("antigravity", "work", str(self.home)), ("gemini", "x", str(self.home))):
            with self.subTest(args), self.assertRaises(core.Problem) as caught:
                core.add_profile(self.store, *args)
            self.assertTrue(caught.exception.fix)


class Setup(Case):
    def setUp(self):
        super().setUp()
        for name, value in (("executable", "/bin/x"), ("_mcp_present", True), ("_mcp", True), ("command", ["/opt/my tools/paceline"])):
            patch = mock.patch.object(setup, name, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)
        self.settings = self.home / ".claude/settings.json"
        self.settings.parent.mkdir()

    def install(self):
        for change in setup.changes(self.store):
            setup.apply(self.store, change)

    def test_uninstall_restores_files_exactly(self):
        original = '{"theme":"dark",\n   "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "mine"}]}]}}'
        self.settings.write_text(original)
        self.settings.chmod(0o640)
        self.install()
        added = json.loads(self.settings.read_text())
        self.assertEqual(added["theme"], "dark")
        self.assertEqual([g["hooks"][0]["command"] for g in added["hooks"]["SessionStart"]], ["mine", "'/opt/my tools/paceline' hook claude"])
        self.assertEqual(setup.changes(self.store), [], "a second setup has nothing to do")
        setup.uninstall(self.store)
        self.assertEqual(self.settings.read_text(), original)
        self.assertEqual(stat.S_IMODE(self.settings.stat().st_mode), 0o640)
        self.assertEqual([str(p) for p in self.home.rglob("*") if p.name in ("hooks.json", "settings.json.paceline-backup")], [])

    def test_uninstall_keeps_later_edits(self):
        self.settings.write_text("{}")
        self.install()
        data = json.loads(self.settings.read_text())
        data["theme"] = "light"
        self.settings.write_text(json.dumps(data))
        setup.uninstall(self.store)
        self.assertEqual(json.loads(self.settings.read_text()), {"theme": "light"})

    def test_edits_survive_a_second_setup_then_uninstall(self):
        for original in ('{"theme":"dark"}', None):
            with self.subTest(original=original):
                self.settings.write_text(original) if original else self.settings.unlink()
                self.install()
                data = json.loads(self.settings.read_text())
                data["permissions"] = {"allow": ["Bash(ls)"]}
                data["hooks"]["SessionStart"].append({"hooks": [{"type": "command", "command": "other tool"}]})
                self.settings.write_text(json.dumps(data))
                with mock.patch.object(setup, "command", return_value=["/new/paceline"]):
                    self.install()
                    self.install()
                setup.uninstall(self.store)
                left = json.loads(self.settings.read_text())
                self.assertEqual(left["permissions"], {"allow": ["Bash(ls)"]})
                self.assertEqual(left["hooks"], {"SessionStart": [{"hooks": [{"type": "command", "command": "other tool"}]}]})
                self.assertEqual("theme" in left, bool(original))

    def test_a_new_path_alone_still_restores_exactly(self):
        original = '{"theme":  "dark"}'
        self.settings.write_text(original)
        self.install()
        with mock.patch.object(setup, "command", return_value=["/new/paceline"]):
            self.install()
        setup.uninstall(self.store)
        self.assertEqual(self.settings.read_text(), original)

    def test_uninstall_after_losing_the_store_leaves_no_hooks(self):
        self.settings.write_text('{"theme":"dark"}')
        self.install()
        self.store.db.execute("DELETE FROM meta")
        with mock.patch.object(setup, "command", return_value=["/new/paceline"]):
            self.install()
        setup.uninstall(self.store)
        self.assertEqual(json.loads(self.settings.read_text()), {"theme": "dark"})

    def test_invalid_config_is_left_alone(self):
        self.settings.write_text('{"theme": // comment\n "dark"}')
        with self.assertRaises(core.Problem):
            setup.changes(self.store)
        self.assertIn("// comment", self.settings.read_text())

    def test_symlinked_config_stays_a_symlink(self):
        real = self.home / "dotfiles.json"
        real.write_text("{}")
        self.settings.symlink_to(real)
        self.install()
        self.assertTrue(self.settings.is_symlink())
        self.assertIn("hooks", json.loads(real.read_text()))


class Panel(Case):
    def call(self, name, **params):
        return actions.call(self.store, name, {"project": str(self.root), **params})

    def test_problems_are_returned_not_raised(self):
        self.assertIn("paceline init", self.call("targets")["fix"])
        self.assertIn("error", self.call("nonsense"))
        with mock.patch.object(core, "status", side_effect=ZeroDivisionError):
            self.assertIn("safe", self.call("status")["error"])
        self.assertIn("ZeroDivisionError", issues.read()[-1]["error"])

    def test_an_edit_in_the_preview_is_carried_over(self):
        self.claude_file(("user", "count herons"))
        self.call("enable")
        with mock.patch.object(core, "blocker", return_value=("", "")):
            made = self.call("switch", target="antigravity", goal="count egrets")
        self.assertIn("Goal: count egrets", self.store.one("SELECT packet FROM switches WHERE id = ?", made["switch"])["packet"])

    def test_page_only_allows_its_own_script(self):
        page = actions.html()
        self.assertNotIn("unsafe", page)
        self.assertNotIn("NONCE", page)
        self.assertNotRegex(page, r"\.(innerHTML|outerHTML|insertAdjacentHTML)|document\.write")
        self.assertNotEqual(page, actions.html(), "the nonce changes every time")

    def test_editor_visit_silences_the_desktop_notification(self):
        self.claude_file(("user", "go"))
        self.call("enable")
        self.call("status", editor=True)
        self.now = time.time()
        self.claude_file(Limits.limit(self, resetsAt=int(self.now) + 900))
        watch.catch_up(self.store, self.store.project_for(self.root))
        watch.announce_limits(self.store)
        self.assertEqual(watch.notify.call_count, 0)
        project = self.store.project_for(self.root)
        self.store.set_meta(f"editor_seen:{project['id']}", time.time() - 60)
        watch.announce_limits(self.store)
        self.assertEqual(watch.notify.call_count, 1, "the person left the editor before it could tell them")

    def test_a_limit_shown_in_the_editor_is_not_repeated_on_the_desktop(self):
        self.claude_file(("user", "go"), Limits.limit(self, resetsAt=self.now + 900))
        self.call("enable")
        self.call("status", editor=True)
        self.store.set_meta(f"editor_seen:{self.store.project_for(self.root)['id']}", time.time() - 60)
        watch.announce_limits(self.store)
        self.assertEqual(watch.notify.call_count, 0)

    def test_an_editor_on_another_project_does_not_silence_it(self):
        other = self.root.parent / "egret"
        other.mkdir()
        self.claude_file(("user", "go"))
        self.call("enable")
        self.call("enable", project=str(other))
        self.call("status", project=str(other), editor=True)
        self.now = time.time()
        self.claude_file(Limits.limit(self, resetsAt=int(self.now) + 900))
        watch.catch_up(self.store, self.store.project_for(self.root))
        watch.announce_limits(self.store)
        self.assertEqual(watch.notify.call_count, 1)

    def test_the_panel_warns_about_the_agent_in_use(self):
        used = {"type": "token_count", "rate_limits": {"rate_limit_reached_type": "primary", "primary": {"used_percent": 100.0, "resets_at": self.now + 60}}}
        self.claude_file(("user", "go"), Limits.limit(self, resetsAt=self.now + 900))
        self.assertTrue(self.call("enable") and self.call("status")["limited"])
        self.codex_file(message("user", "continue"), message("assistant", "ok"))
        self.assertFalse(self.call("status")["limited"], "moved on to an agent that works")
        self.codex_file(("event_msg", used))
        now = self.call("status")
        self.assertEqual((now["limited"], now["limits"][0]["harness"]), (True, "codex"))


class Buttons(Case):
    """What the panel offers so that nobody has to type a command."""

    def setUp(self):
        super().setUp()
        for target, name, value in ((core, "blocker", ("", "")), (core, "version", "1.0"), (core, "executable", "/bin/agent"),
                                    (setup, "executable", "/bin/agent"), (setup, "_mcp_present", False), (setup, "_mcp", True)):
            patch = mock.patch.object(target, name, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)
        self.call = lambda action, /, **params: actions.call(self.store, action, {"project": str(self.root), **params})

    def test_connecting_and_disconnecting(self):
        self.assertEqual(self.call("status")["connect"], ["Antigravity", "Claude Code", "Codex"])
        self.assertTrue(any("add 2 hooks" in c for c in self.call("setup_plan")["changes"]))
        self.assertFalse((self.home / ".claude/settings.json").exists(), "a plan changes nothing")
        self.assertEqual(self.call("setup"), {"failed": [], "trust_codex": True})
        self.assertEqual(self.call("status")["connect"], [])
        self.call("disconnect")
        self.assertEqual(len(self.call("status")["connect"]), 3)

    def test_a_broken_settings_file_is_explained_when_connecting(self):
        (self.home / ".claude").mkdir(exist_ok=True)
        (self.home / ".claude/settings.json").write_text("{oops")
        self.assertIn("Claude Code", self.call("status")["connect"])
        self.assertIn("isn't valid JSON", self.call("setup_plan")["error"])

    def test_adding_and_removing_an_account(self):
        self.call("setup")
        self.assertIn("letters", self.call("add_account", agent="claude", name="a b")["error"])
        self.assertEqual(self.call("add_account", agent="claude", name="work")["id"], "claude:work")
        now = self.call("status")
        self.assertEqual((now["connect"], [a["title"] for a in now["accounts"]]), ([], ["Claude Code (work)"]))
        self.call("remove_account", id="claude:work")
        self.assertEqual(self.call("status")["accounts"], [])
        self.assertTrue((self.home / ".claude-work").is_dir(), "the folder and its sign-in are the person's")

    def test_an_agent_that_only_needs_a_sign_in_says_so(self):
        self.claude_file(("user", "go"))
        self.call("enable")
        with mock.patch.object(core, "blocker", return_value=("Codex isn't signed in.", "Run it.")):
            self.assertTrue(all(t["sign_in"] for t in self.call("targets")["targets"]))
            with mock.patch.object(core, "executable", return_value=None):
                self.assertFalse(any(t["sign_in"] for t in self.call("targets")["targets"]))

    def test_only_the_default_account_can_open_in_an_editor_tab(self):
        self.codex_file(message("user", "go"))
        self.call("enable")
        self.call("add_account", agent="claude", name="work")
        first = self.call("switch", target="claude")
        self.assertEqual((first["harness"], first["session"]), ("claude", self.store.one("SELECT native_id FROM switches WHERE id = ?", first["switch"])["native_id"]))
        self.assertEqual(self.call("switch", target="claude:work", confirmed=True)["session"], "")

    def test_what_was_just_recorded_is_shown_in_plain_words(self):
        self.claude_file(("user", "<ide_opened_file>notes.md</ide_opened_file>Use the key " + KEY), ("assistant", "On it"),
                         ("assistant", [{"type": "tool_use", "id": "a", "name": "Bash", "input": {"command": "x" * 5000, "description": "Count the herons"}}]),
                         ("user", [{"type": "tool_result", "tool_use_id": "a", "content": "12"}]),
                         ("assistant", [{"type": "tool_use", "id": "b", "name": "Write", "input": {"file_path": str(self.root / "count.py"), "content": "y"}}]))
        self.call("enable")
        now = self.call("status")
        self.assertEqual([(e["who"], e["text"]) for e in now["recent"]][:-1],
                         [("Claude Code changed a file", "count.py"), ("Claude Code ran a command", "Count the herons"), ("Claude Code", "On it")])
        mine = now["recent"][-1]
        self.assertEqual((mine["who"], mine["icon"]), ("You", "you"))
        self.assertTrue(mine["text"].startswith("Use the key [redacted"))
        self.assertNotIn(KEY, json.dumps(now))
        self.assertTrue(now["recent"][1]["cut"], "a long entry says that there is more")
        self.assertEqual(now["counts"], {"conversations": 1, "messages": 1, "replies": 1, "actions": 2})

    def test_only_the_newest_entries_are_listed(self):
        self.claude_file(*[("user", f"message {i}") for i in range(40)])
        self.call("enable")
        self.assertEqual([e["text"] for e in self.call("status")["recent"]], [f"message {i}" for i in range(39, 19, -1)])

    def test_an_updated_watcher_makes_way(self):
        with mock.patch.object(watch, "_installed", side_effect=[1, 1, 2]), mock.patch.object(watch, "announce_limits") as passes:
            watch._loop(0, 60)
        self.assertEqual(passes.call_count, 1)


if __name__ == "__main__":
    unittest.main()
