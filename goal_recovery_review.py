"""Check saved evidence for a status-only recovery of the exact native Goal."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import time

from ontrack import digest, encoded, fresh, named, read_json, require

NATIVE_GOAL_SOURCE = "codex_app_server.thread/goal/get"
NATIVE_RESUME_SOURCE = "codex_app_server.thread/goal/set"
CONNECTOR_SOURCE = "desktop_codex.read_thread"
USAGE_FIELDS = ("tokens_used", "time_used_seconds")
CONTINUITY_FIELDS = ("created_at", *USAGE_FIELDS)


def object_or_empty(value):
    return value if isinstance(value, dict) else {}


def sha256_string(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def review(packet, directory, now):
    mode = packet.get("mode")
    require(packet.get("version") == 1 and mode in ("fixture", "recorded"),
            "expected a version 1 recorded or fixture recovery packet")
    target = object_or_empty(packet.get("target"))
    require(set(target) == {"id", "host"} and named(target["id"]) and target["host"] == "local",
            "recovery review needs an exact local thread")
    before = object_or_empty(packet.get("before"))
    after = object_or_empty(packet.get("after"))
    resume = object_or_empty(packet.get("resume"))
    work = object_or_empty(packet.get("work"))
    approval = object_or_empty(packet.get("approval"))
    goal_id = before.get("goal_id")
    after_id = after.get("goal_id")
    objective = before.get("objective")
    successor_objective = after.get("objective")
    identity_method = "native_id" if goal_id is not None or after_id is not None else "native_continuity"
    summary = dict(kind="native_goal_recovery_review", mode=mode, checked_at=now,
                   identity_method=identity_method,
                   target=target, before_target=before.get("target"), after_target=after.get("target"),
                   before_goal_id=goal_id if named(goal_id) else None,
                   after_goal_id=after_id if named(after_id) else None,
                   before_created_at=before.get("created_at"), after_created_at=after.get("created_at"),
                   before_objective_sha256=digest(objective.encode()) if named(objective) else None,
                   after_objective_sha256=digest(successor_objective.encode()) if named(successor_objective) else None,
                   before_status=before.get("status"), after_status=after.get("status"),
                   before_turn=before.get("turn_id"), after_turn=after.get("turn_id"),
                   before_at=before.get("at"), after_at=after.get("at"),
                   before_ref=before.get("ref"),
                   live_recovery_proven=False)
    baseline = {field: before.get(field) for field in CONTINUITY_FIELDS}
    if all(type(value) is int and value >= 0 for value in baseline.values()):
        summary["before_native_identity"] = baseline
    if "pilot" in packet:
        binding = object_or_empty(packet["pilot"])
        require(set(binding) - {"scheduled_goal", "fresh_before_required"} == {"run_id", "slot", "manifest_sha256"}
                and named(binding["run_id"])
                and type(binding["slot"]) is int and binding["slot"] >= 0
                and sha256_string(binding["manifest_sha256"]),
                "pilot binding needs the exact run, manifest checksum and nominal slot")
        if "scheduled_goal" in binding:
            scheduled = object_or_empty(binding["scheduled_goal"])
            require(set(scheduled) == {"ref", "at", "sha256"} and named(scheduled["ref"])
                    and type(scheduled["at"]) is int and binding["slot"] <= scheduled["at"]
                    and sha256_string(scheduled["sha256"]),
                    "scheduled Goal binding needs its exact observation reference, time and digest")
        if "fresh_before_required" in binding:
            require(binding["fresh_before_required"] is True and "scheduled_goal" in binding,
                    "selected slots require a pinned original and a new native read")
        summary["pilot"] = binding

    def result(state, code, reason, **extra):
        body = dict(summary, state=state, code=code, reason=reason, **extra)
        return dict(body, review_sha256=digest(encoded(body).encode()))

    if "objective_sha256" in before and (not sha256_string(before["objective_sha256"])
                                       or before["objective_sha256"] != summary["before_objective_sha256"]):
        return result("held", "baseline_objective_unproven",
                      "Supply the native objective text that matches the scheduled observation.")

    if identity_method == "native_id":
        if not named(goal_id) or goal_id == target["id"]:
            return result("held", "native_goal_id_unavailable",
                          "An ID was supplied. Need the distinct native Goal ID before the action.")
        if not named(after_id):
            return result("held", "successor_goal_id_unavailable",
                          "Need a fresh independent read of the same Goal ID after the native action.")
    else:
        server = before.get("owning_server_ref")
        if not named(server) or not named(after.get("owning_server_ref")):
            return result("held", "owning_server_unavailable",
                          "Need native before and after observations from the same owning server.")
        if after["owning_server_ref"] != server or before.get("created_at") != after.get("created_at"):
            return result("held", "identity_changed", "The owning server or native creation time differs.")
        if (type(before.get("created_at")) is not int or type(after.get("created_at")) is not int
                or before["created_at"] < 0):
            return result("held", "goal_continuity_unproven", "Need the exact native Goal creation time.")
    if (before.get("target") != target or after.get("target") != target
            or after_id != goal_id or not named(objective)
            or after.get("objective") != objective):
        return result("held", "identity_changed", "Thread, native Goal ID or objective differs.")
    goal_source = NATIVE_GOAL_SOURCE if mode == "recorded" else "fixture:goal"
    if (any(row.get("source") != goal_source or not fresh(row.get("at"), now)
            or not named(row.get("ref")) for row in (before, after))
            or before["ref"] == after["ref"]):
        return result("held", "native_goal_read_unverified",
                      "The before and after Goals need distinct, fresh, supported readbacks.")
    if before.get("status") not in ("paused", "blocked") or after.get("status") != "active":
        return result("held", "native_goal_status_unverified",
                      "Need a paused or blocked Goal before the action and an Active Goal after it.")
    if not named(before.get("turn_id")):
        return result("held", "native_resume_unproven", "Need the exact prior turn on the original thread.")
    resume_source = NATIVE_RESUME_SOURCE if mode == "recorded" else "fixture:resume"
    if (resume.get("source") != resume_source or resume.get("target") != target
            or resume.get("goal_id") != goal_id or resume.get("prior_turn") != before["turn_id"]
            or resume.get("operation") != "status_only_resume" or resume.get("result") != "applied"
            or not named(resume.get("action_id")) or not named(resume.get("ref"))
            or type(resume.get("at")) is not int or not before["at"] <= resume["at"] <= after["at"]):
        return result("held", "native_resume_unproven",
                      "Need a supported, applied status-only action for the exact original Goal.")
    if (approval.get("approved") is not True or approval.get("target") != target
            or approval.get("goal_id") != goal_id or approval.get("operation") != "status_only_resume"
            or not named(approval.get("ref")) or resume.get("approval_ref") != approval["ref"]
            or type(approval.get("from")) is not int or type(approval.get("until")) is not int
            or not approval["from"] <= resume["at"] < approval["until"]):
        return result("held", "approval_unproven", "Need the exact owner approval and valid action window.")
    if identity_method == "native_continuity":
        action_goal = object_or_empty(resume.get("goal_readback"))
        if (approval.get("owning_server_ref") != server
                or approval.get("created_at") != before["created_at"]
                or approval.get("objective_sha256") != summary["before_objective_sha256"]):
            return result("held", "approval_unproven",
                          "Owner approval must bind the exact server, creation time and objective.")
        if (resume.get("request") != {"threadId": target["id"], "status": "active"}
                or resume.get("owning_server_ref") != server
                or action_goal.get("target") != target or action_goal.get("status") != "active"
                or type(action_goal.get("created_at")) is not int
                or action_goal["created_at"] != before["created_at"] or before["created_at"] > before["at"]
                or action_goal.get("objective") != objective):
            return result("held", "native_resume_unproven",
                          "Need the owning server's exact status-only request and Active action readback.")
        if any(type(row.get(field)) is not int or row[field] < 0
               for row in (before, action_goal, after) for field in USAGE_FIELDS):
            return result("held", "goal_continuity_unproven",
                          "Need native usage counters before, during and after the action.")
        if any(not before[field] <= action_goal[field] <= after[field] for field in USAGE_FIELDS):
            return result("held", "goal_usage_reset", "Native usage decreased during the action or later readback.")
        summary["owning_server_ref"] = server
        summary["usage_preserved"] = True
    native_refs = {before["ref"], after["ref"], resume["ref"], approval["ref"]}
    if len(native_refs) != 4:
        return result("held", "copied_evidence", "The native before, action, approval and after references must be distinct.")
    if scheduled := summary.get("pilot", {}).get("scheduled_goal"):
        if before["ref"] == scheduled["ref"]:
            if summary["pilot"].get("fresh_before_required"):
                return result("held", "scheduled_goal_baseline_mismatch",
                              "The selected slot requires a fresh before-action observation.")
            if before["at"] != scheduled["at"]:
                return result("held", "scheduled_goal_baseline_mismatch",
                              "A reused native read reference must keep its original observation time.")
        elif before["at"] <= scheduled["at"] or scheduled["ref"] in native_refs:
            return result("held", "scheduled_goal_baseline_mismatch",
                          "The refreshed before-state must be later and distinct from the scheduled observation.")
    summary["native_resume_evidence"] = dict(action_ref=resume["ref"], action_at=resume["at"],
                                             after_ref=after["ref"], after_at=after["at"])
    if not named(after.get("turn_id")) or before["turn_id"] == after["turn_id"]:
        return result("held", "same_thread_successor_missing",
                      "The native Goal must have a distinct successor turn on the original thread.")
    output_source = CONNECTOR_SOURCE if mode == "recorded" else "fixture:work"
    if (work.get("target") != target or work.get("goal_id") != goal_id
            or work.get("turn_id") != after["turn_id"] or work.get("action_id") != resume["action_id"]
            or work.get("source") != output_source or work.get("status") != "completed"
            or work.get("item_type") not in ("commandExecution", "fileChange")
            or (work["item_type"] == "commandExecution"
                and (type(work.get("exit_code")) is not int or work["exit_code"] != 0))
            or not named(work.get("item_id")) or not named(work.get("ref"))
            or not fresh(work.get("at"), now) or type(work.get("produced_at")) is not int
            or not resume["at"] <= work["produced_at"] <= work["at"]):
        return result("held", "same_thread_output_unproven",
                      "Need a fresh successful work item on the exact successor after the native action.")
    artifact = object_or_empty(work.get("artifact"))
    path_text = artifact.get("path")
    expected = artifact.get("sha256")
    previous = before.get("output_sha256")
    if (not named(path_text) or not sha256_string(expected)
            or "output_sha256" not in before or not named(before.get("output_ref"))
            or (previous is not None and not sha256_string(previous))
            or previous == expected):
        return result("held", "fresh_artifact_unproven",
                      "Need a declared output with a different digest from the earlier output.")
    work_refs = {work["ref"], before["output_ref"]}
    if len(native_refs | work_refs) != 6 or (scheduled and scheduled["ref"] in work_refs):
        return result("held", "copied_evidence", "Goal, approval, action, baseline and work sources must be distinct.")
    path = directory / path_text
    if not path.is_file() or path.absolute() != path.resolve() or not path.resolve().is_relative_to(directory):
        return result("held", "artifact_unavailable", "Read the exact ordinary output file beside this packet.")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as output:
            initial = os.fstat(output.fileno())
            if not stat.S_ISREG(initial.st_mode):
                return result("held", "artifact_unavailable", "Need a regular successor output file.")
            hasher = sha256()
            for chunk in iter(lambda: output.read(1024 * 1024), b""):
                hasher.update(chunk)
            final = os.fstat(output.fileno())
            named_file = path.stat(follow_symlinks=False)
    except OSError:
        return result("held", "artifact_unavailable", "The original successor output could not be read.")
    fields = ("st_dev", "st_ino", "st_mode", "st_mtime_ns", "st_ctime_ns", "st_size")
    if (not resume["at"] <= int(initial.st_mtime) <= work["at"] or hasher.hexdigest() != expected
            or any(getattr(initial, key) != getattr(final, key) or getattr(final, key) != getattr(named_file, key)
                   for key in fields)):
        return result("held", "artifact_readback_mismatch", "Output file digest or write time differs from the evidence.")
    if mode == "fixture":
        return result("fixture_verified", "fixture_matched", "The disposable recovery evidence matched.",
                      output_sha256=expected)
    return result("evidence_matches", "source_review_required",
                  "The evidence and output match. Review their original supported sources before confirming recovery.",
                  output_sha256=expected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("packet", type=Path)
    args = parser.parse_args()
    try:
        filename = args.packet.resolve(strict=True)
        report = review(read_json(filename), filename.parent, int(time.time()))
    except (OSError, ValueError, TypeError, AttributeError, KeyError) as error:
        parser.exit(2, f"{error}\n")
    print(json.dumps(report, indent=2))
    return 1 if report["state"] == "held" else 0


if __name__ == "__main__":
    raise SystemExit(main())
