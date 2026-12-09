import contextlib
import io
import itertools
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import teamlib as T
import hook

SESSION = "sess-dm-once"
OTHER = "sess-dm-other"
TEXT = "T-7 decision: apply the card rule. Change the 3 test expectations."
USE_IDS = itertools.count(1)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.patches = [mock.patch.object(T, "DB", self.dir / "team.db"), mock.patch.object(T, "STATE", self.dir),
                        mock.patch.dict(os.environ, {"TEAM_DM_HOLD": "on"})]
        for p in self.patches:
            p.start()
        self.add("aeng1", "eng1")
        self.add("aeng2", "eng2")

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def add(self, aid, name, status="running", age=0, session=SESSION, last_tool="Bash"):
        con = T.connect()
        try:
            con.execute("INSERT INTO agents(agent_id,session,handle,name,type,status,started,last_ts,last_tool,cursor,linked) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (aid, session, name or f"software-engineer#{aid[-4:]}", name, "software-engineer", status, T.now() - age,
                         T.now() - age, last_tool, T.max_event(con), "name"))
        finally:
            con.close()

    def run_hook(self, inp):
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(json.dumps(inp))), contextlib.redirect_stdout(out):
            hook.main()
        raw = out.getvalue()
        return json.loads(raw) if raw else None

    def send(self, to, message=TEXT, agent=None, use_id=None, **extra):
        inp = {"hook_event_name": "PreToolUse", "session_id": SESSION, "tool_name": "SendMessage", "tool_use_id": use_id or f"tu-dm-{next(USE_IDS)}",
               "tool_input": dict({"to": to, "message": message, "summary": "s"}, **extra)}
        if agent:
            inp["agent_id"] = agent
        return self.run_hook(inp) or {}

    def denied(self, out):
        h = out.get("hookSpecificOutput") or {}
        return h.get("permissionDecisionReason") if h.get("permissionDecision") == "deny" else None

    def tool(self, aid):
        out = self.run_hook({"hook_event_name": "PreToolUse", "session_id": SESSION, "agent_id": aid, "tool_name": "Bash",
                             "tool_use_id": "tu-b", "tool_input": {"command": "ls"}}) or {}
        return (out.get("hookSpecificOutput") or {}).get("additionalContext") or ""

    def stop(self, aid, active=False):
        return self.run_hook({"hook_event_name": "SubagentStop", "session_id": SESSION, "agent_id": aid, "stop_hook_active": active,
                              "last_assistant_message": "All parts are done."})

    def status(self, aid):
        con = T.connect()
        try:
            return T.agent_row(con, aid)["status"]
        finally:
            con.close()

    def dms(self):
        con = T.connect()
        try:
            return [dict(r, data=json.loads(r["data"] or "{}")) for r in con.execute("SELECT * FROM events WHERE kind='dm' ORDER BY id")]
        finally:
            con.close()


class BusyTargetTest(Base):
    def test_busy_teammate_gets_the_message_once(self):
        why = self.denied(self.send("eng1"))
        self.assertIsNotNone(why)
        dm = self.dms()[-1]
        self.assertTrue(dm["data"]["hook_only"])
        self.assertEqual(dm["data"]["agent_id"], "aeng1")
        self.assertIn(f"team chat #{dm['id']}", why)
        self.assertIn("Do not send it again", why)
        got = self.tool("aeng1")
        self.assertIn(TEXT, got)
        self.assertNotIn("natively", got)
        self.assertNotIn(TEXT, self.tool("aeng1"))
        self.assertNotIn(TEXT, self.tool("aeng2"))

    def test_teammate_to_teammate(self):
        self.assertIn("Do not send it again", self.denied(self.send("eng2", agent="aeng1")))
        self.assertIn(TEXT, self.tool("aeng2"))

    def test_target_by_agent_id(self):
        self.assertIsNotNone(self.denied(self.send("aeng1")))
        self.assertIn(TEXT, self.tool("aeng1"))

    def test_stop_holds_for_an_undelivered_message(self):
        self.tool("aeng1")
        self.send("eng1")
        out = self.stop("aeng1")
        self.assertEqual(out["decision"], "block")
        self.assertIn(TEXT, out["reason"])
        self.assertEqual(self.status("aeng1"), "running")
        self.assertIsNone(self.stop("aeng1", active=True))
        self.assertEqual(self.status("aeng1"), "done")

    def test_repeated_stop_holds_for_a_new_message(self):
        self.send("eng1")
        self.assertEqual(self.stop("aeng1")["decision"], "block")
        self.send("eng1", "Second point: also update PROTOCOL.md.")
        out = self.stop("aeng1", active=True)
        self.assertEqual(out["decision"], "block")
        self.assertIn("Second point", out["reason"])
        self.assertIsNone(self.stop("aeng1", active=True))
        self.assertEqual(self.status("aeng1"), "done")

    def test_message_after_the_stop_goes_native(self):
        self.tool("aeng1")
        self.assertIsNone(self.stop("aeng1"))
        self.assertIsNone(self.denied(self.send("eng1")))
        self.assertFalse(self.dms()[-1]["data"].get("hook_only"))

    def test_late_message_in_the_stop_window_is_held(self):
        self.tool("aeng1")
        real = hook.stop_block

        def racing(con, inp, row):
            got = real(con, inp, row)
            self.send("eng1")
            return got

        with mock.patch.object(hook, "stop_block", racing):
            out = self.stop("aeng1")
        self.assertEqual(out["decision"], "block")
        self.assertIn(TEXT, out["reason"])
        self.assertEqual(self.status("aeng1"), "running")

    def test_hook_only_message_survives_a_resume(self):
        self.send("eng1")
        con = T.connect()
        T.emit(con, "start", "eng1", "", session=SESSION, agent_id="aeng1", actor_type="software-engineer")
        con.close()
        self.assertIn(TEXT, self.tool("aeng1"))


class CodexRoundTest(Base):
    def test_held_messages_behind_a_long_message_are_not_lost(self):
        self.tool("aeng1")
        con = T.connect()
        T.emit(con, "ask", "lead", "x" * 9000, session=SESSION, target="eng1")
        con.close()
        self.send("eng1", "First held point.")
        self.send("eng1", "Second held point.")
        seen = [self.stop("aeng1")["reason"]]
        for _ in range(4):
            out = self.stop("aeng1", active=True)
            if not out:
                break
            seen.append(out["reason"])
        text = "\n".join(seen)
        self.assertIn("First held point.", text)
        self.assertIn("Second held point.", text)
        self.assertEqual(self.status("aeng1"), "done")

    def test_replayed_call_records_one_message(self):
        first = self.denied(self.send("eng1", use_id="tu-same"))
        self.assertEqual(self.denied(self.send("eng1", use_id="tu-same")), first)
        self.assertEqual(len(self.dms()), 1)
        self.assertEqual(self.tool("aeng1").count(TEXT), 1)

    def test_cursor_moves_only_after_the_output(self):
        self.send("eng1")
        broken = mock.Mock()
        broken.write.side_effect = BrokenPipeError()
        inp = {"hook_event_name": "PreToolUse", "session_id": SESSION, "agent_id": "aeng1", "tool_name": "Bash", "tool_use_id": "tu-b",
               "tool_input": {"command": "ls"}}
        with mock.patch("sys.stdin", io.StringIO(json.dumps(inp))), mock.patch("sys.stdout", broken), self.assertRaises(BrokenPipeError):
            hook.main()
        self.assertIn(TEXT, self.tool("aeng1"))

    def test_output_is_ascii_json(self):
        self.add("amarta", "Марта")
        inp = {"hook_event_name": "PreToolUse", "session_id": SESSION, "tool_name": "SendMessage", "tool_use_id": "tu-z",
               "tool_input": {"to": "Марта", "message": "Перевір лог.", "summary": "s"}}
        env = dict(os.environ, TEAM_DB=str(self.dir / "team.db"), PYTHONIOENCODING="ascii")
        r = subprocess.run([sys.executable, str(ROOT / "hook.py")], input=json.dumps(inp), capture_output=True, text=True, env=env)
        out = json.loads(r.stdout)
        self.assertTrue(r.stdout.isascii())
        self.assertIn("Марта is busy", out["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertEqual(self.tool("amarta").count("Перевір лог."), 1)

    def test_replay_of_a_merged_send_stays_one_message(self):
        self.send("eng1", "Review it", use_id="u1")
        self.send("eng1", "Review it", use_id="u2")
        self.assertEqual(self.tool("aeng1").count("Review it"), 1)
        self.send("eng1", "Review it", use_id="u2")
        self.assertEqual(len(self.dms()), 1)
        self.assertNotIn("Review it", self.tool("aeng1"))


class ReviewRoundTest(Base):
    def test_failed_stop_does_not_hold_later_messages(self):
        self.tool("aeng1")
        with mock.patch.object(hook, "held_dm", side_effect=RuntimeError("boom")), self.assertRaises(RuntimeError):
            self.stop("aeng1")
        self.assertEqual(self.status("aeng1"), "done")
        self.assertIsNone(self.denied(self.send("eng1")))

    def test_old_tool_call_uses_the_native_send(self):
        self.add("aslow", "slow1", age=200)
        self.assertIsNone(self.denied(self.send("slow1")))

    def test_resent_text_is_one_message(self):
        first = self.denied(self.send("eng1"))
        self.assertEqual(self.denied(self.send("eng1")), first)
        self.assertEqual(len(self.dms()), 1)
        self.assertEqual(self.tool("aeng1").count(TEXT), 1)
        self.assertIsNotNone(self.denied(self.send("eng1")))
        self.assertEqual(len(self.dms()), 2)
        self.assertEqual(self.tool("aeng1").count(TEXT), 1)

    def test_same_use_id_with_a_new_text_is_a_new_message(self):
        self.send("eng1", "First: fix A.", use_id="tu")
        self.send("eng1", "Second: fix B.", use_id="tu")
        got = self.tool("aeng1")
        self.assertIn("First: fix A.", got)
        self.assertIn("Second: fix B.", got)


class NativePathTest(Base):
    def test_native_cases_are_not_held(self):
        self.add("aidle", "idle1", status="done")
        self.add("aold", "old1", age=hook.HOLD_FRESH + 60)
        self.add("aunnamed0001", None)
        self.add("aelse", "else1", session=OTHER)
        self.add("ahand", "hand1", last_tool="SubagentHandback")
        for to, extra in [("idle1", {}), ("old1", {}), ("aunnamed0001", {}), ("else1", {}), ("hand1", {}), ("main", {}),
                          ("team-lead", {}), ("eng1", {"notify_when_idle": True}), ("nobody", {})]:
            self.assertIsNone(self.denied(self.send(to, **extra)), to)
        self.assertIsNone(self.denied(self.send("eng1", {"type": "shutdown_request", "reason": "done"})))
        self.assertIsNone(self.denied(self.send("eng1", agent="aeng1")))
        self.assertFalse(any(d["data"].get("hook_only") for d in self.dms()))

    def test_idle_target_gets_no_hook_copy_after_resume(self):
        self.add("aidle", "idle1", status="done")
        self.send("idle1")
        self.run_hook({"hook_event_name": "SubagentStart", "session_id": SESSION, "agent_id": "aidle", "agent_type": "software-engineer"})
        self.assertNotIn(TEXT, self.tool("aidle"))

    def test_unnamed_busy_agent_keeps_the_native_note(self):
        self.add("aunnamed0001", None)
        self.send("aunnamed0001")
        self.assertIn("arrives again natively", self.tool("aunnamed0001"))

    def test_error_fails_open(self):
        with mock.patch.object(hook, "dm_target", side_effect=RuntimeError("boom")):
            self.assertIsNone(self.denied(self.send("eng1")))
        self.assertFalse(self.dms()[-1]["data"].get("hook_only"))
        self.assertIn("arrives again natively", self.tool("aeng1"))


if __name__ == "__main__":
    unittest.main()
