import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SESSION = "sess-dm-off"
STEPS = [
    ("PreToolUse", None, "SendMessage", {"to": "eng1", "message": "Review the draft.", "summary": "s"}),
    ("PreToolUse", "aeng1", "Bash", {"command": "ls"}),
    ("PreToolUse", None, "SendMessage", {"to": "eng1", "message": "Second point.", "summary": "s"}),
    ("SubagentStop", "aeng1", None, None),
    ("SubagentStart", "aeng1", None, None),
    ("PreToolUse", "aeng1", "Bash", {"command": "pwd"}),
    ("PreToolUse", None, "SendMessage", {"to": "aanon0001", "message": "Check the log.", "summary": "s"}),
    ("PreToolUse", "aanon0001", "Bash", {"command": "ls"}),
    ("PreToolUse", "aeng1", "SendMessage", {"to": "main", "message": "Done with the draft.", "summary": "s"}),
    ("PreToolUse", None, "Bash", {"command": "ls"}),
    ("PreToolUse", None, "SendMessage", {"to": "eng1", "message": "Third point.", "summary": "s"}),
    ("SubagentStop", "aeng1", None, None),
    ("SubagentStart", "aeng1", None, None),
    ("cli", None, None, ["say", "--as", "lead", "--to", "eng1", "x" * 9000]),
    ("cli", None, None, ["ask", "--as", "lead", "--to", "eng1", "Which file holds the limit?"]),
    ("PreToolUse", None, "SendMessage", {"to": "eng1", "message": "Fourth point.", "summary": "s"}),
    ("SubagentStop", "aeng1", None, None),
    ("SubagentStop", "aeng1", None, None),
]
GOLDEN = json.loads(r"""
{
 "outputs": [
  null,
  {
   "hookSpecificOutput": {
    "hookEventName": "PreToolUse",
    "additionalContext": "[team chat #2] lead → eng1 (DM; the same message arrives again natively when your turn ends, act on it once): Review the draft.\nReply only if you have something useful: python3 <ROOT>/team.py say --as eng1 --to <handle> --kind answer \"...\""
   }
  },
  null,
  null,
  null,
  null,
  null,
  {
   "hookSpecificOutput": {
    "hookEventName": "PreToolUse",
    "additionalContext": "[team chat #10] lead → aanon0001 (DM; the same message arrives again natively when your turn ends, act on it once): Check the log.\nReply only if you have something useful: python3 <ROOT>/team.py say --as software-engineer#0001 --to <handle> --kind answer \"...\""
   }
  },
  null,
  null,
  null,
  null,
  null,
  null,
  {
   "decision": "block",
   "reason": "Team chat addressed to you arrived before you stopped. Read it and act if it asks you to:\n[team chat #19] lead → eng1 (say): <x>… [cut at <n> of 9035 chars; read the rest: python3 <ROOT>/team.py read 19]\nReply only if you have something useful: python3 <ROOT>/team.py say --as eng1 --to <handle> --kind answer \"...\"\nMore team chat for you is queued; it arrives on your next tool call. The one that stopped you: python3 <ROOT>/team.py read 20"
  },
  null
 ],
 "events": [
  [
   "dm",
   "lead",
   "eng1",
   "Review the draft.",
   null
  ],
  [
   "dm",
   "lead",
   "eng1",
   "Second point.",
   null
  ],
  [
   "dm",
   "lead",
   "aanon0001",
   "Check the log.",
   null
  ],
  [
   "dm",
   "eng1",
   "lead",
   "Done with the draft.",
   null
  ],
  [
   "dm",
   "lead",
   "eng1",
   "Third point.",
   null
  ],
  [
   "say",
   "lead",
   "eng1",
   "<x9000>",
   null
  ],
  [
   "ask",
   "lead",
   "eng1",
   "Which file holds the limit?",
   null
  ],
  [
   "dm",
   "lead",
   "eng1",
   "Fourth point.",
   null
  ]
 ],
 "agents": [
  [
   "aanon0001",
   "running",
   11
  ],
  [
   "aeng1",
   "done",
   19
  ],
  [
   "lead:sess-dm-",
   "running",
   22
  ]
 ]
}
""")


def scenario(root, config):
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        code = d / "code"
        code.mkdir()
        for name in ("hook.py", "teamlib.py", "team.py", "PROTOCOL.md"):
            shutil.copy(Path(root) / name, code / name)
        (d / "config.json").write_text(json.dumps(config))
        env = {k: v for k, v in os.environ.items() if not k.startswith("TEAM_")}
        env.update(TEAM_DB=str(d / "team.db"), TEAM_CONFIG=str(d / "config.json"), TEAM_STE="off", TEAM_LANG="en", TEAM_KEEP=str(d / "keep"))

        def hook(inp):
            r = subprocess.run([sys.executable, str(code / "hook.py")], input=json.dumps(inp), capture_output=True, text=True, env=env, cwd=tmp)
            return json.loads(r.stdout.replace(str(code.resolve()), "<ROOT>").replace(str(code), "<ROOT>")) if r.stdout else None

        hook({"hook_event_name": "Notification", "session_id": SESSION, "notification_type": "other"})
        con = sqlite3.connect(d / "team.db")
        for aid, name in (("aeng1", "eng1"), ("aanon0001", None)):
            con.execute("INSERT INTO agents(agent_id,session,handle,name,type,status,started,last_ts,last_tool,cursor,linked) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (aid, SESSION, name or "software-engineer#0001", name, "software-engineer", "running", time.time(), time.time(), "Bash", 0, "name"))
        con.commit()
        con.close()
        outs = []
        for i, (event, aid, tool, ti) in enumerate(STEPS):
            if event == "cli":
                subprocess.run([sys.executable, str(code / "team.py"), *ti], capture_output=True, text=True, env=env, cwd=tmp)
                continue
            inp = {"hook_event_name": event, "session_id": SESSION, "tool_use_id": f"tu-{i}"}
            if aid:
                inp.update(agent_id=aid, agent_type="software-engineer")
            if tool:
                inp.update(tool_name=tool, tool_input=ti)
            if event == "SubagentStop":
                inp.update(stop_hook_active=STEPS[i - 1][0] == "SubagentStop", last_assistant_message="All done.")
            out = hook(inp)
            outs.append(None if event == "SubagentStart" else out)
        con = sqlite3.connect(d / "team.db")
        events = [list(r) for r in con.execute("SELECT kind, actor, target, text, CASE WHEN kind='dm' THEN data END FROM events "
                                               "WHERE kind NOT IN ('tool','start','stop') ORDER BY id")]
        agents = [list(r) for r in con.execute("SELECT agent_id, status, cursor FROM agents ORDER BY agent_id")]
        con.close()
        got = json.dumps({"outputs": outs, "events": events, "agents": agents}, ensure_ascii=False)
        got = re.sub(r"x{50,}", lambda m: f"<x{len(m.group(0))}>", got)
        return json.loads(re.sub(r"<x\d+>… \[cut at \d+ of", "<x>… [cut at <n> of", got))


class DmOffTest(unittest.TestCase):
    def test_off_matches_the_live_code(self):
        for config in ({"lang": "en"}, {"lang": "en", "dm_hold": "off"}, {"lang": "en", "dm_hold": "yes"}):
            self.assertEqual(scenario(ROOT, config), GOLDEN, config)

    def test_on_differs(self):
        self.assertNotEqual(scenario(ROOT, {"lang": "en", "dm_hold": "on"}), GOLDEN)


if __name__ == "__main__":
    unittest.main()
