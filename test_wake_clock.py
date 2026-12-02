"""Four-second early wake regression at the public Watch CLI."""
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest


class WakeClock(unittest.TestCase):
    def test_connector_read_must_be_at_or_after_slot(self):
        host = socket.gethostname()
        lanes = []
        for name, observed_at in (("early", 596), ("at_slot", 600), ("after_slot", 601),
                                  ("future", 605), ("older_early", 595)):
            thread, turn = f"fixture:{name}", f"fixture:{name}-turn"
            lanes.append(dict(
                lane=name, target=dict(id=thread, host="local"),
                checklist=dict(run_id=f"fixture:{name}-run", step=3,
                               action_id="verify-current", prior_steps_ref="fixture:steps-1-2"),
                connector_read=dict(
                    source="desktop_codex.read_thread", collector_host=host, at=observed_at,
                    ref=f"fixture:connector/{name}",
                    thread=dict(id=thread, hostId="local", status=dict(type="active")),
                    latest_turn=dict(id=turn, status="inProgress"))))
        bundle = dict(collector_host=host, wake=dict(id="fixture:slot-600", kind="replay", at=600),
                      lanes=lanes)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "wake.json"
            source.write_text(json.dumps(bundle))
            command = [sys.executable, "-B", str(Path(__file__).with_name("watch.py")),
                       "--from-reads", str(source), "--ledger", str(root / "watch.sqlite"),
                       "--replay-at", "604"]
            started = time.perf_counter()
            receipt = json.loads(subprocess.check_output(command, text=True, timeout=10))
            elapsed_ms = (time.perf_counter() - started) * 1000

        outcomes = {row["lane"]: row for row in receipt["lanes"]}
        early = outcomes["early"]
        self.assertEqual(early["state"], "held")
        self.assertFalse(early["exact_read_verified"])
        self.assertIn("predates the scheduled slot", early["reason"])
        for name, at in (("at_slot", 600), ("after_slot", 601)):
            row = outcomes[name]
            self.assertTrue(row["exact_read_verified"])
            self.assertEqual(row["collected_at"], at)
            self.assertEqual((row["state"], row["goal_status"]), ("held", "unknown"))
            self.assertIn("exact native Goal read", row["reason"])
        self.assertFalse(outcomes["future"]["exact_read_verified"])
        self.assertIn("after the runner check time", outcomes["future"]["reason"])
        self.assertFalse(outcomes["older_early"]["exact_read_verified"])
        self.assertFalse(receipt["qualifies"])
        self.assertTrue(all(row["state"] == "held" and row["cursor_handoff"] is False
                            and "recovery_request" not in row for row in outcomes.values()))
        print(f"CLI elapsed {elapsed_ms:.1f} ms. -4s held; +0s/+1s exact, Goal unknown and held; no takeover.")
