"""Exercise the disconnected and disposable Goal Console entry points."""
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing


class GoalConsole(unittest.TestCase):
    def test_preview_confirm_readback_and_stale_hold(self):
        cli = [sys.executable, "-B", str(Path(__file__).with_name("goal_console.py"))]
        with tempfile.TemporaryDirectory(prefix="ontrack-goal-fixture-", dir="/tmp") as tmp:
            directory = Path(tmp)
            db, proposal, saved = [directory / name for name in ("goal.sqlite", "proposal.json", "preview.json")]
            thread = "fixture:console"
            baseline = dict(thread_id=thread, objective="Original fixture objective", status="blocked",
                            tokens_used=73, time_used_seconds=12, revision=1)
            with closing(sqlite3.connect(db)) as connection, connection:
                connection.execute("CREATE TABLE goal_fixture (thread_id TEXT PRIMARY KEY, payload TEXT)")
                connection.execute("INSERT INTO goal_fixture VALUES (?,?)", (thread, json.dumps(baseline)))

            def invoke(args, code=0, *, fixture=True):
                options = ["--fixture-db", str(db)] if fixture else []
                result = subprocess.run([*cli, "--thread", thread, *options, *args],
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, code, result.stdout + result.stderr)
                return json.loads(result.stdout) if code != 2 else result.stderr

            self.assertEqual(invoke(["read"], 1, fixture=False)["mode"], "disconnected")
            self.assertEqual(invoke(["read"])["goal"], baseline)

            def make_preview(operation, **fields):
                proposal.write_text(json.dumps(dict(thread_id=thread, operation=operation, **fields)))
                inspected = invoke(["preview", str(proposal)])["preview"]
                saved.write_text(json.dumps(inspected))
                return inspected

            resume = make_preview("resume")
            self.assertEqual(resume["objective_diff"], [])
            apply = ["apply", str(saved), "--confirm"]
            self.assertIn("confirmation", invoke([*apply, "incorrect"], 2))
            self.assertEqual(invoke(["read"])["goal"], baseline)
            active = invoke([*apply, resume["confirmation"]])["readback"]
            self.assertEqual(active, dict(baseline, status="active", revision=2))
            self.assertIn("changed since preview", invoke([*apply, resume["confirmation"]], 2))

            replacement = make_preview("replace_objective", objective="Revised fixture objective")
            self.assertIn("-Original fixture objective", replacement["objective_diff"])
            self.assertIn("+Revised fixture objective", replacement["objective_diff"])
            self.assertEqual(invoke(["read"])["goal"], active)
            actual = invoke([*apply, replacement["confirmation"]])["readback"]
            self.assertEqual(actual, dict(active, objective="Revised fixture objective",
                                           tokens_used=0, time_used_seconds=0, revision=3))
            self.assertEqual(invoke(["read"])["goal"], actual)
            proposal.write_text(json.dumps(dict(thread_id="fixture:replacement", operation="resume")))
            self.assertIn("exact thread mismatch", invoke(["preview", str(proposal)], 2))
            print("Fixture: blocked → active with 73 tokens retained; confirmed objective replacement "
                  "read back with 0 tokens. Wrong thread, confirmation and stale preview rejected.")
