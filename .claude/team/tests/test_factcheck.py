import contextlib
import io
import json
import re
import random
from collections import Counter
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import teamlib as T
import hook

SESSION = "sess-factcheck-test"
NOW = "2027-03-03T10:00:00Z"
REF = datetime(2027, 3, 3, 10, 0)
DRAFT = "mcp__plugin_slack_slack__slack_send_message_draft"
WRONG = ("From this week the backup job prunes old database snapshots every Sunday at 03:00 UTC, "
         "the first run is Sunday, March 14.")
RIGHT = WRONG.replace("March 14", "March 7")
CLI = "python3 ~/project/.claude/team/team.py"
AGENTS = [("rev1", "reviewer#rev1", "reviewer"), ("rev2", "reviewer#rev2", "reviewer"), ("eng1", "software-engineer#eng1", "software-engineer"),
          ("cdx1", "codex#cdx1", "codex")]


def claim(token, source="crontab -l -u backup", observed="0 0 3 * * 0 /usr/local/bin/prune-snapshots --keep 7", kind="primary"):
    return {"token": token, "claim": token, "source": source, "observed": observed, "source_kind": kind}


SCHEDULE = [claim("Sunday"), claim("03:00 UTC")]
FIRST = claim("March 7", "python3: first firing of '0 0 3 * * 0' after 2027-03-03T10:00Z", "2027-03-07 03:00:00 UTC, Sunday")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.patches = [mock.patch.object(T, "DB", self.dir / "team.db"), mock.patch.object(T, "STATE", self.dir),
                        mock.patch.object(T, "FACT_DIR", self.dir / "factcheck"), mock.patch.dict(os.environ, {"TEAM_NOW": NOW})]
        for p in self.patches:
            p.start()
        con = T.connect()
        for aid, handle, atype in AGENTS:
            con.execute("INSERT INTO agents(agent_id,session,handle,type,status,started,last_ts,cursor,linked) VALUES(?,?,?,?,?,?,?,?,?)",
                        (aid, SESSION, handle, atype, "running", T.now(), T.now(), 0, "meta"))
        con.close()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def run_hook(self, tool, ti, agent=None, cwd=None):
        inp = {"hook_event_name": "PreToolUse", "session_id": SESSION, "tool_name": tool, "tool_input": ti, "cwd": str(cwd or self.dir),
               "tool_use_id": "tu"}
        if agent:
            inp["agent_id"] = agent
        buf = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(json.dumps(inp))), contextlib.redirect_stdout(buf):
            hook.main()
        out = buf.getvalue()
        return json.loads(out) if out else {}

    def reason(self, out):
        h = out.get("hookSpecificOutput") or {}
        return h.get("permissionDecisionReason") if h.get("permissionDecision") == "deny" else None

    def bash(self, cmd, agent=None, cwd=None):
        return self.reason(self.run_hook("Bash", {"command": cmd}, agent, cwd))

    def cli(self, *args, env=None):
        e = dict(os.environ, TEAM_DB=str(self.dir / "team.db"), TEAM_NOW=NOW, CLAUDE_CODE_SESSION_ID=SESSION)
        e.pop("TEAM_AS", None)
        e.update(env or {})
        return subprocess.run([sys.executable, str(ROOT / "team.py"), "factcheck", *args], capture_output=True, text=True, env=e)

    def write(self, name, text):
        p = self.dir / name
        p.write_text(text)
        return p

    def claims(self, name, items):
        return str(self.write(name, json.dumps(items)))

    def sql(self, q, *a):
        con = T.connect()
        try:
            return con.execute(q, a).fetchall()
        finally:
            con.close()

    def guards(self):
        return [json.loads(r["data"] or "{}") for r in self.sql("SELECT data FROM events WHERE kind='guard'")]

    def draft(self, text, agent=None):
        return self.reason(self.run_hook(DRAFT, {"channel_id": "C1", "message": text}, agent))

    def passed(self, text, items, who="reviewer#rev1", name="t.txt"):
        f = self.write(name, text)
        return self.cli("pass", str(f), "--as", who, "--claims", self.claims(name + ".json", items))


class GateTest(Base):
    def test_wrong_first_run_flow(self):
        why = self.draft(WRONG)
        self.assertIn('date "March 14"', why)
        self.assertIn("calendar check already fails", why)
        saved = T.FACT_DIR / f"{T.fact_hash(WRONG)}.txt"
        self.assertEqual(saved.read_text(), WRONG)
        self.assertTrue(any(g.get("hash") == T.fact_hash(WRONG) for g in self.guards()))
        r = self.cli("pass", str(saved), "--as", "reviewer#rev1", "--claims", self.claims("p.json", SCHEDULE))
        self.assertEqual(r.returncode, 1)
        self.assertIn('date "March 14" is covered by no valid primary claim', r.stderr)
        r = self.cli("pass", str(saved), "--as", "reviewer#rev1", "--claims", self.claims("f.json", SCHEDULE + [claim("March 14")]))
        self.assertEqual(r.returncode, 1)
        self.assertIn("fires first on 2027-03-07 03:00:00 UTC", r.stderr)
        self.assertTrue(self.draft(WRONG))
        self.assertTrue(self.draft(RIGHT))
        fixed = T.FACT_DIR / f"{T.fact_hash(RIGHT)}.txt"
        r = self.cli("pass", str(fixed), "--as", "reviewer#rev1", "--claims", self.claims("g.json", SCHEDULE + [FIRST]))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIsNone(self.draft(RIGHT))
        self.assertIsNone(self.draft("  " + RIGHT.replace(" every", "\n every") + "\n"))
        self.assertTrue(self.draft(RIGHT.replace("03:00", "04:00")))
        self.assertTrue(self.draft(RIGHT, agent="rev1"))

    def test_expiry_and_fail_after_pass(self):
        self.assertEqual(self.passed(RIGHT, SCHEDULE + [FIRST]).returncode, 0)
        self.assertIsNone(self.draft(RIGHT))
        self.sql("UPDATE factchecks SET ts=?", T.now() - T.FACT_TTL - 60)
        self.assertTrue(self.draft(RIGHT))
        self.assertEqual(self.passed(RIGHT, SCHEDULE + [FIRST], name="again.txt").returncode, 0)
        self.assertIsNone(self.draft(RIGHT))
        self.assertEqual(self.cli("fail", str(self.dir / "again.txt"), "--as", "reviewer#rev2", "--note", "date wrong").returncode, 0)
        self.assertTrue(self.draft(RIGHT))

    def test_no_tokens_ungated(self):
        self.assertIsNone(self.draft("ок, дякую"))
        self.assertIsNone(self.reason(self.run_hook("mcp__plugin_slack_slack__slack_send_message", {"channel_id": "D1", "message": "ок, дякую"})))
        out = subprocess.run([sys.executable, str(ROOT / "team.py"), "factcheck", "tokens", "-"], input="ок, дякую", capture_output=True, text=True,
                             env=dict(os.environ, TEAM_DB=str(self.dir / "team.db"))).stdout
        self.assertIn("no checkable facts", out)

    def test_too_long_denied_until_waived(self):
        text = "PROJ-58 " + "x " * (T.FACT_MAX // 2 + 10)
        why = self.draft(text)
        self.assertIn("over the 100000 limit", why)
        self.assertIn("Split the text", why)
        f = self.write("big.md", text)
        self.assertIn("over the 100000 limit", self.bash(f"gh pr comment 3 --body-file {f}"))
        self.assertIn("longer than", self.cli("pass", str(f), "--as", "reviewer#rev1", "--claims", "c.json").stderr)
        self.assertEqual(self.cli("waive", str(f), "--as", "lead", "--reason", "log dump").returncode, 0)
        self.assertIsNone(self.draft(text))
        self.assertIsNone(self.bash(f"gh pr comment 3 --body-file {f}"))
        self.assertIn("over the 100000 limit", self.draft("ок " * (T.FACT_MAX // 2)))

    def test_fails_open(self):
        with mock.patch.object(T, "fact_tokens", side_effect=RuntimeError("boom")):
            self.assertIsNone(self.draft(RIGHT))
        self.assertIn("RuntimeError: boom", (self.dir / "factcheck-errors.log").read_text())
        self.assertTrue(any(g.get("error") for g in self.guards()))

    def test_mcp_fields(self):
        edit = "mcp__claude_ai_Atlassian_Rovo__editJiraIssue"
        self.assertTrue(self.reason(self.run_hook(edit, {"issueIdOrKey": "PROJ-2", "fields": {"description": "Pruned 12.5 GiB"}})))
        self.assertIsNone(self.reason(self.run_hook(edit, {"issueIdOrKey": "PROJ-2", "fields": {"labels": ["v3.4.1"]}})))
        tr = "mcp__claude_ai_Atlassian_Rovo__transitionJiraIssue"
        self.assertIsNone(self.reason(self.run_hook(tr, {"issueIdOrKey": "PROJ-2", "transition": {"id": "31"}})))
        self.assertTrue(self.reason(self.run_hook(tr, {"issueIdOrKey": "PROJ-2", "transition": {"id": "31"},
                                                       "update": {"comment": [{"add": {"body": "Deployed v2.8.0"}}]}})))
        self.assertTrue(self.reason(self.run_hook("mcp__claude_ai_Atlassian_Rovo__addCommentToJiraIssue", {"issueIdOrKey": "PROJ-2", "commentBody": "Done in #57"})))
        self.assertTrue(self.reason(self.run_hook("mcp__claude_ai_Atlassian_Rovo__addWorklogToJiraIssue",
                                                  {"issueIdOrKey": "PROJ-2", "timeSpent": "2h", "commentBody": "Checked 7 snapshots"})))
        self.assertTrue(self.reason(self.run_hook("mcp__x__createJiraIssue", {"summary": "s", "additional_fields": {"customfield_1": "keep 30 days"}})))
        self.assertIsNone(self.reason(self.run_hook("mcp__x__createJiraIssue", {"summary": "s", "additional_fields": {"labels": ["v0.9.2"],
                                                                                                                   "priority": {"name": "P1"}}})))
        self.assertTrue(self.reason(self.run_hook("mcp__claude_ai_Atlassian_Rovo__updateConfluencePage",
                                                  {"pageId": "1", "body": "ok", "versionMessage": "bump to v2.8.0"})))
        adf = {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Pruned 12.5 GiB"}]}]}
        self.assertIn('number "12.5 GiB"', self.reason(self.run_hook("mcp__x__createJiraIssue", {"summary": "s", "description": adf})))
        for name in ("slack_read_channel", "slack_search_public", "slack_add_reaction"):
            self.assertIsNone(self.reason(self.run_hook(f"mcp__plugin_slack_slack__{name}", {"channel_id": "C1", "query": "PROJ-58 Mar 9"})))

    def test_stats(self):
        self.draft(RIGHT)
        self.bash(f"{CLI} factcheck pass x.txt --as software-engineer#eng1 --claims c", "eng1")
        f = self.write("n.txt", RIGHT)
        self.cli("fail", str(f), "--as", "reviewer#rev1", "--note", "date wrong")
        self.cli("waive", str(f), "--as", "lead", "--reason", "test")
        env = dict(os.environ, TEAM_DB=str(self.dir / "team.db"))
        out = json.loads(subprocess.run([sys.executable, str(ROOT / "team.py"), "stats", "--days", "1"], capture_output=True, text=True, env=env).stdout)
        self.assertEqual(out["factcheck"], {"pass": 0, "fail": 1, "waived": 1, "blocked": 1})


class ClaimsTest(Base):
    def test_exact_coverage(self):
        text = "Pruned 4 GiB in PROJ-21 across the 5 replicas"
        r = self.passed(text, [claim(text)])
        self.assertEqual(r.returncode, 1)
        self.assertIn("is not one of the facts", r.stderr)
        r = self.passed(text, [claim("PROJ-21"), claim("4 GiB")])
        self.assertIn('number "5 replicas" is covered by no valid primary claim', r.stderr)
        self.assertEqual(self.passed(text, [claim("PROJ-21"), claim("4 GiB"), claim("5 replicas")]).returncode, 0)

    def test_derived_or_empty_source_refused(self):
        r = self.passed(RIGHT, SCHEDULE + [claim("March 7", "PR #88 body", "first run March 7", "derived")])
        self.assertIn("only primary sources count", r.stderr)
        r = self.passed(RIGHT, SCHEDULE + [claim("March 7", "", "x")])
        self.assertIn("empty source", r.stderr)

    def test_cron_first_run_not_firing(self):
        text = "Pruning runs on cron `0 0 3 * * 0`; the first run is Saturday, March 6."
        r = self.passed(text, [claim("0 0 3 * * 0"), claim("Saturday"), claim("March 6")])
        self.assertEqual(r.returncode, 1)
        self.assertIn("is not a firing day of cron `0 0 3 * * 0`", r.stderr)

    def test_weekday_date_contradiction(self):
        r = self.passed("Restore drill: Monday, March 20 at 14:00 UTC.", [claim("Monday"), claim("March 20"), claim("14:00 UTC")])
        self.assertEqual(r.returncode, 1)
        self.assertIn('"Monday" next to "March 20": 2027-03-20 is a Saturday', r.stderr)

    def test_pass_checks_identity_and_authorship(self):
        f = self.write("n.txt", RIGHT)
        c = self.claims("c.json", SCHEDULE + [FIRST])
        self.assertIn("explicit --as", self.cli("pass", str(f), "--claims", c, env={"TEAM_AS": "reviewer#rev1"}).stderr)
        self.assertIn("only a reviewer or codex", self.cli("pass", str(f), "--as", "software-engineer#eng1", "--claims", c).stderr)
        self.run_hook("Write", {"file_path": str(self.dir / "draft.md"), "content": RIGHT}, "rev2")
        self.assertIn("wrote or edited", self.cli("pass", str(f), "--as", "reviewer#rev2", "--claims", c).stderr)
        self.assertEqual(self.cli("pass", str(f), "--as", "codex#cdx1", "--claims", c).returncode, 0)

    def test_waive_needs_explicit_lead(self):
        f = self.write("n.txt", RIGHT)
        self.assertIn("explicit --as lead", self.cli("waive", str(f), "--reason", "x").stderr)
        self.assertIn("explicit --as lead", self.cli("waive", str(f), "--as", "reviewer#rev1", "--reason", "x").stderr)
        self.assertEqual(self.cli("waive", str(f), "--as", "lead", "--reason", "internal").returncode, 0)
        self.assertIsNone(self.draft(RIGHT))
        self.assertTrue(any(g.get("waived") == T.fact_hash(RIGHT) for g in self.guards()))


class WhoTest(Base):
    def test_who_may_pass(self):
        f = self.write("n.txt", RIGHT)
        cmd = lambda who: f"{CLI} factcheck pass {f} --as {who} --claims c.json"
        self.assertIn("only a reviewer or codex", self.bash(cmd("lead")))
        self.assertIn("only a reviewer or codex", self.bash(cmd("software-engineer#eng1"), "eng1"))
        self.assertIn("as yourself", self.bash(cmd("reviewer#rev2"), "rev1"))
        self.assertIsNone(self.bash(cmd("reviewer#rev1"), "rev1"))
        self.assertIsNone(self.bash(f"cd {self.dir} && {CLI} factcheck pass n.txt --as codex#cdx1 --claims c.json", "cdx1"))
        self.assertIn("only a reviewer or codex", self.bash(f"bash -c '{cmd('lead')}'"))
        self.assertIn("only a reviewer or codex", self.bash(f"env FOO=1 {cmd('software-engineer#eng1')}", "eng1"))
        self.assertIn("as yourself", self.bash(f"TEAM_AS=reviewer#rev1 {CLI} factcheck pass {f} --claims c.json", "eng1"))

    def test_attribution_forms(self):
        self.assertIn("cannot attribute", self.bash("python3 -m team factcheck waive /tmp/b.txt --as lead --reason x", "eng1",
                                                    ROOT))
        self.assertIn("shell variable", self.bash("T=~/project/.claude/team/team.py; python3 $T factcheck pass f --as reviewer#rev1 --claims c", "rev1"))
        self.assertIsNone(self.bash("python3 -c \"print('factcheck', 'pass')\"", "eng1"))
        self.assertIsNone(self.bash("python3 -c \"print('use team.py factcheck pass after review')\"", "eng1"))
        self.assertIsNone(self.bash("python3 - <<'EOF'\ns = 'INSERT INTO factchecks(hash) VALUES(1)'\nEOF", "eng1"))
        self.assertIn("ledger", self.bash(f"sqlite3 {self.dir}/team.db \"insert into factchecks(hash,verdict) values('x','PASS')\"", "rev1"))
        self.assertIn("explicit `--as lead`", self.bash(f"{CLI} factcheck waive /tmp/b.txt --reason x"))
        self.assertIsNone(self.bash(f"{CLI} factcheck waive /tmp/b.txt --as lead --reason x"))
        self.assertIn("only the lead", self.bash(f"{CLI} factcheck waive /tmp/b.txt --as lead --reason x", "rev1"))

    def test_author_cannot_pass(self):
        own = self.dir / "own.txt"
        self.run_hook("Write", {"file_path": str(own), "content": RIGHT}, "rev2")
        own.write_text(RIGHT)
        self.assertIn("you wrote or edited", self.bash(f"{CLI} factcheck pass {own} --as reviewer#rev2 --claims c.json", "rev2"))
        self.draft(RIGHT)
        saved = T.FACT_DIR / f"{T.fact_hash(RIGHT)}.txt"
        self.assertIn("you wrote or edited", self.bash(f"{CLI} factcheck pass {saved} --as reviewer#rev2 --claims c.json", "rev2"))
        self.assertIsNone(self.bash(f"{CLI} factcheck pass {saved} --as reviewer#rev1 --claims c.json", "rev1"))
        edited = self.write("edited.txt", WRONG)
        self.run_hook("Edit", {"file_path": str(edited), "old_string": "March 14", "new_string": "March 7"}, "rev1")
        edited.write_text(RIGHT)
        self.assertIn("you wrote or edited", self.bash(f"{CLI} factcheck pass {saved} --as reviewer#rev1 --claims c.json", "rev1"))


class ReadOnlyTest(Base):
    def test_unparseable_read_only_allowed(self):
        for agent in ("rev1", None, "eng1"):
            self.assertIsNone(self.bash("grep -n \"gh pr create\" x | awk '{print $1}", agent))
            self.assertIsNone(self.bash("grep -n \"factcheck pass\" hook.py # it's", agent))
            self.assertIsNone(self.bash("python3 - <<'EOF'\nprint('gh pr create --title PROJ-6 --body 11')\nEOF\nbash -n /dev/null", agent))
            self.assertIsNone(self.bash("echo python3 team.py factcheck waive body.txt --reason example", agent))
            self.assertIsNone(self.bash("cat > /tmp/notes.md <<'EOF'\nUse gh pr create --title PROJ-2 then wait 4 days\nEOF", agent))
            self.assertIsNone(self.bash("python3 -c \"print('gh pr create --title PROJ-2 --body 5')\"", agent))
            self.assertIsNone(self.bash("rg -n 'gh\\s+pr\\s+(create|edit)' ~/project/.claude/", agent))
        self.assertIsNone(self.bash("gh pr create --help --body-file /does-not-exist"))
        self.assertIsNone(self.bash("gh pr view 57 --json body"))
        self.assertIsNone(self.bash("gh api repos/example-org/x/pulls/46/comments --jq '.[].body'"))
        self.assertIsNone(self.bash("gh pr review 57 --approve --body 'LGTM'"))
        self.assertIsNone(self.bash("gh pr edit 57 --add-label bug"))
        self.assertIsNone(self.bash("echo 'the high road through github' && ls"))

    def test_unparseable_writes_still_denied(self):
        self.assertIn("does not parse", self.bash("gh pr create --title 'PROJ-2 --body x"))
        self.assertIn("heredoc", self.bash("bash <<'EOF'\ngh pr comment 3 --body '30 days'\nEOF"))
        self.assertIn("does not parse", self.bash("grep x 'y ; python3 ~/project/.claude/team/team.py factcheck pass f --as reviewer#rev1", "rev1"))


class GhTest(Base):
    def test_body_sources(self):
        body = self.write("body.md", "Pruning keeps 7 snapshots per database; see PROJ-58.")
        self.assertIn('jira "PROJ-58"', self.bash(f"gh pr create --title 'PROJ-58: pruning' --body-file {body}"))
        self.assertIn("--body-file <literal path>", self.bash(f'gh pr create --title x --body "$(cat {body})"'))
        self.assertIn("not a regular file", self.bash("gh pr comment 57 --body-file - <<'EOF'\n7 snapshots\nEOF"))
        self.assertIn("not a regular file", self.bash("gh pr comment 57 --body-file /dev/stdin"))
        self.assertIn("not a regular file", self.bash("gh pr comment 57 --body-file /dev/fd/0"))
        fifo = self.dir / "pipe"
        os.mkfifo(fifo)
        self.assertIn("not a regular file", self.bash(f"gh pr comment 57 --body-file {fifo}"))
        big = self.write("big.md", "x" * (T.FACT_FILE_MAX + 1))
        self.assertIn("over 1000000 bytes: split the text", self.bash(f"gh pr comment 57 --body-file {big}"))
        self.assertIn("also used elsewhere", self.bash("cat > b.md <<'EOF'\n7 snapshots\nEOF\ngh pr comment 57 --body-file b.md"))
        self.assertIn("shell variable", self.bash("S=/x; gh pr create --title t --body-file $S/b.md"))
        self.assertIn("notes-file", self.bash("gh release create v1 --notes \"$NOTES\""))
        self.assertIn("takes the text", self.bash("gh release create v1 --generate-notes"))
        self.assertIn("takes the text", self.bash("gh pr create --fill"))
        self.assertIsNone(self.bash("gh pr comment 57 --body \"see \\`kubectl\\` output\""))
        self.assertIsNone(self.bash("gh pr comment 57 --body 'Use $HOME for it'"))
        self.assertIn('number "30 days"', self.bash("gh pr comment 57 --body 'Use $HOME for 30 days'"))

    def test_syntax_variants_gated(self):
        for cmd in ["gh --repo o/r pr comment 3 --body '30 days'", "gh -R o/r pr comment 3 --body '30 days'", "gh pr comment 3 -b'30 days'",
                    "gh pr comment 3 -b'30 days'", "env -i gh pr comment 3 --body '30 days'", "timeout 30 gh pr comment 3 --body '30 days'",
                    "echo 3 | xargs -I{} gh pr comment {} --body '30 days'", "nohup gh pr comment 3 --body='30 days'",
                    "gh pr close 3 --comment '30 days'", "gh issue close 3 -c '30 days'", "gh pr merge 3 --body '30 days'",
                    "gh pr merge 3 --subject 'PROJ-2: x'", "/opt/homebrew/bin/gh pr comment 3 --body '30 days'"]:
            self.assertTrue(self.bash(cmd), cmd)

    def test_gh_api(self):
        self.assertIn('version "v2.8.0"', self.bash("gh api -X POST repos/o/r/issues/46/comments -f body='Deployed v2.8.0'"))
        self.assertIn('version "v2.8.0"', self.bash("gh api repos/o/r/pulls/46/comments/5/replies -f body='Deployed v2.8.0'"))
        self.assertIn('version "v2.8.0"', self.bash("gh api --method PATCH repos/o/r/issues/46 -f title='Ship v2.8.0'"))
        f = self.write("c.md", "Pruned 7 snapshots")
        self.assertIn('number "7 snapshots"', self.bash(f"gh api repos/o/r/issues/46/comments -F body=@{f}"))
        self.assertIn('number "30 days"', self.bash("gh api graphql -f query='mutation { addComment(input: {body: \"30 days\"}) { clientMutationId } }'"))
        self.assertIn("--input", self.bash("gh api -X POST repos/o/r/issues/46/comments --input body.json"))
        self.assertIsNone(self.bash("gh api graphql -f query='query { viewer { login } }'"))
        self.assertIsNone(self.bash("gh api -X POST repos/o/r/issues/46/labels -f 'labels[]=bug'"))
        self.assertIsNone(self.bash("gh api -X DELETE repos/o/r/issues/comments/5"))

    def test_pr_title_flow(self):
        body = self.write("body.md", "The cache warms up after 4 cold requests.")
        cmd = f"gh pr create --title 'PROJ-64: warm the cache' --body-file {body}"
        why = self.bash(cmd)
        self.assertIn('jira "PROJ-64"', why)
        saved = T.FACT_DIR / f"{T.fact_hash('PROJ-64: warm the cache' + chr(10) + body.read_text())}.txt"
        self.assertIn(str(saved), why)
        self.assertEqual(saved.read_text(), "PROJ-64: warm the cache\nThe cache warms up after 4 cold requests.")
        c = self.claims("c.json", [claim("PROJ-64", "jira getJiraIssue PROJ-64", "warm the cache"),
                                   claim("4 cold", "git show HEAD:app/cache.py | grep WARM_REQUESTS", "WARM_REQUESTS = 4")])
        r = self.cli("pass", str(saved), "--as", "reviewer#rev1", "--claims", c)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIsNone(self.bash(cmd))
        self.assertTrue(self.bash(cmd.replace("PROJ-64:", "PROJ-65:")))


class ExistingGuardsTest(Base):
    def test_git_guard_edit_claim_chat_identity(self):
        repo = (self.dir / "repo").resolve()
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        held = "/opt/_never_created/held.py"
        self.sql("INSERT INTO claims(path,agent_id,actor,session,repo,rel,worktree,branch,task,since,touched) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                 str(repo / "a.py"), "eng1", "software-engineer#eng1", SESSION, str(repo / ".git"), "a.py", str(repo), "main", None, T.now(), T.now())
        self.sql("INSERT INTO claims(path,agent_id,actor,session,repo,rel,worktree,branch,task,since,touched) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                 held, "eng1", "software-engineer#eng1", SESSION, None, None, None, None, None, T.now(), T.now())
        self.assertIn("Team guard", self.bash("git checkout main", "rev1", repo))
        self.assertIn("Team guard", self.bash(f"cd {repo} && git stash", "rev1"))
        self.assertIn("Team guard", self.bash(f"git -C {repo} reset --hard", "rev1"))
        self.assertIsNone(self.bash("git checkout -b foo", "rev1", repo))
        self.assertIsNone(self.bash("git stash list", "rev1", repo))
        self.assertIsNone(self.bash("git checkout main", "eng1", repo))
        self.assertIsNone(self.bash("git commit -m 'PROJ-64: fix 2 bugs, first run Sunday, March 14'", "rev1", repo))
        self.assertIn("Team claim conflict", self.reason(self.run_hook("Edit", {"file_path": held, "old_string": "a", "new_string": "b"}, "rev1")))
        self.assertIsNone(self.reason(self.run_hook("Edit", {"file_path": held, "old_string": "a", "new_string": "b"}, "eng1")))
        self.assertIsNone(self.reason(self.run_hook("Edit", {"file_path": held, "old_string": "a", "new_string": "b"})))
        self.assertIsNone(self.bash(f"{CLI} say --as reviewer#rev1 'checking 2 things'", "rev1"))
        self.assertIn("add `--as reviewer#rev1`", self.bash(f"{CLI} say 'hi'", "rev1"))
        self.assertIn("post as yourself", self.bash(f"{CLI} say --as codex#cdx1 'hi'", "rev1"))

    def test_gate_overhead(self):
        con = T.connect()
        me = T.identity(con, {"session_id": SESSION})
        cmds = ["ls -la", "git status && git log --oneline -5", "gh pr view 57 --json body", "grep -rn 'github' . | head", "python3 -m pytest -q"]
        t = time.perf_counter()
        for _ in range(20):
            for c in cmds:
                T.fail_open(con, me, T.bash_facts, c, str(self.dir))
        per = (time.perf_counter() - t) / (20 * len(cmds))
        self.assertLess(per, 0.005)
        self.assertEqual(self.passed(RIGHT, SCHEDULE + [FIRST]).returncode, 0)
        t = time.perf_counter()
        for _ in range(20):
            self.assertIsNone(T.fail_open(con, me, T.mcp_facts, DRAFT, {"channel_id": "C1", "message": RIGHT}))
        self.assertLess((time.perf_counter() - t) / 20, 0.02)
        con.close()
        t = time.perf_counter()
        self.bash("ls -la", "rev1")
        self.assertLess(time.perf_counter() - t, 0.1)


class ScheduleTest(Base):
    def test_schedule_and_first_run_in_nearby_sentences(self):
        for text in ["Heads-up: the backup service on staging prunes old snapshots every Sunday at 03:00 UTC, "
                     "the first run is Sunday, March 14.",
                     "The backup job prunes old snapshots every Sunday at 03:00 UTC. The first run is Sunday, March 14.",
                     "The first run is Sunday, March 14. After that it runs every Sunday at 03:00 UTC.",
                     "Бекап-сервіс чиститиме знімки щонеділі о 03:00 UTC. Перший запуск — неділя, 14 березня.",
                     "Pruning uses cron `0 3 * * 0`. The first run is Sunday, March 14.",
                     "Знімки чистимо щонеділі о 03:00 UTC; перший запуск 14.03."]:
            self.assertIn("fires first on 2027-03-07", " ".join(T.fact_calendar(text, REF)), text)
        far = ("We deploy on March 10. The office is closed on Friday. Bring a laptop. "
               "The pruning runs every Sunday at 03:00 UTC, first run Sunday, March 14.")
        self.assertIn("fires first on 2027-03-07", " ".join(T.fact_calendar(far, REF)))
        self.assertTrue(T.fact_calendar("Demos are on Tuesdays. The office is open. Bring a laptop. The first run is Tuesday, March 16.", REF))

    def test_later_start_accepted(self):
        for text in ["From Monday, March 8 the pruning runs every Sunday at 03:00 UTC, first run Sunday, March 14.",
                     "Starting 2027-03-08, pruning runs every Sunday at 03:00 UTC; first run Sunday, March 14.",
                     "After the upgrade on 08.03 the pruning runs every Sunday at 03:00 UTC, first run Sunday, March 14.",
                     "Після оновлення 8 березня чистка щонеділі о 03:00 UTC, перший запуск 14 березня.",
                     "With the 2.8.0 release on March 8, pruning runs every Sunday; the first run is Sunday, March 14.",
                     "We deploy the pruning policy on Monday, March 8. It runs every Sunday at 03:00 UTC, so the first run is Sunday, March 14."]:
            self.assertEqual(T.fact_calendar(text, REF), [], text)
        self.assertEqual(self.passed("From Monday, March 8 the pruning runs every Sunday at 03:00 UTC, first run Sunday, March 14.",
                                     [claim("Monday"), claim("March 8"), claim("Sunday"), claim("03:00 UTC"), claim("March 14")]).returncode, 0)

    def test_yearless_dm_never_refuses_alone(self):
        for text in ["from 4.10, Thursday rollout", "We moved the workers to 24.04, Friday's build is green.",
                     "Latency зросла з 30.02 до 31.07 мс після апдейту.", "Release on Wed, the 10.03 build.", "Зробимо до 31.04."]:
            self.assertEqual(T.fact_calendar(text, REF), [], text)
        self.assertIn(("date", "10.03"), [(t["kind"], t["text"]) for t in T.fact_tokens("Release on Wed 10.03.")])
        self.assertEqual(T.fact_calendar("Release on Wed, 2027-03-09.", REF), ['"Wed" next to "2027-03-09": 2027-03-09 is a Tuesday'])
        self.assertEqual(T.fact_calendar("Зробимо до 31.04.2027.", REF), ['"31.04.2027" is not a real calendar date'])

    def test_pr_review_comment_flag(self):
        for cmd in ["gh pr review 46 --comment --body 'PROJ-2 deployed Mar 9'", "gh pr review 46 --comment -b 'PROJ-2 deployed Mar 9'",
                    "gh pr review 46 -c --body 'PROJ-2 deployed Mar 9'", "gh pr review 46 --body 'PROJ-2 deployed Mar 9' --comment",
                    "gh pr close 46 --comment 'PROJ-2 deployed Mar 9'", "gh issue reopen 46 -c 'PROJ-2 deployed Mar 9'"]:
            self.assertIn('jira "PROJ-2"', self.bash(cmd), cmd)
        f = self.write("r.md", "PROJ-2 deployed Mar 9")
        self.assertIn('jira "PROJ-2"', self.bash(f"gh pr review 46 --comment --body-file {f}"))

    def test_graphql_mutations(self):
        self.assertIsNone(self.bash("gh api graphql -f query='mutation { resolveReviewThread(input:{threadId:\"PRRT_kwDOabc\"}) { thread { id } } }'"))
        self.assertIsNone(self.bash("gh api graphql -f query='mutation { markPullRequestReadyForReview(input:{pullRequestId:\"PR_x\"}) { clientMutationId } }'"))
        self.assertIsNone(self.bash("gh api graphql -f query='query { repository(owner:\"x\",name:\"mutation\") { name } }'"))
        cmd = "gh api graphql -f query='mutation { addPullRequestReviewThreadReply(input:{pullRequestReviewThreadId:\"PRRT_x\", body:\"Fixed in v2.8.0\"}) { comment { id } } }'"
        why = self.bash(cmd)
        self.assertIn('version "v2.8.0"', why)
        saved = why.split("saved at ")[1].split(" ")[0]
        self.assertEqual(Path(saved).read_text(), "PRRT_x\nFixed in v2.8.0")
        c = self.claims("c.json", [claim("v2.8.0", "gh release view v2.8.0 -R example-org/app", "v2.8.0 published 2027-02-15")])
        self.assertEqual(self.cli("pass", saved, "--as", "reviewer#rev1", "--claims", c).returncode, 0)
        self.assertIsNone(self.bash(cmd))
        self.assertIn('number "30 days"', self.bash("gh api graphql -f query='mutation($b: String!) { addComment(input:{subjectId:\"x\", body:$b}) { clientMutationId } }' -f body='keep 30 days'"))
        self.assertIn('number "30 days"', self.bash("gh api repos/o/r/issues/23/comments -f 'body=Use $HOME for 30 days'"))

    def test_help_as_value_is_text(self):
        self.assertIn('number "30 days"', self.bash("gh pr create --title '30 days' --body '--help'"))
        self.assertIn('number "30 days"', self.bash("gh pr comment 3 --body '30 days' -b --help"))
        self.assertIsNone(self.bash("gh pr comment --help"))

    def test_read_only_forms_allowed(self):
        self.assertIsNone(self.bash("T=~/project/.claude/team/team.py; python3 $T factcheck status", "eng1"))
        self.assertIsNone(self.bash("T=~/project/.claude/team/team.py; python3 $T factcheck tokens /tmp/x.txt", "eng1"))
        self.assertIsNone(self.bash(f"sqlite3 -readonly {self.dir}/team.db \"select verdict, count(*) from factchecks group by 1\"", "eng1"))
        self.assertIn("ledger", self.bash(f"sqlite3 {self.dir}/team.db \"update factchecks set verdict='PASS'\"", "eng1"))
        self.assertIn("ledger", self.bash(f"sqlite3 {self.dir}/team.db \"DELETE FROM factchecks\"", "eng1"))
        self.assertIn("shell variable", self.bash("T=~/project/.claude/team/team.py; python3 $T factcheck fail f --as software-engineer#eng1 --note x", "eng1"))

    def test_heredoc_piped_to_shell(self):
        self.assertIn("heredoc", self.bash("cat <<'EOF' | bash\ngh pr comment 3 --body 'PROJ-2 shipped Mar 9'\nEOF"))
        self.assertIn("heredoc", self.bash("cat <<'EOF' | sh -s\ngh pr comment 3 --body 'PROJ-2 shipped Mar 9'\nEOF"))
        self.assertIsNone(self.bash("cat <<'EOF' | grep gh\ngh pr comment 3 --body 'PROJ-2 shipped Mar 9'\nEOF"))


class CalendarTest(Base):
    FLAG = [
        "The backup job prunes old snapshots every Sunday at 03:00 UTC. For each database we keep the 7 most recent daily "
        "snapshots, plus any snapshot taken in the last 30 days. The first run is Sunday, March 14.",
        "Pruning every Sunday at 03:00 UTC. Keeps 7 snapshots. First run Sunday, March 14.",
        "Бекап-сервіс чиститиме знімки щонеділі о 03:00 UTC. Для кожної бази лишаємо 7 найновіших знімків і все, що зроблено "
        "за останні 30 днів. Перший запуск — неділя, 14 березня.",
        "The backup job prunes old snapshots every Sunday at 03:00 UTC and "
        + "it keeps the newest snapshots of every database and anything taken recently, " * 3
        + "the first run is Sunday, March 14.",
        "Нагадую: дедлайн у четвер 12.03.",
        "Release on Wed 9.03.",
        "Pruning runs every Sunday at 03:00 UTC; the first run is scheduled for Sunday, 14.03.",
    ]
    OK = [
        "The pruning runs every Sunday at 03:00 UTC, and we also verify backups daily; the first run is Sunday, March 7.",
        "First audit of the replicas is Tuesday, March 9. Snapshots run daily at 01:30 UTC.",
        "Standup daily at 09:45; next sync is Friday, March 5.",
        "Every Thursday we meet. Next sync with the vendor is on Thursday, March 4.",
        "next pass over the runbook on Friday, March 5; the pruning runs every Sunday.",
        "We moved the workers to 24.04, Friday's build is green.",
        "from 4.10, Thursday rollout",
        "Release on Tue 9.03.",
        "Нагадую: дедлайн у п'ятницю 12.03.",
        "Pruning runs every Sunday at 03:00 UTC; the first run is scheduled for Sunday, 7.03.",
        "The backup job prunes old snapshots every Sunday at 03:00 UTC. For each database we keep the 7 most recent daily "
        "snapshots, plus any snapshot taken in the last 30 days. The first run is Sunday, March 7.",
    ]

    def test_calendar_flags(self):
        for text in self.FLAG:
            self.assertTrue(T.fact_calendar(text, REF), text)

    def test_calendar_passes(self):
        for text in self.OK:
            self.assertEqual(T.fact_calendar(text, REF), [], text)

    def test_any_matching_schedule(self):
        text = "The pruning runs every Sunday at 03:00 UTC, and we also verify backups daily; the first run is Sunday, March 14."
        self.assertIn("fires first on", " ".join(T.fact_calendar(text, REF)))

    def test_graphql_fields(self):
        q = "gh api graphql -f query='mutation($m: String!) { addComment(input:{subjectId:\"x\", body:$m}) { clientMutationId } }'"
        self.assertIn('number "30 days"', self.bash(q + " -f msg='keep 30 days'"))
        self.assertIsNone(self.bash(q + " -f msg='done'"))
        f = self.write("q.graphql", 'mutation { addComment(input:{subjectId:"x", body:"Fixed in v2.8.0"}) { clientMutationId } }')
        self.assertIn('version "v2.8.0"', self.bash(f"gh api graphql -F query=@{f}"))
        self.assertIn("shell substitution", self.bash(f'gh api graphql -f query="$(cat {f})"'))
        self.assertIsNone(self.bash("gh api graphql -f query='mutation { resolveReviewThread(input:{threadId:\"PRRT_x\"}) { thread { id } } }' -F n=3"))

    def test_ttl_is_24h(self):
        self.assertEqual(T.FACT_TTL, 24 * 3600)
        self.assertEqual(self.passed(RIGHT, SCHEDULE + [FIRST]).returncode, 0)
        self.sql("UPDATE factchecks SET ts=?", T.now() - 24 * 3600 + 120)
        self.assertIsNone(self.draft(RIGHT))
        self.sql("UPDATE factchecks SET ts=?", T.now() - 24 * 3600 - 120)
        self.assertTrue(self.draft(RIGHT))


PR_TITLE = "PROJ-41: bump parser-lib to 2.4.0"
PR_BODY = "Bumps `parser-lib` from 2.3.0 to 2.4.0 (`^2.4.0` and `poetry.lock`). The unit tests pass: 34 unit."
PR_CLAIMS = [claim("PROJ-41", "jira getJiraIssue PROJ-41", "bump parser-lib"), claim("2.4.0", "pip index versions parser-lib", "2.4.0"),
             claim("2.3.0", "git show master:pyproject.toml", "^2.3.0"), claim("34 unit", "pytest -q", "34 passed")]
JIRA = "mcp__claude_ai_Atlassian_Rovo__createJiraIssue"
JIRA_EDIT = "mcp__claude_ai_Atlassian_Rovo__editJiraIssue"


class GateTextTest(Base):
    def gh(self, title, body_file, verb="pr create"):
        return self.bash(f"gh {verb} --title '{title}' --body-file {body_file}")

    def test_heading_draft_pass_opens_the_gate(self):
        body = self.write("body.md", PR_BODY)
        for i, head in enumerate(["# ", "**Title:** ", "Title: "]):
            self.sql("DELETE FROM factchecks")
            self.assertTrue(self.gh(PR_TITLE, body))
            r = self.passed(f"{head}{PR_TITLE}\n\n{PR_BODY}\n", PR_CLAIMS, name=f"draft{i}.md")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIsNone(self.gh(PR_TITLE, body), head)
            self.assertIsNone(self.reason(self.run_hook(JIRA, {"projectKey": "PROJ", "summary": PR_TITLE, "description": PR_BODY})), head)
            self.assertTrue(self.gh(PR_TITLE.replace("2.4.0", "2.4.1"), body))

    def test_body_pass_does_not_cover_the_title(self):
        text = "Production runs v1.2.3. Staging runs v4.5.6."
        body = self.write("body.md", text)
        r = self.passed(text, [claim("v1.2.3"), claim("v4.5.6")], name="b.md")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('version "v4.5.6"', self.gh("Production runs v4.5.6.", body))
        self.assertTrue(self.reason(self.run_hook(JIRA_EDIT, {"issueIdOrKey": "PROJ-2", "fields": {"summary": "Production runs v4.5.6.",
                                                                                                     "description": text}})))

    def test_own_pass_does_not_hide_a_fail(self):
        body = self.write("body.md", PR_BODY)
        self.assertEqual(self.passed(f"# {PR_TITLE}\n\n{PR_BODY}\n", PR_CLAIMS, name="draft.md").returncode, 0)
        gate = self.write("gate.txt", f"{PR_TITLE}\n{PR_BODY}")
        self.assertEqual(self.cli("fail", str(gate), "--as", "reviewer#rev2", "--note", "2.3.0 is wrong").returncode, 0)
        self.assertEqual(self.cli("pass", str(gate), "--as", "codex#cdx1", "--claims", self.claims("g.json", PR_CLAIMS)).returncode, 0)
        cmd = f"gh pr create --title '{PR_TITLE}' --body-file {body}"
        self.assertTrue(self.bash(cmd, "cdx1"))
        self.assertIsNone(self.bash(cmd))

    def test_newer_fail_on_any_form_wins(self):
        jira = lambda: self.reason(self.run_hook(JIRA, {"projectKey": "PROJ", "summary": "Status", "description": "Runs 2 replicas."}))
        self.assertEqual(self.passed("Status\nRuns 2 replicas.", [claim("2 replicas")], name="exact.md").returncode, 0)
        self.assertIsNone(jira())
        self.assertEqual(self.cli("fail", str(self.write("draft.md", "# Status\nRuns 2 replicas.")), "--as", "reviewer#rev2", "--note", "3 now").returncode, 0)
        self.assertTrue(jira())
        self.assertEqual(self.passed("Status\nRuns 2 replicas.", [claim("2 replicas")], name="exact2.md").returncode, 0)
        self.assertIsNone(jira())
        self.assertEqual(self.cli("fail", str(self.write("body.md", "Runs 2 replicas.")), "--as", "reviewer#rev2", "--note", "3 now").returncode, 0)
        self.assertTrue(jira())

    def test_newer_fail_on_the_gate_text_wins(self):
        body = self.write("body.md", PR_BODY)
        self.assertEqual(self.passed(f"# {PR_TITLE}\n\n{PR_BODY}\n", PR_CLAIMS, name="draft.md").returncode, 0)
        self.assertIsNone(self.gh(PR_TITLE, body))
        gate = self.write("gate.txt", f"{PR_TITLE}\n{PR_BODY}")
        self.assertEqual(self.cli("fail", str(gate), "--as", "reviewer#rev2", "--note", "2.3.0 is wrong").returncode, 0)
        self.assertTrue(self.gh(PR_TITLE, body))
        self.assertEqual(self.passed(f"# {PR_TITLE}\n\n{PR_BODY}\n", PR_CLAIMS, name="draft2.md").returncode, 0)
        self.assertIsNone(self.gh(PR_TITLE, body))
        self.assertEqual(self.passed(PR_BODY, PR_CLAIMS[1:], name="body-pass.md").returncode, 0)
        self.assertEqual(self.passed(PR_TITLE, PR_CLAIMS[:2], name="title-pass.md").returncode, 0)
        self.assertIsNone(self.gh(PR_TITLE, body))
        self.assertEqual(self.cli("fail", str(gate), "--as", "reviewer#rev2", "--note", "again").returncode, 0)
        self.assertTrue(self.gh(PR_TITLE, body))

    def test_call_form_records_the_gate_text(self):
        draft = self.write("draft.md", f"# {PR_TITLE}\n\n{PR_BODY}\n")
        c = self.claims("c.json", PR_CLAIMS)
        out = self.cli("tokens", str(draft), "--call", "jira-create", "--json")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(sorted(t["token"] for t in json.loads(out.stdout)), sorted(x["token"] for x in PR_CLAIMS))
        r = self.cli("pass", str(draft), "--as", "reviewer#rev1", "--claims", c, "--call", "jira-create")
        self.assertEqual(r.returncode, 0, r.stderr)
        gate = T.fact_hash(f"{PR_TITLE}\n{PR_BODY}")
        self.assertIn(gate, r.stdout)
        self.assertTrue((T.FACT_DIR / f"{gate}.txt").is_file())
        self.assertEqual(self.sql("SELECT hash FROM factchecks ORDER BY id DESC LIMIT 1")[0]["hash"], gate)
        self.assertIsNone(self.reason(self.run_hook(JIRA, {"projectKey": "PROJ", "summary": PR_TITLE, "description": PR_BODY})))
        body = self.write("body.md", PR_BODY)
        title = "PROJ-41: release 2.4.0 notes"
        for form, call in [("gh-pr-create", lambda: self.gh(title, body)), ("gh-pr-edit", lambda: self.gh(title, body, "pr edit 46")),
                           ("gh-release-create", lambda: self.bash(f"gh release create v2.4.0 --title '{title}' --notes-file {body}")),
                           ("jira-edit", lambda: self.reason(self.run_hook(JIRA_EDIT, {"issueIdOrKey": "PROJ-2",
                                                                                         "fields": {"summary": title, "description": PR_BODY}})))]:
            self.sql("DELETE FROM factchecks")
            self.assertTrue(call(), form)
            r = self.cli("pass", str(body), "--as", "reviewer#rev1", "--claims", c, "--call", form, "--title", title)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIsNone(call(), form)
        self.sql("DELETE FROM factchecks")
        r = self.cli("pass", str(body), "--as", "reviewer#rev1", "--claims", self.claims("s.json", PR_CLAIMS[1:]), "--call", "slack-draft")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIsNone(self.draft(PR_BODY))

    def test_call_form_refusals(self):
        draft = self.write("plain.md", PR_BODY)
        c = self.claims("c.json", PR_CLAIMS)
        self.assertIn("--title", self.cli("pass", str(draft), "--as", "reviewer#rev1", "--claims", c, "--call", "jira-create").stderr)
        self.assertIn("--call", self.cli("pass", str(draft), "--as", "reviewer#rev1", "--claims", c, "--title", "x").stderr)
        self.assertNotEqual(self.cli("pass", str(draft), "--as", "reviewer#rev1", "--claims", c, "--call", "email").returncode, 0)
        self.assertIsNone(self.bash(f"{CLI} factcheck pass {draft} --as reviewer#rev1 --claims c.json --call jira-create --title 'PROJ-9 x'", "rev1"))
        self.run_hook("Write", {"file_path": str(draft), "content": PR_BODY}, "rev2")
        self.assertIn("you wrote or edited", self.bash(f"{CLI} factcheck pass --call gh-pr-create --title 'PROJ-9 x' {draft} --as reviewer#rev2 "
                                                       f"--claims c.json", "rev2"))


class SourceKindTest(Base):
    def setUp(self):
        super().setUp()
        self.keep = self.dir / "keep"
        (self.keep / "T-9").mkdir(parents=True)
        for p in (mock.patch.dict(os.environ, {"TEAM_KEEP": str(self.keep)}), mock.patch.object(T, "KEEP", self.keep)):
            p.start()
            self.patches.append(p)

    def lead_file(self, text="NAME   READY   UP-TO-DATE\napi-server   4/4   4\nreplicas: 4\n"):
        p = self.keep / "T-9" / "raw-prod.txt"
        p.write_text(text)
        return p

    def test_lead_output_source(self):
        raw = self.lead_file()
        text = "The prod api-server runs 4 replicas."
        r = self.passed(text, [claim("4 replicas", str(raw), "replicas: 4", "lead-output")])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIsNone(self.draft(text))
        stored = json.loads(self.sql("SELECT claims FROM factchecks")[0]["claims"])
        self.assertEqual(stored[0]["source_kind"], "lead-output")
        self.assertEqual(stored[0]["source_hash"], T.fact_hash(raw.read_text()))
        self.assertIn("lead-output 1", self.cli("status", str(self.dir / "t.txt")).stdout)
        env = dict(os.environ, TEAM_DB=str(self.dir / "team.db"))
        out = json.loads(subprocess.run([sys.executable, str(ROOT / "team.py"), "stats", "--days", "1"], capture_output=True, text=True, env=env).stdout)
        self.assertEqual(out["factcheck_pass_sources"], {"primary": 0, "lead-output": 1, "slack": 0})

    def test_lead_output_refusals(self):
        raw = self.lead_file()
        text = "The prod api-server runs 4 replicas."
        outside = self.write("outside.txt", raw.read_text())
        for source, observed, want in [(str(raw), "replicas: 6", "is not in"), ("raw-prod.txt", "replicas: 4", "absolute path"),
                                       (str(self.keep / "T-9" / "none.txt"), "replicas: 4", "cannot read"), (str(raw), "", "empty observed"),
                                       (str(outside), "replicas: 4", "keep/ folder"), (str(ROOT / "teamlib.py"), "import json", "keep/ folder")]:
            r = self.passed(text, [claim("4 replicas", source, observed, "lead-output")])
            self.assertEqual(r.returncode, 1, source)
            self.assertIn(want, r.stderr, source)
        self.run_hook("Write", {"file_path": str(raw), "content": raw.read_text()}, "eng1")
        r = self.passed(text, [claim("4 replicas", str(raw), "replicas: 4", "lead-output")])
        self.assertIn("software-engineer#eng1 wrote", r.stderr)

    def test_lead_output_is_not_a_written_file(self):
        text = "The prod api-server runs 6 replicas."
        draft = self.keep / "T-9" / "draft.md"
        self.run_hook("Write", {"file_path": str(draft), "content": "replicas: 6\n"})
        draft.write_text("replicas: 6\n")
        r = self.passed(text, [claim("6 replicas", str(draft), "replicas: 6", "lead-output")])
        self.assertIn("lead wrote", r.stderr)
        raw = self.lead_file("The prod api-server runs 6 replicas.\n")
        r = self.cli("pass", str(raw), "--as", "reviewer#rev1", "--claims", self.claims("c.json", [claim("6 replicas", str(raw), "runs 6 replicas", "lead-output")]))
        self.assertIn("is the file under check", r.stderr)

    def test_abbreviated_options_are_refused(self):
        f = self.write("n.txt", RIGHT)
        c = self.claims("c.json", SCHEDULE + [FIRST])
        for args in (["--cl", c, "--as", "reviewer#rev1"], ["--claims", c, "--as", "reviewer#rev1", "--cal", "slack-draft"],
                     ["--claims", c, "--as", "reviewer#rev1", "--call", "gh-pr-create", "--ti", "PROJ-9 x"]):
            r = self.cli("pass", str(f), *args)
            self.assertEqual(r.returncode, 2, args)
            self.assertIn("unrecognized arguments", r.stderr)
        self.assertEqual(self.sql("SELECT COUNT(*) AS n FROM factchecks")[0]["n"], 0)

    def test_source_path_and_value_are_exact(self):
        raw = self.keep / "T-9" / "raw.txt"
        self.run_hook("Write", {"file_path": str(raw), "content": "replicas: 4\n"})
        raw.write_text("replicas: 4\n")
        r = self.passed("The prod api-server runs 4 replicas.", [claim("4 replicas", str(raw) + " ", "replicas: 4", "lead-output")])
        self.assertIn("lead wrote", r.stderr)
        forty = self.lead_file("replicas: 40\n")
        r = self.passed("The prod api-server runs 4 replicas.", [claim("4 replicas", str(forty), "replicas: 4", "lead-output")], name="u.txt")
        self.assertIn("is not in", r.stderr)
        self.lead_file("x replicas: 4, y\n")
        self.assertEqual(self.passed("The prod api-server runs 4 replicas.", [claim("4 replicas", str(forty), "replicas: 4", "lead-output")],
                                     name="v.txt").returncode, 0)

    def test_lead_output_that_holds_the_draft_is_refused(self):
        text = "The prod api-server runs 6 replicas."
        draft = self.lead_file("Draft for Robin:\n" + text + "\n")
        saved = self.write("copy.txt", text)
        r = self.cli("pass", str(saved), "--as", "reviewer#rev1", "--claims", self.claims("c.json", [claim("6 replicas", str(draft), "runs 6 replicas", "lead-output")]))
        self.assertEqual(r.returncode, 1)
        self.assertIn("holds the text under check", r.stderr)

    def test_call_body_file_is_not_its_own_source(self):
        body = self.lead_file("The prod api-server runs 6 replicas.\n")
        title = "PROJ-1: api-server runs 6 replicas"
        c = self.claims("c.json", [claim("PROJ-1", "jira getJiraIssue PROJ-1", "api-server"), claim("6 replicas", str(body), "runs 6 replicas", "lead-output")])
        r = self.cli("pass", str(body), "--as", "reviewer#rev1", "--claims", c, "--call", "gh-pr-create", "--title", title)
        self.assertEqual(r.returncode, 1)
        self.assertIn("is the file under check", r.stderr)
        self.assertTrue(self.bash(f"gh pr create --title '{title}' --body-file {body}"))
        draft = self.write("body.md", "The prod api-server runs 6 replicas.\n")
        r = self.cli("pass", str(draft), "--as", "reviewer#rev1", "--claims", c, "--call", "gh-pr-create", "--title", title)
        self.assertEqual(r.returncode, 1)
        self.assertIn("holds the text under check", r.stderr)

    def test_lead_output_value_matches_the_token(self):
        text = "The prod api-server runs 4 replicas."
        for raw, observed in [("replicas: 4.5\n", "replicas: 4"), ("replicas: 40\n", "replicas: 40"), ("replicas: 1,4\n", "replicas: 1,4")]:
            f = self.lead_file(raw)
            r = self.passed(text, [claim("4 replicas", str(f), observed, "lead-output")], name="v.txt")
            self.assertEqual(r.returncode, 1, raw)
        f = self.lead_file("replicas: 4\n")
        self.assertEqual(self.passed(text, [claim("4 replicas", str(f), "replicas: 4", "lead-output")], name="w.txt").returncode, 0)

    def test_lead_output_units_and_padded_dates(self):
        for i, (text, raw, observed) in enumerate([
                ("The pod requests 3 GiB of memory.", "resources:\n  requests:\n    memory: 3Gi\n", "memory: 3Gi"),
                ("The backup job last ran on January 7.", "lastScheduleTime: 2026-01-07T04:30:00Z\n", "lastScheduleTime: 2026-01-07T04:30:00Z"),
                ("The CPU limit is 250m.", "limits:\n  cpu: 250m\n", "cpu: 250m"),
                ("The prod api-server runs 4 replicas.", "NAME        READY   UP-TO-DATE\napi-server   4/4     4\n", "api-server   4/4     4")]):
            f = self.lead_file(raw)
            claims = [claim(t["text"], str(f), observed, "lead-output") for t in T.fact_tokens(text)]
            r = self.passed(text, claims, name=f"u{i}.txt")
            self.assertEqual(r.returncode, 0, (text, r.stderr))

    def test_lead_output_hyphen_after_a_word(self):
        for i, (text, raw, observed) in enumerate([
                ("The fix shipped in PROJ-41.", "key: PROJ-41\nstatus: Done\n", "key: PROJ-41"),
                ("The chart is at version 2.4.0.", "version: 2.4.0\n", "version: 2.4.0"),
                ("The job runs at 03:00 UTC.", "schedule: 0 3 * * *  # 03:00 UTC\n", "# 03:00 UTC"),
                ("The node node-07 has 2 GPUs.", "nvidia.com/gpu: 2\n", "nvidia.com/gpu: 2"),
                ("The pod cache-2 restarted 3 times.", "cache-2   1/1   Running   3   2d\n", "cache-2   1/1   Running   3   2d"),
                ("The window is 10:00-12:00 UTC.", "window: 10:00-12:00 UTC\n", "window: 10:00-12:00 UTC")]):
            f = self.lead_file(raw)
            claims = [claim(t["text"], str(f), observed, "lead-output") for t in T.fact_tokens(text)]
            r = self.passed(text, claims, name=f"h{i}.txt")
            self.assertEqual(r.returncode, 0, (text, r.stderr))

    def test_observed_number_has_no_minus_in_the_file(self):
        text = "The temperature is 2 degrees."
        for raw in ("degrees: -2\n", "degrees: −2\n", "degrees: .2\n"):
            f = self.lead_file(raw)
            r = self.passed(text, [claim("2 degrees", str(f), "2", "lead-output")], name="o.txt")
            self.assertEqual(r.returncode, 1, raw)
            self.assertIn("observed is not in", r.stderr)
        f = self.lead_file("degrees: 2\n")
        self.assertEqual(self.passed(text, [claim("2 degrees", str(f), "2", "lead-output")], name="p.txt").returncode, 0)

    def test_lead_output_exponent_and_whole_dates(self):
        cases = [("The temperature is 2 degrees.", "2 degrees", "degrees: 2e3", 1),
                 ("The release is on 2026-01-09.", "2026-01-09", "release_date=2026-09-01", 0),
                 ("The release is on 2026-01-09.", "2026-01-09", "release_date=2026-01-09", 0),
                 ("The release is on January 9.", "January 9", "released: Jan 9, 2026", 0),
                 ("The release is on January 9.", "January 9", "released: 2026-09-01", 0),
                 ("Release March 7, 2027.", "March 7, 2027", "sensor ratio=7.03", 1),
                 ("Release March 7, 2027.", "March 7, 2027", "release on March 7 (2028)", 1),
                 ("Release March 7, 2027.", "March 7, 2027", "raw=MARCH 7, 2027", 0),
                 ("The job runs at 03:00 UTC.", "03:00 UTC", "next run: 2026-01-10T03:00:00Z", 0),
                 ("The job runs at 03:00 UTC.", "03:00 UTC", "next run: 2026-01-10T13:00:00Z", 1),
                 ("The job runs at 03:00 UTC.", "03:00 UTC", "next run: 2026-01-10T03:30:00Z", 1),
                 ("The backup runs every Tuesday.", "Tuesday", "weekly on Tuesday", 0),
                 ("The backup runs every Tuesday.", "Tuesday", "weekly on Monday", 1),
                 ("Run at 09:30:45.", "09:30:45", "started 09:30:12", 1),
                 ("Run at 09:30:45.", "09:30:45", "started 09:30:45", 0),
                 ("Run at 21:30.", "21:30", "start 09:30 PST", 1),
                 ("Run at 09:30.", "09:30", "start 09:30 PST", 0),
                 ("Run at 9 PM.", "9 PM", "start 21:00", 1),
                 ("Run at 01:30.", "01:30", "started 13:30 AM", 1),
                 ("Run at 1:30 PM today.", "1:30 PM", "started 13:30", 1),
                 ("Run at 09:00.", "09:00", "started 9:00PMUTC", 1),
                 ("Run at 09:00.", "09:00", "Raw UTC offset is -09:00", 1),
                 ("Run at 09:00.", "09:00", "started 09:00 UTC", 0),
                 ("Run at 12:30.", "12:30", "started 00:30 PM", 1),
                 ("Run at 12:30.", "12:30", "started 0:30 PM", 1),
                 ("Run at 12:30.", "12:30", "started 12:30 PM", 0)]
        for i, (text, token, observed, rc) in enumerate(cases):
            f = self.lead_file(observed + "\n")
            r = self.passed(text, [claim(token, str(f), observed, "lead-output")], name=f"e{i}.txt")
            self.assertEqual(r.returncode, rc, (token, observed, r.stderr))

    def test_lead_output_minus_sign_refuses(self):
        text = "The temperature is 2 degrees."
        for raw in ("degrees: -2\n", "degrees: −2\n", "degrees:-02\n"):
            f = self.lead_file(raw)
            r = self.passed(text, [claim("2 degrees", str(f), raw.strip(), "lead-output")], name="m.txt")
            self.assertEqual(r.returncode, 1, raw)
            self.assertIn("does not show the value", r.stderr)
        for raw, observed in (("degrees: 2\n", "degrees: 2"), ("window: 2026-01-02T09:00Z\n", "window: 2026-01-02T09:00Z")):
            f = self.lead_file(raw)
            self.assertEqual(self.passed(text if "degrees" in raw else "The window is on January 2.",
                                         [claim("2 degrees" if "degrees" in raw else "January 2", str(f), observed, "lead-output")],
                                         name="n.txt").returncode, 0, raw)

    def test_write_through_a_link_counts(self):
        raw = self.keep / "T-9" / "raw.txt"
        raw.write_text("replicas: 4\n")
        link = self.keep / "T-9" / "capture.txt"
        link.symlink_to(raw)
        self.run_hook("Write", {"file_path": str(link), "content": "replicas: 4\n"})
        r = self.passed("The prod api-server runs 4 replicas.", [claim("4 replicas", str(raw), "replicas: 4", "lead-output")])
        self.assertIn("lead wrote", r.stderr)

    def test_lead_output_is_read_once(self):
        raw = self.lead_file()
        reads = []
        real = T.read_body

        def counting(path, here):
            if path == str(raw):
                reads.append(path)
                if len(reads) > 1:
                    return "replicas: 6\n", None
            return real(path, here)

        claims = [claim("4 replicas", str(raw), "replicas: 4", "lead-output")]
        with mock.patch.object(T, "read_body", counting):
            self.assertEqual(T.fact_problems("The prod api-server runs 4 replicas.", claims), [])
        self.assertEqual(len(reads), 1)
        self.assertEqual(claims[0]["source_hash"], T.fact_hash(raw.read_text()))
        with mock.patch.object(T, "read_body", counting), mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
            import team
            args = team.argparse.Namespace(action="pass", file=str(self.write("t.txt", "The prod api-server runs 4 replicas.")), as_="reviewer#rev1",
                                           claims=self.claims("c.json", [claim("4 replicas", str(raw), "replicas: 4", "lead-output")]),
                                           note=None, reason=None, json=False, call=None, title=None)
            reads.clear()
            con = T.connect()
            with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": SESSION}):
                team.cmd_factcheck(con, args)
            con.close()
        self.assertEqual(len(reads), 1)
        stored = json.loads(self.sql("SELECT claims FROM factchecks ORDER BY id DESC LIMIT 1")[0]["claims"])
        self.assertEqual(stored[0]["source_hash"], T.fact_hash(raw.read_text()))

    def test_slack_source(self):
        text = "Robin agreed to the window on 2027-03-05."
        link = "https://example.slack.com/archives/D01ABCDEF23/p1700000000000000"
        r = self.passed(text, [claim("2027-03-05", link, "ok, 5th works", "slack")])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIsNone(self.draft(text))
        env = dict(os.environ, TEAM_DB=str(self.dir / "team.db"))
        out = json.loads(subprocess.run([sys.executable, str(ROOT / "team.py"), "stats", "--days", "1"], capture_output=True, text=True, env=env).stdout)
        self.assertEqual(out["factcheck_pass_sources"], {"primary": 0, "lead-output": 0, "slack": 1})
        r = self.passed(text, [claim("2027-03-05", "Slack DM", "ok", "slack")], name="u.txt")
        self.assertIn("Slack permalink", r.stderr)
        r = self.passed(text, [claim("2027-03-05", "our ticket", "x", "derived")], name="v.txt")
        self.assertIn("only primary sources count", r.stderr)


LIVE_GATE_TEXTS = [
    ("mcp__claude_ai_Atlassian_Rovo__editJiraIssue",
     {"issueIdOrKey": "PROJ-7", "fields": {"description": "Runs 4 replicas. >", "summary": "Status <draft"}},
     "Runs 4 replicas. >\nStatus <draft"),
    ("mcp__claude_ai_Atlassian_Rovo__editJiraIssue",
     {"issueIdOrKey": "PROJ-7", "fields": {"description": "Runs 4 replicas.", "labels": ["v1.2.3"], "summary": "Status"}, "update": {"comment": [{"add": {"body": "Deployed v2.8.0"}}]}},
     "Runs 4 replicas.\nStatus\nDeployed v2.8.0"),
    ("mcp__claude_ai_Atlassian_Rovo__editJiraIssue",
     {"issueIdOrKey": "PROJ-7", "fields": {"customfield_1": "keep 30 days", "summary": "Window on 2026-01-21"}},
     "keep 30 days\nWindow on 2026-01-21"),
    ("mcp__claude_ai_Atlassian_Rovo__createJiraIssue",
     {"projectKey": "PROJ", "summary": "Status", "description": "Runs 4 replicas.", "additional_fields": {"customfield_2": "3 pods", "priority": {"name": "P1"}}},
     "Status\nRuns 4 replicas.\n3 pods"),
    ("mcp__claude_ai_Atlassian_Rovo__createJiraIssue",
     {"projectKey": "PROJ", "summary": "Pruned 7.5 GiB", "description": {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [{"type": "text", "text": "On 2026-01-14 at 05:00 UTC"}]}]}},
     "Pruned 7.5 GiB\nOn 2026-01-14 at 05:00 UTC"),
    ("mcp__claude_ai_Atlassian_Rovo__createJiraIssue",
     {"projectKey": "PROJ", "description": "Body first 7 snapshots", "summary": "Title second", "additional_fields": {"customfield_9": "v3.4.1", "customfield_1": "40%"}},
     "Title second\nBody first 7 snapshots\nv3.4.1\n40%"),
]


class GateTextLiveTest(unittest.TestCase):
    def test_jira_gate_text_equals_the_live_code(self):
        for tool, ti, want in LIVE_GATE_TEXTS:
            self.assertEqual("\n".join(t for _, t in T.mcp_outward(tool, ti)[0][1]), want, ti)


class TokenTest(unittest.TestCase):
    def kinds(self, text):
        return [(t["kind"], t["text"]) for t in T.fact_tokens(text)]

    def test_tokens(self):
        got = self.kinds("Pruned 12.5 GiB (7 snapshots, 40%) in 30 days; 7 найновіших; PROJ-75, #57, v2.8.0, 3.4.1, до 14.03, 14.03.2027, "
                         "14 березня, 2027-03-07 03:00 UTC, у неділю, cron `0 0 3 * * 0`, https://github.com/example-org/x/pull/46, "
                         "UTF-8, T-44, node-03, debian-12.5")
        for want in [("number", "12.5 GiB"), ("number", "7 snapshots"), ("number", "40%"), ("number", "30 days"), ("number", "7 найновіших"),
                     ("jira", "PROJ-75"), ("pr", "#57"), ("version", "v2.8.0"), ("version", "3.4.1"), ("date", "14.03"),
                     ("date", "14.03.2027"), ("date", "14 березня"), ("date", "2027-03-07"), ("time", "03:00 UTC"), ("weekday", "неділю"),
                     ("cron", "0 0 3 * * 0"), ("pr", "https://github.com/example-org/x/pull/46")]:
            self.assertIn(want, got)
        self.assertFalse([t for t in got if t[1] in ("UTF-8", "T-44", "03", "12.5", "8", "44")])
        self.assertEqual(self.kinds("ок, дякую"), [])

    def live_kinds(self, text):
        with mock.patch.object(T, "MARKUP_SYNTAX", re.compile(r"[\s\S]*")):
            return self.kinds(text)

    def test_markup_is_only_real_markup(self):
        self.assertIn(("date", "2026-01-20"), self.kinds("Deploy <soon\nThe window is 2026-01-20 10:00 UTC.\n>"))
        self.assertIn(("time", "10:00 UTC"), self.kinds("Deploy <soon\nThe window is 2026-01-20 10:00 UTC.\n>"))
        self.assertIn(("number", "2 replicas"), self.kinds("Status <draft\nRuns 2 replicas. >"))
        self.assertIn(("version", "2.4.1"), self.kinds("See <https://example.slack.com/archives/C1/p1700000000000000|release 2.4.1 notes>."))
        self.assertIn(("pr", "https://github.com/o/r/pull/46"), self.kinds("Merged <https://github.com/o/r/pull/46|the fix>."))
        self.assertIn(("date", "2027-03-05"), self.kinds("<@U0123|Robin> agreed to 2027-03-05."))
        self.assertIn(("time", "10:00 UTC"), self.kinds("<!here> deploy at 10:00 UTC."))
        self.assertIn(("number", "7.5 GiB"), self.kinds("<b>Pruned 7.5 GiB</b>"))
        self.assertIn(("number", "2 replicas"), self.kinds("Status <draft Runs 2 replicas. >"))
        self.assertIn(("date", "2026-01-20"), self.kinds("Rollout <today on 2026-01-20 at 10:00 UTC>"))
        self.assertIn(("jira", "OPS-42"), self.kinds('See <a href="/browse/OPS-42">ticket</a>.'))
        self.assertIn(("pr", "https://github.com/acme/demo/pull/42"), self.kinds("Release: <!date^1780000000^{date_short}^https://github.com/acme/demo/pull/42|release day>"))
        self.assertIn(("number", "42 ms"), self.kinds('Plot <img alt="Latency < 42 ms">'))
        self.assertEqual(self.kinds('<span title="x">Hi</span> <img src="a.png" alt="b"/> <details><summary>More</summary></details>'), [])
        self.assertEqual(self.kinds("<@U0123> <#C0456> <!channel> <br/> <a href=\"x\">link</a>"), [])
        self.assertEqual(self.kinds('Use <input type="number" max="42">'), [])
        self.assertEqual(self.kinds('Use <custom-meter max="42">'), [])
        self.assertEqual(self.kinds("Due <!date^1392734382^{date}|Feb 18, 2027>."), self.live_kinds("Due <!date^1392734382^{date}|Feb 18, 2027>."))
        big = "Latency 42 ms. <span title=\"https://example.test/" + "a" * 51000 + "\">link</span>"
        self.assertEqual(self.kinds(big), self.live_kinds(big))
        self.assertIn(("number", "42 ms"), self.kinds(big))
        huge = "Latency 42 ms <soon 3 pods> " + "b " * T.FACT_MAX
        self.assertIsNone(T.fact_tokens(huge))

    def test_attribute_names_may_start_with_a_sign(self):
        for text in ['Use <template #default="{ count = 42 }">', 'Use <button @click="add(42)">', 'Use <comp :size="42">', 'Use <input [max]="42">',
                     'Use <button (click)="add(42)">', 'Use <div *ngIf="count == 42">', 'Use <input [(ngModel)]="v" max="42">', 'Use <input #box>']:
            self.assertEqual(self.kinds(text), [], text)
            self.assertEqual(self.kinds(text), self.live_kinds(text), text)

    def test_hash_or_bracket_attribute_needs_a_letter(self):
        self.assertIn(("pr", "#321"), self.kinds("Fixed <in PR #321>"))
        self.assertIn(("pr", "#42"), self.kinds("See <see #42 and #43>"))
        self.assertIn(("pr", "#43"), self.kinds("See <see #42 and #43>"))
        self.assertIn(("number", "42"), self.kinds("Count <note (42)>"))
        self.assertIn(("number", "42"), self.kinds("Count <note [42]>"))

    def test_each_span_is_scanned_alone(self):
        kinds = self.kinds("Count <note: 42> ship <today: 7 days>.")
        self.assertIn(("number", "42"), kinds)
        self.assertIn(("number", "7 days"), kinds)
        self.assertFalse([t for t in kinds if ">" in t[1] or "<" in t[1]], kinds)

    def test_span_ends_at_the_first_bracket_outside_quotes(self):
        self.assertEqual(self.kinds('Use <meter title="42 > baseline">'), [])
        self.assertEqual(self.kinds('Use <meter title="42 > baseline">'), self.live_kinds('Use <meter title="42 > baseline">'))
        self.assertIn(("number", "3 pods"), self.kinds("Run <don't 3 pods> now"))

    def test_new_scanner_adds_only_the_text_of_spans_that_are_not_markup(self):
        rnd = random.Random(20260115)
        facts = ["3 pods", "2026-01-20", "10:00 UTC", "v2.6.0", "PROJ-41", "https://github.com/o/r/pull/42", "42 ms", "Tuesday", "#57",
                 "9 PM", "20.01", "0 3 * * 1", "/browse/OPS-42"]
        names = ["a", "b", "span", "img", "input", "custom-meter", "x", "soon", "draft", "today", "details", "p", "br"]
        attrs = ["", " href=\"{f}\"", " title='{f}'", " max=42", " alt=\"{f}\"", " data-x={w}", " controls", " class=\"a b\"", " {f}", " {w} {f}",
                 " = {f}", " 3 {w}", " src=\"https://example.test/{w}\""]
        shapes = ["<{n}{a}>", "</{n}>", "<{n}{a}/>", "<{n}{a}>{f}</{n}>", "<@U1|{f}>", "<#C1|{f}>", "<!here> {f}", "<!date^1^{{date}}^https://x.test|{f}>",
                  "<!-- {f} -->", "<https://x.test/{w}|{f}>", "<mailto:a@b.test|{f}>", "<{n}\n{f}\n>", "a < b {f} > c", "<{f}>", "<{n} {f}"]
        checked = differ = 0
        for _ in range(4000):
            f, w = rnd.choice(facts), rnd.choice(["x1", "on", "42", "go-1", "v2"])
            n = rnd.choice(names)
            a = "".join(rnd.choice(attrs) for _ in range(rnd.randint(0, 2))).format(f=f, w=w)
            text = " ".join(rnd.choice(shapes).format(n=n, a=a, f=f, w=w) for _ in range(rnd.randint(1, 3)))
            text = rnd.choice(["", "Run {f}. ", "- "]).format(f=rnd.choice(facts)) + text
            live, new = Counter(self.live_kinds(text)), Counter(self.kinds(text))
            self.assertFalse(live - new, (text, sorted(live - new)))
            s = T.fact_prep(text)
            plain = all(T.MARKUP_SYNTAX.fullmatch(s, m.start(), T.markup_end(s, m.start(), m.end())) for m in re.finditer(T.MARKUP, s))
            if plain:
                self.assertEqual(live, new, text)
            checked += 1
            differ += live != new
        self.assertGreater(differ, 100)
        self.assertEqual(checked, 4000)

    def test_noise(self):
        self.assertEqual(self.kinds("See #57 https://github.com/o/r/pull/57 got 200 with retries"),
                         [("pr", "https://github.com/o/r/pull/57"), ("number", "200")])
        self.assertEqual(self.kinds("Python 3.11 and 31.04"), [("date", "3.11"), ("date", "31.04")])
        self.assertEqual(T.fact_calendar("до 31.04", REF), [])

    def test_calendar_false_refusals(self):
        for text in ["We check the logs daily. The new pruning runs every Sunday at 03:00 UTC, first run Sunday, March 7.",
                     "Standups are on Mondays. The pruning runs every Sunday at 03:00 UTC; first run Sunday, March 7.",
                     "The first run will be on Sunday, March 14.", "Upgraded the worker image to Python 3.13, Sunday rollout.",
                     "We deploy on March 10. Pruning every Sunday at 03:00 UTC, first run Sunday, March 14.",
                     "cron `30 0 3 * * 0`, first run Sunday, March 7"]:
            self.assertEqual(T.fact_calendar(text, REF), [], text)

    def test_calendar_catches(self):
        text = "Runs every Sunday at 03:00 UTC; first run Sunday, March 14; audit on March 14."
        self.assertIn("fires first on 2027-03-07 03:00:00 UTC", " ".join(T.fact_calendar(text, REF)))
        self.assertIn("fires first", " ".join(T.fact_calendar("Схема `0 0 3 * * 0`, перший запуск 14 березня (неділя).", REF)))
        self.assertEqual(T.first_fire(T.cron_parse("30 0 3 * * 0".split()), datetime(2027, 3, 7, 3, 0, 10)), datetime(2027, 3, 7, 3, 0, 30))
        self.assertEqual(T.first_fire(T.cron_parse("0 3 * * 0".split()), datetime(2027, 3, 7, 3, 0, 10)), datetime(2027, 3, 14, 3, 0))

    def test_linear_time(self):
        for text in ["-" * 64000 + "!", ".".join(["a"] * 20000) + "/" + "b" * 20000, ".".join(str(i % 10) for i in range(20000)),
                     "org/repo-name.x#" * 5000, "Sunday, March 14 Tuesday 2027-03-07 " * 1000,
                     "Перший запуск у неділю 14 березня о 03:00 UTC, щонеділі чистимо 7 знімків. " * 600]:
            t = time.perf_counter()
            T.fact_tokens(text)
            T.fact_calendar(text, REF)
            self.assertLess(time.perf_counter() - t, 1.0, text[:30])


if __name__ == "__main__":
    unittest.main()
