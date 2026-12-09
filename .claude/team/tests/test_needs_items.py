import contextlib
import io
import json
import os
import random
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

SESSION = "sess-needs-items"
A = "Звіт.\n\n**Що від тебе**\n1. Апрувни PR #47 у web-app"
B = "Звіт.\n\n**Що від тебе**\n1. Запусти скрипт міграції на dev"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.patches = [mock.patch.object(T, "DB", self.dir / "team.db"), mock.patch.object(T, "STATE", self.dir),
                        mock.patch.dict(os.environ, {"TEAM_RITUAL": ""}), mock.patch.object(T, "LANG", "uk")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def run_hook(self, inp):
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(json.dumps(inp))), contextlib.redirect_stdout(out):
            hook.main()
        raw = out.getvalue()
        return json.loads(raw) if raw else None

    def stop(self, text):
        return self.run_hook({"hook_event_name": "Stop", "session_id": SESSION, "stop_hook_active": False, "last_assistant_message": text})

    def prompt(self, text):
        out = self.run_hook({"hook_event_name": "UserPromptSubmit", "session_id": SESSION, "prompt": text})
        return (out or {}).get("hookSpecificOutput", {}).get("additionalContext", "")

    def cli(self, *args):
        env = dict(os.environ, TEAM_DB=str(self.dir / "team.db"), CLAUDE_CODE_SESSION_ID=SESSION, TEAM_LANG="uk")
        return subprocess.run([sys.executable, str(ROOT / "team.py"), *args], capture_output=True, text=True, env=env)

    def latest(self):
        con = T.connect()
        try:
            r = con.execute("SELECT data FROM events WHERE kind='needs_user' ORDER BY id DESC LIMIT 1").fetchone()
            return json.loads(r["data"])["message"]
        finally:
            con.close()

    def items(self):
        con = T.connect()
        try:
            return T.open_items(con, SESSION)
        finally:
            con.close()

    def sql(self, q, *a):
        con = T.connect()
        try:
            return con.execute(q, a).fetchall()
        finally:
            con.close()


class ItemTest(Base):
    def test_item_stays_until_the_lead_closes_it(self):
        self.stop(A)
        self.stop(B)
        self.assertIn("Апрувни PR #47", self.latest())
        self.assertIn("Запусти скрипт", self.latest())
        listed = self.cli("needs").stdout
        self.assertIn("Апрувни PR #47", listed)
        first = [i for i in self.items() if "PR #47" in i["text"]][0]
        self.assertIn(f"needs close {first['id']}", listed)
        r = self.cli("needs", "close", str(first["id"]))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.stop(B)
        self.assertNotIn("Апрувни PR #47", self.latest())
        self.assertEqual([i["text"] for i in self.items()], ["Запусти скрипт міграції на dev"])
        self.assertEqual(self.cli("needs", "close", "all").returncode, 0)
        self.assertEqual(self.items(), [])

    def test_renumbered_item_is_one_item(self):
        self.stop(A)
        self.stop("Ще звіт.\n\n**Що від тебе**\n1. Перевір дашборд\n2. Апрувни PR #47 у web-app")
        self.assertEqual(sorted(i["text"] for i in self.items()), ["Апрувни PR #47 у web-app", "Перевір дашборд"])

    def test_bold_copy_is_a_new_item(self):
        self.stop(A)
        self.stop("Ще звіт.\n\n**Що від тебе**\n1. **Апрувни PR #47 у web-app**")
        self.assertEqual(sorted(i["text"] for i in self.items()), ["**Апрувни PR #47 у web-app**", "Апрувни PR #47 у web-app"])

    def test_user_prompt_keeps_the_items(self):
        self.stop(A)
        self.prompt("а що з тестами?")
        self.stop("Тести зелені.")
        self.assertEqual(len(self.items()), 1)
        self.assertIn("Апрувни PR #47", self.latest())

    def test_done_word_lists_the_close_command(self):
        self.stop(A)
        note = self.prompt("зробив")
        self.assertIn("needs close", note)
        self.assertIn("Апрувни PR #47", note)

    def test_long_open_item_becomes_a_card_once(self):
        self.stop(A)
        for _ in range(9):
            self.stop(A.replace("1.", "2."))
            self.stop("Звіт без питань.")
        self.assertEqual(self.sql("SELECT COUNT(*) AS n FROM tasks WHERE status='waiting_user'")[0]["n"], 0)
        self.stop(A)
        cards = self.sql("SELECT * FROM tasks WHERE status='waiting_user'")
        self.assertEqual(len(cards), 1)
        self.assertIn("Апрувни PR #47", cards[0]["title"])
        self.assertEqual(self.items(), [])
        note = self.prompt("ок")
        self.assertIn(cards[0]["id"], note)
        self.assertIn("task done", note)
        self.assertNotIn(cards[0]["id"], self.prompt("ок"))
        for _ in range(12):
            self.stop(A)
        self.assertEqual(self.sql("SELECT COUNT(*) AS n FROM tasks WHERE status='waiting_user'")[0]["n"], 1)
        self.assertEqual(self.items(), [])
        self.assertEqual(self.cli("task", "done", cards[0]["id"]).returncode, 0)
        self.stop(A)
        self.assertEqual(len(self.items()), 1)

    def test_day_old_item_becomes_a_card_only_after_two_blocks(self):
        self.stop(A)
        self.sql("UPDATE events SET ts=ts-25*3600 WHERE kind='ask_item'")
        self.stop("Звіт.")
        self.assertEqual(len(self.sql("SELECT * FROM tasks WHERE status='waiting_user'")), 0)
        self.assertEqual(len(self.items()), 1)
        self.stop(A)
        self.assertEqual(len(self.sql("SELECT * FROM tasks WHERE status='waiting_user'")), 1)
        self.assertEqual(self.items(), [])

    def test_two_day_old_single_block_item_closes_without_a_card(self):
        self.stop(A)
        self.sql("UPDATE events SET ts=ts-47*3600 WHERE kind='ask_item'")
        self.stop("Звіт.")
        self.assertEqual(len(self.items()), 1)
        self.sql("UPDATE events SET ts=ts-2*3600 WHERE kind='ask_item'")
        self.stop("Звіт.")
        self.assertEqual(self.items(), [])
        self.assertEqual(len(self.sql("SELECT * FROM tasks")), 0)
        self.assertEqual(len(self.sql("SELECT * FROM events WHERE kind='needs_user'")), 2)

    def test_old_list_shows_seven_newest(self):
        for i in range(10):
            self.stop(f"Звіт.\n\n**Що від тебе**\n1. Окремий пункт номер {i} для списку")
        self.stop("Звіт.")
        text = self.latest()
        shown = [line for line in text.splitlines() if line.startswith("- Окремий пункт")]
        self.assertEqual(len(shown), 7)
        self.assertIn("номер 9", shown[0])
        self.assertNotIn("номер 2 ", text)
        self.assertIn("ще 3", text)
        self.assertIn("team.py needs", text)
        self.assertEqual(len(self.items()), 10)

    def test_items_with_the_same_start_stay_apart(self):
        self.stop("Звіт.\n\n**Що від тебе**\n1. Апрувни PR https://github.com/acme/api/pull/12\n"
                  "2. Апрувни PR https://github.com/acme/cli/pull/34")
        self.assertEqual(len(self.items()), 2)
        self.stop("Звіт.\n\n**Що від тебе**\n1. Апрувни PR https://github.com/acme/cli/pull/34")
        self.assertEqual(len(self.items()), 2)

    def texts(self):
        return sorted(i["text"] for i in self.items())

    def test_inline_ask_stays(self):
        self.stop("What I need from you: Approve Orion.")
        self.stop("Done.")
        self.assertEqual(self.texts(), ["Approve Orion."])

    def test_no_line_of_a_block_goes_away(self):
        self.stop("What I need from you\nConfirm Orion.\n- Confirm Vega.")
        self.stop("Done.")
        self.assertEqual(self.texts(), ["Confirm Orion.", "Confirm Vega."])

    def test_continuation_lines_belong_to_their_item(self):
        self.stop("What I need from you\n- Publish report.\n  in Paris.\n- Publish report.\n  in Rome.")
        self.stop("Done.")
        self.assertEqual(self.texts(), ["Publish report. in Paris.", "Publish report. in Rome."])

    def test_fenced_draft_belongs_to_its_item(self):
        self.stop("**Що від тебе**\n1. Перешли Олі цей текст:\n```\nHi Robin, the run is ready.\n```\n2. Апрувни PR #9")
        texts = self.texts()
        self.assertEqual(len(texts), 2)
        self.assertTrue(any("Перешли Олі цей текст" in t and "Hi Robin" in t for t in texts))

    def test_nested_list_stays_in_its_item(self):
        self.stop("**Що від тебе**\n1. Запусти міграцію на dev:\n   - спершу бекап\n   - потім `! bash keep/T-9/migrate.sh`\n2. Апрувни PR #7")
        texts = self.texts()
        self.assertEqual(len(texts), 2)
        self.assertTrue(any("Запусти міграцію" in t and "спершу бекап" in t and "migrate.sh" in t for t in texts))

    def test_bold_numbered_item_is_its_own_item(self):
        self.stop("**Що від тебе**\n1. Перевір дашборд\n**2. Апрувни PR #5**")
        self.assertEqual(self.texts(), ["**2. Апрувни PR #5**", "Перевір дашборд"])

    def test_underscores_inside_a_name_stay(self):
        self.stop("**Що від тебе**\n- Approve code__v2.\n- Approve codev2.\n- **Approve __bold__ text.**")
        self.assertEqual(self.texts(), ["**Approve __bold__ text.**", "Approve code__v2.", "Approve codev2."])

    def test_live_format_open_ask_is_kept(self):
        con = T.connect()
        T.emit(con, "needs_user", "lead", "What I need from you: Approve Orion.", session=SESSION, agent_id=T.lead_id(SESSION), actor_type="team-lead",
               data={"message": "What I need from you: Approve Orion.", "type": "lead_ask"})
        con.close()
        self.stop("Done.")
        self.assertEqual(self.texts(), ["Approve Orion."])
        self.assertIn("Approve Orion.", self.latest())

    def test_closed_item_leaves_the_ask_list(self):
        self.stop("What I need from you: Approve Orion.")
        self.assertEqual(self.cli("needs", "close", "all").returncode, 0)
        con = T.connect()
        try:
            self.assertFalse([a for a in T.open_asks(con, SESSION) if "Orion" in a["text"]])
        finally:
            con.close()

    def test_card_note_keeps_the_full_text(self):
        long = "Update the colour settings of the demo page and send the new screenshots to the design group for Paris."
        for _ in range(11):
            self.stop(f"**Що від тебе**\n1. {long}")
        card = self.sql("SELECT * FROM tasks")[0]
        self.assertIn("for Paris.", card["note"])

    def test_inline_ask_is_the_text_after_the_colon(self):
        for head, want in [("What I need from you: __init__.py needs approval.", "__init__.py needs approval."),
                           ("**Що від тебе:** апрувни PR #3", "апрувни PR #3"),
                           ("What I need from you: **Approve** Orion.", "**Approve** Orion."),
                           ("What I need from you — Approve Orion.", "Approve Orion.")]:
            ask, nows, laters = hook.ask_split(head)
            self.assertEqual(hook.block_items(ask, nows, laters), [want], head)

    def test_inline_ask_keeps_each_character_after_the_colon(self):
        for c in "/_*#([\"`":
            for head in ("What I need from you: ", "Що від тебе: ", "**Що від тебе:** "):
                text = f"{head}{c}prod needs approval."
                ask, nows, laters = hook.ask_split(text)
                self.assertEqual(hook.block_items(ask, nows, laters), [f"{c}prod needs approval."], text)

    def test_inline_ask_with_a_slash_and_a_bullet_stay_two(self):
        self.stop("Що від тебе: /prod needs approval.\n- prod needs approval.")
        self.assertEqual(self.texts(), ["/prod needs approval.", "prod needs approval."])

    def test_inline_ask_and_a_bullet_with_other_underscores_stay_two(self):
        self.stop("What I need from you: __init__.py needs approval.\n- init__.py needs approval.")
        self.assertEqual(self.texts(), ["__init__.py needs approval.", "init__.py needs approval."])

    def test_carried_items_follow_the_language(self):
        with mock.patch.object(T, "LANG", "en"):
            self.stop(A)
            self.stop(B)
        self.assertIn("Still open from earlier turns:", self.latest())
        self.assertNotIn("Ще відкрито", self.latest())
        with mock.patch.object(T, "LANG", "uk"):
            self.stop("Звіт.\n\n**Що від тебе**\n1. Ще один пункт")
        self.assertIn("Ще відкрито з попередніх ходів:", self.latest())

    def test_card_and_cli_follow_the_language(self):
        with mock.patch.object(T, "LANG", "en"):
            for _ in range(11):
                self.stop(A)
        card = self.sql("SELECT * FROM tasks")[0]
        self.assertTrue(card["title"].startswith("Needs you: "), card["title"])
        self.assertNotIn("блоків", card["note"])
        self.stop(B)
        env = dict(os.environ, TEAM_DB=str(self.dir / "team.db"), CLAUDE_CODE_SESSION_ID=SESSION, TEAM_LANG="en")
        listed = subprocess.run([sys.executable, str(ROOT / "team.py"), "needs"], capture_output=True, text=True, env=env).stdout
        self.assertIn("open item since", listed)
        out = subprocess.run([sys.executable, str(ROOT / "team.py"), "needs", "close", "all"], capture_output=True, text=True, env=env).stdout
        self.assertTrue(out.startswith("closed #"), out)
        self.stop(B)
        env["TEAM_LANG"] = "uk"
        listed = subprocess.run([sys.executable, str(ROOT / "team.py"), "needs"], capture_output=True, text=True, env=env).stdout
        self.assertIn("відкритий пункт з", listed)
        out = subprocess.run([sys.executable, str(ROOT / "team.py"), "needs", "close", "all"], capture_output=True, text=True, env=env).stdout
        self.assertTrue(out.startswith("закрито #"), out)

    def test_item_text_keeps_emphasis_marks(self):
        self.stop("What I need from you: Rename branch release_")
        self.stop("Done.")
        self.assertEqual(self.texts(), ["Rename branch release_"])

    def test_file_names_with_underscores_stay_two_items(self):
        self.stop("What I need from you\n- Copy `__init__.py`.\n- Copy `init.py`.")
        self.stop("Done.")
        self.assertEqual(self.texts(), ["Copy `__init__.py`.", "Copy `init.py`."])

    def test_retry_with_a_new_ask_keeps_both(self):
        self.assertEqual(self.stop("Waiting for Alice's reply.\n\nWhat I need from you: Approve Orion.")["decision"], "block")
        self.run_hook({"hook_event_name": "Stop", "session_id": SESSION, "stop_hook_active": True,
                       "last_assistant_message": "What I need from you: Confirm Vega."})
        self.assertEqual(self.texts(), ["Approve Orion.", "Confirm Vega."])

    def test_letter_case_keeps_two_items(self):
        self.stop("**Що від тебе**\n- Delete branch Prod.\n- Delete branch prod.")
        self.stop("Done.")
        self.assertEqual(self.texts(), ["Delete branch Prod.", "Delete branch prod."])

    def test_fence_before_the_first_item_stays(self):
        self.stop("What I need from you\n```\nConfirm Vega.\n```\n- Confirm Orion.")
        self.stop("Done.")
        self.assertEqual(self.texts(), ["Confirm Orion.", "``` Confirm Vega. ```"])

    def test_unindented_continuation_lines_stay(self):
        self.stop("What I need from you\n- Publish report.\nin Paris.\n- Publish report.\nin Rome.")
        self.stop("Done.")
        self.assertEqual(self.texts(), ["Publish report. in Paris.", "Publish report. in Rome."])

    def test_section_after_the_list_still_ends_the_block(self):
        self.stop("**Що від тебе**\n1. Апрувни PR #7\nРішення:\n- кеш — швидше")
        self.assertEqual(self.texts(), ["Апрувни PR #7"])

    def legacy(self, text="What I need from you: Approve Orion."):
        con = T.connect()
        T.emit(con, "needs_user", "lead", text, session=SESSION, agent_id=T.lead_id(SESSION), actor_type="team-lead",
               data={"message": text, "type": "lead_ask"})
        con.close()

    def test_live_format_ask_survives_a_wakeup_and_its_retry(self):
        self.legacy()
        self.assertEqual(self.stop("Waiting for Alice's reply.")["decision"], "block")
        self.run_hook({"hook_event_name": "Stop", "session_id": SESSION, "stop_hook_active": True, "last_assistant_message": "Done."})
        self.assertEqual(self.texts(), ["Approve Orion."])

    def test_live_format_ask_survives_a_retry_stop(self):
        self.legacy()
        self.run_hook({"hook_event_name": "Stop", "session_id": SESSION, "stop_hook_active": True, "last_assistant_message": "Done."})
        self.assertEqual(self.texts(), ["Approve Orion."])

    def test_blocked_turn_ask_survives_esc_and_the_next_prompt(self):
        draft = "Звіт.\n\n**Що від тебе**\n1. Відправ чернетку Олі в DM: https://x.slack.com/archives/D0/p1700000000000000"
        self.assertEqual(self.stop(draft)["decision"], "block")
        self.prompt("а що далі?")
        self.stop("Відповідь на питання.")
        self.assertEqual(self.texts(), ["Відправ чернетку Олі в DM: https://x.slack.com/archives/D0/p1700000000000000"])

    def test_each_line_of_a_block_is_in_one_group(self):
        rnd = random.Random(20260115)
        heads = ["**Що від тебе**", "What I need from you", "What I need from you: Approve Orion.", "**Що від тебе:** апрувни PR #3",
                 "What I need from you: Rename branch release_", "**What I need from you: Approve __init__.py.**"]
        parts = ["1. Апрувни PR #{n}", "- Confirm Vega {n}.", "**{n}. Апрувни PR #5**", "   - спершу бекап {n}", "in Paris {n}.", "  in Rome {n}.",
                 "```\nHi Robin {n}, the run is ready.\n```", "", "**Зараз:**", "Пізніше: відправ чернетку Олі {n}", "- Delete branch Prod{n}.",
                 "Confirm Orion {n}.", "~~~\ncode {n}\n\nmore\n~~~", "2) Перевір дашборд {n}", "**Пізніше:**", "- потім рев'ю {n}"]
        seen = 0
        for _ in range(3000):
            text = "\n".join([rnd.choice(heads)] + [rnd.choice(parts).format(n=rnd.randint(1, 99)) for _ in range(rnd.randint(1, 7))])
            ask, nows, laters = hook.ask_split(text)
            if not ask:
                continue
            seen += 1
            groups = hook.block_groups(ask)
            self.assertIsNotNone(groups, ask)
            lines = ask.splitlines()
            head = hook.heading(lines[0])
            first = [groups[0][0]] if head and head[0].strip(" *_:") else []
            if first:
                self.assertTrue(lines[0].endswith(first[0]) and first[0].startswith(head[0]), (ask, first))
            self.assertEqual([x for g in groups for x in g], [x for x in first + lines[1:] if x.strip()], ask)
            items = hook.block_items(ask, nows, laters)
            joined = ["\n".join(g) for g in groups]
            for item in items:
                self.assertTrue(item in joined or item == ask, (ask, item))
            for n in nows:
                if n.strip(" *_"):
                    self.assertTrue(any(n.strip(" *_") in i for i in items), (ask, n))
            for g in groups:
                if "\n".join(g) not in items and ask not in items:
                    self.assertTrue(any(x.strip(" *_") and x.strip(" *_") in y for x in laters for y in g), (ask, g))
        self.assertGreater(seen, 1000)

    def test_error_fails_open(self):
        with mock.patch.object(T, "open_items", side_effect=RuntimeError("boom")):
            self.stop(A)
        self.assertIn("Апрувни PR #47", self.latest())


if __name__ == "__main__":
    unittest.main()
