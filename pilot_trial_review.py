"""Summarize the timing, removal and recovery evidence for one prepared pilot."""
from goal_recovery_review import CONTINUITY_FIELDS, NATIVE_GOAL_SOURCE, USAGE_FIELDS, sha256_string
from ontrack import digest, encoded, fresh, named, require
from pilot_timing_plan import service_absence_matches


def later_absence_due_at(slots):
    return slots[-1]["closes_at"] + 600 + 1


def summarize_trial(pilot, recovery=None):
    slots = pilot["slots"]
    matched = sum(row["state"] == "timing_matched" for row in slots)
    missed = [row["slot"] for row in slots if row["state"] == "receipt_missing"]
    if pilot["mode"] == "fixture":
        timing = "fixture"
    elif missed:
        timing = "receipt_missing"
    elif matched == 3:
        timing = "saved_invocations_match"
    else:
        timing = "pending"

    goal = dict(state="review_missing", reason="Load a saved recovery review for this exact pilot.")
    if recovery is not None:
        goal = review_recovery(pilot, recovery)
    result = dict(kind="pilot_trial_review", run_id=pilot["run_id"], checked_at=pilot["checked_at"],
                  mode=pilot["mode"], timing=timing, matched_slots=matched, missing_slots=missed,
                  goal=goal, live_pilot_proven=False, **removal_review(pilot))
    if "goal_observer_target" in pilot:
        result["goal_observation"] = current_goal_observation(pilot)
    return result


def removal_review(pilot):
    if pilot["mode"] == "fixture":
        return dict(removal="fixture")
    service = pilot.get("service", {})
    target = service.get("target")
    stop_due_at = pilot["slots"][-1]["closes_at"] + 1
    if pilot["state"] == "registered" and service.get("state") == "present" and pilot["checked_at"] >= stop_due_at:
        return dict(removal="owner_stop_due", stop_due_at=stop_due_at)
    if pilot["state"] != "removed" or service.get("state") != "absent" or not service_absence_matches(service, target):
        return dict(removal="removal_unverified")
    stop = pilot.get("actions", {}).get("stop", {})
    before = stop.get("absence_readback")
    if (stop.get("target") != target or stop.get("readback_state") != "removed"
            or stop.get("absence_readback_origin") not in (None, "reconciled")
            or not service_absence_matches(before, target) or before.get("state") != "absent"):
        return dict(removal="absence_without_stop_readback")
    requested, first, latest = stop.get("requested_at"), before.get("checked_at"), service.get("checked_at")
    if (not all(type(value) is int for value in (requested, first, latest))
            or stop.get("readback_at") != first or not 0 <= requested <= first <= latest):
        return dict(removal="absence_without_stop_readback")
    due = max(later_absence_due_at(pilot["slots"]), first + 1)
    removal = "absence_read_after_later_window" if latest >= due else "removed_waiting_for_later_read"
    evidence = dict(after_stop=first, latest_read=latest, comparison_due=due)
    if stop.get("absence_readback_origin") == "reconciled":
        evidence["origin"] = "reconciled"
    return dict(removal=removal, removal_evidence=evidence)


def native_identity_at(check, observed):
    identity = check.get("native_identity")
    keys = (*CONTINUITY_FIELDS, "updated_at")
    if (isinstance(identity, dict) and set(identity) == set(keys)
            and all(type(identity[key]) is int and identity[key] >= 0 for key in keys)
            and identity["created_at"] <= identity["updated_at"] <= observed):
        return identity
    return None


def current_goal_observation(pilot):
    target = pilot["goal_observer_target"]
    now = pilot["checked_at"]
    base = dict(target=target, recovery_authorized=False)
    latest = next((slot for slot in reversed(pilot["slots"]) if slot["slot"] <= now), None)
    if latest is None:
        return dict(base, state="waiting", reason="The first approved observation window is upcoming.")
    base["slot"] = latest["slot"]
    check = latest.get("goal_check")
    if check is None:
        return dict(base, state="held", reason=latest.get("goal_check_hold")
                    or "Awaiting an independent observation for this slot.")
    if (check.get("target") != target or check.get("recovery_authorized") is not False
            or not named(check.get("reason"))):
        return dict(base, state="held", reason="The saved observation does not match the approved read-only scope.")
    if not fresh(check.get("checked_at"), now):
        return dict(base, state="held", reason="The saved Goal check is historical. Obtain a fresh native read.")
    if check.get("state") in ("owner_paused", "native_paused", "scope_closed", "source_held", "goal_changed"):
        return dict(base, state="held", reason=check["reason"])
    status = check.get("goal_status")
    observed = check.get("observed_at")
    if (check.get("evidence_source") != NATIVE_GOAL_SOURCE or not fresh(observed, now)
            or not latest["slot"] <= observed <= min(check["checked_at"], latest["closes_at"])
            or not named(check.get("turn")) or not named(check.get("evidence_ref"))
            or not sha256_string(check.get("objective_sha256"))):
        return dict(base, state="held", reason="Need fresh native source and exact thread, turn and objective evidence.")
    base.update(native_status=status, turn=check["turn"], observed_at=observed,
                evidence_ref=check["evidence_ref"], objective_sha256=check["objective_sha256"])
    if identity := native_identity_at(check, observed):
        base["native_identity"] = identity
    state, reason = check.get("state"), check["reason"]
    if state == "native_blocked" and status == "blocked":
        need = ("Corroborate the owning server independently and get exact owner approval for a status-only resume."
                if "native_identity" in base else "Obtain native creation and usage evidence before reviewing a resume.")
        return dict(base, state="blocked_review", reason=reason, next_step=need)
    if state == "stall_candidate" and status == "active":
        return dict(base, state="active_stall_review", reason=reason,
                    next_step="Verify an approved control that can start real successor work for this Active Goal.")
    if (state, status) in (("turn_active", "active"), ("idle_within_window", "active"),
                          ("native_complete", "complete"), ("native_limited", "budgetLimited"),
                          ("native_limited", "usageLimited")):
        return dict(base, state="observed", reason=reason)
    return dict(target=target, recovery_authorized=False, slot=latest["slot"], state="held",
                reason="The saved Goal status and observation type conflict.")


def scheduled_goal_binding(check):
    return dict(ref=check["evidence_ref"], at=check["observed_at"], sha256=digest(encoded(check).encode()))


def selected_blocked_slot(pilot, scheduled_slot):
    slot = next((row for row in pilot["slots"] if row["slot"] == scheduled_slot), None)
    require(type(scheduled_slot) is int and slot is not None, "Choose an exact scheduled slot from this pilot.")
    check = slot.get("goal_check") or {}
    target = pilot.get("goal_observer_target")
    observed = check.get("observed_at")
    checked = check.get("checked_at")
    require(check.get("kind") == "goal_stall_check" and check.get("state") == "native_blocked"
            and check.get("goal_status") == "blocked" and check.get("recovery_authorized") is False
            and isinstance(target, dict) and check.get("target") == target
            and check.get("evidence_source") == NATIVE_GOAL_SOURCE
            and type(observed) is int and type(checked) is int
            and slot["slot"] <= observed <= checked <= min(slot["closes_at"], pilot["checked_at"])
            and named(check.get("turn")) and named(check.get("evidence_ref"))
            and sha256_string(check.get("objective_sha256")),
            "The selected slot needs an exact recorded Blocked Goal observation.")
    require(native_identity_at(check, observed) is not None,
            "The selected slot needs original native creation and usage evidence.")
    return slot


def draft_recovery_packet(pilot, *, scheduled_slot=None):
    if scheduled_slot is None:
        observed = pilot["trial_review"].get("goal_observation", {})
        require(observed.get("state") == "blocked_review" and observed.get("recovery_authorized") is False,
                "A recovery draft needs the latest fresh Blocked Goal observation.")
        slot = next(row for row in pilot["slots"] if row["slot"] == observed["slot"])
    else:
        slot = selected_blocked_slot(pilot, scheduled_slot)
    original = slot["goal_check"]
    target, turn = original["target"], original["turn"]
    before = dict(target=target, status="blocked", source=None, ref=None, turn_id=turn, at=None, objective=None,
                  objective_sha256=original["objective_sha256"], owning_server_ref=None,
                  output_ref=None, output_sha256=None, created_at=None, tokens_used=None, time_used_seconds=None)
    binding = dict(run_id=pilot["run_id"], manifest_sha256=pilot["confirmation"], slot=slot["slot"],
                   scheduled_goal=scheduled_goal_binding(original))
    if scheduled_slot is None:
        source = NATIVE_GOAL_SOURCE if pilot["mode"] == "recorded" else "fixture:goal"
        before.update(source=source, ref=observed["evidence_ref"], at=observed["observed_at"])
        before.update(observed.get("native_identity", {}))
    else:
        binding["fresh_before_required"] = True
    return dict(version=1, mode=pilot["mode"], target=target, before=before, pilot=binding,
                after=dict(target=target, source=None, ref=None, at=None, turn_id=None, status=None, objective=None,
                           owning_server_ref=None, created_at=None, tokens_used=None, time_used_seconds=None),
                approval={"target": target, "approved": False, "operation": "status_only_resume", "ref": None,
                          "from": None, "until": None, "owning_server_ref": None, "created_at": None,
                          "objective_sha256": None},
                resume=dict(target=target, operation="status_only_resume", prior_turn=turn,
                            request=None, source=None, result=None, action_id=None, ref=None, approval_ref=None,
                            at=None, owning_server_ref=None, goal_readback=None),
                work=dict(target=target, turn_id=None, action_id=None, source=None, status=None, item_type=None,
                          exit_code=None, item_id=None, ref=None, produced_at=None, at=None,
                          artifact=dict(path=None, sha256=None)))


def fill_before_action(packet, pilot, source):
    binding = packet["pilot"]
    require(binding.get("fresh_before_required") is True,
            "Select an exact scheduled Blocked slot before capturing a fresh read.")
    slot = selected_blocked_slot(pilot, binding["slot"])
    original = slot["goal_check"]
    require(binding["scheduled_goal"] == scheduled_goal_binding(original),
            "The draft no longer matches the scheduled observation.")
    require(source.get("state") == "observed", source.get("reason", "The native source is unavailable."))
    scope = pilot["goal_scope_review"]
    require(source.get("kind") == "pilot_goal_source_preflight"
            and source.get("mode") == pilot["mode"] == "recorded"
            and source.get("run_id") == pilot["run_id"] and source.get("manifest_sha256") == pilot["confirmation"]
            and source.get("scope_sha256") == scope["scope_sha256"]
            and source.get("target") == original["target"] and source.get("turn") == original["turn"]
            and source.get("observer_state") == "native_blocked" and source.get("native_status") == "blocked"
            and source.get("objective_sha256") == original["objective_sha256"]
            and source.get("evidence_source") == NATIVE_GOAL_SOURCE
            and source.get("recovery_authorized") is False and source.get("live_scheduler_proven") is False,
            "The fresh read needs the same Blocked Goal, thread, prior turn and scope.")
    observed, finished = source.get("observed_at"), source.get("checked_at")
    require(type(finished) is int and fresh(observed, finished)
            and observed >= pilot["checked_at"] and observed > original["observed_at"]
            and named(source.get("source_reference")) and source["source_reference"] != original["evidence_ref"]
            and scope["owner_paused"] is False
            and scope["approved_from"] <= observed <= finished < scope["approved_until"],
            "The before-action read must be fresh, distinct and within the approved read window.")
    identity = native_identity_at(source, observed)
    baseline = original["native_identity"]
    require(identity is not None and identity["created_at"] == baseline["created_at"]
            and all(identity[key] >= baseline[key] for key in USAGE_FIELDS),
            "The before-action native creation time or usage differs from the scheduled Goal.")
    before = dict(packet["before"], source=source["evidence_source"], ref=source["source_reference"], at=observed,
                  **identity)
    return dict(packet, before=before)


def recovery_slot(pilot, binding, target, mode):
    require(isinstance(binding, dict) and binding.get("run_id") == pilot["run_id"]
            and binding.get("manifest_sha256") == pilot["confirmation"],
            "The recovery evidence does not identify this run and manifest.")
    nominal = binding.get("slot")
    slot = next((row for row in pilot["slots"] if row["slot"] == nominal), None)
    expected = pilot.get("goal_observer_target")
    require(isinstance(expected, dict) and target == expected and type(nominal) is int and slot is not None,
            "The recovery evidence needs the exact approved thread and slot.")
    require(mode == pilot["mode"], "The recovery evidence has incompatible provenance.")
    return slot


def review_recovery(pilot, recovery):
    def held(reason):
        return dict(state="held", reason=reason)

    if not isinstance(recovery, dict) or recovery.get("kind") != "native_goal_recovery_review":
        return held("Need a saved Goal recovery review.")
    checksum = recovery.get("review_sha256")
    original = {key: value for key, value in recovery.items() if key != "review_sha256"}
    if checksum != digest(encoded(original).encode()):
        return held("The saved Goal review checksum differs.")
    binding, target = recovery.get("pilot"), recovery.get("target")
    try:
        slot = recovery_slot(pilot, binding, target, recovery.get("mode"))
    except ValueError as error:
        return held(str(error))
    if recovery.get("live_recovery_proven") is not False:
        return held("The recovery review has incompatible evidence provenance.")
    if type(recovery.get("checked_at")) is not int or recovery["checked_at"] > pilot["checked_at"]:
        return held("The saved Goal review is later than this inspection.")
    check = slot.get("goal_check")
    if (not isinstance(check, dict) or check.get("state") != "native_blocked"
            or check.get("target") != target or not named(check.get("evidence_ref"))
            or check.get("turn") != recovery.get("before_turn")
            or type(check.get("observed_at")) is not int or not slot["slot"] <= check["observed_at"] <= slot["closes_at"]
            or check.get("objective_sha256") != recovery.get("before_objective_sha256")):
        return held("The recovery does not match the original blocked Goal observation for this slot.")
    pin = binding.get("scheduled_goal")
    if "scheduled_goal" in binding and pin != scheduled_goal_binding(check):
        return held("The saved scheduled Goal reference, time or digest differs from this slot.")
    before_ref, before_at = recovery.get("before_ref"), recovery.get("before_at")
    refreshed = (before_ref, before_at) != (check["evidence_ref"], check["observed_at"])
    if "fresh_before_required" in binding and (
            binding["fresh_before_required"] is not True or pin is None or not refreshed):
        return held("The selected slot requires a fresh before-action observation.")
    if refreshed and before_ref == check["evidence_ref"]:
        return held("A reused native read reference must keep its original observation time.")
    if refreshed and (pin is None or check.get("goal_status") != "blocked"
            or check.get("evidence_source") != NATIVE_GOAL_SOURCE or check.get("recovery_authorized") is not False
            or not named(before_ref)
            or not fresh(before_at, recovery["checked_at"]) or before_at <= check["observed_at"]):
        return held("A refreshed baseline needs this pinned Blocked observation and a distinct fresh native read.")
    expected = "fixture_verified" if pilot["mode"] == "fixture" else "evidence_matches"
    matched = recovery.get("state") == expected
    native = recovery.get("native_resume_evidence")
    if not matched and (native is None or recovery.get("state") != "held"
            or recovery.get("code") not in ("same_thread_successor_missing", "same_thread_output_unproven",
                                            "fresh_artifact_unproven", "copied_evidence", "artifact_unavailable",
                                            "artifact_readback_mismatch")):
        return held(recovery.get("reason") or "A same-Goal action or successor output is unverified.")
    if refreshed or "native_identity" in check:
        identity = check.get("native_identity")
        supplied = recovery.get("before_native_identity")
        if (not isinstance(identity, dict) or not isinstance(supplied, dict)
                or any(type(identity.get(key)) is not int or type(supplied.get(key)) is not int
                       for key in CONTINUITY_FIELDS)
                or supplied["created_at"] != identity["created_at"]
                or any(supplied[key] < identity[key] if refreshed else supplied[key] != identity[key]
                       for key in USAGE_FIELDS)):
            return held("The recovery before-state differs from the scheduled creation time or usage.")
    if native is not None:
        if (not isinstance(native, dict) or set(native) != {"action_ref", "action_at", "after_ref", "after_at"}
                or not named(native["action_ref"]) or not named(native["after_ref"])
                or len({native["action_ref"], native["after_ref"], before_ref}) != 3
                or not all(type(at) is int for at in (before_at, native["action_at"], native["after_at"]))
                or not before_at <= native["action_at"] <= native["after_at"] <= recovery["checked_at"]
                or native["after_at"] != recovery.get("after_at")
                or recovery.get("before_status") != "blocked" or recovery.get("after_status") != "active"):
            return held("The native action evidence does not match the original Goal readbacks.")
    if not matched:
        return dict(held(recovery.get("reason") or "Fresh work from the exact successor is unverified."),
                    native_resume_evidence=native)
    if (recovery.get("before_status") != "blocked" or recovery.get("after_status") != "active"
            or not named(recovery.get("after_turn")) or recovery["after_turn"] == check["turn"]
            or not sha256_string(recovery.get("output_sha256"))):
        return held("Need the Active after-state and fresh output from the exact successor.")
    result = (dict(state="fixture", reason="The linked recovery matched in a disposable fixture.")
              if pilot["mode"] == "fixture" else dict(
                  state="source_review_required",
                  reason="The linked review matches. Verify the original native sources and fresh output.",
                  review_sha256=checksum, slot=slot["slot"]))
    if native is not None:
        result["native_resume_evidence"] = native
    if refreshed:
        result["refreshed_baseline"] = dict(scheduled_at=check["observed_at"], before_at=before_at)
    return result
