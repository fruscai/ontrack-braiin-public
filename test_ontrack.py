"""Acceptance tests through the CLI, with disposable SQLite state and owned inputs."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent
FIXTURES = ROOT / "fixtures"
THREAD = "fixture:wow-live-chat-assist"
PIN = (FIXTURES / "registry.sha256").read_text().strip()


class Acceptance(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.evidence = self.root / "evidence.json"
        self.permission = self.root / "permission.json"
        self.state = self.root / "state"
        self.character_select = json.loads((FIXTURES / "wow-character-select.json").read_text())[THREAD]
        self.row = self.in_world()
        self.write_evidence()
        validated = json.loads(self.cli("validate", check=True).stdout)["goals"][0]
        self.grant = dict(thread=THREAD, goal_sha256=validated["goal_sha256"],
                          route="same_thread", action="guide_enchanting", allowed=True,
                          owner_reference="fixture:explicit-guidance-grant", granted_at=590, expires_at=1800)
        self.write_permission()

    def in_world(self):
        row = deepcopy(self.character_select)
        row.update(reference="fixture:profession-panel/600", proof_kind="in_world_profession_panel")
        row["prerequisites"]["player_in_world"] = True
        row["auxiliary"]["screen"] = "in_world"
        return row

    def write_evidence(self):
        self.evidence.write_text(json.dumps({THREAD: self.row}))

    def write_permission(self):
        self.permission.write_text(json.dumps({THREAD: self.grant}))

    def cli(self, *args, check=False, pin=PIN, registry=None):
        command = [sys.executable, str(ROOT / "ontrack.py"), "--registry-sha256", pin]
        if registry:
            command += ["--registry", str(registry)]
        return subprocess.run(command + list(args), capture_output=True, text=True, check=check, timeout=25)

    def invoke(self, at=600, *, fixture=False, mode="normal", non_delivery=None,
               pin=PIN, registry=None):
        args = ["tick", "--at", str(at), "--evidence", str(self.evidence),
                "--permissions", str(self.permission)]
        if fixture:
            args += ["--fixture-state", str(self.state), "--fixture-mode", mode]
        if non_delivery:
            args += ["--fixture-non-delivery", str(non_delivery)]
        return self.cli(*args, pin=pin, registry=registry)

    def tick(self, at=600, **options):
        run = self.invoke(at, **options)
        self.assertEqual(run.returncode, 0, run.stderr)
        output = json.loads(run.stdout)
        self.assertFalse(output["live_dispatch"])
        self.assertEqual(len(output["decisions"]), 1)
        return output["decisions"][0]

    def sends(self):
        with closing(sqlite3.connect(self.state / "fixture-inbox.sqlite")) as db:
            return db.execute("SELECT COUNT(*) FROM inbox").fetchone()[0]

    def retry_fixture(self, mode="no_receipt"):
        original = self.tick(fixture=True, mode=mode)["delivery"]["key"]
        self.row.update(owner_at=680, owner_reference="fixture:retry-owner/680")
        self.measure(130, 700)
        self.grant.update(retry_of=original, owner_direction=self.row["owner_reference"],
                          granted_at=690)
        self.write_permission()
        receipt = dict(attempt_key=original, thread=THREAD, route=self.grant["route"],
                       action=self.grant["action"], goal_sha256=self.grant["goal_sha256"],
                       observed_at=695, outcome="verified_not_applied",
                       source_kind="fixture_recipient_final", reference="fixture:negative-receipt/695")
        path = self.root / "negative.json"
        path.write_text(json.dumps({original: receipt}))
        return original, receipt, path

    def test_one_verified_retry_across_overlap_and_restart(self):
        original, receipt, path = self.retry_fixture()
        with ThreadPoolExecutor(max_workers=5) as pool:
            results = list(pool.map(lambda _: self.tick(700, fixture=True, non_delivery=path), range(5)))
        retry_keys = {row["delivery"]["key"] for row in results}
        self.assertEqual(len(retry_keys), 1)
        retry, = retry_keys
        self.assertNotEqual(retry, original)
        self.assertTrue(all(row["delivery"]["retry_of"] == original for row in results))
        self.assertEqual(self.sends(), 1)
        self.measure(135, 800)
        replay = self.tick(800, fixture=True, non_delivery=path)["delivery"]
        self.assertEqual((replay["key"], replay["status"]), (retry, "recovered"))
        self.assertEqual(self.tick(800, fixture=True)["delivery"]["key"], retry)
        with closing(sqlite3.connect(self.state / "supervisor.sqlite")) as db:
            claims = db.execute("SELECT original_key, retry_key, evidence FROM retry_claims").fetchall()
            self.assertEqual(claims, [(original, retry, json.dumps(receipt, sort_keys=True, separators=(",", ":")))])
            self.assertEqual(dict(db.execute("SELECT key, status FROM attempts")),
                             {original: "not_delivered", retry: "recovered"})
        self.assertEqual(self.sends(), 1)
        print("Expected one linked retry and one recipient row; observed one of each after overlap and restart.")

    def test_retry_holds_ambiguous_stale_denied_and_older_owner_inputs(self):
        original, receipt, path = self.retry_fixture()
        for changes in ({"outcome": "uncertain"}, {"outcome": "denied"},
                        {"attempt_key": "other"}, {"thread": "fixture:other"}, {"action": "other"},
                        {"goal_sha256": "old"}, {"route": "other"},
                        {"reference": self.row["reference"]}, {"observed_at": 600},
                        {"source_kind": "review_draft"}, {"observed_at": 701}):
            with self.subTest(changes=changes):
                path.write_text(json.dumps({original: dict(receipt, **changes)}))
                self.assertEqual(self.tick(700, fixture=True, non_delivery=path)["delivery"]["status"], "pending")
        path.write_text(json.dumps({original: receipt}))
        grant = self.grant.copy()
        self.grant["allowed"] = False
        self.write_permission()
        self.assertEqual(self.tick(700, fixture=True, non_delivery=path)["state"], "gated")
        self.grant = grant
        self.write_permission()
        self.row.update(tool="denied", denial="fixture:tool-denied")
        self.write_evidence()
        self.assertEqual(self.tick(700, fixture=True, non_delivery=path)["state"], "gated")
        earlier = dict(self.row, tool="available")
        self.row.update(owner_state="paused", owner_at=710, owner_reference="fixture:pause/710")
        self.measure(130, 720)
        self.assertEqual(self.tick(720, fixture=True, non_delivery=path)["state"], "paused")
        self.row = earlier
        self.measure(130, 730)
        self.assertEqual(self.tick(730, fixture=True, non_delivery=path)["delivery"]["status"], "pending")
        self.assertEqual(self.tick(1400, fixture=True, non_delivery=path)["state"], "unverified")
        self.assertEqual(self.sends(), 0)
        with closing(sqlite3.connect(self.state / "supervisor.sqlite")) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM retry_claims").fetchone()[0], 0)
        print("Expected zero reservations and admissions under hold conditions; observed zero of both.")

    def test_pending_retry_cannot_spawn_another_retry(self):
        original, receipt, path = self.retry_fixture()
        first = self.tick(700, fixture=True, mode="no_receipt", non_delivery=path)["delivery"]
        self.assertEqual((first["status"], first["retry_of"]), ("pending", original))
        retry = first["key"]
        self.measure(130, 800)
        self.grant.update(retry_of=retry, granted_at=790)
        self.write_permission()
        path.write_text(json.dumps({retry: dict(receipt, attempt_key=retry, observed_at=795)}))
        replay = self.tick(800, fixture=True, non_delivery=path)["delivery"]
        self.assertEqual((replay["key"], replay["status"]), (retry, "pending"))
        with closing(sqlite3.connect(self.state / "supervisor.sqlite")) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM retry_claims").fetchone()[0], 1)
        self.assertEqual(self.sends(), 0)
        print("Expected pending retry to hold without re-reservation; observed one existing reservation.")

    def measure(self, value, at):
        self.row.update(observed_at=at, reference=f"fixture:profession-panel/{at}")
        self.row["measurements"]["Enchanting"] = value
        self.write_evidence()

    def test_character_select_and_failed_mute(self):
        self.row = deepcopy(self.character_select)
        self.write_evidence()
        result = self.tick(fixture=True)
        self.assertEqual(result["state"], "gated")
        self.assertEqual(result["observed_values"]["Enchanting"], 130)
        self.assertEqual(result["end_state"]["Enchanting"], 140)
        self.assertEqual(result["auxiliary"]["mute"], "failed")
        self.assertIn("Player enters the world", result["missing"][0])
        self.assertNotIn("handoff", result)
        self.assertEqual(self.sends(), 0)
        self.row = self.in_world()
        self.write_evidence()
        result = self.tick()
        self.assertEqual(result["state"], "solvable")
        self.assertIn("Enchanting ≥ 140", result["handoff"])
        self.assertIn("Tailoring ≥ 130", result["handoff"])
        self.assertIn("next permitted Enchanting step", result["handoff"])

    def test_owner_pause_overrides_finish_and_permission(self):
        self.row.update(owner_state="paused", owner_reference="fixture:owner-pause")
        self.measure(140, 600)
        self.assertEqual(self.tick(fixture=True)["state"], "paused")
        self.assertEqual(self.sends(), 0)

    def test_unverified_missing_stale_future_or_unknown(self):
        self.evidence.unlink()
        self.assertEqual(self.tick()["state"], "unverified")
        self.write_evidence()
        for at in (599, 1201):
            self.assertEqual(self.tick(at)["state"], "unverified")
        for field in ("cursor", "access", "tool"):
            self.row = self.in_world()
            self.row[field] = "unknown"
            self.write_evidence()
            self.assertEqual(self.tick(fixture=True)["state"], "unverified")
        self.assertEqual(self.sends(), 0)

    def test_denial_and_scoped_permission(self):
        self.row.update(tool="denied", denial="Direct owner permission required in acting thread")
        self.write_evidence()
        result = self.tick(fixture=True)
        self.assertEqual(result["state"], "gated")
        self.assertEqual(result["reason"], self.row["denial"])
        self.assertEqual(self.sends(), 0)
        self.row = self.in_world()
        self.write_evidence()
        self.permission.unlink()
        self.assertEqual(self.tick()["state"], "gated")
        original = self.grant.copy()
        for change in (dict(thread="fixture:other"), dict(goal_sha256="old"),
                       dict(action="launch"), dict(expires_at=600)):
            self.grant = dict(original, **change)
            self.write_permission()
            self.assertEqual(self.tick(fixture=True)["reason"], "explicit scoped permission required")
        self.assertEqual(self.sends(), 0)

    def test_end_state_and_measured_progress(self):
        self.measure(140, 600)
        self.row["proof_kind"] = "launch"
        self.write_evidence()
        self.assertEqual(self.tick()["state"], "unverified")
        self.row["proof_kind"] = "in_world_profession_panel"
        self.assertEqual(self.tick()["state"], "unverified")
        self.write_evidence()
        self.assertEqual(self.tick()["state"], "complete")
        self.row["auxiliary"]["screen"] = "character_select"
        self.write_evidence()
        self.assertEqual(self.tick()["state"], "unverified")
        self.row["auxiliary"]["screen"] = "in_world"
        self.row["lane"] = "working"
        self.row["previous"] = self.in_world()
        self.measure(135, 700)
        self.assertEqual(self.tick(700)["state"], "progressing")
        self.row["previous"]["measurements"]["Enchanting"] = 135
        self.write_evidence()
        self.assertEqual(self.tick(700)["state"], "unverified")

    def test_overlapping_and_duplicate_ticks(self):
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: self.tick(fixture=True), range(6)))
        self.assertEqual(len({item["delivery"]["key"] for item in results}), 1)
        self.assertEqual(self.sends(), 1)
        self.assertEqual(self.tick(fixture=True)["delivery"]["status"], "delivered")
        self.assertEqual(self.sends(), 1)

    def test_roster_reports_missing_and_rejects_wrong_thread_evidence(self):
        registry = self.root / "registry.json"
        source = self.root / "wow-source.md"
        source.write_bytes((FIXTURES / source.name).read_bytes())
        data = json.loads((FIXTURES / "registry.json").read_bytes())
        second = "fixture:second-chat"
        data["goals"].append(dict(data["goals"][0], thread=second))
        registry.write_text(json.dumps(data))
        pin = hashlib.sha256(registry.read_bytes()).hexdigest()
        self.row["thread"] = second
        self.write_evidence()
        output = self.cli("tick", "--at", "600", "--evidence", str(self.evidence),
                          pin=pin, registry=registry, check=True)
        rows = json.loads(output.stdout)["decisions"]
        self.assertEqual([(row["thread"], row["state"]) for row in rows],
                         [(THREAD, "unverified"), (second, "unverified")])

    def test_restart_after_accept_and_independent_recovery(self):
        self.assertEqual(self.invoke(fixture=True, mode="crash_after_accept").returncode, 73)
        with closing(sqlite3.connect(self.state / "supervisor.sqlite")) as db:
            self.assertEqual(db.execute("SELECT status FROM attempts").fetchone()[0], "pending")
        result = self.tick(650, fixture=True)
        self.assertEqual(result["delivery"]["status"], "delivered")
        self.measure(130, 700)
        self.assertEqual(self.tick(700, fixture=True)["delivery"]["status"], "delivered")
        self.measure(135, 800)
        recovery = self.tick(800, fixture=True)["delivery"]
        self.assertEqual(recovery["status"], "recovered")
        self.assertEqual(recovery["previous"]["Enchanting"], 130)
        self.assertEqual(recovery["measured"]["Enchanting"], 135)
        self.assertEqual(self.tick(800, fixture=True)["delivery"]["status"], "recovered")
        self.assertEqual(self.sends(), 1)

    def test_new_owner_instruction_preserves_completed_worker_receipt(self):
        original = self.tick(fixture=True)["delivery"]["key"]
        self.row["lane"] = "idle"
        self.measure(140, 700)
        finished = self.tick(700, fixture=True)
        self.assertEqual((finished["state"], finished["delivery"]["status"]), ("complete", "recovered"))

        def prior_receipts():
            with closing(sqlite3.connect(self.state / "supervisor.sqlite")) as ledger:
                attempt = ledger.execute("SELECT * FROM attempts WHERE key=?", (original,)).fetchone()
            with closing(sqlite3.connect(self.state / "fixture-inbox.sqlite")) as inbox:
                receipt = inbox.execute("SELECT * FROM inbox WHERE key=?", (original,)).fetchone()
            return attempt, receipt

        before = prior_receipts()
        self.assertTrue(all(before))
        registry = self.root / "registry-v2.json"
        excerpt = "Owner directs a new pass to reach Enchanting 145 after the verified 140 pass."
        source = self.root / "fixture-owner-v2.md"
        source.write_text(excerpt + "\n")
        updated = json.loads((FIXTURES / "registry.json").read_text())
        goal = updated["goals"][0]
        goal.update(version=2, end_state={"Tailoring": 130, "Enchanting": 145},
                    source=dict(file=source.name, reference="fixture:owner-new-pass/790",
                                excerpt=excerpt, sha256=hashlib.sha256(source.read_bytes()).hexdigest()))
        registry.write_text(json.dumps(updated))
        pin = hashlib.sha256(registry.read_bytes()).hexdigest()
        validated = self.cli("validate", pin=pin, registry=registry, check=True)
        new_lock = json.loads(validated.stdout)["goals"][0]["goal_sha256"]
        options = dict(fixture=True, pin=pin, registry=registry)

        # A finished worker pass and a new owner directive arrive together.
        # Fresh panel proof still shows only the earlier target.
        self.row.update(owner_at=790, owner_reference="fixture:owner-new-pass/790")
        self.measure(140, 800)
        self.assertEqual(self.tick(800, **options)["state"], "unverified")
        self.assertEqual(self.sends(), 1)
        self.row.update(lane="stalled", incident="fixture:owner-pass-v2",
                        failed_attempt="The prior worker finished at 140 before the new instruction.")
        self.write_evidence()
        held = self.tick(800, **options)
        self.assertEqual(held["state"], "gated")
        self.assertEqual(held["permission_needed"]["goal_sha256"], new_lock)
        self.assertEqual(self.sends(), 1)

        self.grant.update(goal_sha256=new_lock, granted_at=795,
                          owner_reference="fixture:new-pass-grant/795")
        self.write_permission()
        with ThreadPoolExecutor(max_workers=4) as pool:
            decisions = list(pool.map(lambda _: self.tick(800, **options), range(4)))
        keys = {decision["delivery"]["key"] for decision in decisions}
        self.assertEqual(len(keys), 1)
        self.assertNotIn(original, keys)
        self.assertTrue(all(decision["state"] == "solvable" for decision in decisions))
        self.assertIn("Enchanting ≥ 145", decisions[0]["handoff"])
        self.assertEqual(self.sends(), 2)
        self.assertEqual(prior_receipts(), before)
        print("Expected/observed: old pass complete; old grant held; one new dispatch; prior receipt unchanged.")

    def test_missed_wake_owner_pause_and_recovery_receipt_replay(self):
        original = deepcopy(self.row)
        self.assertEqual(self.invoke(fixture=True, mode="crash_after_accept").returncode, 73)
        with closing(sqlite3.connect(self.state / "supervisor.sqlite")) as db:
            key, status = db.execute("SELECT key, status FROM attempts").fetchone()
        self.assertEqual(status, "pending")

        def compare(tick, expected):
            decision = self.tick(tick, fixture=True)
            actual = (decision["state"], decision.get("delivery", {}).get("status"))
            print(f"{tick}: expected {expected}; observed {actual}")
            self.assertEqual(actual, expected)
            if "delivery" in decision:
                self.assertEqual(decision["delivery"]["key"], key)
            return decision

        # The owner pauses at 900. A worker reports a finish at 1000, but the
        # scheduler misses 1200. The restarted process first sees both at 1800.
        worker_finish = dict(original, observed_at=1000, reference="fixture:worker-finish/1000",
                             lane="idle", measurements={"Tailoring": 130, "Enchanting": 140})
        self.row = dict(worker_finish, observed_at=1800, reference="fixture:pause-read/1800",
                        owner_state="paused", owner_reference="fixture:owner-pause/900",
                        worker_finish=worker_finish)
        self.write_evidence()
        paused = compare(1800, ("paused", "delivered"))
        self.assertEqual(paused["reason"], "fixture:owner-pause/900")
        self.assertNotIn("handoff", paused)
        self.assertNotIn("measured", paused["delivery"])

        self.row = worker_finish
        self.write_evidence()
        delayed = compare(1200, ("unverified", None))
        self.assertIn("conflicts with ledger", delayed["reason"])
        stale = compare(2400, ("unverified", "delivered"))
        self.assertIn("stale", stale["reason"])
        self.assertNotIn("handoff", stale)

        self.row = dict(original, owner_reference="fixture:explicit-resume/2900")
        self.grant.update(granted_at=2900, expires_at=4200,
                          owner_reference="fixture:new-grant/2900")
        self.write_permission()
        self.measure(135, 3000)
        recovered = compare(3000, ("solvable", "recovered"))
        self.assertEqual(recovered["delivery"]["measured"]["Enchanting"], 135)
        compare(3600, ("solvable", "recovered"))
        self.assertEqual(self.sends(), 1)
        with closing(sqlite3.connect(self.state / "supervisor.sqlite")) as db:
            self.assertEqual(db.execute("SELECT key, status FROM attempts").fetchall(),
                             [(key, "recovered")])

    def test_unresolved_delivery_blocks_changed_incident(self):
        for mode in ("wrong_thread", "no_receipt"):
            with self.subTest(mode=mode):
                self.state = self.root / mode
                status = "readback_mismatch" if mode == "wrong_thread" else "pending"
                self.row = self.in_world()
                self.write_evidence()
                result = self.tick(fixture=True, mode=mode)
                self.assertEqual(result["delivery"]["status"], status)
                self.row["incident"] = "new-label-for-same-stall"
                self.measure(135, 700)
                later = self.tick(700, fixture=True)
                self.assertEqual(later["delivery"]["key"], result["delivery"]["key"])
                self.assertEqual(later["delivery"]["status"], status)
                self.assertEqual(self.sends(), int(mode == "wrong_thread"))

    def test_registry_pin_source_and_version_history(self):
        registry = self.root / "registry.json"
        source = self.root / "wow-source.md"
        source.write_bytes((FIXTURES / source.name).read_bytes())
        registry.write_bytes((FIXTURES / "registry.json").read_bytes())
        self.cli("validate", registry=registry, check=True)
        source.write_text("changed source")
        self.assertEqual(self.cli("validate", registry=registry).returncode, 2)
        source.write_bytes((FIXTURES / source.name).read_bytes())
        self.tick(fixture=True)
        data = json.loads(registry.read_text())
        data["goals"][0]["end_state"]["Enchanting"] = 130
        registry.write_text(json.dumps(data))
        self.assertEqual(self.cli("validate", registry=registry).returncode, 2)
        new_pin = hashlib.sha256(registry.read_bytes()).hexdigest()
        output = self.cli("tick", "--at", "600", "--evidence", str(self.evidence),
                          "--fixture-state", str(self.state), pin=new_pin, registry=registry, check=True)
        self.assertEqual(json.loads(output.stdout)["decisions"][0]["state"], "unverified")
        self.assertEqual(self.sends(), 1)


if __name__ == "__main__":
    unittest.main()
