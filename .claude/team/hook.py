import json
import re
import os
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import teamlib as T

SKIP_CLAIM_PREFIXES = ("/tmp/", "/private/tmp/", "/private/var/folders/", "/var/folders/")
LEAD_NAMES = {"lead", "main", "team-lead"}
HOLD_FRESH = 120


def ctx(event, text):
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


def deny(reason):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}


def norm_target(to):
    to = to.strip() if isinstance(to, str) else ""
    return "lead" if to in LEAD_NAMES else to


def hhmm(ts):
    return time.strftime("%H:%M", time.localtime(ts)) if ts else "?"


def target_of(tool, ti):
    if tool == "Bash":
        return T.short(ti.get("description") or ti.get("command"), 120)
    if tool in ("Read", "Edit", "Write", "MultiEdit"):
        return ti.get("file_path")
    if tool == "NotebookEdit":
        return ti.get("notebook_path")
    if tool in ("Grep", "Glob"):
        return T.short(ti.get("pattern"), 80) + (f" in {ti['path']}" if ti.get("path") else "")
    if tool == "WebFetch":
        return T.short(ti.get("url"), 100)
    if tool == "WebSearch":
        return T.short(ti.get("query"), 100)
    if tool == "Agent":
        return f"{ti.get('subagent_type') or 'general-purpose'}: {T.short(ti.get('description'), 80)}"
    if tool == "SendMessage":
        return f"→ {ti.get('to')}"
    if tool == "Skill":
        return ti.get("skill")
    if tool == "CronCreate":
        return f"{ti.get('cron') or ''} {'once' if ti.get('recurring') is False else 'recurring'}".strip()
    return ""


def ensure_row(con, me, inp):
    row = T.agent_row(con, me["agent_id"])
    if row or not (me["lead"] or me["type"]):
        return row
    t = T.now()
    con.execute(
        "INSERT OR IGNORE INTO agents(agent_id,session,handle,name,type,status,started,last_ts,cursor) VALUES(?,?,?,?,?,?,?,?,?)",
        (me["agent_id"], me["session"], me["handle"], None, me["type"], "running", t, t, T.max_event(con)),
    )
    return T.agent_row(con, me["agent_id"])


def touch(con, me, inp, tool, ti):
    ensure_row(con, me, inp)
    target = target_of(tool, ti)
    con.execute(
        "UPDATE agents SET last_ts=?, last_tool=?, last_target=?, tools=COALESCE(tools,0)+1, status='running', stopped=NULL WHERE agent_id=?",
        (T.now(), tool, target, me["agent_id"]),
    )
    T.emit(con, "tool", me["handle"], target, session=me["session"], agent_id=me["agent_id"], actor_type=me["type"],
           target=tool, task=me.get("task"), data={"tool_use_id": inp.get("tool_use_id")} if tool in WAKE_TOOLS + ("CronDelete",) else None)


def on_spawn(con, me, inp, ti):
    atype = ti.get("subagent_type") or "general-purpose"
    name = ti.get("name")
    desc = ti.get("description") or atype
    prompt = ti.get("prompt") or ""
    model, effort = ti.get("model"), ti.get("effort")
    tid = T.spawn_card(desc, prompt)
    if not T.get_task(con, tid):
        tid = None
    use_id = inp.get("tool_use_id") or f"anon-{T.now()}"
    con.execute(
        "INSERT OR REPLACE INTO spawns(tool_use_id,session,name,type,description,model,effort,task,ts,prompt_head) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (use_id, me["session"], name, atype, desc, model, effort, tid, T.now(), T.norm(prompt)[:200]),
    )
    eid = T.emit(con, "spawn", me["handle"], desc, session=me["session"], agent_id=me["agent_id"], actor_type=me["type"],
                 target=name or atype, task=tid,
                 data={"type": atype, "name": name, "model": model, "effort": effort, "isolation": ti.get("isolation"),
                       "background": ti.get("run_in_background"), "brief": prompt[:1500]})
    return use_id, eid, tid


def drop_spawn(con, spawn):
    con.execute("DELETE FROM spawns WHERE tool_use_id=?", (spawn[0],))
    con.execute("DELETE FROM events WHERE id=? AND kind='spawn'", (spawn[1],))


def on_dm(con, me, ti):
    msg = ti.get("message")
    if isinstance(msg, dict):
        text = f"[{msg.get('type')}] {msg.get('reason') or msg.get('feedback') or ''}".strip()
    else:
        text = str(msg or "")
    if not text and not ti.get("notify_when_idle"):
        return
    T.emit(con, "dm", me["handle"], text, session=me["session"], agent_id=me["agent_id"], actor_type=me["type"],
           target=norm_target(ti.get("to")), task=T.task_ref(text[:300]) or me.get("task"))


def dm_target(con, me, to):
    to = to.strip() if isinstance(to, str) else ""
    if not to or norm_target(to) == "lead":
        return None
    return con.execute("SELECT * FROM agents WHERE session IS ? AND (handle=? OR name=? OR agent_id=?) ORDER BY started DESC LIMIT 1",
                       (me["session"], to, to, to)).fetchone()


def hold_dm(con, me, ti, use_id=None):
    text = ti.get("message")
    if not isinstance(text, str) or not text.strip() or ti.get("notify_when_idle"):
        return None
    con.execute("BEGIN IMMEDIATE")
    try:
        held = find_or_hold(con, me, text, ti.get("to"), use_id)
    except BaseException:
        con.execute("ROLLBACK")
        raise
    if not held:
        con.execute("COMMIT")
    return held


def seen_key(con, key):
    return bool(con.execute("SELECT 1 FROM seen WHERE key=?", (key,)).fetchone())


def find_or_hold(con, me, text, to, use_id):
    row = dm_target(con, me, to)
    if not row or row["handle"] in LEAD_NAMES or (row["name"] or "") in LEAD_NAMES or row["handle"] == me["handle"]:
        return None
    busy = (row["name"] and row["agent_id"] != me["agent_id"] and row["status"] == "running" and row["last_tool"] != "SubagentHandback"
            and (row["last_ts"] or 0) >= T.now() - HOLD_FRESH)
    merged = use_id and con.execute("SELECT key FROM seen WHERE substr(key, 1, ?) = ? LIMIT 1",
                                    (len(f"dmuse:{use_id}:"), f"dmuse:{use_id}:")).fetchone()
    first = merged and con.execute("SELECT id, target, text, data FROM events WHERE id=?", (int(merged["key"].rsplit(":", 1)[1]),)).fetchone()
    if first and first["text"] == text and load_data(first["data"]).get("agent_id") == row["agent_id"]:
        return None if seen_key(con, f"dmbounce:{first['id']}") else (first["id"], first["target"])
    same = con.execute("SELECT * FROM events WHERE kind='dm' AND session IS ? AND agent_id IS ? AND text=? AND json_valid(data) "
                       "AND json_extract(data,'$.agent_id')=? ORDER BY id", (me["session"], me["agent_id"], text, row["agent_id"])).fetchall()
    if any(seen_key(con, f"dmbounce:{r['id']}") for r in same):
        return None
    for r in same:
        if (use_id and load_data(r["data"]).get("tool_use_id") == use_id) or (busy and r["id"] > (row["cursor"] or 0)):
            if use_id:
                T.once(con, f"dmuse:{use_id}:{r['id']}")
            return r["id"], r["target"]
    if not busy:
        return None
    eid = T.emit(con, "dm", me["handle"], text, session=me["session"], agent_id=me["agent_id"], actor_type=me["type"],
                 target=row["handle"], task=T.task_ref(text[:300]) or me.get("task"),
                 data={"hook_only": True, "agent_id": row["agent_id"], "tool_use_id": use_id})
    return eid, row["handle"]


def lost_dms(con, session, sender=None, target=None):
    out = []
    for r in con.execute("SELECT * FROM events WHERE kind='dm' AND session IS ? AND json_valid(data) AND json_extract(data,'$.hook_only')=1 "
                         "ORDER BY id", (session,)):
        to = load_data(r["data"]).get("agent_id")
        if (sender and r["agent_id"] != sender) or (target and to != target) or seen_key(con, f"dmbounce:{r['id']}"):
            continue
        row = T.agent_row(con, to)
        if not row or (row["cursor"] or 0) >= r["id"]:
            continue
        if row["status"] != "running" or (T.now() - r["ts"] > HOLD_FRESH and T.now() - (row["last_ts"] or 0) > HOLD_FRESH):
            out.append((r, row))
    return out


def bounce(con, r, row):
    text = (f"Team harness: the held message #{r['id']} from {r['actor']} did not reach {row['handle']}: it stopped, or it made no tool call "
            f"for {HOLD_FRESH // 60} minutes. Send it again with SendMessage; this time it goes the native way. The text:\n{(r['text'] or '').strip()}")
    con.execute("SAVEPOINT bounce")
    try:
        if T.once(con, f"dmbounce:{r['id']}"):
            T.emit(con, "blocker", "team-harness", text, session=r["session"], target="lead", task=r["task"], data={"bounce": r["id"]})
            sender = T.agent_row(con, r["agent_id"])
            if sender and not str(r["agent_id"]).startswith("lead:"):
                T.emit(con, "blocker", "team-harness", text, session=r["session"], target=sender["handle"], task=r["task"], data={"bounce": r["id"]})
    except BaseException:
        con.execute("ROLLBACK TO bounce")
        con.execute("RELEASE bounce")
        raise
    con.execute("RELEASE bounce")


def bounced(con, me, sender=None, target=None):
    for r, row in lost_dms(con, me["session"], sender=sender, target=target):
        bounce(con, r, row)


def check_lost(con, me):
    bounced(con, me, None if me["lead"] else me["agent_id"])


def unread_bounce(con, me):
    row = T.agent_row(con, me["agent_id"])
    if T.dm_hold_mode() != "on" or not row:
        return []
    return [r for r in con.execute(
        "SELECT id, text FROM events WHERE kind='blocker' AND actor='team-harness' AND target='lead' AND session IS ? AND id>? AND json_valid(data) "
        "AND json_extract(data,'$.bounce') IS NOT NULL ORDER BY id", (me["session"], row["cursor"] or 0)) if not seen_key(con, f"bounceshown:{r['id']}")]


def held_text(eid, handle):
    return (f"Team harness: delivered, this is not an error. {handle} is busy, so the hook gives it this message as team chat #{eid} "
            f"on its next tool call, or before it stops. Claude Code sends no second copy, so {handle} acts on it once. Do not send it again.")


def on_edit(con, me, ti):
    raw = ti.get("file_path") or ti.get("notebook_path")
    if not raw:
        return None, []
    path = str(Path(raw).expanduser().resolve())
    if path.startswith(SKIP_CLAIM_PREFIXES):
        return None, []
    gi = T.git_info(path) or {}
    con.execute("BEGIN IMMEDIATE")
    try:
        return edit_claim(con, me, path, gi)
    finally:
        con.execute("COMMIT")


def edit_claim(con, me, path, gi):
    claims = T.live_claims(con)
    notes = []
    key = path.casefold()
    holders = [c for c in claims if c["path"].casefold() == key and c["agent_id"] != me["agent_id"]]
    hard = [c for c in holders if not c["agent_id"].startswith("lead:")]
    for h in [c for c in holders if c["agent_id"].startswith("lead:")]:
        notes.append(f"Heads-up: the lead touched {path} at {hhmm(h['touched'])}; keep your change focused and say what you changed.")
    if hard:
        h = hard[0]
        if T.once(con, f"conflict:{me['agent_id']}:{h['agent_id']}:{path}"):
            T.emit(con, "conflict", me["handle"], T.msg("conflict", path=gi.get("rel") or path, holder=h["actor"], since=hhmm(h["since"])),
                   session=me["session"], agent_id=me["agent_id"], actor_type=me["type"], target=h["actor"],
                   task=me.get("task"), data={"path": path, "holder": h["actor"], "holder_task": h["task"]})
        if not me["lead"]:
            return (f"Team claim conflict: {path} is being edited by {h['actor']} (task {h['task'] or '-'}) since {hhmm(h['since'])}. "
                    f"Do not edit it in parallel. Ask them or the lead first: {T.CLI} say --as {me['handle']} --to {h['actor']} --kind ask \"...\", "
                    f"or work in your own worktree."), []
        notes.append(f"Heads-up: {h['actor']} holds {path} (task {h['task'] or '-'}). Coordinate before editing it under them.")
    if gi:
        for o in claims:
            if o["repo"] == gi["repo"] and (o["rel"] or "").casefold() == gi["rel"].casefold() and o["path"].casefold() != key and o["agent_id"] != me["agent_id"]:
                pair = "|".join(sorted([me["agent_id"], o["agent_id"]]))
                if T.once(con, f"overlap:{pair}:{gi['repo']}:{gi['rel']}"):
                    T.emit(con, "overlap", me["handle"],
                           T.msg("overlap", where=f"{Path(gi['worktree']).name}:{gi['rel']}", me=me["handle"], branch=gi["branch"], other=o["actor"], other_branch=o["branch"]),
                           session=me["session"], agent_id=me["agent_id"], actor_type=me["type"], target=o["actor"],
                           task=me.get("task"), data={"rel": gi["rel"], "repo": gi["repo"], "other": o["actor"], "other_worktree": o["worktree"]})
                notes.append(f"Heads-up: {o['actor']} is also changing {gi['rel']} in {o['worktree']} (branch {o['branch']}). "
                             f"Coordinate in team chat to avoid a merge conflict.")
    t = T.now()
    con.execute(
        "INSERT INTO claims(path,agent_id,actor,session,repo,rel,worktree,branch,task,since,touched) VALUES(?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(path,agent_id) DO UPDATE SET touched=excluded.touched, task=COALESCE(excluded.task, claims.task)",
        (path, me["agent_id"], me["handle"], me["session"], gi.get("repo"), gi.get("rel"), gi.get("worktree"), gi.get("branch"),
         me.get("task"), t, t),
    )
    return None, notes


def mutating(sub, rest):
    if sub == "checkout" and re.fullmatch(r"\s*-[bB]\s+\S+\s*", rest):
        return False
    if sub == "switch" and re.fullmatch(r"\s*-[cC]\s+\S+\s*", rest):
        return False
    if sub == "clean":
        return not re.search(r"(^|\s)(-[a-z]*n[a-z]*|--dry-run)\b", rest)
    if sub in ("checkout", "switch", "rebase", "pull", "merge", "cherry-pick"):
        return True
    if sub == "stash":
        return not re.match(r"\s*(list|show)\b", rest)
    if sub == "reset":
        return bool(re.search(r"--(hard|merge|keep)\b", rest))
    if sub == "restore":
        staged = re.search(r"(^|\s)(--staged|-[a-zA-Z]*S[a-zA-Z]*)\b", rest)
        worktree = re.search(r"(^|\s)(--worktree|-[a-zA-Z]*W[a-zA-Z]*)\b", rest)
        return bool(worktree or not staged)
    return False


def git_targets(cmd, cwd):
    here = Path(cwd) if cwd else None
    out = []
    for seg in T.segments(cmd):
        if seg[0] == "cd" and len(seg) == 2:
            p = Path(seg[1]).expanduser()
            here = p if p.is_absolute() or not here else here / p
            continue
        if seg[0] != "git":
            continue
        i, gdir = 1, None
        while i < len(seg) and seg[i].startswith("-"):
            if seg[i].startswith("--work-tree="):
                gdir = seg[i].split("=", 1)[1]
                i += 1
                continue
            if seg[i] in ("-C", "-c", "--git-dir", "--work-tree") and i + 1 < len(seg):
                if seg[i] in ("-C", "--work-tree"):
                    gdir = seg[i + 1]
                i += 2
            else:
                i += 1
        if i >= len(seg) or not mutating(seg[i], " " + " ".join(seg[i + 1:])):
            continue
        d = Path(gdir).expanduser() if gdir else here
        if d is not None and not d.is_absolute() and here:
            d = here / d
        if d is not None:
            out.append(d)
    return out


CHAT_VERBS = {"say", "ask", "answer", "decision", "blocker", "handoff", "report"}
STE_CHAT_KINDS = CHAT_VERBS - {"say"}
CHAT_OPTIONS = {"--as", "--to", "--task", "--kind"}
STE_MAX_COMMAND = 200000
REDIRECT = re.compile(r"\d*(?:[<>]{1,2}|&>)&?")


SHELL_TOKEN = re.compile(r"""'([^']*)'|"((?:\\.|[^"\\])*)"|\\(.)|([;&|()])|(\s+)|([^\s'"\\;&|()]+)|(['"])""", re.S)


def quoted_segments(cmd):
    seg, word, quoted, live = [], [], False, False
    for m in SHELL_TOKEN.finditer(T.strip_heredocs(cmd).replace("\\\n", "").replace("\n", " ; ")):
        single, double, escaped, sep, space, plain, lone = m.groups()
        if lone is not None:
            return
        if sep is not None or space is not None:
            if live:
                seg.append(("".join(word), quoted))
            word, quoted, live = [], False, False
            if sep is not None and seg:
                yield seg
                seg = []
            continue
        if single is not None or double is not None:
            quoted = quoted or not word
            word.append(single if single is not None else re.sub(r'\\([\\"])', r"\1", double))
        else:
            word.append(escaped if escaped is not None else plain)
        live = True
    if live:
        seg.append(("".join(word), quoted))
    if seg:
        yield seg


def chat_posts(cmd):
    if "team.py" not in cmd:
        return
    for seg in quoted_segments(cmd):
        words = [w for w, _ in seg]
        off = len(words) - len(T.unwrap(words))
        env = dict(w.split("=", 1) for w in words[:off] if re.fullmatch(r"[A-Za-z_]\w*=.*", w))
        seg = seg[off:]
        if not seg or not seg[0][0].rsplit("/", 1)[-1].startswith("python"):
            continue
        idx = [i for i, (t, _) in enumerate(seg) if t.endswith("team.py")]
        if not idx or idx[0] + 1 >= len(seg) or seg[idx[0] + 1][0] not in CHAT_VERBS:
            continue
        rest = seg[idx[0] + 1:]
        if "TEAM_AS" in env and not any(t == "--as" or t.startswith("--as=") for t, _ in rest):
            rest = rest[:1] + [("--as", False), (env["TEAM_AS"], True)] + rest[1:]
        yield rest


def chat_text(rest):
    words, kind, i = [], None, 1
    rest = [r if isinstance(r, tuple) else (r, False) for r in rest]
    while i < len(rest):
        t, quoted = rest[i]
        opt = t.split("=", 1)[0]
        if not quoted and " " not in t and REDIRECT.match(t):
            i += 1 if REDIRECT.fullmatch(t) is None else 2
            continue
        if opt in CHAT_OPTIONS:
            value = t[len(opt) + 1:] if "=" in t else (rest[i + 1][0] if i + 1 < len(rest) else "")
            kind = value if opt == "--kind" else kind
            i += 1 if "=" in t else 2
            continue
        words.append(t)
        i += 1
    kind = rest[0][0] if rest[0][0] != "say" else kind
    return " ".join(words) if kind in STE_CHAT_KINDS else None


def chat_identity(cmd, handle, posts=None):
    for rest in chat_posts(cmd) if posts is None else posts:
        who = None
        rest = [r[0] if isinstance(r, tuple) else r for r in rest]
        for i, t in enumerate(rest):
            if t == "--as":
                who = rest[i + 1] if i + 1 < len(rest) else ""
            elif t.startswith("--as="):
                who = t[5:]
        if who is None:
            return f"Team chat: add `--as {handle}` so the team sees who is talking."
        if who != handle:
            return f"Team chat: post as yourself, `--as {handle}`."
    return None


def on_bash(con, me, ti, cwd):
    cmd = ti.get("command") or ""
    if "git" not in cmd:
        return None
    for d in git_targets(cmd, cwd):
        gi = T.git_info(d) if d.exists() else None
        if not gi:
            continue
        others = [c for c in T.live_claims(con) if c["worktree"] == gi["worktree"] and c["agent_id"] != me["agent_id"]]
        if not others:
            continue
        names = ", ".join(sorted({c["actor"] for c in others}))
        if T.once(con, f"guard:{me['agent_id']}:{gi['worktree']}:{int(T.now() // 600)}"):
            T.emit(con, "guard", me["handle"], T.msg("guard.git", wt=Path(gi["worktree"]).name, branch=gi["branch"], names=names),
                   session=me["session"], agent_id=me["agent_id"], actor_type=me["type"], target=names, task=me.get("task"),
                   data={"command": T.short(cmd, 200), "worktree": gi["worktree"]})
        return (f"Team guard: {names} have edits in progress in {gi['worktree']} (branch {gi['branch']}). "
                f"checkout/switch/stash/reset --hard/rebase/pull/merge/clean/restore here would change files under them. "
                f"Use your own worktree (git worktree add) or ask them first: {T.CLI} say --as {me['handle']} --to <handle> --kind ask \"...\".")
    return None


PENDING = {}
AFTER = []


def inbox(con, me):
    con.execute("BEGIN IMMEDIATE")
    try:
        box, upto = read_inbox(con, me)
    except BaseException:
        con.execute("ROLLBACK")
        raise
    if box is None:
        if upto is not None:
            set_cursor(con, me["agent_id"], upto)
        con.execute("COMMIT")
        return None
    PENDING[me["agent_id"]] = upto
    return box


def set_cursor(con, aid, upto):
    con.execute("UPDATE agents SET cursor=MAX(COALESCE(cursor,0), ?) WHERE agent_id=?", (upto, aid))


def settle(con):
    for aid, upto in PENDING.items():
        set_cursor(con, aid, upto)
    for key in AFTER:
        T.once(con, key)
    PENDING.clear()
    AFTER.clear()
    if con.in_transaction:
        con.execute("COMMIT")


STOP_KINDS = ("ask", "handoff", "blocker", "decision")


def my_names(me, row):
    return {me["handle"]} | (LEAD_NAMES if me["lead"] else {row["name"] or "", row["type"] or "", me["agent_id"]} - {""})


def direct_names(me, row):
    return sorted({me["handle"], row["name"] or "", me["agent_id"]} - {""})


def pending_rows(con, me, row, top, limit):
    names = my_names(me, row)
    direct = direct_names(me, row)
    marks = ",".join("?" * len(T.INBOX_KINDS))
    tmarks = ",".join("?" * len(names))
    dmarks = ",".join("?" * len(direct))
    dm = "" if me["lead"] else f"OR (kind='dm' AND target IN ({dmarks}) AND session IS ?) "
    return con.execute(
        f"SELECT * FROM events WHERE id>? AND id<=? AND COALESCE(actor,'')<>? "
        f"AND ((kind IN ({marks}) AND (((target IS NULL OR target IN ('', 'all', 'lead', 'main', 'team-lead')) AND session IS ?) "
        f"OR (target IN ({tmarks}) AND target NOT IN ('lead', 'main', 'team-lead')))) {dm}) ORDER BY id LIMIT ?",
        (row["cursor"] or 0, top, me["handle"], *T.INBOX_KINDS, me["session"], *names, *([] if me["lead"] else [*direct, me["session"]]), limit),
    ).fetchall()


def turn_start(con, me):
    if me["lead"]:
        return 0
    r = con.execute("SELECT MAX(id) FROM events WHERE kind='start' AND agent_id=?", (me["agent_id"],)).fetchone()
    return r[0] or 0


def hook_only(r):
    return r["kind"] == "dm" and bool(load_data(r["data"]).get("hook_only"))


def chat_line(r):
    how = r["kind"] if r["kind"] != "dm" else "DM" if hook_only(r) else "DM; the same message arrives again natively when your turn ends, act on it once"
    return f"[team chat #{r['id']}] {r['actor']} → {r['target'] or 'all'} ({how}{', ' + r['task'] if r['task'] else ''}): {(r['text'] or '').strip()}"


def read_inbox(con, me):
    row = T.agent_row(con, me["agent_id"])
    if not row:
        return None, None
    top = T.max_event(con)
    rows = pending_rows(con, me, row, top, 200)
    floor = turn_start(con, me)
    upto = rows[-1]["id"] if len(rows) == 200 else top
    reply = f"Reply only if you have something useful: {T.CLI} say --as {me['handle']} --to <handle> --kind answer \"...\""
    lines, used = [], len(reply)
    for r in rows:
        only = hook_only(r)
        if (r["target"] in LEAD_NAMES and not me["lead"]) or '"backfill": true' in (r["data"] or "") or (r["kind"] == "dm" and r["id"] < floor and not only):
            continue
        if only and load_data(r["data"]).get("agent_id") not in (None, me["agent_id"]):
            continue
        line = chat_line(r)
        if used + len(line) + 1 > T.INBOX_BUDGET:
            if lines:
                upto = r["id"] - 1
                break
            tail = f"… [cut at {{}} of {len(line)} chars; read the rest: {T.CLI} read {r['id']}]"
            keep = T.INBOX_BUDGET - used - 1 - len(tail.format(T.INBOX_BUDGET))
            line = line[:keep] + tail.format(keep)
        lines.append(line)
        used += len(line) + 1
    return ("\n".join(lines + [reply]) if lines else None), upto


def held_dms(con, me, row, after):
    direct = direct_names(me, row)
    marks = ",".join("?" * len(direct))
    return [r for r in con.execute(f"SELECT * FROM events WHERE id>? AND kind='dm' AND target IN ({marks}) AND session IS ? "
                                   f"AND COALESCE(actor,'')<>? ORDER BY id", (after, *direct, me["session"], me["handle"]))
            if hook_only(r) and load_data(r["data"]).get("agent_id") in (None, me["agent_id"])]


def held_dm(con, me, row):
    held = held_dms(con, me, row, row["cursor"] or 0)
    key = held and f"stopdm:{me['agent_id']}:{held[0]['id']}:{row['cursor'] or 0}"
    if not held or seen_key(con, key):
        return None
    AFTER.append(key)
    return held[0]


def stop_block(con, inp, row):
    me = T.identity(con, inp)
    if not row["name"] or me["lead"]:
        return None
    held = held_dm(con, me, row)
    if held:
        return hold_reply(con, me, held)
    if inp.get("stop_hook_active") or row["last_tool"] == "SubagentHandback":
        return None
    direct = direct_names(me, row)
    marks = ",".join("?" * len(direct))
    kmarks = ",".join("?" * len(STOP_KINDS))
    hit = con.execute(
        f"SELECT id FROM events WHERE id>? AND kind IN ({kmarks}) AND target IN ({marks}) AND session IS ? AND COALESCE(actor,'')<>? ORDER BY id LIMIT 1",
        (row["cursor"] or 0, *STOP_KINDS, *direct, me["session"], me["handle"]),
    ).fetchone()
    if not hit or not T.once(con, f"stopblock:{me['agent_id']}:{turn_start(con, me)}"):
        return None
    return hold_reply(con, me, hit)


def hold_reply(con, me, hit):
    box = inbox(con, me) or ""
    row = T.agent_row(con, me["agent_id"])
    upto = PENDING.get(me["agent_id"], row["cursor"] or 0)
    held = {r["id"] for r in held_dms(con, me, row, upto)}
    if held:
        box += (f"\nMore team chat for you is queued; it arrives on your next tool call, or when you stop. "
                f"Read it now: {T.CLI} read {' '.join(map(str, sorted(held | ({hit['id']} if hit['id'] > upto else set()))))}")
    elif hit["id"] > upto:
        box += f"\nMore team chat for you is queued; it arrives on your next tool call. The one that stopped you: {T.CLI} read {hit['id']}"
    return {"decision": "block", "reason": "Team chat addressed to you arrived before you stopped. Read it and act if it asks you to:\n" + box.strip()}


def pre_tool(con, inp):
    T.STE_RUN.clear()
    me = T.identity(con, inp)
    tool = inp.get("tool_name") or ""
    ti = inp.get("tool_input") if isinstance(inp.get("tool_input"), dict) else {}
    touch(con, me, inp, tool, ti)
    notes = [n for n in [relink(con, inp, me)] if n]
    if tool == "Agent":
        spawn = on_spawn(con, me, inp, ti)
        sme = dict(me, task=spawn[2] or me.get("task"))
        gate = T.fail_open(con, sme, T.security_check, tool, ti, spawn[2], gate="security")
        if gate and gate[0] == "deny":
            drop_spawn(con, spawn)
            return deny(gate[1])
        notes += [gate[1]] if gate else []
        verdict = T.fail_open(con, sme, T.ste_check, tool, "brief", ti.get("prompt"))
        if verdict and verdict[0] == "deny":
            drop_spawn(con, spawn)
            return deny(verdict[1])
        notes += [verdict[1]] if verdict else []
    elif tool == "SubagentHandback" and not me["lead"]:
        con.execute("UPDATE agents SET result=? WHERE agent_id=?", (str(ti.get("message") or "")[:4000], me["agent_id"]))
    elif tool == "AskUserQuestion":
        qs = ti.get("questions") or []
        text = "; ".join(str(q.get("question") or "") for q in qs if isinstance(q, dict)) or T.msg("ask.agent")
        T.emit(con, "needs_user", me["handle"], T.short(text, 300), session=me["session"], agent_id=me["agent_id"], actor_type=me["type"],
               task=me.get("task"), data={"message": text, "type": "ask_user_question"})
    elif tool == "SendMessage":
        msg = ti.get("message")
        gate = T.fail_open(con, me, T.security_check, tool, ti, gate="security")
        if gate and gate[0] == "deny":
            return deny(gate[1])
        notes += [gate[1]] if gate else []
        verdict = T.fail_open(con, me, T.ste_check, tool, "brief", msg) if isinstance(msg, str) else None
        if verdict and verdict[0] == "deny":
            return deny(verdict[1])
        notes += [verdict[1]] if verdict else []
        held = T.fail_open(con, me, hold_dm, ti, inp.get("tool_use_id"), gate="dm") if T.dm_hold_mode() == "on" else None
        if held:
            return deny("\n".join([held_text(*held)] + notes))
        on_dm(con, me, ti)
    elif tool in T.EDIT_TOOLS:
        gate = T.fail_open(con, me, T.scope_write_check, tool, ti, gate="security")
        if gate and gate[0] == "deny":
            return deny(gate[1])
        notes += [gate[1]] if gate else []
        T.fail_open(con, me, T.note_authored, tool, ti)
        reason, more = on_edit(con, me, ti)
        if reason:
            return deny(reason)
        notes += more
    elif tool == "Bash":
        cmd = ti.get("command") or ""
        gate = T.fail_open(con, me, T.scope_bash_check, cmd, gate="security")
        if gate and gate[0] == "deny":
            return deny(gate[1])
        notes += [gate[1]] if gate else []
        lint = T.ste_mode() != "off" and len(cmd) <= STE_MAX_COMMAND
        posts = list(chat_posts(cmd)) if lint else None
        bad = None if me["lead"] else chat_identity(cmd, me["handle"], posts)
        if bad:
            return deny(bad)
        reason = T.fail_open(con, me, T.bash_facts, cmd, inp.get("cwd"))
        if reason:
            return deny(reason)
        reason = on_bash(con, me, ti, inp.get("cwd"))
        if reason:
            return deny(reason)
        for rest in posts or []:
            verdict = T.fail_open(con, me, T.ste_check, tool, "chat", chat_text(rest))
            notes += [verdict[1]] if verdict else []
    elif tool.startswith("mcp__"):
        reason = T.fail_open(con, me, T.mcp_facts, tool, ti)
        if reason:
            return deny(reason)
    T.fail_open(con, me, check_lost, gate="dm")
    box = inbox(con, me)
    if box:
        notes.append(box)
    return ctx("PreToolUse", "\n".join(notes)) if notes else None


def resolve(con, inp, aid):
    session = inp.get("session_id")
    meta = T.meta_for(inp, aid)
    name = meta.get("name")
    atype = meta.get("customAgentType") or meta.get("spawnedAgentType") or inp.get("agent_type") or meta.get("agentType")
    sp, how = None, None
    if meta.get("toolUseId"):
        sp = con.execute("SELECT * FROM spawns WHERE tool_use_id=?", (meta["toolUseId"],)).fetchone()
        how = "meta" if sp else None
    if not sp:
        prompt = T.norm(T.first_prompt(inp, aid))
        if prompt:
            hits = [r for r in con.execute("SELECT * FROM spawns WHERE session=? AND agent_id IS NULL AND prompt_head<>''", (session,))
                    if r["prompt_head"] in prompt]
            if len(hits) == 1:
                sp, how = hits[0], "prompt"
    known_types = {r[0] for r in con.execute("SELECT DISTINCT type FROM spawns WHERE session=?", (session,))}
    if not sp:
        for n in filter(None, [name, inp.get("agent_type") if inp.get("agent_type") not in known_types else None]):
            sp = con.execute("SELECT * FROM spawns WHERE session=? AND name=? AND (agent_id IS NULL OR agent_id=?) ORDER BY ts DESC LIMIT 1",
                             (session, n, aid)).fetchone()
            if sp:
                how = "name"
                break
    if not sp:
        rows = con.execute("SELECT * FROM spawns WHERE session=? AND type=? AND agent_id IS NULL AND ts>?",
                           (session, atype, T.now() - 300)).fetchall()
        if len(rows) == 1:
            sp, how = rows[0], "unique"
    if sp:
        name = name or sp["name"]
        atype = sp["type"] or atype
    return sp, name, atype, meta, how


def ensure_card(con, sp, name, atype, meta):
    if not sp:
        return sp
    model = meta.get("model") or sp["model"]
    effort = meta.get("effort") or sp["effort"]
    card = T.get_task(con, sp["task"])
    if card:
        if card["status"] in ("todo", "backlog", "blocked", "review") and (atype not in T.AUTO_DONE_TYPES or card["status"] in ("todo", "backlog")):
            T.task_move(con, card["id"], "doing", "lead", session=sp["session"], owner=name or atype, owner_type=atype, model=model, effort=effort)
        return sp
    if sp["agent_id"]:
        return sp
    tid = T.task_add(con, sp["description"] or atype, "lead", status="doing", owner=name or atype, owner_type=atype, model=model,
                     effort=effort, session=sp["session"], source="spawn")
    con.execute("UPDATE spawns SET task=? WHERE tool_use_id=?", (tid, sp["tool_use_id"]))
    return con.execute("SELECT * FROM spawns WHERE tool_use_id=?", (sp["tool_use_id"],)).fetchone()


def apply_link(con, aid, sp, name, atype, meta, how):
    sp = ensure_card(con, sp, name, atype, meta)
    row = T.agent_row(con, aid)
    handle = T.handle_for(name, atype, aid)
    model = meta.get("model") or (sp["model"] if sp else None)
    effort = meta.get("effort") or (sp["effort"] if sp else None)
    desc = meta.get("description") or (sp["description"] if sp else None)
    task = sp["task"] if sp else None
    con.execute("BEGIN IMMEDIATE")
    try:
        return link_rows(con, aid, row, sp, handle, name, atype, model, effort, desc, task, how)
    finally:
        con.execute("COMMIT")


def link_rows(con, aid, row, sp, handle, name, atype, model, effort, desc, task, how):
    t = T.now()
    if sp and con.execute("UPDATE spawns SET agent_id=? WHERE tool_use_id=? AND (agent_id IS NULL OR agent_id=?)",
                          (aid, sp["tool_use_id"], aid)).rowcount == 0:
        return (row["handle"] if row else handle), None
    con.execute("UPDATE agents SET handle=?, name=?, type=?, model=COALESCE(?,model), effort=COALESCE(?,effort), "
                "description=COALESCE(?,description), task=COALESCE(?,task), linked=? WHERE agent_id=?",
                (handle, name, atype, model, effort, desc, task, how, aid))
    if row and row["handle"] != handle:
        con.execute("UPDATE events SET actor=?, actor_type=? WHERE agent_id=?", (handle, atype, aid))
        con.execute("UPDATE events SET target=? WHERE target=? AND session=?", (handle, row["handle"], row["session"]))
        con.execute("UPDATE claims SET actor=? WHERE agent_id=?", (handle, aid))
    if sp:
        con.execute("UPDATE claims SET task=? WHERE agent_id=? AND task IS NULL", (task, aid))
    if task and atype not in T.AUTO_DONE_TYPES:
        con.execute("UPDATE tasks SET owner=?, owner_type=?, agent_id=?, model=COALESCE(?,model), effort=COALESCE(?,effort), updated=? WHERE id=?",
                    (handle, atype, aid, model, effort, t, task))
    elif task:
        con.execute("UPDATE tasks SET agent_id=? WHERE id=? AND (source='spawn' AND agent_id IS NULL OR status='doing' AND owner_type=?)",
                    (aid, task, atype))
    return handle, (row["handle"] if row else None)


def relink(con, inp, me):
    if me["lead"]:
        return None
    row = T.agent_row(con, me["agent_id"])
    if not row or row["linked"]:
        return None
    sp, name, atype, meta, how = resolve(con, inp, me["agent_id"])
    if not how:
        return None
    handle, old = apply_link(con, me["agent_id"], sp, name, atype, meta, how)
    me.update(handle=handle, type=atype, task=T.agent_row(con, me["agent_id"])["task"])
    if old and old != handle:
        return f"Team harness: your team handle is `{handle}` (card {me.get('task') or '-'}); use `--as {handle}` from now on."
    return None


def team_snapshot(con, me_id):
    lines = []
    claims = T.live_claims(con)
    for a in T.active_agents(con):
        if a["agent_id"] == me_id:
            continue
        t = T.get_task(con, a["task"])
        held = [c["rel"] or c["path"] for c in claims if c["agent_id"] == a["agent_id"]][:4]
        lines.append(f"- {a['handle']} ({a['type']}) — {a['task'] or '-'} {T.short(t['title'], 70) if t else T.short(a['description'], 70)}"
                     + (f" — editing: {', '.join(held)}" if held else ""))
    return lines


def agent_context(con, handle, atype, model, effort, task, aid):
    t = T.get_task(con, task)
    parts = [f"Team harness: you are `{handle}` ({atype}, {model or 'default'}/{effort or 'default'}). "
             f"Your card: {task} \"{t['title']}\"." if t else f"Team harness: you are `{handle}` ({atype}). No card."]
    if T.PROTOCOL.exists():
        parts.append(T.PROTOCOL.read_text().strip().replace("--as <handle>", f"--as {handle}").replace(T.CLI_DOC, T.CLI))
    snap = team_snapshot(con, aid)
    if snap:
        parts.append("Who else is working right now:\n" + "\n".join(snap))
    recent = con.execute(
        "SELECT * FROM events WHERE kind IN ('decision','blocker') AND ts>? ORDER BY id DESC LIMIT 5", (T.now() - 86400,)
    ).fetchall()
    if recent:
        parts.append("Recent team decisions/blockers:\n" + "\n".join(f"- {r['actor']}: {T.short(r['text'], 200)}" for r in reversed(recent)))
    lessons = T.read_lessons(atype)
    if lessons:
        parts.append("Lessons from past retros for your role:\n" + lessons)
    return "\n\n".join(parts)


def subagent_start(con, inp):
    aid = inp.get("agent_id")
    if not aid:
        return None
    t = T.now()
    existing = T.agent_row(con, aid)
    if existing:
        con.execute("UPDATE agents SET status='running', stopped=NULL, last_ts=?, last_tool=NULL WHERE agent_id=?", (t, aid))
        card = T.get_task(con, existing["task"])
        if card and card["status"] == "review" and card["agent_id"] == aid:
            T.task_move(con, card["id"], "doing", existing["handle"], session=existing["session"], note=T.msg("note.resumed"))
    else:
        con.execute("INSERT INTO agents(agent_id,session,handle,type,status,started,last_ts,tools,cursor) VALUES(?,?,?,?,?,?,?,0,?)",
                    (aid, inp.get("session_id"), T.handle_for(None, inp.get("agent_type"), aid), inp.get("agent_type"), "running", t, t,
                     T.max_event(con)))
    if not (existing and existing["linked"]):
        sp, name, atype, meta, how = resolve(con, inp, aid)
        apply_link(con, aid, sp, name, atype, meta, how)
    row = T.agent_row(con, aid)
    T.emit(con, "start", row["handle"], row["description"] or "", session=inp.get("session_id"), agent_id=aid, actor_type=row["type"],
           task=row["task"], data={"type": row["type"], "model": row["model"], "effort": row["effort"], "resumed": bool(existing),
                                   "linked": row["linked"]})
    T.fail_open(con, T.identity(con, inp), check_lost, gate="dm")
    return ctx("SubagentStart", agent_context(con, row["handle"], row["type"], row["model"], row["effort"], row["task"], aid))


def first_line(text):
    lines = [l.strip(" #*-`>|") for l in (text or "").splitlines()]
    return " — ".join([l for l in lines if l][:2])


VERDICT_KEY = re.compile(r"\bverdict\b(?:\s+(?:is|stands|remains))?[\s*_:`=—–-]*(?P<v>[^\n]*)", re.I)
VERDICT_WORD = re.compile(r"\b(PASS(?:ED)?|FAIL(?:ED)?|NOT\s+RUN|NOT\s+COMPLETED)\b")
VERDICT_ANY = re.compile(r"\b(pass(?:ed|es)?|fail(?:ed|s|ing)?|not\s+run|not\s+completed)\b", re.I)
VERDICT_FAILED = re.compile(r"\b(?:(\w+)\s+)?failed\b", re.I)
VERDICT_NEG = {"no", "not", "nothing", "none", "never", "0", "zero"}
VERDICT_NOT_PASS = re.compile(r"\b(?:not|no|never|cannot|can['’]t|doesn['’]t|didn['’]t|won['’]t|isn['’]t)(?:[^\w.;,:!?'’]+[\w'’]+){0,3}?"
                              r"[^\w.;,:!?'’]+pass(?:es|ed)?\b", re.I)
VERDICT_NOT_PASS_UP = re.compile(r"\b(?:NOT|NO)[\s*_`-]+(?:YET[\s*_`-]+)?PASS(?:ED)?\b")
VERDICT_PASS_FIRST = re.compile(r"^[\W_]*PASS\b")
VERDICT_BAD = re.compile(r"\b(fail(?:s|ing)?|not\s+run|not\s+completed)\b", re.I)
VERDICT_PAIR = re.compile(r"\b(?:pass|fail)\s*(?:/|\bor\b)\s*(?:pass|fail)\b", re.I)
VERDICT_NOT = re.compile(r"^[\W_]*not\s+(?:run|completed)\b", re.I)
VERDICT_OPEN = re.compile(r"\bverdict[*_`\s]*:[*_`\s]*$|^\s{0,3}#{1,6}\s+[\W_]*verdict[\W_]*$|^[*_\s]*verdict[*_\s]*$", re.I)
VERDICT_NONE = re.compile(r"\bno\s+(?:final\s+)?verdict\b|\bverdict\b.*\b(?:yet|pending)\b|\bfinal\s+verdict[\W_]*$", re.I)
VERDICT_HEAD = re.compile(r"^\s{0,3}(#{1,6})\s")
VERDICT_RANK = {"FAIL": 3, "none": 2, "PASS": 1}
VERDICT_REACH = 80


def verdict_class(text, keep_pair=False, loose=False, bad_only=False, strict_pass=False):
    probe = text if keep_pair else VERDICT_PAIR.sub("", text)
    if VERDICT_WORD.search(probe):
        found = VERDICT_WORD.findall(text)
        if loose:
            found += VERDICT_BAD.findall(text)
            found += ["FAIL" for m in VERDICT_FAILED.finditer(text) if (m.group(1) or "").lower() not in VERDICT_NEG]
    elif loose and VERDICT_ANY.search(probe):
        found = [w for w in VERDICT_ANY.findall(text) if w.lower() != "failed" and not (bad_only and w.lower().startswith("pass"))]
        found += ["FAIL" for m in VERDICT_FAILED.finditer(text) if (m.group(1) or "").lower() not in VERDICT_NEG]
    else:
        return None
    if (VERDICT_NOT_PASS if loose and not strict_pass else VERDICT_NOT_PASS_UP).search(text):
        found.append("FAIL")
    found = [w.upper().split()[0] if w.upper().startswith("NOT") else w.upper()[:4] for w in found]
    if not found:
        return None
    if "FAIL" in found:
        return "FAIL"
    return "none" if "NOT" in found else "PASS"


def verdict_lines(text):
    lines, n, pos = [], 0, 0
    for line in (text or "")[:4600].splitlines():
        lines.append(line[:4000])
        if pos < 600:
            n += 1
        pos += len(line) + 1
    return lines, n


def verdict_body(lines, i, n):
    head = VERDICT_HEAD.match(lines[i])
    level = len(head.group(1)) if head else 7
    body = []
    for line in lines[i + 1:n]:
        sub = VERDICT_HEAD.match(line)
        if sub and len(sub.group(1)) <= level:
            break
        if line.strip():
            body.append(line)
    return body


def parse_verdict(text):
    lines, n = verdict_lines(text)
    keyed = []
    for i, line in enumerate(lines[:n]):
        m = VERDICT_KEY.search(line)
        if not m or m.start() > VERDICT_REACH:
            continue
        value = m.group("v")
        if VERDICT_OPEN.search(line):
            body = verdict_body(lines, i, n)
            value = " ".join(body)
            line = " ".join([line] + body)
        keyed.append((line, value))
    got = []
    for line, value in keyed:
        v = "none" if VERDICT_NOT.match(value) else verdict_class(line, len(keyed) > 1, True, strict_pass=bool(VERDICT_PASS_FIRST.match(value)))
        if v:
            got.append(v)
    if not got and any(VERDICT_NONE.search(line) for line, _ in keyed):
        return None
    if not got:
        first = next((line for line in lines[:n] if line.strip()), "")
        got = [g for g in [verdict_class(first, False, True, True)] + [verdict_class(line) for line in lines[:n]] if g]
    return max(got, key=VERDICT_RANK.get) if got else None


def subagent_stop(con, inp):
    try:
        return agent_stop(con, inp)
    except BaseException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        PENDING.clear()
        AFTER.clear()
        con.execute("UPDATE agents SET status='done', stopped=?, last_ts=? WHERE agent_id=? AND status='running'",
                    (T.now(), T.now(), inp.get("agent_id")))
        T.fail_open(con, T.identity(con, inp), bounced, None, inp.get("agent_id"), gate="dm")
        raise


def agent_stop(con, inp):
    aid = inp.get("agent_id")
    row = T.agent_row(con, aid)
    if not row:
        return None
    if row["status"] == "done":
        last = con.execute("SELECT * FROM events WHERE agent_id=? AND kind='stop' ORDER BY id DESC LIMIT 1", (aid,)).fetchone()
        if inp.get("stop_hook_active") or (last and (row["last_ts"] or 0) <= last["ts"] + 1):
            late = inp.get("last_assistant_message") or ""
            if last and late.strip() and not (last["text"] or "").strip() and not load_data(last["data"]).get("result"):
                fill_stop(con, row, last, late)
            return None
    if not row["linked"]:
        relink(con, inp, T.identity(con, inp))
        row = T.agent_row(con, aid)
    T.fail_open(con, T.identity(con, inp), check_lost, gate="dm")
    block = stop_block(con, inp, row)
    if block:
        return block
    handed = row["result"] if row["last_tool"] == "SubagentHandback" else ""
    res = handed or inp.get("last_assistant_message") or T.last_reply(inp.get("agent_transcript_path"))
    t = T.now()
    me = T.identity(con, inp)
    con.execute("BEGIN IMMEDIATE")
    try:
        row = T.agent_row(con, aid)
        late = held_dm(con, me, row) if row["name"] else None
        if not late:
            con.execute("UPDATE agents SET status='done', stopped=?, last_ts=?, result=? WHERE agent_id=?", (t, t, res[:4000], aid))
    finally:
        con.execute("COMMIT")
    if late:
        return hold_reply(con, me, late)
    T.fail_open(con, me, bounced, None, aid, gate="dm")
    con.execute("DELETE FROM claims WHERE agent_id=?", (aid,))
    verdict = parse_verdict(res) if row["type"] in ("reviewer", "codex") else None
    T.emit(con, "stop", row["handle"], T.short(first_line(res), 300), session=row["session"], agent_id=aid, actor_type=row["type"],
           task=row["task"], data={"duration_s": int(t - (row["started"] or t)), "tools": row["tools"], "result": res[:2000], "verdict": verdict})
    task = T.get_task(con, row["task"])
    if not task or task["status"] in ("done", "dropped"):
        return None
    if row["type"] in T.AUTO_DONE_TYPES:
        if task["source"] == "spawn" and task["agent_id"] == aid:
            T.task_move(con, task["id"], "done", row["handle"], session=row["session"])
        elif task["status"] == "doing" and task["agent_id"] == aid:
            T.task_move(con, task["id"], "review", row["handle"], note=T.msg("note.finished"), session=row["session"])
    elif task["status"] == "doing" and task["agent_id"] == aid:
        T.task_move(con, task["id"], "review", row["handle"], note=T.msg("note.finished"), session=row["session"])
    return None


def session_start(con, inp):
    if inp.get("agent_id"):
        return None
    me = T.identity(con, inp)
    t = T.now()
    top = T.max_event(con)
    con.execute(
        "INSERT INTO agents(agent_id,session,handle,type,model,status,started,last_ts,tools,cursor) VALUES(?,?,?,?,?,?,?,?,0,?) "
        "ON CONFLICT(agent_id) DO UPDATE SET status='running', stopped=NULL, last_ts=excluded.last_ts",
        (me["agent_id"], me["session"], "lead", "team-lead", inp.get("model"), "running", t, t, top),
    )
    source = inp.get("source") or "startup"
    if source != "compact":
        T.emit(con, "session", "lead", T.msg("session.lead", source=source), session=me["session"], agent_id=me["agent_id"], actor_type="team-lead")
    con.execute("UPDATE agents SET tty=?, term=?, tab_title=NULL WHERE agent_id=?", (T.own_tty(), os.environ.get("TERM_PROGRAM"), me["agent_id"]))
    lead_tab(con, inp, "done")
    T.ensure_dashboard()
    return ctx("SessionStart", lead_brief(con))


def lead_tab(con, inp, state):
    session = inp.get("session_id")
    lid = T.lead_id(session)
    row = T.agent_row(con, lid)
    if not row:
        return
    if not row["tty"]:
        con.execute("UPDATE agents SET tty=?, term=? WHERE agent_id=?", (T.own_tty(), os.environ.get("TERM_PROGRAM"), lid))
    title = T.session_title(inp.get("transcript_path"))
    con.execute("UPDATE agents SET label=?, tab_title=? WHERE agent_id=?",
                (T.session_label(con, session, inp.get("cwd")), title, lid))


def lead_brief(con):
    if os.environ.get("TEAM_RITUAL"):
        return f"Team harness on. Ritual run: {os.environ['TEAM_RITUAL']}. Do only that ritual."
    lines = [f"Team harness on. Dashboard: {T.dashboard_url()} · CLI: {T.CLI} --help · protocol: {T.PROTOCOL}"]
    marks = ",".join("?" * len(T.OPEN_STATUSES))
    rows = con.execute(f"SELECT * FROM tasks WHERE status IN ({marks}) ORDER BY seq", T.OPEN_STATUSES).fetchall()
    if rows:
        lines.append("Open cards:")
        lines += [f"- {r['id']} [{r['status']}] {T.short(r['title'], 90)} — {r['owner'] or '-'}" for r in rows[:15]]
        if len(rows) > 15:
            lines.append(f"- … and {len(rows) - 15} more ({T.CLI} board)")
    due = rituals_due()
    if due:
        lines.append("Rituals due: " + "; ".join(due))
    return "\n".join(lines)


def rituals_due():
    lt = time.localtime()
    out = []
    if lt.tm_wday < 5 and lt.tm_hour >= 8 and not T.ritual_path("daily").exists():
        out.append("daily standup for today is not written yet (skill `daily`)")
    last = lambda k: max((p.stem for p in (T.RITUALS / k).glob("*.md")), default=None)
    back = 3 if lt.tm_wday == 0 else 1
    yday = time.strftime("%Y-%m-%d", time.localtime(time.time() - back * 86400))
    lr = last("reflect")
    if lr and lr < yday and lt.tm_wday < 5:
        out.append(f"reflection last ran {lr} (skill `reflect`)")
    lretro = last("retro")
    week_ago = time.strftime("%Y-%m-%d", time.localtime(time.time() - 7 * 86400))
    if not lretro or lretro < week_ago:
        out.append(f"weekly retro is due, last {lretro or 'never'} (skill `retro`)")
    lp = last("planning")
    if not lp or lp < week_ago:
        out.append(f"weekly planning is due, last {lp or 'never'} (skill `planning`)")
    return out


HANDBACK = re.compile(r'^\s*<agent-message from="([^"]+)">\s*\[Subagent hand-back\][^\n]*\n(.*?)(\n</agent-message>\s*$|$)', re.S)
ASK_HEAD = re.compile(r"^\W*(що від тебе|на тобі|від тебе|твій крок|що лишилось тобі)\b", re.I)
NEGATED = re.compile(r"нічого|не потрібно|не треба|не висить", re.I)
EN_HEAD = re.compile(r"^ {0,3}(?:#{1,6}\s+)?(?:\d{1,2}[.)]\s+|[-*•]\s+)?[*_]{0,3}\s*(what i need from you|your steps?)(?!\w)(?P<tail>.*)$", re.I)
HEAD_SUFFIX = re.compile(r"[*_]*\s*(?:\([^)]{1,24}\)|(?:later\s+today|пізніше\s+сьогодні|now|today|later|зараз|сьогодні|потім)(?!\w))?", re.I)
NOWQ = r"(?:зараз|наразі|поки(?:\s+що)?|right\s+now|for\s+now|at\s+the\s+moment|now)"
NEGW = r"(?:нічого|не\s+треба|не\s+потрібно|nothing|none|not\s+needed|no\s+action(?:\s+(?:needed|required))?)"
NEG = re.compile(r"(?:(?:зараз|поки(?:\s+що)?|наразі|від\s+тебе)\s+)?" + NEGW + r"(?!\w)", re.I)
NOW_NEG = re.compile(r"^\W*(?:" + NOWQ + r"\W+" + NEGW + r"|" + NEGW + r"\s+" + NOWQ + r")(?!\w)", re.I)
NEG_BREAK = re.compile(r"`!\s?\S|\?|(?<!\w)(?:but|except|just|але|крім|тільки)(?!\w)", re.I)
LEADS = (r"(?:пізніше|згодом|потім|після|коли|як|якщо|завтра|ввечері|зранку|у\s+(?:понеділок|вівторок|середу|четвер|п['’ʼ]?ятницю)|"
         r"later|after|once|when|if|tomorrow)")
LATER_CLAUSE = re.compile(r"[,;.]\s*(?:а\s+|and\s+)?" + LEADS + r"(?!\w)[^—–:?]{0,80}?\s*(?:—|–|\s-\s|:)\s*(?P<rest>\S.*)$|"
                          r"[,;.]\s*(?:once|when|after)\s[^,—–:]{1,80},\s*(?P<rest2>\S.*)$", re.I)
ASKY = re.compile(r"\?|`!\s|^!\s|^(?:продуктове|product)\b|^" + LEADS + r"(?!\w)\W*\w+", re.I)
HEAD_FORM = re.compile(r"^\W*(?:що від тебе|на тобі|від тебе|твій крок|що лишилось тобі)[*_\s]*(?::|$)", re.I)
BULLET = re.compile(r"^\s*(?:(?:[-*•—–]|\d{1,2}[.)])(?:\s+|$))+")
SECTION = re.compile(r"рішення|ідеї|перевір|результат|що є|рев'ю|ризики|далі|\bdecisions?\b|\bideas\b|\bcheck|\bresults?\b|\breview\b|\brisks\b|\bnext\b", re.I)
FULL_SECTION = re.compile(r"^[\W_]*(?:статус|status|примітк[аи]?|notes?)[\W_]*$", re.I)
SUBHEAD = re.compile(r"^\s{0,3}(#{1,6}\s+.*|\*\*[^*]+\*\*\s*:?|__[^_]+__\s*:?)\s*$")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
BOLD_START = re.compile(r"^\s*(?:\*\*|__)")
GROUP = re.compile(r"^[*_\s]*(?P<label>(?:пізніше|later)\s+(?:сьогодні|today)|(?:(?:а|на)\s+)?зараз|сьогодні|терміново|до\s+\d{1,2}[:.]\d{2}|"
                   r"today|urgent|right\s+now|asap|пізніше|потім|згодом|now|later)[*_]*\s*(?:(?:[:—–]|\s-\s)[*_\s]*(?P<rest>.*))?$", re.I)
LATER = re.compile(r"пізніше|потім|згодом|later", re.I)
NOW_PLAIN = re.compile(r"зараз|now", re.I)
NUMBERED = re.compile(r"^\s*\d{1,2}[.)]\s")
HEAD_MARK = re.compile(r"^\s{0,3}#{1,6}\s+")
LATER_FROM = re.compile(r"^[*_\s]*(?:(?:пізніше|потім|згодом)\s+від\s+тебе|later\s+from\s+you)(?!\w)", re.I)
HEAD_LATER = re.compile(r"^\W*(?:що від тебе|від тебе|на тобі|твій крок|what i need from you|your steps?)[*_\s]*(?:пізніше|потім|згодом|later)(?!\w)(?!\s+(?:сьогодні|today))", re.I)
USER_NOTIFY = {"permission_prompt", "elicitation_dialog"}
DRAFT_ITEM = re.compile(r"(?<!\w)(?:відправ(?:и|те)?|надішли(?:те)?|send)\s+(?:\S+\s+){0,2}?(?:чернетк\w*|drafts?)(?!\w)", re.I)
WAIT_WHO = r"(?P<who>[A-ZА-ЯІЇЄҐ][\w'’-]*)"
COLLEAGUE_WAIT = [
    re.compile(r"(?<!\w)(?i:чека\w*)\s+(?:(?i:на)\s+)?(?i:відповід\w*)\s+(?:(?i:від)\s+)?" + WAIT_WHO),
    re.compile(r"(?<!\w)" + WAIT_WHO + r"\s+(?:(?i:ще|досі|поки)\s+)?(?i:не)\s+(?i:відповів\w*)"),
    re.compile(r"(?<!\w)(?i:waiting\s+(?:for|on))\s+" + WAIT_WHO + r"(?:['’]s)?\s+(?i:reply|answer|response)"),
    re.compile(r"(?<!\w)(?i:waiting\s+for\s+(?:an?\s+|the\s+)?(?:reply|answer|response)\s+from)\s+" + WAIT_WHO),
    re.compile(r"(?<!\w)" + WAIT_WHO + r"\s+(?i:has\s+not|hasn['’]t)\s+(?i:replied|answered)"),
]
NOT_COLLEAGUE = {"codex", "claude", "ci", "reviewer", "рев'юер", "рев’юер", "агент", "інженер", "ти", "you", "i", "я", "lead", "лід", "ніхто",
                 "nobody", "сервер", "server", "github", "gitlab", "jira", "slack", "dependabot", "vault", "opus", "sonnet", "haiku", "fable",
                 "бот", "bot", "api"}
ITEM_CLOSED = re.compile(r"(?i)(?:від\s+тебе\s+(?:нічого|не\s+треба|не\s+потрібно)|нічого\s+(?:не\s+треба\s+|не\s+потрібно\s+)?від\s+тебе|"
                         r"nothing\s+(?:is\s+)?(?:needed\s+)?from\s+you|no\s+action\s+(?:is\s+)?needed\s+from\s+you)")
WAKE_TOOLS = ("ScheduleWakeup", "CronCreate")
WAIT_NEGATED = re.compile(r"(?i)(?:(?<!\w)(?:no\s+longer|not|не)|n['’]t)\s+$")
JOB_LIFE = 7 * 86400
JOB_ID = re.compile(r"\bjob ([0-9a-f]{6,})\b")
DONE_WORDS = re.compile(r"(?<!\w)(?<!не )(?<!not )(?:зробив|зробила|апрувнув|апрувнула|апрувед|відправив|відправила|залогінився|залогінилась|запустив|запустила|видалив|видалила|додав|додала|готово|done|approved|sent)(?!\w)", re.I)
SENTENCE_END = re.compile(r"[.!?\n]")


def short_label(text):
    core = text.strip().rstrip("*_ \t")
    head = core[:-1].rstrip("*_") if core.endswith(":") else ""
    words = head.split()
    return bool(head) and not head[-1].isspace() and 0 < len(words) <= 4 and bool(words[0].lstrip("*_"))


def load_data(raw):
    try:
        d = json.loads(raw or "{}")
    except ValueError:
        return {}
    return d if isinstance(d, dict) else {}


def fill_stop(con, a, e, body):
    data = load_data(e["data"])
    data["result"] = body[:2000]
    if a["type"] in ("reviewer", "codex"):
        data["verdict"] = parse_verdict(body)
    summary = T.short(first_line(body), 300)
    con.execute("UPDATE events SET text=?, data=? WHERE id=?", (summary, json.dumps(data, ensure_ascii=False), e["id"]))
    con.execute("UPDATE agents SET result=COALESCE(NULLIF(result,''), ?) WHERE agent_id=?", (body[:4000], a["agent_id"]))
    T.emit(con, "report", a["handle"], summary, session=a["session"], agent_id=a["agent_id"], actor_type=a["type"], target="lead",
           task=a["task"], data={"backfill": True, "stop_id": e["id"], "result": body[:2000], "verdict": data.get("verdict")})


def backfill_report(con, session, prompt):
    m = HANDBACK.match(prompt)
    if not m:
        return
    who, body = m.group(1), m.group(2)
    body = "\n".join(line[2:] if line.startswith("  ") else line for line in body.splitlines())
    body = body.strip()
    if not body:
        return
    cands = con.execute("SELECT * FROM agents WHERE session=? AND (agent_id=? OR handle=? OR name=?)", (session, who, who, who)).fetchall()
    exact = [c for c in cands if c["agent_id"] == who]
    cands = exact or cands
    if len(cands) != 1:
        return
    a = cands[0]
    e = con.execute("SELECT * FROM events WHERE agent_id=? AND kind='stop' ORDER BY id DESC LIMIT 1", (a["agent_id"],)).fetchone()
    if not e or (e["text"] or "").strip() or load_data(e["data"]).get("result"):
        return
    fill_stop(con, a, e, body)


def done_said(prompt):
    for m in DONE_WORDS.finditer(prompt):
        end = SENTENCE_END.search(prompt, m.end())
        if not end or end.group(0) != "?":
            return True
    return False


def done_note(con, me, prompt):
    if not done_said(prompt[:2000]):
        return None
    asks = T.open_asks(con, me["session"])
    if not asks:
        return None
    lines = [T.ask_line(a) for a in asks[:12]]
    if len(asks) > 12:
        lines.append(f"- … and {len(asks) - 12} more: {T.CLI} needs")
    return ("Open-asks reminder: the user reports a finished step. These «Потрібен ти» items are open now (asks of this session and "
            "waiting_user cards):\n" + "\n".join(lines) + "\nClose each item the user answered before new work: move its card with "
            f"`{T.CLI} task done|todo T-n`, close an open item with `{T.CLI} needs close <id>`, and leave answered asks out of the next "
            f"«Що від тебе» block. Check the list again with `{T.CLI} needs`.")


def prompt_submit(con, inp):
    me = T.identity(con, inp)
    ensure_row(con, me, inp)
    con.execute("UPDATE agents SET status='running', last_ts=? WHERE agent_id=?", (T.now(), me["agent_id"]))
    prompt = inp.get("prompt") or ""
    backfill_report(con, me["session"], prompt)
    user = bool(prompt.strip()) and not prompt.lstrip().startswith("<")
    if me["lead"] and user:
        T.fail_open(con, me, migrate_asks, None, (None, [], []), gate="asks")
    notes = [T.fail_open(con, me, done_note, prompt, gate="asks")] if me["lead"] and user else []
    notes += [T.fail_open(con, me, card_notes, gate="asks")] if me["lead"] else []
    if user:
        T.emit(con, "request", "user", prompt[:1500], session=me["session"], target="lead", task=T.task_ref(prompt[:300]))
    if me["lead"]:
        lead_tab(con, inp, "work")
    T.fail_open(con, me, check_lost, gate="dm")
    notes.append(inbox(con, me))
    notes = [n for n in notes if n]
    return ctx("UserPromptSubmit", "\n".join(notes)) if notes else None


def en_heading(line):
    m = EN_HEAD.match(line)
    if not m:
        return None
    t = m.group("tail")
    t = t[HEAD_SUFFIX.match(t).end():].lstrip(" *_")
    if not t or (t[0] == "." and not t[1:].strip(" *_")):
        return ""
    if t[0] in "—–" or (t[0] == "-" and t[1:2] in ("", " ")):
        return t[1:].strip(" *_")
    colon = re.search(r"(?<!\d):(?=\s|\*|_|$)", re.sub(r"`[^`]*`", lambda m: "x" * len(m.group(0)), t))
    if not colon:
        return None
    before = t[:colon.start()].strip(" *_")
    if before and (len(before.split()) > 3 or re.match(r"(?:is|are|was|were)\b", before, re.I) or NEG.search(before)):
        return None
    return t[colon.end():].strip(" *_")


def heading(line):
    if re.match(r"^(?: {4}|\t)|^\s*>", line):
        return None
    rest = en_heading(line)
    if rest is not None:
        return rest, False
    if ASK_HEAD.match(line):
        rest = re.sub(r"^\W*\w[\w\s]*?\b(тебе|тобі|крок)\b\W*", "", line, flags=re.I).strip(" *:")
        return rest, not HEAD_FORM.match(line) and bool(NEGATED.search(line))
    return None


def negated(item):
    text = BULLET.sub("", item.strip()).strip(" *_`.")
    if not text.strip("—–- "):
        return True
    m = NEG.match(text)
    return bool(m) and not NEG_BREAK.search(text[m.end():])


def fence_end(lines, j, mark):
    k = j + 1
    while k < len(lines):
        m = FENCE.match(lines[k])
        if m and m.group(1)[0] == mark[0] and len(m.group(1)) >= len(mark) and not m.group(2).strip():
            break
        k += 1
    return k


def add_item(items, nows, text, later):
    items.append(text)
    if not later:
        nows.append(text)


def clause_later(clause):
    m = re.match(r"[,;.]\s*(?:а\s+|and\s+)?(\w+)(?:\s+(\w+))?", clause.group(0), re.I)
    return bool(m and LATER.fullmatch(m.group(1)) and (m.group(2) or "").lower() not in ("сьогодні", "today"))


def pure_label(text):
    g = GROUP.match(text.strip(" *_"))
    if not g or (g.group("rest") or "").strip(" *_"):
        return None
    return bool(LATER.fullmatch(g.group("label")))


def answer(text, items, nows, later=False):
    text = text.strip(" *_")
    if not text:
        return "open"
    if LATER_FROM.match(text):
        add_item(items, nows, text, True)
        return "open"
    g = GROUP.match(text)
    if g:
        rest = (g.group("rest") or "").strip(" *_")
        label_later = bool(LATER.fullmatch(g.group("label")))
        if rest and not negated(rest):
            add_item(items, nows, rest, label_later)
            return "open"
        if label_later:
            return "open"
        return "wait" if rest else "open"
    if NOW_NEG.match(text):
        clause = LATER_CLAUSE.search(text)
        rest = clause and (clause.group("rest") or clause.group("rest2"))
        if rest and not negated(rest):
            add_item(items, nows, rest, clause_later(clause))
            return "open"
        return "wait"
    if negated(text):
        return "stop"
    add_item(items, nows, text, later)
    return "open"


def ask_block(lines, i, rest, line_negated):
    block, items, nows = [lines[i]], [], []
    later = bool(HEAD_LATER.match(lines[i]))
    state = "open"
    if rest:
        state = answer(rest, items, nows, later)
        label = pure_label(rest)
        later = later if label is None else label
    elif line_negated:
        state = "stop"
    if line_negated and state == "open" and items and not (NOW_NEG.match(rest) or GROUP.match(rest)):
        return None
    if state == "stop":
        return None
    j, seen_list, blank, later_list, since = i + 1, False, False, False, 0
    while j < len(lines) and j < i + 40:
        nxt = lines[j]
        fm = FENCE.match(nxt)
        if fm:
            k = fence_end(lines, j, fm.group(1))
            block += lines[j:k + 1]
            for c in lines[j + 1:k]:
                if c.strip():
                    add_item(items, nows, c, later)
            j, blank = k + 1, False
            state = "open" if state == "wait" else state
            continue
        if not nxt.strip():
            blank = True
            j += 1
            continue
        if SUBHEAD.match(nxt):
            later_list = False
            bare = HEAD_MARK.sub("", nxt)
            label = GROUP.match(bare)
            if (SECTION.search(nxt) or FULL_SECTION.match(bare)) and not label:
                break
            if label:
                later = bool(LATER.fullmatch(label.group("label")))
                before = len(items)
                result = answer(bare, items, nows, later)
                if result == "wait" and not items:
                    state = "wait"
                elif later or len(items) > before:
                    state = "open"
                if not later:
                    seen_list, blank, since = False, False, len(items)
            elif later and len(bare.strip(" *_:").split()) <= 4:
                later, seen_list, blank, since = False, False, False, len(items)
            elif short_label(nxt):
                state, later = "open", False
            block.append(nxt)
            j += 1
            continue
        text = BULLET.sub("", nxt).strip()
        is_list = bool(BULLET.match(nxt)) or nxt.startswith(("  ", "\t")) and seen_list
        g = GROUP.match(text)
        if state == "wait" and g and NOW_PLAIN.fullmatch(g.group("label")):
            later = False
            j += 1
            continue
        if g or (state == "wait" and short_label(text)):
            later_list = False
            if g:
                before = len(items)
                result = answer(text, items, nows, later)
                if result == "wait" and not items and not is_list:
                    state = "wait"
                elif LATER.fullmatch(g.group("label")) or len(items) > before:
                    state = "open"
                label = pure_label(text)
                later = later if label is None else label
            else:
                state, later = "open", False
            block.append(nxt)
            fresh = g and not is_list and not LATER.fullmatch(g.group("label"))
            seen_list, blank = (False if fresh else seen_list or is_list), False
            since = len(items) if fresh else since
            j += 1
            continue
        if state == "wait":
            if is_list or ASKY.search(text):
                block.append(nxt)
                add_item(items, nows, nxt, later)
                seen_list = seen_list or is_list
            j += 1
            continue
        if later and not is_list and short_label(text) and not SECTION.search(text):
            if FULL_SECTION.match(text):
                break
            later, seen_list, blank, later_list, since = False, False, False, False, len(items)
            block.append(nxt)
            j += 1
            continue
        if not is_list and seen_list and not blank and not short_label(text) and not FULL_SECTION.match(text) and heading(nxt) is None:
            block.append(nxt)
            j += 1
            continue
        if not is_list and (seen_list or (blank and len(items) > since)):
            break
        if not is_list and not items:
            result = answer(text, items, nows, later)
            if result == "stop":
                return None
            block.append(nxt)
            state, blank = result, False
            j += 1
            continue
        if later and blank and later_list and NUMBERED.match(nxt):
            later = False
        block.append(nxt)
        add_item(items, nows, nxt, later)
        later_list = later and is_list
        seen_list = seen_list or bool(BULLET.match(nxt))
        blank = False
        j += 1
    if nows and not all(negated(x) for x in nows):
        return "\n".join(block).strip(), [x for x in nows if not negated(x)], [x for x in items if x not in nows or negated(x)]
    return None


def user_asks(text):
    return ask_parts(text)[0]


def ask_parts(text):
    return ask_split(text)[:2]


def ask_split(text):
    lines = (text or "").splitlines()
    fence = None
    for i, line in enumerate(lines):
        fm = FENCE.match(line)
        if fence:
            if fm and fm.group(1)[0] == fence[0] and len(fm.group(1)) >= len(fence) and not fm.group(2).strip():
                fence = None
            continue
        if fm:
            fence = fm.group(1)
            continue
        head = heading(line)
        if head is None:
            continue
        got = ask_block(lines, i, *head)
        if got:
            return got
    return None, [], []


def unfenced_lines(text):
    fence = None
    for line in (text or "").splitlines():
        fm = FENCE.match(line)
        if fence:
            if fm and fm.group(1)[0] == fence[0] and len(fm.group(1)) >= len(fence) and not fm.group(2).strip():
                fence = None
            continue
        if fm:
            fence = fm.group(1)
            continue
        yield line


def colleague_wait(text):
    for line in unfenced_lines(text):
        for rx in COLLEAGUE_WAIT:
            for m in rx.finditer(line):
                if WAIT_NEGATED.search(line[:m.start()]):
                    continue
                who = re.sub(r"['’]s$", "", m.group("who")).casefold()
                parts = [w for w in re.split(r"[-–]", who) if w]
                if not any(w in NOT_COLLEAGUE or any(len(n) > 3 and w.startswith(n) for n in NOT_COLLEAGUE) for w in parts) \
                        and not any(ch.isdigit() for ch in who):
                    return m.group(0)
    return None


def last_turn_end(con, lid):
    return con.execute("SELECT COALESCE(MAX(id),0) FROM events WHERE kind='tool' AND target='Stop' AND agent_id=?", (lid,)).fetchone()[0]


def result_text(content):
    if isinstance(content, list):
        return "\n".join(str(b.get("text") or "") for b in content if isinstance(b, dict))
    return str(content or "")


def wake_log(path):
    if not path:
        return None
    try:
        with open(path, errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return None
    uses, results = {}, {}
    for line in lines:
        if not (('"tool_use"' in line and any(f'"{n}"' in line for n in WAKE_TOOLS + ("CronDelete",))) or
                ('"tool_result"' in line and any(i in line for i in uses))):
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        content = (rec.get("message") or {}).get("content") if isinstance(rec, dict) else None
        for b in content if isinstance(content, list) else []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use" and b.get("name") in WAKE_TOOLS + ("CronDelete",) and b.get("id"):
                uses[b["id"]] = (b["name"], b.get("input") if isinstance(b.get("input"), dict) else {})
            elif b.get("type") == "tool_result" and b.get("tool_use_id") in uses:
                results[b["tool_use_id"]] = (bool(b.get("is_error")), result_text(b.get("content")), record_time(rec))
    return uses, results


def record_time(rec):
    try:
        return datetime.fromisoformat(str(rec.get("timestamp")).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def woken_by_log(con, lid, log):
    uses, results = log
    ok = {i: text for i, (error, text, _) in results.items() if not error}
    cancelled = {str(uses[i][1].get("id")) for i in ok if uses[i][0] == "CronDelete"}

    def alive(i):
        job = JOB_ID.search(ok[i]) if uses[i][0] == "CronCreate" else None
        return not job or job.group(1) not in cancelled

    marks = ",".join("?" * len(WAKE_TOOLS))
    turn = [load_data(r["data"]).get("tool_use_id") for r in con.execute(
        f"SELECT data FROM events WHERE id>? AND kind='tool' AND agent_id=? AND target IN ({marks})", (last_turn_end(con, lid), lid, *WAKE_TOOLS))]
    if any(i not in results or (i in ok and alive(i)) for i in turn):
        return True
    return any(uses[i][0] == "CronCreate" and "recurring" in ok[i].lower() and alive(i) and (results[i][2] or T.now()) > T.now() - JOB_LIFE
               for i in ok)


def woken(con, lid, path=None):
    log = wake_log(path)
    if log is not None:
        return woken_by_log(con, lid, log)
    marks = ",".join("?" * len(WAKE_TOOLS))
    if con.execute(f"SELECT 1 FROM events WHERE id>? AND kind='tool' AND agent_id=? AND target IN ({marks}) LIMIT 1",
                   (last_turn_end(con, lid), lid, *WAKE_TOOLS)).fetchone():
        return True
    return bool(con.execute("SELECT 1 FROM events WHERE kind='tool' AND agent_id=? AND target='CronCreate' AND text LIKE '%recurring' LIMIT 1",
                            (lid,)).fetchone())


def wake_due(con, me, text, ask, path=None):
    draft = ask and any(not WAIT_NEGATED.search(ask[:m.start()]) for m in DRAFT_ITEM.finditer(ask))
    what = (["«відправ чернетку»"] if draft else []) + [f"«{w}»" for w in [colleague_wait(text)] if w]
    if not what or woken(con, me["agent_id"], path):
        return None
    return " + ".join(what)


def carried_ask(con, me):
    r = con.execute("SELECT data FROM events WHERE id>? AND kind='guard' AND agent_id=? AND json_valid(data) AND json_extract(data,'$.gate') IN ('wakeup','bounce') "
                    "AND json_extract(data,'$.ask') IS NOT NULL ORDER BY id DESC LIMIT 1", (last_turn_end(con, me["agent_id"]), me["agent_id"])).fetchone()
    return load_data(r["data"]).get("ask") if r else None


def wake_text(what):
    return (f"Team harness: this turn ends with {what} and no wake-up. Set one now: CronCreate (one run in about 10 minutes, "
            f"or every 10 minutes while the answer is open) or ScheduleWakeup. Then end the turn with one short line. "
            f"The «Що від тебе» item stays open.")


def stop(con, inp):
    if inp.get("agent_id"):
        return None
    session = inp.get("session_id")
    lid = T.lead_id(session)
    me = T.identity(con, inp)
    T.fail_open(con, me, check_lost, gate="dm")
    text = inp.get("last_assistant_message") or T.last_reply(inp.get("transcript_path"))
    ask = own = user_asks(text)
    if inp.get("stop_hook_active") and not ask and not ITEM_CLOSED.search(text or "") and not any(heading(l) for l in unfenced_lines(text)):
        ask = T.fail_open(con, me, carried_ask, gate="wakeup")
    parts = ask_split(ask) if ask else (None, [], [])
    T.fail_open(con, me, migrate_asks, ask, parts, bool(inp.get("stop_hook_active") and not own), gate="asks")
    bounces = None if inp.get("stop_hook_active") else T.fail_open(con, me, unread_bounce, gate="dm")
    if bounces:
        box = T.fail_open(con, me, inbox, gate="dm") or ""
        shown = [r["text"] for r in bounces if f"#{r['id']}]" not in box]
        box = "\n\n".join(x for x in shown + [box] if x)
        AFTER.extend(f"bounceshown:{r['id']}" for r in bounces)
        if box:
            T.emit(con, "guard", "lead", T.msg("guard.bounce"), session=session, agent_id=lid, actor_type="team-lead",
                   data={"gate": "bounce", "ask": ask})
            if ask:
                T.emit(con, "needs_user", "lead", T.short(ask, 300), session=session, agent_id=lid, actor_type="team-lead",
                       data={"message": ask[:1500], "type": "lead_ask", "tracked": False})
            return {"decision": "block", "reason": box}
    if not inp.get("stop_hook_active") and not os.environ.get("TEAM_RITUAL"):
        what = T.fail_open(con, me, wake_due, text, ask, inp.get("transcript_path"), gate="wakeup")
        if what:
            T.emit(con, "guard", "lead", T.msg("guard.wakeup", what=what), session=session, agent_id=lid, actor_type="team-lead",
                   data={"gate": "wakeup", "what": what, "ask": ask})
            if ask:
                T.emit(con, "needs_user", "lead", T.short(ask, 300), session=session, agent_id=lid, actor_type="team-lead",
                       data={"message": ask[:1500], "type": "lead_ask", "tracked": False})
            return {"decision": "block", "reason": wake_text(what)}
    con.execute("UPDATE agents SET status='idle', last_ts=? WHERE agent_id=?", (T.now(), lid))
    T.emit(con, "tool", "lead", T.msg("turn.end"), session=session, agent_id=lid, actor_type="team-lead", target="Stop")
    ask = "\n\n".join(x for x in [ask, T.fail_open(con, me, track_items, ask or "", parts[1], parts[2], gate="asks")] if x)
    if ask:
        T.emit(con, "needs_user", "lead", T.short(ask, 300), session=session, agent_id=lid, actor_type="team-lead",
               data={"message": ask[:1500], "type": "lead_ask", "tracked": True})
    lead_tab(con, inp, "ask" if ask else "done")
    return None


def migrate_asks(con, me, ask, parts, active=False):
    skip = {T.ask_key(i) for i in block_items(ask, parts[1], parts[2])} if ask else set()
    for a in T.open_asks(con, me["session"]):
        if a["kind"] != "ask" or a["type"] != "lead_ask":
            continue
        r = con.execute("SELECT data FROM events WHERE id=?", (int(a["id"].lstrip("#")),)).fetchone()
        data = load_data(r["data"] if r else None)
        if (active and data.get("tracked") is False) or not T.once(con, f"askmig:{a['id']}"):
            continue
        text, nows, laters = ask_split(data.get("message") or "")
        known = {i["key"] for i in T.open_items(con, me["session"])} | set(skip)
        for item in block_items(text or "", nows, laters):
            if T.ask_key(item) and T.ask_key(item) not in known:
                known.add(T.ask_key(item))
                T.emit(con, "ask_item", "lead", T.item_text(item), session=me["session"], agent_id=me["agent_id"], actor_type="team-lead",
                       data={"blocks": 1})


ITEM_BLOCKS = 10
ITEM_AGE = 24 * 3600
ITEM_EXPIRY = 48 * 3600
ITEM_SHOWN = 7


def block_items(ask, nows, laters=()):
    if not ask or not nows:
        return []
    groups = block_groups(ask)
    if groups is None:
        return [ask]
    wanted = [n.strip(" *_") for n in nows if n.strip(" *_")]
    later = [n.strip(" *_") for n in laters if n.strip(" *_")]
    items = ["\n".join(g) for g in groups if any(n in x for x in g for n in wanted) or not any(n in x for x in g for n in later)]
    return items or [ask]


def block_groups(ask):
    lines = ask.splitlines()
    head = heading(lines[0])
    rest = head[0] if head and head[0].strip(" *_:") else ""
    if rest:
        line = lines[0]
        at = line.rfind(rest)
        if at < 0:
            return None
        cut = at
        while cut > 0 and not line[cut - 1].isalnum() and line[cut - 1] not in ":—–-":
            cut -= 1
        close = cut
        while close < at and line[close] in "*_":
            close += 1
        if close > cut and close < len(line) and line[close] in " \t":
            cut = close
        while cut < len(line) and line[cut] in " \t":
            cut += 1
        rest = line[cut:]
    groups = [[rest]] if rest else []
    fence, gap, base, label = None, False, None, False
    for line in lines[1:]:
        if not line.strip():
            gap = gap or not fence
            continue
        fm = FENCE.match(line)
        if fence:
            groups[-1].append(line)
            if fm and fm.group(1)[0] == fence[0] and len(fm.group(1)) >= len(fence) and not fm.group(2).strip():
                fence = None
            continue
        if fm:
            fence = fm.group(1)
            if groups:
                groups[-1].append(line)
            else:
                groups.append([line])
            gap = label = False
            continue
        ind = len(line) - len(line.lstrip())
        mark = BULLET.match(BOLD_START.sub("", line))
        is_label = not mark and bool(SUBHEAD.match(line) or pure_label(line) is not None or short_label(line))
        if groups and (label or not ((base is None or ind <= base) and (mark or gap or is_label))):
            groups[-1].append(line)
        else:
            groups.append([line])
            base = ind if mark and base is None else base
        label, gap = is_label, False
    if [x for g in groups for x in g] != [x for x in [rest] + lines[1:] if x.strip()]:
        return None
    return groups


def track_items(con, me, ask, nows, laters=()):
    known = {i["key"]: i for i in T.open_items(con, me["session"])}
    carded = {T.norm(r["text"]) for r in con.execute(
        "SELECT e.text FROM events e JOIN tasks t ON t.id=json_extract(e.data,'$.card') WHERE e.kind='ask_close' AND e.session IS ? "
        "AND t.status='waiting_user'", (me["session"],))}
    now_keys = []
    for line in block_items(ask, nows, laters):
        key = T.ask_key(line)
        if not key or key in now_keys or key in carded:
            continue
        now_keys.append(key)
        if key in known:
            con.execute("UPDATE events SET data=json_set(COALESCE(data,'{}'), '$.blocks', COALESCE(json_extract(data,'$.blocks'),1)+1) WHERE id=?",
                        (known[key]["id"],))
        else:
            T.emit(con, "ask_item", "lead", T.item_text(line), session=me["session"], agent_id=me["agent_id"], actor_type="team-lead",
                   data={"blocks": 1})
    carried = []
    for item in T.open_items(con, me["session"]):
        age = T.now() - item["ts"]
        if item["blocks"] > ITEM_BLOCKS or (item["blocks"] >= 2 and age > ITEM_AGE):
            item_card(con, me, item)
        elif item["blocks"] == 1 and age > ITEM_EXPIRY:
            T.emit(con, "ask_close", "lead", item["text"], session=me["session"], agent_id=me["agent_id"], actor_type="team-lead",
                   data={"item": item["id"], "expired": True})
        elif item["key"] not in now_keys:
            carried.append(T.msg("items.carried_line", text=item["text"], at=hhmm(item["ts"])))
    if not carried:
        return None
    carried.reverse()
    more = [T.msg("items.more", n=len(carried) - ITEM_SHOWN, cli=T.CLI)] if len(carried) > ITEM_SHOWN else []
    return T.msg("items.carried") + "\n" + "\n".join(carried[:ITEM_SHOWN] + more)


def item_card(con, me, item):
    if not T.once(con, f"askcard:{item['id']}"):
        return
    hours = round((T.now() - item["ts"]) / 3600, 1)
    tid = T.task_add(con, T.msg("items.card_title", text=T.short(item["text"], 90)), "lead", status="waiting_user", session=me["session"],
                     note=T.msg("items.card_note", at=time.strftime("%d.%m %H:%M", time.localtime(item["ts"])), blocks=item["blocks"], hours=hours,
                                text=T.short(item["text"], 1500)))
    T.emit(con, "ask_close", "lead", item["text"], session=me["session"], agent_id=me["agent_id"], actor_type="team-lead",
           data={"item": item["id"], "card": tid, "blocks": item["blocks"], "hours": hours})


def card_notes(con, me):
    lines = []
    for r in con.execute("SELECT * FROM events WHERE kind='ask_close' AND session IS ? AND json_valid(data) AND json_extract(data,'$.card') IS NOT NULL "
                         "ORDER BY id", (me["session"],)):
        d = load_data(r["data"])
        if seen_key(con, f"askcardnote:{r['id']}"):
            continue
        AFTER.append(f"askcardnote:{r['id']}")
        lines.append(T.msg("items.card_moved", text=T.short(r["text"], 120), blocks=d.get("blocks"), hours=d.get("hours"), card=d.get("card"), cli=T.CLI))
    return "\n".join(lines) or None


def session_end(con, inp):
    if inp.get("agent_id"):
        return None
    session = inp.get("session_id")
    t = T.now()
    con.execute("UPDATE agents SET status='ended', stopped=? WHERE session=? AND status IN ('running','idle')", (t, session))
    con.execute("DELETE FROM claims WHERE session=?", (session,))
    T.fail_open(con, T.identity(con, inp), bounced, gate="dm")
    lead_tab(con, inp, "end")
    T.emit(con, "session", "lead", T.msg("session.ended", reason=inp.get("reason") or "").strip(), session=session,
           agent_id=T.lead_id(session), actor_type="team-lead", data={"ended": True})
    return None


def notification(con, inp):
    me = T.identity(con, inp)
    T.fail_open(con, me, check_lost, gate="dm")
    if inp.get("notification_type") not in USER_NOTIFY:
        return None
    if inp.get("notification_type") == "permission_prompt":
        lead_tab(con, inp, "perm")
    msg = inp.get("message") or ""
    T.emit(con, "needs_user", me["handle"], T.short(msg, 300), session=me["session"], agent_id=me["agent_id"], actor_type=me["type"],
           task=me.get("task"), data={"message": msg, "type": inp.get("notification_type")})
    return None


HANDLERS = {
    "PreToolUse": pre_tool,
    "SubagentStart": subagent_start,
    "SubagentStop": subagent_stop,
    "SessionStart": session_start,
    "UserPromptSubmit": prompt_submit,
    "Stop": stop,
    "SessionEnd": session_end,
    "Notification": notification,
}


def main():
    raw = sys.stdin.read()
    try:
        inp = json.loads(raw)
    except Exception:
        return
    if (T.STATE / "debug").exists():
        with open(T.STATE / "raw.jsonl", "a") as f:
            f.write(raw.strip() + "\n")
    handler = HANDLERS.get(inp.get("hook_event_name"))
    if not handler:
        return
    con = T.connect()
    PENDING.clear()
    AFTER.clear()
    try:
        out = handler(con, inp)
        if out:
            sys.stdout.write(json.dumps(out))
            sys.stdout.flush()
        settle(con)
    finally:
        con.close()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        try:
            T.STATE.mkdir(parents=True, exist_ok=True)
            with open(T.STATE / "hook-errors.log", "a") as f:
                f.write(time.strftime("%F %T ") + traceback.format_exc() + "\n")
        except Exception:
            pass
    sys.exit(0)
