"""Print a launchd timing-only plan. This command never installs or runs it."""
import argparse
from datetime import datetime
from pathlib import Path
import plistlib
import re
import os
import json
import subprocess
import sys
import time
from zoneinfo import ZoneInfo

from ontrack import require
from pilot_timing_recorder import DEADLINE, slot_status

TORONTO = ZoneInfo("America/Toronto")
LABEL = r"local\.ontrack\.timing\.[a-z0-9][a-z0-9.-]*"


def first_calendar_slots(slots, now, zone=TORONTO):
    """Match each UTC slot to the first unambiguous year-less calendar occurrence."""
    current_year = datetime.fromtimestamp(now, zone).year
    for slot in slots:
        local = datetime.fromtimestamp(slot, zone)
        if slot <= now or local.replace(fold=0).utcoffset() != local.replace(fold=1).utcoffset():
            return False
        for year in range(current_year, local.year):
            try:
                previous = local.replace(year=year)
            except ValueError:
                # February 29 has no calendar entry in a non-leap year.
                continue
            # Include both clock folds and the whole minute during registration.
            latest = max(previous.replace(fold=fold).timestamp() for fold in (0, 1))
            if now < latest + 60:
                return False
    return True


def plan(label, directory, slots, now, *, staged=False):
    require(re.fullmatch(LABEL, label) is not None,
            "use a unique local.ontrack.timing.* label")
    require(directory.is_absolute() and directory.name == label,
            "supply an absolute pilot directory named after the job label")
    directory = directory.resolve()
    require(directory.name == label and directory.parent.name == "scheduler-pilot",
            "use an isolated scheduler-pilot/LABEL directory")
    require(len(slots) == 3 and all(type(at) is int for at in slots)
            and slots[0] > now and slots[1] - slots[0] == slots[2] - slots[1] == 600,
            "supply exactly three future UTC slots 600 seconds apart")
    times = [datetime.fromtimestamp(slot, TORONTO) for slot in slots]
    require(len({at.utcoffset() for at in times}) == 1
            and all(at.minute % 10 == 0 and at.second == 0 and at.fold == 0 for at in times),
            "use unambiguous Toronto ten-minute boundaries without an offset change")
    runner = directory / "timing-only-recorder"
    if staged:
        require(runner.is_file() and not runner.is_symlink(),
                "prepared timing plan requires its exact recorder file")
    else:
        require(first_calendar_slots(slots, now),
                "Choose the first unambiguous launchd calendar occurrences. Month and day repeat without a year.")
        require(not runner.exists() and not runner.is_symlink(),
                "plan-only generation requires the reserved recorder path to be absent")
    return {
        "Label": label,
        "ProgramArguments": [str(runner), "--label", label, "--destination", str(directory),
                             "--deadline-seconds", str(DEADLINE), "--slots", *map(str, slots)],
        "StartCalendarInterval": [
            dict(Month=at.month, Day=at.day, Hour=at.hour, Minute=at.minute) for at in times
        ],
        "WorkingDirectory": str(directory),
        "StandardOutPath": str(directory / "timing.stdout.log"),
        "StandardErrorPath": str(directory / "timing.stderr.log"),
        "RunAtLoad": False,
        "KeepAlive": False,
    }


def service_absence_matches(readback, target):
    if not isinstance(readback, dict) or not isinstance(target, str):
        return False
    match = re.fullmatch(r"gui/(\d+)/(" + LABEL + r")", target)
    if match is None or readback.get("kind") != "pilot_service_readback" or readback.get("target") != target:
        return False
    uid, label = match.groups()
    absent = f'Could not find service "{label}" in domain for user gui: {uid}'
    diagnostic = readback.get("diagnostic")
    return (readback.get("label") == label and readback.get("exit_code") == 113
            and isinstance(diagnostic, str) and absent in diagnostic.splitlines())


def service_readback(label, uid, run=subprocess.run, *, clock=time.time):
    require(re.fullmatch(LABEL, label) is not None, "use an exact local.ontrack.timing.* label")
    target = f"gui/{uid}/{label}"
    readback = dict(kind="pilot_service_readback", label=label, target=target)
    try:
        result = run(["/bin/launchctl", "print", target], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return dict(readback, checked_at=int(clock()), state="unverified",
                    diagnostic="launchctl unavailable or timed out")
    readback.update(checked_at=int(clock()), exit_code=result.returncode,
                    diagnostic=(result.stdout + "\n" + result.stderr).strip())
    if result.returncode == 0:
        state = "present"
    elif service_absence_matches(readback, target):
        state = "absent"
    else:
        state = "unverified"
    return dict(readback, state=state)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", required=True)
    parser.add_argument("--directory", type=Path)
    parser.add_argument("--slots", type=int, nargs=3, metavar="UTC_EPOCH")
    parser.add_argument("--status", action="store_true", help="read the exact pilot label without changing it")
    args = parser.parse_args()
    try:
        if args.status:
            require(args.directory is None and args.slots is None, "--status only takes an exact --label")
            report = service_readback(args.label, os.getuid())
            print(json.dumps(report, indent=2))
            return 1 if report["state"] == "unverified" else 0
        require(args.directory is not None and args.slots is not None,
                "planning requires --directory and --slots")
        plist = plan(args.label, args.directory, args.slots, int(datetime.now().timestamp()))
    except (OSError, ValueError, OverflowError) as error:
        parser.exit(2, f"{error}\n")
    plistlib.dump(plist, sys.stdout.buffer)


if __name__ == "__main__":
    raise SystemExit(main())
