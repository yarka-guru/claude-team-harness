import os
import platform
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STUB = """#!/bin/bash
echo "$*" >> "$STUB_LOG"
model=""
while [[ $# -gt 0 ]]; do [[ "$1" == --model ]] && model="$2"; shift; done
case "${STUB_MODE}:${model}" in
  limit:opus) echo "ritual done"; exit 0 ;;
  limit:*|always:*) echo "You've hit your Sonnet limit · resets 9pm (UTC). Switch to another model."; exit 1 ;;
  auth:*) echo "Failed to authenticate: this login reached its time limit and cannot be renewed."; exit 1 ;;
  quiet:*) echo "Note: You've hit your limit before, all fine now."; exit 0 ;;
  notelimit:*) mkdir -p "$(dirname "$NOTE")"; echo done > "$NOTE"; echo "You've hit your Sonnet limit · resets 9pm."; exit 1 ;;
esac
"""
MKDIR = """#!/bin/bash
/bin/mkdir -p "$(dirname "$NOTE")"
echo done > "$NOTE"
exec /bin/mkdir "$@"
"""


@unittest.skipUnless(platform.system() == "Darwin" and Path("/usr/bin/lockf").exists(), "run-ritual.sh uses macOS lockf")
class RitualRetryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        sched = base / "ws" / ".claude" / "team" / "schedule"
        self.base = base
        self.note = base / "ws" / ".claude" / "team" / "rituals" / "reflect" / f"{time.strftime('%Y-%m-%d')}.md"
        sched.mkdir(parents=True)
        self.script = sched / "run-ritual.sh"
        shutil.copy(ROOT / "schedule" / "run-ritual.sh", self.script)
        self.script.chmod(0o755)
        self.stub = base / "claude"
        self.stub.write_text(STUB)
        self.stub.chmod(0o755)
        self.log = base / "calls.log"
        (base / "home").mkdir()
        self.env = {k: v for k, v in os.environ.items() if k not in ("ZDOTDIR", "TEAM_RITUAL")}
        self.env.update(HOME=str(base / "home"), CLAUDE_BIN=str(self.stub), STUB_LOG=str(self.log), NOTE=str(self.note))

    def tearDown(self):
        self.tmp.cleanup()

    def run_ritual(self, mode, model="sonnet", shell=(), **env):
        hour = str(int(time.strftime("%H")))
        r = subprocess.run([*shell, str(self.script), "reflect", model, "high", "5", hour], capture_output=True, text=True,
                           env=dict(self.env, STUB_MODE=mode, **env), timeout=60)
        calls = self.log.read_text().splitlines() if self.log.exists() else []
        return r, calls

    def test_limit_retries_once_with_opus(self):
        r, calls = self.run_ritual("limit")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(calls), 2)
        self.assertIn("--model sonnet", calls[0])
        self.assertIn("--model opus", calls[1])
        self.assertIn("You've hit your Sonnet limit", r.stdout)
        self.assertIn("retry: sonnet hit its usage limit", r.stdout)
        self.assertIn("ritual done", r.stdout)

    def test_second_limit_is_not_retried(self):
        r, calls = self.run_ritual("always")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(len(calls), 2)

    def test_no_retry_when_the_first_run_wrote_the_note(self):
        r, calls = self.run_ritual("notelimit")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("retry:", r.stdout)
        self.assertIn("already exists", r.stdout)

    def test_due_check_after_the_lock(self):
        stubs = self.base / "stubs"
        stubs.mkdir()
        (stubs / "mkdir").write_text(MKDIR)
        (stubs / "mkdir").chmod(0o755)
        r, calls = self.run_ritual("limit", shell=("/bin/zsh",), PATH=f"{stubs}:{os.environ['PATH']}")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(calls, [])
        self.assertIn("already exists", r.stdout)

    def test_other_failures_and_opus_are_not_retried(self):
        for mode, model, rc in [("auth", "sonnet", 1), ("quiet", "sonnet", 0), ("always", "opus", 1)]:
            with self.subTest(mode=mode, model=model):
                self.log.unlink(missing_ok=True)
                r, calls = self.run_ritual(mode, model)
                self.assertEqual(r.returncode, rc, r.stdout)
                self.assertEqual(len(calls), 1)
                self.assertNotIn("retry:", r.stdout)


if __name__ == "__main__":
    unittest.main()
