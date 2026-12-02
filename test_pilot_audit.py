"""No-collector tests for the pilot auditor's public file entry point."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from ontrack import digest, encoded


def seal(record):
    record.pop("receipt_sha256", None)
    record["receipt_sha256"] = digest(encoded(record).encode())
    return record


class PilotAudit(unittest.TestCase):
    def test_fixture_and_rejections(self):
        identity = dict(mode="fixture", run_id="fixture:run", job_label="fixture:pilot")
        targets = [dict(id=f"fixture:{index}", host="local") for index in range(5)]
        slots = [600, 1200, 1800]
        bundle = dict(manifest=dict(identity, slots=slots, observer=targets[0], approval=targets[1]),
                      invocations=[], receipts=[])
        for at in slots:
            key = dict(identity, slot=at, invocation_id=f"fixture:invocation/{at}")
            bundle["invocations"].append(dict(key, source="fixture_launchd", started_at=at + 1))
            lanes = [
                dict(target=target, state=state, exact_read_verified=True, cursor_handoff=False,
                     collected_at=at + 5, connector_ref=f"fixture:connector/{i}/{at}",
                     turn=f"fixture:turn/{i}", goal_ref=f"fixture:goal/{i}/{at}",
                     task_ref=f"fixture:task/{i}/{at}", work_ref=f"fixture:work/{i}/{at}",
                     blocker_ref=f"fixture:blocker/{i}/{at}")
                for i, (target, state) in enumerate(zip(
                    targets, ["active_no_restart", "gated_no_restart", "held", "held", "held"]))
            ]
            watch = seal(dict(state="lane_batch", wake=dict(kind="manual_live", at=at),
                              checked_at=at + 8, input_sha256=digest(str(at).encode()), lanes=lanes))
            pending = dict(target=targets[1], turn=lanes[1]["turn"], at=at + 6, state="pending",
                           ref=f"fixture:approval/{at}")
            receipt = dict(key, finished_at=at + 9, input_sha256=watch["input_sha256"], watch=watch,
                           pending_approval=pending, ledger_readback=dict(
                               ref=f"fixture:ledger/{at}", receipt_sha256=watch["receipt_sha256"]))
            bundle["receipts"].append(seal(receipt))

        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "bundle.json"
            command = [sys.executable, "-B", str(Path(__file__).with_name("pilot_audit.py")), str(path)]

            def invoke(data, code):
                raw = json.dumps(data)
                path.write_text(raw)
                result = subprocess.run(command, capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, code, result.stderr or result.stdout)
                self.assertEqual(path.read_text(), raw)
                return result

            report = json.loads(invoke(bundle, 0).stdout)
            self.assertTrue(report["audit_passed"])
            self.assertFalse(report["live_scheduler_proven"])
            self.assertEqual(report["mode"], "fixture")
            self.assertEqual([row["slot"] for row in report["slots"] if row["accepted"]], slots)
            print("fixture: accepted slots 600, 1200, 1800; live_scheduler_proven=false")

            def change_receipt(row, **changes):
                row.update(changes)
                seal(row)

            def copy_work(data):
                first, second = data["receipts"][:2]
                second["watch"]["lanes"][0]["work_ref"] = first["watch"]["lanes"][0]["work_ref"]
                seal(second["watch"])
                second["ledger_readback"]["receipt_sha256"] = second["watch"]["receipt_sha256"]
                seal(second)

            cases = (
                ("absent invocation", lambda b: b["invocations"].pop(1), 1, "missing invocation"),
                ("absent receipt", lambda b: b["receipts"].pop(1), 1, "missing receipt"),
                ("manual source", lambda b: b["invocations"][1].update(source="manual"), 1, "not eligible"),
                ("replay source", lambda b: b["invocations"][1].update(source="replay"), 1, "not eligible"),
                ("duplicate", lambda b: b["receipts"].append(b["receipts"][1]), 2, "duplicate receipt"),
                ("late", lambda b: change_receipt(b["receipts"][1], finished_at=1321), 1, "late or out-of-order"),
                ("wrong run", lambda b: change_receipt(b["receipts"][1], run_id="fixture:other"), 2, "wrong-run"),
                ("copied work", copy_work, 1, "copied Watch evidence"),
                ("tampered seal", lambda b: b["receipts"][1].update(finished_at=1201), 1, "receipt seal"),
                ("unbound readback", lambda b: change_receipt(b["receipts"][1], ledger_readback={}),
                 1, "missing matching input or ledger readback"),
                ("wrong approval turn", lambda b: change_receipt(b["receipts"][1],
                 pending_approval=dict(b["receipts"][1]["pending_approval"], turn="fixture:replacement")),
                 1, "missing exact pending approval readback"),
            )
            for name, change, code, reason in cases:
                invalid = deepcopy(bundle)
                change(invalid)
                result = invoke(invalid, code)
                self.assertIn(reason, result.stdout + result.stderr)
                print(f"{name}: rejected ({code}), {reason}")
