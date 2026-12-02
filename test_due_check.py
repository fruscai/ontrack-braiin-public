"""Operator CLI tests for request and post-dispatch proof."""
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from ontrack import digest, encoded


class DueCheck(unittest.TestCase):
    def test_request_and_reconciliation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plan_path, observation_path, ledger, send, output = (
                root / name for name in ("plan.json", "observation.json", "ledger", "dispatch.json", "receipt.json")
            )
            plan = dict(target=dict(id="fixture:lane", host="local"), prior_turn="fixture:old",
                        goal="Verify 140", goal_ref="fixture:goal", stop_criterion="Independent panel at 140",
                        last_action="inspect", action=dict(id="measure", command="fixture:measure", mode="cursor"),
                        acceptance="Exact fixture proof", receipt_marker="fixture:unique",
                        expected_output="Fixture proof")
            key = digest(encoded(plan).encode())
            plan["approval"] = dict(approved=True, key=key, ref="fixture:owner",
                                    **{"from": 600, "until": 1000})
            observation = dict(id="fixture:lane", host="local", turn="fixture:old",
                               turn_status="completed", chat_status="idle", read_at=600,
                               uncertain_write=False, end_state="incomplete",
                               end_state_ref="fixture:panel", cursor="free")

            def run(at, row=observation, rules=plan, *arguments):
                plan_path.write_text(json.dumps(rules))
                observation_path.write_text(json.dumps(row))
                cli = Path(__file__).with_name("due_check.py")
                result = subprocess.check_output([sys.executable, "-B", str(cli), str(plan_path),
                                                  str(observation_path), str(ledger), "--at", str(at),
                                                  *map(str, arguments)], text=True)
                return json.loads(result)["state"]

            invalid = [
                (1201, observation, plan),
                (600, dict(observation, id="fixture:wrong"), plan),
                (600, dict(observation, uncertain_write=True), plan),
                (600, dict(observation, cursor="occupied"), plan),
                (600, dict(observation, end_state="verified"), plan),
                (600, dict(observation, turn_status="inProgress"), plan),
                (600, observation, dict(plan, approval={})),
                (1000, dict(observation, read_at=1000), plan),
                (600, observation, dict(plan, last_action="measure")),
            ]
            for at, row, rules in invalid:
                self.assertEqual(run(at, row, rules), "held")
            self.assertEqual(run(600), "recovery_due")
            self.assertEqual(run(600), "held")
            self.assertEqual(run(1000, dict(observation, read_at=1000)), "failed_checkpoint")

            send.write_text(json.dumps(dict(key=key, target=plan["target"], prior_turn=plan["prior_turn"],
                                            new_turn="fixture:new", visible=True, at=650, ref="fixture:visible")))
            self.assertEqual(run(700, dict(observation, read_at=700), plan, "--dispatch", send),
                             "failed_checkpoint")
            after = dict(observation, read_at=700, turn="fixture:new", turn_status="inProgress",
                         receipt_marker=plan["receipt_marker"])
            self.assertEqual(run(700, after, plan, "--dispatch", send), "failed_checkpoint")
            verified = dict(key=key, marker=plan["receipt_marker"], acceptance=plan["acceptance"],
                            passed=True, source="offline_fixture", output="Fixture proof",
                            output_sha256=digest(b"Fixture proof"))
            output.write_text(json.dumps(dict(verified, key="fixture:wrong")))
            os.utime(output, (690, 690))
            self.assertEqual(run(700, after, plan, "--dispatch", send, "--receipt", output),
                             "failed_checkpoint")
            output.write_text(json.dumps(verified))
            os.utime(output, (630, 630))
            self.assertEqual(run(700, after, plan, "--dispatch", send, "--receipt", output),
                             "failed_checkpoint")
            os.utime(output, (690, 690))
            self.assertEqual(run(700, after, plan, "--dispatch", send, "--receipt", output),
                             "recovery_verified")
