"""Timing recorder tests using only an isolated temporary destination."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import datetime
from io import StringIO
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from goal_recovery_review import review
from ontrack import digest
from pilot_operator import ACTIONS, PilotOperator
from pilot_timing_plan import plan
from pilot_timing_recorder import DEADLINE, record
from pilot_workspace import DEFINITION, RECORDER, inspect, prepare


class TimingRecorder(unittest.TestCase):
    def test_prepared_slot_reads_only_the_approved_goal_after_owned_start(self):
        label = "local.ontrack.timing.scoped-goal-fixture"
        first = int(datetime.fromisoformat("2026-12-03T18:10:00-05:00").timestamp())
        slots = [first, first+600, first+1200]
        target = dict(id="fixture:approved-goal-thread", host="local")
        scope = {"version": 1, "read_only": True, "approved": True, "approval_ref": "fixture:scope",
                 "target": target, "objective_sha256": digest(b"fixture objective"),
                 "from": first-20, "until": first+1800, "owner_paused": False, "stall_after_seconds": 600}
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp).resolve() / "scheduler-pilot" / label
            args = plan(label, destination, slots, first - 10)["ProgramArguments"]
            manifest = prepare(label, destination, slots, first - 10, goal_scope=scope)
            service = f"gui/{os.getuid()}/{label}"
            os_print = f"{service} = {{\n path = {destination/DEFINITION}\n program = {destination/RECORDER}\n pid = {os.getpid()}\n}}"
            print_service = ("/bin/launchctl", "print", service)
            blame_service = ("/bin/launchctl", "blame", service)
            os_queries = [print_service, blame_service, print_service]
            goal_folder = destination / "goal-observer"
            probe = (manifest["goal_observer"]["interpreter"], "-E", "-s", "-B",
                     str(goal_folder / "goal_stall_check.py"), str(goal_folder / "scope.json"))

            def invoke(at):
                def execute(command, **kwargs):
                    self.assertEqual(kwargs["timeout"], 5 if tuple(command) in os_queries else 20)
                    if tuple(command) in os_queries:
                        response = os_print if tuple(command) == print_service else "fixture debug reason"
                        return subprocess.CompletedProcess(command, 0, response, "")
                    self.assertEqual(tuple(command), probe)
                    return subprocess.CompletedProcess(command, 0, json.dumps(dict(
                        kind="goal_stall_check", target=target, objective_sha256=scope["objective_sha256"],
                        checked_at=at, observed_at=at, recovery_authorized=False, state="native_blocked",
                        goal_status="blocked", turn="fixture:prior", evidence_ref="fixture:baseline",
                        evidence_source="codex_app_server.thread/goal/get", reason="Fixture Goal is Blocked.",
                        native_identity=dict(created_at=first - 60, updated_at=first - 10,
                                             tokens_used=73, time_used_seconds=12))), "")
                with (patch("sys.argv", args), patch("time.time", return_value=at),
                      patch("subprocess.run", side_effect=execute) as runner, redirect_stdout(StringIO())):
                    runpy.run_path(str(destination / RECORDER), run_name="__main__")
                return [tuple(call.args[0]) for call in runner.call_args_list]

            self.assertEqual(invoke(first + 7), os_queries)
            self.assertFalse((destination / f"goal-check-{first}.json").exists())
            journal = dict(run_id=manifest["run_id"],
                           manifest_sha256=digest((destination/"manifest.json").read_bytes()),
                           actions=dict(start=dict(target=service, requested_at=first - 5,
                               command=["/bin/launchctl", "bootstrap", f"gui/{os.getuid()}", str(destination / DEFINITION)])))
            (destination / ACTIONS).write_text(json.dumps(journal))
            self.assertEqual(invoke(slots[1] + 7), [print_service, probe, blame_service, print_service])
            report = inspect(destination, slots[1] + 9)
            self.assertEqual(report["goal_observer_target"], target)
            self.assertEqual(report["slots"][1]["goal_check"]["state"], "native_blocked")
            self.assertFalse(report["slots"][1]["goal_check"]["recovery_authorized"])
            self.assertFalse(report["goal_recovery_proven"] or report["live_scheduler_proven"])

            def read_os(command, **_):
                self.assertEqual(tuple(command), print_service)
                return subprocess.CompletedProcess(command, 0, os_print, "")

            entry = Path(__file__).with_name("pilot_operator.py")
            before = {child.name: child.read_bytes() for child in destination.iterdir() if child.is_file()}
            with (patch("sys.argv", [str(entry), "recovery-draft", "--directory", str(destination)]),
                  patch("time.time", return_value=slots[1] + 9), patch("subprocess.run", side_effect=read_os),
                  redirect_stdout(StringIO()) as captured):
                with self.assertRaises(SystemExit) as result:
                    runpy.run_path(str(entry), run_name="__main__")
                self.assertEqual(result.exception.code, 0)
            packet = json.loads(captured.getvalue())
            self.assertEqual(packet["pilot"]["slot"], slots[1])
            self.assertEqual(packet["before"]["tokens_used"], 73)
            self.assertIsNone(packet["before"]["objective"])
            self.assertFalse(packet["approval"]["approved"])
            held = review(packet, destination, slots[1] + 9)
            self.assertEqual((held["state"], held["code"]), ("held", "baseline_objective_unproven"))
            self.assertEqual({child.name: child.read_bytes() for child in destination.iterdir() if child.is_file()}, before)

            operator = PilotOperator(destination, run=read_os, now=lambda: slots[1] + 9)
            visible = operator.read()
            self.assertIn("Draft saved", operator.save_recovery_draft(visible)["recovery_draft_notice"])
            saved = destination / f"recovery-draft-{slots[1]}.json"
            self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(saved.read_bytes()), packet)
            sealed = saved.read_bytes()
            self.assertIn("already exists", operator.save_recovery_draft(visible)["recovery_draft_notice"])
            self.assertEqual(saved.read_bytes(), sealed)
            owner = "fixture:Owning-server"
            packet["before"].update(objective="fixture objective", owning_server_ref=owner,
                                    output_ref="fixture:original-output")
            active = dict(target=target, status="active", objective=packet["before"]["objective"],
                          created_at=first - 60, tokens_used=73, time_used_seconds=12)
            at = slots[1] + 15
            packet["after"].update(active, source="codex_app_server.thread/goal/get", owning_server_ref=owner,
                                   ref="fixture:native-after", turn_id="fixture:successor", at=at + 8)
            packet["approval"].update({"approved": True, "ref": "fixture:owner-approval", "from": at - 1,
                                       "until": at + 10, "owning_server_ref": owner,
                                       "objective_sha256": scope["objective_sha256"], "created_at": first - 60})
            packet["resume"].update(source="codex_app_server.thread/goal/set", owning_server_ref=owner,
                request=dict(threadId=target["id"], status="active"), result="applied", action_id="fixture:one-action",
                ref="fixture:resume-readback", approval_ref="fixture:owner-approval", at=at, goal_readback=active)
            artifact = destination / "successor-output.txt"
            artifact.write_text("Fixture successor output.")
            os.utime(artifact, (at + 3, at + 3))
            packet["work"].update(source="desktop_codex.read_thread", status="completed", item_type="fileChange",
                turn_id="fixture:successor", action_id="fixture:one-action", ref="fixture:independent-work",
                item_id="fixture:file-change", at=at + 7, produced_at=at + 3,
                artifact=dict(path=artifact.name, sha256=digest(artifact.read_bytes())))
            answer = destination / "completed-fixture-packet.json"
            answer.write_text(json.dumps(packet))

            def status_with_packet(observed_at=at + 12):
                argv = [str(entry), "status", "--directory", str(destination), "--recovery-packet", str(answer)]
                with (patch("sys.argv", argv), patch("time.time", return_value=observed_at),
                      patch("subprocess.run", side_effect=read_os), redirect_stdout(StringIO()) as captured):
                    with self.assertRaises(SystemExit) as result:
                        runpy.run_path(str(entry), run_name="__main__")
                    self.assertEqual(result.exception.code, 0)
                return json.loads(captured.getvalue())

            matching = status_with_packet()
            self.assertFalse(matching["trial_review"]["live_pilot_proven"])
            proof = matching["trial_review"]["goal"]
            self.assertEqual((proof["state"], proof["evidence_source"]), ("source_review_required", "packet"))
            self.assertEqual(proof["artifact_sha256"], digest(artifact.read_bytes()))
            missing_successor = deepcopy(packet)
            missing_successor["after"]["turn_id"] = packet["before"]["turn_id"]
            answer.write_text(json.dumps(missing_successor))
            waiting_work = status_with_packet()["trial_review"]["goal"]
            self.assertEqual(waiting_work["state"], "held")
            self.assertIn("distinct successor", waiting_work["reason"])
            self.assertEqual(waiting_work["native_resume_evidence"], proof["native_resume_evidence"])
            self.assertNotIn("artifact_sha256", waiting_work)
            missing_successor["resume"]["result"] = "admitted"
            answer.write_text(json.dumps(missing_successor))
            admission = status_with_packet()["trial_review"]["goal"]
            self.assertEqual(admission["state"], "held")
            self.assertNotIn("native_resume_evidence", admission)
            answer.write_text(json.dumps(packet))
            later = at + 720

            capture_at = later - 2
            reply = dict(report["slots"][1]["goal_check"], route_state="native_goal_read",
                         observed_at=capture_at, checked_at=capture_at, evidence_ref="fixture:fresh-blocked-read")

            def probe_os(command, **kwargs):
                if tuple(command) == probe:
                    return subprocess.CompletedProcess(command, 0, json.dumps(reply), "")
                return read_os(command, **kwargs)

            def preview_at(slot=None, capture=False):
                args = [str(entry), "recovery-draft", "--directory", str(destination)]
                if slot is not None:
                    args += ["--draft-slot", str(slot)]
                if capture:
                    args.append("--capture-before")
                selected_time = capture_at if capture else later - 4
                with (patch("sys.argv", args), patch("time.time", return_value=selected_time),
                      patch("subprocess.run", side_effect=probe_os if capture else read_os),
                      redirect_stdout(StringIO()) as out,
                      redirect_stderr(StringIO()) as err):
                    with self.assertRaises(SystemExit) as result:
                        runpy.run_path(str(entry), run_name="__main__")
                return result.exception.code, out.getvalue(), err.getvalue()

            self.assertIn("latest fresh Blocked Goal", preview_at()[2])
            self.assertIn("exact recorded Blocked Goal", preview_at(slots[2])[2])
            code, output, error = preview_at(slots[1])
            self.assertEqual(code, 0, error)
            historical = json.loads(output)
            self.assertEqual(historical["pilot"]["scheduled_goal"], packet["pilot"]["scheduled_goal"])
            self.assertTrue(historical["pilot"]["fresh_before_required"])
            self.assertEqual(historical["before"]["turn_id"], packet["before"]["turn_id"])
            self.assertTrue(all(historical["before"][key] is None for key in ("at", "ref", "source", "created_at")))
            self.assertFalse(historical["approval"]["approved"])
            original_reply = deepcopy(reply)
            for update, reason in (
                ({"turn": "fixture:wrong-turn"}, "same Blocked Goal"),
                ({"evidence_ref": packet["before"]["ref"]}, "fresh, distinct"),
                ({"native_identity": dict(reply["native_identity"], tokens_used=72)}, "creation time or usage"),
                ({"state": "source_held", "route_state": "method_present_transport_missing",
                  "reason": "Fixture owning Desktop transport unavailable."}, "owning Desktop transport unavailable"),
            ):
                reply.update(update)
                code, output, error = preview_at(slots[1], capture=True)
                self.assertEqual((code, output), (2, ""))
                self.assertIn(reason, error)
                reply.update(original_reply)
            code, output, error = preview_at(slots[1], capture=True)
            self.assertEqual(code, 0, error)
            captured_before = json.loads(output)
            self.assertEqual(captured_before["pilot"], historical["pilot"])
            self.assertEqual(captured_before["before"]["at"], capture_at)
            self.assertEqual(captured_before["before"]["ref"], reply["evidence_ref"])
            self.assertEqual(captured_before["before"]["created_at"], first - 60)
            self.assertIsNone(captured_before["before"]["owning_server_ref"])
            self.assertIsNone(captured_before["before"]["objective"])
            self.assertFalse(captured_before["approval"]["approved"])
            self.assertIsNone(captured_before["resume"]["result"])
            self.assertFalse(list(destination.glob("recovery-draft-*-before-read-*.json")))
            capture_operator = PilotOperator(destination, run=probe_os, now=lambda: capture_at)
            capture_view = capture_operator.read()
            made = capture_operator.save_recovery_draft(capture_view, scheduled_slot=slots[1], capture_before=True)
            self.assertIn("Draft saved", made["recovery_draft_notice"])
            captured_file, = destination.glob("recovery-draft-*-before-read-*.json")
            self.assertEqual(json.loads(captured_file.read_bytes()), captured_before)
            self.assertEqual(captured_file.stat().st_mode & 0o777, 0o600)
            reply["turn"] = "fixture:wrong-turn"
            held = capture_operator.save_recovery_draft(capture_view, scheduled_slot=slots[1], capture_before=True)
            self.assertIn("same Blocked Goal", held["recovery_draft_notice"])
            self.assertEqual(list(destination.glob("recovery-draft-*-before-read-*.json")), [captured_file])
            reply.update(original_reply)
            historical_operator = PilotOperator(destination, run=read_os, now=lambda: later - 4)
            self.assertIn("Draft saved", historical_operator.save_recovery_draft(
                historical_operator.read(), scheduled_slot=slots[1])["recovery_draft_notice"])
            late_draft = destination / f"recovery-draft-{slots[1]}-fresh-before.json"
            self.assertEqual(json.loads(late_draft.read_bytes()), historical)
            self.assertEqual(late_draft.stat().st_mode & 0o777, 0o600)
            self.assertEqual(saved.read_bytes(), sealed)
            original_reuse = deepcopy(packet)
            original_reuse["pilot"] = historical["pilot"]
            answer.write_text(json.dumps(original_reuse))
            self.assertIn("fresh before-action observation", status_with_packet()["trial_review"]["goal"]["reason"])
            answer.write_text(json.dumps(packet))
            expired = status_with_packet(later + 12)["trial_review"]["goal"]
            self.assertEqual(expired["state"], "held")
            self.assertIn("distinct, fresh", expired["reason"])
            fresh_packet = deepcopy(packet)
            fresh_packet["pilot"] = historical["pilot"]
            fresh_packet["before"].update(captured_before["before"])
            fresh_packet["before"].update(objective="fixture objective", owning_server_ref=owner,
                                          output_ref="fixture:original-output")
            fresh_packet["resume"]["at"] = later
            fresh_packet["approval"].update({"from": later - 1, "until": later + 10})
            fresh_packet["after"]["at"] = later + 8
            fresh_packet["work"].update(at=later + 7, produced_at=later + 3)
            os.utime(artifact, (later + 3, later + 3))
            answer.write_text(json.dumps(fresh_packet))
            refreshed = status_with_packet(later + 12)
            later_proof = refreshed["trial_review"]["goal"]
            self.assertEqual(later_proof["state"], "source_review_required")
            self.assertEqual(later_proof["refreshed_baseline"], dict(
                scheduled_at=packet["before"]["at"], before_at=later - 2))
            self.assertEqual(later_proof["artifact_sha256"], digest(artifact.read_bytes()))
            self.assertFalse(refreshed["trial_review"]["live_pilot_proven"])
            for section, change, reason in (
                ("before", {"ref": packet["before"]["ref"]}, "original observation time"),
                ("before", {"tokens_used": 72}, "creation time or usage"),
                ("pilot", {"scheduled_goal": dict(fresh_packet["pilot"]["scheduled_goal"], sha256="a" * 64)},
                 "scheduled Goal reference, time or digest"),
            ):
                altered = deepcopy(fresh_packet)
                altered[section].update(change)
                answer.write_text(json.dumps(altered))
                held = status_with_packet(later + 12)["trial_review"]["goal"]
                self.assertEqual(held["state"], "held")
                self.assertIn(reason, held["reason"])
                self.assertNotIn("artifact_sha256", held)
            print("Public CLI captured fresh before-action evidence into a private draft without approval. "
                  "Wrong turn, copied source, reset usage, missing transport and wrong scheduled digest held.")
            answer.write_text(json.dumps(packet))
            artifact.write_text("Edited after the prior review.")
            os.utime(artifact, (at + 3, at + 3))
            stale = status_with_packet()
            self.assertEqual(stale["slots"], matching["slots"])
            self.assertEqual(stale["trial_review"]["goal"]["state"], "held")
            self.assertIn("digest or write time differs", stale["trial_review"]["goal"]["reason"])
            self.assertEqual(stale["trial_review"]["goal"]["native_resume_evidence"], proof["native_resume_evidence"])
            self.assertNotIn("artifact_sha256", stale["trial_review"]["goal"])
            self.assertEqual(saved.read_bytes(), sealed)
            path = destination / f"goal-check-{slots[1]}.json"
            forged = json.loads(path.read_bytes())
            forged["check"]["recovery_authorized"] = True
            path.write_text(json.dumps(forged))
            report = inspect(destination, slots[1] + 9)["slots"][1]
            self.assertEqual(report["state"], "launchd_process_matched")
            self.assertNotIn("goal_check", report)
            self.assertIn("could not be verified", report["goal_check_hold"])
            self.assertIn("latest fresh Blocked Goal", operator.save_recovery_draft(visible)["recovery_draft_notice"])
            self.assertEqual(saved.read_bytes(), sealed)
            print("Staged recorder ran one scoped, read-only probe after the stub OS and owner bindings. "
                  "The exact-slot draft stayed unapproved. Duplicate export and a forged action flag held.")

    def test_staged_recorder_matches_launchd_only_to_the_observed_pid(self):
        label = "local.ontrack.timing.process-fixture"
        first = int(datetime.fromisoformat("2026-12-03T18:10:00-05:00").timestamp())
        slots = [first, first + 600, first + 1200]
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp).resolve() / "scheduler-pilot" / label
            args = plan(label, destination, slots, first - 10)["ProgramArguments"]
            prepare(label, destination, slots, first - 10)
            target = f"gui/{os.getuid()}/{label}"

            initial_query = ["/bin/launchctl", "print", target]
            blame_query = ["/bin/launchctl", "blame", target]

            def invoke(when, reported_pid, *, final_pid=None):
                pids = iter([reported_pid, final_pid if final_pid is not None else reported_pid])

                def execute(command, **kwargs):
                    self.assertEqual(kwargs, dict(capture_output=True, text=True, timeout=5))
                    if command == blame_query:
                        return subprocess.CompletedProcess(command, 0, "fixture calendar reason\n", "")
                    self.assertEqual(command, initial_query)
                    response = (f"{target} = {{\n\tpath = {destination / DEFINITION}\n"
                                f"\tprogram = {destination / RECORDER}\n\tpid = {next(pids)}\n"
                                "\timmediate reason = fixture-cause\n}")
                    return subprocess.CompletedProcess(command, 0, response, "")

                with (patch("sys.argv", args), patch("time.time", return_value=when),
                      patch("subprocess.run", side_effect=execute) as run,
                      redirect_stdout(StringIO())):
                    runpy.run_path(str(destination / RECORDER), run_name="__main__")
                return [call.args[0] for call in run.call_args_list]

            expected = [initial_query, blame_query, initial_query]
            self.assertEqual(invoke(first + 10, os.getpid()), expected)
            sidecar = destination / f"invocation-{first}.json"
            original = sidecar.read_bytes()
            observed = inspect(destination, first + 11)
            matched = observed["slots"][0]
            self.assertEqual((matched["state"], matched["launchd_pid"], matched["launchd_reason"]),
                             ("launchd_process_matched", os.getpid(), "fixture-cause"))
            reason_path = destination / f"launch-reason-{first}.json"
            self.assertEqual(matched["launch_reason_debug"], "fixture calendar reason")
            self.assertEqual(matched["launch_reason_sha256"], digest(reason_path.read_bytes()))
            self.assertIn("trigger cause is unverified", matched["reason"])
            self.assertFalse(observed["live_scheduler_proven"] or observed["goal_recovery_proven"])
            self.assertEqual(invoke(slots[1] + 10, os.getpid() + 1), [initial_query])
            no_proof = inspect(destination, slots[1] + 10)
            self.assertEqual(no_proof["slots"][1]["state"], "timing_unverified")
            self.assertFalse((destination / f"invocation-{slots[1]}.json").exists())
            self.assertEqual(sidecar.read_bytes(), original)
            self.assertEqual(invoke(slots[2] + 15, os.getpid(), final_pid=os.getpid() + 1), expected)
            changed_pid = inspect(destination, slots[2] + 16)["slots"][2]
            self.assertEqual(changed_pid["state"], "launchd_process_matched")
            self.assertNotIn("launch_reason_debug", changed_pid)
            self.assertFalse((destination / f"launch-reason-{slots[2]}.json").exists())

            forged = json.loads(reason_path.read_bytes())
            forged["invocation_sha256"] = "0" * 64
            reason_path.write_text(json.dumps(forged))
            held = inspect(destination, slots[2] + 16)["slots"][0]
            self.assertEqual(held["state"], "launchd_process_matched")
            self.assertNotIn("launch_reason_debug", held)
            self.assertIn("could not be verified", held["launch_reason_hold"])

            wrong = json.loads(original)
            wrong["timing_sha256"] = "0" * 64
            sidecar.write_text(json.dumps(wrong))
            held = inspect(destination, slots[1] + 10)["slots"][0]
            self.assertEqual(held["state"], "timing_unverified")
            self.assertIn("did not identify", held["reason"])
            print("Staged CLI saved the debug reason for the matching PID; PID and digest changes held. "
                  "The trigger stayed unverified.")

    def test_generated_arguments_and_replay_guard(self):
        label = "local.ontrack.timing.fixture"
        first = int(datetime.fromisoformat("2026-11-30T18:10:00-05:00").timestamp())
        slots = [first + offset for offset in (0, 600, 1200)]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            destination = root / "scheduler-pilot" / label
            args = plan(label, destination, slots, first - 1)["ProgramArguments"]
            destination.mkdir(parents=True)
            recorder = destination / "timing-only-recorder"
            shutil.copyfile(Path(__file__).with_name("pilot_timing_recorder.py"), recorder)

            def invoke(clock):
                out, err = StringIO(), StringIO()
                with patch("sys.argv", args), patch("time.time", side_effect=clock), \
                        redirect_stdout(out), redirect_stderr(err):
                    try:
                        runpy.run_path(str(recorder), run_name="__main__")
                    except SystemExit as result:
                        return result.code, err.getvalue().strip()
                return 0, json.loads(out.getvalue())

            for at in (first - 1, first + 121, first + 1321):
                self.assertEqual(invoke([at]), (2, "outside the exact pilot slot window"))
            self.assertEqual(list(destination.iterdir()), [recorder])
            self.assertEqual(invoke([first + 119, first + 120, first + 121])[0], 2)
            self.assertEqual(list(destination.iterdir()), [recorder])
            payload = dict(kind="timing_only", label=label, nominal_at=first,
                           started_at=first, finished_at=first + 1)
            self.assertEqual(invoke([first, first + 1, first + 1]), (0, payload))
            saved = destination / f"timing-{first}.json"
            original = saved.read_bytes()
            self.assertEqual(json.loads(original), payload)
            self.assertEqual(invoke([first + 2]), (2, "timing receipt already exists for this slot"))
            self.assertEqual(saved.read_bytes(), original)
            result = subprocess.run([sys.executable, *args, "--replay-at", str(first)],
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 2)
            self.assertIn("unrecognized arguments: --replay-at", result.stderr)
            self.assertEqual(saved.read_bytes(), original)

            def attempt():
                try:
                    record(label, destination, slots, 120)
                    return "saved"
                except FileExistsError:
                    return "duplicate"

            with patch("time.time", return_value=slots[1] + 120), ThreadPoolExecutor(5) as pool:
                self.assertCountEqual(list(pool.map(lambda _: attempt(), range(5))),
                                      ["saved", "duplicate", "duplicate", "duplicate", "duplicate"])
            self.assertEqual({p.name for p in destination.iterdir()},
                             {recorder.name, saved.name, f"timing-{slots[1]}.json"})
            self.assertEqual(saved.read_bytes(), original)
            print(f"Recorded exact nominal {first}, actual {first}–{first + 1}; unchanged after replay.")
            print("Early, late and deadline-crossing attempts held; replay flag refused.")
            print("Five overlapping attempts at slot +120s: one saved, four duplicates, no temporary files.")

            third = slots[2]
            self.assertEqual(invoke([third + 5, third + 6, third + 6])[0], 0)
            expected_times = [(first, first + 1), (slots[1] + 120, slots[1] + 120),
                              (third + 5, third + 6)]
            found = sorted(destination.glob("timing-*.json"))
            self.assertEqual([path.name for path in found], [f"timing-{slot}.json" for slot in slots])
            for path, slot, (started, finished) in zip(found, slots, expected_times):
                receipt = json.loads(path.read_text())
                self.assertEqual(receipt, dict(kind="timing_only", label=label, nominal_at=slot,
                                               started_at=started, finished_at=finished))
                self.assertLessEqual(slot, started)
                self.assertLessEqual(started, finished)
                self.assertLessEqual(finished, slot + 120)
                print(f"Fixture accepted {path.name}: nominal={slot} start={started} finish={finished}.")
            self.assertEqual(saved.read_bytes(), original)
            print("Three exact receipts accepted; clock and invocations simulated; live_scheduler_proven=false.")

            identity = dict(mode="fixture", run_id="fixture:timing", job_label=label)
            audit_input = dict(manifest=dict(identity, scope="timing_only", slots=slots),
                               receipt_directory=str(destination), invocations=[
                                   dict(identity, slot=slot, invocation_id=f"fixture:{slot}",
                                        ref=f"fixture:invocation/{slot}", source="fixture_launchd",
                                        started_at=started)
                                   for slot, (started, _) in zip(slots, expected_times)])
            bundle = root / "timing-bundle.json"
            auditor = Path(__file__).with_name("pilot_audit.py")

            def audit(code):
                bundle.write_text(json.dumps(audit_input))
                result = subprocess.run([sys.executable, "-B", str(auditor), str(bundle)],
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, code, result.stderr or result.stdout)
                return json.loads(result.stdout)

            report = audit(0)
            self.assertTrue(report["audit_passed"])
            self.assertFalse(report["live_scheduler_proven"])
            self.assertEqual((report["observation"], report["approval"]), ("not_collected", "unknown"))
            self.assertEqual(report["slots"][1]["supplied_invocation"], {
                "invocation_id": f"fixture:{slots[1]}", "ref": f"fixture:invocation/{slots[1]}",
                "source": "fixture_launchd", "started_at": expected_times[1][0],
            })
            ref = audit_input["invocations"][1]["ref"]
            audit_input["invocations"][1]["ref"] = audit_input["invocations"][0]["ref"]
            duplicated = audit(1)["slots"]
            self.assertEqual([row["accepted"] for row in duplicated], [False, False, True])
            self.assertTrue(all("supplied_invocation" not in row for row in duplicated[:2]))
            audit_input["invocations"][1]["ref"] = ref
            audit_input["invocations"][1]["source"] = "manual"
            self.assertEqual(audit(1)["slots"][1]["reason"], "missing or repeated eligible invocation source")
            audit_input["invocations"].pop(1)
            self.assertEqual(audit(1)["slots"][1]["reason"], "missing invocation; trigger unknown")
            self.assertEqual(saved.read_bytes(), original)
            missing_timing = destination / f"timing-{slots[1]}.json"
            moved = missing_timing.with_suffix(".fixture-hold")
            missing_timing.rename(moved)
            try:
                audit_input["invocations"].insert(1, dict(identity, slot=slots[1],
                    invocation_id="fixture:missing-one", ref="fixture:missing-ref", source="fixture_launchd",
                    started_at=slots[1] + DEADLINE))
                missing = audit(1)["slots"][1]
                self.assertFalse(missing["accepted"])
                self.assertEqual(missing["reason"], "missing timing receipt")
                self.assertEqual(missing["supplied_invocation"]["ref"], "fixture:missing-ref")
                for started in (slots[1] - 1, slots[1] + DEADLINE + 1, None):
                    audit_input["invocations"][1]["started_at"] = started
                    rejected = audit(1)["slots"][1]
                    self.assertEqual(rejected["reason"], "invocation start is outside the exact slot window")
                    self.assertNotIn("supplied_invocation", rejected)
            finally:
                moved.rename(missing_timing)
            print("Public timing audit preserved the missing receipt with an on-time source. "
                  "Early, late, absent and manual invocation evidence held.")
