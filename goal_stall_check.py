"""Classify a single approved read-only native Goal observation without Dot."""
import argparse
import json
from pathlib import Path
import re
import time

from goal_route_preflight import preflight
from ontrack import digest, fresh, named, read_json, require


def validate_scope(scope):
    require(isinstance(scope, dict) and scope.get("version") == 1
            and scope.get("read_only") is True and scope.get("approved") is True
            and named(scope.get("approval_ref")),
            "need a version 1 owner-approved read-only Goal scope")
    target = scope.get("target")
    require(isinstance(target, dict) and set(target) == {"id", "host"}
            and named(target["id"]) and target["host"] == "local", "need one exact approved local thread")
    objective = scope.get("objective_sha256")
    require(isinstance(objective, str) and re.fullmatch(r"[a-f0-9]{64}", objective) is not None
            and type(scope.get("from")) is int and type(scope.get("until")) is int
            and 0 <= scope["from"] < scope["until"]
            and type(scope.get("owner_paused")) is bool
            and type(scope.get("stall_after_seconds")) is int and scope["stall_after_seconds"] > 0,
            "need a locked objective, approval window, owner pause and stall interval")
    return scope


def check(scope, *, observe=preflight, clock=time.time):
    validate_scope(scope)
    target = scope["target"]
    checked = int(clock())
    report = dict(kind="goal_stall_check", target=target, checked_at=checked,
                  objective_sha256=scope["objective_sha256"], recovery_authorized=False)

    def result(state, reason, **fields):
        return dict(report, state=state, reason=reason, **fields)

    if not scope["from"] <= checked < scope["until"]:
        return result("scope_closed", "The approved read window is closed.")
    if scope["owner_paused"]:
        return result("owner_paused", "The owner paused this Goal.")
    current = observe(target["id"], target["host"], discover_turn=True)
    report["checked_at"] = now = int(clock())
    report["route_state"] = current.get("state")
    if not scope["from"] <= now < scope["until"]:
        return result("scope_closed", "The approved window ended during observation.")
    if current["state"] != "native_goal_read":
        return result("source_held", current.get("reason", "Need an exact independent native Goal read."))
    evidence = current.get("observer_evidence", {})
    latest = current.get("latest_turn", {})
    status = current.get("goal_status")
    if (current.get("target") != target or evidence.get("target") != target
            or evidence.get("source") != "codex_app_server.thread/goal/get"
            or not named(latest.get("id")) or evidence.get("turn") != latest["id"]
            or evidence.get("status") != status or not named(evidence.get("ref"))
            or not fresh(evidence.get("at"), now) or type(evidence.get("confirmed_at")) is not int
            or not checked <= evidence["at"] <= evidence["confirmed_at"] <= now
            or not named(current.get("goal_objective"))):
        return result("source_held", "The same thread, Goal and latest turn were not independently bound.")
    if (digest(current["goal_objective"].encode()) != scope["objective_sha256"]
            or evidence.get("objective_sha256") != scope["objective_sha256"]):
        return result("goal_changed", "The current native objective differs from the approved objective.")
    report.update(goal_status=status, turn=latest["id"], turn_status=latest.get("status"),
                  observed_at=evidence["at"], evidence_ref=evidence["ref"], evidence_source=evidence["source"])
    if "native_identity" in current:
        report["native_identity"] = current["native_identity"]
    if status in ("blocked", "paused", "usageLimited", "budgetLimited", "complete"):
        states = {"blocked": ("native_blocked", "The native Goal reports Blocked."),
                  "paused": ("native_paused", "The native Goal reports Paused."),
                  "usageLimited": ("native_limited", "The native Goal reports a usage limit."),
                  "budgetLimited": ("native_limited", "The native Goal reports a budget limit."),
                  "complete": ("native_complete", "The native Goal reports Complete. Output was not reviewed.")}
        return result(*states[status])
    if status != "active":
        return result("source_held", "Native Goal status is unknown.")
    if current.get("thread_status") == "active" and latest.get("status") == "inProgress":
        return result("turn_active", "An exact turn is in progress. Fresh output has not been checked.")
    ended = latest.get("completedAt")
    if (current.get("thread_status") != "idle" or latest.get("status") not in ("completed", "interrupted", "failed")
            or type(ended) is not int or not 0 <= ended <= evidence["at"]):
        return result("source_held", "Need a stable idle thread and the native end time of its latest turn.")
    idle_for = evidence["at"] - ended
    if idle_for >= scope["stall_after_seconds"]:
        return result("stall_candidate", "The Goal is Active and its last turn ended before the stall threshold.",
                      idle_for_seconds=idle_for)
    return result("idle_within_window", "The last turn ended within the approved stall interval.",
                  idle_for_seconds=idle_for)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scope", type=Path)
    args = parser.parse_args()
    try:
        report = check(read_json(args.scope))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        parser.exit(2, f"{error}\n")
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
