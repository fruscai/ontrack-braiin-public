#!/usr/bin/env python3
"""One scheduled checkpoint. The only writable recipient is a local fixture."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import sys


ROOT = Path(__file__).resolve().parent
MAX_AGE = 600
ROUTE = "same_thread"
ACTIONS = {
    "guide_enchanting": (
        "With the player in control, confirm the in-world profession values, funds, "
        "materials and current travel/reserve rule. Give the next permitted Enchanting "
        "step and ask for the resulting profession readback."
    ),
}


SYNTHETIC_ACTIONS = {
    "review_sample_inventory": "Review the fictional inventory report and record its expected result.",
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def valid_receipt_seal(receipt):
    if not isinstance(receipt, dict):
        return False
    body = {key: value for key, value in receipt.items() if key != "receipt_sha256"}
    return receipt.get("receipt_sha256") == digest(encoded(body).encode())


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, f"duplicate JSON key {key}")
        result[key] = value
    return result


def read_json(path):
    return json.loads(path.read_bytes(), object_pairs_hook=unique_object,
                      parse_constant=lambda value: require(False, f"invalid constant {value}"))


def named(value):
    return isinstance(value, str) and bool(value.strip())


def metrics(value):
    return (isinstance(value, dict) and bool(value)
            and all(named(key) and type(number) is int and number >= 0
                    for key, number in value.items()))


def validate_registry(path, pin, *, synthetic=False):
    raw = path.read_bytes()
    require(digest(raw) == pin, "registry does not match the reviewed SHA-256")
    registry = json.loads(raw, object_pairs_hook=unique_object,
                          parse_constant=lambda value: require(False, f"invalid constant {value}"))
    require(isinstance(registry, dict) and registry.get("schema") == 1,
            "unsupported registry schema")
    goals = registry.get("goals")
    require(isinstance(goals, list) and goals, "registry needs an exact thread roster")
    roster = {}
    actions = SYNTHETIC_ACTIONS if synthetic else ACTIONS
    for goal in goals:
        require(isinstance(goal, dict), "invalid goal")
        thread = goal.get("thread")
        require(named(thread) and thread not in roster, "missing or duplicate thread")
        require(not synthetic or thread.startswith("fixture:"),
                "synthetic registry requires fixture-only thread IDs")
        require(type(goal.get("version")) is int and goal["version"] > 0, "invalid goal version")
        require(metrics(goal.get("end_state")) and named(goal.get("proof_kind"))
                and named(goal.get("proof_screen")),
                "invalid goal end state")
        require(named(goal.get("independent_work")), "missing independent work")
        action = goal["action"]
        require(action["type"] in actions and action["route"] == ROUTE
                and isinstance(action["requires"], dict) and action["requires"]
                and all(named(k) and named(v) for k, v in action["requires"].items()),
                "invalid typed action or prerequisites")
        require(isinstance(goal.get("auxiliary"), list) and all(named(k) for k in goal["auxiliary"]),
                "invalid auxiliary checks")
        source = goal["source"]
        require(named(source["file"]) and named(source["reference"]) and named(source["excerpt"]),
                "missing goal source reference")
        root = path.resolve().parent
        source_path = (root / source["file"]).resolve()
        require(source_path.is_relative_to(root), "goal source must be in the registry folder")
        source_bytes = source_path.read_bytes()
        require(digest(source_bytes) == source["sha256"]
                and source["excerpt"] in source_bytes.decode(), "goal source changed or excerpt absent")
        roster[thread] = (goal, digest(encoded(goal).encode()))
    return roster


def fresh(at, now):
    return type(at) is int and 0 <= now - at <= MAX_AGE


def proof(goal, row):
    return (row.get("proof_kind") == goal["proof_kind"]
            and isinstance(row.get("auxiliary"), dict)
            and row["auxiliary"].get("screen") == goal["proof_screen"]
            and metrics(row.get("measurements"))
            and set(goal["end_state"]).issubset(row["measurements"]))


def advanced(goal, before, after):
    keys = goal["end_state"]
    return (all(after[k] >= before[k] for k in keys)
            and any(min(after[k], keys[k]) > min(before[k], keys[k]) for k in keys))


def decide(goal, lock, row, permission, now):
    thread = goal["thread"]
    base = dict(thread=thread, version=goal["version"], goal_sha256=lock,
                end_state=goal["end_state"], goal_source=goal["source"]["reference"])

    def result(state, reason, **details):
        return dict(base, state=state, reason=reason, **details)

    if not isinstance(row, dict) or row.get("thread") != thread:
        return result("unverified", "missing exact-thread evidence")
    if not fresh(row.get("observed_at"), now) or not named(row.get("reference")):
        return result("unverified", "stale, future-dated or missing evidence reference")
    base["evidence"] = row["reference"]
    if row.get("access") != "verified":
        return result("unverified", "exact-thread access unverified")
    if row.get("owner_state") == "paused" and named(row.get("owner_reference")):
        return result("paused", row["owner_reference"])
    if row.get("owner_state") != "active" or not named(row.get("owner_reference")):
        return result("unverified", "current owner direction unverified")
    if row.get("cursor") not in ("owner", "free", "other"):
        return result("unverified", "cursor ownership unverified")
    if row.get("tool") not in ("available", "denied"):
        return result("unverified", "route access unverified")
    if row.get("lane") not in ("stalled", "working", "idle"):
        return result("unverified", "current lane activity unverified")
    if isinstance(row.get("auxiliary"), dict):
        base["auxiliary"] = {k: row["auxiliary"][k] for k in goal["auxiliary"]
                             if k in row["auxiliary"]}
    if metrics(row.get("measurements")):
        base["observed_values"] = row["measurements"]
        base["proof_kind"] = row.get("proof_kind")
    if proof(goal, row):
        values = row["measurements"]
        if all(values[k] >= minimum for k, minimum in goal["end_state"].items()):
            return result("complete", "end state verified from source readback", measured=values)
        before = row.get("previous")
        if (row["lane"] == "working" and isinstance(before, dict) and proof(goal, before)
                and before.get("thread") == thread and named(before.get("reference"))
                and before["reference"] != row["reference"]
                and fresh(before.get("observed_at"), now)
                and before["observed_at"] < row["observed_at"]
                and advanced(goal, before["measurements"], values)):
            return result("progressing", "current goal measurements advanced", measured=values,
                          previous=before["measurements"], previous_evidence=before["reference"])
    if row["lane"] != "stalled" or not named(row.get("incident")) or not named(row.get("failed_attempt")):
        return result("unverified", "no measured progress or verified stall")
    action = goal["action"]
    prerequisites = row.get("prerequisites", {})
    base["independent_work"] = goal["independent_work"]
    base["failed_attempt"] = row["failed_attempt"]
    if row["tool"] == "denied":
        reason = row.get("denial")
        if not named(reason):
            return result("unverified", "route denied; exact denial unavailable")
        return result("gated", reason)
    if row["cursor"] == "other":
        return result("gated", "wait for the current cursor owner to release the lane")
    if not isinstance(prerequisites, dict) or any(
        type(prerequisites.get(key)) is not bool for key in action["requires"]
    ):
        return result("unverified", "prerequisite evidence incomplete")
    missing = [handoff for key, handoff in action["requires"].items() if not prerequisites[key]]
    if missing:
        return result("gated", "owner handoff required", missing=missing)
    if not proof(goal, row):
        return result("unverified", "missing live baseline for recovery measurement")
    binding = dict(thread=thread, goal_sha256=lock, route=action["route"], action=action["type"])
    if (not isinstance(permission, dict) or permission.get("allowed") is not True
            or any(permission.get(k) != v for k, v in binding.items())
            or not named(permission.get("owner_reference"))
            or type(permission.get("granted_at")) is not int
            or type(permission.get("expires_at")) is not int
            or not permission["granted_at"] <= now < permission["expires_at"]):
        return result("gated", "explicit scoped permission required", permission_needed=binding)
    targets = ", ".join(f"{name} ≥ {minimum}" for name, minimum in goal["end_state"].items())
    instructions = (ACTIONS | SYNTHETIC_ACTIONS)[action["type"]]
    return result("solvable", "authorized same-thread action", action=binding,
                  permission_evidence=permission["owner_reference"],
                  handoff=f"Finish line is {targets}. {instructions}")


def read_optional(path):
    if path is None:
        return {}
    try:
        value = read_json(path)
        require(isinstance(value, dict), "expected an object")
        return value
    except FileNotFoundError:
        return {}


def reconcile(db, inbox, entry, goal, lock, row, decision, now):
    key, status, payload, baseline, claimed_at, goal_lock = entry
    display = dict(key=key, status=status)
    if status in ("recovered", "withdrawn"):
        return display
    receipt = inbox.execute("SELECT thread, payload FROM inbox WHERE key=?", (key,)).fetchone()
    if receipt is None:
        return dict(display, status="pending", reason="delivery unknown; hold for receipt")
    if receipt != (goal["thread"], payload):
        return dict(display, status="readback_mismatch",
                    reason="recipient thread or message differs; reconcile before any send")
    db.execute("UPDATE attempts SET status='delivered' WHERE key=?", (key,))
    if (lock == goal_lock and decision["state"] in ("progressing", "complete", "solvable", "gated")
            and proof(goal, row) and claimed_at < row["observed_at"] <= now
            and advanced(goal, json.loads(baseline), row["measurements"])):
        db.execute("UPDATE attempts SET status='recovered' WHERE key=?", (key,))
        return dict(display, status="recovered", measured=row["measurements"],
                    evidence=row["reference"], previous=json.loads(baseline))
    return dict(display, status="delivered", reason="awaiting new goal progress evidence")


def current_owner(db, thread, row, now):
    if (not isinstance(row, dict) or row.get("thread") != thread
            or row.get("access") != "verified" or not fresh(row.get("observed_at"), now)
            or not named(row.get("reference")) or not named(row.get("owner_reference"))
            or row.get("owner_state") not in ("active", "paused")):
        return False
    at = row.get("owner_at")
    if at is None and row["owner_state"] == "paused":
        at = row["observed_at"]
    if type(at) is not int or not 0 <= at <= row["observed_at"]:
        return False
    direction = (at, row["owner_state"], row["owner_reference"])
    latest = db.execute("SELECT at, state, reference FROM owners WHERE thread=?", (thread,)).fetchone()
    if latest and at <= latest[0]:
        return direction == latest
    db.execute("INSERT OR REPLACE INTO owners VALUES (?, ?, ?, ?)", (thread, *direction))
    return True


def verified_non_delivery(receipt, original, decision, row, permission, now):
    key, status, _, _, claimed_at, lock = original
    if not isinstance(receipt, dict) or not isinstance(permission, dict):
        return False
    binding = decision["action"]
    expected = dict(binding, attempt_key=key, outcome="verified_not_applied",
                    source_kind="fixture_recipient_final")
    at = receipt.get("observed_at")
    return (
        status == "pending" and lock == binding["goal_sha256"]
        and key == digest(encoded([binding["thread"], row["incident"]]).encode())
        and all(receipt.get(field) == value for field, value in expected.items())
        and named(receipt.get("reference")) and receipt["reference"] != row["reference"]
        and fresh(at, now) and claimed_at < at <= row["observed_at"]
        and permission.get("retry_of") == key
        and permission.get("owner_direction") == row["owner_reference"]
        and permission["granted_at"] >= row["owner_at"]
    )


def fixture_tick(state_dir, roster, evidence_path, permissions_path, now, mode, non_delivery_path=None):
    state_dir.mkdir(parents=True, exist_ok=True)
    with (closing(sqlite3.connect(state_dir / "supervisor.sqlite", timeout=15)) as db,
          closing(sqlite3.connect(state_dir / "fixture-inbox.sqlite", timeout=15)) as inbox):
        db.executescript("""
            CREATE TABLE IF NOT EXISTS versions (
                thread TEXT PRIMARY KEY, version INTEGER, goal_lock TEXT, last_tick INTEGER
            );
            CREATE TABLE IF NOT EXISTS attempts (
                key TEXT PRIMARY KEY, thread TEXT, incident TEXT, status TEXT, payload TEXT,
                baseline TEXT, claimed_at INTEGER, goal_lock TEXT, UNIQUE(thread, incident)
            );
            CREATE TABLE IF NOT EXISTS retry_claims (
                original_key TEXT PRIMARY KEY, retry_key TEXT UNIQUE NOT NULL, evidence TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS owners (
                thread TEXT PRIMARY KEY, at INTEGER, state TEXT, reference TEXT
            );
        """)
        inbox.execute("CREATE TABLE IF NOT EXISTS inbox (key TEXT PRIMARY KEY, thread TEXT, payload TEXT)")
        results = []
        for thread, (goal, lock) in roster.items():
            with db:
                db.execute("BEGIN IMMEDIATE")
                previous = db.execute("SELECT version, goal_lock, last_tick FROM versions WHERE thread=?",
                                      (thread,)).fetchone()
                row = read_optional(evidence_path).get(thread)
                permission = read_optional(permissions_path).get(thread)
                decision = decide(goal, lock, row, permission, now)
                results.append(decision)
                if previous and (now < previous[2] or goal["version"] < previous[0]
                                 or (goal["version"] == previous[0] and lock != previous[1])):
                    decision.update(state="unverified", reason="tick or reviewed goal version conflicts with ledger")
                    decision.pop("handoff", None)
                    decision.pop("action", None)
                    continue
                db.execute("INSERT OR REPLACE INTO versions VALUES (?, ?, ?, ?)",
                           (thread, goal["version"], lock, now))
                owner_current = current_owner(db, thread, row, now)
                pending = db.execute("""
                    SELECT key, status, payload, baseline, claimed_at, goal_lock
                    FROM attempts WHERE thread=? AND status IN ('pending', 'delivered')
                """, (thread,)).fetchone()
                retry_of = None
                receipt = None
                if pending:
                    decision["delivery"] = reconcile(db, inbox, pending, goal, lock, row, decision, now)
                    prior_key = pending[0]
                    retry = db.execute("SELECT original_key FROM retry_claims WHERE retry_key=?",
                                       (prior_key,)).fetchone()
                    if retry:
                        decision["delivery"]["retry_of"] = retry[0]
                    if (retry or decision["delivery"]["status"] != "pending"
                            or decision["state"] != "solvable" or not owner_current):
                        continue
                    if db.execute("SELECT 1 FROM retry_claims WHERE original_key=?",
                                  (prior_key,)).fetchone():
                        continue
                    receipt = read_optional(non_delivery_path).get(prior_key)
                    if not verified_non_delivery(receipt, pending, decision, row, permission, now):
                        continue
                    retry_of = prior_key
                if decision["state"] != "solvable":
                    continue
                key = digest(encoded([thread, row["incident"]]).encode())
                incident = row["incident"]
                previous_attempt = db.execute("""
                    SELECT COALESCE(retry.key, original.key), COALESCE(retry.status, original.status),
                           claims.original_key
                    FROM attempts AS original
                    LEFT JOIN retry_claims AS claims ON claims.original_key=original.key
                    LEFT JOIN attempts AS retry ON retry.key=claims.retry_key
                    WHERE original.key=?
                """, (key,)).fetchone()
                if retry_of:
                    key = digest(encoded([retry_of, "retry", 1]).encode())
                    incident = f"retry:{key}"
                    db.execute("INSERT INTO retry_claims VALUES (?, ?, ?)", (retry_of, key, encoded(receipt)))
                    db.execute("UPDATE attempts SET status='not_delivered' WHERE key=?", (retry_of,))
                elif previous_attempt:
                    attempt_key, status, original_key = previous_attempt
                    decision["delivery"] = dict(key=attempt_key, status=status,
                                                reason="incident already claimed")
                    if original_key:
                        decision["delivery"]["retry_of"] = original_key
                    continue
                elif isinstance(permission, dict) and "retry_of" in permission:
                    decision.update(state="gated", reason="retry grant requires its original attempt")
                    decision.pop("handoff")
                    decision.pop("action")
                    continue
                payload = decision["handoff"]
                baseline = encoded(row["measurements"])
                db.execute("INSERT INTO attempts VALUES (?, ?, ?, 'pending', ?, ?, ?, ?)",
                           (key, thread, incident, payload, baseline, now, lock))

            # Only the claim winner may contact the fixture recipient. Re-read immediately
            # before the attempt. If the process dies, later ticks only reconcile the claim.
            with db:
                db.execute("BEGIN IMMEDIATE")
                latest = db.execute("SELECT goal_lock, last_tick FROM versions WHERE thread=?",
                                    (thread,)).fetchone()
                if (latest != (lock, now) or row != read_optional(evidence_path).get(thread)
                        or (retry_of and (not current_owner(db, thread, row, now)
                                         or receipt != read_optional(non_delivery_path).get(retry_of)
                                         or inbox.execute("SELECT 1 FROM inbox WHERE key=?",
                                                          (retry_of,)).fetchone()))
                        or permission != read_optional(permissions_path).get(thread)):
                    db.execute("UPDATE attempts SET status='withdrawn' WHERE key=?", (key,))
                    if retry_of:
                        db.execute("UPDATE attempts SET status='pending' WHERE key=?", (retry_of,))
                    decision.update(state="unverified", reason="tick, evidence or permission changed after claim",
                                    delivery=dict(key=key, status="withdrawn"))
                    decision.pop("handoff")
                    decision.pop("action")
                    continue
                if mode != "no_receipt":
                    with inbox:
                        inbox.execute("INSERT INTO inbox VALUES (?, ?, ?)",
                                      (key, thread if mode != "wrong_thread" else "fixture-wrong-thread", payload))
                    if mode == "crash_after_accept":
                        raise SystemExit(73)
            after = read_optional(evidence_path).get(thread)
            observed = decide(goal, lock, after, read_optional(permissions_path).get(thread), now)
            with db:
                db.execute("BEGIN IMMEDIATE")
                entry = db.execute("""
                    SELECT key, status, payload, baseline, claimed_at, goal_lock FROM attempts WHERE key=?
                """, (key,)).fetchone()
                decision["delivery"] = reconcile(db, inbox, entry, goal, lock, after, observed, now)
                if retry_of:
                    decision["delivery"]["retry_of"] = retry_of
            decision["post_attempt"] = observed
        return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    default_registry = ROOT / "fixtures/registry.json"
    parser.add_argument("--registry", type=Path, default=default_registry,
                        help="explicit registry file; see the README for the bundled synthetic demo")
    parser.add_argument("--registry-sha256", required=True, help="digest taken from the reviewed registry")
    parser.add_argument("--synthetic-registry", action="store_true", help="allow synthetic action types for read-only fixture evaluation")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("validate")
    tick = commands.add_parser("tick")
    tick.add_argument("--at", type=int, required=True, help="scheduler supplied Unix timestamp")
    tick.add_argument("--evidence", type=Path, required=True)
    tick.add_argument("--permissions", type=Path)
    tick.add_argument("--fixture-state", type=Path, help="enables SQLite fixture recipient only")
    tick.add_argument("--fixture-non-delivery", type=Path, help="independent fixture receipt JSON")
    tick.add_argument("--fixture-mode", default="normal",
                      choices=("normal", "wrong_thread", "crash_after_accept", "no_receipt"))
    args = parser.parse_args()
    try:
        require(not args.synthetic_registry or not getattr(args, "fixture_state", None),
                "synthetic registry cannot use the writable fixture recipient")
        if args.registry == default_registry and not default_registry.is_file():
            raise ValueError("Default registry unavailable. Pass --registry and its reviewed digest; see the README.")
        roster = validate_registry(args.registry, args.registry_sha256, synthetic=args.synthetic_registry)
        if args.command == "validate":
            output = dict(goals=[dict(thread=thread, version=goal["version"], goal_sha256=lock)
                                 for thread, (goal, lock) in roster.items()])
        else:
            require(args.at >= 0, "invalid scheduler tick timestamp")
            require(not args.fixture_non_delivery or args.fixture_state,
                    "non-delivery evidence is supported only by the local fixture")
            if args.fixture_state:
                require(all(thread.startswith("fixture:") for thread in roster),
                        "fixture recipient requires fixture-only thread IDs")
                results = fixture_tick(args.fixture_state, roster, args.evidence, args.permissions,
                                       args.at, args.fixture_mode, args.fixture_non_delivery)
            else:
                evidence = read_optional(args.evidence)
                permissions = read_optional(args.permissions)
                results = [decide(goal, lock, evidence.get(thread), permissions.get(thread), args.at)
                           for thread, (goal, lock) in roster.items()]
            output = dict(mode="fixture" if args.fixture_state else "dry-run", tick=args.at,
                          live_dispatch=False, decisions=results)
        print(json.dumps(output, indent=2))
    except (OSError, ValueError, KeyError, AttributeError, TypeError, sqlite3.Error) as error:
        print(json.dumps(dict(error=str(error), live_dispatch=False)), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
