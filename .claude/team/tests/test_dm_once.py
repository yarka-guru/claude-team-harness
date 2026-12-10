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
                        mock.patch.object(T, "FACT_DIR", self.dir / "factcheck"), mock.patch.dict(os.environ, {"TEAM_DM_HOLD": "on"})]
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
        inp = {"hook_event_name": "PreToolUse", "session_id": SESSION, "tool_name": "Bash", "tool_use_id": "tu-b", "tool_input": {"command": "ls"}}
        if aid:
            inp["agent_id"] = aid
        out = self.run_hook(inp) or {}
        return (out.get("hookSpecificOutput") or {}).get("additionalContext") or ""

    def stop(self, aid, active=False):
        return self.run_hook({"hook_event_name": "SubagentStop", "session_id": SESSION, "agent_id": aid, "stop_hook_active": active,
                              "last_assistant_message": "All parts are done."})

    def age(self, seconds, aid="aeng1"):
        con = T.connect()
        try:
            con.execute("UPDATE events SET ts=ts-? WHERE kind='dm'", (seconds,))
            con.execute("UPDATE agents SET last_ts=last_ts-? WHERE agent_id=?", (seconds, aid))
        finally:
            con.close()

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


class SafeRuleTest(Base):
    def broken(self, inp):
        pipe = mock.Mock()
        pipe.write.side_effect = BrokenPipeError()
        with mock.patch("sys.stdin", io.StringIO(json.dumps(inp))), mock.patch("sys.stdout", pipe), self.assertRaises(BrokenPipeError):
            hook.main()


    def test_changed_text_under_a_merged_id_is_not_lost(self):
        self.send("eng1", "Review A", use_id="u1")
        self.send("eng1", "Review A", use_id="u2")
        self.assertEqual(self.tool("aeng1").count("Review A"), 1)
        why = self.denied(self.send("eng1", "Review B", use_id="u2"))
        self.assertTrue(why is None or "Review B" in self.tool("aeng1"))

    def test_failed_stop_output_holds_again(self):
        self.tool("aeng1")
        self.send("eng1")
        self.broken({"hook_event_name": "SubagentStop", "session_id": SESSION, "agent_id": "aeng1", "stop_hook_active": False,
                     "last_assistant_message": "All parts are done."})
        out = self.stop("aeng1", active=True)
        self.assertEqual(out["decision"], "block")
        self.assertIn(TEXT, out["reason"])

    def test_undelivered_message_goes_back_to_the_sender(self):
        self.tool("aeng1")
        self.send("eng1")
        self.broken({"hook_event_name": "SubagentStop", "session_id": SESSION, "agent_id": "aeng1", "stop_hook_active": False,
                     "last_assistant_message": "All parts are done."})
        self.age(hook.HOLD_FRESH + 30)
        note = self.tool(None)
        self.assertIn("did not reach eng1", note)
        self.assertIn(TEXT, note)
        self.assertNotIn("did not reach eng1", self.tool(None))
        self.assertIsNone(self.denied(self.send("eng1")))

    def test_denied_last_call_still_bounces(self):
        self.tool("aeng1")
        self.send("eng1")
        out = self.run_hook({"hook_event_name": "PreToolUse", "session_id": SESSION, "agent_id": "aeng1", "tool_use_id": "tu-g",
                             "tool_name": "mcp__plugin_slack_slack__slack_send_message", "tool_input": {"channel_id": "C1", "message": "Deploy on 2026-01-20"}})
        self.assertIsNotNone(self.denied(out or {}))
        self.age(3600)
        note = self.tool(None)
        self.assertIn("did not reach eng1", note)

    def test_lead_gets_the_bounce_of_a_stopped_teammate_sender(self):
        self.tool("aeng2")
        self.tool("aeng1")
        self.assertIsNotNone(self.denied(self.send("eng2", agent="aeng1")))
        self.stop("aeng1")
        self.age(600, "aeng2")
        note = self.tool(None)
        self.assertIn("did not reach eng2", note)
        self.assertIn("eng1", note)
        self.assertIn(TEXT, note)
        self.assertIsNone(self.denied(self.send("eng2")))

    def test_running_teammate_sender_gets_its_own_bounce(self):
        self.tool(None)
        self.tool("aeng2")
        self.tool("aeng1")
        self.send("eng2", agent="aeng1")
        self.age(600, "aeng2")
        self.assertIn("did not reach eng2", self.tool("aeng1"))
        self.assertIn("did not reach eng2", self.tool(None))

    def test_lead_stop_shows_the_bounce(self):
        self.tool("aeng1")
        self.send("eng1")
        con = T.connect()
        con.execute("UPDATE agents SET status='done' WHERE agent_id='aeng1'")
        con.close()
        out = self.run_hook({"hook_event_name": "Stop", "session_id": SESSION, "stop_hook_active": False, "last_assistant_message": "Done."})
        self.assertEqual(out["decision"], "block")
        self.assertIn("did not reach eng1", out["reason"])
        self.assertIsNone(self.run_hook({"hook_event_name": "Stop", "session_id": SESSION, "stop_hook_active": True, "last_assistant_message": "ok"}))

    def test_bounce_block_keeps_the_ask(self):
        self.tool(None)
        self.tool("aeng1")
        self.send("eng1")
        con = T.connect()
        con.execute("UPDATE agents SET status='done' WHERE agent_id='aeng1'")
        con.close()
        out = self.run_hook({"hook_event_name": "Stop", "session_id": SESSION, "stop_hook_active": False,
                             "last_assistant_message": "Звіт.\n\n**Що від тебе**\n1. Апрувни PR https://github.com/o/r/pull/9"})
        self.assertEqual(out["decision"], "block")
        self.run_hook({"hook_event_name": "Stop", "session_id": SESSION, "stop_hook_active": True, "last_assistant_message": "Переслав повідомлення eng1."})
        con = T.connect()
        try:
            self.assertEqual([i["text"] for i in T.open_items(con, SESSION)], ["Апрувни PR https://github.com/o/r/pull/9"])
            self.assertTrue(any("pull/9" in a["text"] for a in T.open_asks(con, SESSION) if a["kind"] in ("ask", "item")))
        finally:
            con.close()

    def test_target_stop_with_a_held_message_bounces_at_once(self):
        self.tool("aeng1")
        self.send("eng1")
        con = T.connect()
        dm = con.execute("SELECT id FROM events WHERE kind='dm'").fetchone()[0]
        T.once(con, f"stopdm:aeng1:{dm}:{T.agent_row(con, 'aeng1')['cursor'] or 0}")
        con.close()
        self.assertIsNone(self.stop("aeng1"))
        self.assertEqual(self.status("aeng1"), "done")
        con = T.connect()
        blockers = [r["text"] for r in con.execute("SELECT text FROM events WHERE kind='blocker' AND target='lead'")]
        con.close()
        self.assertEqual(len(blockers), 1)
        self.assertIn(TEXT, blockers[0])

    def test_notification_runs_the_check(self):
        self.tool("aeng1")
        self.send("eng1")
        con = T.connect()
        con.execute("UPDATE agents SET status='done' WHERE agent_id='aeng1'")
        con.close()
        self.run_hook({"hook_event_name": "Notification", "session_id": SESSION, "notification_type": "idle_prompt", "message": "x"})
        con = T.connect()
        self.assertEqual(len(con.execute("SELECT * FROM events WHERE kind='blocker' AND target='lead'").fetchall()), 1)
        con.close()

    def test_stopped_target_returns_the_message_at_once(self):
        self.tool("aeng1")
        self.send("eng1")
        con = T.connect()
        con.execute("UPDATE agents SET status='done' WHERE agent_id='aeng1'")
        con.close()
        self.assertIn("did not reach eng1", self.tool(None))

    def test_target_with_a_lead_name_goes_native(self):
        self.add("amain0001", "main")
        self.assertIsNone(self.denied(self.send("amain0001")))
        self.assertFalse(any(d["data"].get("hook_only") for d in self.dms()))

    def test_sender_output_failure_leaves_no_hook_copy(self):
        self.broken({"hook_event_name": "PreToolUse", "session_id": SESSION, "tool_name": "SendMessage", "tool_use_id": "tu-x",
                     "tool_input": {"to": "eng1", "message": TEXT, "summary": "s"}})
        self.assertFalse(any(d["data"].get("hook_only") for d in self.dms()))
        self.assertNotIn(TEXT, self.tool("aeng1"))


class CodexH5Test(Base):
    def held(self):
        self.tool(None)
        self.tool("aeng1")
        self.assertIsNotNone(self.denied(self.send("eng1", "Check Orion", agent=None)))

    def blockers(self, target="lead"):
        con = T.connect()
        try:
            return [r["text"] for r in con.execute("SELECT text FROM events WHERE kind='blocker' AND target=? ORDER BY id", (target,))]
        finally:
            con.close()

    def test_unread_message_older_than_a_day_still_bounces(self):
        self.held()
        con = T.connect()
        con.execute("UPDATE events SET ts=ts-86400 WHERE kind='dm'")
        con.execute("UPDATE agents SET last_ts=last_ts-86400 WHERE agent_id='aeng1'")
        con.close()
        self.tool(None)
        self.assertEqual(len(self.blockers()), 1)

    def test_target_with_the_sender_handle_goes_native(self):
        self.add("aworkerA", "worker")
        self.add("aworkerB", None)
        con = T.connect()
        con.execute("UPDATE agents SET handle='worker' WHERE agent_id='aworkerB'")
        con.execute("UPDATE agents SET name='worker2' WHERE agent_id='aworkerB'")
        con.close()
        self.assertIsNone(self.denied(self.send("aworkerB", "Check Orion", agent="aworkerA")))

    def test_session_end_reports_an_unread_hold(self):
        self.held()
        self.run_hook({"hook_event_name": "SessionEnd", "session_id": SESSION, "reason": "exit"})
        self.assertEqual(len(self.blockers()), 1)
        self.assertIn("Check Orion", self.blockers()[0])

    def test_failed_blocker_write_retries(self):
        self.held()
        con = T.connect()
        con.execute("UPDATE agents SET status='done' WHERE agent_id='aeng1'")
        con.close()
        real = T.emit

        def broken(con, kind, *a, **k):
            if kind == "blocker":
                raise RuntimeError("disk")
            return real(con, kind, *a, **k)

        with mock.patch.object(T, "emit", broken):
            self.tool(None)
        self.assertEqual(self.blockers(), [])
        self.tool(None)
        self.assertEqual(len(self.blockers()), 1)

    def test_teammate_notification_keeps_its_notice(self):
        self.tool("aeng2")
        self.tool("aeng1")
        self.send("eng2", "Check Orion", agent="aeng1")
        self.age(600, "aeng2")
        self.run_hook({"hook_event_name": "Notification", "session_id": SESSION, "agent_id": "aeng1", "notification_type": "idle_prompt",
                       "message": "x"})
        self.assertIn("did not reach eng2", self.tool("aeng1"))

    def test_teammate_sender_stop_reads_its_bounce_once(self):
        self.tool("aeng2")
        self.tool("aeng1")
        self.send("eng2", "Check Orion", agent="aeng1")
        self.age(600, "aeng2")
        stop = {"hook_event_name": "SubagentStop", "session_id": SESSION, "agent_id": "aeng1", "stop_hook_active": False, "last_assistant_message": "Done."}
        out = self.run_hook(dict(stop))
        self.assertEqual(out["decision"], "block")
        self.assertIn("did not reach eng2", out["reason"])
        self.assertIn("Check Orion", out["reason"])
        self.assertIsNone((self.run_hook(dict(stop, stop_hook_active=True)) or {}).get("decision"))

    def switch_off(self):
        p = mock.patch.dict(os.environ, {"TEAM_DM_HOLD": "off"})
        p.start()
        self.patches.append(p)

    def test_trial_switched_off_stop_gets_the_held_text(self):
        self.held()
        self.switch_off()
        out = self.run_hook({"hook_event_name": "SubagentStop", "session_id": SESSION, "agent_id": "aeng1", "stop_hook_active": False,
                             "last_assistant_message": "Done."})
        self.assertEqual(out["decision"], "block")
        self.assertIn("Check Orion", out["reason"])

    def test_trial_switched_off_tool_call_gets_the_held_text(self):
        self.held()
        self.switch_off()
        self.assertIn("Check Orion", self.tool("aeng1"))

    def test_trial_switched_off_lost_text_bounces(self):
        self.held()
        self.switch_off()
        self.age(600)
        self.tool(None)
        self.assertEqual(len(self.blockers()), 1)
        self.assertIn("Check Orion", self.blockers()[0])

    def test_full_inbox_still_shows_the_bounce_once(self):
        self.held()
        con = T.connect()
        T.emit(con, "say", "eng2", "A" * 7900, session=SESSION, target="lead")
        con.execute("UPDATE agents SET status='done' WHERE agent_id='aeng1'")
        con.close()
        stop = {"hook_event_name": "Stop", "session_id": SESSION, "stop_hook_active": False, "last_assistant_message": "Done."}
        out = self.run_hook(dict(stop))
        self.assertEqual(out["decision"], "block")
        self.assertIn("did not reach eng1", out["reason"])
        self.assertIn("Check Orion", out["reason"])
        self.assertIsNone((self.run_hook(dict(stop, stop_hook_active=True)) or {}).get("decision"))
        self.assertIsNone((self.run_hook(dict(stop)) or {}).get("decision"))

    def test_replay_after_a_bounce_goes_native(self):
        self.tool(None)
        self.tool("aeng1")
        self.send("eng1", "Check Orion", use_id="send-1")
        self.send("eng1", "Check Orion", use_id="send-2")
        con = T.connect()
        con.execute("UPDATE agents SET status='done' WHERE agent_id='aeng1'")
        con.close()
        self.tool(None)
        self.assertIsNone(self.denied(self.send("eng1", "Check Orion", use_id="send-2")))


class HoldOffStopsNothingTest(Base):
    def setUp(self):
        super().setUp()
        p = mock.patch.dict(os.environ, {"TEAM_DM_HOLD": "off"})
        p.start()
        self.patches.append(p)
        self.tool(None)
        self.tool("aeng1")
        self.tool("aeng2")
        con = T.connect()
        T.emit(con, "blocker", "team-harness", "Ordinary blocker", session=SESSION, target="lead")
        T.emit(con, "blocker", "team-harness", "Old bounce", session=SESSION, target="lead", data={"bounce": 1})
        con.execute("UPDATE agents SET last_ts=last_ts-600")
        con.close()


    def test_no_hold_code_stops_a_call_or_a_turn(self):
        events = [{"hook_event_name": "Stop", "stop_hook_active": False, "last_assistant_message": "Done."},
                  {"hook_event_name": "SubagentStop", "agent_id": "aeng1", "stop_hook_active": False, "last_assistant_message": "Done."},
                  {"hook_event_name": "PreToolUse", "tool_name": "SendMessage", "tool_use_id": "tu-1", "tool_input": {"to": "eng1", "message": "Hi", "summary": "s"}},
                  {"hook_event_name": "PreToolUse", "agent_id": "aeng1", "tool_name": "Bash", "tool_use_id": "tu-2", "tool_input": {"command": "ls"}},
                  {"hook_event_name": "PreToolUse", "agent_id": "aeng2", "tool_name": "SendMessage", "tool_use_id": "tu-3",
                   "tool_input": {"to": "eng1", "message": "Hi", "summary": "s"}},
                  {"hook_event_name": "UserPromptSubmit", "prompt": "ok"},
                  {"hook_event_name": "Notification", "notification_type": "idle_prompt", "message": "x"},
                  {"hook_event_name": "SubagentStart", "agent_id": "aeng2", "agent_type": "software-engineer"},
                  {"hook_event_name": "SubagentStop", "agent_id": "aeng2", "stop_hook_active": False, "last_assistant_message": "Done."},
                  {"hook_event_name": "SubagentStop", "agent_id": "aeng1", "stop_hook_active": False, "last_assistant_message": "Done."},
                  {"hook_event_name": "Stop", "stop_hook_active": False, "last_assistant_message": "Done."},
                  {"hook_event_name": "SessionEnd", "reason": "exit"}]
        for inp in events:
            out = self.run_hook(dict(inp, session_id=SESSION)) or {}
            self.assertNotEqual(out.get("decision"), "block", inp)
            self.assertIsNone(self.denied(out), inp)
        con = T.connect()
        self.assertEqual(con.execute("SELECT COUNT(*) FROM events WHERE kind='blocker'").fetchone()[0], 2)
        con.close()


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
