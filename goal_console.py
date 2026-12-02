"""Inspect and preview Goal edits. Apply only to an explicit temporary fixture."""
import argparse
import difflib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from ontrack import digest, encoded, named, read_json, require


def preview(goal, proposal):
    require(proposal.get("thread_id") == goal["thread_id"], "exact thread mismatch")
    operation = proposal.get("operation")
    require(operation in ("replace_objective", "resume"), "unsupported operation")
    expected = {"thread_id", "operation"}
    if operation == "replace_objective":
        expected.add("objective")
        objective = proposal.get("objective")
        require(named(objective) and len(objective) <= 4000, "objective must contain 1–4000 characters")
        require(objective != goal["objective"], "objective is unchanged")
        diff = list(difflib.unified_diff(goal["objective"].splitlines(),
                                         objective.splitlines(), lineterm=""))
        impact = "Replaces the Goal and resets usage accounting."
    else:
        require(goal["status"] in ("paused", "blocked"), "Goal is not paused or blocked")
        diff = []
        impact = "Updates status only and preserves the objective and usage."
    require(set(proposal) == expected, "unexpected proposal fields")
    body = dict(before=goal, proposal=proposal, objective_diff=diff, impact=impact)
    return dict(body, confirmation=digest(encoded(body).encode()))


def open_fixture(path):
    resolved = path.resolve()
    temporary = Path("/tmp").resolve()
    require(resolved.is_relative_to(temporary) and resolved.parent.name.startswith("ontrack-goal-fixture-"),
            "fixture must be in a dedicated /tmp/ontrack-goal-fixture-* directory")
    require(resolved.is_file() and not path.is_symlink(), "fixture must be an existing ordinary file")
    return sqlite3.connect(resolved.as_uri() + "?mode=rw", uri=True)


def read_goal(db, thread):
    require(thread.startswith("fixture:"), "only an explicit fixture thread is writable")
    row = db.execute("SELECT payload FROM goal_fixture WHERE thread_id=?", (thread,)).fetchone()
    require(row is not None, "exact fixture thread was not found")
    goal = json.loads(row[0])
    require(goal.get("thread_id") == thread, "fixture identity mismatch")
    return goal


def apply_fixture(db, thread, saved_preview, confirmation):
    with db:
        db.execute("BEGIN IMMEDIATE")
        goal = read_goal(db, thread)
        require(saved_preview.get("before") == goal, "Goal changed since preview")
        verified = preview(goal, saved_preview["proposal"])
        require(saved_preview == verified and confirmation == verified["confirmation"],
                "explicit confirmation does not match the exact preview")
        proposal = verified["proposal"]
        if proposal["operation"] == "resume":
            updated = dict(goal, status="active", revision=goal["revision"] + 1)
        else:
            updated = dict(goal, objective=proposal["objective"], tokens_used=0,
                           time_used_seconds=0, revision=goal["revision"] + 1)
        db.execute("UPDATE goal_fixture SET payload=? WHERE thread_id=?", (encoded(updated), thread))
    actual = read_goal(db, thread)
    require(actual == updated, "post-write readback mismatch; do not retry automatically")
    return actual


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--thread", required=True)
    parser.add_argument("--fixture-db", type=Path)
    commands = parser.add_subparsers(dest="operation", required=True)
    commands.add_parser("read")
    propose = commands.add_parser("preview")
    propose.add_argument("proposal", type=Path)
    apply = commands.add_parser("apply")
    apply.add_argument("preview", type=Path)
    apply.add_argument("--confirm", required=True)
    args = parser.parse_args()
    if args.fixture_db is None:
        print(json.dumps(dict(mode="disconnected", thread_id=args.thread, applied=False,
                              reason="No verified connection to the owning Codex App Server.")))
        return 1
    try:
        with closing(open_fixture(args.fixture_db)) as db:
            if args.operation == "read":
                output = dict(goal=read_goal(db, args.thread))
            elif args.operation == "preview":
                output = dict(preview=preview(read_goal(db, args.thread), read_json(args.proposal)))
            else:
                actual = apply_fixture(db, args.thread, read_json(args.preview), args.confirm)
                output = dict(applied=True, readback=actual)
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError) as error:
        parser.exit(2, f"{error}\n")
    print(json.dumps(dict(mode="fixture_only", **output), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
