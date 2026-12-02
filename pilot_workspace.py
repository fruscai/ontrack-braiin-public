"""Prepare and inspect one isolated Braiin timing pilot without registering it."""
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import time
from uuid import uuid4

from goal_stall_check import validate_scope
from ontrack import digest, encoded, read_json, require, unique_object
from pilot_audit import audit, read_invocation_rows, read_timing_receipt
from pilot_timing_plan import LABEL, plan
from pilot_timing_recorder import DEADLINE, service_fields

MANIFEST = "manifest.json"
RECORDER = "timing-only-recorder"
DEFINITION = "pilot.plist"
RECORDER_SOURCE = Path(__file__).with_name("pilot_timing_recorder.py")
OBSERVER_DIRECTORY = "goal-observer"
OBSERVER_FILES = ("goal_stall_check.py", "goal_route_preflight.py", "ontrack.py")


def goal_scope_review(scope, slots):
    return dict(target=scope["target"], approval_ref=scope["approval_ref"],
                objective_sha256=scope["objective_sha256"], owner_paused=scope["owner_paused"],
                approved_from=scope["from"], approved_until=scope["until"],
                scope_sha256=digest((encoded(scope) + "\n").encode()),
                covered_starts=[slot for slot in slots if scope["from"] <= slot < scope["until"]])


def check_directory(directory):
    require(directory.is_absolute() and directory.resolve() == directory
            and directory.parent.name == "scheduler-pilot"
            and re.fullmatch(LABEL, directory.name) is not None
            and not {"launchagents", "launchdaemons"}.intersection(part.casefold() for part in directory.parts),
            "use an absolute, non-aliased scheduler-pilot/LABEL directory outside automatic registration paths")


def prepare(label, directory, slots, now, *, fixture=False, goal_scope=None):
    check_directory(directory)
    require(not directory.exists(), "pilot directory already exists; choose a new label")
    definition = plistlib.dumps(plan(label, directory, slots, now))
    recorder = RECORDER_SOURCE.read_bytes()
    manifest = dict(run_id=str(uuid4()), job_label=label,
                    mode="fixture" if fixture else "recorded", scope="timing_only", slots=slots,
                    prepared_at=now, deadline_seconds=DEADLINE,
                    definition_sha256=digest(definition), recorder_sha256=digest(recorder))
    observer_files = {}
    if goal_scope is not None:
        validate_scope(goal_scope)
        for name in OBSERVER_FILES:
            observer_files[name] = Path(__file__).with_name(name).read_bytes()
        observer_files["scope.json"] = (encoded(goal_scope) + "\n").encode()
        manifest["goal_observer"] = dict(
            interpreter=str(Path(sys.executable).resolve()),
            files={name: digest(body) for name, body in observer_files.items()},
            target=goal_scope["target"])
    directory.parent.mkdir(parents=True, exist_ok=True)
    directory.mkdir(mode=0o700)
    if observer_files:
        observer = directory / OBSERVER_DIRECTORY
        observer.mkdir(mode=0o700)
        for name, body in observer_files.items():
            with (observer / name).open("xb") as output:
                (observer / name).chmod(0o600)
                output.write(body)
    for name, data, mode in ((RECORDER, recorder, 0o700), (DEFINITION, definition, 0o600)):
        path = directory / name
        with path.open("xb") as output:
            path.chmod(mode)
            output.write(data)
    # A manifest appears only after both pilot files have been written.
    temporary = directory / ".manifest.pending"
    with temporary.open("xb") as output:
        temporary.chmod(0o600)
        output.write((encoded(manifest) + "\n").encode())
    os.link(temporary, directory / MANIFEST, follow_symlinks=False)
    temporary.unlink()
    return manifest


def observer_scope(directory, config, *, require_current=False):
    files = config["files"]
    require(set(files) == {*OBSERVER_FILES, "scope.json"}, "unexpected staged Goal reader files")
    folder = directory / OBSERVER_DIRECTORY
    require(folder.is_dir() and not folder.is_symlink(), "missing staged Goal reader folder")
    for name, checksum in files.items():
        path = folder / name
        require(path.is_file() and not path.is_symlink() and digest(path.read_bytes()) == checksum,
                f"staged Goal reader file differs: {name}")
        if require_current and name in OBSERVER_FILES:
            require(checksum == digest(Path(__file__).with_name(name).read_bytes()),
                    "staged Goal reader differs from current reviewed source")
    if require_current:
        require(config["interpreter"] == str(Path(sys.executable).resolve()),
                "staged Goal reader points to a different Python interpreter")
    scope = validate_scope(read_json(folder / "scope.json"))
    require(scope["target"] == config["target"], "staged Goal reader target differs")
    return scope


def inspect_launchd_observation(path, directory, manifest_checksum, receipt, timing_checksum):
    if not path.is_file() or path.is_symlink() or path.stat().st_size > 65536:
        return {}, "saved launchd readback is not an ordinary observation file"
    try:
        raw = path.read_bytes()
        proof = json.loads(raw, object_pairs_hook=unique_object)
    except (OSError, ValueError):
        return {}, "saved launchd readback could not be read"
    if not isinstance(proof, dict):
        return {}, "saved launchd readback did not identify this receipt"
    uid, pid, observed_at = (proof.get(key) for key in ("uid", "pid", "observed_at"))
    output = proof.get("launchctl_print")
    owner = directory.stat().st_uid
    target = f"gui/{owner}/{directory.name}"
    if (proof.get("kind") != "launchd_process_observation" or proof.get("target") != target
            or type(uid) is not int or uid != owner
            or type(pid) is not int or pid <= 0
            or type(proof.get("slot")) is not int or proof["slot"] != receipt["nominal_at"]
            or proof.get("manifest_sha256") != manifest_checksum or proof.get("timing_sha256") != timing_checksum
            or type(observed_at) is not int or not receipt["started_at"] <= observed_at <= receipt["finished_at"]
            or not isinstance(output, str) or len(output) > 32768):
        return {}, "saved launchd readback did not identify this receipt"
    fields = service_fields(output, target, directory)
    if fields is None or fields.get("pid") != str(pid):
        return {}, "saved launchd readback did not match the exact service and recorder PID"
    return dict(launchd_pid=pid, launchd_observed_at=observed_at,
                launchd_evidence_sha256=digest(raw), launchd_reason=fields.get("immediate reason")), None


def inspect_launch_reason(path, directory, manifest_sha, receipt, slot_summary, now):
    require(path.is_file() and not path.is_symlink() and path.stat().st_size <= 65536,
            "need an ordinary launch reason file")
    raw = path.read_bytes()
    evidence = json.loads(raw, object_pairs_hook=unique_object)
    owner = directory.stat().st_uid
    target = f"gui/{owner}/{directory.name}"
    pid = slot_summary["launchd_pid"]
    final = evidence["final_readback"]
    observed_at = evidence.get("observed_at")
    final_at = final.get("observed_at")
    output = final.get("launchctl_print")
    reason = evidence.get("reason")
    require(evidence.get("kind") == "launchd_debug_reason" and evidence.get("target") == target
            and type(evidence.get("pid")) is int and evidence["pid"] == pid
            and type(evidence.get("slot")) is int and evidence["slot"] == receipt["nominal_at"]
            and evidence.get("manifest_sha256") == manifest_sha
            and evidence.get("invocation_sha256") == slot_summary["launchd_evidence_sha256"]
            and evidence.get("timing_sha256") == slot_summary["receipt_sha256"]
            and final.get("kind") == "launchd_process_observation" and final.get("target") == target
            and type(final.get("uid")) is int and final["uid"] == owner
            and type(final.get("pid")) is int and final["pid"] == pid
            and isinstance(output, str) and len(output) <= 32768
            and type(observed_at) is int and type(final_at) is int
            and receipt["finished_at"] <= observed_at <= final_at <= min(now, receipt["nominal_at"] + DEADLINE)
            and isinstance(reason, str) and reason.strip() and len(reason) <= 2048,
            "launch reason is not bound to the exact receipt, run and recorder")
    fields = service_fields(output, target, directory)
    require(fields is not None and fields.get("pid") == str(pid),
            "final OS readback does not identify the same recorder")
    return dict(launch_reason_debug=reason, launch_reason_at=observed_at,
                launch_reason_sha256=digest(raw))


def inspect(directory, now, invocations=None):
    check_directory(directory)
    manifest_path = directory / MANIFEST
    require(manifest_path.is_file() and not manifest_path.is_symlink(),
            "pilot manifest is missing or preparation did not finish")
    manifest_raw = manifest_path.read_bytes()
    manifest = json.loads(manifest_raw, object_pairs_hook=unique_object)
    label, slots = manifest["job_label"], manifest["slots"]
    require(label == directory.name and manifest["mode"] in ("recorded", "fixture")
            and manifest["scope"] == "timing_only" and manifest["deadline_seconds"] == DEADLINE
            and isinstance(manifest["run_id"], str) and manifest["run_id"]
            and type(manifest["prepared_at"]) is int and manifest["prepared_at"] <= now
            and isinstance(slots, list) and len(slots) == 3
            and all(type(at) is int and at >= 0 and at % 600 == 0 for at in slots)
            and manifest["prepared_at"] < slots[0]
            and slots[1] - slots[0] == slots[2] - slots[1] == 600,
            "invalid pilot manifest identity or timing")
    for name, field in ((RECORDER, "recorder_sha256"), (DEFINITION, "definition_sha256")):
        path = directory / name
        require(path.is_file() and not path.is_symlink() and digest(path.read_bytes()) == manifest[field],
                f"prepared pilot file differs from its manifest: {name}")
    expected_observations = {f"invocation-{slot}.json" for slot in slots}
    require(all(path.name in expected_observations for path in directory.glob("invocation-*.json")),
            "unexpected launchd observation file")
    expected_reasons = {f"launch-reason-{slot}.json" for slot in slots}
    require(all(path.name in expected_reasons for path in directory.glob("launch-reason-*.json")),
            "unexpected launch reason file")
    scope = None
    manifest_sha = digest(manifest_raw)
    if "goal_observer" in manifest:
        scope = observer_scope(directory, manifest["goal_observer"])
    expected_checks = {f"goal-check-{slot}.json" for slot in slots} if scope else set()
    require(all(path.name in expected_checks for path in directory.glob("goal-check-*.json")),
            "unexpected independent Goal check file")
    matches = {}
    if invocations is not None:
        audited = audit(dict(manifest=manifest, receipt_directory=str(directory), invocations=invocations))
        matches = {row["slot"]: row for row in audited["slots"]}
    else:
        expected = {f"timing-{slot}.json" for slot in slots}
        require(all(path.name in expected for path in directory.glob("timing-*.json")),
                "unexpected timing receipt file")

    result = []
    for slot in slots:
        path = directory / f"timing-{slot}.json"
        observation_path = directory / f"invocation-{slot}.json"
        summary = dict(slot=slot, closes_at=slot + DEADLINE)
        matched = matches.get(slot)
        if path.is_symlink() or path.exists():
            receipt, checksum, reason = read_timing_receipt(path, label, slot)
            if reason:
                state = "invalid_receipt"
            elif receipt["finished_at"] > now:
                state, reason = "invalid_receipt", "receipt completion is later than the observation"
            elif matched and matched["accepted"] and checksum == matched["receipt_sha256"]:
                state, reason = "timing_matched", "timing receipt matches the supplied invocation record"
                summary["supplied_invocation"] = matched["supplied_invocation"]
            else:
                state = "timing_unverified"
                reason = "independent scheduler invocation evidence is missing"
                if matched:
                    reason = matched["reason"] or "timing file changed during inspection"
            if (receipt is not None and state != "invalid_receipt" and manifest["mode"] == "recorded"
                    and (observation_path.exists() or observation_path.is_symlink())):
                source, source_error = inspect_launchd_observation(observation_path, directory,
                    manifest_sha, receipt, checksum)
                summary.update(source)
                if state == "timing_unverified":
                    if source_error:
                        reason = source_error
                    else:
                        state = "launchd_process_matched"
                        reason = "launchd identified this recorder process; scheduled trigger cause is unverified"
            if receipt is not None:
                summary.update(started_at=receipt["started_at"], finished_at=receipt["finished_at"])
            if checksum is not None:
                summary["receipt_sha256"] = checksum
            reason_path = directory / f"launch-reason-{slot}.json"
            if (state != "invalid_receipt" and (reason_path.exists() or reason_path.is_symlink())):
                try:
                    summary.update(inspect_launch_reason(reason_path, directory, manifest_sha,
                                                         receipt, summary, now))
                except (AttributeError, KeyError, OSError, TypeError, ValueError):
                    summary["launch_reason_hold"] = "The saved launch reason could not be verified for this slot."
            check_path = directory / f"goal-check-{slot}.json"
            if scope and (check_path.exists() or check_path.is_symlink()):
                try:
                    require(check_path.is_file() and not check_path.is_symlink(),
                            "Goal check must be an ordinary file")
                    saved = read_json(check_path)
                    check = saved.get("check", {})
                    require(receipt is not None and summary.get("launchd_evidence_sha256")
                            and saved.get("manifest_sha256") == manifest_sha and saved.get("slot") == slot
                            and saved.get("timing_sha256") == checksum
                            and saved.get("invocation_sha256") == summary["launchd_evidence_sha256"]
                            and check.get("kind") == "goal_stall_check" and check.get("target") == scope["target"]
                            and check.get("objective_sha256") == scope["objective_sha256"]
                            and check.get("recovery_authorized") is False
                            and type(check.get("checked_at")) is int
                            and receipt["finished_at"] <= check["checked_at"] <= min(now, slot + DEADLINE),
                            "independent Goal check does not match the exact work and invocation")
                except (OSError, TypeError, AttributeError, ValueError):
                    summary["goal_check_hold"] = "The saved Goal check could not be verified for this slot."
                else:
                    summary["goal_check"] = check
        elif now < slot:
            state, reason = "upcoming", "slot has not opened"
        elif now <= slot + DEADLINE:
            state, reason = "awaiting_receipt", "receipt window is still open"
        else:
            state, reason = "receipt_missing", "no receipt after the window closed; trigger delivery is unknown"
            if matched and matched["reason"] == "missing timing receipt" and "supplied_invocation" in matched:
                summary["supplied_invocation"] = matched["supplied_invocation"]
                reason = "On-time invocation evidence was supplied for this slot. Its receipt is missing."
            elif matched and matched["reason"] not in (None, "missing invocation; trigger unknown"):
                summary["invocation_hold"] = matched["reason"]
        if scope and now > slot + DEADLINE and "goal_check" not in summary:
            summary.setdefault("goal_check_hold", "No independent Goal observation was saved for this slot.")
        result.append(dict(summary, state=state, reason=reason))
    report = dict(kind="pilot_workspace", run_id=manifest["run_id"], job_label=label,
                  mode=manifest["mode"], checked_at=now, scope="timing_only",
                  live_scheduler_proven=False, goal_recovery_proven=False, slots=result)
    if scope:
        report["goal_observer_target"] = scope["target"]
        report["goal_scope_review"] = goal_scope_review(scope, slots)
    return report


def calendar_evidence(directory, now, *, run=subprocess.run):
    """Read bounded, independent diagnostics without inferring a calendar trigger."""
    pilot = inspect(directory, now)
    label = pilot["job_label"]
    exact_label = re.compile(r"(?<![\w.-])" + re.escape(label) + r"(?![\w.-])")
    predicate = f'process == "launchd" AND composedMessage CONTAINS "{label}"'
    report = dict(kind="pilot_calendar_evidence", mode=pilot["mode"], job_label=label,
                  target=f"gui/{directory.stat().st_uid}/{label}", run_id=pilot["run_id"],
                  manifest_sha256=digest((directory / MANIFEST).read_bytes()),
                  checked_at=now, source="macos_unified_log", live_scheduler_proven=False, slots=[])
    for slot in pilot["slots"]:
        nominal, closes = slot["slot"], slot["closes_at"]
        row = dict(slot=nominal, closes_at=closes, trigger_proven=False)
        for key in ("receipt_sha256", "launchd_pid", "launchd_evidence_sha256"):
            if key in slot:
                row[key] = slot[key]
        if pilot["mode"] == "fixture":
            row.update(state="fixture_only", reason="A fixture cannot query the system log.")
        elif now <= closes:
            row.update(state="window_open", reason="Read the closed slot after its receipt deadline.")
        else:
            row.update(read_calendar_log(nominal, closes, predicate, exact_label, run))
            if events := row.get("events"):
                retained = {}
                for event in events:
                    source = dict(manifest_sha256=report["manifest_sha256"], run_id=report["run_id"],
                                  target=report["target"], slot=nominal, event=event)
                    reference = "macos-log:" + digest(encoded(source).encode())
                    retained[reference] = dict(event, source_reference=reference)
                row["events"] = list(retained.values())
        report["slots"].append(row)
    return report


def read_calendar_log(nominal, closes, predicate, exact_label, run):
    command = ["/usr/bin/log", "show", "--info", "--debug", "--loss", "--style", "ndjson", "--timezone", "UTC",
               "--start", f"@{nominal}", "--end", f"@{closes + 1}", "--predicate", predicate]
    try:
        result = run(command, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return dict(state="source_held", reason="The bounded macOS log read was unavailable or timed out.")
    if result.returncode or result.stderr.strip() or len(result.stdout) > 262144:
        return dict(state="source_held", reason="The macOS log read reported a diagnostic or exceeded its output limit.")
    try:
        *events, footer = [json.loads(line, object_pairs_hook=unique_object) for line in result.stdout.splitlines()]
        require(isinstance(footer, dict) and type(footer.get("finished")) is int and footer["finished"] == 1
                and type(footer.get("count")) is int and footer["count"] == len(events),
                "incomplete log output")
        candidates = []
        for event in events:
            require(event.get("eventType") == "logEvent" and event.get("processImagePath") == "/sbin/launchd",
                    "unexpected log source or message loss")
            timestamp = datetime.fromisoformat(event["timestamp"])
            require(timestamp.utcoffset() is not None, "missing timezone")
            message = event["eventMessage"]
            if nominal <= timestamp.timestamp() <= closes and exact_label.search(message):
                candidates.append(dict(timestamp=event["timestamp"], message=message, pid=event["processID"],
                                       boot_uuid=event["bootUUID"], category=event["category"]))
    except (AttributeError, KeyError, OverflowError, TypeError, ValueError):
        return dict(state="source_held", reason="The macOS log did not return a complete, usable record for this slot.")
    if not candidates:
        return dict(state="log_empty", reason="No exact-label event was retained in this slot's log. Trigger unknown.")
    return dict(state="review_required", events=candidates,
                reason="Review the exact launchd events alongside the recorder. An event alone leaves the trigger unknown.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    setup = actions.add_parser("prepare", help="stage a private manifest, plist and recorder")
    setup.add_argument("--label", required=True)
    setup.add_argument("--slots", type=int, nargs=3, required=True)
    setup.add_argument("--fixture", action="store_true", help="label disposable preparations as fixtures")
    setup.add_argument("--goal-scope", type=Path, help="approved read-only scope for a single local Goal")
    review = actions.add_parser("inspect", help="export slot state for the local Braiin viewer")
    review.add_argument("--invocations", type=Path, help="independently sourced invocation rows")
    calendar = actions.add_parser("calendar-evidence", help="read closed slots from the exact label's macOS log")
    for action in (setup, review, calendar):
        action.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    try:
        now = int(time.time())
        if args.action == "prepare":
            scope = read_json(args.goal_scope) if args.goal_scope else None
            prepare(args.label, args.directory, args.slots, now, fixture=args.fixture, goal_scope=scope)
            result = inspect(args.directory, now)
        elif args.action == "calendar-evidence":
            result = calendar_evidence(args.directory, now)
        else:
            invocations = read_invocation_rows(args.invocations) if args.invocations is not None else None
            result = inspect(args.directory, now, invocations)
    except (AttributeError, OSError, KeyError, OverflowError, TypeError, ValueError) as error:
        parser.exit(2, f"{error}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
