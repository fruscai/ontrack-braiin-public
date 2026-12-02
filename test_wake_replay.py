"""Synthetic metadata and partial-receipt replay across five CLI processes."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent
FIXTURES = ROOT / "fixtures"


class WakeReplay(unittest.TestCase):
    def test_partial_receipt_and_identity_survive_successive_wakes(self):
        # No native capture with both approved metadata and receipt bodies was available.
        # These are fictional observations using the existing owned WoW fixture.
        source = json.loads((FIXTURES / "wow-character-select.json").read_text())
        thread, row = next(iter(source.items()))
        row.update(proof_kind="in_world_profession_panel", reference="fixture:replay/600")
        row["auxiliary"]["screen"] = "in_world"
        row["prerequisites"]["player_in_world"] = True
        pin = (FIXTURES / "registry.sha256").read_text().strip()
        cli = [sys.executable, str(ROOT / "ontrack.py"), "--registry-sha256", pin]

        def run(*arguments):
            return json.loads(subprocess.run(
                [*cli, *map(str, arguments)], check=True, capture_output=True,
                text=True, timeout=15
            ).stdout)

        lock = run("validate")["goals"][0]["goal_sha256"]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            evidence, permission, state = (root / name for name in ("evidence.json", "grant.json", "state"))
            permission.write_text(json.dumps({thread: dict(
                thread=thread, goal_sha256=lock, route="same_thread", action="guide_enchanting",
                allowed=True, owner_reference="fixture:replay-grant", granted_at=599, expires_at=4000
            )}))

            def wake(at, observation, mode="normal"):
                evidence.write_text(json.dumps({thread: observation}))
                output = run("tick", "--at", at, "--evidence", evidence, "--permissions", permission,
                             "--fixture-state", state, "--fixture-mode", mode)
                self.assertFalse(output["live_dispatch"])
                self.assertEqual(output["tick"], at)
                decisions = output["decisions"]
                self.assertEqual([decision["thread"] for decision in decisions], [thread])
                return decisions[0]

            def compare(at, observation, expected, mode="normal"):
                decision = wake(at, observation, mode)
                observed = (decision["state"], decision["delivery"]["status"])
                print(f"{at}: expected {expected}; observed {observed}")
                self.assertEqual(observed, expected)
                return decision

            first = compare(600, row, ("solvable", "pending"), "no_receipt")
            key, payload = first["delivery"]["key"], first["handoff"]
            with closing(sqlite3.connect(state / "fixture-inbox.sqlite")) as inbox, inbox:
                # The recipient reports the right chat and attempt ID but lacks the body.
                inbox.execute("INSERT INTO inbox VALUES (?, ?, NULL)", (key, thread))

            wrong = dict(row, thread="fixture:other-chat", observed_at=1200,
                         reference="fixture:wrong-envelope/1200")
            wrong_read = compare(1200, wrong, ("unverified", "readback_mismatch"))
            self.assertIn("exact-thread", wrong_read["reason"])
            stale = compare(1800, row, ("unverified", "readback_mismatch"))
            self.assertIn("stale", stale["reason"])

            with closing(sqlite3.connect(state / "fixture-inbox.sqlite")) as inbox, inbox:
                inbox.execute("UPDATE inbox SET payload=? WHERE key=?", (payload, key))
            fresh = dict(row, observed_at=2400, reference="fixture:replay/2400")
            delivered = compare(2400, fresh, ("solvable", "delivered"))
            newer = dict(fresh, observed_at=3000, reference="fixture:replay/3000",
                         measurements={"Tailoring": 130, "Enchanting": 135})
            recovered = compare(3000, newer, ("solvable", "recovered"))
            for decision in (wrong_read, stale, delivered, recovered):
                self.assertEqual(decision["delivery"]["key"], key)
            self.assertEqual(recovered["delivery"]["previous"]["Enchanting"], 130)
            self.assertEqual(recovered["delivery"]["measured"]["Enchanting"], 135)

            with closing(sqlite3.connect(state / "supervisor.sqlite")) as ledger:
                self.assertEqual(ledger.execute("SELECT key, status FROM attempts").fetchall(),
                                 [(key, "recovered")])
            with closing(sqlite3.connect(state / "fixture-inbox.sqlite")) as inbox:
                self.assertEqual(inbox.execute("SELECT key FROM inbox").fetchall(), [(key,)])
            print("Persisted across five processes: one claim and one seeded recipient record.")


if __name__ == "__main__":
    unittest.main()
