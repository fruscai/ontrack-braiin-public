"""Owner controls for one prepared, timing-only macOS pilot."""
import argparse
from contextlib import contextmanager
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import plistlib
import stat
import subprocess
import tempfile
import time
from zoneinfo import ZoneInfo

from goal_recovery_review import review as review_goal_recovery
from goal_stall_check import validate_scope
from ontrack import digest, encoded, named, read_json, require, unique_object
from pilot_audit import invocation_draft, read_invocation_rows, read_pilot_json
from pilot_timing_plan import TORONTO, first_calendar_slots, plan, service_readback
from pilot_timing_recorder import GOAL_CHECK_TIMEOUT, goal_observer_command, service_fields
from pilot_trial_review import (
    draft_recovery_packet, fill_before_action, native_identity_at, recovery_slot, review_recovery, summarize_trial,
)
from pilot_workspace import (
    DEFINITION, MANIFEST, RECORDER, RECORDER_SOURCE, calendar_evidence, check_directory, goal_scope_review, inspect,
    observer_scope, prepare,
)

ACTIONS = "operator-actions.json"
DEFAULT_DIRECTORY = (Path.home() / "Library" / "Application Support" / "OnTrack" / "scheduler-pilot"
                     / "local.ontrack.timing.owner-trial")
START_FORMAT = "%Y-%m-%d %H:%M"


def system_calendar_matches(slots, now):
    with Path("/etc/localtime").open("rb") as source:
        system_zone = ZoneInfo.from_file(source)
    return (all(datetime.fromtimestamp(slot, system_zone).utcoffset()
                == datetime.fromtimestamp(slot, TORONTO).utcoffset() for slot in slots)
            and first_calendar_slots(slots, now, system_zone))


def publish_private_json(destination, body):
    handle, name = tempfile.mkstemp(prefix=".review-", dir=destination.parent)
    temporary = Path(name)
    try:
        with os.fdopen(handle, "wb") as output:
            output.write(body)
            output.flush()
            os.fsync(output.fileno())
        os.link(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


class PilotOperator:
    def __init__(self, directory, *, run=subprocess.run, now=time.time,
                 calendar_matches=system_calendar_matches):
        self.directory = directory
        self.run = run
        self.now = now
        self.calendar_matches = calendar_matches
        self.uid = os.getuid()

    def suggested_start(self):
        suggested = (int(self.now()) // 600 + 2) * 600
        return datetime.fromtimestamp(suggested, TORONTO).strftime(START_FORMAT)

    def preview_setup(self, first_local):
        check_directory(self.directory)
        require(not self.directory.exists(), "This pilot directory already exists. Choose a new directory.")
        try:
            first = datetime.strptime(first_local, START_FORMAT)
        except ValueError:
            raise ValueError("Enter the first Toronto check as YYYY-MM-DD HH:MM.") from None
        require(first.strftime(START_FORMAT) == first_local, "Enter the first Toronto check as YYYY-MM-DD HH:MM.")
        earlier, later = (first.replace(tzinfo=TORONTO, fold=fold) for fold in (0, 1))
        require(earlier.utcoffset() == later.utcoffset(), "Choose a Toronto time outside the clock change.")
        start = int(earlier.timestamp())
        slots = (start, start + 600, start + 1200)
        plan(self.directory.name, self.directory, slots, int(self.now()))
        return slots

    def preview_goal_scope(self, goal_scope_path, slots):
        if goal_scope_path is None:
            return None
        return goal_scope_review(validate_scope(read_json(goal_scope_path)), slots)

    def prepare_setup(self, first_local, reviewed_slots, goal_scope_path=None, reviewed_goal_scope=None):
        slots = self.preview_setup(first_local)
        require(slots == reviewed_slots, "The first check changed. Preview the plan again.")
        scope = validate_scope(read_json(goal_scope_path)) if goal_scope_path is not None else None
        review = goal_scope_review(scope, slots) if scope is not None else None
        require(review == reviewed_goal_scope, "The Goal scope changed. Preview the plan again.")
        return prepare(self.directory.name, self.directory, list(slots), int(self.now()), goal_scope=scope)

    def action_command(self, action, target):
        if action == "start":
            return ["/bin/launchctl", "bootstrap", f"gui/{self.uid}",
                    str(self.directory / DEFINITION)]
        return ["/bin/launchctl", "bootout", target]

    def read(self, invocations_path=None, recovery_path=None, include_calendar=False, *, recovery_packet_path=None,
             include_goal_source=False):
        require(recovery_path is None or recovery_packet_path is None, "Choose either a recovery packet or a saved review.")
        now = int(self.now())
        directory = self.directory
        invocation_error = False
        try:
            invocations = read_invocation_rows(invocations_path) if invocations_path is not None else None
            report = inspect(directory, now, invocations)
        except (AttributeError, OSError, KeyError, TypeError, ValueError):
            if invocations_path is None:
                raise
            report = inspect(directory, now)
            invocation_error = True
        manifest_path = directory / MANIFEST
        manifest = read_json(manifest_path)
        recorder = directory / RECORDER
        definition = directory / DEFINITION
        for path in (directory, manifest_path, recorder, definition):
            mode = path.stat()
            require(mode.st_uid == self.uid and not mode.st_mode & (stat.S_IRWXG | stat.S_IRWXO),
                    "pilot workspace and prepared files must be private and owned by the current user")
        expected = plan(report["job_label"], directory, manifest["slots"], manifest["prepared_at"],
                        staged=True)
        require(plistlib.loads(definition.read_bytes()) == expected,
                "pilot plist differs from the reviewed timing-only definition")
        current_recorder = recorder.read_bytes() == RECORDER_SOURCE.read_bytes() and os.access(recorder, os.X_OK)
        confirmation = digest(manifest_path.read_bytes())
        journal_path = directory / ACTIONS
        journal = dict(run_id=report["run_id"], manifest_sha256=confirmation, actions={})
        if journal_path.exists() or journal_path.is_symlink():
            require(journal_path.is_file() and not journal_path.is_symlink(),
                    "pilot action record must be an ordinary file")
            journal = read_json(journal_path)
            require(journal.get("run_id") == report["run_id"] and journal.get("manifest_sha256") == confirmation
                    and isinstance(journal.get("actions"), dict)
                    and set(journal["actions"]) <= {"start", "stop"}
                    and ("stop" not in journal["actions"] or "start" in journal["actions"]),
                    "pilot action record does not belong to this preparation")
        actions = journal["actions"]
        target = f'gui/{self.uid}/{report["job_label"]}'
        for action, entry in actions.items():
            require(isinstance(entry, dict) and entry.get("target") == target
                    and entry.get("command") == self.action_command(action, target)
                    and type(entry.get("requested_at")) is int
                    and manifest["prepared_at"] <= entry["requested_at"] <= now,
                    "pilot action record has a different service, command or time")
        if report["mode"] == "fixture":
            service = dict(state="not_checked", target=target)
            state = "fixture"
        else:
            service = service_readback(report["job_label"], self.uid, self.run, clock=self.now)
            if service["state"] == "unverified":
                state = "service_unverified"
            elif service["state"] == "present":
                if "start" not in actions or not service_fields(service["diagnostic"], target, directory):
                    state = "different_service"
                else:
                    state = "stop_unverified" if "stop" in actions else "registered"
            elif "stop" in actions:
                state = "removed"
            elif "start" in actions:
                state = "start_unverified"
            elif not current_recorder:
                state = "recorder_version_changed"
            elif manifest["slots"][0] <= now:
                state = "expired"
            elif any(row["state"] != "upcoming" for row in report["slots"]):
                state = "receipt_already_present"
            elif not first_calendar_slots(manifest["slots"], now):
                state = "calendar_occurrence_mismatch"
            elif not self.calendar_matches(manifest["slots"], now):
                state = "calendar_mismatch"
            else:
                state = "ready"
        output = dict(report, kind="pilot_operator", state=state, service=service,
                      confirmation=confirmation, actions=actions)
        recovery = None
        recovery_error = None
        try:
            if recovery_packet_path is not None:
                filename = recovery_packet_path.resolve(strict=True)
                packet = read_pilot_json(filename)
                slot = recovery_slot(output, packet.get("pilot"), packet.get("target"), packet.get("mode"))
                original = slot.get("goal_check", {})
                require(original.get("state") == "native_blocked"
                        and packet.get("before", {}).get("target") == output.get("goal_observer_target"),
                        "The packet needs the original blocked observation for this slot.")
                recovery = review_goal_recovery(packet, filename.parent, now)
            elif recovery_path is not None:
                recovery = read_pilot_json(recovery_path)
        except (AttributeError, OSError, TypeError, ValueError, KeyError) as error:
            recovery_error = str(error) if recovery_packet_path else "The saved Goal review could not be read."
        output["trial_review"] = summarize_trial(output, recovery)
        goal_result = output["trial_review"]["goal"]
        if invocation_error:
            output["trial_review"]["timing_hold"] = "The independent invocation file could not be verified."
        if recovery_error:
            goal_result.update(state="held", reason=recovery_error)
        if recovery_packet_path:
            goal_result["evidence_source"] = "packet"
            if recovery is not None and goal_result["state"] in ("fixture", "source_review_required"):
                goal_result["artifact_sha256"] = recovery["output_sha256"]
                goal_result["reviewed_at"] = recovery["checked_at"]
                output["inspected_recovery_review"] = recovery
        elif recovery_path:
            goal_result["evidence_source"] = "saved_review"
            if recovery is not None and goal_result["state"] in ("fixture", "source_review_required"):
                goal_result["reviewed_at"] = recovery["checked_at"]
        if include_calendar:
            try:
                evidence = calendar_evidence(directory, now, run=self.run)
                require(evidence["run_id"] == output["run_id"] and evidence["manifest_sha256"] == confirmation
                        and evidence["target"] == target and len(evidence["slots"]) == len(output["slots"]),
                        "macOS log read belongs to a different pilot")
                fields = ("slot", "closes_at", "receipt_sha256", "launchd_pid", "launchd_evidence_sha256")
                for slot, observed in zip(output["slots"], evidence["slots"]):
                    require(all(slot.get(key) == observed.get(key) for key in fields),
                            "timing evidence changed during the macOS log read")
            except (OSError, KeyError, ValueError):
                output["calendar_log_hold"] = "The macOS log could not be matched to this pilot. Refresh and check again."
            else:
                for slot, observed in zip(output["slots"], evidence["slots"]):
                    reference = slot.get("supplied_invocation", {}).get("ref", "")
                    if reference.startswith("macos-log:"):
                        matched = any(event.get("source_reference") == reference
                                      for event in observed.get("events", []))
                        observed["invocation_reference"] = dict(ref=reference, reread=matched)
                    slot["calendar_log"] = observed
        if include_goal_source:
            output["goal_source_preflight"] = self.goal_source_preflight(output)
        return output

    def goal_source_preflight(self, pilot):
        started = int(self.now())
        scope_view = pilot.get("goal_scope_review")
        report = dict(kind="pilot_goal_source_preflight", mode=pilot["mode"], run_id=pilot["run_id"],
                      manifest_sha256=pilot["confirmation"], checked_at=started,
                      target=pilot.get("goal_observer_target"), recovery_authorized=False,
                      live_scheduler_proven=False)
        if scope_view is None:
            return dict(report, state="held", reason="This pilot has no approved read-only Goal scope.")
        report["scope_sha256"] = scope_view["scope_sha256"]
        if pilot["mode"] == "fixture":
            return dict(report, state="held", reason="Fixture setup leaves the owning Desktop source untouched.")
        try:
            data = (self.directory / MANIFEST).read_bytes()
            require(digest(data) == pilot["confirmation"], "The prepared pilot changed. Refresh its current scope.")
            config = json.loads(data, object_pairs_hook=unique_object)["goal_observer"]
            scope = observer_scope(self.directory, config, require_current=True)
            require(scope["target"] == report["target"] and config["files"]["scope.json"] == report["scope_sha256"],
                    "The staged observer does not match the reviewed Goal scope.")
            require(not scope["owner_paused"], "The owner paused this Goal.")
            require(scope["from"] <= started < scope["until"], "The approved Goal read window is closed.")
            command = goal_observer_command(self.directory, config["interpreter"])
            capture = self.run(command, capture_output=True, text=True, timeout=GOAL_CHECK_TIMEOUT)
            require(capture.returncode == 0 and len(capture.stdout) <= 65536,
                    "The staged observer did not return a usable source check.")
            check = json.loads(capture.stdout, object_pairs_hook=unique_object)
            finish = int(self.now())
            require(check.get("kind") == "goal_stall_check" and check.get("target") == report["target"]
                    and check.get("objective_sha256") == scope["objective_sha256"]
                    and check.get("recovery_authorized") is False and named(check.get("reason"))
                    and named(check.get("state")) and type(check.get("checked_at")) is int
                    and started <= check["checked_at"] <= finish,
                    "The staged observer returned a different target, scope or time.")
            require((self.directory / MANIFEST).read_bytes() == data,
                    "The prepared pilot changed during the source check.")
            observer_scope(self.directory, config, require_current=True)
        except subprocess.TimeoutExpired:
            return dict(report, state="held", reason="The staged Goal source check timed out.")
        except (AttributeError, KeyError, OSError, TypeError, ValueError, subprocess.SubprocessError) as error:
            return dict(report, state="held", reason=str(error))
        report.update(checked_at=finish, observer_state=check["state"], route_state=check.get("route_state"))
        if check.get("route_state") != "native_goal_read" or check["state"] not in (
                "native_blocked", "native_paused", "native_limited", "native_complete", "turn_active",
                "idle_within_window", "stall_candidate"):
            return dict(report, state="held", reason=check["reason"])
        observed = check.get("observed_at")
        if (not all(named(check.get(key)) for key in ("turn", "evidence_ref", "goal_status"))
                or check.get("evidence_source") != "codex_app_server.thread/goal/get"
                or type(observed) is not int or not started <= observed <= check["checked_at"]
                or not scope["from"] <= observed < scope["until"]):
            return dict(report, state="held", reason="Need the exact native source, turn and acquisition time.")
        result = dict(report, state="observed", reason=check["reason"], source_reference=check["evidence_ref"],
                      native_status=check["goal_status"], turn=check["turn"], observed_at=observed,
                      objective_sha256=check["objective_sha256"], evidence_source=check["evidence_source"])
        if identity := native_identity_at(check, observed):
            result["native_identity"] = identity
        return result

    def save_recovery_draft(self, reviewed, invocations_path=None, recovery_path=None, *,
                            recovery_packet_path=None, scheduled_slot=None, capture_before=False):
        checked = self.read(invocations_path, recovery_path, recovery_packet_path=recovery_packet_path)
        try:
            packet = draft_recovery_packet(checked, scheduled_slot=scheduled_slot)
            require(packet == draft_recovery_packet(reviewed, scheduled_slot=scheduled_slot),
                    "The reviewed Goal observation changed. Inspect the slot first.")
            suffix = "-fresh-before" if scheduled_slot is not None else ""
            if capture_before:
                require(scheduled_slot is not None, "Select an exact scheduled slot before capturing a read.")
                source = self.goal_source_preflight(checked)
                checked["goal_source_preflight"] = source
                packet = fill_before_action(packet, checked, source)
                suffix = f"-before-read-{packet['before']['at']}-{digest(encoded(packet).encode())[:12]}"
            destination = self.directory / f"recovery-draft-{packet['pilot']['slot']}{suffix}.json"
            publish_private_json(destination, (json.dumps(packet, indent=2) + "\n").encode())
        except FileExistsError:
            notice = f"A draft already exists at {destination}."
        except (OSError, ValueError) as error:
            notice = str(error)
        else:
            notice = f"Draft saved at {destination}."
        return dict(checked, recovery_draft_notice=notice)

    def review_manifest(self, reviewed):
        directory = self.directory
        check_directory(directory)
        mode = directory.stat()
        require(mode.st_uid == self.uid and not mode.st_mode & (stat.S_IRWXG | stat.S_IRWXO),
                "The pilot workspace must still be private and owned by the current user.")
        manifest_path = directory / MANIFEST
        require(manifest_path.is_file() and not manifest_path.is_symlink(), "The reviewed pilot manifest is missing.")
        raw = manifest_path.read_bytes()
        manifest = json.loads(raw, object_pairs_hook=unique_object)
        require(reviewed.get("kind") == "pilot_operator" and reviewed.get("confirmation") == digest(raw)
                and all(reviewed.get(key) == manifest[key] for key in ("run_id", "mode", "job_label"))
                and [row["slot"] for row in reviewed["slots"]] == manifest["slots"],
                "The reviewed pilot changed. Refresh before saving.")
        return manifest

    def save_invocation_draft(self, reviewed):
        rows = invocation_draft(self.review_manifest(reviewed))
        destination = self.directory / "pilot-invocation-draft.json"
        publish_private_json(destination, (json.dumps(rows, indent=2) + "\n").encode())
        return destination

    def save_recovery_review(self, reviewed):
        self.review_manifest(reviewed)
        recovery = reviewed.get("inspected_recovery_review")
        verdict = reviewed["trial_review"]["goal"]
        require(verdict.get("evidence_source") == "packet" and isinstance(recovery, dict)
                and verdict.get("artifact_sha256") == recovery.get("output_sha256")
                and review_recovery(reviewed, recovery)["state"] in ("fixture", "source_review_required"),
                "Open and verify a recovery packet before saving its review.")
        destination = self.directory / f"pilot-recovery-review-{recovery['checked_at']}-{recovery['review_sha256'][:12]}.json"
        publish_private_json(destination, (json.dumps(recovery, indent=2, sort_keys=True) + "\n").encode())
        return destination

    def save_review(self, reviewed):
        manifest = self.review_manifest(reviewed)
        checked = reviewed["checked_at"]
        require(type(checked) is int and manifest["prepared_at"] <= checked
                and reviewed.get("live_scheduler_proven") is False and reviewed.get("goal_recovery_proven") is False
                and reviewed["trial_review"].get("live_pilot_proven") is False,
                "This review cannot be saved with live proof claims.")
        snapshot = {key: value for key, value in reviewed.items() if key != "recovery_draft_notice"}
        snapshot["saved_review"] = True
        body = (json.dumps(snapshot, indent=2, sort_keys=True) + "\n").encode()
        destination = self.directory / f"pilot-review-{checked}-{digest(body)[:12]}.json"
        publish_private_json(destination, body)
        return destination

    def write_actions(self, state):
        handle, name = tempfile.mkstemp(prefix=".operator-", dir=self.directory)
        tmp = Path(name)
        try:
            with os.fdopen(handle, "w") as output:
                output.write(encoded(state) + "\n")
                output.flush()
                os.fsync(output.fileno())
            os.replace(tmp, self.directory / ACTIONS)
        finally:
            tmp.unlink(missing_ok=True)

    @contextmanager
    def journal_lock(self):
        check_directory(self.directory)
        path = self.directory / ".operator.lock"
        flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path, flags, 0o600), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    def reconcile_stop(self, confirmation):
        with self.journal_lock():
            checked = self.read()
            require(confirmation == checked["confirmation"], "pilot approval no longer matches the manifest")
            require(checked["state"] == "removed", f"cannot record absence while the state is {checked['state']}")
            removal = checked["trial_review"]["removal"]
            if removal in ("removed_waiting_for_later_read", "absence_read_after_later_window"):
                return checked
            stop = checked["actions"]["stop"]
            service = checked["service"]
            require(removal == "absence_without_stop_readback" and "absence_readback" not in stop,
                    "The saved absence record is inconsistent. Preserve it for review.")
            at = service["checked_at"]
            require(type(at) is int and at >= stop["requested_at"]
                    and (stop.get("readback_at") is None or (
                        type(stop["readback_at"]) is int and stop["readback_at"] <= at)),
                    "The new absence precedes the Stop request or its initial readback.")
            stop["initial_readback"] = dict(state=stop.get("readback_state"), checked_at=stop.get("readback_at"))
            stop.update(readback_state="removed", readback_at=at, absence_readback=service,
                        absence_readback_origin="reconciled")
            journal = dict(run_id=checked["run_id"], manifest_sha256=confirmation, actions=checked["actions"])
            self.write_actions(journal)
            checked["trial_review"] = summarize_trial(checked)
            return checked

    def act(self, action, confirmation):
        require(action in ("start", "stop"), "unknown pilot action")
        with self.journal_lock():
            checked = self.read()
            require(confirmation == checked["confirmation"], "pilot approval no longer matches the manifest")
            needed = "ready" if action == "start" else "registered"
            require(checked["state"] == needed,
                    f"cannot {action} the pilot while the state is {checked['state']}")
            target = checked["service"]["target"]
            if action == "start":
                manifest = read_json(self.directory / MANIFEST)
                if "goal_observer" in manifest:
                    observer_scope(self.directory, manifest["goal_observer"], require_current=True)
            requested_at = int(self.now())
            if action == "start":
                require(checked["checked_at"] <= requested_at < checked["slots"][0]["slot"],
                        "clock moved backward or first slot already opened")
                require(self.calendar_matches(manifest["slots"], requested_at), "Mac calendar changed before start")
            command = self.action_command(action, target)
            entry = dict(requested_at=requested_at, target=target, command=command)
            journal = dict(run_id=checked["run_id"], manifest_sha256=confirmation,
                           actions=dict(checked["actions"], **{action: entry}))
            self.write_actions(journal)
            try:
                result = self.run(command, capture_output=True, text=True, timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                entry["command_result"] = "unverified"
            else:
                entry["command_result"] = f"exit {result.returncode}"
            self.write_actions(journal)
            verified = self.read()
            entry["readback_state"] = verified["state"]
            entry["readback_at"] = verified["service"].get("checked_at")
            if action == "stop" and verified["state"] == "removed":
                entry["absence_readback"] = verified["service"]
            self.write_actions(journal)
            verified["actions"] = journal["actions"]
            verified["trial_review"] = summarize_trial(verified)
            return verified


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "start", "stop", "reconcile-stop", "gui", "recovery-draft", "invocation-draft"))
    parser.add_argument("--directory", type=Path, help="prepared pilot directory or destination for GUI setup")
    parser.add_argument("--confirm", help="manifest digest from status")
    parser.add_argument("--invocations", type=Path, help="saved independent invocation rows for status or GUI")
    parser.add_argument("--recovery-review", type=Path, help="saved same-pilot Goal recovery review")
    parser.add_argument("--recovery-packet", type=Path, help="review a same-pilot packet and re-read its successor file")
    parser.add_argument("--goal-scope", type=Path, help="preview an approved read-only Goal scope in a new GUI setup")
    parser.add_argument("--calendar-log", action="store_true", help="include macOS log diagnostics when reading status")
    parser.add_argument("--goal-source", action="store_true", help="check the exact prepared Goal read source now")
    parser.add_argument("--draft-slot", type=int, help="preview a draft for this exact scheduled epoch")
    parser.add_argument("--capture-before", action="store_true", help="fill verified fields from a fresh read-only Goal observation")
    args = parser.parse_args()
    try:
        require(args.directory is not None or args.action == "gui", "--directory is required for this action")
        operator = PilotOperator(args.directory if args.directory is not None else DEFAULT_DIRECTORY)
        require(not args.calendar_log or args.action == "status", "--calendar-log is only for status")
        require(not args.goal_source or args.action == "status", "--goal-source is only for status")
        require(args.draft_slot is None or args.action == "recovery-draft", "--draft-slot is only for recovery-draft")
        require(not args.capture_before or (args.action == "recovery-draft" and args.draft_slot is not None),
                "--capture-before requires recovery-draft and an exact --draft-slot")
        require(args.recovery_review is None or args.recovery_packet is None, "Choose either a recovery packet or a saved review.")
        require(args.recovery_packet is None or args.action in ("gui", "status"),
                "--recovery-packet is only for status or GUI")
        require(args.goal_scope is None or args.action == "gui", "--goal-scope is only for new GUI setup")
        if args.action == "gui":
            require(args.confirm is None, "confirm through the owner window")
            check_directory(operator.directory)
            require(args.goal_scope is None or not operator.directory.exists(), "The prepared Goal scope is locked.")
            from pilot_operator_gui import open_gui, open_setup
            if operator.directory.exists() or open_setup(operator, args.goal_scope):
                open_gui(operator, args.invocations, args.recovery_review, args.recovery_packet)
            return 0
        if args.action == "status":
            require(args.confirm is None, "status only reads the pilot")
            result = operator.read(args.invocations, args.recovery_review, args.calendar_log,
                                   recovery_packet_path=args.recovery_packet, include_goal_source=args.goal_source)
        elif args.action == "invocation-draft":
            require(args.confirm is None and args.invocations is None and args.recovery_review is None,
                    "an invocation draft uses only the reviewed pilot plan")
            result = invocation_draft(operator.review_manifest(operator.read()))
        elif args.action == "recovery-draft":
            require(args.confirm is None and args.invocations is None and args.recovery_review is None,
                    "a draft uses only the scheduled read-only Goal evidence")
            checked = operator.read()
            result = draft_recovery_packet(checked, scheduled_slot=args.draft_slot)
            if args.capture_before:
                result = fill_before_action(result, checked, operator.goal_source_preflight(checked))
        else:
            require(args.confirm, "pass the manifest digest from status to confirm the exact pilot")
            require(args.invocations is None and args.recovery_review is None,
                    "saved review evidence is only for status or GUI")
            if args.action == "reconcile-stop":
                result = operator.reconcile_stop(args.confirm)
            else:
                result = operator.act(args.action, args.confirm)
    except (OSError, OverflowError, ValueError, KeyError, AttributeError, TypeError, ImportError) as error:
        parser.exit(2, f"{error}\n")
    print(json.dumps(result, indent=2))
    return 1 if args.action in ("start", "stop") and result["state"] not in ("registered", "removed") else 0


if __name__ == "__main__":
    raise SystemExit(main())
