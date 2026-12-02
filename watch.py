"""One read-only OnTrack invocation for the existing Dot wake."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import socket
import sqlite3
import time

from due_check import check
from ontrack import digest, encoded, fresh, named, read_json, require, valid_receipt_seal

ROOT = Path(__file__).resolve().parent
WATCH_LEDGER = ROOT / "local-observations/watch.sqlite"
QUALIFYING = {"active_no_restart", "complete_no_restart", "recovery_verified",
              "handoff_evidence_verified", "gated_no_restart"}


def qualifying_receipt(receipt):
    if receipt.get("state") == "lane_batch":
        lanes = receipt.get("lanes", [])
        return (receipt.get("qualifies") is True and len(lanes) == 5
                and receipt.get("dot", {}).get("verified") is True
                and all(qualifying_receipt(lane) for lane in lanes))
    return (receipt.get("qualifies") is True and receipt.get("exact_read_verified") is True
            and receipt.get("state") in QUALIFYING)


def validate_current_roster(roster):
    require(isinstance(roster, dict) and len(roster) == 5 and all(named(lane) for lane in roster)
            and all(isinstance(target, dict) and set(target) == {"id", "host"}
                    and named(target["id"]) and target["host"] in ("local", "durable")
                    for target in roster.values())
            and len({encoded(target) for target in roster.values()}) == 5,
            "current roster must contain five distinct supported exact targets")
    return roster


def qualifying_sequence(rows):
    if len(rows) != 3 or len({row[0] for row in rows}) != 1:
        return False
    receipts = [json.loads(row[2]) for row in rows]

    def clock_bound(receipt, slot):
        checked = receipt.get("checked_at")
        builder = receipt.get("builder") or {}
        return (type(checked) is int and slot <= checked < slot + 600
                and builder.get("built_at") == checked and named(builder.get("host"))
                and all(type(lane.get("collected_at")) is int
                        and slot <= lane["collected_at"] <= checked
                        for lane in receipt.get("lanes", [])))

    if (not all(valid_receipt_seal(receipt)
                and (receipt.get("wake") or {}).get("kind") == "dot_scheduled"
                and receipt["wake"].get("schedule") == stored[0]
                and receipt["wake"].get("at") == stored[1]
                and named(receipt["wake"].get("trigger_ref"))
                and valid_receipt_seal(receipt.get("dot", {}))
                and clock_bound(receipt, stored[1])
                for receipt, stored in zip(receipts, rows))
            or len({row["wake"]["trigger_ref"] for row in receipts}) != 3
            or any(rows[i][1] - rows[i + 1][1] != 600 for i in (0, 1))
            or not all(row.get("state") == "lane_batch" and qualifying_receipt(row) for row in receipts)):
        return False
    rosters = [{(lane["lane"], encoded(lane["target"])) for lane in row["lanes"]} for row in receipts]
    return len(rosters[0]) == 5 and rosters[0] == rosters[1] == rosters[2]


def supervised_readback():
    folder = WATCH_LEDGER.parent
    files = [folder / f"mvp-{name}.json" for name in
             ("plan", "after", "dispatch-native", "verdict-native")]
    ledger = folder / "mvp.sqlite"
    if not ledger.is_file() or not all(path.is_file() for path in files):
        return dict(verified=False, reason="historical supervised inputs unavailable")
    plan, observed, dispatch, saved = map(read_json, files)
    receipt = ROOT.parent / "browser-session-pilot" / f'{plan["receipt_marker"]}.json'
    with closing(sqlite3.connect(ledger.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        observed_verdict = check(db, plan, observed, observed["read_at"], dispatch, receipt)
    if observed_verdict != saved or observed_verdict["state"] != "recovery_verified":
        return dict(verified=False, reason="historical proof differs from saved recovery verdict")
    return dict(verified=True, turn=observed_verdict["turn"],
                receipt_sha256=observed_verdict["receipt_sha256"])


def read_ledger_snapshot(path, destination):
    deadline = time.monotonic() + 5

    def check_progress(_status, _remaining, _total):
        require(time.monotonic() < deadline,
                "Watch ledger snapshot timed out; retry preflight when the ledger is available")

    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True,
                                 timeout=0.25)) as source:
        source.backup(destination, pages=256, progress=check_progress, sleep=0.05)


def proof_ok(proof, target, turn, now, wake_at):
    return (isinstance(proof, dict) and proof.get("target") == target
            and proof.get("turn") == turn and fresh(proof.get("at"), now)
            and wake_at <= proof["at"]
            and named(proof.get("ref")) and named(proof.get("content")))


def exact_read(data, now):
    start, observed, target = data["wake"]["at"], data["observation"], data["target"]
    return (fresh(start, now) and now - start < 600
            and fresh(observed.get("read_at"), now) and observed["read_at"] >= start
            and all(named(target.get(k)) and observed.get(k) == target[k] for k in ("id", "host"))
            and named(observed.get("turn")) and named(observed.get("source_ref")))


def checklist_decision(db, data, now):
    card = data.get("checklist")
    if card is None:
        return evaluate(db, data, now)
    require(all(named(card.get(field)) for field in ("run_id", "action_id", "prior_steps_ref")),
            "numbered recovery requires exact action and steps 1–2 readback")
    serial = card.get("serial_handoff", False)
    require(type(serial) is bool, "serial_handoff must be a boolean")
    identity = encoded(data["target"])
    db.execute("INSERT OR IGNORE INTO watch_steps VALUES (?, ?, ?, 3)",
               (identity, card["run_id"], card["action_id"]))
    action, step = db.execute("SELECT action, step FROM watch_steps WHERE target=? AND id=?",
                              (identity, card["run_id"])).fetchone()
    db.execute("INSERT OR IGNORE INTO watch_step_modes VALUES (?, ?, ?)",
               (identity, card["run_id"], serial))
    pinned_mode = db.execute("SELECT serial FROM watch_step_modes WHERE target=? AND id=?",
                             (identity, card["run_id"])).fetchone()

    def stay(reason):
        return dict(state="held", reason=reason, checklist_step=step, same_action=action,
                    cursor_handoff=False)

    if card.get("step") != step or card["action_id"] != action:
        return stay("finish or reconcile the exact current numbered action first")
    if pinned_mode != (serial,):
        return stay("numbered lane cannot change its serial handoff requirement")
    if not exact_read(data, now):
        return stay("fresh exact-thread read required for this numbered action")
    observed, proofs = data["observation"], data.get("proofs", {})
    turn, start = observed["turn"], data["wake"]["at"]

    if step == 3:
        work = proofs.get("work", {})
        if data.get("dispatch") is None and data.get("decision") == "active_no_restart":
            if (not proof_ok(work, data["target"], turn, now, start)
                    or work.get("status") != "completed" or work.get("action_id") != action
                    or work.get("effect") != "verified"):
                return stay("step 3 requires fresh successful work from the exact action and turn")
        if isinstance(data.get("plan"), dict) and data["plan"].get("action", {}).get("id") != action:
            return stay("restart plan names a different action")
        result = evaluate(db, data, now)
        if result["state"] in QUALIFYING - {"gated_no_restart"}:
            db.execute("UPDATE watch_steps SET step=4 WHERE target=? AND id=?",
                       (identity, card["run_id"]))
            return dict(result, checklist_step=4, same_action=action, cursor_handoff=False)
        return dict(result, checklist_step=3, same_action=action, cursor_handoff=False)

    if not serial:
        if data.get("plan") is not None or data.get("dispatch") is not None:
            return stay("step 4 records evidence only; no new restart proposal")
        return dict(evaluate(db, data, now), checklist_step=4, same_action=action,
                    cursor_handoff=False)

    # The serial handoff has a separate end-state and exclusive-release check.
    task, cursor = proofs.get("task"), proofs.get("cursor_release")
    if (observed.get("uncertain_write") is not False
            or not proof_ok(task, data["target"], turn, now, start) or task.get("state") != "verified"
            or not proof_ok(cursor, data["target"], turn, now, start)
            or cursor.get("state") != "exclusive_released"
            or cursor["ref"] in (task["ref"], observed["source_ref"])
            or cursor["content"] == task["content"]):
        return stay("step 4 needs verified end state and separate exclusive cursor release")
    verified = evaluate(db, data, now)
    if verified["state"] != "complete_no_restart":
        return stay(verified["reason"])
    return dict(verified, state="handoff_evidence_verified", cursor_release_ref=cursor["ref"],
                checklist_step=4, same_action=action, cursor_handoff=False)


def evaluate(db, data, now):
    wake = data["wake"]
    start = wake["at"]
    observed = data["observation"]
    plan = data.get("plan")
    target = data["target"]

    def hold(reason):
        return dict(state="held", reason=reason)

    if not fresh(start, now) or now - start >= 600:
        return hold("wake is stale or future-dated")
    if not exact_read(data, now):
        return hold("fresh exact-thread connector read required")
    proofs = data.get("proofs", {})
    turn = observed["turn"]
    goal = proofs.get("goal")
    if (not proof_ok(goal, target, turn, now, start)
            or goal["ref"] == observed["source_ref"]
            or not all(named(goal.get(k)) for k in ("reviewed_goal", "stop_criterion", "goal_ref"))
            or goal.get("status") not in ("current_native", "current_written")):
        return hold("fresh matching Goal or reviewed written goal evidence required")

    claim = db.execute(
        "SELECT wake_at, request_key, prior_turn FROM watch_claims "
        "WHERE target=? AND request_key NOT IN (SELECT request_key FROM watch_resolved)",
        (encoded(target),)
    ).fetchone()
    dispatch = data.get("dispatch")
    if claim and not dispatch:
        if start > claim[0]:
            return dict(state="failed_checkpoint", reason="next checkpoint lacks dispatch and successor proof",
                        idempotency_key=claim[1])
        return hold("exact prior turn already has a reserved recovery request")

    task = proofs.get("task")
    if (not proof_ok(task, target, turn, now, start)
            or task.get("ref") in (observed["source_ref"], goal["ref"])
            or task.get("content") == goal["content"]
            or task.get("state") not in ("incomplete", "verified")):
        return hold("fresh independently sourced task evidence required")
    observed = dict(observed, end_state=task["state"], end_state_ref=task["ref"])
    batch = data.get("batch")
    if batch is not None:
        if (not isinstance(batch, dict) or not named(batch.get("id")) or not named(batch.get("ref"))
                or type(batch.get("cutoff_at")) is not int or batch["cutoff_at"] < 0):
            return hold("absolute batch cutoff evidence is invalid")
        db.execute("INSERT OR IGNORE INTO watch_batches VALUES (?, ?)",
                   (batch["id"], batch["cutoff_at"]))
        bound = db.execute("SELECT cutoff_at FROM watch_batches WHERE id=?", (batch["id"],)).fetchone()
        if bound != (batch["cutoff_at"],):
            return hold("batch cutoff differs from its original bound deadline")
    if not dispatch and data.get("decision") == "active_no_restart":
        work = proofs.get("work")
        used_refs = {observed["source_ref"], goal["ref"], task["ref"]}
        if (observed.get("chat_status") != "active" or observed.get("turn_status") != "inProgress"
                or task["state"] != "incomplete" or observed.get("uncertain_write") is not False
                or not proof_ok(work, target, turn, now, start) or work.get("ref") in used_refs
                or work["content"] in (goal["content"], task["content"])
                or work.get("status") not in ("completed", "inProgress")):
            return hold("fresh active turn and distinct same-thread work proof required")
        fingerprint = digest(encoded([target, turn, work["content"].strip().casefold()]).encode())
        try:
            db.execute("INSERT INTO watch_work VALUES (?, ?)", (fingerprint, work["ref"]))
        except sqlite3.IntegrityError:
            return hold("same work evidence already used at another wake")
        return dict(state="active_no_restart", reason="same-thread work verified in active turn",
                    turn=turn, goal_ref=goal["ref"], task_ref=task["ref"], work_ref=work["ref"],
                    batch_cutoff_at=batch["cutoff_at"] if batch else None)
    if task["state"] == "verified" and not dispatch:
        return dict(state="complete_no_restart", reason="written end state verified",
                    turn=turn, goal_ref=goal["ref"], task_ref=task["ref"])
    if not dispatch and data.get("decision") == "gated_no_restart":
        blocker, alternate = proofs.get("blocker"), proofs.get("alternate")
        action = data.get("checklist", {}).get("action_id")
        if (plan is not None or not named(action) or observed.get("uncertain_write") is not False
                or observed.get("chat_status") != "idle" or observed.get("turn_status") not in
                ("completed", "failed", "interrupted", "cancelled")
                or not proof_ok(blocker, target, turn, now, start)
                or not proof_ok(alternate, target, turn, now, start)
                or blocker.get("action_id") != action or not named(blocker.get("id"))
                or not named(alternate.get("action_id")) or alternate["action_id"] == action
                or alternate.get("disposition") not in ("unavailable", "denied", "out_of_scope")
                or len({observed["source_ref"], goal["ref"], task["ref"], blocker["ref"], alternate["ref"]}) != 5
                or len({p["content"].strip().casefold() for p in (goal, task, blocker, alternate)}) != 4):
            return hold("fresh exact prerequisite and distinct unavailable action evidence required")
        fingerprint = digest(encoded([target, blocker["content"].strip().casefold()]).encode())
        try:
            db.execute("INSERT INTO watch_blockers VALUES (?, ?, ?)",
                       (fingerprint, blocker["ref"], wake["id"]))
        except sqlite3.IntegrityError:
            return hold("copied blocker evidence already used at another wake")
        return dict(state="gated_no_restart", reason="current prerequisite and separate action verified",
                    turn=turn, goal_ref=goal["ref"], task_ref=task["ref"],
                    blocker_ref=blocker["ref"], alternate_ref=alternate["ref"],
                    blocked_action=action, alternate_action=alternate["action_id"])
    if (not isinstance(plan, dict) or plan.get("target") != target
            or any(goal.get(proof_field) != plan.get(plan_field) for proof_field, plan_field in
                   (("reviewed_goal", "goal"), ("stop_criterion", "stop_criterion"),
                    ("goal_ref", "goal_ref")))):
        return hold("reviewed exact-lane plan and scope are missing or mismatched")
    if batch is None:
        return hold("absolute batch cutoff required for recovery")
    approval = plan.get("approval", {})
    if (approval.get("batch_id") != batch["id"] or approval.get("batch_cutoff_at") != batch["cutoff_at"]
            or type(approval.get("until")) is not int or approval["until"] > batch["cutoff_at"]):
        return hold("approval exceeds or does not bind to absolute batch cutoff")
    if not dispatch and now >= batch["cutoff_at"]:
        return hold("absolute batch cutoff reached")
    if "live_gate" in observed or "live_gate" in plan:
        blocker = proofs.get("blocker")
        if (not proof_ok(blocker, target, turn, now, start)
                or blocker.get("id") != plan.get("live_gate")
                or blocker["ref"] in (observed["source_ref"], goal["ref"], task["ref"])
                or blocker["content"] in (goal["content"], task["content"])):
            return hold("missing, stale or copied live blocker evidence")
        fingerprint = digest(encoded([target, blocker["content"].strip().casefold()]).encode())
        try:
            db.execute("INSERT INTO watch_blockers VALUES (?, ?, ?)",
                       (fingerprint, blocker["ref"], wake["id"]))
        except sqlite3.IntegrityError:
            return hold("copied blocker evidence already used at another wake")
        observed["live_gate"] = dict(id=blocker["id"], ref=blocker["ref"])
    if dispatch:
        if not claim or dispatch.get("key") != claim[1] or plan["prior_turn"] != claim[2]:
            return hold("dispatch does not match a reserved watch recovery")
        if db.execute("SELECT batch_id, cutoff_at FROM watch_claim_batches WHERE request_key=?",
                      (claim[1],)).fetchone() != (batch["id"], batch["cutoff_at"]):
            return hold("dispatch cannot replace the reserved batch deadline")
        command = proofs.get("command")
        if (not proof_ok(command, target, turn, now, start)
                or command.get("status") != "completed"
                or command.get("marker") != plan["receipt_marker"]
                or command.get("command") != plan["action"]["command"]):
            return dict(state="failed_checkpoint", reason="missing fresh same-thread command readback",
                        idempotency_key=claim[1])
        observed["receipt_marker"] = command["marker"]
    receipt = Path(data["receipt"]) if data.get("receipt") else None
    result = check(db, plan, observed, now, dispatch, receipt)
    if result["state"] == "recovery_due":
        db.execute("INSERT INTO watch_claims VALUES (?, ?, ?, ?)",
                   (encoded(target), plan["prior_turn"], start, result["idempotency_key"]))
        db.execute("INSERT INTO watch_claim_batches VALUES (?, ?, ?)",
                   (result["idempotency_key"], batch["id"], batch["cutoff_at"]))
    elif result["state"] == "recovery_verified":
        db.execute("INSERT INTO watch_resolved VALUES (?)", (result["idempotency_key"],))
    return result


def decision_receipt(db, data, now):
    verdict = checklist_decision(db, data, now)
    return dict(collected_at=data["observation"].get("read_at"),
                exact_read_verified=exact_read(data, now),
                qualifies=data["wake"]["kind"] == "dot_scheduled" and verdict["state"] in QUALIFYING,
                **verdict)


def recovery_readback(db, row, verdict, now):
    """Describe recovery evidence separately from eligibility and task activity."""
    if verdict["state"] == "recovery_verified":
        return dict(stage="restart_progress_verified", missing_proof=None,
                    next_action="Retain the exact successor and output receipt; recheck the goal next wake.")
    dispatch = row.get("dispatch")
    attempted = False
    if (isinstance(dispatch, dict) and dispatch.get("target") == row["target"]
            and dispatch.get("visible") is True and named(dispatch.get("key"))
            and named(dispatch.get("ref")) and type(dispatch.get("at")) is int):
        claim = db.execute("""
            SELECT c.prior_turn, r.emitted_at, b.cutoff_at FROM watch_claims AS c
            JOIN requests AS r ON r.id=c.request_key
            JOIN watch_claim_batches AS b ON b.request_key=c.request_key
            WHERE c.target=? AND c.request_key=?
        """, (encoded(row["target"]), dispatch["key"])).fetchone()
        attempted = bool(claim and dispatch.get("prior_turn") == claim[0]
                         and claim[1] <= dispatch["at"] <= now and dispatch["at"] < claim[2])
    if attempted:
        return dict(stage="restart_attempted_unproven", missing_proof=verdict["reason"],
                    next_action="Reconcile the exact successor command and independent output before any retry.")
    next_action = (
        "Keep the prerequisite open and read back new evidence before reconsidering it."
        if verdict["state"] == "gated_no_restart" else
        "Dot reviews the exact proposal; retain visible send evidence and confirm successor work."
        if verdict["state"] == "recovery_due" else
        "Recheck the same exact action at the next wake before any new recovery proposal."
    )
    return dict(stage="status_observed_no_restart",
                missing_proof=(verdict["reason"] if verdict["state"] in
                               ("held", "gated_no_restart", "failed_checkpoint") else None),
                next_action=next_action)


def build_packet(data, now, host, *, version=2):
    """Project exact connector and separate Goal reads into the existing packet."""
    wake, lanes = data["wake"], data["lanes"]
    require(type(version) is int and version in (1, 2), "unsupported packet builder version")
    require(isinstance(lanes, list) and len(lanes) == 5, "builder requires five lane reads")
    require(data.get("collector_host") == host, "bundle must be built on the selected collector Mac")
    start = wake["at"]
    require(fresh(start, now) and now - start < 600, "builder wake is stale or future-dated")
    require(all(isinstance(row, dict) and isinstance(row.get("target"), dict)
                and set(row["target"]) == {"id", "host"} for row in lanes),
            "builder requires exact lane targets")

    def record(value):
        return value if isinstance(value, dict) else {}

    rows = []
    for row in lanes:
        lane = dict(row)
        rows.append(lane)
        lane.pop("builder_hold", None)
        previous = record(row.get("observation"))
        lane["observation"] = {key: previous[key] for key in ("uncertain_write", "cursor")
                               if key in previous}
        target = row["target"]
        read = record(row.get("connector_read"))
        thread = record(read.get("thread"))
        cloud = target["host"] == "durable"
        source = "codex_cloud.read_thread" if cloud else "desktop_codex.read_thread"
        # The cloud connector reports thread identity and latest turn directly.
        if cloud:
            turn = record(read.get("latestTurn"))
            exact_identity = (read.get("threadId") == target["id"]
                              and ("expected_turn" not in read
                                   or read["expected_turn"] == turn.get("id")))
        else:
            turn = record(read.get("latest_turn"))
            thread_status = record(thread.get("status"))
            exact_identity = (thread.get("id") == target["id"] and thread.get("hostId") == target["host"]
                              and named(thread_status.get("type")))
        at = read.get("at")
        generic_hold = "missing, stale or mismatched supported connector read"
        if (read.get("source") != source or read.get("collector_host") != host
                or not named(read.get("ref")) or type(at) is not int
                or not exact_identity or not named(turn.get("id")) or not named(turn.get("status"))):
            lane["builder_hold"] = generic_hold
            continue
        if at < start:
            lane["builder_hold"] = (generic_hold if version == 1 else
                                    "connector read predates the scheduled slot; collect again at or after the slot")
            continue
        if at > now:
            lane["builder_hold"] = (generic_hold if version == 1 else
                                    "connector read is after the runner check time; finish collection before invoking Watch")
            continue
        if not fresh(at, now):
            lane["builder_hold"] = (generic_hold if version == 1 else
                                    "connector read is stale; collect a fresh exact read")
            continue
        lane["observation"].update(
            id=target["id"], host=target["host"], turn=turn["id"], turn_status=turn["status"],
            source_ref=read["ref"], read_at=at,
            connector_source=source, goal_status="unknown")
        if not cloud:
            lane["observation"]["chat_status"] = thread_status["type"]
        goal = record(row.get("goal_status_read"))
        producer, observer = record(goal.get("producer")), record(goal.get("observer"))
        native_observer = record(observer.get("native_goal"))
        goal_at, status = goal.get("at"), goal.get("status")
        proof = record(record(row.get("proofs")).get("goal"))
        if cloud and not goal:
            lane["builder_hold"] = "cloud turn verified; native Goal unavailable from this connector"
        elif (goal.get("source") != "codex_native_goal" or goal.get("collector_host") != host
                or type(goal.get("version")) is not int or goal["version"] != 1
                or not named(goal.get("ref")) or goal["ref"] == read["ref"]
                or not fresh(goal_at, now) or goal_at < start or goal.get("target") != target
                or goal.get("turn") != turn["id"] or not named(status)
                or not named(goal.get("objective")) or goal["objective"] != proof.get("reviewed_goal")
                or producer != dict(role="worker", tool="get_goal", thread_id=target["id"],
                                    turn_id=turn["id"])
                or {key: observer.get(key) for key in ("role", "connector_ref", "turn_id", "at")}
                != dict(role="dot", connector_ref=read["ref"], turn_id=turn["id"], at=at)):
            lane["builder_hold"] = "missing, stale or mismatched exact native Goal read"
        elif (not named(native_observer.get("ref"))
              or native_observer["ref"] in (goal["ref"], read["ref"])
              or not fresh(native_observer.get("at"), now) or native_observer["at"] < start
              or not named(native_observer.get("status"))
              or native_observer["status"].casefold() != status.casefold()):
            lane["builder_hold"] = "independent native Goal observation is missing, stale or mismatched"
        elif ("source" in native_observer
              and (cloud or native_observer["source"] != "codex_app_server.thread/goal/get"
                   or native_observer.get("target") != target
                   or native_observer.get("turn") != turn["id"]
                   or native_observer.get("collector_host") != host
                   or type(native_observer.get("confirmed_at")) is not int
                   or not native_observer["at"] <= native_observer["confirmed_at"] <= now
                   or native_observer.get("objective_sha256") != digest(goal["objective"].encode()))):
            lane["builder_hold"] = "independent App Server Goal read did not bind exact turn, host, time and objective"
        elif status.casefold() not in ("pursuing", "active"):
            lane["builder_hold"] = f"native Goal is {status}; lane is not Pursuing"
        else:
            lane["observation"].update(goal_status="Pursuing", goal_status_ref=goal["ref"])
    return dict(data, lanes=rows, builder=dict(version=version, host=host, built_at=now))


def dot_receipt(data, lanes, now):
    """Verify supervisor evidence independently of the five worker decisions."""
    wake, dot = data["wake"], data.get("dot", {})
    fields = ("scope", "caffeine", "trigger", "actions", "ownership", "prerequisite", "report")

    def held(reason):
        return dict(lane="dot", state="held", verified=False, reason=reason)

    if not isinstance(dot, dict):
        return held("Dot audit evidence is missing or invalid")
    for field in fields:
        record = dot.get(field)
        if (not isinstance(record, dict) or not named(record.get("ref"))
                or not fresh(record.get("at"), now) or not wake["at"] <= record["at"]):
            return held(f"Dot {field} evidence is missing or stale")
    refs = {field: dot[field]["ref"] for field in fields}
    if len(set(refs.values())) != len(fields):
        return held("Dot evidence references are copied")
    worker_refs = {proof["ref"] for row in data["lanes"]
                   if isinstance(row.get("proofs"), dict) for proof in row["proofs"].values()
                   if isinstance(proof, dict) and named(proof.get("ref"))}
    if worker_refs.intersection(refs.values()):
        return held("Dot audit aliases worker evidence")
    trigger = dot["trigger"]
    if (trigger["ref"] != wake.get("trigger_ref") or trigger.get("slot") != wake["at"]
            or trigger.get("schedule") != wake.get("schedule")):
        return held("Dot trigger does not match the exact wake")
    scope = dot["scope"]
    roster = {row["lane"]: row["target"] for row in lanes}
    if scope.get("state") != "checked" or scope.get("roster") != roster:
        return held("Dot checked scope does not match the five lanes")
    caffeine = dot["caffeine"]
    if (type(caffeine.get("pid")) is not int or caffeine["pid"] <= 0
            or caffeine.get("renewed") is not True
            or caffeine.get("idle_display") is not True or caffeine.get("idle_system") is not True):
        return held("Dot Caffeine renewal and both assertions must be verified")
    ownership = dot["ownership"]
    if (ownership.get("state") not in ("verified_free", "verified_held")
            or (ownership["state"] == "verified_held" and not named(ownership.get("holder")))):
        return held("Dot current cursor ownership is unverified")
    actions = dot["actions"].get("records")
    if not isinstance(actions, dict) or set(actions) != set(roster):
        return held("Dot must independently account for all five lane actions")
    originals = {row["lane"]: row for row in data["lanes"]}
    action_refs = set()
    for row in lanes:
        name = row["lane"]
        action = actions[name]
        observation = originals[name].get("observation")
        expected = ("recovered" if row["state"] == "recovery_verified" else
                    "restart_required" if row["state"] == "recovery_due" else "no_restart")
        if (not isinstance(observation, dict) or not isinstance(action, dict)
                or action.get("target") != roster[name]
                or not named(action.get("turn")) or action["turn"] != observation.get("turn")
                or action.get("disposition") != expected or not named(action.get("ref"))
                or action["ref"] in action_refs | worker_refs | set(refs.values())
                or not named(action.get("result"))):
            return held(f"Dot action evidence does not match exact lane {name}")
        action_refs.add(action["ref"])
        if expected == "restart_required":
            return held(f"Dot restart for {name} still needs independent recovery evidence")
        if expected == "recovered" and (action.get("key") != row.get("idempotency_key")
                                        or action.get("output_sha256") != row.get("receipt_sha256")):
            return held(f"Dot restart readback does not match recovered output for {name}")
    gates = sorted(row["lane"] for row in lanes if row["state"] == "gated_no_restart")
    prerequisite = dot["prerequisite"]
    if prerequisite.get("gated_lanes") != gates or not named(prerequisite.get("finding")):
        return held("Dot prerequisite check does not account for current gates")
    if dot["report"].get("disposition") not in ("delivered", "logged_for_quiet_hours"):
        return held("Dot report delivery or quiet-hours log receipt is missing")
    result = dict(lane="dot", state="verified", verified=True, refs=refs,
                  caffeine_pid=caffeine["pid"], cursor_state=ownership["state"],
                  action_refs={name: item["ref"] for name, item in actions.items()},
                  report_disposition=dot["report"]["disposition"],
                  input_sha256=digest(encoded(dot).encode()))
    return dict(result, receipt_sha256=digest(encoded(result).encode()))


def wake_decisions(db, data, now):
    if "lanes" not in data:
        verdict = decision_receipt(db, data, now)
        return dict(verdict, recovery=recovery_readback(db, data, verdict, now))
    lanes = data["lanes"]
    require(isinstance(lanes, list) and len(lanes) == 5, "one batch requires five numbered lanes")
    require(all(isinstance(row, dict) and named(row.get("lane")) and "wake" not in row
                and isinstance(row.get("target"), dict) and set(row["target"]) == {"id", "host"}
                and all(named(value) for value in row["target"].values()) for row in lanes),
            "each lane needs a name and exact target under the common wake")
    require(len({row["lane"] for row in lanes}) == len({encoded(row["target"]) for row in lanes}) == 5,
            "duplicate lane or exact target")
    results = []
    proposal_reserved = False
    for row in lanes:
        db.execute("SAVEPOINT lane")
        try:
            require(isinstance(row.get("checklist"), dict), "missing numbered checklist")
            if "builder" not in data and row.get("connector_read") and not row.get("observation"):
                verdict = dict(state="held", reason="raw connector export requires --from-reads",
                               qualifies=False, exact_read_verified=False, cursor_handoff=False,
                               checklist_step=row["checklist"].get("step"),
                               same_action=row["checklist"].get("action_id"))
            elif row.get("builder_hold"):
                verdict = dict(state="held", reason=row["builder_hold"], qualifies=False,
                               exact_read_verified=exact_read(dict(row, wake=data["wake"]), now),
                               cursor_handoff=False, checklist_step=row["checklist"].get("step"),
                               same_action=row["checklist"].get("action_id"))
            else:
                verdict = decision_receipt(db, dict(row, wake=data["wake"]), now)
            if verdict["state"] == "recovery_due" and proposal_reserved:
                db.execute("ROLLBACK TO lane")
                verdict.pop("recovery_request")
                verdict.update(state="held", reason="another lane already reserved this wake's proposal")
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            db.execute("ROLLBACK TO lane")
            verdict = dict(state="held", reason=f"incomplete lane evidence: {error}",
                           exact_read_verified=False, qualifies=False, cursor_handoff=False)
        db.execute("RELEASE lane")
        proposal_reserved |= verdict["state"] == "recovery_due"
        if "builder" in data:
            observation = row["observation"]
            verdict.setdefault("turn", observation.get("turn"))
            verdict.setdefault("collected_at", observation.get("read_at"))
            verdict.update(goal_status=observation.get("goal_status"),
                           goal_status_ref=observation.get("goal_status_ref"),
                           connector_source=observation.get("connector_source"),
                           connector_ref=observation.get("source_ref"))
        results.append(dict(lane=row["lane"], target=row["target"],
                            recovery=recovery_readback(db, row, verdict, now), **verdict))
    dot = dot_receipt(data, results, now)
    output = dict(state="lane_batch", lanes=results, dot=dot,
                  qualifies="builder" in data and dot["verified"]
                  and all(qualifying_receipt(r) for r in results))
    if "builder" in data:
        output["builder"] = data["builder"]
    return output


def action_proof_preview(packet):
    """Inspect source-bound work without creating a Watch decision."""
    checks = []
    for row in packet["lanes"]:
        observed = row["observation"]
        read = row.get("connector_read") or {}
        action = (row.get("checklist") or {}).get("action_id")
        claim = row.get("action_read") or {}
        effect = row.get("effect_read") or {}
        latest = read.get("latestTurn" if row["target"]["host"] == "durable" else "latest_turn") or {}
        items = latest.get("items")
        items = items if isinstance(items, list) else []
        now, start = packet["builder"]["built_at"], packet["wake"]["at"]
        matching = [item for item in items if isinstance(item, dict)
                    and named(claim.get("item_id")) and item.get("id") == claim["item_id"]]
        item = matching[0] if len(matching) == 1 else {}
        if not exact_read(dict(row, wake=packet["wake"]), now):
            reason = "Fresh exact connector evidence is missing."
        elif (not named(action) or claim.get("action_id") != action
              or claim.get("connector_ref") != observed.get("source_ref")
              or not named(claim.get("expected_command"))
              or item.get("command") != claim["expected_command"]
              or item.get("type") != "commandExecution" or item.get("status") != "completed"
              or type(item.get("exitCode")) is not int or item["exitCode"] != 0):
            reason = "Need a completed, successful same-turn connector command item for the exact action."
        elif (not proof_ok(effect, row["target"], observed["turn"], now, start)
              or effect.get("action_id") != action or effect.get("state") != "verified"
              or effect.get("ref") == observed.get("source_ref")):
            reason = "Need independent fresh evidence of the exact action effect."
        else:
            reason = "Connector command and independent effect available for Dot review."
        checks.append(dict(lane=row["lane"], target=row["target"], turn=observed.get("turn"),
                           same_action=action, reason=reason,
                           native_goal=observed.get("goal_status", "unknown"),
                           native_goal_hold=row.get("builder_hold"),
                           connector_item=item.get("id"), effect_ref=effect.get("ref")))
    return dict(mode="action_proof_preview", qualifies=False, dispatch_authorized=False, lanes=checks)


def supervised_view(receipt, source=None, include_action_proof=False, current_roster=None):
    seal = receipt.get("receipt_sha256")
    require(valid_receipt_seal(receipt), "saved receipt seal does not match")
    lanes = receipt.get("lanes")
    require(receipt.get("state") == "lane_batch" and isinstance(lanes, list) and len(lanes) == 5,
            "supervised view requires a five-lane wake receipt")
    observed = {}
    input_rows = {}
    if source is not None:
        builder = receipt.get("builder")
        require(source.get("wake") == receipt["wake"], "source packet does not match the sealed wake")
        historical = source
        if builder:
            require(builder.get("built_at") == receipt["checked_at"],
                    "builder timestamp does not match the sealed wake")
            historical = build_packet(source, receipt["checked_at"], builder["host"],
                                      version=builder["version"])
        require(digest(encoded(historical).encode()) == receipt["input_sha256"],
                "source packet does not match the sealed input")
        observed = {row["lane"]: row.get("observation", {}) for row in historical["lanes"]}
        input_rows = {row["lane"]: row for row in historical["lanes"]}
    rows = []
    for lane in lanes:
        exact = observed.get(lane["lane"], {})
        original = input_rows.get(lane["lane"], {})
        captured = (bool(exact) and exact_read(dict(original, wake=receipt["wake"]),
                                               receipt["checked_at"]))
        if not receipt.get("builder") and original.get("connector_read") and not exact:
            next_check = "Use --from-reads to project the raw connector export at a new wake."
        elif captured and not isinstance(original.get("checklist"), dict):
            next_check = "Verify Dot steps 1–2 and record the exact current numbered action before evaluating this lane."
        elif not lane.get("exact_read_verified") and not captured:
            next_check = "Get a fresh supported read of the exact target and turn."
        elif lane.get("goal_status") == "unknown":
            if lane.get("connector_source") == "codex_cloud.read_thread":
                next_check = "Review the written goal and task output manually; native Goal remains unknown."
            else:
                next_check = "Obtain the worker's exact native Goal read and bind it to a fresh same-thread turn."
        elif lane["state"] in ("recovery_due", "failed_checkpoint"):
            next_check = "Reconcile the exact dispatched action and require a new turn and independently verified output."
        elif lane["state"] == "held":
            next_check = "Reconcile the stated missing evidence for the same action before advancing."
        else:
            next_check = "Retain the verified observation and recheck on the next Dot wake."
        row = dict(lane=lane["lane"], target=lane["target"], turn=lane.get("turn") or exact.get("turn"),
                         turn_status=exact.get("turn_status"),
                         collected_at=lane.get("collected_at") or exact.get("read_at"),
                         connector_ref=lane.get("connector_ref"), goal_status=lane.get("goal_status"),
                         state=lane["state"], reason=lane["reason"],
                         checklist_step=lane.get("checklist_step"), same_action=lane.get("same_action"),
                         connector_read_verified_at_capture=captured,
                         next_check=next_check)
        if "recovery" in lane:
            row["recovery"] = lane["recovery"]
        if lane["target"]["host"] == "local" and named(row["turn"]):
            row["native_goal_evidence_template"] = dict(
                version=1, source="codex_native_goal", collector_host=None, at=None,
                ref=None, target=row["target"], turn=row["turn"], status=None, objective=None,
                producer=dict(role="worker", tool="get_goal", thread_id=row["target"]["id"],
                              turn_id=row["turn"]),
                observer=dict(role="dot", turn_id=row["turn"], connector_ref=None, at=None,
                              native_goal=dict(ref=None, at=None, status=None)))
        rows.append(row)
    output = dict(mode="supervised_read_only", wake=receipt["wake"], receipt_sha256=seal,
                qualifies=receipt["qualifies"], dispatch_authorized=False, lanes=rows,
                dot=receipt.get("dot"),
                intake_diagnostic=dict(
                    path="supported_connector_projection" if receipt.get("builder") else "direct_packet",
                    exact_turn_reads=sum(lane.get("exact_read_verified") is True for lane in lanes),
                    native_goal_prerequisite="separate fresh exact native Goal read per lane"),
                next_wake_template=dict(
                    wake=dict(kind="dot_scheduled", id=None, at=None, schedule=None, trigger_ref=None),
                    collector_host=None,
                    lanes=[dict(lane=row["lane"], target=row["target"],
                                checklist=dict(run_id=None, step=row["checklist_step"] or 3,
                                               action_id=None, prior_steps_ref=None),
                                connector_read=None, goal_status_read=None,
                                proofs=dict(goal=None, task=None, work=None))
                           for row in rows],
                    dot={key: None for key in ("scope", "caffeine", "trigger", "actions",
                                               "ownership", "prerequisite", "report")}))
    if include_action_proof:
        require(source is not None and receipt.get("builder"),
                "action proof review requires the original supported-read packet")
        output["action_proof_preview"] = action_proof_preview(historical)
    template = output["next_wake_template"]
    output["template_roster_source"] = "historical_receipt"
    if current_roster is not None:
        validate_current_roster(current_roster)
        require(set(current_roster) == {row["lane"] for row in rows},
                "current roster must name the same five lanes")
        output["template_roster_source"] = "operator_supplied"
        for row in template["lanes"]:
            target = current_roster[row["lane"]]
            if target != row["target"]:
                row["target"] = target
                row["checklist"].update(step=3, action_id=None)
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path, nargs="?")
    parser.add_argument("--ledger", type=Path, default=WATCH_LEDGER)
    parser.add_argument("--replay-at", type=int, help="test only; accepts replay input and marks its receipt")
    parser.add_argument("--audit", action="store_true", help="read the latest scheduled receipt sequence")
    parser.add_argument("--expected-slot", type=int, help="audit the three due slots ending at this UTC epoch")
    parser.add_argument("--expected-schedule", help="exact schedule for --expected-slot")
    intake = parser.add_mutually_exclusive_group()
    intake.add_argument("--build", action="store_true", help="build the existing packet from supported read exports")
    intake.add_argument("--from-reads", action="store_true", help="build and evaluate one checkpoint")
    intake.add_argument("--preflight", action="store_true",
                        help="review one supported-read packet without recording a wake or reserving recovery")
    intake.add_argument("--supervised", action="store_true", help="display a sealed wake receipt without writing")
    intake.add_argument("--action-proof", action="store_true", help="preview source-backed action evidence only")
    intake.add_argument("--export-wake", metavar="WAKE_ID", help="read one original sealed receipt by exact wake ID")
    intake.add_argument("--policy", action="store_true", help="prepare one policy-bound envelope; no live transport")
    intake.add_argument("--policy-render", action="store_true", help="render a plain-language checklist from JSON")
    intake.add_argument("--goal-preflight", metavar="THREAD_ID", help="read-only native Goal route check")
    parser.add_argument("--goal-host", default="local", help="exact host for --goal-preflight")
    parser.add_argument("--expected-turn", help="bind an independent Goal read to this exact latest turn")
    parser.add_argument("--policy-file", type=Path, help="reviewed versioned JSON policy")
    parser.add_argument("--stub-transport", type=Path, help="disposable fixture-only transport ledger")
    parser.add_argument("--stub-outcome", choices=("admitted", "uncertain"))
    parser.add_argument("--observations", type=Path, help="original packet to verify and display turn statuses")
    parser.add_argument("--current-roster", type=Path, help="exact target map for the template or audit")
    args = parser.parse_args()
    try:
        require(args.current_roster is None or args.supervised or args.audit,
                "--current-roster requires --supervised or --audit")
        window = args.expected_slot is not None
        require(window == (args.expected_schedule is not None)
                and (not window or (args.audit and named(args.expected_schedule)
                     and 1200 <= args.expected_slot and args.expected_slot + 600 <= int(time.time()))),
                "audit window requires a schedule and a finished expected slot")
        require(args.policy or (args.stub_transport is None and args.stub_outcome is None),
                "stub arguments require --policy")
        require(args.policy or args.policy_render or args.policy_file is None,
                "--policy-file requires --policy or --policy-render")
        require(args.goal_preflight or args.goal_host == "local", "--goal-host requires --goal-preflight")
        require(args.goal_preflight or args.expected_turn is None, "--expected-turn requires --goal-preflight")
        if args.export_wake is not None:
            require(named(args.export_wake) and args.bundle is None and not args.audit
                    and args.replay_at is None and args.observations is None,
                    "wake export takes an exact wake ID and only reads the ledger")
            require(args.ledger.is_file(), "Watch ledger does not exist")
            with closing(sqlite3.connect(args.ledger.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                row = db.execute("SELECT kind, schedule, at, receipt FROM watch_wakes WHERE id=?",
                                 (args.export_wake,)).fetchone()
            require(row is not None, "no receipt for that exact wake ID")
            kind, schedule, at, saved = row
            receipt = json.loads(saved)
            require(valid_receipt_seal(receipt), "saved receipt seal does not match")
            wake = receipt["wake"]
            require((wake.get("id"), wake.get("kind"), wake.get("schedule"), wake.get("at"))
                    == (args.export_wake, kind, schedule, at),
                    "saved receipt does not match ledger wake identity")
            print(saved)
            return
        if args.goal_preflight:
            require(args.bundle is None and not args.audit and args.replay_at is None
                    and args.observations is None, "Goal preflight takes an exact thread, host and optional turn")
            from goal_route_preflight import preflight
            print(json.dumps(preflight(args.goal_preflight, args.goal_host, args.expected_turn), indent=2))
            return
        if args.policy_render:
            require(not args.audit and args.replay_at is None
                    and args.observations is None, "policy render reads JSON only")
            from policy_contract import POLICY, render
            packet = read_json(args.bundle) if args.bundle else None
            print(render(args.policy_file or POLICY, packet))
            return
        if args.policy:
            require(args.bundle is not None and not args.audit and args.replay_at is None
                    and args.observations is None, "policy mode needs one self-contained evidence packet")
            from policy_contract import POLICY, execute
            print(encoded(execute(read_json(args.bundle), args.stub_transport, args.stub_outcome,
                                  policy_path=args.policy_file or POLICY)))
            return
        if args.audit:
            require(args.bundle is None and args.replay_at is None
                    and not (args.build or args.from_reads or args.preflight or args.supervised or args.action_proof
                             or args.observations),
                    "audit only reads the ledger")
            if args.ledger.is_file():
                with closing(sqlite3.connect(args.ledger.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                    if window:
                        rows = db.execute(
                            "SELECT schedule, at, receipt FROM watch_wakes WHERE kind='dot_scheduled' "
                            "AND schedule=? AND at IN (?, ?, ?) ORDER BY at DESC",
                            (args.expected_schedule, args.expected_slot - 1200, args.expected_slot - 600,
                             args.expected_slot)).fetchall()
                    else:
                        rows = db.execute("SELECT schedule, at, receipt FROM watch_wakes "
                                          "WHERE kind='dot_scheduled' ORDER BY at DESC LIMIT 3").fetchall()
            else:
                rows = []
            receipts = [json.loads(row[2]) for row in reversed(rows)]
            consecutive = qualifying_sequence(rows)
            audit = dict(three_consecutive=consecutive, receipts=receipts)
            if args.current_roster:
                current = validate_current_roster(read_json(args.current_roster))
                matches = []
                for receipt in receipts:
                    lanes = receipt.get("lanes", [])
                    matches.append(dict(wake_id=receipt["wake"]["id"],
                                        matches=len(lanes) == 5 and
                                        {lane["lane"]: lane["target"] for lane in lanes} == current))
                audit["current_roster_matches"] = matches
                audit["three_consecutive"] = consecutive and all(row["matches"] for row in matches)
            if window:
                recorded = {row[1] for row in rows}
                audit["expected_window"] = dict(schedule=args.expected_schedule, slots=[
                    dict(at=slot, state="recorded" if slot in recorded else "receipt_missing")
                    for slot in range(args.expected_slot - 1200, args.expected_slot + 1, 600)])
            if args.ledger.resolve() == WATCH_LEDGER:
                audit["supervised_recovery"] = supervised_readback()
            print(json.dumps(audit, indent=2))
            return
        require(args.bundle is not None, "checkpoint bundle required")
        if args.supervised or args.action_proof:
            require(args.replay_at is None, "supervised view does not replay or evaluate a wake")
            source_path = args.observations
            if source_path is None and args.bundle.name.endswith("-receipt.json"):
                sibling = args.bundle.with_name(args.bundle.name.removesuffix("-receipt.json") + ".json")
                source_path = sibling if sibling.is_file() else None
            source = read_json(source_path) if source_path else None
            data = read_json(args.bundle)
            if args.action_proof and data.get("state") != "lane_batch":
                require(source is None, "fresh action proof preview takes a single input packet")
                output = action_proof_preview(build_packet(data, int(time.time()), socket.gethostname()))
            else:
                output = supervised_view(data, source, include_action_proof=args.action_proof,
                                         current_roster=read_json(args.current_roster) if args.current_roster else None)
            print(json.dumps(output, indent=2))
            return
        require(args.observations is None, "--observations is only for the supervised view")
        if args.replay_at is not None and not args.build:
            require(args.ledger.resolve() != WATCH_LEDGER,
                    "replay needs a separate disposable ledger")
        data = read_json(args.bundle)
        if args.preflight:
            require(isinstance(data.get("wake"), dict) and isinstance(data.get("lanes"), list),
                    "preflight needs a supported-read packet with a wake and five lanes")
        now = int(time.time()) if args.replay_at is None else args.replay_at
        wake = data["wake"]
        kind = wake["kind"]
        require(kind in ("dot_scheduled", "manual_live", "replay"), "unknown wake kind")
        require((kind == "replay") == (args.replay_at is not None), "replay inputs need --replay-at")
        require(named(wake.get("id")) and type(wake.get("at")) is int, "missing wake identity")
        if kind == "dot_scheduled":
            require(named(wake.get("schedule")) and named(wake.get("trigger_ref")),
                    "scheduled wake needs its actual schedule and trigger evidence")
        if args.build:
            print(json.dumps(build_packet(data, now, socket.gethostname()), indent=2))
            return
        if args.from_reads or args.preflight or "builder" in data:
            data = build_packet(data, now, socket.gethostname())
        if not args.preflight:
            args.ledger.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(":memory:" if args.preflight else args.ledger, timeout=15)) as db:
            if args.preflight and args.ledger.exists():
                read_ledger_snapshot(args.ledger, db)
            db.executescript("""
                CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, emitted_at INTEGER);
                CREATE TABLE IF NOT EXISTS watch_wakes (
                    id TEXT PRIMARY KEY, kind TEXT, schedule TEXT, at INTEGER, receipt TEXT
                );
                CREATE UNIQUE INDEX IF NOT EXISTS watch_schedule_slot
                    ON watch_wakes(schedule, at) WHERE kind='dot_scheduled';
                CREATE TABLE IF NOT EXISTS watch_claims (
                    target TEXT, prior_turn TEXT, wake_at INTEGER, request_key TEXT,
                    PRIMARY KEY(target, prior_turn)
                );
                CREATE TABLE IF NOT EXISTS watch_blockers (
                    fingerprint TEXT PRIMARY KEY, source_ref TEXT UNIQUE, wake_id TEXT
                );
                CREATE TABLE IF NOT EXISTS watch_ledger_kind (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1), kind TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS watch_resolved (request_key TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS watch_work (
                    fingerprint TEXT PRIMARY KEY, source_ref TEXT UNIQUE
                );
                CREATE TABLE IF NOT EXISTS watch_batches (id TEXT PRIMARY KEY, cutoff_at INTEGER);
                CREATE TABLE IF NOT EXISTS watch_claim_batches (
                    request_key TEXT PRIMARY KEY, batch_id TEXT, cutoff_at INTEGER
                );
                CREATE TABLE IF NOT EXISTS watch_steps (
                    target TEXT, id TEXT, action TEXT, step INTEGER, PRIMARY KEY(target, id)
                );
                CREATE TABLE IF NOT EXISTS watch_step_modes (
                    target TEXT, id TEXT, serial INTEGER, PRIMARY KEY(target, id)
                );
            """)
            with db:
                db.execute("BEGIN IMMEDIATE")
                ledger_kind = "replay" if args.replay_at is not None else "live"
                db.execute("INSERT OR IGNORE INTO watch_ledger_kind VALUES (1, ?)", (ledger_kind,))
                require(db.execute("SELECT kind FROM watch_ledger_kind WHERE singleton=1").fetchone()
                        == (ledger_kind,), "live and replay data require separate ledgers")
                previous = db.execute("SELECT receipt FROM watch_wakes WHERE id=? OR "
                                      "(kind='dot_scheduled' AND schedule=? AND at=?)",
                                      (wake["id"], wake.get("schedule"), wake["at"])).fetchone()
                if previous:
                    original = json.loads(previous[0])
                    output = dict(wake=wake, state="held", reason="wake already recorded",
                                  original_receipt_sha256=original["receipt_sha256"])
                else:
                    verdict = wake_decisions(db, data, now)
                    if args.preflight:
                        lanes = [{key: row[key] for key in (
                            "lane", "target", "turn", "state", "reason", "exact_read_verified",
                            "collected_at", "connector_ref", "goal_status",
                            "checklist_step", "same_action") if key in row}
                                 for row in verdict["lanes"]]
                        output = dict(wake=wake, state="preview", checked_at=now, lanes=lanes,
                                      would_qualify=verdict["qualifies"],
                                      dot={key: verdict["dot"][key]
                                           for key in ("state", "verified")})
                        if not verdict["dot"]["verified"]:
                            output["dot"]["reason"] = verdict["dot"]["reason"]
                    else:
                        output = dict(wake=wake, checked_at=now,
                                      input_sha256=digest(encoded(data).encode()), **verdict)
                        output["receipt_sha256"] = digest(encoded(output).encode())
                        db.execute("INSERT INTO watch_wakes VALUES (?, ?, ?, ?, ?)",
                                   (wake["id"], kind, wake.get("schedule"), wake["at"], encoded(output)))
        if args.preflight:
            output.update(mode="read_only_preflight", receipt_recorded=False, recovery_reserved=False)
        print(json.dumps(output, indent=2))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error) as error:
        parser.exit(2, f"{error}\n")


if __name__ == "__main__":
    main()
