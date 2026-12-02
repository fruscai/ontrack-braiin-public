"""Deterministic policy selection and a local-only transport stub."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import time

from ontrack import digest, encoded, named, read_json, require

ROOT = Path(__file__).resolve().parent
POLICY = ROOT / "local-observations/checklist-policy-v2.json"
LANES = ("ableton", "parallel_browser", "local_meenu", "ontrack", "job_bot")


def current(read, slot, now):
    at = read.get("at")
    return type(at) is int and slot <= at <= now and now - at < 600 and named(read.get("ref"))


def lane_evidence(read, target, turn, slot, now):
    return (isinstance(read, dict) and read.get("target") == target
            and read.get("turn") == turn and current(read, slot, now))


def policy_rows(policy):
    require(type(policy.get("version")) is int and policy["version"] >= 1,
            "unsupported checklist policy")
    lanes = policy["lanes"]
    require(isinstance(lanes, list) and [lane["id"] for lane in lanes] == list(LANES), "invalid checklist roster")
    targets = []
    for lane in lanes:
        target = lane["target"]
        require(set(target) == {"id", "host"} and all(named(value) for value in target.values())
                and named(lane.get("stop_evidence")), "invalid exact lane policy")
        targets.append(encoded(target))
        actions = lane["actions"]
        require(isinstance(actions, list) and actions, "ordered actions required")
        codes = set()
        for action in actions:
            require(all(named(action.get(k)) for k in ("code", "instruction", "expected_readback"))
                    and action["code"] not in codes and action["mode"] in ("offline", "cursor", "owner_only")
                    and isinstance(action["requires"], list)
                    and all(named(key) for key in action["requires"]), "invalid ordered action")
            codes.add(action["code"])
    require(len(set(targets)) == len(LANES), "duplicate policy target")
    return lanes


def envelope(policy_hash, lane, turn, action):
    payload = dict(version=1, policy_sha256=policy_hash, target=lane["target"], prior_turn=turn,
                   action_code=action["code"], instruction=action["instruction"],
                   expected_readback=action["expected_readback"],
                   uncertain_delivery="reconcile_exact_target_and_attempt_before_retry")
    canonical = encoded(payload)
    return dict(target=lane["target"], prior_turn=turn, action_code=action["code"],
                idempotency_key=digest(canonical.encode()), canonical_payload=canonical,
                reconciliation_required_on_uncertain_delivery=True, dispatch_authorized=False)


def render(policy_path=POLICY, packet=None):
    policy = read_json(policy_path)
    lanes = policy_rows(policy)
    seal = digest(encoded(policy).encode())
    lines = [f'OnTrack checklist · policy version {policy["version"]}',
             f"Policy SHA-256: {seal}",
             "Dot verifies scope and owns all dispatch. This preview supplies no approval.", ""]
    mode = {"offline": "offline", "cursor": "exclusive cursor required", "owner_only": "owner only"}
    for index, lane in enumerate(lanes, 1):
        lines.append(f'{index}. {lane["id"]} · {lane["target"]["host"]}/{lane["target"]["id"]}')
        for number, action in enumerate(lane["actions"], 1):
            lines.append(f'   {number}. {action["instruction"]} [{mode[action["mode"]]}]')
            if action["requires"]:
                facts = ", ".join(fact.replace("_", " ") for fact in action["requires"])
                lines.append(f"      Observe: {facts}.")
            lines.append(f'      Read back: {action["expected_readback"].replace("_", " ")}.')
        lines.extend([f'   Stop only on: {lane["stop_evidence"].replace("_", " ")}.', ""])
    lines.append("Report each lane's exact turn, decision, current prerequisite and next readback.")
    lines.append("Reconcile uncertain delivery before a retry. Admission alone does not prove work.")
    if packet is not None:
        decision = execute(packet, policy_path=policy_path)
        lines.extend(["", "Read-only report preview"])
        for row in decision["lanes"]:
            state = row["state"].replace("_", " ")
            lines.append(f'{row["lane"]}: {state}; turn {row["turn"] or "unverified"}.')
            if row.get("reason"):
                lines.append(f'   {row["reason"]}.')
            next_action = row.get("next_action")
            if next_action:
                lines.append(f'   Next: {next_action["code"].replace("_", " ")}.')
                lines.append(f'   Read back: {next_action["expected_readback"].replace("_", " ")}.')
    return "\n".join(lines)


def select(lane, observed, slot, now, policy_hash):
    target, turn = lane["target"], observed.get("turn")
    base = dict(lane=lane["id"], target=target, turn=turn)
    if not named(turn) or not lane_evidence(observed, target, turn, slot, now):
        return dict(base, state="blocked_stop", reason="missing fresh exact thread/turn read")
    if observed.get("scope") != "active" or not named(observed.get("scope_ref")):
        return dict(base, state="blocked_stop", reason="current owner scope is unverified or inactive")
    stop = observed.get("stop")
    if (lane_evidence(stop, target, turn, slot, now)
            and stop.get("kind") == lane["stop_evidence"] and stop.get("verified") is True
            and stop["ref"] != observed["ref"] and named(stop.get("artifact"))):
        return dict(base, state="complete", reason="independently verified stop evidence", evidence=stop["ref"])
    if observed.get("write_state") != "clear":
        return dict(base, state="blocked_stop", reason="reconcile uncertain writes before any retry")
    goal = observed.get("goal")
    if (not lane_evidence(goal, target, turn, slot, now) or goal.get("status") != "pursuing"
            or goal.get("independent") is not True or goal["ref"] == observed["ref"]):
        return dict(base, state="blocked_stop", reason="independent native Pursuing evidence required")
    if observed.get("turn_state") != "stopped":
        return dict(base, state="status_only", reason="no stopped turn eligible for restart")
    facts, grants = observed.get("facts", {}), observed.get("grants", {})
    parked = []
    for action in lane["actions"]:
        code = action["code"]
        if action["mode"] == "owner_only":
            parked.append(dict(action=code, state="blocked_continue", reason="owner action",
                               expected_readback=action["expected_readback"]))
            continue
        if action["mode"] == "cursor":
            cursor = observed.get("ownership")
            if (not lane_evidence(cursor, target, turn, slot, now)
                    or cursor.get("state") != "exclusive" or cursor.get("lane") != lane["id"]):
                parked.append(dict(action=code, state="blocked_continue", reason="exclusive ownership missing",
                                   expected_readback=action["expected_readback"]))
                continue
        missing = []
        for fact in action["requires"]:
            read = facts.get(fact)
            if not lane_evidence(read, target, turn, slot, now) or read.get("value") is not True:
                missing.append(fact)
        if missing:
            parked.append(dict(action=code, state="blocked_continue", reason="prerequisites missing",
                               missing=missing, expected_readback=action["expected_readback"]))
            continue
        grant = grants.get(code, {})
        if (grant.get("approved") is not True or grant.get("target") != target
                or grant.get("prior_turn") != turn or grant.get("action_code") != code
                or grant.get("policy_sha256") != policy_hash
                or not named(grant.get("ref")) or type(grant.get("until")) is not int
                or type(grant.get("from")) is not int or not grant["from"] <= now < grant["until"]
                or type(grant.get("cutoff_at")) is not int or grant["until"] > grant["cutoff_at"]):
            parked.append(dict(action=code, state="blocked_continue", reason="exact current authority missing",
                               expected_readback=action["expected_readback"]))
            continue
        return dict(base, state="prepared", parked=parked,
                    envelope=envelope(policy_hash, lane, turn, action))
    return dict(base, state="blocked_stop", reason="no eligible action remains", parked=parked)


def stub_readback(db, row, observed, slot, now, outcome):
    target = encoded(row["target"])
    pending = db.execute(
        "SELECT key, payload, admitted, at FROM stub_sends WHERE target=? ORDER BY at DESC LIMIT 1",
        (target,)
    ).fetchone()
    if pending:
        key, payload, admitted, sent_at = pending
        prior = json.loads(payload)
        if not admitted:
            return dict(row, state="reconcile_delivery", envelope=None, idempotency_key=key,
                        reason="delivery uncertain; no second attempt")
        work = observed.get("work")
        turn = observed.get("turn")
        if (turn != prior["prior_turn"] and named(turn)
                and lane_evidence(observed, row["target"], turn, slot, now)
                and lane_evidence(work, row["target"], turn, slot, now)
                and work.get("key") == key and work.get("action_code") == prior["action_code"]
                and work.get("kind") == prior["expected_readback"]
                and named(work.get("artifact")) and work.get("verified") is True
                and work["ref"] != observed.get("ref") and type(work.get("produced_at")) is int
                and sent_at < work["produced_at"] <= work["at"]):
            return dict(row, state="recovery_verified", envelope=None,
                        idempotency_key=key, evidence=work["ref"])
        return dict(row, state="admitted_unproven", envelope=None, idempotency_key=key,
                    reason="need exact new turn and independently verified new output")
    prepared = row.get("envelope")
    if not prepared:
        return row
    if db.execute("SELECT 1 FROM stub_sends WHERE slot=?", (slot,)).fetchone():
        return dict(row, state="blocked_continue", reason="this wake already has a stub attempt", envelope=None)
    key = prepared["idempotency_key"]
    db.execute("INSERT INTO stub_sends VALUES (?,?,?,?,?,?)",
               (key, target, prepared["canonical_payload"], outcome == "admitted", now, slot))
    return dict(row, state="admitted_unproven" if outcome == "admitted" else "reconcile_delivery",
                idempotency_key=key, reason="need exact new turn and independently verified new output" if outcome == "admitted"
                else "delivery uncertain; no second attempt", envelope=None)


def execute(packet, db_path=None, outcome=None, policy_path=POLICY):
    policy = read_json(policy_path)
    lanes = policy_rows(policy)
    policy_hash = digest(encoded(policy).encode())
    require(packet.get("policy_sha256") == policy_hash, "evidence packet must bind the reviewed policy digest")
    slot, now = packet["slot"], packet["checked_at"]
    require(type(slot) is type(now) is int and 0 <= slot <= now < slot + 600, "invalid checkpoint window")
    require(packet.get("kind") in ("fixture", "operator"), "invalid evidence kind")
    if packet["kind"] == "operator":
        require(now <= int(time.time()) < slot + 600,
                "operator evidence is outside the current Mac wake window")
    observed = packet["lanes"]
    require(isinstance(observed, dict) and set(observed) == set(LANES), "exact five-lane evidence roster required")
    rows = [select(lane, observed[lane["id"]], slot, now, policy_hash) for lane in lanes]
    prepared = False
    for row in rows:
        if row.get("envelope"):
            if prepared:
                row.update(state="blocked_continue", reason="another lane holds this wake's proposal", envelope=None)
            prepared = True
    if db_path is not None:
        require(packet["kind"] == "fixture" and outcome in ("admitted", "uncertain"),
                "stub accepts disposable fixtures only")
        require(db_path.resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()),
                "stub ledger must be in the temporary directory")
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS stub_sends
                          (key TEXT PRIMARY KEY, target TEXT UNIQUE, payload TEXT, admitted INTEGER,
                           at INTEGER, slot INTEGER UNIQUE)""")
            db.execute("BEGIN IMMEDIATE")
            rows = [stub_readback(db, row, observed[row["lane"]], slot, now, outcome) for row in rows]
    elif outcome is not None:
        raise ValueError("stub outcome requires a disposable stub ledger")
    for row in rows:
        if row.get("envelope"):
            payload = json.loads(row["envelope"]["canonical_payload"])
            row["next_action"] = dict(code=payload["action_code"],
                                      expected_readback=payload["expected_readback"])
        elif row["state"] == "reconcile_delivery":
            row["next_action"] = dict(code="reconcile_exact_delivery",
                                      expected_readback="authoritative exact attempt delivery outcome")
        elif row["state"] == "admitted_unproven":
            row["next_action"] = dict(code="verify_exact_successor",
                                      expected_readback="new exact-turn command and independent output")
        elif row["state"] in ("blocked_stop", "blocked_continue"):
            row["next_action"] = dict(code="read_back_prerequisite",
                                      expected_readback=row["reason"])
    return dict(version=1, policy_version=policy["version"], policy_sha256=policy_hash,
                mode="stub" if db_path else "prepare_only",
                dispatch_authorized=False, lanes=rows)
