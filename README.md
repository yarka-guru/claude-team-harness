# Claude team harness

A local harness that runs a Claude Code session as a team lead with specialist subagents, and
shows what the team does on a dashboard in your browser.

![The dashboard with demo data: what needs you, who works on what, the board and the team chat](docs/screenshots/dashboard.png)

## What you get

- A "Needs you" zone: when the lead ends a reply with a "What I need from you" block, or a card
  waits for your answer, the item stays at the top of the dashboard until you reply in that
  session, the lead's next reply ends it, or the card moves on. A block that holds only asks for
  later ("Later: ...", "Later from you: ...") makes no item. When you tell the lead a step is done
  ("done", "approved", "sent"), the hook gives the lead the open items to close first;
  `team.py needs` prints the same list.

  ![Needs you](docs/screenshots/needs-you.png)
- Who works on what: each running agent with its latest status line and how long it has run.
  When the rows do not fit, a mark at the top says how many more are below.

  ![Who's doing what](docs/screenshots/who.png)
- A task board: cards `T-n` with status, owner role and model/effort. An Agent call whose
  description starts with `T-12: ...` attaches to that card. A worker's finished card goes to
  review, and the lead moves it to done after the check. A reviewer, researcher or Codex run that
  opened its own card closes it when it stops. A card with a security scope file carries a red
  `security` mark.

  ![Board](docs/screenshots/board.png)
- Team chat: agents post asks, answers, decisions, blockers, handoffs and reports with `team.py`,
  and a message to an agent reaches it on its next tool call. Reviewer and Codex verdicts show as
  PASS or FAIL; a FAIL on any verdict line wins, and `NOT RUN` leaves the run without a verdict.

  ![Chat](docs/screenshots/chat.png)
- File claims: an edit claims the file for that agent. The hook denies an edit of the same file
  by a different worker agent; the lead gets only a warning, and an edit of a file the lead
  touched gives only a note. `git checkout`, `stash`, `reset --hard` and similar commands are
  denied in a worktree where someone else has edits.
- A fact-check gate for outward text: Slack, Jira, Confluence and `gh` writes that hold dates,
  numbers, versions or ticket refs are blocked until a reviewer or Codex agent that did not write
  the text records a PASS with a primary source for each fact.
- A scope gate for security work: a brief with a `Security scope:` line goes through only when its
  card has an approved scope file, and only the lead writes that file. See
  [Security scope gate](#security-scope-gate).
- Rituals: skills for a daily, weekly planning, a retro and an evening reflection, optionally run
  by launchd. The lessons they write are injected into every later run of that role.

The dashboard also works at phone width:

<img src="docs/screenshots/phone.png" alt="The dashboard at phone width" width="300">

The same board in the terminal (`python3 .claude/team/team.py board`):

```
== Backlog (2)
  T-7    Alert on search error rate  [-] #recipe-search  2h59m
  T-11   Saved searches  [-] #recipe-search  2h59m
== To do (1)
  T-10   Search page: e2e + screenshots at 3 viewports  [-] #recipe-search  2h59m
== In progress (2)
  T-4    Fix flaky test_checkout_totals in CI  [sre-ci opus/high] #flaky-ci  83m — per-worker test databases approved
  T-9    Search page: results with filters  [eng-search opus/high] #recipe-search  1h51m
== In review (1)
  T-5    Search index settings in the deploy chart  [delivery-index sonnet/high] #recipe-search  67m
== Blocked (1)
  T-6    Dashboard panel: search latency  [-] #recipe-search  58m — needs search metrics from T-8 on staging
== Waiting for you (2)
  T-13   Prod migration for the search index  [lead] #recipe-search  58m — Run the prod migration: `! make -C ~/work/recipe-api migrate-prod`
  T-14   Triage image-upload issues  [triage-uploads sonnet/medium] #uploads  4m — Product: raise the upload limit to 20 MB, or keep 8 MB and shrink photos in the…
== Done (2)
  T-3    Research search: Postgres full-text vs a search service  [researcher-search sonnet/medium] #recipe-search  2h31m — Postgres full-text, GIN
  T-8    Search API: query parser + types  [eng-search opus/high] #recipe-search  1h51m — review PASS
```

All pictures use the invented demo data of `.claude/team/dashboard/seed_demo.py`.

## How it works

```
Claude Code hooks ──> .claude/team/hook.py ──> state/team.db (SQLite)
                                                   │
          team.py (CLI: board, chat, factcheck) ───┤
                                                   └──> dashboard/server.py ──> http://127.0.0.1:7777
```

Hooks write every spawn, tool call, message, file edit and finish into a SQLite event log. The
board, the chat, the file claims and the fact-check gate all read and write that log, and the
dashboard reads it. Each subagent gets the team protocol, a snapshot of the team and its role's
lessons when it starts. The log and the dashboard stay on your machine; the dashboard listens on
127.0.0.1 only. Details are in [How it works in detail](#how-it-works-in-detail).

## Quick start

1. Clone this repository.
2. Give your coding agent the prompt in [Install with an agent](#install-with-an-agent), or follow
   the manual [Install](#install) steps.
3. Start `claude` in the workspace. The session brief prints the dashboard URL.
4. Give the lead a task. Open the URL to watch the team work on it.

## Install with an agent

Start your coding agent (Claude Code or a similar CLI agent) in the workspace you want to equip and give it this prompt. Replace the path with the absolute path of where you cloned this repository (a `git clone`, not a zip).

```
Install the Claude team harness, cloned at <absolute path to this clone>, into the workspace in the current directory. Follow the "Install with an agent" section of its README.md: run every step and its check, and show me the output. Stop and ask before overwriting or modifying any existing file, and before running any launchd or sudo script. Do not touch ~/.claude. At the end, list what you changed and what is left for me.
```

Run from the workspace root. Shell state may not carry over between commands, so each command sets what it needs. `grep -c` exits 1 when it prints `0`; that is not a failure when `0` is the expected answer.

1. Prerequisites: `python3 --version` prints 3.9 or newer, `claude --version` prints a version, `git` and `lsof` exist. Port: if `.claude/settings.json` already sets `TEAM_PORT`, use that value. Otherwise `lsof -nP -iTCP:7777 -sTCP:LISTEN` prints nothing; if it prints a line, pick a free port and put `TEAM_PORT=<port>` directly in front of each `python3` below. If `.claude/team/state/team.db` already exists, skip step 4, the `task add` part of step 5 and step 6: they write test rows into the real event log.
2. Snapshot, the only way back, into the sibling directory `../<workspace name>.claude-team-before` (`-before` below). If it exists, stop and ask the human whether it is the snapshot of an earlier run of this install; if so, keep it and go to step 3, otherwise stop: the human decides what happens to it. If it does not exist (in a subdirectory of a repository it sits inside that work tree; `-after` below is `../<workspace name>.claude-team-after`): `s="../$(basename "$(pwd -P)").claude-team-before"; mkdir "$s" && { ok=1; for f in .claude CLAUDE.md .gitignore; do if [ -e "$f" ] || [ -L "$f" ]; then cp -Rp "$f" "$s"/ || ok=0; fi; done; if [ $ok = 1 ] && touch "$s/.complete"; then ls -A "$s"; else echo "snapshot incomplete"; false; fi; }`. The list shows what exists now, plus `.complete`; what is missing from it did not exist. On `snapshot incomplete` (a copy failed, for example a file you cannot read) tell the human: the directory is theirs to delete before a new try, and nothing may be installed.
3. Install. It refuses, before writing anything, if the workspace is `~` or `~/.claude`, if there is no complete snapshot, if a path it writes or a parent of it is a symlink, if a `<file>.part` is in the way, if `settings.json` is not a JSON object of the expected shape, if `TEAM_PORT` differs from the one in `settings.json`, or if the path is not the root of a git clone of this repository. Otherwise it copies the clone's tracked `.claude` files without overwriting yours, adds the hooks and the agent-teams `env` key to `settings.json` (plus `TEAM_PORT` if you set it), appends `CLAUDE.example.md` to `CLAUDE.md` and, inside a git work tree, whichever of four lines are missing to `.gitignore`. Every write goes through a `.part` file. A re-run adds only what is missing.
```
H='<absolute path to the clone>' python3 - <<'EOF'
import json,os,sys,subprocess,shutil
H=os.environ['H']; GI='.claude/team/state/\n.claude/team/rituals/\n.claude/team/keep/\n.claude/backup/\n'; real=os.path.realpath; p='.claude/settings.json'
def die(m): sys.exit('refusing: '+m)
def rd(p): return open(p,newline='',encoding='utf-8').read() if os.path.exists(p) else None
def put(p,t,m='w'):
    t=(rd(p) or '')+t if m=='a' else t; open(p+'.part','w',newline='',encoding='utf-8').write(t)
    if os.path.exists(p): shutil.copymode(p,p+'.part')
    os.replace(p+'.part',p)
def lk(p): return any(os.path.islink('/'.join(p.split('/')[:i])) for i in range(1,len(p.split('/'))+1))
def git(*a): return subprocess.run(['git']+list(a),capture_output=True,text=True).stdout
cwd=real('.'); cfgs=[real(os.path.expanduser(c)) for c in ('~/.claude',os.environ.get('CLAUDE_CONFIG_DIR') or '~/.claude')]
if cwd==real(os.path.expanduser('~')) or real('.claude') in cfgs or any(cwd==c or cwd.startswith(c+os.sep) for c in cfgs): die('the workspace is the home directory or the user-global config')
T=git('-C',H,'ls-files','-z','.claude').split('\0')[:-1]
if not os.path.isabs(H) or real(git('-C',H,'rev-parse','--show-toplevel').strip() or '/none')!=real(H) or '.claude/team/hook.py' not in T: die('H must be the absolute path of a git clone of the harness')
s=os.path.join(os.path.dirname(cwd),os.path.basename(cwd)+'.claude-team-before')
if not os.path.isfile(s+'/.complete'): die('no complete snapshot at '+s+'; make it in step 2')
bad=[f for f in ['CLAUDE.md','.gitignore',p]+T if lk(f) or os.path.lexists(f+'.part')]
if bad: die('symlinks or leftover .part files (roll back and start again): '+', '.join(bad))
try:
    cur=json.loads(rd(p) or '{}'); ex=json.loads(rd(H+'/.claude/settings.example.json')); md=rd(H+'/CLAUDE.example.md'); old_md=rd('CLAUDE.md') or ''; old_gi=rd('.gitignore') or ''
    new={f:rd(H+'/'+f) for f in T if not os.path.exists(f)}; [rd(f) for f in T]
    if None in new.values(): die('the clone is missing tracked files, run git status there')
    for f in T:
        d=os.path.dirname(f)
        while d:
            if os.path.exists(d) and not os.path.isdir(d): die(d+' is a file')
            d=os.path.dirname(d)
except (ValueError,TypeError,OSError) as e: die('cannot read '+str(e)[:200])
ok=lambda c: isinstance(c,dict) and isinstance(c.get('env',{}),dict) and isinstance(c.get('hooks',{}),dict) and all(isinstance(v,list) and all(isinstance(y,dict) and isinstance(y.get('hooks',[]),list) and all(isinstance(h,dict) for h in y.get('hooks',[])) for y in v) for v in c.get('hooks',{}).values())
if not ok(cur) or not md: die(p+' must be a JSON object with "env" an object and "hooks" an object of lists of entries')
port=os.environ.get('TEAM_PORT'); env=cur.get('env',{})
if port and str(env.get('TEAM_PORT',port))!=port: die('settings.json sets TEAM_PORT='+str(env['TEAM_PORT'])+'; use that port or ask the human')
before=json.dumps(cur); want=dict(ex['env'],**({'TEAM_PORT':port} if port else {})); env=cur.setdefault('env',{}); added=[k for k in want if k not in env]
for k in added: env[k]=want[k]
for e,es in ex['hooks'].items():
    a=cur.setdefault('hooks',{}).setdefault(e,[])
    for x in es:
        if not any(y.get('matcher')==x.get('matcher') and all(h['command'] in [z.get('command') for z in y.get('hooks',[])] for h in x['hooks']) for y in a): a.append(x)
try: out=json.dumps(cur,indent=2,ensure_ascii=False)+'\n'; out.encode('utf-8')
except ValueError as e: die('settings.json has text that cannot be written as UTF-8')
for f in T:
    if f in new:
        os.makedirs(os.path.dirname(f),exist_ok=True); shutil.copy(H+'/'+f,f+'.part'); os.replace(f+'.part',f)
    elif rd(f)!=rd(H+'/'+f): print('kept yours, merge by hand:',f)
if json.dumps(cur)!=before: put(p,out)
if md in old_md: pass
elif '# Team lead mode' in old_md.splitlines(): print('kept yours, merge by hand: CLAUDE.md')
else: put('CLAUDE.md',('\n' if old_md else '')+md,'a')
if git('rev-parse','--is-inside-work-tree').strip()=='true':
    m=''.join(l+'\n' for l in GI.split() if l not in [x.strip() for x in old_gi.splitlines()])
    if m: put('.gitignore',('\n' if old_gi else '')+m,'a')
print('env keys added:',added)
EOF
```
   Checks: no `kept yours` line (each one is a file of yours that differs from the clone's, or a `CLAUDE.md` that has the heading but not the block; nothing was overwritten); `grep -c team/hook.py .claude/settings.json` prints `8` (more if you already had hooks that call it); `grep -c '^# Team lead mode' CLAUDE.md` prints `1`; in a git work tree `git check-ignore .claude/team/state/team.db .claude/team/rituals/x .claude/team/keep/x .claude/backup/x` prints all four paths. If `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS` is not in `env keys added`, your settings already set it: tell the human to check it is `1`. An existing `settings.json` is rewritten with 2-space indentation, content kept.
4. Hook smoke test: `echo '{"session_id":"t","hook_event_name":"SessionStart","source":"startup"}' | CLAUDE_PROJECT_DIR="$PWD" python3 .claude/team/hook.py`. Check: the JSON contains `Team harness on.` It creates `.claude/team/state/team.db` and starts the dashboard.
5. Log, board, dashboard: `python3 .claude/team/team.py feed --all` prints a line ending `lead session: startup`. `python3 .claude/team/team.py task add "smoke test" --owner lead` prints the new id (`T-<n>`); `python3 .claude/team/team.py board` shows it under `To do`; `python3 .claude/team/team.py task drop T-<n>` prints `ok`. `python3 .claude/team/team.py dashboard start` prints `running http://` (or `started http://`); `failed: ... held by another program` means the port is taken, so go back to step 1.
6. Gate: `n=$(mktemp) && echo 'Fixed in v1.2.3' > "$n" && printf '{"session_id":"t","hook_event_name":"PreToolUse","tool_name":"Bash","tool_input":{"command":"gh pr comment 5 --body-file %s"}}' "$n" | CLAUDE_PROJECT_DIR="$PWD" python3 .claude/team/hook.py; rm "$n"` prints a `permissionDecision` of `deny` that names the version.

Steps that stay with the human:

- The human starts a new `claude` in the workspace and approves any trust prompt, so the SessionStart hook runs for real. Then `team.py feed --all` has a new `lead session: startup` line after the smoke test's.
- Rituals: `.claude/team/schedule/install.sh` (macOS) registers four launchd jobs that run `claude -p` unattended with `--permission-mode auto`. Caps per run: daily $3, planning $5, retro $6, reflect $6. Daily and reflect run on 5 weekdays, planning and retro once a week, so the worst case is 5x3 + 5 + 6 + 5x6 = $56 a week. The labels `com.claude-team.*` are per user, not per workspace: installing from a second workspace replaces the first one's jobs, and `uninstall.sh` removes them. Check: `launchctl list | grep com.claude-team` lists four labels. `claude --help` must show `--effort`, `--permission-mode` and `--max-budget-usd`.
- Local domain: `sudo .claude/team/schedule/install-domain.sh` edits `/etc/hosts`, `pf` and a LaunchDaemon. See "Local domain". Accounts: the Codex CLI, `gh` and the Slack and Jira connectors are the human's; replace the example MCP tool ids in `researcher.md`.

Roll back, only on the human's yes. It restores the snapshot of `.claude`, `CLAUDE.md` and `.gitignore`, so it discards every change made to those three since step 2, harness or not. If the install stopped midway or refused because of a leftover `.part` file, roll back and start again from step 1; a finished rollback leaves `-before` and `-after`, so ask the human to delete or move both before the new snapshot. In order:

1. If the human installed the schedule or the local domain, ask them to run `.claude/team/schedule/uninstall.sh` and `sudo .claude/team/schedule/uninstall-domain.sh` first; do not run them yourself.
2. Show the human what would be discarded: `s="../$(basename "$(pwd -P)").claude-team-before"; nd=; diff --no-dereference /dev/null /dev/null 2>/dev/null && nd=--no-dereference; for f in .claude CLAUDE.md .gitignore CLAUDE.md.part .gitignore.part; do if [ -e "$s/$f" ] || [ -e "$f" ]; then diff -rqN $nd "$s/$f" "$f"; fi; done` lists every file that differs, and `diff -rN $nd` instead of `diff -rqN $nd` shows the contents. `$nd` is `--no-dereference` when this `diff` supports it; without it a dangling symlink inside `.claude` makes the compare print an error that is not a difference. Tell the human to copy out anything they want to keep, then ask for a yes. No snapshot directory means no rollback: say so and stop.
3. On the yes, run this. It stops the workspace's dashboard, copies the snapshot aside, moves the current files into `-after` and swaps the copies in, deleting nothing. If it was interrupted (the shell died, no `refusing` line), run it again: it resumes. If it prints any `refusing` line (`-after` exists or is a symlink, a name is back in the workspace, copy failed, no complete snapshot, the dashboard still runs), do not run it again and never delete `-after`: stop and ask the human. A `restoring` or `restoring.<pid>` directory in `-after` is left by an interrupted run (a kill at the very end can leave it empty); ignore it.
```
bash <<'EOF'
s="../$(basename "$(pwd -P)").claude-team-before"; m="../$(basename "$(pwd -P)").claude-team-after"; t="$m/restoring"
n=".claude CLAUDE.md .gitignore CLAUDE.md.part .gitignore.part"
[ -f "$s/.complete" ] || { echo "refusing: no complete snapshot"; exit 1; }
if [ -L "$m" ] || { [ -e "$m" ] && [ ! -e "$m/.restoring" ] && [ -n "$(ls -A "$m")" ]; }; then echo "refusing: $m exists or is a symlink, never delete it, ask the human"; exit 1; fi
if [ -f .claude/team/team.py ]; then python3 .claude/team/team.py dashboard stop; fi
p=$(cat .claude/team/state/dashboard.pid 2>/dev/null); if [ -n "$p" ] && kill -0 "$p" 2>/dev/null && ps -p "$p" -o command= 2>/dev/null | grep -qF "$(pwd -P)/.claude/team/dashboard/server.py"; then echo "refusing: the dashboard (pid $p) still runs; stop it by hand and run this again"; exit 1; fi
mkdir -p "$m" && touch "$m/.restoring" || exit 1
if [ ! -e "$t" ]; then
  mkdir "$t.$$" || exit 1
  for f in $n; do
    if [ -e "$s/$f" ] || [ -L "$s/$f" ]; then cp -Rp "$s/$f" "$t.$$"/ || { echo "refusing: copy failed"; exit 1; }; fi
  done
  mv "$t.$$" "$t" || exit 1
fi
for f in $n; do
  if [ -e "$t/$f" ] || [ -L "$t/$f" ] || { [ ! -e "$s/$f" ] && [ ! -L "$s/$f" ]; }; then
    if [ -e "$f" ] || [ -L "$f" ]; then
      if [ -e "$m/$f" ] || [ -L "$m/$f" ]; then echo "refusing: $f is back in the workspace and $m/$f exists, ask the human"; exit 1; fi
      mv "$f" "$m"/ || exit 1
    fi
    if [ -e "$t/$f" ] || [ -L "$t/$f" ]; then mv "$t/$f" . || exit 1; fi
  fi
done
rm "$m/.restoring" && rmdir "$t"
EOF
```
4. Check: the compare command from item 2 prints nothing. Tell the human to restart any `claude` session started in the workspace after the install, and that the `-before` and `-after` directories are theirs to delete (in a subdirectory of a repository they show up there as untracked directories).

## How it works in detail

```
Claude Code hooks ──> .claude/team/hook.py ──> state/team.db (SQLite, WAL)
                                                   │
          team.py (CLI: board, chat, factcheck) ───┤
                                                   └──> dashboard/server.py ──> http://127.0.0.1:7777
                                                                         (or http://mission.control, see below)
launchd ──> schedule/run-ritual.sh ──> claude -p "/daily" | "/planning" | "/retro" | "/reflect"
```

- `hook.py` handles `SessionStart`, `UserPromptSubmit`, `PreToolUse`, `SubagentStart`,
  `SubagentStop`, `Stop`, `SessionEnd` and `Notification`. It logs events, links each subagent to
  its spawn and board card, injects `PROTOCOL.md`, a team snapshot and role lessons into every
  subagent, and delivers team chat addressed to an agent on its next tool call.
- Board: cards `T-n` with status, owner role and model/effort. An Agent call whose description
  starts with `T-12: ...` attaches to that card; an untagged spawn opens its own card. A worker's
  finished card goes to review, and the lead moves it to done after the check. A reviewer,
  researcher or Codex run that opened its own card closes it when it stops.
- File claims: every Edit/Write claims the file for that agent. The hook denies an edit of the
  same file by a different worker agent; the lead gets only a warning, and an edit of a file the
  lead touched gives only a note. `git checkout/switch/stash/reset --hard/rebase/pull/merge/clean/restore`
  is denied, for the lead too, in a worktree where someone else has edits.
- Fact-check gate: Slack, Jira and Confluence write tools (matched by tool name, any MCP server
  prefix) and `gh pr|issue|release` writes and `gh api` writes are denied while their text holds
  dates, weekdays, times, numbers, versions, ticket/PR refs or cron expressions with no PASS for that
  exact text in the last 24 hours. A `reviewer` or `codex` agent that did not write the text
  records the PASS with one primary source per fact (`team.py factcheck pass`). It also checks that
  weekdays match dates and that a "first run" date is the schedule's real first firing.
  The gate hashes title and body together. A PASS on a draft that starts with the title as
  `# <title>`, `**Title:** <title>` or `Title: <title>` also opens the call, and a newer FAIL on any
  form of the same title and body closes it again. For other shapes, `factcheck pass <body file>
  --call <form> [--title "..."]` records the PASS on the exact text the gate will see, with the forms
  `jira-create`, `jira-edit`, `gh-pr-create`, `gh-pr-edit`, `gh-release-create` and `slack-draft`.
  It prints the call it covers. The scanner also reads the text of a `<…>` span that is not
  markup, each span alone: markup is a Slack form (`<@…>`, `<#…>`, `<!…>`, `<https://…|…>`,
  `<mailto:…>`) or a tag name with zero or more attributes. So `Deploy <soon 3 pods>` holds the fact
  `3 pods`, and `<custom-meter max="42">` holds none.
- Fact-check sources: besides `primary`, a claim can have `"source_kind": "lead-output"` (the
  absolute path of a raw command output that the lead saved in the team `keep/` folder) or
  `"source_kind": "slack"` (the permalink of a Slack message). `factcheck pass` refuses a
  `lead-output` file that is outside that folder, is the file under check, holds the text under
  check, or was written with Edit or Write. The `observed` text must be in the file as a whole value
  (spaces and line ends count as one space) and must show the token's number; a number with an
  exponent (`2e3`) does not. For `slack`, only the link form is checked. `team.py stats` counts PASS
  records in `factcheck_pass_sources`: a PASS counts once for each of `lead-output` and `slack`
  that its claims use, and as `primary` only when all its claims are primary.
- Verdicts: when a `reviewer` or `codex` agent stops, the hook reads its verdict from the report.
  It reads every line in the first 600 characters that has the word "verdict" in its first 80
  characters: a fail on any of them makes the run FAIL, otherwise `NOT RUN` or `NOT COMPLETED`
  leaves it without a verdict, otherwise PASS. A report without such a line is read from its first
  line and the PASS/FAIL words in its first 600 characters. The board and the dashboard show the
  stored verdict.
- "Needs you": the `Stop` hook reads the "What I need from you" block of the lead's reply. Asks
  under a "Later" label and "Later from you: ..." lines do not count: a block with only such asks
  makes no item. A "Now", "Today" or "Urgent" label or another short label after them starts a
  part that counts again, and a "Status" or "Notes" heading ends the block. A block with at least
  one current ask becomes an item that holds the full block text, later asks included.
- Open items: the hook also splits the block into asks (an inline ask after the heading, a list
  entry, a numbered line in bold or a paragraph, each with its continuation lines, deeper list
  lines and fenced text) and keeps each ask as an open item until `team.py needs close <id>` or
  `team.py needs close all`. Asks that are only later or negated are not items, with one exception
  (see [Known limits](#known-limits-of-open-items-and-the-fact-scanner)). An item that the
  next block does not repeat stays in the "Needs you" item under "Still open from earlier turns",
  newest first, at most 7 lines and one line with the number of the others. An item that was in more than 10
  blocks, or in 2 or more blocks with its first block more than 24 hours old, becomes one
  waiting_user card, and the lead gets one note about it on the next prompt. An item that was in
  one block only closes with no card after 48 hours. When the user's next prompt says a step is
  done ("done", "approved", "sent", not as a question), the `UserPromptSubmit` hook adds the open
  items and waiting_user cards to the lead's context, with the command that closes each one: at
  most 12 lines, then one line with the number of the others and `team.py needs`.
- Wake-up reminder: the `Stop` hook blocks the end of a lead turn once when the reply waits for
  somebody else and nothing will wake the lead: a "send the draft" item in the "What I need from
  you" block («відправ чернетку» in Ukrainian), or a line outside code blocks that waits for a named
  colleague's answer ("Waiting for Robin's reply", «Чекаю на відповідь Тараса»); the name starts
  with a capital letter. A word from a fixed list (you, I, the lead, nobody, a reviewer, the
  Ukrainian words for engineer and agent, a server, a bot, an API, the model names and Codex, Claude, CI, GitHub, GitLab,
  Jira, Slack, Vault and Dependabot) or a word that starts with an entry of 4 or more letters, a name with
  digits and a negated wait ("no longer waiting") do not count. Other tool names do count. When the hook
  can read the session transcript, a `ScheduleWakeup` or `CronCreate` in the same turn that did not
  fail and was not cancelled, or a recurring `CronCreate` job of the last 7 days that is still
  alive, lets the turn end. With no transcript, any `ScheduleWakeup` or `CronCreate` call of the turn
  and any recurring `CronCreate` job the hook recorded keep the reminder quiet. Ritual runs and
  subagents are not held. The reminder names a draft item as «відправ чернетку» and quotes a wait
  for a colleague as the reply wrote it.
- Security scope gate: see [Security scope gate](#security-scope-gate).
- Dashboard: `dashboard/server.py` listens on 127.0.0.1 only and accepts only its own host names.
  Every `GET` endpoint reads the database without writing to it. The one write endpoint is
  `POST /api/focus` (same-origin, an `X-Team-Action: focus` header, at most one call per second): it
  runs `osascript` to bring the Apple Terminal tab of a lead session to the front, for the "Go" button
  on a "Needs you" item. The `SessionStart` hook starts the server if the port is free and prints its
  URL. There is no authentication: any local process or user on the machine can read the board and
  chat over loopback, so do not run it on a shared machine.
- Rituals: skills `daily`, `planning`, `retro` and `reflect`. `schedule/install.sh` registers
  launchd jobs (macOS) that run them headless with `claude -p`. Notes land in
  `.claude/team/rituals/<kind>/<date>.md`. `run-ritual.sh` runs one ritual at a time with
  `lockf` on `.claude/team/state/ritual.lock`: a ritual that finds the lock taken waits for it up
  to `RITUAL_LOCK_WAIT` seconds (default 5400), then runs only if the day has not changed, its
  note is still missing and the hour is still in its window. When a run on a model other than
  `opus` fails with a "You've hit your ... limit" message and the ritual is still due, the script
  runs it once more with `--model opus`, under the same budget cap per run.
- Knowledge base: `.claude/knowledge/` starts empty. The team adds one entry per solved problem
  while working and in `reflect`/`retro`; `python3 .claude/skills/kb/kb.py` validates the entries and
  regenerates `INDEX.md`, and agents read the index before they start (skill `kb`).
- STE check (optional, off by default): the hook passes each Agent brief, SendMessage text and
  team chat post to an STE linter that you supply, and adds its findings as an `ste:` note to the
  agent's next context. See [STE check](#ste-check-optional).

### Language

Everything is in English by default. The dashboard also has Ukrainian: it follows the browser
language, an EN / УК toggle in the header switches it (the choice is saved), and `?lang=en|uk` in the
URL overrides both. `TEAM_LANG=uk` switches the CLI board headings and the event texts that hooks
write. The hook that turns the lead's "What I need from you" block into a "Needs you" item also
recognises the Ukrainian heading "Що від тебе"; see `CLAUDE.example.md`.

## Layout

```
CLAUDE.example.md            lead instructions to merge into your CLAUDE.md
.claude/settings.example.json  hooks wiring to merge into .claude/settings.json
.claude/team/                hook.py, team.py, teamlib.py, PROTOCOL.md, lessons/, schedule/, dashboard/, security/, tests/
.claude/agents/              role templates: software-engineer, delivery-engineer, platform-sre,
                             product-designer, researcher, reviewer, codex
.claude/skills/              daily, planning, retro, reflect, humanize, kb
.claude/knowledge/           the knowledge base (README.md and a generated INDEX.md)
docs/screenshots/            the pictures in this README, made from the demo data
```

## Requirements

- Claude Code with hooks and subagents; `settings.example.json` turns on agent teams
  (`CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1`).
- Python 3.9 or newer, standard library only (SQLite with JSON functions, as shipped with Python).
- macOS for the launchd rituals, the local domain and the dashboard's "Go" button (Apple Terminal
  via `osascript`); the rest runs anywhere Python does. `lsof` for `team.py dashboard stop`.
- The rituals call the Claude Code CLI as `claude -p "/<skill>" --model <m> --effort <e>
  --permission-mode auto --max-budget-usd <n>`; check that your `claude` version accepts these flags.
- Optional: the Codex CLI for the `codex` agent; Slack, Jira and GitHub (`gh`) connectors for the
  researcher and the fact-check gate to have something to guard. `agents/researcher.md` lists Slack
  and Atlassian MCP tool ids as an example; change them to the connectors you actually have.

## Install

1. Copy `.claude/` into your workspace root (the directory you start `claude` in), so you get
   `<workspace>/.claude/team/`, `.claude/agents/`, `.claude/skills/` and `.claude/knowledge/`.
2. Merge `.claude/settings.example.json` into `<workspace>/.claude/settings.json`. The hook command
   uses `$CLAUDE_PROJECT_DIR`, so no paths need editing.
3. Append `CLAUDE.example.md` to `<workspace>/CLAUDE.md` and adjust the model table and reporting
   language to taste.
4. Add these to your workspace `.gitignore`: `.claude/team/state/`, `.claude/team/rituals/`,
   `.claude/team/keep/` and `.claude/backup/`. The event log stores prompts, agent briefs and
   drafts, and scope files in `keep/` can name hosts and accounts.
5. Start `claude` in the workspace. The session brief prints the dashboard URL and the CLI path.
6. Optional rituals: `.claude/team/schedule/install.sh` (uninstall with `uninstall.sh`).
   `RITUAL_MODEL` sets the model for planning, retro and reflect (default `opus`); `CLAUDE_BIN`
   points at `claude` if it is not on the login shell's `PATH`; `TEAM_LANG` picks the hook language.
   When set at install time, `CLAUDE_BIN`, `RITUAL_MODEL` and `TEAM_LANG` are written into each
   launchd job's `EnvironmentVariables`.

Paths are derived from the files' own location. Environment overrides:

| Variable | Default | Meaning |
|---|---|---|
| `TEAM_DB` | `.claude/team/state/team.db` | event log and board |
| `TEAM_RITUALS` | `.claude/team/rituals` | ritual notes |
| `TEAM_PORT` | `7777` | dashboard port (set it in the settings `env` so hooks see it too) |
| `TEAM_BACKEND_PORT` | `TEAM_PORT` + 1 | `install-domain.sh` only: the port the local-domain redirect points at; the dashboard reads it from the anchor file |
| `TEAM_WORKSPACE` | two levels above `.claude/team` | workspace root, used to find this workspace's transcripts in `~/.claude/projects/<slug>` |
| `CLAUDE_CONFIG_DIR` | `~/.claude` | Claude Code config dir |
| `TEAM_AS` | `lead` | default `--as` for the CLI |
| `TEAM_LANG` | `en` | `uk` for Ukrainian CLI board headings and hook event texts; without it the value comes from `.claude/team/config.json` (`{"lang": "uk"}`), which also reaches the CLI run from a plain terminal |
| `TEAM_CONFIG` | `.claude/team/config.json` | path of that config file |
| `TEAM_STE` | `off` | STE check mode: `off`, `warn` or `deny`; without it the value comes from the key `ste` in `config.json` |
| `TEAM_STE_DIR` | `.claude/team/ste` | directory of your STE linter and its word lists |
| `TEAM_SECURITY` | `deny` | security scope gate mode: `off`, `warn` or `deny`; without it the value comes from the key `security` in `config.json` |
| `TEAM_KEEP` | `.claude/team/keep` | folder of `T-<n>/scope.md` scope files, `lead-output` fact-check sources and scripts kept for later |
| `TEAM_DM_HOLD` | `off` | message hold trial: `on` or `off`; without it the value comes from the key `dm_hold` in `config.json`. See [Message hold trial](#message-hold-trial-off-by-default) |
| `RITUAL_LOCK_WAIT` | `5400` | `run-ritual.sh` only: seconds a ritual waits for another one to finish |

The project slug is the workspace's absolute path with every non-alphanumeric character replaced
by `-`, as Claude Code names its project directories.

## Local domain (optional, macOS)

The dashboard can open at `http://mission.control` instead of `http://127.0.0.1:7777`. Start the
dashboard first (`python3 .claude/team/team.py dashboard start`), then run once, from the workspace
root:

```
sudo .claude/team/schedule/install-domain.sh
curl -sI http://mission.control      # expect HTTP/1.0 200 OK and Server: team-dashboard
```

On the first visit type the address with `http://`. Choosing a name: reserved zones such as `.test`
and `.internal` are the safe choice; `.control` is not reserved, so a real site under that name
would be shadowed on this machine; avoid `.dev`, `.app` and `.page` (browsers force https there) and
`.local` (mDNS on macOS).

What it changes on the machine:

- `lo0`: a loopback alias `127.0.0.77` (`TEAM_ADDR` picks another 127.x address), so port 80 of
  127.0.0.1 stays free for your other local servers. If the alias already exists, the script uses
  it and leaves it in place on uninstall.
- `/etc/hosts`: one line `127.0.0.77 mission.control # claude-team`, written to a temporary file and
  moved into place (a symlinked hosts file is followed to its target). The first run saves a copy of
  the original to `/var/db/claude-team/hosts.bak`.
- `/etc/pf.anchors/claude-team`: a comment naming the owner (`# claude-team port=7777 backend=7778`)
  and `rdr pass on lo0 inet proto tcp from any to 127.0.0.77 port 80 -> 127.0.0.1 port 7778`, loaded
  into the pf sub-anchor `com.apple/claude-team`. The stock `/etc/pf.conf` already evaluates
  `rdr-anchor "com.apple/*"`, so it is not edited.
- `/var/db/claude-team/`: `boot.sh`, its log `boot.log`, the pf enable token (`pf.token`), whether
  the alias is ours, and whether pf was already enabled before the first install. `boot.sh` adds our
  alias, loads the anchor, takes a new enable reference with `pfctl -E`, saves its token and then
  releases the previous one with `pfctl -X <token>`, so re-installs do not pile up references; if
  `pfctl -E` fails it keeps the old token and exits non-zero.
- `/Library/LaunchDaemons/com.claude-team.domain.plist`: runs `boot.sh` at boot and once on install.

The redirect does not point at the dashboard port. Apple's pf also applies an `rdr` rule in reverse
to outgoing packets whose source is the redirect target, so the replies a server sends from that
address and port to a direct client are rewritten to `127.0.0.77:80` and the direct connection
never completes. The target port is therefore reachable only through the redirect, by design. The
server keeps 127.0.0.1:`TEAM_PORT` for direct use and opens a second listener for pf on the backend
port (`TEAM_BACKEND_PORT` given to the installer, default `TEAM_PORT` + 1). It reads the anchor file
every second and opens that listener only when the comment's `port=` is its own `TEAM_PORT`, so a
second workspace's dashboard on another port leaves the domain alone. It closes the listener when
the anchor goes away, and when it cannot bind the port it logs the error once, keeps serving the
main port and retries every 5 seconds. Both listeners accept the domain name in the `Host` header.

Before changing anything the script refuses when another program already listens on the backend
port (the redirect would cut it off from direct connections); pick another with `TEAM_BACKEND_PORT`.
After loading the rule it checks:
- the anchor holds the redirect (`pfctl -a com.apple/claude-team -s nat`) and pf is enabled. Only
  then does it write the hosts line, so a failed upgrade never leaves a new name behind;
- if a server listened on 127.0.0.1:`TEAM_PORT` before the install, direct connections to it still
  work (`ok: 127.0.0.1:7777 still answers direct connections`);
- `http://<name>/` answers with the dashboard's `Server: team-dashboard` header
  (`ok: http://mission.control/ answers with the dashboard`).

If the first or second check fails, the script runs `uninstall-domain.sh`: it removes the boot job
and its plist, releases our pf enable reference, flushes the anchor and deletes its file, removes
the alias if the install added it, takes the marked line out of the hosts file and deletes
`/var/db/claude-team/`. Then it checks that none of these are left, says so, and exits non-zero.
An earlier working install, for example one under another name, is removed as well, and the script
says that the local domain is now uninstalled; the dashboard stays at `http://127.0.0.1:7777`. If
the third check fails, the redirect stays: a dashboard of this version opens the backend listener by
itself within a few seconds, one started on an older version needs a restart
(`team.py dashboard stop`, then `team.py dashboard start`). For a bug report,
`sudo .claude/team/schedule/diag-domain.sh <new file>` writes pf, interface and connection details
to that file without changing anything else; it refuses an existing path or a symlink and gives the
file to the user who ran sudo.

It also warns when `/etc/pf.conf` has no `rdr-anchor "com.apple/*"` line. The session brief and
`team.py dashboard` print `http://mission.control` when the marked hosts line and an anchor owned by
the current `TEAM_PORT` exist, otherwise the 127.0.0.1 URL; `team.py dashboard status` says which of
the two addresses answers, and `stop` only stops this workspace's dashboard. `TEAM_HOST`,
`TEAM_PORT`, `TEAM_BACKEND_PORT` and `TEAM_ADDR` change the name, ports and loopback address. sudo
drops your environment, so pass them after `sudo`:
`sudo TEAM_HOST=board.test TEAM_PORT=7780 .claude/team/schedule/install-domain.sh`. Re-running the
script replaces its own line, rules and alias, including a line for a different name.

A `*.localhost` name (`sudo TEAM_HOST=team.localhost .claude/team/schedule/install-domain.sh`) also
works, but it takes port 80 of 127.0.0.1: browsers and curl resolve every `*.localhost` name to
loopback themselves and ignore `/etc/hosts`, so the script redirects 127.0.0.1:80 instead of using
an alias, and every connection to 127.0.0.1:80 then reaches the dashboard.

Undo with `sudo .claude/team/schedule/uninstall-domain.sh`. It removes the LaunchDaemon, releases
our pf enable reference with `pfctl -X <token>` (see `man pfctl`), turns pf back on with `pfctl -e`
if it was enabled before the first install and is off now, flushes the anchor, removes the alias if
the install created it, takes the marked line out of the hosts file and moves the backup to
`/etc/hosts.claude-team.bak`.

## STE check (optional)

Simplified Technical English (STE, the ASD-STE100 standard) is a controlled English with short
sentences, one instruction per sentence and a limited vocabulary. The harness can lint agent
messages against it, but it does not ship a linter or word lists: the standard's copyright notice
forbids reproduction without written permission from ASD, so you supply them.

The check is off by default. To turn it on:

1. Put all three of these files in `.claude/team/ste/` (or the directory in `TEAM_STE_DIR`):
   - `ste_lint.py`, a module with `check(text, kind)` and `gate(result, mode)`, and a `main(argv)`
     for the CLI. `kind` is `brief`, `chat` or `doc`. `check` returns a dict with `words`, `hard` and
     `soft` (lists of findings, each a dict with at least `rule`) and an optional `error`. `gate`
     returns `(decision, message)`, where decision is `allow`, `warn` or `deny`. `message` is a
     summary line, then one finding per line, each indented by two spaces.
   - `avoid.tsv` and `terms.tsv`, the word lists your linter reads.

   If one of the three files is missing, the check is off.
2. Set `{"ste": "warn"}` in `.claude/team/config.json`, or `TEAM_STE=warn` in the settings `env`.

In `warn` mode the hook adds the linter's message (the first six findings) to the agent's next
context and lets the call go through. In `deny` mode it stops an Agent brief or SendMessage when
`gate` returns `deny`; a chat post is never stopped, only noted. A plain `say` is not checked. If a
file is missing, the linter fails or takes more than 2 seconds, the call goes through unchecked and
the reason goes to `state/ste-errors.log`. The 2 second limit works only in the main thread on a
system with `setitimer` (macOS, Linux). `team.py ste <file>` (or `-` for stdin) runs the linter
on a draft. `.claude/team/tests/ste_fixture/` holds a small stand-in linter that the tests use; it
shows the interface and knows only three rules.

PROTOCOL.md tells agents to write in STE only while the check is on.

## Security scope gate

Security work here means a run of an exploit or proof of concept, a scan that talks to a running
system, fuzzing, a prompt-injection or guardrail test, or a sandbox probe. A static scan of image
files, lockfiles or source code is ordinary work and needs no scope file. Before such a run the lead copies
`.claude/team/security/scope-template.md` to `.claude/team/keep/T-<n>/scope.md` and fills it: the
owner of the target, the user's approval with a date and their words in quote marks, the in-scope
targets, permitted actions, the network boundary and stop conditions. The brief then carries a
line `Security scope: ...` with the limits.

The hook (`PreToolUse`) checks Agent briefs and SendMessage texts:

- A text with a `Security scope:` line is denied unless its card is on the board and the card's
  `scope.md` is a regular file of at most 64 KB with a dated approval that is not a refusal, an
  owner line that starts with "the user" or "employer, local copy", and at least one filled
  "In scope" item. A line that names another card, or two cards, is denied too.
- A brief on a card that has a scope file and no `Security scope:` line is denied; a `reviewer`,
  `codex`, `researcher`, `Explore` or `Plan` run gets a note instead. A `codex` run on such a card
  also gets a note not to pass it the scope file or the card's transcripts.
- A text with security words (exploit, PoC, fuzz, port scan, prompt injection and similar) and no
  `Security scope:` line gets a note only: the hook cannot tell a security card that has no scope
  file, so writing it is the lead's step.
- Only the lead writes `scope.md`: an Edit or Write of it by another agent is denied. A Bash
  command that names it together with a write gets a note.

Each note and denial is a `security` event in `team.py feed` and a red row in the dashboard chat.
The default mode is `deny`; `{"security": "warn"}` in `.claude/team/config.json` or
`TEAM_SECURITY=warn` turns denials into notes, and `off` turns the gate off. An error inside the
gate lets the call through and goes to `state/security-errors.log`. Ordinary briefs with no
`Security scope:` line, on cards with no scope file, are not affected. Scope files can name hosts
and accounts: the install adds `.claude/team/keep/` to the workspace `.gitignore`.

## Message hold trial (off by default)

A SendMessage to a teammate that is in the middle of its turn can arrive twice: the hook gives it
as team chat on a later tool call of that teammate (the inbox has a size limit, so a long queue
can push it one call further), and Claude Code delivers it again when the teammate's turn ends.
With `{"dm_hold": "on"}` in `.claude/team/config.json` (or `TEAM_DM_HOLD=on` for one process) the
hook keeps only its own copy when the target is a named teammate that is running, whose last tool
call started less than 2 minutes ago, and whose handle is neither a lead name (`main`, `lead`,
`team-lead`) nor the sender's own handle; a send with `notify_when_idle` goes the native way. The
hook records the message, delivers it on a later tool call of the teammate (the inbox size limit
can push it past the next one) or holds the teammate's stop to give it, and denies the native send with "delivered, this is not an error". An absent key
or any value other than `on` (spaces around it and letter case do not matter) is `off`, and `off`
handles a new SendMessage as before (`tests/test_dm_off.py` compares the two). The change applies on
the next tool call.

When the hook cannot confirm that a held message reached the teammate (it stopped, or it made no
tool call for 2 minutes after the message), it posts a `blocker` from `team-harness` with "the held
message … did not reach …" and the text to the lead, and the same blocker to a teammate sender.
Sending it again goes the native way. The check runs on the hook events of the sender and of the
lead, and at once when the teammate stops with the message unread. A message held while the trial
was on is still delivered after the key goes off, or bounced the same way.

Known limits while it is on:

- When the teammate dies without its stop hook (a timeout or a kill), the held message waits for
  the next hook event of the sender or of the lead.
- After a bounce and a resend, the target can get the text two times.
- A bounce that the end of the lead's turn showed comes once more with the lead's next tool call,
  and a team chat post that quotes the bounce's `[team chat #N]` makes the end of the turn count it
  as shown.

## Known limits of open items and the fact scanner

- A "Later:" group inside the block is not an item: the user sees it only in that block.
- A plain line right after a list item joins that item. When it quotes words such as "send
  draft", the end of the turn gets one false wake-up reminder, and the retry ends the turn.
- A line such as "No action needed for X." in the block is read as negated and is not an item.
- Two asks that differ only by spaces inside inline code are one item, and so are an inline ask and
  a list entry with the same text. A later ask that starts with the text of a current ask is an
  item too.
- After `team.py needs close`, the dashboard shows the last block until the next end of the lead's
  turn or the next prompt. `team.py needs` and the done-word reminder show the closed state at once.
- A span that starts with `<#`, `<@` or `<!` is a Slack form, so `<# of replicas: 42>` holds no fact.
  A quote mark that closes more than 2000 characters after the first `>` does not move the end of
  the span.
- The number of a pull request in a second repository (`acme/b#42`) is dropped when
  the text also has the URL of pull request 42 in another repository.
- An exponent in lead output is refused also when its value is the same number (`42e0` for `42`).

## CLI

`T` = `python3 .claude/team/team.py` from the workspace root.

```
T board [--all]                          the board
T task add "<title>" --feature F --owner <role> --model m --effort e [--status todo] [--note ...]
T task start|review|block|wait|done|drop|todo|backlog T-n [--note ...]
T task show|note T-n ...
T say|ask|answer|decision|blocker|handoff|report --as <handle> [--to <handle|role|all>] [--task T-n] "text"
T feed [-n 40] [--all]                   recent chat and events
T needs [--session S] [--all] [--width 200]   open "Needs you" items: unanswered asks and waiting_user cards
T needs close <id>...|all [--session S|--all]   close open items of the current session
T read <id>...                           a message in full
T who                                    running agents and the files they hold
T release [--path P] [--force]           drop your file claims
T dashboard start|stop|status|open        status says whether 127.0.0.1 and the local domain answer
T digest [--hours 24] | T stats [--days 7] | T transcripts [--hours 24]
T factcheck tokens|pass|fail|waive|status <file> [--as ...] [--claims claims.json] [--note|--reason ...]
          [--call jira-create|jira-edit|gh-pr-create|gh-pr-edit|gh-release-create|slack-draft [--title "..."]]
T ritual <kind> <path> "<summary>"       record a written ritual note
T vacuum [--days 35]                     drop old tool-activity rows; refuses fewer than 30 days
T ste <file|-> [--kind brief|chat|doc] [--soft]   check a draft with your STE linter
python3 .claude/skills/kb/kb.py [--check|--review]   knowledge-base index
```

## Tests and demo

```
cd .claude/team
TEAM_DB=/tmp/team-test/team.db python3 -m unittest discover -s tests
```

The tests patch the database into a temporary directory and fix the clock with `TEAM_NOW`. The
domain tests run both scripts against a temporary `/etc` (`TEAM_ETC`); in that mode the LaunchDaemon
and state go under it too, `launchctl` is only printed, and `TEAM_PFCTL` / `TEAM_IFCONFIG` point at
fake `pfctl` and `ifconfig` scripts that log their calls. Without them `pfctl` and `ifconfig` are only
printed too, and `boot.sh` runs only when both fakes are set.

The STE tests use the stand-in linter in `tests/ste_fixture/`, not a linter in `.claude/team/ste/`.
One dashboard test runs the page's verdict function in `node` and is skipped when `node` is not
installed. `tests/test_ritual_run.py` runs `run-ritual.sh` with a stub `claude` and is skipped
outside macOS, where `/usr/bin/lockf` is missing.

Demo data for the dashboard, in a scratch database (the script refuses to run without both
variables):

```
export TEAM_DB=/tmp/team-demo/team.db TEAM_RITUALS=/tmp/team-demo/rituals TEAM_PORT=7790
python3 .claude/team/dashboard/seed_demo.py
python3 .claude/team/dashboard/server.py      # http://127.0.0.1:7790
```

## License

MIT, see [LICENSE](LICENSE).
