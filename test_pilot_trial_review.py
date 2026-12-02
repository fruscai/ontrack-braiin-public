"""Keep timing, rollback and same-Goal evidence tied to the same trial."""
from copy import deepcopy
import unittest

from ontrack import digest, encoded
from pilot_trial_review import draft_recovery_packet, summarize_trial


class PilotTrialReview(unittest.TestCase):
    def test_later_absence_requires_exact_and_distinct_stop_readbacks(self):
        label = "local.ontrack.timing.rollback-fixture"
        target = f"gui/4242/{label}"

        def absence(at, uid=4242):
            return dict(kind="pilot_service_readback", state="absent", label=label, target=f"gui/{uid}/{label}",
                        checked_at=at, exit_code=113,
                        diagnostic=f'Could not find service "{label}" in domain for user gui: {uid}')

        pilot = dict(run_id="fixture:rollback", mode="recorded", state="removed", checked_at=3000,
                     service=absence(3000), slots=[dict(slot=slot, closes_at=slot + 120, state="timing_matched")
                                                  for slot in (600, 1200, 1800)])
        self.assertEqual(summarize_trial(pilot)["removal"], "absence_without_stop_readback")
        stop = dict(target=target, requested_at=2999, readback_at=3000, readback_state="removed",
                    absence_readback=absence(3000))
        pilot["actions"] = {"stop": stop}
        self.assertEqual(summarize_trial(pilot)["removal"], "removed_waiting_for_later_read")
        pilot["service"] = absence(3001)
        pilot["checked_at"] = 3001
        later = summarize_trial(pilot)
        self.assertEqual(later["removal"], "absence_read_after_later_window")
        self.assertEqual(later["removal_evidence"], dict(after_stop=3000, latest_read=3001, comparison_due=3001))
        self.assertFalse(later["live_pilot_proven"])
        stop["absence_readback"] = absence(3000, uid=4243)
        self.assertEqual(summarize_trial(pilot)["removal"], "absence_without_stop_readback")
        stop["absence_readback"] = dict(absence(3000), diagnostic="Operation denied.")
        self.assertEqual(summarize_trial(pilot)["removal"], "absence_without_stop_readback")
        print("Rollback required distinct exact service absences. One read, repeated time, wrong domain and denial stayed held.")

    def test_only_latest_fresh_scoped_slot_provides_goal_review_guidance(self):
        target = dict(id="fixture:approved-thread", host="local")
        check = dict(kind="goal_stall_check", target=target, recovery_authorized=False,
                     state="native_blocked", goal_status="blocked", turn="fixture:old",
                     observed_at=602, checked_at=603, objective_sha256="b" * 64,
                     evidence_source="codex_app_server.thread/goal/get", evidence_ref="fixture:ref",
                     native_identity=dict(created_at=100, updated_at=500, tokens_used=73, time_used_seconds=12),
                     reason="The native Goal reports Blocked.")
        pilot = dict(run_id="fixture:run", mode="fixture", goal_observer_target=target, confirmation="a" * 64,
                     state="fixture", checked_at=610, slots=[
                         dict(slot=slot, closes_at=slot + 120, state="timing_unverified")
                         for slot in (600, 1200, 1800)])
        pilot["slots"][0]["goal_check"] = check

        def observation():
            result = summarize_trial(pilot)
            self.assertFalse(result["live_pilot_proven"])
            self.assertEqual(result["goal"]["state"], "review_missing")
            self.assertFalse(result["goal_observation"]["recovery_authorized"])
            return result["goal_observation"]

        selected = observation()
        self.assertEqual(selected["state"], "blocked_review")
        self.assertIn("exact owner approval", selected["next_step"])
        self.assertEqual(selected["native_identity"]["created_at"], 100)
        pilot["trial_review"] = summarize_trial(pilot)
        draft = draft_recovery_packet(pilot)
        self.assertEqual(draft["pilot"], dict(run_id=pilot["run_id"], slot=600, manifest_sha256="a" * 64,
            scheduled_goal=dict(ref=check["evidence_ref"], at=check["observed_at"], sha256=digest(encoded(check).encode()))))
        self.assertEqual(draft["before"]["ref"], check["evidence_ref"])
        self.assertEqual(draft["before"]["tokens_used"], 73)
        self.assertIsNone(draft["before"]["owning_server_ref"])
        self.assertIsNone(draft["before"]["objective"])
        self.assertFalse(draft["approval"]["approved"])
        self.assertIsNone(draft["resume"]["request"])
        self.assertIsNone(draft["after"]["turn_id"])
        self.assertIsNone(draft["work"]["artifact"]["sha256"])
        pilot["checked_at"] = 1210
        self.assertEqual(observation()["state"], "held")
        self.assertEqual(observation()["slot"], 1200)
        pilot["trial_review"] = summarize_trial(pilot)
        with self.assertRaisesRegex(ValueError, "latest fresh Blocked Goal"):
            draft_recovery_packet(pilot)
        other = dict(check, state="stall_candidate", goal_status="active", turn="fixture:current",
                     observed_at=1203, checked_at=1204, reason="Active and idle.")
        pilot["slots"][1]["goal_check"] = other
        self.assertEqual(observation()["state"], "active_stall_review")
        self.assertIn("successor work", observation()["next_step"])
        pilot["slots"][1]["goal_check"] = dict(other, target={"id": "fixture:wrong", "host": "local"})
        self.assertEqual(observation()["state"], "held")
        pilot["slots"][1]["goal_check"] = dict(other, observed_at=603)
        self.assertEqual(observation()["state"], "held")
        pilot["slots"][1]["goal_check"] = dict(other, recovery_authorized=True)
        self.assertEqual(observation()["state"], "held")
        pilot["slots"][-1]["goal_check"] = dict(other, observed_at=1802, checked_at=1803)
        pilot["checked_at"] = 2404
        self.assertIn("historical", observation()["reason"])
        print("Goal handoff kept Blocked and Active-idle distinct. A newer missing slot, stale and wrong scope held.")

    def test_recovery_binding_and_independent_timing_and_removal(self):
        target = dict(id="fixture:approved-thread", host="local")
        slots = [600, 1200, 1800]
        label = "local.ontrack.timing.matched-fixture"
        service = dict(kind="pilot_service_readback", state="absent", label=label, target=f"gui/4242/{label}",
                       checked_at=1921, exit_code=113,
                       diagnostic=f'Could not find service "{label}" in domain for user gui: 4242')
        stop = dict(target=service["target"], requested_at=1920, readback_at=1921, readback_state="removed",
                    absence_readback=dict(service))
        pilot = dict(run_id="fixture:run", mode="recorded", confirmation="a" * 64,
                     goal_observer_target=target, state="removed", checked_at=1921,
                     service=service, actions=dict(stop=stop),
                     slots=[dict(slot=slot, closes_at=slot + 120, state="timing_matched") for slot in slots])
        pilot["slots"][0]["goal_check"] = dict(state="native_blocked", target=target,
            evidence_ref="fixture:owning-source", turn="fixture:prior", observed_at=611,
            objective_sha256="b" * 64, native_identity=dict(created_at=200, tokens_used=73, time_used_seconds=12))
        readback = dict(kind="native_goal_recovery_review", state="evidence_matches", mode="recorded",
                        checked_at=650, target=target, before_ref="fixture:owning-source",
                        before_turn="fixture:prior", before_at=611, before_objective_sha256="b" * 64,
                        before_status="blocked", after_status="active", after_turn="fixture:successor",
                        identity_method="native_continuity",
                        before_native_identity=dict(created_at=200, tokens_used=73, time_used_seconds=12),
                        output_sha256="c" * 64,
                        live_recovery_proven=False, pilot=dict(run_id=pilot["run_id"],
                            slot=slots[0], manifest_sha256=pilot["confirmation"]))

        def reviewed(data):
            return summarize_trial(pilot, dict(data, review_sha256=digest(encoded(data).encode())))

        result = reviewed(readback)
        self.assertEqual(result["timing"], "saved_invocations_match")
        self.assertEqual(result["matched_slots"], 3)
        self.assertEqual(result["goal"]["state"], "source_review_required")
        self.assertEqual(result["removal"], "removed_waiting_for_later_read")
        self.assertFalse(result["live_pilot_proven"])

        pilot["service"]["checked_at"] = 2521
        pilot["checked_at"] = 2521
        pilot["slots"][1]["state"] = "receipt_missing"
        later = reviewed(readback)
        self.assertEqual((later["matched_slots"], later["missing_slots"]), (2, [1200]))
        self.assertEqual(later["removal"], "absence_read_after_later_window")
        self.assertEqual(later["goal"]["state"], "source_review_required")
        mismatch = dict(readback, before_native_identity=dict(created_at=200, tokens_used=72, time_used_seconds=12))
        self.assertIn("before-state differs", reviewed(mismatch)["goal"]["reason"])
        for key, value in (("mode", "fixture"), ("before_turn", "fixture:other"), ("before_at", 612),
                           ("target", {"id": "fixture:wrong", "host": "local"}), ("output_sha256", None)):
            self.assertEqual(reviewed(dict(readback, **{key: value}))["goal"]["state"], "held")
        for key, value in (("run_id", "fixture:other"), ("slot", 1800), ("manifest_sha256", "f" * 64)):
            other = deepcopy(readback)
            other["pilot"][key] = value
            self.assertEqual(reviewed(other)["goal"]["state"], "held")
        altered = dict(readback, review_sha256="f" * 64)
        self.assertIn("checksum", summarize_trial(pilot, altered)["goal"]["reason"])
        print("Matched receipts, known gaps and removal readbacks stayed separate. Wrong run, slot, thread and copied evidence held.")


if __name__ == "__main__":
    unittest.main()
