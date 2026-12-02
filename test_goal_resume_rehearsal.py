"""Check owner confirmation, status-only effects and durable retry protection."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from goal_console import open_fixture, read_goal
from goal_resume_rehearsal import confirm, prepare, read_attempt
from ontrack import digest


class ResumeRehearsal(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ontrack-goal-fixture-", dir="/tmp")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.thread = "fixture:resume-rehearsal"
        self.path = self.root / "goal.sqlite"
        self.now = int(time.time())
        self.goal = dict(thread_id=self.thread, status="blocked", objective="Review one fictional Goal.",
                         revision=1, created_at=self.now-100, tokens_used=73, time_used_seconds=12)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE goal_fixture (thread_id TEXT PRIMARY KEY, payload TEXT)")
            db.execute("INSERT INTO goal_fixture VALUES (?,?)", (self.thread, json.dumps(self.goal)))
        self.check = dict(kind="goal_stall_check", target=dict(id=self.thread, host="local"),
                         state="native_blocked", goal_status="blocked", recovery_authorized=False,
                         observed_at=self.now-3, checked_at=self.now-2, turn="fixture:prior",
                         evidence_ref="fixture:observed-goal",
                         objective_sha256=digest(self.goal["objective"].encode()))

    def test_public_cli_holds_without_confirm_and_prevents_duplicate(self):
        observed = self.root / "check.json"
        observed.write_text(json.dumps(self.check))
        entry = Path(__file__).with_name("goal_resume_rehearsal.py")
        cli = [sys.executable, "-B", str(entry), "--thread", self.thread, "--fixture-db", str(self.path)]

        def run(arguments, code=0):
            result = subprocess.run([*cli, *arguments], text=True, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, code, result.stdout + result.stderr)
            return json.loads(result.stdout) if code != 2 else result.stderr

        reviewed = run(["prepare", str(observed)])
        self.assertEqual(reviewed["state"], "confirmation_required")
        self.assertEqual(reviewed["native_action_preview"], dict(
            method="thread/goal/set", params={"threadId": self.thread, "status": "active"}))
        staged = self.root / "prepared.json"
        staged.write_text(json.dumps(reviewed))
        self.assertIn("confirmation", run(["confirm", str(staged), "--confirm", "wrong"], 2))
        with closing(open_fixture(self.path)) as db:
            self.assertEqual(read_goal(db, self.thread), self.goal)
        accepted = ["confirm", str(staged), "--confirm", reviewed["confirmation"]]
        with ThreadPoolExecutor(2) as workers:
            receipts = list(workers.map(lambda _: subprocess.run([*cli, *accepted], text=True,
                capture_output=True, timeout=10), range(2)))
        self.assertCountEqual([receipt.returncode for receipt in receipts], [0, 2])
        saved = run(["status", reviewed["incident"]])
        self.assertEqual(saved["state"], "fixture_status_readback")
        self.assertEqual(saved["after"], dict(self.goal, status="active", revision=2))
        self.assertFalse(saved["output_verified"] or saved["live_recovery_proven"])
        with closing(open_fixture(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM fixture_resume_actions").fetchone(), (1,))
        print("One exact confirmed status update persisted; overlapping confirmation held and usage stayed intact.")

    def test_stale_paused_and_uncertain_attempts_stay_held(self):
        with closing(open_fixture(self.path)) as db:
            reviewed = prepare(db, self.thread, self.check, self.now)
            with self.assertRaisesRegex(ValueError, "fresh observation"):
                confirm(db, self.thread, reviewed, reviewed["confirmation"], self.now + 601)
            with self.assertRaisesRegex(ValueError, "verified blocked"):
                prepare(db, self.thread, dict(self.check, state="native_paused", goal_status="paused"), self.now)
            with patch("goal_resume_rehearsal.apply_fixture",
                       side_effect=sqlite3.OperationalError("fixture write outcome unknown")) as apply:
                result = confirm(db, self.thread, reviewed, reviewed["confirmation"], self.now)
                self.assertEqual(result["state"], "unverified")
                apply.assert_called_once()
        with closing(open_fixture(self.path)) as db:
            self.assertEqual(read_attempt(db, self.thread, reviewed["incident"])["state"], "unverified")
            with self.assertRaisesRegex(ValueError, "already has a resume attempt"):
                confirm(db, self.thread, reviewed, reviewed["confirmation"], self.now)
        print("Stale and paused cases held. Uncertain attempt survived reopening without a repeat.")


if __name__ == "__main__":
    unittest.main()
