"""Link one simulated scheduler slot to a read-only Watch decision."""
import json
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch

from ontrack import digest
from pilot_timing_recorder import record
from watch import valid_receipt_seal


class TimingShadowHandoff(unittest.TestCase):
    def test_timing_receipt_to_held_watch_decision(self):
        label = "local.ontrack.timing.shadow"
        slots = (600, 1200, 1800)
        host = socket.gethostname()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            destination = root / "scheduler-pilot" / label
            destination.mkdir(parents=True)
            with patch("time.time", side_effect=[601, 602, 602]):
                timing = record(label, destination, slots, 120)
            raw = (destination / "timing-600.json").read_bytes()
            self.assertEqual(json.loads(raw), timing)
            self.assertEqual((timing["nominal_at"], timing["started_at"], timing["finished_at"]),
                             (600, 601, 602))
            timing_sha = digest(raw)
            lanes = [dict(lane=f"fixture-{i}", target=dict(id=f"fixture:thread/{i}", host="local"))
                     for i in range(5)]
            subject = lanes[0]
            subject["connector_read"] = dict(
                source="desktop_codex.read_thread", collector_host=host, at=603,
                ref="fixture:completed-worker/603",
                thread=dict(id=subject["target"]["id"], hostId="local", status=dict(type="idle")),
                latest_turn=dict(id="fixture:completed-turn", status="completed"))
            subject["checklist"] = dict(run_id="fixture:shadow", step=3, action_id="verify-current",
                                        prior_steps_ref="fixture:steps")
            wake = dict(id=f"fixture:timing/{timing_sha}", at=timing["nominal_at"], kind="replay")
            packet = dict(wake=wake, collector_host=host, lanes=lanes)
            source, ledger = root / "packet.json", root / "watch.sqlite"
            source.write_text(json.dumps(packet))
            command = [sys.executable, "-B", str(Path(__file__).with_name("watch.py")),
                       "--from-reads", str(source), "--replay-at", "604", "--ledger", str(ledger)]
            first = json.loads(subprocess.check_output(command, text=True, timeout=10))
            repeat = json.loads(subprocess.check_output(command, text=True, timeout=10))
            self.assertTrue(valid_receipt_seal(first))
            self.assertEqual(first["wake"], wake)
            self.assertEqual(repeat["original_receipt_sha256"], first["receipt_sha256"])
            observed = first["lanes"][0]
            self.assertEqual((observed["state"], observed["goal_status"], observed["exact_read_verified"]),
                             ("held", "unknown", True))
            self.assertIn("exact native Goal read", observed["reason"])
            self.assertFalse(first["qualifies"])
            self.assertTrue(all("recovery_request" not in row and not row["cursor_handoff"]
                                for row in first["lanes"]))
            with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM watch_wakes").fetchone(), (1,))
                self.assertEqual(db.execute("SELECT COUNT(*) FROM requests").fetchone(), (0,))
            print(f"fixture timing 600/601/602 sha256={timing_sha}")
            print(f"fixture Watch check=604 seal={first['receipt_sha256']}; exact completed turn held, "
                  "native Goal unknown; repeat kept original seal; 0 requests")
        self.assertFalse(root.exists())
        print("Temporary recorder, packet and ledger removed; no OS enrollment or model invocation.")
