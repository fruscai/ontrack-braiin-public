"""Exercise exact recovery summaries through the actual CLI and temp ledger."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest

from ontrack import digest, encoded


class RecoveryReadback(unittest.TestCase):
    def test_status_attempt_and_independent_progress(self):
        target = dict(id="fixture:exact-lane", host="local")
        prior, successor = "fixture:prior", "fixture:successor"
        action = dict(id="verify-output", mode="offline", command="fixture:approved-check")
        acceptance, marker = "exact fixture artifact", "fixture:unique-output"
        plan = dict(target=target, prior_turn=prior, goal="Verified export", goal_ref="fixture:written",
                    stop_criterion="Independent output", last_action="inspect", action=action,
                    acceptance=acceptance, receipt_marker=marker, expected_output="approved proof")
        key = digest(encoded(plan).encode())
        plan["approval"] = dict(approved=True, ref="fixture:grant", key=key,
                                batch_id="fixture:batch", batch_cutoff_at=1500,
                                **{"from": 600, "until": 1500})
        batch = dict(id="fixture:batch", cutoff_at=1500, ref="fixture:cutoff")
        dispatch = dict(target=target, prior_turn=prior, new_turn=successor, key=key,
                        visible=True, at=650, ref="fixture:visible-send")

        def packet(at, turn):
            basis = dict(target=target, turn=turn, at=at)
            return dict(wake=dict(id=f"fixture:wake/{at}", kind="replay", at=at), target=target,
                        observation=dict(**target, turn=turn, read_at=at, chat_status="idle",
                                         turn_status="completed", source_ref=f"fixture:connector/{at}",
                                         uncertain_write=False),
                        proofs=dict(goal=dict(basis, ref=f"fixture:goal/{at}", content="Reviewed goal",
                                              reviewed_goal=plan["goal"], stop_criterion=plan["stop_criterion"],
                                              goal_ref=plan["goal_ref"], status="current_written"),
                                    task=dict(basis, ref=f"fixture:task/{at}", state="incomplete",
                                              content="Full goal still open")))

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source, ledger, output = (root / x for x in ("wake.json", "watch.sqlite", "proof.json"))
            cli = [sys.executable, "-B", str(Path(__file__).with_name("watch.py"))]

            def run(data, *, from_reads=False):
                source.write_text(json.dumps(data))
                return json.loads(subprocess.check_output(
                    [*cli, str(source), "--ledger", str(ledger), "--replay-at",
                     str(data["wake"]["at"]), *(["--from-reads"] if from_reads else [])],
                    text=True, timeout=10))

            for at in (500, 510):
                blocked = packet(at, prior)
                blocked.update(decision="gated_no_restart",
                               checklist=dict(run_id="fixture:run", step=3, action_id=action["id"],
                                              prior_steps_ref="fixture:steps"))
                basis = dict(target=target, turn=prior, at=at)
                blocked["proofs"].update(
                    blocker=dict(basis, ref=f"fixture:blocker/{at}", id="display", action_id=action["id"],
                                 content="The same display is still unavailable"),
                    alternate=dict(basis, ref=f"fixture:alternate/{at}", action_id="read-cache",
                                   disposition="unavailable", content="No independent output read"))
                verdict = run(blocked)
                self.assertEqual(verdict["state"], "gated_no_restart" if at == 500 else "held")
                self.assertEqual(verdict["recovery"]["stage"], "status_observed_no_restart")
                self.assertEqual(verdict["checklist_step"], 3)
                self.assertTrue(verdict["recovery"]["missing_proof"])

            due = run(dict(packet(600, prior), plan=plan, batch=batch))
            self.assertEqual(due["state"], "recovery_due")
            self.assertEqual(due["recovery"]["stage"], "status_observed_no_restart")
            attempts = [
                (700, None, "acknowledged only"),
                (800, {"at": 650}, "stale command evidence"),
                (900, {"target": dict(id="fixture:wrong", host="local")}, "wrong target"),
                (1000, {}, "artifact from before dispatch"),
                (1050, {}, "completed successor and artifact, no native Goal read"),
                (1075, {}, "completed successor and artifact, wrong native Goal thread"),
                (1100, {}, "verified successor, artifact and exact native Goal read"),
            ]
            forwarded = dict(key=key, marker=marker, acceptance=acceptance, passed=True,
                             source="offline_fixture", output="approved proof",
                             output_sha256=digest(b"approved proof"))
            for at, overrides, description in attempts:
                case = dict(packet(at, successor), plan=plan, batch=batch, dispatch=dispatch)
                if overrides is not None:
                    case["proofs"]["command"] = dict(
                        dict(target=target, turn=successor, at=at, ref=f"fixture:work/{at}",
                             content="Approved command ran", status="completed",
                             marker=marker, command=action["command"]), **overrides)
                if at >= 1000:
                    case["receipt"] = str(output)
                    if at in (1000, 1050):
                        output.write_text(json.dumps(forwarded))
                        created = 649 if at == 1000 else 1040
                        os.utime(output, (created, created))
                if at >= 1050:
                    host = socket.gethostname()
                    ref = f"fixture:connector/{at}"
                    case.update(lane="subject", checklist=dict(
                        run_id="fixture:native-recovery", step=3, action_id=action["id"],
                        prior_steps_ref="fixture:steps"), connector_read=dict(
                        source="desktop_codex.read_thread", collector_host=host, at=at, ref=ref,
                        thread=dict(id=target["id"], hostId=target["host"], status=dict(type="idle")),
                        latest_turn=dict(id=successor, status="completed")))
                    if at != 1050:
                        goal_target = target if at == 1100 else dict(target, id="fixture:other-thread")
                        case["goal_status_read"] = dict(
                            version=1, source="codex_native_goal", collector_host=host, at=at,
                            ref=f"fixture:native-goal/{at}", target=goal_target, turn=successor,
                            status="active", objective=plan["goal"],
                            producer=dict(role="worker", tool="get_goal", thread_id=goal_target["id"],
                                          turn_id=successor),
                            observer=dict(role="dot", connector_ref=ref, turn_id=successor, at=at,
                                          native_goal=dict(ref=f"fixture:independent-goal/{at}",
                                                           at=at, status="active")))
                    fillers = [dict(lane=f"unused-{i}", target=dict(id=f"fixture:unused-{i}", host="local"))
                               for i in range(4)]
                    packet_wake = case.pop("wake")
                    batch_receipt = run(dict(wake=packet_wake, collector_host=host,
                                             lanes=[case, *fillers]), from_reads=True)
                    result = batch_receipt["lanes"][0]
                    self.assertFalse(batch_receipt["qualifies"])
                    self.assertTrue(result["exact_read_verified"])
                    self.assertEqual(result["goal_status"], "Pursuing" if at == 1100 else "unknown")
                    self.assertNotIn("recovery_request", result)
                    if at != 1100:
                        self.assertIn("exact native Goal read", result["reason"])
                else:
                    result = run(case)
                stage = result["recovery"]["stage"]
                self.assertEqual(stage, "restart_progress_verified" if at == 1100
                                 else "restart_attempted_unproven")
                expected = ("recovery_verified" if at == 1100 else "held" if at >= 1050
                            else "failed_checkpoint")
                self.assertEqual(result["state"], expected)
                self.assertTrue(result["recovery"]["next_action"])
                self.assertEqual(result["recovery"]["missing_proof"], None if at == 1100 else result["reason"])
                print(f"{description}: {stage} ({result['reason']})")
