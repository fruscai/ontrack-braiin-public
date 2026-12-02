"""Rehearse the owner workflow with a fake clock and no live scheduler or Goal."""
from contextlib import closing, redirect_stdout
from datetime import datetime, timezone
from io import StringIO
import json
import os
from pathlib import Path
import plistlib
import runpy
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from goal_console import apply_fixture, open_fixture, preview, read_goal
from goal_recovery_review import CONNECTOR_SOURCE, NATIVE_GOAL_SOURCE, NATIVE_RESUME_SOURCE
from ontrack import digest
import pilot_operator
from pilot_timing_plan import TORONTO
from pilot_timing_recorder import DEADLINE
from pilot_workspace import DEFINITION, RECORDER


class OwnerWalkthrough(unittest.TestCase):
    def test_one_missed_slot_and_same_goal_fixture_keep_live_acceptance_open(self):
        first = int(datetime(2026, 12, 2, 17, 30, tzinfo=TORONTO).timestamp())
        slots = [first, first + 600, first + 1200]
        now = first - 10
        label = "local.ontrack.timing.fixture-walkthrough"
        thread = "fixture:owner-walkthrough"
        target = dict(id=thread, host="local")
        goal = dict(thread_id=thread, status="blocked", objective="Save a new test output.",
                    revision=1, created_at=first - 120, tokens_used=73, time_used_seconds=12)
        scope = dict(version=1, read_only=True, approved=True, approval_ref="fixture:read-only-scope",
                     target=target, objective_sha256=digest(goal["objective"].encode()), owner_paused=False,
                     stall_after_seconds=600, **{"from": first - 20, "until": slots[2] + 900})
        operations = []
        registered = False

        with tempfile.TemporaryDirectory(prefix="ontrack-goal-fixture-", dir="/tmp") as temp:
            root = Path(temp).resolve()
            directory = root / "scheduler-pilot" / label
            scope_path = root / "scope.json"
            scope_path.write_text(json.dumps(scope))
            store = root / "fixture.sqlite"
            with closing(sqlite3.connect(store)) as db, db:
                db.execute("CREATE TABLE goal_fixture (thread_id TEXT PRIMARY KEY, payload TEXT)")
                db.execute("INSERT INTO goal_fixture VALUES (?, ?)", (thread, json.dumps(goal)))
            service = f"gui/{os.getuid()}/{label}"

            def run(command, **_):
                nonlocal registered
                if command[:2] == ["/bin/launchctl", "bootstrap"]:
                    self.assertEqual(command[2:], [f"gui/{os.getuid()}", str(directory / DEFINITION)])
                    self.assertFalse(registered)
                    operations.append("bootstrap")
                    registered = True
                    return subprocess.CompletedProcess(command, 0, "", "")
                if command[:2] == ["/bin/launchctl", "bootout"]:
                    self.assertEqual(command[2:], [service])
                    self.assertTrue(registered)
                    operations.append("bootout")
                    registered = False
                    return subprocess.CompletedProcess(command, 0, "", "")
                if command[:2] == ["/bin/launchctl", "print"]:
                    self.assertEqual(command[2:], [service])
                    if registered:
                        body = (f"{service} = {{\n path = {directory / DEFINITION}\n"
                                f" program = {directory / RECORDER}\n pid = {os.getpid()}\n}}")
                        return subprocess.CompletedProcess(command, 0, body, "")
                    missing = f'Could not find service "{label}" in domain for user gui: {os.getuid()}'
                    return subprocess.CompletedProcess(command, 113, "", missing)
                if command[:2] == ["/bin/launchctl", "blame"]:
                    self.assertEqual(command[2:], [service])
                    return subprocess.CompletedProcess(command, 0, "Fixture debug reason. Trigger unverified.", "")
                if command[:2] == ["/usr/bin/log", "show"]:
                    slot = int(command[command.index("--start") + 1][1:])
                    events = []
                    if slot in (slots[0], slots[2]):
                        events.append(dict(eventType="logEvent", processImagePath="/sbin/launchd",
                            timestamp=datetime.fromtimestamp(slot + 1, timezone.utc).isoformat(),
                            eventMessage=f"Fixture launchd event for {service}", processID=1,
                            bootUUID="fixture:boot", category="fixture"))
                    lines = [*events, dict(count=len(events), finished=1)]
                    return subprocess.CompletedProcess(command, 0, "\n".join(map(json.dumps, lines)), "")
                self.assertEqual(Path(command[-2]), directory / "goal-observer" / "goal_stall_check.py")
                with closing(open_fixture(store)) as db:
                    current = read_goal(db, thread)
                self.assertEqual(current["status"], "blocked")
                reply = dict(kind="goal_stall_check", state="native_blocked", goal_status="blocked",
                             reason="Fixture Goal is Blocked.", route_state="native_goal_read", target=target,
                             turn="fixture:prior", checked_at=now, observed_at=now, recovery_authorized=False,
                             objective_sha256=scope["objective_sha256"], evidence_source=NATIVE_GOAL_SOURCE,
                             evidence_ref=f"fixture:goal-before-{now}", native_identity=dict(
                                 created_at=current["created_at"], updated_at=first - 5,
                                 tokens_used=current["tokens_used"], time_used_seconds=current["time_used_seconds"]))
                return subprocess.CompletedProcess(command, 0, json.dumps(reply), "")

            operator = pilot_operator.PilotOperator(directory, run=run, now=lambda: now,
                                                     calendar_matches=lambda _slots, _now: True)
            first_local = datetime.fromtimestamp(first, TORONTO).strftime(pilot_operator.START_FORMAT)
            planned = operator.preview_setup(first_local)
            self.assertEqual(planned, tuple(slots))
            reviewed_scope = operator.preview_goal_scope(scope_path, planned)
            operator.prepare_setup(first_local, planned, scope_path, reviewed_scope)
            self.assertIn("OK", subprocess.check_output(
                ["/usr/bin/plutil", "-lint", str(directory / DEFINITION)], text=True, timeout=5))

            def command(action, *args):
                argv = ["pilot_operator.py", action, "--directory", str(directory), *map(str, args)]
                with (patch.object(pilot_operator, "PilotOperator", return_value=operator),
                      patch.object(sys, "argv", argv), redirect_stdout(StringIO()) as output):
                    self.assertEqual(pilot_operator.main(), 0)
                return json.loads(output.getvalue())

            initial = command("status")
            self.assertEqual(initial["state"], "ready")
            confirm = initial["confirmation"]
            self.assertEqual(command("start", "--confirm", confirm)["state"], "registered")
            program = plistlib.loads((directory / DEFINITION).read_bytes())["ProgramArguments"]
            for slot in (slots[0], slots[2]):
                now = slot + 3
                with (patch("sys.argv", program), patch("time.time", return_value=now),
                      patch("subprocess.run", side_effect=run), redirect_stdout(StringIO()) as output):
                    runpy.run_path(str(directory / RECORDER), run_name="__main__")
                    self.assertEqual(json.loads(output.getvalue())["nominal_at"], slot)

            now = slots[2] + DEADLINE + 10
            observed = command("status", "--calendar-log")
            self.assertEqual([row["state"] for row in observed["slots"]],
                             ["launchd_process_matched", "receipt_missing", "launchd_process_matched"])
            records = command("invocation-draft")
            for index in (0, 2):
                log = observed["slots"][index]["calendar_log"]
                self.assertFalse(log["trigger_proven"])
                records[index].update(source="launchd", invocation_id=f"fixture:invocation-{index}",
                                      ref=log["events"][0]["source_reference"], started_at=slots[index] + 1)
            invocations = root / "reviewed-invocations.json"
            invocations.write_text(json.dumps(records))
            options = ("--invocations", invocations, "--calendar-log")
            matched = command("status", *options)
            self.assertEqual(matched["trial_review"]["matched_slots"], 2)
            self.assertEqual(matched["trial_review"]["removal"], "owner_stop_due")
            self.assertEqual(matched["trial_review"]["stop_due_at"], slots[2] + DEADLINE + 1)
            self.assertEqual(operations, ["bootstrap"])
            self.assertEqual(matched["trial_review"]["missing_slots"], [slots[1]])
            self.assertTrue(matched["slots"][0]["calendar_log"]["invocation_reference"]["reread"])

            draft = command("recovery-draft", "--draft-slot", first, "--capture-before")
            self.assertEqual(draft["before"]["at"], now)
            self.assertFalse(draft["approval"]["approved"])
            owner = "fixture:owning-server"
            draft["before"].update(objective=goal["objective"], owning_server_ref=owner,
                                   output_ref="fixture:prior-output")
            now += 5
            applied_at = now
            with closing(open_fixture(store)) as db:
                before = read_goal(db, thread)
                proposal = preview(before, dict(thread_id=thread, operation="resume"))
                action_readback = apply_fixture(db, thread, proposal, proposal["confirmation"])
            with closing(open_fixture(store)) as independent:
                after = read_goal(independent, thread)
            self.assertEqual(after, action_readback)
            self.assertEqual((before["status"], after["status"]), ("blocked", "active"))
            self.assertEqual((after["created_at"], after["tokens_used"]), (before["created_at"], before["tokens_used"]))
            draft["approval"].update(approved=True, ref="fixture:action-approval", owning_server_ref=owner,
                                    created_at=before["created_at"], objective_sha256=scope["objective_sha256"],
                                    **{"from": applied_at - 1, "until": applied_at + 10})
            draft["resume"].update(request=dict(threadId=thread, status="active"), source=NATIVE_RESUME_SOURCE,
                                  result="applied", action_id="fixture:action", ref="fixture:status-write",
                                  approval_ref="fixture:action-approval", at=applied_at, owning_server_ref=owner,
                                  goal_readback=dict(action_readback, target=target))
            draft["after"].update(dict(after, target=target, owning_server_ref=owner, source=NATIVE_GOAL_SOURCE,
                                      turn_id="fixture:prior", ref="fixture:after-read", at=applied_at + 3))
            packet = root / "recovery-packet.json"
            packet.write_text(json.dumps(draft))
            now = applied_at + 4
            held_report = command("status", *options, "--recovery-packet", packet)
            held = held_report["trial_review"]["goal"]
            self.assertEqual(held["state"], "held")
            with self.assertRaisesRegex(ValueError, "verify a recovery packet"):
                operator.save_recovery_review(held_report)
            self.assertIn("native_resume_evidence", held)
            self.assertNotIn("artifact_sha256", held)
            artifact = root / "fixture-output.txt"
            artifact.write_text("New local output for the disposable Goal.")
            os.utime(artifact, (applied_at + 4, applied_at + 4))
            draft["after"].update(turn_id="fixture:successor", at=applied_at + 8)
            draft["work"].update(turn_id="fixture:successor", action_id="fixture:action", source=CONNECTOR_SOURCE,
                                status="completed", item_type="fileChange", item_id="fixture:write",
                                ref="fixture:work-readback", produced_at=applied_at + 4, at=applied_at + 9,
                                artifact=dict(path=artifact.name, sha256=digest(artifact.read_bytes())))
            packet.write_text(json.dumps(draft))
            now = applied_at + 10
            output = command("status", *options, "--recovery-packet", packet)
            self.assertEqual(output["trial_review"]["goal"]["state"], "source_review_required")
            self.assertEqual(output["trial_review"]["goal"]["artifact_sha256"], digest(artifact.read_bytes()))
            history = operator.save_recovery_review(output)
            self.assertEqual(history.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(history.read_bytes()), output["inspected_recovery_review"])
            checked_early = now
            original_history = history.read_bytes()
            with self.assertRaises(FileExistsError):
                operator.save_recovery_review(output)
            self.assertEqual(history.read_bytes(), original_history)

            now += 5
            stopped = command("stop", "--confirm", confirm)
            self.assertEqual(stopped["trial_review"]["removal"], "removed_waiting_for_later_read")
            now = slots[2] + DEADLINE + 660
            expired = command("status", *options, "--recovery-packet", packet)["trial_review"]["goal"]
            self.assertEqual(expired["state"], "held")
            self.assertIn("fresh", expired["reason"])
            pipe = root / "blocked-review.json"
            os.mkfifo(pipe)
            blocked = command("status", *options, "--recovery-review", pipe)["trial_review"]["goal"]
            self.assertEqual(blocked["state"], "held")
            self.assertIn("could not be read", blocked["reason"])
            tampered = root / "changed-review.json"
            tampered.write_text(json.dumps(dict(json.loads(original_history), output_sha256="0" * 64)))
            rejected = command("status", *options, "--recovery-review", tampered)["trial_review"]["goal"]
            self.assertEqual(rejected["state"], "held")
            self.assertIn("checksum", rejected["reason"])
            final = command("status", *options, "--recovery-review", history)
            self.assertEqual(final["trial_review"]["removal"], "absence_read_after_later_window")
            self.assertEqual(final["trial_review"]["goal"]["state"], "source_review_required")
            self.assertEqual(final["trial_review"]["goal"]["evidence_source"], "saved_review")
            self.assertEqual(final["trial_review"]["goal"]["reviewed_at"], checked_early)
            self.assertNotIn("artifact_sha256", final["trial_review"]["goal"])
            self.assertNotIn("inspected_recovery_review", final)
            self.assertEqual(final["trial_review"]["missing_slots"], [slots[1]])
            self.assertFalse(final["live_scheduler_proven"] or final["goal_recovery_proven"]
                             or final["trial_review"]["live_pilot_proven"])
            snapshot = operator.save_review(final)
            self.assertEqual(json.loads(snapshot.read_bytes()), dict(final, saved_review=True))
            if node := shutil.which("node"):
                viewer = Path(__file__).parent / "viewer" / "check.mjs"
                rendered = subprocess.check_output([node, str(viewer), f"--owner-walkthrough={snapshot}"],
                                                   text=True, timeout=10)
                self.assertIn("Owner walkthrough archive rendered", rendered)
            self.assertEqual(operations, ["bootstrap", "bootout"])
            self.assertFalse(registered)
            print("Owner rehearsal: two matched receipts, one missed slot, a disposable successor and verified "
                  "fixture rollback. The expired packet held and its saved review stayed historical.")
