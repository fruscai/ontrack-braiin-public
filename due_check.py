"""Emit one local recovery request, or reconcile independently collected proof."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from ontrack import digest, encoded, fresh, named, read_json, require

TERMINAL = {"completed", "failed", "interrupted", "cancelled"}


def check(db, plan, observed, now, dispatch, receipt_path):
    target = plan["target"]
    action = plan["action"]
    scope = plan["approval"]
    acceptance = plan["acceptance"]
    require(all(named(plan[k]) for k in ("goal", "goal_ref", "stop_criterion", "last_action")),
            "incomplete written plan")
    require(all(named(target[k]) for k in ("id", "host")), "missing exact target")
    require(all(named(action[k]) for k in ("id", "command")) and named(acceptance),
            "missing typed action or acceptance criterion")
    require(named(plan["receipt_marker"]) and named(plan["expected_output"]),
            "missing expected fixture output")
    bindings = {k: plan[k] for k in ("target", "goal", "goal_ref", "stop_criterion",
                                     "last_action", "prior_turn", "action", "acceptance",
                                     "receipt_marker", "expected_output")}
    if "live_gate" in plan:
        bindings["live_gate"] = plan["live_gate"]
    key = digest(encoded(bindings).encode())

    def result(state, reason, **extra):
        return dict(state=state, reason=reason, idempotency_key=key, **extra)

    if (any(observed.get(k) != target[k] for k in ("id", "host"))
            or not fresh(observed.get("read_at"), now)):
        return result("held", "stale or mismatched exact-thread observation")
    if observed.get("uncertain_write") is not False:
        return result("held", "uncertain write status")
    if observed.get("end_state") == "verified" and dispatch is None:
        return result("held", "written end state already verified")
    if observed.get("end_state") not in ("incomplete", "verified") or not named(observed.get("end_state_ref")):
        return result("held", "missing independently observed end-state evidence")
    previous = db.execute("SELECT emitted_at FROM requests WHERE id=?", (key,)).fetchone()
    if dispatch is not None:
        if (not previous or dispatch.get("key") != key or dispatch.get("target") != target
                or dispatch.get("prior_turn") != plan["prior_turn"]
                or dispatch.get("visible") is not True or not named(dispatch.get("ref"))
                or type(dispatch.get("at")) is not int
                or type(scope.get("until")) is not int or dispatch["at"] >= scope["until"]
                or not previous[0] <= dispatch["at"] <= observed["read_at"]):
            return result("held", "unverified or mismatched dispatch evidence")
        if observed.get("turn") in (None, plan["prior_turn"]) or observed.get("turn") != dispatch.get("new_turn"):
            return result("failed_checkpoint", "dispatch has no matching new turn")
        if observed.get("receipt_marker") != plan["receipt_marker"]:
            return result("failed_checkpoint", "new turn has no independently observed receipt marker")
        if receipt_path is None or not receipt_path.is_file():
            return result("failed_checkpoint", "new turn has no verifiable output")
        try:
            raw = receipt_path.read_bytes()
            receipt = json.loads(raw)
            written_at = int(receipt_path.stat().st_mtime)
        except (OSError, ValueError):
            return result("failed_checkpoint", "new output is unreadable")
        if (not isinstance(receipt, dict) or receipt.get("key") != key
                or receipt.get("marker") != plan["receipt_marker"]
                or receipt.get("acceptance") != acceptance or receipt.get("passed") is not True
                or receipt.get("source") != "offline_fixture"
                or not named(receipt.get("output")) or receipt.get("output_sha256") != digest(receipt["output"].encode())
                or receipt.get("output", "").strip() != plan["expected_output"]
                or not dispatch["at"] <= written_at <= observed["read_at"]):
            return result("failed_checkpoint", "output lacks matching acceptance proof")
        return result("recovery_verified", "new turn and independent output match",
                      turn=observed["turn"], receipt_sha256=digest(raw))
    if previous:
        if type(scope.get("until")) is int and now >= scope["until"]:
            return result("failed_checkpoint", "request window ended without verified dispatch or output")
        return result("held", "request already emitted; reconcile before repeating")
    if (observed.get("turn") != plan["prior_turn"] or observed.get("turn_status") not in TERMINAL
            or observed.get("chat_status") != "idle"):
        return result("held", "exact prior turn is not verified stopped")
    if action["id"] == plan["last_action"] or action.get("mode") not in ("offline", "cursor"):
        return result("held", "no distinct safe action")
    if "live_gate" in observed or "live_gate" in plan:
        gate = plan.get("live_gate")
        reported = observed.get("live_gate")
        if (not named(gate) or not isinstance(reported, dict) or reported.get("id") != gate
                or not named(reported.get("ref"))):
            return result("held", "live blocker is unverified")
        requirements = action.get("requires")
        if not isinstance(requirements, list) or not all(named(item) for item in requirements):
            return result("held", "action dependencies are unverified")
        if gate in requirements or action["mode"] != "offline":
            return result("held", "proposed action depends on the live gate")
        if requirements:
            return result("held", "offline action still has unverified prerequisites")
    if action["mode"] == "cursor" and observed.get("cursor") != "free":
        return result("held", "cursor occupied or unverified")
    if (scope.get("approved") is not True or scope.get("key") != key
            or not named(scope.get("ref")) or type(scope.get("from")) is not int
            or type(scope.get("until")) is not int or not scope["from"] <= now < scope["until"]):
        return result("held", "missing or expired exact approval")
    db.execute("INSERT INTO requests VALUES (?, ?)", (key, now))
    return result("recovery_due", "stopped incomplete lane with exact scoped action",
                  recovery_request=dict(**bindings, idempotency_key=key))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("plan", "observation", "ledger"):
        parser.add_argument(field, type=Path)
    parser.add_argument("--at", type=int, required=True)
    parser.add_argument("--dispatch", type=Path)
    parser.add_argument("--receipt", type=Path)
    args = parser.parse_args()
    try:
        plan, observed = (read_json(path) for path in (args.plan, args.observation))
        dispatch = read_json(args.dispatch) if args.dispatch else None
        with closing(sqlite3.connect(args.ledger)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, emitted_at INTEGER)")
            db.execute("BEGIN IMMEDIATE")
            output = check(db, plan, observed, args.at, dispatch, args.receipt)
        print(json.dumps(output, indent=2))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error) as error:
        parser.exit(2, f"{error}\n")


if __name__ == "__main__":
    main()
