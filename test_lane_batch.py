"""Five separate numbered lanes, exercised through the Watch CLI."""
from copy import deepcopy
from contextlib import closing
import json
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

from ontrack import digest, encoded
from watch import qualifying_sequence


class LaneBatch(unittest.TestCase):
    def test_step_hold_does_not_stall_independent_lanes(self):
        def lane(name, at, status):
            target = dict(id=f"fixture:{name}", host="local")
            turn = f"fixture:{name}-turn"
            evidence = dict(target=target, at=at, turn=turn)
            return dict(
                lane=name, target=target, decision="active_no_restart",
                checklist=dict(run_id=f"fixture:{name}-run", step=3, action_id=f"{name}-action",
                               prior_steps_ref=f"fixture:{name}-steps-1-2"),
                observation=dict(**target, turn=turn, turn_status="inProgress", chat_status="active",
                                 uncertain_write=False, source_ref=f"fixture:{name}-connector/{at}",
                                 read_at=at),
                proofs=dict(
                    goal=dict(evidence, status="current_written", reviewed_goal=f"{name} goal",
                              goal_ref=f"fixture:{name}-written-goal", stop_criterion="Verified output",
                              ref=f"fixture:{name}-goal/{at}", content="Reviewed written scope"),
                    task=dict(evidence, state="incomplete", ref=f"fixture:{name}-task/{at}",
                              content="Full end state remains open"),
                    work=dict(evidence, action_id=f"{name}-action", status=status,
                              effect="verified" if status == "completed" else "failed",
                              ref=f"fixture:{name}-work/{at}", content=f"{name} item at {at}")))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path, ledger = root / "checkpoint.json", root / "state.sqlite"
            entry = Path(__file__).with_name("watch.py")

            def run(data, check=True, from_reads=False, preflight=False, destination=ledger):
                path.write_text(json.dumps(data))
                result = subprocess.run(
                    [sys.executable, "-B", str(entry), str(path), "--ledger", str(destination),
                     *(["--replay-at", str(data["wake"]["at"])] if data["wake"]["kind"] == "replay" else []),
                     *(["--from-reads"] if from_reads else []),
                     *(["--preflight"] if preflight else [])], check=check, capture_output=True,
                    text=True, timeout=10)
                return json.loads(result.stdout) if check else result

            initial = dict(wake=dict(id="fixture:600", kind="replay", at=600), lanes=[
                lane("ableton", 600, "failed"), lane("ontrack", 600, "completed"),
                lane("parallel_browser", 600, "completed"), lane("local_meenu", 600, "completed"),
                lane("job_bot", 600, "failed")])
            del initial["lanes"][4]["observation"]  # Malformed lane remains isolated.
            first = run(initial)
            self.assertEqual(first["state"], "lane_batch")
            self.assertFalse(first["qualifies"])
            expected = dict(ableton=("held", 3), ontrack=("active_no_restart", 4),
                            parallel_browser=("active_no_restart", 4),
                            local_meenu=("active_no_restart", 4), job_bot=("held", None))
            actual = {row["lane"]: (row["state"], row.get("checklist_step")) for row in first["lanes"]}
            self.assertEqual(actual, expected)
            self.assertEqual(first["lanes"][0]["same_action"], "ableton-action")
            self.assertTrue(all(row["cursor_handoff"] is False for row in first["lanes"]))
            self.assertEqual(run(initial)["original_receipt_sha256"], first["receipt_sha256"])
            print(f"Expected and observed: {actual}; replayed wake held by original receipt.")

            invalid = deepcopy(initial)
            invalid["wake"].update(id="fixture:900", at=900)
            invalid["lanes"][4]["target"] = invalid["lanes"][0]["target"]
            result = run(invalid, check=False)
            self.assertEqual(result.returncode, 2)
            self.assertIn("duplicate lane or exact target", result.stderr)

            later = dict(wake=dict(id="fixture:1200", kind="replay", at=1200), lanes=[
                lane("ableton", 1200, "failed"), lane("ontrack", 1200, "completed"),
                lane("parallel_browser", 1200, "completed"), lane("local_meenu", 1200, "completed"),
                lane("job_bot", 1200, "completed")])
            later["lanes"][0]["checklist"]["step"] = 4
            for row in later["lanes"][1:4]:
                row["checklist"]["step"] = 4
            next_receipt = run(later)
            self.assertEqual((next_receipt["lanes"][0]["state"], next_receipt["lanes"][0]["checklist_step"]),
                             ("held", 3))
            self.assertEqual(next_receipt["lanes"][1]["checklist_step"], 4)
            self.assertEqual(next_receipt["lanes"][2]["checklist_step"], 4)
            self.assertEqual([row["state"] for row in next_receipt["lanes"][1:4]],
                             ["active_no_restart"] * 3)

            handoff = dict(wake=dict(id="fixture:1800", kind="replay", at=1800), lanes=[
                lane(name, 1800, "completed")
                for name in ("ableton", "parallel_browser", "ontrack", "local_meenu", "job_bot")])
            for row in handoff["lanes"]:
                row["checklist"]["run_id"] += "-new"
            for row in handoff["lanes"][:2]:
                del row["decision"]
                row["observation"].update(chat_status="idle", turn_status="completed")
                goal = row["proofs"]["goal"]
                plan = dict(target=row["target"], prior_turn=row["observation"]["turn"],
                            goal=goal["reviewed_goal"], goal_ref=goal["goal_ref"],
                            stop_criterion=goal["stop_criterion"], last_action="inspect",
                            action=dict(id=row["checklist"]["action_id"], mode="offline",
                                        command="fixture:read"),
                            acceptance="Readback", receipt_marker=f'fixture:{row["lane"]}-receipt',
                            expected_output="Verified")
                plan["approval"] = dict(
                    approved=True, key=digest(encoded(plan).encode()), ref="fixture:grant",
                    batch_id="fixture:watch-batch", batch_cutoff_at=2400,
                    **{"from": 1800, "until": 2400})
                row["plan"] = plan
                row["batch"] = dict(id="fixture:watch-batch", cutoff_at=2400, ref="fixture:cutoff")
            result = run(handoff)["lanes"]
            self.assertEqual([row["state"] for row in result],
                             ["recovery_due", "held", "active_no_restart",
                              "active_no_restart", "active_no_restart"])
            self.assertNotIn("recovery_request", result[1])
            print("Two eligible recoveries yielded one proposal; three independent checks advanced.")

            def supervisor(at):
                rows = []
                for name in ("ableton", "parallel_browser", "ontrack", "local_meenu", "job_bot"):
                    row = lane(f"{name}-dot", at, "completed")
                    row["lane"] = name
                    row["checklist"]["run_id"] += f"-dot-{at}"
                    rows.append(row)
                wake = dict(id=f"fixture:dot-{at}", kind="replay", at=at,
                            schedule="fixture:dot-schedule", trigger_ref=f"fixture:trigger/{at}")

                def proof(name, **details):
                    return dict(ref=f"fixture:dot-{name}/{at}", at=at, **details)

                dot = dict(
                    trigger=dict(ref=wake["trigger_ref"], at=at, slot=at, schedule=wake["schedule"]),
                    scope=proof("scope", state="checked",
                                roster={row["lane"]: row["target"] for row in rows}),
                    caffeine=proof("caffeine", pid=321, renewed=True, idle_display=True, idle_system=True),
                    ownership=proof("ownership", state="verified_held", holder="fixture:owner"),
                    actions=proof("actions", records={
                        row["lane"]: dict(target=row["target"], turn=row["observation"]["turn"],
                                          disposition="no_restart", result="Observed worker output",
                                          ref=f'fixture:dot-action-{row["lane"]}/{at}') for row in rows}),
                    prerequisite=proof("prerequisite", gated_lanes=[], finding="No current prerequisites"),
                    report=proof("report", disposition="logged_for_quiet_hours"))
                return dict(wake=wake, lanes=rows, dot=dot)

            for at, change, reason in (
                (2400, lambda d: d.pop("report"), "report evidence is missing"),
                (3000, lambda d: d["caffeine"].update(idle_system=False), "both assertions"),
                (3600, lambda d: d["ownership"].update(state="unknown"), "ownership is unverified"),
                (4200, lambda d: d["actions"]["records"]["ableton"].update(turn="other"), "exact lane ableton"),
            ):
                packet = supervisor(at)
                change(packet["dot"])
                result = run(packet)
                self.assertTrue(all(row["state"] == "active_no_restart" for row in result["lanes"]))
                self.assertFalse(result["dot"]["verified"])
                self.assertIn(reason, result["dot"]["reason"])
            positive = run(supervisor(4800))
            self.assertTrue(positive["dot"]["verified"])
            self.assertEqual(len(positive["dot"]["refs"]), 7)
            self.assertFalse(positive["qualifies"])  # Synthetic replay cannot pass live acceptance.
            print("Dot receipt independently verified; missing report, Caffeine assertion, ownership and wrong-turn holds observed.")

            def build(packet):
                host = socket.gethostname()
                at = packet["wake"]["at"]
                packet["collector_host"] = host
                for row in packet["lanes"]:
                    observed = row["observation"]
                    row["connector_read"] = dict(
                        source="desktop_codex.read_thread", collector_host=host, at=at,
                        ref=observed["source_ref"],
                        thread=dict(id=observed["id"], hostId=observed["host"],
                                    status=dict(type=observed["chat_status"])),
                        latest_turn=dict(id=observed["turn"], status=observed["turn_status"]))
                    row["goal_status_read"] = dict(
                        version=1, source="codex_native_goal", collector_host=host, at=at,
                        ref=f'fixture:goal-status/{row["lane"]}/{at}', target=row["target"],
                        turn=observed["turn"], status="active",
                        objective=row["proofs"]["goal"]["reviewed_goal"],
                        producer=dict(role="worker", tool="get_goal", thread_id=observed["id"],
                                      turn_id=observed["turn"]),
                        observer=dict(role="dot", connector_ref=observed["source_ref"],
                                      turn_id=observed["turn"], at=at,
                                      native_goal=dict(ref=f'fixture:dot-native-goal/{row["lane"]}/{at}',
                                                       at=at, status="active")))
                return packet

            def project(packet):
                path.write_text(json.dumps(packet))
                return json.loads(subprocess.check_output(
                    [sys.executable, "-B", str(entry), str(path), "--build", "--replay-at",
                     str(packet["wake"]["at"])], text=True, timeout=10))

            mixed_input = build(supervisor(5400))
            del mixed_input["lanes"][0]["goal_status_read"]
            mixed_input["lanes"][1]["goal_status_read"]["status"] = "blocked"
            mixed_input["lanes"][1]["goal_status_read"]["observer"]["native_goal"]["status"] = "blocked"
            mixed_input["lanes"][2]["connector_read"]["at"] = 5399
            mixed = run(project(mixed_input))["lanes"]
            self.assertEqual([row["state"] for row in mixed],
                             ["held", "held", "held", "active_no_restart", "active_no_restart"])
            self.assertIn("exact native Goal", mixed[0]["reason"])
            self.assertIn("not Pursuing", mixed[1]["reason"])
            self.assertFalse(mixed[2]["exact_read_verified"])
            # Preflight must leave this slot open so evidence collected later
            # in the same wake can be recorded through the normal intake.
            ready = build(supervisor(6000))
            incomplete = deepcopy(ready)
            del incomplete["lanes"][0]["goal_status_read"]
            del incomplete["dot"]["report"]
            before = ledger.read_bytes()
            review = run(incomplete, preflight=True)
            self.assertEqual((review["mode"], review["state"]), ("read_only_preflight", "preview"))
            self.assertFalse(review["receipt_recorded"] or review["recovery_reserved"])
            self.assertFalse(review["would_qualify"])
            self.assertNotIn("receipt_sha256", review)
            self.assertIn("exact native Goal", review["lanes"][0]["reason"])
            self.assertIn("report evidence is missing", review["dot"]["reason"])
            self.assertEqual(ledger.read_bytes(), before)
            uncreated = root / "no-preview-files" / "preview.sqlite"
            candidate = run(build(handoff), preflight=True, destination=uncreated)
            self.assertEqual([row["state"] for row in candidate["lanes"][:2]],
                             ["recovery_due", "held"])
            self.assertNotIn("recovery_request", candidate["lanes"][0])
            self.assertNotIn("idempotency_key", candidate["lanes"][0])
            self.assertFalse(uncreated.parent.exists())
            # Exercise the scheduled qualification branch with synthetic
            # records, in preview only, so no receipt can enter an audit.
            scheduled_preview = build(supervisor(int(time.time())))
            scheduled_preview["wake"]["kind"] = "dot_scheduled"
            predicted = run(scheduled_preview, preflight=True, destination=uncreated)
            self.assertTrue(predicted["would_qualify"])
            self.assertEqual(predicted["dot"], {"state": "verified", "verified": True})
            self.assertNotIn("receipt_sha256", predicted)
            self.assertFalse(uncreated.parent.exists())
            all_good = run(ready, from_reads=True)
            before = ledger.read_bytes()
            already_saved = run(ready, preflight=True)
            self.assertEqual(already_saved["original_receipt_sha256"], all_good["receipt_sha256"])
            self.assertFalse(already_saved["receipt_recorded"] or already_saved["recovery_reserved"])
            self.assertEqual(ledger.read_bytes(), before)
            print("Preflight held missing Goal/report without consuming the slot, issued no recovery envelope, "
                  "and recognized the later seal without changing the ledger.")
            self.assertTrue(all(row["goal_status"] == "Pursuing" for row in all_good["lanes"]))
            self.assertTrue(all(row["state"] == "active_no_restart" for row in all_good["lanes"]))
            self.assertTrue(all_good["dot"]["verified"])
            self.assertFalse(all_good["qualifies"])
            print("Operator builder: missing Goal, blocked Goal and stale read held only their lanes; five fresh Pursuing reads and Dot verified.")
            wrong_observer = build(supervisor(6300))
            evidence = wrong_observer["lanes"][0]["goal_status_read"]
            evidence["observer"]["connector_ref"] = evidence["ref"]
            observed = run(wrong_observer, from_reads=True)["lanes"]
            self.assertEqual(observed[0]["state"], "held")
            self.assertTrue(all(row["state"] == "active_no_restart" for row in observed[1:]))

            incomplete_native = build(supervisor(6400))
            blocked = incomplete_native["lanes"][0]["goal_status_read"]
            blocked["status"] = "blocked"
            del blocked["observer"]["native_goal"]
            negative = run(incomplete_native, from_reads=True)
            held = negative["lanes"][0]
            self.assertTrue(held["exact_read_verified"])
            self.assertEqual((held["goal_status"], held["state"]), ("unknown", "held"))
            self.assertIn("independent native Goal observation is missing", held["reason"])
            self.assertFalse(held["qualifies"] or negative["qualifies"])
            self.assertTrue(all(row["state"] == "active_no_restart" for row in negative["lanes"][1:]))
            print("Blocked producer and exact Dot turn matched; missing independent native Goal held only that lane.")

            bound_packet = build(supervisor(6450))
            bound_lane = bound_packet["lanes"][0]
            goal_read = bound_lane["goal_status_read"]
            bound_evidence = goal_read["observer"]["native_goal"]
            bound_evidence.update(source="codex_app_server.thread/goal/get",
                                  target=bound_lane["target"], turn=goal_read["turn"],
                                  collector_host=bound_packet["collector_host"], confirmed_at=6450,
                                  objective_sha256=digest(goal_read["objective"].encode()))
            self.assertEqual(run(bound_packet, preflight=True)["lanes"][0]["state"], "active_no_restart")
            for field, bad in (("turn", "fixture:other"), ("objective_sha256", "f" * 64),
                               ("collector_host", "fixture:other-mac"), ("confirmed_at", 6451)):
                with self.subTest(bound_field=field):
                    outside = deepcopy(bound_packet)
                    outside["lanes"][0]["goal_status_read"]["observer"]["native_goal"][field] = bad
                    lane_check, *other_checks = run(outside, preflight=True)["lanes"]
                    self.assertTrue(lane_check["exact_read_verified"])
                    self.assertEqual(lane_check["state"], "held")
                    self.assertIn("independent App Server Goal read did not bind", lane_check["reason"])
                    self.assertTrue(all(row["state"] == "active_no_restart" for row in other_checks))
            print("Turn-bound App Server evidence passed; wrong turn, objective hash, host and future confirmation held.")

            mixed_cloud = build(supervisor(6600))
            bridge = mixed_cloud["lanes"][0]
            bridge["target"]["host"] = "durable"
            bridge_read = bridge["connector_read"]
            bridge_read["source"] = "codex_cloud.read_thread"
            bridge_read["threadId"] = bridge_read.pop("thread")["id"]
            bridge_read["latestTurn"] = bridge_read.pop("latest_turn")
            bridge_read["expected_turn"] = bridge_read["latestTurn"]["id"]
            del bridge["goal_status_read"]
            mixed_cloud["dot"]["actions"]["records"]["ableton"]["result"] = "Cloud Goal unavailable"
            cloud_packet = project(mixed_cloud)
            self.assertNotIn("chat_status", cloud_packet["lanes"][0]["observation"])
            cloud_result = run(mixed_cloud, from_reads=True)["lanes"]
            self.assertEqual([row["state"] for row in cloud_result],
                             ["held"] + ["active_no_restart"] * 4)
            self.assertTrue(cloud_result[0]["exact_read_verified"])
            self.assertEqual(cloud_result[0]["connector_source"], "codex_cloud.read_thread")
            self.assertEqual(cloud_result[0]["goal_status"], "unknown")
            self.assertEqual(cloud_result[0]["turn"], bridge_read["latestTurn"]["id"])
            self.assertEqual(cloud_result[0]["collected_at"], 6600)
            self.assertIn("native Goal unavailable", cloud_result[0]["reason"])
            for index, change in enumerate((
                {"source": "desktop_codex.read_thread"},
                {"threadId": "fixture:wrong-cloud-thread"},
                {"latestTurn": {"id": "fixture:wrong-turn", "status": "inProgress"}},
            )):
                wrong_cloud = deepcopy(mixed_cloud)
                wrong_cloud["wake"]["id"] += f"-wrong-{index}"
                wrong_cloud["lanes"][0]["connector_read"].update(change)
                held = run(wrong_cloud, from_reads=True)["lanes"][0]
                self.assertIn("mismatched supported connector", held["reason"])
                self.assertFalse(held["exact_read_verified"])
            print("Mixed cloud wake: exact Bridge read verified; native Goal held unknown; all four desktop lanes advanced.")

            direct = build(supervisor(7200))
            for row in direct["lanes"]:
                del row["observation"]
                del row["goal_status_read"]
            result = run(direct)
            self.assertTrue(all(row["reason"] == "raw connector export requires --from-reads"
                                for row in result["lanes"]))
            direct["wake"]["id"] += "-projected"
            projected = run(direct, from_reads=True)
            self.assertTrue(all(row["exact_read_verified"] and row["goal_status"] == "unknown"
                                and "exact native Goal read" in row["reason"]
                                for row in projected["lanes"]))
            self.assertFalse(projected["qualifies"])

            # A fresh connector response can still identify only a finished
            # historical turn. Its timestamp cannot freshen the Goal or work.
            historical = build(supervisor(7800))
            unavailable, stale = historical["lanes"][:2]
            for row in (unavailable, stale):
                row["connector_read"]["latest_turn"]["status"] = "completed"
                row["connector_read"]["thread"]["status"]["type"] = "idle"
                row["proofs"]["work"]["at"] = 7200
            del unavailable["goal_status_read"]
            stale["goal_status_read"]["at"] = 7200
            restored = build(supervisor(8400))
            restored["lanes"][0]["connector_read"]["latest_turn"]["id"] += "-resumed"
            resumed = restored["lanes"][0]
            new_turn = resumed["connector_read"]["latest_turn"]["id"]
            resumed["goal_status_read"]["turn"] = new_turn
            resumed["goal_status_read"]["producer"]["turn_id"] = new_turn
            resumed["goal_status_read"]["observer"]["turn_id"] = new_turn
            for proof in resumed["proofs"].values():
                proof["turn"] = new_turn
            restored["dot"]["actions"]["records"]["ableton"]["turn"] = new_turn
            del restored["lanes"][1]["goal_status_read"]

            for packet, expected in (
                (historical, ["held", "held"]),
                (restored, ["active_no_restart", "held"]),
            ):
                receipt = run(packet, from_reads=True)
                saved = root / "sealed.json"
                saved.write_text(json.dumps(receipt))
                view = json.loads(subprocess.check_output(
                    [sys.executable, "-B", str(entry), "--supervised", str(saved),
                     "--observations", str(path)], text=True, timeout=10))
                self.assertEqual(view["receipt_sha256"], receipt["receipt_sha256"])
                self.assertEqual(view["template_roster_source"], "historical_receipt")
                self.assertEqual([row["state"] for row in view["lanes"]],
                                 expected + ["active_no_restart"] * 3)
                self.assertEqual(view["lanes"][0]["turn_status"],
                                 "completed" if packet is historical else "inProgress")
                self.assertEqual(view["lanes"][0]["goal_status"],
                                 "unknown" if packet is historical else "Pursuing")
                self.assertEqual(view["lanes"][1]["goal_status"], "unknown")
                self.assertIn("exact native Goal read", view["lanes"][1]["reason"])
                self.assertEqual(view["lanes"][0]["checklist_step"],
                                 3 if packet is historical else 4)
                self.assertTrue(all(row["recovery"]["stage"] == "status_observed_no_restart"
                                    for row in view["lanes"][:2]))
                self.assertTrue(all(row["connector_read_verified_at_capture"]
                                    for row in view["lanes"]))
                self.assertFalse(receipt["qualifies"])
                self.assertTrue(all("recovery_request" not in row for row in receipt["lanes"]))
                fields = ("lane", "turn", "turn_status", "goal_status", "state", "reason", "checklist_step")
                transitions = [{field: row[field] for field in fields} for row in view["lanes"][:2]]
                print(json.dumps(dict(receipt_sha256=receipt["receipt_sha256"],
                                      slot=packet["wake"]["at"], transitions=transitions),
                                 sort_keys=True))

            roster = {row["lane"]: row["target"] for row in view["lanes"]}
            replacement = dict(id="fixture:replacement-story", host="local")
            roster["ableton"] = replacement
            roster_path = root / "roster.json"
            roster_path.write_text(json.dumps(roster))
            rebased = json.loads(subprocess.check_output(
                [sys.executable, "-B", str(entry), "--supervised", str(saved),
                 "--observations", str(path), "--current-roster", str(roster_path)],
                text=True, timeout=10))
            self.assertEqual(rebased["lanes"], view["lanes"])
            self.assertEqual(rebased["receipt_sha256"], view["receipt_sha256"])
            self.assertEqual(rebased["template_roster_source"], "operator_supplied")
            next_story = rebased["next_wake_template"]["lanes"][0]
            self.assertEqual((next_story["target"], next_story["checklist"]["step"]), (replacement, 3))
            self.assertIsNone(next_story["connector_read"])
            self.assertIsNone(next_story["goal_status_read"])
            self.assertEqual(rebased["next_wake_template"]["lanes"][1:],
                             view["next_wake_template"]["lanes"][1:])

    def test_audit_requires_the_same_five_lanes(self):
        def seal(item):
            item.pop("receipt_sha256", None)
            item["receipt_sha256"] = digest(encoded(item).encode())

        def row(at):
            result = dict(state="lane_batch", qualifies=True,
                        checked_at=at + 2, builder=dict(built_at=at + 2, host="fixture:mac"),
                        wake=dict(id=f"fixture:{at}", trigger_ref=f"fixture:{at}", kind="dot_scheduled",
                                  schedule="fixture:schedule", at=at),
                        dot=dict(verified=True),
                        lanes=[dict(lane=str(i), target=dict(id=f"fixture:{i}", host="local"),
                                    qualifies=True, exact_read_verified=True,
                                    collected_at=at + 1,
                                    state="active_no_restart") for i in range(5)])
            seal(result["dot"])
            seal(result)
            return result
        batches = [row(at) for at in (1800, 1200, 600)]

        def scan():
            return qualifying_sequence([("fixture:schedule", at, json.dumps(batch))
                                        for at, batch in zip((1800, 1200, 600), batches)])

        self.assertTrue(scan())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger, roster_path = root / "watch.sqlite", root / "roster.json"
            with closing(sqlite3.connect(ledger)) as db, db:
                db.execute("CREATE TABLE watch_wakes (kind TEXT, schedule TEXT, at INTEGER, receipt TEXT)")
                db.executemany("INSERT INTO watch_wakes VALUES (?,?,?,?)", [
                    ("dot_scheduled", batch["wake"]["schedule"], batch["wake"]["at"], encoded(batch))
                    for batch in batches])
            roster = {lane["lane"]: lane["target"] for lane in batches[0]["lanes"]}
            command = [sys.executable, "-B", str(Path(__file__).with_name("watch.py")), "--audit",
                       "--ledger", str(ledger), "--current-roster", str(roster_path)]
            roster_path.write_text(encoded(roster))
            matching = json.loads(subprocess.check_output(command, text=True, timeout=10))
            self.assertTrue(matching["three_consecutive"])
            self.assertTrue(all(row["matches"] for row in matching["current_roster_matches"]))
            roster["0"] = dict(id="fixture:new-story", host="local")
            roster_path.write_text(encoded(roster))
            changed = json.loads(subprocess.check_output(command, text=True, timeout=10))
            self.assertFalse(changed["three_consecutive"])
            self.assertFalse(any(row["matches"] for row in changed["current_roster_matches"]))
            self.assertEqual(changed["receipts"], matching["receipts"])
        for bad_time in (1199, 1203, None):
            batches[1]["lanes"][0]["collected_at"] = bad_time
            seal(batches[1])
            self.assertFalse(scan())
        batches[1]["lanes"][0]["collected_at"] = 1201
        batches[1]["builder"]["built_at"] = 1203
        seal(batches[1])
        self.assertFalse(scan())
        batches[1]["builder"]["built_at"] = 1202
        seal(batches[1])
        self.assertTrue(scan())
        batches[0]["dot"]["reason"] = "changed"
        seal(batches[0])  # A valid outer seal cannot hide an invalid Dot seal.
        self.assertFalse(scan())
        del batches[0]["dot"]["reason"]
        seal(batches[0])
        self.assertTrue(scan())
        batches[0]["dot"]["verified"] = False
        seal(batches[0]["dot"])
        seal(batches[0])
        self.assertFalse(scan())
        batches[0]["dot"]["verified"] = True
        seal(batches[0]["dot"])
        seal(batches[0])
        batches[1]["lanes"][0]["target"]["id"] = "fixture:replacement"
        seal(batches[1])
        self.assertFalse(scan())
