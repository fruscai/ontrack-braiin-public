"""Exercise the owner pilot entry point with a disposable timing workspace."""
from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import StringIO
import json
from pathlib import Path
import plistlib
import runpy
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from pilot_timing_recorder import DEADLINE, record
from pilot_workspace import DEFINITION, MANIFEST, RECORDER, inspect, prepare


class PilotWorkspace(unittest.TestCase):
    def test_calendar_cli_holds_empty_incomplete_and_unreviewed_log_evidence(self):
        label = "local.ontrack.timing.calendar-fixture"
        first = 1796339400
        slots = [first, first + 600, first + 1200]
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp).resolve() / "scheduler-pilot" / label
            prepare(label, directory, slots, first - 10)
            original = {p.name: p.read_bytes() for p in directory.iterdir()}
            entry = Path(__file__).with_name("pilot_workspace.py")
            args = [str(entry), "calendar-evidence", "--directory", str(directory)]

            def event(at, subject):
                return dict(eventType="logEvent", processImagePath="/sbin/launchd", processID=1,
                            timestamp=datetime.fromtimestamp(at, timezone.utc).isoformat(),
                            eventMessage=f"synthetic reminder for gui/999/{subject} [scheduler]",
                            bootUUID="fixture:boot", category="fixture:category")

            evidence = [
                event(first + 2, label),
                event(first + 2, label),
                event(first + 3, label + "-different"),
                event(first + 121, label),
                {"count": 4, "finished": 1},
            ]
            staged_log = "\n".join(json.dumps(row) for row in evidence)

            def invoke(at, responses):
                with (patch("sys.argv", args), patch("time.time", return_value=at),
                      patch("subprocess.run", side_effect=responses) as log,
                      redirect_stdout(StringIO()) as output):
                    runpy.run_path(str(entry), run_name="__main__")
                return json.loads(output.getvalue()), log.call_args_list

            report, calls = invoke(first + 120, [])
            self.assertEqual([row["state"] for row in report["slots"]], ["window_open"] * 3)
            self.assertEqual(calls, [])

            logs = [staged_log, '{"count":0,"finished":1}', '{"count":1,"finished":1}']
            responses = [subprocess.CompletedProcess([], 0, output, "") for output in logs]
            report, calls = invoke(slots[-1] + 121, responses)
            self.assertEqual([row["state"] for row in report["slots"]],
                             ["review_required", "log_empty", "source_held"])
            self.assertFalse(report["live_scheduler_proven"])
            self.assertTrue(all(row["trigger_proven"] is False for row in report["slots"]))
            self.assertEqual(len(report["slots"][0]["events"]), 1)
            record = report["slots"][0]["events"][0]
            self.assertEqual(record["message"], evidence[0]["eventMessage"])
            self.assertRegex(record["source_reference"], r"^macos-log:[a-f0-9]{64}$")
            repeat, _ = invoke(slots[-1] + 122, responses)
            self.assertEqual(repeat["slots"][0]["events"], [record])
            changed_records = [dict(row, bootUUID="fixture:other-boot") if "bootUUID" in row else row for row in evidence]
            changed_capture = "\n".join(json.dumps(row) for row in changed_records)
            changed, _ = invoke(slots[-1] + 123, [subprocess.CompletedProcess([], 0, changed_capture, ""), *responses[1:]])
            self.assertNotEqual(changed["slots"][0]["events"][0]["source_reference"], record["source_reference"])
            self.assertFalse(changed["slots"][0]["trigger_proven"])
            self.assertEqual(len(calls), 3)
            for slot, call in zip(slots, calls):
                command = call.args[0]
                self.assertEqual(command[:2], ["/usr/bin/log", "show"])
                self.assertEqual(command[-6:], ["--start", f"@{slot}", "--end", f"@{slot + 121}",
                                               "--predicate", f'process == "launchd" AND composedMessage CONTAINS "{label}"'])
                self.assertEqual(call.kwargs["timeout"], 10)
            self.assertEqual({p.name: p.read_bytes() for p in directory.iterdir()}, original)

            fixture_label = label + "-offline"
            fixture = directory.parent / fixture_label
            prepare(fixture_label, fixture, slots, first - 10, fixture=True)
            args[-1] = str(fixture)
            report, calls = invoke(slots[-1] + 121, [])
            self.assertEqual([row["state"] for row in report["slots"]], ["fixture_only"] * 3)
            self.assertEqual(calls, [])
            print("Calendar CLI: exact diagnostic required review; suffix and late events were excluded. "
                  "Empty and incomplete slots stayed unknown; no trigger proof or workspace writes.")

    def test_prepare_inspect_missed_and_matched_slots(self):
        label = "local.ontrack.timing.fixture-workspace"
        first = (int(time.time()) // 600 + 144) * 600
        slots = [first, first + 600, first + 1200]
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp).resolve() / "scheduler-pilot" / label
            entry = Path(__file__).with_name("pilot_workspace.py")
            cli = [sys.executable, "-B", str(entry)]
            command = [*cli, "prepare", "--directory", str(directory), "--label", label,
                       "--fixture", "--slots", *map(str, slots)]
            plan = json.loads(subprocess.check_output(command, text=True, timeout=10))
            self.assertEqual(plan["mode"], "fixture")
            self.assertEqual([slot["state"] for slot in plan["slots"]], ["upcoming"] * 3)
            self.assertFalse(plan["live_scheduler_proven"] or plan["goal_recovery_proven"])
            self.assertEqual({path.name for path in directory.iterdir()}, {MANIFEST, DEFINITION, RECORDER})
            manifest = json.loads((directory / MANIFEST).read_text())
            installed = plistlib.loads((directory / DEFINITION).read_bytes())
            self.assertEqual(installed["ProgramArguments"][0], str(directory / RECORDER))
            self.assertEqual(installed["ProgramArguments"][-3:], list(map(str, slots)))
            self.assertFalse(installed["KeepAlive"] or installed["RunAtLoad"])
            self.assertIn("OK", subprocess.check_output(
                ["/usr/bin/plutil", "-lint", str(directory / DEFINITION)], text=True, timeout=10))
            refresh = json.loads(subprocess.check_output(
                [*cli, "inspect", "--directory", str(directory)], text=True, timeout=10))
            self.assertEqual(refresh["slots"], plan["slots"])

            original = (directory / MANIFEST).read_bytes()
            duplicate = subprocess.run(command, capture_output=True, text=True, timeout=10)
            self.assertEqual(duplicate.returncode, 2)
            self.assertIn("directory already exists", duplicate.stderr)
            self.assertEqual((directory / MANIFEST).read_bytes(), original)

            self.assertEqual(inspect(directory, first + DEADLINE)["slots"][0]["state"], "awaiting_receipt")
            missing = inspect(directory, first + DEADLINE + 1)["slots"][0]
            self.assertEqual(missing["state"], "receipt_missing")
            self.assertIn("trigger delivery is unknown", missing["reason"])

            with patch("time.time", return_value=slots[1] + 11):
                record(label, directory, slots, DEADLINE)
            capture_at = slots[1] + 20
            unverified = inspect(directory, capture_at)
            self.assertEqual([s["state"] for s in unverified["slots"]],
                             ["receipt_missing", "timing_unverified", "upcoming"])
            invocation = dict(run_id=manifest["run_id"], job_label=label, mode="fixture", slot=slots[1],
                              invocation_id="fixture:run2", ref="fixture:independent-run2",
                              source="fixture_launchd", started_at=slots[1] + 10)
            joined = inspect(directory, capture_at, [invocation])
            self.assertEqual([s["state"] for s in joined["slots"]],
                             ["receipt_missing", "timing_matched", "upcoming"])
            matched = joined["slots"][1]
            self.assertEqual(matched["supplied_invocation"], {
                "invocation_id": "fixture:run2", "ref": "fixture:independent-run2",
                "source": "fixture_launchd", "started_at": slots[1] + 10,
            })
            self.assertNotIn("supplied_invocation", unverified["slots"][1])
            missing_with_invocation = dict(invocation, slot=first, started_at=first + 2,
                                           invocation_id="fixture:run1", ref="fixture:independent-run1")
            seen = inspect(directory, capture_at, [missing_with_invocation, invocation])
            missed = seen["slots"][0]
            self.assertIn("On-time invocation evidence", missed["reason"])
            self.assertEqual(missed["state"], "receipt_missing")
            self.assertEqual(missed["supplied_invocation"]["ref"], missing_with_invocation["ref"])
            self.assertNotIn("receipt_sha256", missed)
            for invalid_at in (None, True, first - 1, first + DEADLINE + 1):
                invalid = dict(missing_with_invocation, started_at=invalid_at)
                held = inspect(directory, capture_at, [invalid, invocation])
                self.assertEqual(held["slots"][0]["state"], "receipt_missing")
                self.assertIn("trigger delivery is unknown", held["slots"][0]["reason"])
                self.assertEqual(held["slots"][0]["invocation_hold"], "invocation start is outside the exact slot window")
                self.assertNotIn("supplied_invocation", held["slots"][0])
                self.assertEqual(held["slots"][1], matched)
            self.assertFalse(joined["live_scheduler_proven"] or joined["goal_recovery_proven"])
            with self.assertRaisesRegex(ValueError, "duplicate invocation"):
                inspect(directory, capture_at, [invocation, invocation])
            outside = directory / f"timing-{slots[2]}.json"
            outside.write_text("{")
            self.assertEqual(inspect(directory, slots[2] + 121)["slots"][2]["state"], "invalid_receipt")

            (directory / DEFINITION).write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "differs from its manifest"):
                inspect(directory, capture_at)
            print("Prepared real plist and recorder in a fixture directory. "
                  "Missing, unverified, matched, malformed and altered-file cases held as intended.")


if __name__ == "__main__":
    unittest.main()
