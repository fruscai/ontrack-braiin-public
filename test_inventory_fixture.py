"""Verify independent fictional inventory readback via the release CLI."""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FIXTURE = ROOT / "fixtures" / "inventory-demo"


class InventoryFixture(unittest.TestCase):
    def invoke(self, fixture, *args, synthetic=True):
        return subprocess.run(
            [sys.executable, "-B", str(ROOT / "ontrack.py"),
             *(["--synthetic-registry"] if synthetic else []),
             "--registry", str(fixture / "registry.json"),
             "--registry-sha256", (fixture / "registry.sha256").read_text().strip(), *args],
            cwd=ROOT, capture_output=True, text=True, timeout=10,
        )

    def test_synthetic_action_cannot_use_normal_or_writable_route(self):
        normal = self.invoke(FIXTURE, "validate", synthetic=False)
        self.assertEqual(normal.returncode, 2)
        self.assertFalse(json.loads(normal.stderr)["live_dispatch"])
        self.assertIn("invalid typed action", json.loads(normal.stderr)["error"])
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "must-not-exist.sqlite"
            blocked = self.invoke(
                FIXTURE, "tick", "--at", "100", "--evidence", str(FIXTURE / "gated.json"),
                "--fixture-state", str(target),
            )
            self.assertEqual(blocked.returncode, 2)
            self.assertFalse(json.loads(blocked.stderr)["live_dispatch"])
            self.assertIn("cannot use the writable fixture recipient", json.loads(blocked.stderr)["error"])
            self.assertFalse(target.exists())

    def test_cli_uses_source_and_fails_stale(self):
        for name, at, expected in [
            ("gated", 100, "gated"), ("complete", 120, "complete"), ("gated", 701, "unverified")
        ]:
            with self.subTest(expected=expected):
                result = self.invoke(FIXTURE, "tick", "--at", str(at),
                                     "--evidence", str(FIXTURE / (name + ".json")))
                self.assertEqual(result.returncode, 0)
                data = json.loads(result.stdout)
                self.assertIs(data["live_dispatch"], False)
                self.assertEqual(data["decisions"][0]["state"], expected)
                self.assertEqual(data["decisions"][0]["goal_source"], "fixture:sample-goal/v1")

    def test_altered_goal_source_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory) / "fixture"
            shutil.copytree(FIXTURE, fixture)
            (fixture / "sample-goal.md").write_text("Different fictional source.\n")
            result = self.invoke(fixture, "validate")
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, "")
            self.assertIn("goal source changed", result.stderr)
            self.assertIs(json.loads(result.stderr)["live_dispatch"], False)

    def test_wrong_thread_does_not_prove_completion(self):
        with tempfile.TemporaryDirectory() as directory:
            evidence = Path(directory) / "evidence.json"
            rows = json.loads((FIXTURE / "complete.json").read_text())
            row, = rows.values()
            row["thread"] = "fixture:other-inventory"
            evidence.write_text(json.dumps(rows))
            result = self.invoke(FIXTURE, "tick", "--at", "120", "--evidence", str(evidence))
            self.assertEqual(result.returncode, 0)
            verdict = json.loads(result.stdout)
            self.assertFalse(verdict["live_dispatch"])
            self.assertEqual(verdict["decisions"][0]["state"], "unverified")


if __name__ == "__main__":
    unittest.main()
