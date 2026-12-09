import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class VacuumTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "team.db"
        self.env = dict(os.environ, TEAM_DB=str(self.db))
        code = ("import sys, time; sys.path.insert(0, sys.argv[1]); import teamlib as T; con = T.connect()\n"
                "for days in (20, 33, 40):\n"
                "    con.execute(\"INSERT INTO events(ts,kind,actor,text) VALUES(?,'tool','lead',?)\", (time.time() - days * 86400, str(days)))\n")
        subprocess.run([sys.executable, "-c", code, str(ROOT)], env=self.env, check=True)

    def tearDown(self):
        self.tmp.cleanup()

    def vacuum(self, *args):
        return subprocess.run([sys.executable, str(ROOT / "team.py"), "vacuum", *args], capture_output=True, text=True, env=self.env)

    def left(self):
        code = "import sys; sys.path.insert(0, sys.argv[1]); import teamlib as T; print(sorted(int(r[0]) for r in T.connect().execute(\"SELECT text FROM events WHERE kind='tool'\")))"
        return subprocess.run([sys.executable, "-c", code, str(ROOT)], env=self.env, capture_output=True, text=True).stdout.strip()

    def test_default_keeps_35_days(self):
        r = self.vacuum()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("older than 35 days", r.stdout)
        self.assertEqual(self.left(), "[20, 33]")

    def test_below_30_days_is_refused(self):
        for days in ("14", "29.9", "0", "-1"):
            r = self.vacuum("--days", days)
            self.assertNotEqual(r.returncode, 0, days)
            self.assertIn("at least 30 days", r.stderr)
        self.assertEqual(self.left(), "[20, 33, 40]")
        self.assertEqual(self.vacuum("--days", "30").returncode, 0)
        self.assertEqual(self.left(), "[20]")


class StateIsolationTest(unittest.TestCase):
    def test_logs_follow_the_test_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            code = "import sys; sys.path.insert(0, sys.argv[1]); import teamlib as T; print(T.STATE)"
            out = subprocess.run([sys.executable, "-c", code, str(ROOT)], capture_output=True, text=True,
                                 env=dict(os.environ, TEAM_DB=str(Path(tmp) / "team.db"))).stdout.strip()
            self.assertEqual(Path(out).resolve(), Path(tmp).resolve())


if __name__ == "__main__":
    unittest.main()
