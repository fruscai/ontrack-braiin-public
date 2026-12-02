"""Check owner timing controls with temporary state and a stub launchctl."""
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from io import StringIO
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from ontrack import digest
from pilot_operator import ACTIONS, START_FORMAT, PilotOperator
from pilot_timing_plan import TORONTO
from pilot_timing_recorder import DEADLINE, GOAL_CHECK_TIMEOUT, record
from pilot_workspace import DEFINITION, MANIFEST, RECORDER, inspect, prepare


class PilotOperatorTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.label = "local.ontrack.timing.operator-fixture"
        self.directory = Path(temporary.name).resolve() / "scheduler-pilot" / self.label
        self.now = int(time.time())
        first = (self.now // 600 + 144) * 600
        self.slots = [first, first + 600, first + 1200]
        self.calls = []
        self.loaded = False
        self.inspect_denied = False
        self.wrong_definition = False
        self.start_timeout = False
        self.stop_timeout = False
        self.calendar_matches = True

    def setup_operator(self, fixture=False):
        prepare(self.label, self.directory, self.slots, self.now, fixture=fixture)
        self.operator = PilotOperator(self.directory, run=self.command, now=lambda: self.now,
                                      calendar_matches=lambda _slots, _now: self.calendar_matches)
        self.target = f"gui/{self.operator.uid}/{self.label}"
        return self.operator.read()

    def test_setup_preview_and_preparation_reuse_the_exact_timing_plan(self):
        self.now = 1796158800
        operator = PilotOperator(self.directory, run=self.command, now=lambda: self.now)
        first = operator.suggested_start()
        slots = operator.preview_setup(first)
        self.assertEqual(tuple(next_at - at for at, next_at in zip(slots, slots[1:])), (600, 600))
        self.assertFalse(self.directory.exists())
        self.assertFalse(self.directory.parent.exists())
        with self.assertRaisesRegex(ValueError, "outside the clock change"):
            operator.preview_setup("2027-03-14 02:10")
        with self.assertRaisesRegex(ValueError, "outside the clock change"):
            operator.preview_setup("2027-11-07 01:10")
        with self.assertRaisesRegex(ValueError, "offset change"):
            operator.preview_setup("2027-03-14 01:50")
        different = datetime.fromtimestamp(slots[1], TORONTO).strftime(START_FORMAT)
        with self.assertRaisesRegex(ValueError, "Preview the plan again"):
            operator.prepare_setup(different, slots)
        self.now = slots[0]
        with self.assertRaisesRegex(ValueError, "exactly three future"):
            operator.prepare_setup(first, slots)
        self.assertFalse(self.directory.exists())
        self.now -= 60
        saved = operator.prepare_setup(first, slots)
        self.assertEqual(saved["slots"], list(slots))
        self.assertEqual({file.name for file in self.directory.iterdir()}, {MANIFEST, DEFINITION, RECORDER})
        self.assertEqual(plistlib.loads((self.directory / DEFINITION).read_bytes())["ProgramArguments"][-3:],
                         list(map(str, slots)))
        original = (self.directory / MANIFEST).read_bytes()
        with self.assertRaisesRegex(ValueError, "already exists"):
            operator.prepare_setup(first, slots)
        self.assertEqual((self.directory / MANIFEST).read_bytes(), original)
        self.assertEqual(self.calls, [])
        print("Setup preview created no files. Stale, changed and ambiguous times held. "
              "Preparing wrote one reviewed workspace and invoked zero OS commands.")

    def test_goal_scope_preview_binds_the_exact_reviewed_document(self):
        operator = PilotOperator(self.directory, run=self.command, now=lambda: self.now)
        first = operator.suggested_start()
        slots = operator.preview_setup(first)
        path = self.directory.parent.parent / "approved-scope.json"
        target = dict(id="fixture:scoped-setup", host="local")
        scope = {"version": 1, "read_only": True, "approved": True, "approval_ref": "fixture:approved",
                 "target": target, "objective_sha256": "a" * 64, "owner_paused": True,
                 "from": slots[0], "until": slots[2], "stall_after_seconds": 600}
        path.write_text(json.dumps(dict(scope, read_only=False)))
        with self.assertRaisesRegex(ValueError, "owner-approved read-only Goal scope"):
            operator.preview_goal_scope(path, slots)
        path.write_text(json.dumps(scope))
        preview = operator.preview_goal_scope(path, slots)
        self.assertEqual(preview["covered_starts"], list(slots[:2]))
        self.assertTrue(preview["owner_paused"])
        self.assertEqual(preview["target"], target)
        self.assertFalse(self.directory.exists())
        replacement = dict(scope, objective_sha256="b" * 64)
        path.write_text(json.dumps(replacement))
        with self.assertRaisesRegex(ValueError, "Goal scope changed"):
            operator.prepare_setup(first, slots, path, preview)
        self.assertFalse(self.directory.exists())
        path.write_text(json.dumps(scope, indent=4))
        reviewed = operator.prepare_setup(first, slots, path, preview)
        saved = self.directory / "goal-observer" / "scope.json"
        self.assertEqual(json.loads(saved.read_bytes()), scope)
        self.assertEqual(digest(saved.read_bytes()), preview["scope_sha256"])
        self.assertEqual(reviewed["goal_observer"]["files"]["scope.json"], preview["scope_sha256"])
        self.assertEqual(inspect(self.directory, self.now)["goal_scope_review"], preview)
        self.assertEqual(self.calls, [])
        print("Goal setup preview rejected a write scope and a changed objective. The staged read scope matched its reviewed digest.")

    def test_goal_source_preflight_binds_staged_read_and_never_qualifies_a_slot(self):
        target = dict(id="fixture:preflight-goal", host="local")
        scope = {"version": 1, "read_only": True, "approved": True, "approval_ref": "fixture:approved-read",
                 "target": target, "objective_sha256": "a" * 64, "owner_paused": False,
                 "from": self.now - 1, "until": self.now + 600, "stall_after_seconds": 600}
        manifest = prepare(self.label, self.directory, self.slots, self.now, goal_scope=scope)
        staged = manifest["goal_observer"]
        directory = self.directory / "goal-observer"
        probe = [staged["interpreter"], "-E", "-s", "-B", str(directory / "goal_stall_check.py"),
                 str(directory / "scope.json")]
        before = {path.relative_to(self.directory): path.read_bytes()
                  for path in self.directory.rglob("*") if path.is_file()}
        reply = dict(kind="goal_stall_check", target=target, objective_sha256=scope["objective_sha256"],
                     state="native_blocked", route_state="native_goal_read", reason="Fixture Goal is Blocked.",
                     checked_at=self.now, observed_at=self.now, turn="fixture:prior-turn", goal_status="blocked",
                     recovery_authorized=False, evidence_source="codex_app_server.thread/goal/get",
                     evidence_ref="fixture:independent-source")
        probes = []

        def run(command, **kwargs):
            if command[0] == "/bin/launchctl":
                self.assertEqual(command[1], "print")
                return self.command(command, **kwargs)
            self.assertEqual(command, probe)
            self.assertEqual(kwargs["timeout"], GOAL_CHECK_TIMEOUT)
            probes.append(command)
            return subprocess.CompletedProcess(command, 0, json.dumps(reply), "")

        self.operator = PilotOperator(self.directory, run=run, now=lambda: self.now,
                                      calendar_matches=lambda _slots, _now: True)
        self.target = f"gui/{self.operator.uid}/{self.label}"
        first = self.operator.read(include_goal_source=True)
        source = first["goal_source_preflight"]
        self.assertEqual((source["state"], source["turn"]), ("observed", "fixture:prior-turn"))
        self.assertEqual(source["scope_sha256"], staged["files"]["scope.json"])
        self.assertFalse(source["recovery_authorized"] or source["live_scheduler_proven"])
        self.assertEqual(first["trial_review"]["goal_observation"]["state"], "waiting")
        self.assertEqual(first["trial_review"]["matched_slots"], 0)
        reply["recovery_authorized"] = True
        rejected = self.operator.read(include_goal_source=True)
        self.assertEqual(rejected["goal_source_preflight"]["state"], "held")
        self.assertEqual(rejected["slots"], first["slots"])
        reply.update(recovery_authorized=False, evidence_ref="")
        unbound = self.operator.read(include_goal_source=True)
        self.assertIn("exact native source", unbound["goal_source_preflight"]["reason"])
        self.now = scope["until"]
        closed = self.operator.read(include_goal_source=True)
        self.assertIn("window is closed", closed["goal_source_preflight"]["reason"])
        self.assertEqual(len(probes), 3)
        self.assertEqual({path.relative_to(self.directory): path.read_bytes()
                          for path in self.directory.rglob("*") if path.is_file()}, before)
        self.assertEqual(set(self.calls), {"print"})
        print("Goal source preflight observed the staged read, rejected an action claim and skipped a closed window.")

    def command(self, args, **kwargs):
        self.assertEqual(args[0], "/bin/launchctl")
        self.assertEqual(kwargs["timeout"], 5 if args[1] == "print" else 10)
        self.calls.append(args[1])
        if args[1] == "print":
            self.assertEqual(args, ["/bin/launchctl", "print", self.target])
            if self.inspect_denied:
                return subprocess.CompletedProcess(args, 1, "", "Operation not permitted")
            if self.loaded:
                definition = self.directory / (DEFINITION if not self.wrong_definition else "different.plist")
                report = (f"{self.target} = {{\n\tpath = {definition}\n"
                          f"\tprogram = {self.directory / RECORDER}\n}}")
                return subprocess.CompletedProcess(args, 0, report, "")
            return subprocess.CompletedProcess(args, 113, "",
                f'Could not find service "{self.label}" in domain for user gui: {self.operator.uid}')
        journal = json.loads((self.directory / ACTIONS).read_text())
        if args[1] == "bootstrap":
            self.assertEqual(args, ["/bin/launchctl", "bootstrap", f"gui/{self.operator.uid}",
                                   str(self.directory / DEFINITION)])
            self.assertEqual(journal["actions"]["start"]["target"], self.target)
            if self.start_timeout:
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            self.loaded = True
        else:
            self.assertEqual(args, ["/bin/launchctl", "bootout", self.target])
            self.assertEqual(journal["actions"]["stop"]["target"], self.target)
            self.loaded = False
            if self.stop_timeout:
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        return subprocess.CompletedProcess(args, 0, "", "")

    def test_owner_start_overlap_and_exact_stop(self):
        report = self.setup_operator()
        self.assertEqual(report["state"], "ready")
        confirm = report["confirmation"]
        with self.assertRaisesRegex(ValueError, "approval no longer matches"):
            self.operator.act("start", "wrong")

        def start():
            try:
                return self.operator.act("start", confirm)["state"]
            except (BlockingIOError, ValueError):
                return "held"

        with ThreadPoolExecutor(2) as pool:
            first, second = pool.map(lambda _: start(), range(2))
        self.assertCountEqual((first, second), ("registered", "held"))
        self.assertEqual(self.calls.count("bootstrap"), 1)
        journal = self.directory / ACTIONS
        original = journal.read_bytes()
        altered = json.loads(original)
        altered["actions"]["start"]["target"] += "-another"
        journal.write_text(json.dumps(altered))
        with self.assertRaisesRegex(ValueError, "different service, command or time"):
            self.operator.act("stop", confirm)
        journal.write_bytes(original)
        self.wrong_definition = True
        with self.assertRaisesRegex(ValueError, "different_service"):
            self.operator.act("stop", confirm)
        self.assertNotIn("bootout", self.calls)
        self.wrong_definition = False
        self.stop_timeout = True
        new_source = self.directory.parent / "different-recorder-version"
        new_source.write_text("new checked-out source")
        with patch("pilot_operator.RECORDER_SOURCE", new_source):
            # A source update may hold a new start but must not strand a verified existing service.
            self.assertEqual(self.operator.read()["state"], "registered")
            stopped = self.operator.act("stop", confirm)
        self.assertEqual(stopped["state"], "removed")
        self.assertEqual(stopped["actions"]["stop"]["command_result"], "unverified")
        self.assertEqual(stopped["actions"]["stop"]["absence_readback"], stopped["service"])
        self.assertEqual(stopped["trial_review"]["removal"], "removed_waiting_for_later_read")
        self.assertFalse(stopped["live_scheduler_proven"] or stopped["goal_recovery_proven"])
        with self.assertRaisesRegex(ValueError, "removed"):
            self.operator.act("stop", confirm)
        self.assertEqual(self.calls.count("bootout"), 1)
        print("Stub confirmed one exact registration and one exact removal. Overlap and wrong service held.")

    def test_delayed_absence_reconciles_once_without_another_stop(self):
        import pilot_operator as cli

        prepared = self.setup_operator()
        confirmation = prepared["confirmation"]

        def delayed_stop(command, **kwargs):
            if command[1] == "bootout":
                self.inspect_denied = True
            return self.command(command, **kwargs)

        def invoke(operator, action):
            args = ["pilot_operator.py", action, "--directory", str(self.directory)]
            if action != "status":
                args += ["--confirm", confirmation]
            with (patch.object(cli, "PilotOperator", return_value=operator), patch.object(sys, "argv", args),
                  redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as error):
                try:
                    code = cli.main()
                except SystemExit as failure:
                    code = failure.code
            return code, json.loads(output.getvalue()) if output.getvalue() else None, error.getvalue()

        with patch("time.time", side_effect=lambda: self.now):
            self.assertEqual(self.operator.act("start", confirmation)["state"], "registered")
            self.operator.run = delayed_stop
            self.stop_timeout = True
            stopped = self.operator.act("stop", confirmation)
            self.assertEqual(stopped["state"], "service_unverified")
            self.assertEqual(stopped["actions"]["stop"]["command_result"], "unverified")
            journal = self.directory / ACTIONS
            original = journal.read_bytes()
            self.now = self.slots[-1] + DEADLINE + 602
            reopened = PilotOperator(self.directory, run=self.command, now=lambda: self.now,
                                     calendar_matches=lambda _slots, _now: True)
            code, _, error = invoke(reopened, "reconcile-stop")
            self.assertEqual(code, 2)
            self.assertIn("service_unverified", error)
            self.assertEqual(journal.read_bytes(), original)
            self.inspect_denied = False
            first = invoke(reopened, "status")[1]
            self.assertEqual(first["trial_review"]["removal"], "absence_without_stop_readback")
            self.assertEqual(journal.read_bytes(), original)
            code, reconciled, error = invoke(reopened, "reconcile-stop")
            self.assertEqual(code, 0, error)
            first_stop = reconciled["actions"]["stop"]
            self.assertEqual(first_stop["command_result"], "unverified")
            self.assertEqual(first_stop["initial_readback"], dict(state="service_unverified",
                checked_at=stopped["actions"]["stop"]["readback_at"]))
            self.assertEqual(first_stop["absence_readback"], reconciled["service"])
            self.assertEqual(reconciled["trial_review"]["removal"], "removed_waiting_for_later_read")
            self.assertEqual(reconciled["trial_review"]["removal_evidence"]["origin"], "reconciled")
            saved = journal.read_bytes()
            self.assertEqual(invoke(reopened, "reconcile-stop")[1]["trial_review"], reconciled["trial_review"])
            duplicate, _, duplicate_error = invoke(reopened, "stop")
            self.assertEqual(duplicate, 2)
            self.assertIn("cannot stop", duplicate_error)
            self.assertEqual(journal.read_bytes(), saved)
            self.now += 1
            final = invoke(reopened, "status")[1]
            self.assertEqual(final["trial_review"]["removal"], "absence_read_after_later_window")
            self.assertEqual(journal.read_bytes(), saved)
        self.assertEqual(self.calls.count("bootstrap"), 1)
        self.assertEqual(self.calls.count("bootout"), 1)
        self.assertFalse(final["trial_review"]["live_pilot_proven"])
        print("Timed-out Stop reconciled one exact later absence without another send. "
              "A distinct second read completed the fixture rollback comparison.")

    def test_disconnected_or_timeout_never_retries_start(self):
        report = self.setup_operator()
        confirm = report["confirmation"]
        self.inspect_denied = True
        with self.assertRaisesRegex(ValueError, "service_unverified"):
            self.operator.act("start", confirm)
        self.inspect_denied = False
        self.calendar_matches = False
        with self.assertRaisesRegex(ValueError, "calendar_mismatch"):
            self.operator.act("start", confirm)
        self.calendar_matches = True
        with patch.object(self.operator, "calendar_matches", side_effect=[True, False]):
            with self.assertRaisesRegex(ValueError, "Mac calendar changed before start"):
                self.operator.act("start", confirm)
        self.assertFalse((self.directory / ACTIONS).exists())
        self.start_timeout = True
        held = self.operator.act("start", confirm)
        self.assertEqual(held["state"], "start_unverified")
        restarted = PilotOperator(self.directory, run=self.command, now=lambda: self.now,
                                   calendar_matches=lambda _slots, _now: True)
        with self.assertRaisesRegex(ValueError, "start_unverified"):
            restarted.act("start", confirm)
        self.assertEqual(self.calls.count("bootstrap"), 1)
        self.assertNotIn("bootout", self.calls)
        self.assertEqual(restarted.read()["actions"]["start"]["command_result"], "unverified")
        self.loaded = True
        self.assertEqual(restarted.read()["state"], "registered")
        self.assertEqual(restarted.act("stop", confirm)["state"], "removed")
        print("Stub start timed out and stayed single-attempt across restart; exact later presence allowed rollback.")

    def test_fixture_entrypoint_and_altered_definition(self):
        report = self.setup_operator(fixture=True)
        self.assertEqual(report["state"], "fixture")
        entry = Path(__file__).with_name("pilot_operator.py")
        base = [sys.executable, "-B", str(entry)]
        arguments = ["--directory", str(self.directory)]
        observed = json.loads(subprocess.check_output([*base, "status", *arguments], text=True, timeout=10))
        self.assertEqual(observed["confirmation"], report["confirmation"])
        self.assertEqual(observed["trial_review"]["removal"], "fixture")
        self.assertEqual(observed["trial_review"]["goal"]["state"], "review_missing")
        with_calendar = json.loads(subprocess.check_output(
            [*base, "status", *arguments, "--calendar-log"], text=True, timeout=10))
        self.assertEqual([row["calendar_log"]["state"] for row in with_calendar["slots"]], ["fixture_only"] * 3)
        self.assertFalse(with_calendar["live_scheduler_proven"])
        malformed = self.directory / "bad-recovery.json"
        malformed.write_text("{")
        with_hold = json.loads(subprocess.check_output(
            [*base, "status", *arguments, "--recovery-review", str(malformed),
             "--invocations", str(malformed)], text=True, timeout=10))
        self.assertEqual(with_hold["slots"], observed["slots"])
        self.assertEqual(with_hold["trial_review"]["goal"]["state"], "held")
        self.assertIn("could not be verified", with_hold["trial_review"]["timing_hold"])
        denied = subprocess.run([*base, "start", *arguments, "--confirm", report["confirmation"]],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(denied.returncode, 2)
        self.assertIn("state is fixture", denied.stderr)
        self.assertFalse((self.directory / ACTIONS).exists())
        self.assertEqual(self.calls, [])

        path = self.directory / DEFINITION
        spec = plistlib.loads(path.read_bytes())
        spec["ProgramArguments"][0] = "/usr/bin/true"
        body = plistlib.dumps(spec)
        path.write_bytes(body)
        manifest = self.directory / MANIFEST
        updated = dict(json.loads(manifest.read_text()), definition_sha256=digest(body))
        manifest.write_text(json.dumps(updated))
        with self.assertRaisesRegex(ValueError, "reviewed timing-only definition"):
            self.operator.read()
        self.assertEqual(self.calls, [])

    def test_read_calendar_keeps_receipt_results_and_rejects_wrong_run(self):
        self.setup_operator()
        first = self.slots[0]
        self.now = first + 121
        baseline = self.operator.read()
        original = {path.name: path.read_bytes() for path in self.directory.iterdir()}
        notice = dict(eventType="logEvent", processImagePath="/sbin/launchd", processID=1,
                      timestamp=datetime.fromtimestamp(first + 2, timezone.utc).isoformat(),
                      eventMessage=f"fixture event for {self.target}", bootUUID="fixture:boot", category="fixture")
        log_output = "\n".join(json.dumps(row) for row in (notice, dict(count=1, finished=1)))

        def execute(args, **kwargs):
            if args[0] == "/bin/launchctl":
                self.assertEqual(args[1], "print")
                return self.command(args, **kwargs)
            self.assertEqual(args[:2], ["/usr/bin/log", "show"])
            self.assertIn(f"@{first}", args)
            return subprocess.CompletedProcess(args, 0, log_output, "")

        self.operator.run = execute
        report = self.operator.read(include_calendar=True)
        log_rows = [row.pop("calendar_log") for row in report["slots"]]
        self.assertEqual(report["slots"], baseline["slots"])
        self.assertEqual(report["trial_review"], baseline["trial_review"])
        self.assertEqual([row["state"] for row in log_rows], ["review_required", "window_open", "window_open"])
        self.assertEqual(log_rows[0]["events"][0]["message"], notice["eventMessage"])
        self.assertFalse(log_rows[0]["trigger_proven"])
        source = log_rows[0]["events"][0]["source_reference"]
        records = self.directory.parent / "invocations.json"
        invocation = dict(run_id=baseline["run_id"], job_label=self.label, mode="recorded", slot=first,
                          invocation_id="fixture:event", source="launchd", started_at=first + 2, ref=source)
        records.write_text(json.dumps([invocation]))
        linked = self.operator.read(records, include_calendar=True)["slots"][0]
        self.assertEqual(linked["calendar_log"]["invocation_reference"], dict(ref=source, reread=True))
        self.assertEqual(linked["state"], "receipt_missing")
        self.assertFalse(linked["calendar_log"]["trigger_proven"])
        different = "macos-log:" + ("0" * 64 if source[-1] != "0" else "1" * 64)
        records.write_text(json.dumps([dict(invocation, ref=different)]))
        held_reference = self.operator.read(records, include_calendar=True)["slots"][0]
        self.assertEqual(held_reference["calendar_log"]["invocation_reference"], dict(ref=different, reread=False))
        records.write_text(json.dumps([dict(invocation, ref="macos-log:invalid")]))
        malformed = self.operator.read(records, include_calendar=True)["slots"][0]
        self.assertEqual(malformed["invocation_hold"], "invalid macOS log reference")
        self.assertNotIn("supplied_invocation", malformed)
        with patch("pilot_operator.calendar_evidence", return_value=dict(run_id="fixture:other-run")):
            held = self.operator.read(include_calendar=True)
        self.assertEqual(held["slots"], baseline["slots"])
        self.assertIn("could not be matched", held["calendar_log_hold"])
        self.assertEqual({path.name: path.read_bytes() for path in self.directory.iterdir()}, original)
        self.assertTrue(all(call == "print" for call in self.calls))
        print("Operator re-read an exact event reference for a missed slot. Changed or malformed references held. "
              "No trigger or receipt was inferred.")

    def test_legacy_earlier_calendar_match_blocks_start_but_keeps_exact_stop(self):
        self.now = int(datetime(2026, 12, 1, 16, tzinfo=TORONTO).timestamp())
        first = int(datetime(2027, 12, 2, 16, tzinfo=TORONTO).timestamp())
        self.slots = [first, first + 600, first + 1200]
        with patch("pilot_timing_plan.first_calendar_slots", return_value=True):
            old = prepare(self.label, self.directory, self.slots, self.now)
        self.operator = PilotOperator(self.directory, run=self.command, now=lambda: self.now,
                                      calendar_matches=lambda _slots, _now: True)
        self.target = f"gui/{self.operator.uid}/{self.label}"
        report = self.operator.read()
        self.assertEqual(report["state"], "calendar_occurrence_mismatch")
        with self.assertRaisesRegex(ValueError, "calendar_occurrence_mismatch"):
            self.operator.act("start", report["confirmation"])
        self.assertNotIn("bootstrap", self.calls)
        self.assertFalse((self.directory / ACTIONS).exists())

        self.loaded = True
        self.operator.write_actions(dict(run_id=old["run_id"], manifest_sha256=report["confirmation"],
                                         actions=dict(start=dict(target=self.target, requested_at=self.now,
                                             command=self.operator.action_command("start", self.target)))))
        self.assertEqual(self.operator.read()["state"], "registered")
        self.assertEqual(self.operator.act("stop", report["confirmation"])["state"], "removed")
        self.assertEqual(self.calls.count("bootout"), 1)
        self.assertNotIn("bootstrap", self.calls)
        print("Legacy earlier-year match could be read and removed by exact target. "
              "New start held with zero bootstrap calls.")

    def test_open_window_marks_a_missing_receipt_after_its_deadline(self):
        try:
            import pilot_operator_gui as gui
        except ImportError:
            self.skipTest("Python/Tk is unavailable")
        accepted = self.setup_operator()
        self.operator.write_actions(dict(run_id=accepted["run_id"], manifest_sha256=accepted["confirmation"],
            actions=dict(start=dict(target=self.target, requested_at=self.now,
                                    command=self.operator.action_command("start", self.target)))))
        self.loaded = True
        for recorded in self.slots[:2]:
            with patch("time.time", return_value=recorded + 2):
                record(self.label, self.directory, self.slots, DEADLINE)
        matched_slot = self.slots[1]
        invocations = self.directory.parent / "invocation-fixture.json"
        invocations.write_text(json.dumps([dict(run_id=accepted["run_id"], job_label=self.label, mode="recorded",
            slot=matched_slot, invocation_id="fixture:gui-invocation", ref="fixture:gui-source",
            source="launchd", started_at=matched_slot + 1)]))
        before = {file.name: file.read_bytes() for file in self.directory.iterdir()}
        slot = self.slots[-1]
        self.now = slot - 5
        callbacks = {}
        root, table = MagicMock(), MagicMock()
        table.selection.return_value = ()
        table.get_children.return_value = ()

        def after(delay, callback):
            token = object()
            callbacks[token] = (delay, callback)
            return token

        def fire(delay, at):
            token, = (key for key, (expected, _) in callbacks.items() if expected == delay)
            _, callback = callbacks.pop(token)
            self.now = at
            callback()

        def submit(function, *args):
            future = Future()
            future.set_result(function(*args))
            return future

        def interact():
            fire(75, slot - 5)
            self.assertEqual(table.insert.call_args.kwargs["values"][-1], "Upcoming")
            fire(5000, slot)
            fire(75, slot)
            self.assertEqual(table.insert.call_args.kwargs["values"][-1], "Waiting for receipt")
            before_close = toolkit.Label.return_value.config.call_args_list
            self.assertFalse(any("Owner Stop due" in call.kwargs.get("text", "") for call in before_close))
            prints = len(self.calls)
            fire((DEADLINE + 1) * 1000, slot + DEADLINE)
            self.assertEqual(len(self.calls), prints)
            fire(1000, slot + DEADLINE + 1)
            fire(75, slot + DEADLINE + 1)
            self.assertEqual(table.insert.call_args.kwargs["values"][-1], "Receipt missing")
            labels = toolkit.Label.return_value.config.call_args_list
            self.assertTrue(any("Owner Stop due" in call.kwargs.get("text", "") for call in labels))
            self.assertEqual(table.insert.call_args_list[-3].kwargs["values"][-1],
                             "Receipt saved · Invocation unverified")
            self.assertEqual(table.insert.call_args_list[-2].kwargs["values"][-1],
                             "Receipt and invocation record match")
            table.selection.return_value = ("1",)
            table.bind.call_args.args[1](object())
            detail = toolkit.Label.return_value.config.call_args.kwargs["text"]
            receipt = before[f"timing-{matched_slot}.json"]
            self.assertIn("fixture:gui-invocation", detail)
            self.assertIn("Source reference · fixture:gui-source", detail)
            self.assertIn(f"Receipt SHA-256 · {digest(receipt)}", detail)
            self.assertEqual(callbacks, {})

        root.after.side_effect = after
        root.mainloop.side_effect = interact
        with (patch.object(gui.tk, "Tk", return_value=root),
              patch.object(gui, "ttk") as toolkit,
              patch.object(gui, "ThreadPoolExecutor") as pool):
            toolkit.Treeview.return_value = table
            pool.return_value.__enter__.return_value.submit.side_effect = submit
            gui.open_gui(self.operator, invocations)
        self.assertEqual({file.name: file.read_bytes() for file in self.directory.iterdir()}, before)
        self.assertEqual(set(self.calls), {"print"})
        print("Window changed from Waiting for receipt to Receipt missing and Owner Stop due without any action or write.")


    def test_owner_window_loads_invocations_without_disabling_stop(self):
        import pilot_operator as cli
        try:
            import pilot_operator_gui as gui
        except ImportError:
            self.skipTest("Python/Tk is unavailable")
        prepared = self.setup_operator()
        self.operator.write_actions(dict(run_id=prepared["run_id"], manifest_sha256=prepared["confirmation"],
            actions=dict(start=dict(target=self.target, requested_at=self.now,
                                    command=self.operator.action_command("start", self.target)))))
        self.loaded = True
        slot = self.slots[0]
        self.now = slot + DEADLINE + 1
        with patch("time.time", return_value=slot + 2):
            record(self.label, self.directory, self.slots, DEADLINE)
        source = self.directory / "pilot-invocation-draft.json"
        with (patch.object(cli, "PilotOperator", return_value=self.operator),
              patch.object(sys, "argv", ["pilot_operator.py", "invocation-draft", "--directory", str(self.directory)]),
              redirect_stdout(StringIO()) as output):
            self.assertEqual(cli.main(), 0)
        draft_rows = json.loads(output.getvalue())
        self.assertEqual([row["slot"] for row in draft_rows], self.slots)
        self.assertTrue(all(row["run_id"] == prepared["run_id"] and row["job_label"] == self.label
                            and row["mode"] == "recorded" for row in draft_rows))
        self.assertTrue(all(row[key] is None for row in draft_rows
                            for key in ("source", "invocation_id", "ref", "started_at")))
        self.assertFalse(source.exists())
        fifo = self.directory.parent / "invocations-fifo.json"
        os.mkfifo(fifo)
        before = {file.name: file.read_bytes() for file in self.directory.iterdir()}
        root, table = MagicMock(), MagicMock()
        table.selection.return_value = ()
        table.get_children.return_value = ()
        buttons, waiting, reads, timers = {}, [], [], {}

        def button(_parent, *, text, command):
            widget = MagicMock()
            buttons[text] = (widget, command)
            return widget

        def schedule(delay, callback):
            token = object()
            if delay == 75:
                waiting.append(callback)
            else:
                timers[token] = callback
            return token

        def submit(function, *args):
            future = Future()
            reads.append((future, function, args))
            return future

        def finish():
            future, function, args = reads.pop(0)
            future.set_result(function(*args))
            waiting.pop(0)()
            return future.result()

        def interact():
            result = finish()
            self.assertEqual(result["slots"][0]["state"], "timing_unverified")
            stop, _ = buttons["Stop pilot…"]
            load, choose = buttons["Open invocation records…"]
            _, save_draft = buttons["Save invocation draft"]
            stop.state.assert_called_with(["!disabled"])
            save_draft()
            self.assertEqual(json.loads(source.read_bytes()), draft_rows)
            self.assertEqual(source.stat().st_mode & 0o777, 0o600)
            blank = self.operator.read(source)
            self.assertEqual(blank["trial_review"]["matched_slots"], 0)
            draft_rows[0].update(invocation_id="fixture:invocation", ref="fixture:reviewed-source",
                                 source="launchd", started_at=slot + 1)
            draft_rows[1]["ref"] = "fixture:unfinished-review"
            source.write_text(json.dumps(draft_rows))
            before[source.name] = source.read_bytes()
            save_draft()
            self.assertEqual(source.read_bytes(), before[source.name])
            choose()
            self.assertEqual(len(reads), 0)
            token, = timers
            self.now = self.slots[1] + DEADLINE + 1
            timers.pop(token)()
            old_read, old_function, old_args = reads.pop(0)
            old_read.set_result(old_function(*old_args))
            finish_old_read = waiting.pop(0)
            choose()
            self.assertEqual(len(reads), 1)
            draws = table.insert.call_count
            finish_old_read()
            self.assertEqual(table.insert.call_count, draws)
            load.state.assert_called_with(["disabled"])
            stop.state.assert_called_with(["!disabled"])
            result = finish()
            self.assertEqual(result["slots"][0]["supplied_invocation"]["ref"], "fixture:reviewed-source")
            self.assertFalse(result["live_scheduler_proven"])
            self.assertEqual(result["trial_review"]["matched_slots"], 1)
            self.assertEqual(result["state"], "registered")
            self.assertEqual(result["trial_review"]["missing_slots"], [self.slots[1]])
            self.assertEqual(result["slots"][1]["invocation_hold"], "invocation ID is missing")
            self.assertNotIn("supplied_invocation", result["slots"][1])
            self.assertNotIn("supplied_invocation", result["slots"][2])
            self.assertEqual({file.name: file.read_bytes() for file in self.directory.iterdir()}, before)
            save, archive = buttons["Save review"]
            save.state.assert_called_with(["!disabled"])
            reads_before_save = tuple(self.calls)
            with self.assertRaisesRegex(ValueError, "pilot changed"):
                self.operator.save_review(dict(result, confirmation="0" * 64))
            with self.assertRaisesRegex(ValueError, "live proof claims"):
                self.operator.save_review(dict(result, live_scheduler_proven=True))
            self.assertEqual(list(self.directory.glob("pilot-review-*.json")), [])
            archive()
            filename, = self.directory.glob("pilot-review-*.json")
            saved = filename.read_bytes()
            self.assertEqual(json.loads(saved), dict(result, saved_review=True))
            self.assertTrue(filename.name.endswith(f"-{digest(saved)[:12]}.json"))
            self.assertEqual(filename.stat().st_mode & 0o777, 0o600)
            self.assertEqual(tuple(self.calls), reads_before_save)
            archive()
            self.assertEqual(list(self.directory.glob("pilot-review-*.json")), [filename])
            self.assertEqual(filename.read_bytes(), saved)
            stop.state.assert_called_with(["!disabled"])
            choose()
            stop.state.assert_called_with(["!disabled"])
            result = finish()
            self.assertEqual(result["slots"][0]["state"], "timing_unverified")
            self.assertEqual(result["trial_review"]["matched_slots"], 0)
            self.assertIn("could not be verified", result["trial_review"]["timing_hold"])
            stop.state.assert_called_with(["!disabled"])
            self.assertEqual(result["state"], "registered")

        root.after.side_effect = schedule
        root.after_cancel.side_effect = lambda token: timers.pop(token, None)
        root.mainloop.side_effect = interact
        with (patch.object(cli, "PilotOperator", return_value=self.operator),
              patch.object(sys, "argv", ["pilot_operator.py", "gui", "--directory", str(self.directory)]),
              patch.object(gui.tk, "Tk", return_value=root),
              patch.object(gui, "ttk") as toolkit,
              patch.object(gui, "ThreadPoolExecutor") as pool,
              patch.object(gui.filedialog, "askopenfilename", side_effect=["", str(source), str(fifo)])):
            toolkit.Button.side_effect = button
            toolkit.Treeview.return_value = table
            pool.return_value.__enter__.return_value.submit.side_effect = submit
            self.assertEqual(cli.main(), 0)
        self.assertEqual({file.name: file.read_bytes() for file in self.directory.iterdir()
                          if not file.name.startswith("pilot-review-")}, before)
        self.assertEqual(set(self.calls), {"print"})
        print("Public CLI and window prepared the same private invocation draft. "
              "One reviewed slot matched, blank and unfinished rows stayed held, and Stop stayed available.")


    def test_owner_window_saves_only_the_selected_blocked_slot(self):
        try:
            import pilot_operator_gui as gui
        except ImportError:
            self.skipTest("Python/Tk is unavailable")
        report = self.setup_operator(fixture=True)
        target = {"id": "fixture:selected-goal", "host": "local"}
        slot = self.slots[0]
        report.update(state="registered", mode="recorded", goal_observer_target=target, checked_at=self.slots[2])
        report["slots"][0]["goal_check"] = dict(kind="goal_stall_check", state="native_blocked",
            goal_status="blocked", target=target, evidence_source="codex_app_server.thread/goal/get",
            observed_at=slot+1, checked_at=slot+2, evidence_ref="fixture:old-read", turn="fixture:old-turn",
            objective_sha256="a"*64, recovery_authorized=False, reason="Fixture Blocked observation.",
            native_identity=dict(created_at=slot-50, updated_at=slot-3, tokens_used=3, time_used_seconds=1))
        operator = MagicMock()
        operator.now.return_value = report["checked_at"]
        operator.read.return_value = report
        operator.save_recovery_draft.return_value = dict(report, recovery_draft_notice="Fixture draft saved.")
        table, root = MagicMock(), MagicMock()
        table.get_children.return_value = []
        table.selection.return_value = ()
        callbacks, buttons = [], {}

        def button(_parent, *, text, command):
            widget = MagicMock()
            buttons[text] = widget, command
            return widget

        def after(delay, callback):
            if delay == 75:
                callbacks.append(callback)
            return object()

        def submit(function, *args):
            finished = Future()
            finished.set_result(function(*args))
            return finished

        def interact():
            callbacks.pop(0)()
            draft, save = buttons["Save recovery draft"]
            stop, _ = buttons["Stop pilot…"]
            draft.state.assert_called_with(["disabled"])
            table.selection.return_value = ("1",)
            table.bind.call_args.args[1](object())
            draft.state.assert_called_with(["disabled"])
            table.selection.return_value = ("0",)
            table.bind.call_args.args[1](object())
            draft.config.assert_called_with(text="Save selected draft")
            draft.state.assert_called_with(["!disabled"])
            save()
            draft.state.assert_called_with(["disabled"])
            stop.state.assert_called_with(["!disabled"])
            operator.save_recovery_draft.assert_called_once_with(
                report, None, None, recovery_packet_path=None, scheduled_slot=slot, capture_before=False)
            callbacks.pop(0)()
            draft.state.assert_called_with(["!disabled"])
            capture, capture_read = buttons["Capture before read"]
            capture.state.assert_called_with(["!disabled"])
            capture_read()
            stop.state.assert_called_with(["!disabled"])
            operator.save_recovery_draft.assert_called_with(
                operator.save_recovery_draft.return_value, None, None, recovery_packet_path=None,
                scheduled_slot=slot, capture_before=True)
            callbacks.pop(0)()
            save_review, write_review = buttons["Save recovery review"]
            save_review.state.assert_called_with(["disabled"])
            _, open_packet = buttons["Open recovery packet…"]
            _, open_saved = buttons["Open saved recovery…"]
            inspected = dict(report, inspected_recovery_review={"review_sha256": "a" * 64})
            operator.read.return_value = inspected
            with patch.object(gui.filedialog, "askopenfilename", return_value=str(self.directory / "packet.json")):
                open_packet()
            callbacks.pop(0)()
            operator.read.assert_called_with(None, None, False,
                recovery_packet_path=self.directory / "packet.json", include_goal_source=False)
            save_review.state.assert_called_with(["!disabled"])
            write_review()
            operator.save_recovery_review.assert_called_once_with(inspected)
            operator.read.return_value = report
            with patch.object(gui.filedialog, "askopenfilename", return_value=str(self.directory / "history.json")):
                open_saved()
            callbacks.pop(0)()
            operator.read.assert_called_with(None, self.directory / "history.json", False,
                recovery_packet_path=None, include_goal_source=False)
            save_review.state.assert_called_with(["disabled"])
            stop.state.assert_called_with(["!disabled"])

        root.after.side_effect = after
        root.mainloop.side_effect = interact
        with (patch.object(gui.tk, "Tk", return_value=root), patch.object(gui, "ttk") as toolkit,
              patch.object(gui, "ThreadPoolExecutor") as executor):
            toolkit.Treeview.return_value = table
            toolkit.Button.side_effect = button
            executor.return_value.__enter__.return_value.submit.side_effect = submit
            gui.open_gui(operator)
        operator.act.assert_not_called()
        print("Owner window held a missing slot, saved the selected Blocked slot and left Stop available.")

if __name__ == "__main__":
    unittest.main()
