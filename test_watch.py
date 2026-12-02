"""Test Dot's one-shot checkpoint CLI with isolated synthetic evidence."""
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing

from ontrack import digest, encoded
from watch import qualifying_receipt


class Watch(unittest.TestCase):
    def test_expected_window_keeps_schedule_and_receipt_kind_separate(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / "ledger.sqlite"
            wake = dict(id="fixture:known", kind="dot_scheduled", at=1200,
                        schedule="fixture:expected", trigger_ref="fixture:trigger/1200")
            held = dict(wake=wake, state="lane_batch", qualifies=False, lanes=[])
            held["receipt_sha256"] = digest(encoded(held).encode())
            with closing(sqlite3.connect(ledger)) as db, db:
                db.execute("CREATE TABLE watch_wakes (kind TEXT, schedule TEXT, at INTEGER, receipt TEXT)")
                db.executemany("INSERT INTO watch_wakes VALUES (?,?,?,?)", [
                    ("dot_scheduled", "fixture:other", 600, "{}"),
                    ("dot_scheduled", "fixture:expected", 1200, encoded(held)),
                    ("manual_live", "fixture:expected", 1800, "{}"),
                ])
            before = ledger.read_bytes()
            result = json.loads(subprocess.check_output(
                [sys.executable, "-B", str(Path(__file__).with_name("watch.py")), "--audit",
                 "--ledger", str(ledger), "--expected-slot", "1800",
                 "--expected-schedule", "fixture:expected"], text=True, timeout=10))
            self.assertEqual(result["receipts"], [held])
            self.assertEqual(result["expected_window"]["slots"], [
                dict(at=600, state="receipt_missing"), dict(at=1200, state="recorded"),
                dict(at=1800, state="receipt_missing")])
            self.assertFalse(result["three_consecutive"])
            self.assertEqual(ledger.read_bytes(), before)

    def test_gate_evidence_and_durable_decisions(self):
        target = dict(id="fixture:bridge", host="local")
        plan = dict(target=target, prior_turn="fixture:old", goal="Live export",
                    goal_ref="fixture:goal-record", stop_criterion="Verified live receipt",
                    last_action="inspect", live_gate="display", receipt_marker="fixture:marker",
                    action=dict(id="offline_review", command="fixture:review", mode="offline", requires=[]),
                    acceptance="Schema matches", expected_output="fixture pass")
        plan["approval"] = dict(approved=True, key=digest(encoded(plan).encode()),
                                ref="fixture:owner", batch_id="fixture:batch", batch_cutoff_at=6000,
                                **{"from": 600, "until": 6000})

        def wake(at):
            observed = dict(**target, turn=plan["prior_turn"], turn_status="completed",
                            chat_status="idle", read_at=at, uncertain_write=False,
                            source_ref=f"fixture:exact-chat/{at}")
            base = dict(target=target, turn=plan["prior_turn"], at=at)
            proofs = dict(goal=dict(base, content="Reviewed Live export goal", ref=f"fixture:goal/{at}",
                                    reviewed_goal=plan["goal"], stop_criterion=plan["stop_criterion"],
                                    goal_ref=plan["goal_ref"], status="current_written"),
                          task=dict(base, content="No verified live output", ref=f"fixture:task/{at}",
                                    state="incomplete"),
                          blocker=dict(base, id="display", content="Display unavailable",
                                       ref=f"fixture:blocker/{at}"))
            return dict(wake=dict(id=f"fixture:{at}", kind="replay", at=at), target=target,
                        observation=observed, proofs=proofs, plan=deepcopy(plan),
                        batch=dict(id="fixture:batch", cutoff_at=6000, ref="fixture:deadline"))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            input_path, ledger = root / "input.json", root / "ledger.sqlite"
            command = [sys.executable, "-B", str(Path(__file__).with_name("watch.py"))]

            def run(data):
                input_path.write_text(json.dumps(data))
                return json.loads(subprocess.check_output(
                    [*command, str(input_path), "--ledger", str(ledger),
                     "--replay-at", str(data["wake"]["at"])], text=True, timeout=10))

            stale = wake(600)
            stale["proofs"]["blocker"]["at"] = 599
            self.assertIn("stale", run(stale)["reason"])
            missing = wake(1200)
            del missing["proofs"]["blocker"]
            self.assertIn("missing", run(missing)["reason"])
            cross = wake(1800)
            cross["proofs"]["blocker"]["content"] = cross["proofs"]["task"]["content"]
            self.assertIn("copied", run(cross)["reason"])
            # An earlier rejected action still consumed the supplied blocker evidence.
            denied = wake(2400)
            denied["plan"]["approval"]["approved"] = False
            self.assertIn("approval", run(denied)["reason"])
            copied = wake(3000)
            self.assertIn("already used", run(copied)["reason"])
            cutoff = wake(3100)
            cutoff["batch"].update(id="fixture:closed", cutoff_at=3100)
            cutoff["plan"]["approval"].update(batch_id="fixture:closed", batch_cutoff_at=3100,
                                               until=3100)
            self.assertIn("cutoff reached", run(cutoff)["reason"])
            extended = wake(3150)
            extended["batch"].update(id="fixture:closed", cutoff_at=4000)
            self.assertIn("original bound deadline", run(extended)["reason"])
            active = wake(3200)
            del active["plan"]
            active["decision"] = "active_no_restart"
            active["observation"].update(chat_status="active", turn_status="inProgress")
            missing_work = deepcopy(active)
            missing_work["wake"]["id"] = "fixture:missing-work"
            self.assertEqual(run(missing_work)["state"], "held")
            active["proofs"]["work"] = dict(
                target=target, turn=plan["prior_turn"], at=3200, ref="fixture:unique-command",
                content="Checked independently sourced worker artifact", status="completed")
            active_receipt = run(active)
            self.assertEqual(active_receipt["state"], "active_no_restart")
            self.assertEqual(active_receipt["collected_at"], 3200)
            self.assertEqual(active_receipt["checked_at"], 3200)
            self.assertFalse(active_receipt["qualifies"])  # Replay cannot count as scheduled.
            repeated_work = deepcopy(active)
            repeated_work["wake"]["id"] = "fixture:copied-work"
            repeated_work["proofs"]["work"]["ref"] = "fixture:relabelled-command"
            self.assertIn("already used", run(repeated_work)["reason"])
            fresh = wake(3600)
            fresh["proofs"]["blocker"]["content"] = "New display probe returned unavailable"
            emitted = run(fresh)
            self.assertEqual(emitted["state"], "recovery_due")
            self.assertEqual(run(fresh)["original_receipt_sha256"], emitted["receipt_sha256"])
            before_export = ledger.read_bytes()
            export = [*command, "--ledger", str(ledger), "--export-wake"]
            saved = subprocess.check_output([*export, fresh["wake"]["id"]], text=True, timeout=10)
            self.assertEqual(saved.strip(), encoded(emitted))
            absent = subprocess.run([*export, "fixture:absent"], capture_output=True,
                                    text=True, timeout=10)
            self.assertEqual(absent.returncode, 2)
            self.assertEqual(absent.stdout, "")
            self.assertIn("no receipt for that exact wake ID", absent.stderr)
            self.assertEqual(ledger.read_bytes(), before_export)
            self.assertEqual(run(wake(4200))["state"], "failed_checkpoint")
            closed = wake(4800)
            closed["batch"]["cutoff_at"] = 7200
            self.assertEqual(run(closed)["state"], "failed_checkpoint")
            audit = json.loads(subprocess.check_output(
                [*command, "--ledger", str(ledger), "--audit"], text=True, timeout=10))
            self.assertEqual(audit, {"three_consecutive": False, "receipts": []})
            window = json.loads(subprocess.check_output(
                [*command, "--ledger", str(ledger), "--audit", "--expected-slot", "1800",
                 "--expected-schedule", "fixture:watch"], text=True, timeout=10))
            self.assertEqual(window["expected_window"]["slots"],
                             [dict(at=at, state="receipt_missing") for at in (600, 1200, 1800)])
            self.assertFalse(window["three_consecutive"])

            # Change only the disposable ledger to verify rejection on export.
            with closing(sqlite3.connect(ledger)) as db, db:
                db.execute("UPDATE watch_wakes SET at=at+1 WHERE id=?", (fresh["wake"]["id"],))
            mismatched = subprocess.run([*export, fresh["wake"]["id"]], capture_output=True,
                                        text=True, timeout=10)
            self.assertEqual(mismatched.returncode, 2)
            self.assertIn("does not match ledger wake identity", mismatched.stderr)
            changed = dict(emitted, reason="tampered fixture")
            with closing(sqlite3.connect(ledger)) as db, db:
                db.execute("UPDATE watch_wakes SET at=?, receipt=? WHERE id=?",
                           (fresh["wake"]["at"], encoded(changed), fresh["wake"]["id"]))
            tampered = subprocess.run([*export, fresh["wake"]["id"]], capture_output=True,
                                      text=True, timeout=10)
            self.assertEqual(tampered.returncode, 2)
            self.assertIn("saved receipt seal does not match", tampered.stderr)

    def test_audit_rejects_exact_reads_without_qualifying_decisions(self):
        for state in ("held", "recovery_due", "failed_checkpoint"):
            self.assertFalse(qualifying_receipt(dict(state=state, qualifies=True, exact_read_verified=True)))
        self.assertFalse(qualifying_receipt(dict(state="active_no_restart", exact_read_verified=True)))
        self.assertTrue(qualifying_receipt(dict(
            state="active_no_restart", qualifies=True, exact_read_verified=True)))
