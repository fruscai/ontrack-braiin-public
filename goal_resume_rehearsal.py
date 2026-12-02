"""Review and confirm a stalled Goal's status-only recovery in an isolated fixture."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time

from goal_console import apply_fixture, open_fixture, preview, read_goal
from ontrack import digest, encoded, fresh, named, read_json, require


def prepare(db, thread, check, now):
    require(isinstance(check, dict) and check.get("kind") == "goal_stall_check"
            and check.get("target") == {"id": thread, "host": "local"}
            and check.get("recovery_authorized") is False,
            "need an exact read-only Goal check for this same fixture thread")
    require(check.get("state") == "native_blocked" and check.get("goal_status") == "blocked",
            "only a verified blocked Goal is eligible in this rehearsal")
    require(fresh(check.get("observed_at"), now) and fresh(check.get("checked_at"), now)
            and check["observed_at"] <= check["checked_at"]
            and named(check.get("turn")) and named(check.get("evidence_ref")),
            "need a fresh observation and exact prior turn")
    goal = read_goal(db, thread)
    require(goal["status"] == "blocked" and check.get("objective_sha256") == digest(goal["objective"].encode()),
            "the current fixture Goal differs from the independently observed blocked Goal")
    require(all(type(goal.get(key)) is int and goal[key] >= 0
                for key in ("created_at", "tokens_used", "time_used_seconds")),
            "need creation and usage evidence for the fixture Goal")
    action = dict(method="thread/goal/set", params={"threadId": thread, "status": "active"})
    identity = [thread, goal["created_at"], check["objective_sha256"], check["turn"]]
    body = dict(kind="goal_resume_rehearsal", state="confirmation_required", mode="fixture",
                target=check["target"], prior_turn=check["turn"], incident=digest(encoded(identity).encode()),
                read_only_check=check, native_action_preview=action,
                preview=preview(goal, {"thread_id": thread, "operation": "resume"}),
                live_recovery_proven=False)
    return dict(body, confirmation=digest(encoded(body).encode()))


def confirm(db, thread, saved, confirmation, now):
    checked = prepare(db, thread, saved["read_only_check"], now)
    require(checked == saved and confirmation == checked["confirmation"],
            "owner confirmation does not match this exact current resume preview")
    action_id = checked["incident"]
    body = dict(kind=checked["kind"], mode="fixture", target=checked["target"], action_id=action_id,
                prior_turn=checked["prior_turn"], native_action_preview=checked["native_action_preview"],
                before=checked["preview"]["before"], claimed_at=now, live_recovery_proven=False,
                output_verified=False)
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS fixture_resume_actions
            (id TEXT PRIMARY KEY, state TEXT NOT NULL, record TEXT NOT NULL)""")
        claimed = db.execute("INSERT OR IGNORE INTO fixture_resume_actions VALUES (?, ?, ?)",
            (action_id, "pending", encoded(body))).rowcount
        require(claimed == 1, "this incident already has a resume attempt; inspect its saved readback")
    try:
        reviewed = checked["preview"]
        actual = apply_fixture(db, thread, reviewed, reviewed["confirmation"])
        initial = body["before"]
        preserve = ("thread_id", "objective", "created_at", "tokens_used", "time_used_seconds")
        require(actual["status"] == "active" and all(initial[key] == actual[key] for key in preserve),
                "fixture readback does not corroborate the same Goal and preserved usage")
        body["after"] = actual
        state = "fixture_status_readback"
    except (OSError, ValueError, sqlite3.Error) as error:
        body["reason"] = str(error)
        state = "unverified"
    with db:
        db.execute("UPDATE fixture_resume_actions SET state=?, record=? WHERE id=?",
                   (state, encoded(body), action_id))
    return dict(body, state=state)


def read_attempt(db, thread, action_id):
    exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fixture_resume_actions'").fetchone()
    row = db.execute("SELECT state, record FROM fixture_resume_actions WHERE id=?", (action_id,)).fetchone() if exists else None
    require(row is not None, "no saved attempt for that exact incident")
    state, raw = row
    body = json.loads(raw)
    require(body["target"]["id"] == thread and body["action_id"] == action_id,
            "the saved attempt belongs to a different fixture")
    return dict(body, state="unverified" if state == "pending" else state)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--thread", required=True)
    parser.add_argument("--fixture-db", type=Path)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("prepare").add_argument("check", type=Path)
    sub.add_parser("gui").add_argument("check", type=Path)
    sub.add_parser("status").add_argument("incident")
    apply = sub.add_parser("confirm")
    apply.add_argument("preview", type=Path)
    apply.add_argument("--confirm", required=True)
    args = parser.parse_args()
    if args.fixture_db is None:
        print(json.dumps(dict(kind="goal_resume_rehearsal", mode="disconnected", state="held",
                              target=dict(id=args.thread, host="local"), live_recovery_proven=False,
                              reason="No verified owning Desktop session with guarded status-only writes.")))
        return 1
    try:
        with closing(open_fixture(args.fixture_db)) as db:
            if args.action == "gui":
                from goal_resume_gui import open_gui
                proposed = prepare(db, args.thread, read_json(args.check), int(time.time()))
                open_gui(proposed, lambda reviewed: confirm(
                    db, args.thread, reviewed, reviewed["confirmation"], int(time.time())))
                return 0
            if args.action == "status":
                report = read_attempt(db, args.thread, args.incident)
            elif args.action == "prepare":
                report = prepare(db, args.thread, read_json(args.check), int(time.time()))
            else:
                report = confirm(db, args.thread, read_json(args.preview), args.confirm, int(time.time()))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error) as error:
        parser.exit(2, f"{error}\n")
    print(json.dumps(report, indent=2))
    return 1 if report["state"] == "unverified" else 0


if __name__ == "__main__":
    raise SystemExit(main())
