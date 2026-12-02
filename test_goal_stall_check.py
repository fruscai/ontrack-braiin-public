"""Test exact, read-only Goal classification through disposable observations."""
from copy import deepcopy
import unittest
from unittest.mock import Mock

from goal_stall_check import check
from ontrack import digest


class GoalStallCheck(unittest.TestCase):
    def test_approved_interval_exact_source_and_progress_states(self):
        target = dict(id="fixture:thread", host="local")
        objective = "Reach the fixture end state."
        scope = {"version": 1, "read_only": True, "approved": True, "approval_ref": "fixture:approval",
                 "target": target, "objective_sha256": digest(objective.encode()),
                 "from": 100, "until": 1200, "owner_paused": False, "stall_after_seconds": 60}
        goal = dict(state="native_goal_read", goal_status="active", goal_objective=objective,
                    target=target, thread_status="idle",
                    latest_turn=dict(id="fixture:turn", status="completed", completedAt=540),
                    native_identity=dict(created_at=230, updated_at=500, tokens_used=73, time_used_seconds=12),
                    observer_evidence=dict(target=target, source="codex_app_server.thread/goal/get",
                        turn="fixture:turn", status="active", ref="fixture:source", at=600,
                        confirmed_at=600, objective_sha256=scope["objective_sha256"]))
        observer = Mock(return_value=goal)

        def read(*, now=600, **updates):
            result = check(dict(scope, **updates), observe=observer, clock=lambda: now)
            self.assertFalse(result["recovery_authorized"])
            return result["state"]

        self.assertEqual(read(owner_paused=True), "owner_paused")
        self.assertEqual(read(now=1200), "scope_closed")
        observer.assert_not_called()
        stalled = check(scope, observe=observer, clock=lambda: 600)
        self.assertEqual(stalled["state"], "stall_candidate")
        self.assertEqual(stalled["native_identity"], goal["native_identity"])
        self.assertNotIn("goal_objective", stalled)
        self.assertFalse(stalled["recovery_authorized"])
        observer.assert_called_once_with(target["id"], "local", discover_turn=True)
        self.assertEqual(read(stall_after_seconds=61), "idle_within_window")
        inflight = deepcopy(goal)
        inflight["thread_status"] = "active"
        inflight["latest_turn"]["status"] = "inProgress"
        observer.return_value = inflight
        self.assertEqual(read(), "turn_active")
        changed = deepcopy(goal)
        changed["goal_objective"] = "Another approval."
        observer.return_value = changed
        self.assertEqual(read(), "goal_changed")
        failed = deepcopy(goal)
        failed["latest_turn"]["completedAt"] = 601
        observer.return_value = failed
        self.assertEqual(read(), "source_held")
        observer.return_value = dict(state="method_present_transport_missing", reason="Fixture unavailable")
        self.assertEqual(read(), "source_held")
        print("An exact idle turn crossed the stall interval; paused, expired, changed and missing-source cases held.")


if __name__ == "__main__":
    unittest.main()
