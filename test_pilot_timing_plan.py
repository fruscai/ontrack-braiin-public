"""Validate the unregistered timing plan and a mocked slot guard."""
from datetime import datetime
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import time
import unittest

from pilot_timing_plan import TORONTO, first_calendar_slots, plan, service_readback, slot_status


class TimingPlan(unittest.TestCase):
    def test_yearless_calendar_uses_first_possible_occurrence(self):
        def local(year, month, day, hour, minute=0, *, fold=0):
            return int(datetime(year, month, day, hour, minute, tzinfo=TORONTO, fold=fold).timestamp())

        first = local(2027, 12, 2, 16)
        slots = [first, first + 600, first + 1200]
        self.assertFalse(first_calendar_slots(slots, local(2026, 12, 2, 16, 15)))
        self.assertFalse(first_calendar_slots(slots, local(2026, 12, 2, 16, 20) + 59))
        self.assertTrue(first_calendar_slots(slots, local(2026, 12, 2, 16, 21)))
        new_year = local(2027, 1, 1, 0)
        self.assertTrue(first_calendar_slots([new_year - 600, new_year, new_year + 600],
                                             local(2026, 12, 31, 23, 40)))
        leap = local(2028, 2, 29, 10)
        self.assertTrue(first_calendar_slots([leap, leap + 600, leap + 1200], local(2026, 12, 2, 16)))
        for fold in (0, 1):
            self.assertFalse(first_calendar_slots([local(2027, 11, 7, 1, 30, fold=fold)],
                                                  local(2027, 11, 7, 0)))

        far = local(datetime.now(TORONTO).year + 2, 1, 15, 14)
        with tempfile.TemporaryDirectory() as temp:
            label = "local.ontrack.timing.calendar-year-fixture"
            root = Path(temp).resolve()
            destination = root / "scheduler-pilot" / label
            entry = Path(__file__).with_name("pilot_timing_plan.py")
            rejected = subprocess.run([sys.executable, "-B", str(entry), "--label", label,
                                       "--directory", str(destination), "--slots", *map(str, (far, far + 600, far + 1200))],
                                      capture_output=True, text=True, timeout=10)
            self.assertEqual(rejected.returncode, 2)
            self.assertIn("first unambiguous launchd calendar occurrences", rejected.stderr)
            self.assertEqual(rejected.stdout, "")
            self.assertEqual(list(root.iterdir()), [])
        print("Planner CLI held a future year with an earlier matching date. "
              "The exact adjacent New Year and leap-day cases remained eligible.")

    def test_exact_service_readback_is_fail_closed(self):
        label = "local.ontrack.timing.fixture"
        target = f"gui/4242/{label}"

        def read(code, message):
            def run(args, **kwargs):
                self.assertEqual(args, ["/bin/launchctl", "print", target])
                self.assertEqual(kwargs["timeout"], 5)
                return subprocess.CompletedProcess(args, code, "", message)
            return service_readback(label, 4242, run)["state"]

        absence = f'Could not find service "{label}" in domain for user gui: 4242'
        self.assertEqual(read(113, "Bad request.\n" + absence + "\n"), "absent")
        self.assertEqual(read(0, ""), "present")
        self.assertEqual(read(113, absence.replace(label, "another.service")), "unverified")
        self.assertEqual(read(113, "Could not find domain for user gui: 4242"), "unverified")
        self.assertEqual(read(1, "Operation not permitted"), "unverified")

    def test_plist_and_slot_guard(self):
        label = "local.ontrack.timing.fixture"
        now = int(time.time())
        first = (now // 600 + 2) * 600
        slots = [first, first + 600, first + 1200]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            destination = root / "scheduler-pilot" / label
            command = [sys.executable, "-B", str(Path(__file__).with_name("pilot_timing_plan.py")),
                       "--label", label, "--directory", str(destination), "--slots"]
            generated = subprocess.check_output([*command, *map(str, slots)], timeout=10)
            self.assertEqual(list(root.iterdir()), [])
            path = root / "proposed.plist"
            path.write_bytes(generated)
            lint = subprocess.check_output(["/usr/bin/plutil", "-lint", str(path)],
                                           text=True, timeout=10)
            self.assertIn("OK", lint)
            spec = plistlib.loads(generated)
            self.assertEqual(spec, plan(label, destination, slots, now))
            self.assertEqual(spec["Label"], label)
            self.assertEqual(spec["ProgramArguments"][0], str(destination / "timing-only-recorder"))
            self.assertEqual(spec["ProgramArguments"][-3:], list(map(str, slots)))
            self.assertFalse(spec["RunAtLoad"] or spec["KeepAlive"])
            for key in ("StandardOutPath", "StandardErrorPath"):
                self.assertEqual(Path(spec[key]).parent, destination)
            local_times = [datetime.fromtimestamp(at, TORONTO) for at in slots]
            self.assertEqual(spec["StartCalendarInterval"], [
                dict(Month=at.month, Day=at.day, Hour=at.hour, Minute=at.minute)
                for at in local_times])
            self.assertFalse(destination.exists())
            for invalid in ([first, first, first + 600],
                            [first - 1800, first - 1200, first - 600]):
                result = subprocess.run([*command, *map(str, invalid)], capture_output=True,
                                        text=True, timeout=10)
                self.assertEqual(result.returncode, 2)
                self.assertIn("three future UTC slots", result.stderr)

        cases = (
            (first - 1, set(), ("outside_slot", None)),
            (first, set(), ("eligible", first)),
            (first + 120, set(), ("eligible", first)),
            (first + 121, set(), ("outside_slot", None)),
            (first + 1, {first}, ("duplicate", first)),
            (first + 600, {first}, ("eligible", first + 600)),
            (first + 1321, set(), ("outside_slot", None)),
        )
        for clock, recorded, expected in cases:
            self.assertEqual(slot_status(slots, clock, recorded), expected)
        print("plutil: OK. Three Toronto events mapped to exact UTC slots.")
        print("Guard: early and +121s held; +0s/+120s eligible; duplicate held; next slot independent.")
        print("CLI rejected stale/duplicate plan slots and created no destination or recorder.")
