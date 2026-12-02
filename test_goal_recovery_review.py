"""Exercise same-Goal evidence through the public read-only entry point."""
from copy import deepcopy
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

from goal_recovery_review import CONNECTOR_SOURCE, NATIVE_GOAL_SOURCE, NATIVE_RESUME_SOURCE
from ontrack import digest, encoded


class GoalRecoveryReview(unittest.TestCase):
    def test_status_only_fixture_proves_continuity_without_native_id(self):
        now = int(time.time())
        thread = "fixture:corroborated-native-thread"
        target = {"id": thread, "host": "local"}
        owner = "fixture:owning-server"
        with tempfile.TemporaryDirectory(prefix="ontrack-goal-fixture-", dir="/tmp") as tmp:
            root = Path(tmp).resolve()
            db = root / "goal.sqlite"
            original = dict(thread_id=thread, objective="Keep the exact fictional Goal.",
                            created_at=now-180, status="blocked", revision=1,
                            tokens_used=73, time_used_seconds=12)
            with closing(sqlite3.connect(db)) as connection, connection:
                connection.execute("CREATE TABLE goal_fixture (thread_id TEXT PRIMARY KEY, payload TEXT)")
                connection.execute("INSERT INTO goal_fixture VALUES (?,?)", (thread, json.dumps(original)))
            source = Path(__file__).parent
            console = [sys.executable, "-B", str(source / "goal_console.py"),
                       "--thread", thread, "--fixture-db", str(db)]

            def command(*args):
                return json.loads(subprocess.check_output([*console, *args], text=True, timeout=10))

            before = command("read")["goal"]
            proposal = root / "proposal.json"
            proposal.write_text(json.dumps(dict(thread_id=thread, operation="resume")))
            change = command("preview", str(proposal))["preview"]
            saved = root / "preview.json"
            saved.write_text(json.dumps(change))
            resumed = command("apply", str(saved), "--confirm", change["confirmation"])["readback"]
            after = command("read")["goal"]
            self.assertEqual((before["status"], resumed["status"], after["status"]), ("blocked", "active", "active"))
            self.assertEqual((after["created_at"], after["objective"], after["tokens_used"], after["time_used_seconds"]),
                             (before["created_at"], before["objective"], 73, 12))
            self.assertTrue(all("goal_id" not in row for row in (before, resumed, after)))
            proof = root / "work.txt"
            proof.write_text("New output for the fictional successor.")
            os.utime(proof, (now-10, now-10))
            packet = dict(version=1, mode="fixture", target=target,
                before=dict(before, target=target, owning_server_ref=owner, source="fixture:goal",
                            ref="fixture:before", turn_id="fixture:prior", at=now-30,
                            objective_sha256=digest(before["objective"].encode()),
                            output_sha256=None, output_ref="fixture:baseline"),
                after=dict(after, target=target, owning_server_ref=owner, source="fixture:goal",
                           ref="fixture:after", turn_id="fixture:successor", at=now-5),
                resume=dict(target=target, owning_server_ref=owner, goal_readback=dict(resumed, target=target),
                            request=dict(threadId=thread, status="active"), source="fixture:resume",
                            operation="status_only_resume", prior_turn="fixture:prior", action_id="fixture:action",
                            result="applied", ref="fixture:action", approval_ref="fixture:scope", at=now-20),
                approval={"target": target, "approved": True, "operation": "status_only_resume",
                          "ref": "fixture:scope", "from": now-35, "until": now-5,
                          "owning_server_ref": owner, "created_at": before["created_at"],
                          "objective_sha256": digest(before["objective"].encode())},
                work=dict(target=target, turn_id="fixture:successor", action_id="fixture:action",
                          source="fixture:work", status="completed", item_type="commandExecution", exit_code=0,
                          item_id="fixture:work-item", ref="fixture:work-readback", produced_at=now-10, at=now-4,
                          artifact=dict(path=proof.name, sha256=digest(proof.read_bytes()))))
            path = root / "packet.json"
            audit = [sys.executable, "-B", str(source / "goal_recovery_review.py"), str(path)]

            def review(data, code):
                path.write_text(json.dumps(data))
                result = subprocess.run(audit, capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, code, result.stderr or result.stdout)
                return json.loads(result.stdout)

            matched = review(packet, 0)
            self.assertEqual((matched["state"], matched["identity_method"]), ("fixture_verified", "native_continuity"))
            self.assertTrue(matched["usage_preserved"])
            self.assertFalse(matched["live_recovery_proven"])
            self.assertEqual(matched["before_native_identity"],
                             dict(created_at=now - 180, tokens_used=73, time_used_seconds=12))
            for section, values, code in (
                ("before", {"objective": "A replacement objective."}, "baseline_objective_unproven"),
                ("after", {"owning_server_ref": "fixture:wrong-owner"}, "identity_changed"),
                ("after", {"created_at": now-1}, "identity_changed"),
                ("after", {"target": {"id": "fixture:wrong-chat", "host": "local"}}, "identity_changed"),
                ("after", {"at": now-1000}, "native_goal_read_unverified"),
                ("after", {"tokens_used": 0}, "goal_usage_reset"),
                ("after", {"time_used_seconds": 0}, "goal_usage_reset"),
                ("approval", {"created_at": now-1}, "approval_unproven"),
                ("resume", {"request": {"threadId": thread, "status": "active", "objective": original["objective"]}},
                 "native_resume_unproven"),
            ):
                broken = deepcopy(packet)
                broken[section].update(values)
                self.assertEqual(review(broken, 1)["code"], code)
            print("Status-only Goal Console fixture changed Blocked to Active on the same owning store; "
                  "creation and 73 tokens / 12 seconds remained intact. Wrong server, replacement and stale proof held.")

    def test_exact_goal_fresh_output_and_hold_cases(self):
        target = dict(id="fixture:approved-thread", host="local")
        goal = "Retain this goal and produce a new fixture check."
        bound = dict(target=target, goal_id="fixture:native-id", objective=goal)
        now = int(time.time())
        resume_at = now - 20
        artifact_at = now - 12
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp).resolve()
            artifact = directory / "work.txt"
            artifact.write_text("Fresh disposable work.")
            os.utime(artifact, (artifact_at, artifact_at))
            artifact_sha = digest(artifact.read_bytes())
            packet = dict(version=1, mode="fixture", target=target,
                          before=dict(bound, source="fixture:goal", ref="fixture:before", status="blocked",
                                      turn_id="fixture:prior", at=now-30, output_sha256=digest(b"earlier"),
                                      output_ref="fixture:earlier-output"),
                          after=dict(bound, source="fixture:goal", ref="fixture:after", status="active",
                                     turn_id="fixture:successor", at=now-6),
                          resume=dict(target=target, goal_id=bound["goal_id"], prior_turn="fixture:prior",
                                      action_id="fixture:action", operation="status_only_resume", result="applied",
                                      at=resume_at, ref="fixture:operation", approval_ref="fixture:scope",
                                      source="fixture:resume"),
                          approval={"target": target, "approved": True, "goal_id": bound["goal_id"],
                                    "operation": "status_only_resume", "ref": "fixture:scope",
                                    "from": now-50, "until": now-5},
                          work=dict(target=target, goal_id=bound["goal_id"], turn_id="fixture:successor",
                                    action_id="fixture:action", source="fixture:work", status="completed",
                                    item_type="commandExecution", exit_code=0,
                                    item_id="fixture:command", ref="fixture:observed-work", produced_at=artifact_at,
                                    at=now-3, artifact=dict(path=artifact.name, sha256=artifact_sha)))
            saved = directory / "proof.json"
            command = [sys.executable, "-B", str(Path(__file__).with_name("goal_recovery_review.py")),
                       str(saved)]

            def invoke(evidence, expected_code):
                saved.write_text(json.dumps(evidence))
                result = subprocess.run(command, capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, expected_code, result.stderr or result.stdout)
                data = json.loads(result.stdout)
                seal = data.pop("review_sha256")
                self.assertEqual(seal, digest(encoded(data).encode()))
                self.assertIs(data["live_recovery_proven"], False)
                return data

            basic = invoke(packet, 0)
            self.assertEqual(basic["state"], "fixture_verified")
            self.assertEqual(basic["output_sha256"], artifact_sha)
            self.assertEqual(basic["before_goal_id"], basic["after_goal_id"])
            self.assertEqual(basic["before_objective_sha256"], basic["after_objective_sha256"])
            trial = dict(run_id="fixture:pilot", slot=now-600, manifest_sha256="a" * 64)
            linked = invoke(dict(packet, pilot=trial), 0)
            self.assertEqual(linked["pilot"], trial)
            self.assertEqual(linked["before_ref"], packet["before"]["ref"])
            matching_records = deepcopy(packet)
            matching_records["mode"] = "recorded"
            for key in ("before", "after"):
                matching_records[key]["source"] = NATIVE_GOAL_SOURCE
            matching_records["resume"]["source"] = NATIVE_RESUME_SOURCE
            matching_records["work"]["source"] = CONNECTOR_SOURCE
            review = invoke(matching_records, 0)
            self.assertEqual((review["state"], review["code"]), ("evidence_matches", "source_review_required"))
            action_evidence = dict(action_ref=packet["resume"]["ref"], action_at=resume_at,
                                   after_ref=packet["after"]["ref"], after_at=packet["after"]["at"])
            self.assertEqual(review["native_resume_evidence"], action_evidence)
            same_turn = deepcopy(packet)
            same_turn["after"]["turn_id"] = same_turn["before"]["turn_id"]
            partial = invoke(same_turn, 1)
            self.assertEqual(partial["code"], "same_thread_successor_missing")
            self.assertEqual(partial["native_resume_evidence"], action_evidence)
            self.assertNotIn("output_sha256", partial)
            same_turn["resume"]["result"] = "admitted"
            admission = invoke(same_turn, 1)
            self.assertEqual(admission["code"], "native_resume_unproven")
            self.assertNotIn("native_resume_evidence", admission)

            cases = [
                ("before", {"goal_id": None}, "native_goal_id_unavailable"),
                ("before", {"goal_id": target["id"]}, "native_goal_id_unavailable"),
                ("after", {"goal_id": "fixture:another"}, "identity_changed"),
                ("after", {"objective": "new objective"}, "identity_changed"),
                ("after", {"status": "blocked"}, "native_goal_status_unverified"),
                ("after", {"at": now-900}, "native_goal_read_unverified"),
                ("resume", {"result": "admitted"}, "native_resume_unproven"),
                ("approval", {"until": resume_at}, "approval_unproven"),
                ("after", {"ref": packet["resume"]["ref"]}, "copied_evidence"),
                ("work", {"turn_id": "fixture:prior"}, "same_thread_output_unproven"),
                ("work", {"item_type": "turnCompletion"}, "same_thread_output_unproven"),
                ("work", {"ref": packet["after"]["ref"]}, "copied_evidence"),
                ("before", {"output_sha256": artifact_sha}, "fresh_artifact_unproven"),
            ]
            for record, changes, code in cases:
                with self.subTest(code=code):
                    broken = deepcopy(packet)
                    broken[record].update(changes)
                    self.assertEqual(invoke(broken, 1)["code"], code)
            os.utime(artifact, (resume_at-1, resume_at-1))
            self.assertEqual(invoke(packet, 1)["code"], "artifact_readback_mismatch")
            artifact.unlink()
            missing = invoke(packet, 1)
            self.assertEqual(missing["code"], "artifact_unavailable")
            self.assertEqual(missing["native_resume_evidence"], action_evidence)
            self.assertNotIn("output_sha256", missing)
            print("Native resume evidence stayed visible when the successor or output was missing. "
                  "Admission, replacement, stale and copied evidence held.")


if __name__ == "__main__":
    unittest.main()
