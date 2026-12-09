import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import teamlib as T
import hook

SESSION = "sess-wakeup"
DRAFT_REPORT = ("Тунель до стенду знову впав. Зараз він не потрібен: підрахунки для відповіді Олі вже зібрано й перевірено.\n\n"
               "**Що від тебе**\n1. Відправ чернетку Олі в DM: https://example.slack.com/archives/D0 (текст для звірки — у попередньому повідомленні).\n\n"
               "Пізніше від тебе: «так» на створення тікета про відкладену зміну виразу алерта — складу текст і покажу.")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.patches = [mock.patch.object(T, "DB", self.dir / "team.db"), mock.patch.object(T, "STATE", self.dir)]
        for p in self.patches:
            p.start()
        self.env = mock.patch.dict(os.environ)
        self.env.start()
        os.environ.pop("TEAM_RITUAL", None)

    def tearDown(self):
        self.env.stop()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def run_hook(self, inp):
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(json.dumps(inp))), contextlib.redirect_stdout(out):
            hook.main()
        raw = out.getvalue()
        return json.loads(raw) if raw else None

    def stop(self, text, active=False, transcript=None):
        inp = {"hook_event_name": "Stop", "session_id": SESSION, "stop_hook_active": active, "last_assistant_message": text}
        if transcript:
            inp["transcript_path"] = str(transcript)
        return self.run_hook(inp)

    def tool(self, name, ti=None, use_id="tu-w"):
        self.run_hook({"hook_event_name": "PreToolUse", "session_id": SESSION, "tool_name": name, "tool_use_id": use_id, "tool_input": ti or {}})

    def call(self, log, use_id, name, ti, result, error=False, age=0):
        self.tool(name, ti, use_id)
        when = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - age))
        recs = [{"type": "assistant", "timestamp": when, "message": {"content": [{"type": "tool_use", "id": use_id, "name": name, "input": ti}]}},
                {"type": "user", "timestamp": when, "message": {"content": [{"type": "tool_result", "tool_use_id": use_id, "is_error": error,
                                                                             "content": [{"type": "text", "text": result}]}]}}]
        with open(log, "a") as f:
            f.write("".join(json.dumps(r) + "\n" for r in recs))

    def cron(self, recurring=None):
        ti = {"cron": "*/10 * * * *", "prompt": "read the DM with Robin"}
        if recurring is not None:
            ti["recurring"] = recurring
        self.tool("CronCreate", ti)

    def open_asks(self):
        con = T.connect()
        try:
            return [a["text"] for a in T.open_asks(con, SESSION) if a["kind"] == "ask"]
        finally:
            con.close()

    def guards(self):
        con = T.connect()
        try:
            return [json.loads(r["data"] or "{}") for r in con.execute("SELECT data FROM events WHERE kind='guard' ORDER BY id")]
        finally:
            con.close()


class ReminderTest(Base):
    def test_draft_item_without_wakeup_is_held_once(self):
        out = self.stop(DRAFT_REPORT)
        self.assertEqual(out["decision"], "block")
        self.assertIn("«відправ чернетку»", out["reason"])
        self.assertIn("CronCreate", out["reason"])
        self.assertEqual(self.guards()[-1]["gate"], "wakeup")
        self.cron(recurring=False)
        self.assertIsNone(self.stop("Поставив будильник на 10 хвилин.", active=True))
        asks = self.open_asks()
        self.assertEqual(len(asks), 1)
        self.assertIn("Відправ чернетку Олі", asks[0])

    def test_wakeup_in_the_turn_gives_no_reminder(self):
        for name, ti in [("CronCreate", {"cron": "13 10 15 1 *", "prompt": "check", "recurring": False}),
                         ("ScheduleWakeup", {"delaySeconds": 600, "prompt": "check"})]:
            self.tool(name, ti)
            self.assertIsNone(self.stop(DRAFT_REPORT), name)
            self.assertTrue(self.open_asks())

    def test_one_shot_wakeup_of_an_earlier_turn_does_not_count(self):
        self.cron(recurring=False)
        self.assertIsNone(self.stop("Готово."))
        self.assertEqual(self.stop(DRAFT_REPORT)["decision"], "block")

    def test_live_recurring_cron_counts(self):
        self.cron()
        self.assertIsNone(self.stop("Готово."))
        self.assertIsNone(self.stop(DRAFT_REPORT))
        self.tool("CronDelete", {"id": "job-1"})
        self.assertIsNone(self.stop("Готово."))
        self.assertIsNone(self.stop(DRAFT_REPORT))
        self.assertIsNone(self.stop(DRAFT_REPORT, transcript=self.dir / "missing.jsonl"))
        self.cron(recurring=False)
        self.assertIsNone(self.stop("Waiting for Alex's reply.", transcript=self.dir / "missing.jsonl"))

    def test_draft_item_that_forbids_the_send_gives_no_reminder(self):
        for text in ["**What I need from you**\n1. Do not send the draft.", "**Що від тебе**\n1. Не відправ чернетку Олі до мого слова.",
                     "**Що від тебе**\n1. Поки не відправляй чернетку."]:
            self.assertIsNone(self.stop(text), text)
        self.assertEqual(self.stop("**What I need from you**\n1. Send the draft to Alex.")["decision"], "block")

    def test_resolved_wait_gives_no_reminder(self):
        for text in ["I am no longer waiting for Alex's reply.", "I'm not waiting for Alex's reply now.", "Вже не чекаю відповіді Олі, вона прийшла.",
                     "Більше не чекаю на відповідь Тараса.", "Не чекаю відповіді від Тараса."]:
            self.assertIsNone(self.stop(text), text)
        self.assertEqual(self.stop("Still waiting for Alex's reply.")["decision"], "block")

    def test_colleague_wait_is_held(self):
        for text in ["Прийнято. Чекаю на відповідь Robin по #12.",
                     "Чернетку для Blair поки не відправляй, чекаємо відповіді Олі.",
                     "Обидва рев'юери дивляться третю версію. Тарас ще не відповів щодо правил.",
                     "PR is open. Waiting for Robin's reply on the window.",
                     "Чекаю відповідь від Тараса щодо вікна."]:
            out = self.stop(text)
            self.assertEqual((out or {}).get("decision"), "block", text)
            self.assertIn("«", out["reason"])
            self.stop("ok", active=True)

    def test_no_reminder(self):
        for text in ["Чекаю на вердикти обох рев'ю по PR2 і на твої відповіді про пуш PR1.",
                     "Чекаю відповіді інженера на правку банера та результатів рев'ю.",
                     "Чекаю відповідь на два пункти: очищення після сесії та ігнор.",
                     "Codex ще не відповів, чекаю на нього.",
                     "Ти ще не відповів на питання про тег.",
                     "Тред по PROJ-41 ще не відповів на нове питання.",
                     "Звіт.\n\n**Що від тебе**\n1. Апрувни PR #47\n\nПізніше від тебе: відправ чернетку Олі після рев'ю.",
                     "Чернетка Олі в DM уже відправлена, відповідь прийшла.",
                     "Текст для Олі:\n```\nЧекаю відповіді Тараса, потім мердж.\n```",
                     "Готово, все змерджено."]:
            self.assertIsNone(self.stop(text), text)

    def test_ritual_and_subagent_stops_are_quiet(self):
        os.environ["TEAM_RITUAL"] = "reflect"
        self.assertIsNone(self.stop(DRAFT_REPORT))
        os.environ.pop("TEAM_RITUAL")
        self.assertIsNone(self.run_hook({"hook_event_name": "Stop", "session_id": SESSION, "agent_id": "a1", "last_assistant_message": DRAFT_REPORT}))

    def test_error_fails_open(self):
        with mock.patch.object(hook, "colleague_wait", side_effect=RuntimeError("boom")):
            self.assertIsNone(self.stop(DRAFT_REPORT))
        self.assertTrue(self.open_asks())
        self.assertTrue(any(g.get("gate") == "wakeup" and g.get("error") for g in self.guards()))

    def test_failed_or_cancelled_wakeup_does_not_count(self):
        log = self.dir / "lead.jsonl"
        self.call(log, "c1", "CronCreate", {"cron": "99 * * * *", "prompt": "x", "recurring": False}, "Invalid cron expression", error=True)
        self.assertEqual(self.stop(DRAFT_REPORT, transcript=log)["decision"], "block")
        self.stop("ok", active=True, transcript=log)
        self.call(log, "c2", "CronCreate", {"cron": "13 10 15 1 *", "prompt": "x", "recurring": False},
                  "Scheduled one-shot job abc12345 (Jan 15 10:13am). Session-only.")
        self.call(log, "d1", "CronDelete", {"id": "abc12345"}, "Cancelled job abc12345.")
        self.assertEqual(self.stop(DRAFT_REPORT, transcript=log)["decision"], "block")
        self.stop("ok", active=True, transcript=log)
        self.call(log, "c3", "CronCreate", {"cron": "41 10 15 1 *", "prompt": "x", "recurring": False},
                  "Scheduled one-shot job abc99999 (Jan 15 10:41am). Session-only.")
        self.assertIsNone(self.stop(DRAFT_REPORT, transcript=log))

    def test_deleting_one_recurring_job_keeps_the_other(self):
        log = self.dir / "lead.jsonl"
        self.call(log, "a", "CronCreate", {"cron": "*/10 * * * *", "prompt": "A"}, "Scheduled recurring job aaaa1111 (Every 10 minutes).")
        self.call(log, "b", "CronCreate", {"cron": "*/10 * * * *", "prompt": "B"}, "Scheduled recurring job bbbb2222 (Every 10 minutes).")
        self.assertIsNone(self.stop("Готово.", transcript=log))
        self.call(log, "d", "CronDelete", {"id": "bbbb2222"}, "Cancelled job bbbb2222.")
        self.assertIsNone(self.stop("Готово.", transcript=log))
        self.assertIsNone(self.stop(DRAFT_REPORT, transcript=log))
        self.call(log, "e", "CronDelete", {"id": "aaaa1111"}, "Cancelled job aaaa1111.")
        self.assertIsNone(self.stop("Готово.", transcript=log))
        self.assertEqual(self.stop(DRAFT_REPORT, transcript=log)["decision"], "block")

    def test_ask_is_open_when_the_turn_ends_at_the_reminder(self):
        self.assertEqual(self.stop(DRAFT_REPORT)["decision"], "block")
        asks = self.open_asks()
        self.assertEqual(len(asks), 1)
        self.assertIn("Відправ чернетку Олі", asks[0])

    def test_closed_item_is_not_carried(self):
        self.assertEqual(self.stop(DRAFT_REPORT)["decision"], "block")
        self.assertIsNone(self.stop("Перевірив DM: Оля вже відповіла, чернетку відправлено. Від тебе нічого.", active=True))
        self.assertEqual(self.open_asks(), [])
        self.assertEqual(self.stop(DRAFT_REPORT)["decision"], "block")
        self.assertIsNone(self.stop("**Що від тебе**\nНічого.", active=True))
        self.assertEqual(self.open_asks(), [])

    def test_no_reminder_for_tools_and_services(self):
        for text in ["Сервер ще не відповів, перезапускаю.", "Waiting for GitHub's response on the API call.", "Чекаю відповіді Opus-рев'юера.",
                     "Чекаю на відповідь Dependabot по скану.", "Waiting for Codex's reply.", "Ніхто не відповів у треді.", "Vault ще не відповів."]:
            self.assertIsNone(self.stop(text), text)
        self.assertEqual(self.stop("Waiting for Robin's reply.")["decision"], "block")

    def test_expired_recurring_job_does_not_count(self):
        log = self.dir / "lead.jsonl"
        self.call(log, "old", "CronCreate", {"cron": "*/10 * * * *", "prompt": "A"}, "Scheduled recurring job aaaa1111 (Every 10 minutes).",
                  age=8 * 86400)
        self.assertIsNone(self.stop("Готово.", transcript=log))
        self.assertEqual(self.stop(DRAFT_REPORT, transcript=log)["decision"], "block")
        self.stop("ok", active=True, transcript=log)
        self.call(log, "new", "CronCreate", {"cron": "*/10 * * * *", "prompt": "B"}, "Scheduled recurring job bbbb2222 (Every 10 minutes).",
                  age=6 * 86400)
        self.assertIsNone(self.stop("Готово.", transcript=log))
        self.assertIsNone(self.stop(DRAFT_REPORT, transcript=log))

    def test_cron_target_records_the_kind(self):
        self.assertEqual(hook.target_of("CronCreate", {"cron": "*/10 * * * *", "prompt": "x"}), "*/10 * * * * recurring")
        self.assertEqual(hook.target_of("CronCreate", {"cron": "3 9 * * *", "prompt": "x", "recurring": False}), "3 9 * * * once")


if __name__ == "__main__":
    unittest.main()
