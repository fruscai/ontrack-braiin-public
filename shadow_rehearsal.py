"""Offline three-wake rehearsal. Runs the public OnTrack CLI on owned fixtures."""
import argparse
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
FIXTURES = ROOT / "fixtures"


def rehearse(output):
    character_select = json.loads((FIXTURES / "wow-character-select.json").read_text())
    thread, first = next(iter(character_select.items()))
    stale = dict(first, observed_at=599, reference="fixture:prior-character-select/599")
    finished = deepcopy(first)
    finished.update(observed_at=1800, reference="fixture:profession-panel/1800",
                    proof_kind="in_world_profession_panel", lane="idle")
    finished["auxiliary"]["screen"] = "in_world"
    finished["measurements"]["Enchanting"] = 140
    # Synthetic reference judgments are independent of the CLI output.
    cases = (
        (600, first, "gated", 130),
        (1200, stale, "unverified", None),
        (1800, finished, "complete", 140),
    )
    pin = (FIXTURES / "registry.sha256").read_text().strip()
    output.mkdir()
    comparisons = []
    with tempfile.TemporaryDirectory() as work:
        evidence = Path(work) / "evidence.json"
        for tick, observation, expected, value in cases:
            evidence.write_text(json.dumps({thread: observation}))
            result = subprocess.run([
                sys.executable, str(ROOT / "ontrack.py"), "--registry-sha256", pin,
                "tick", "--at", str(tick), "--evidence", str(evidence),
            ], check=True, capture_output=True, text=True, timeout=15)
            report = json.loads(result.stdout)
            decisions = report["decisions"]
            observed = decisions[0] if len(decisions) == 1 else {}
            actual = observed.get("state")
            passed = (
                report["tick"] == tick and report["mode"] == "dry-run"
                and report["live_dispatch"] is False and observed.get("thread") == thread
                and actual == expected and "handoff" not in observed and "action" not in observed
                and "delivery" not in observed
                and observed.get("end_state") == {"Tailoring": 130, "Enchanting": 140}
                and observed.get("observed_values", {}).get("Enchanting") == value
            )
            if tick == 600:
                passed = (passed and observed.get("auxiliary", {}).get("mute") == "failed"
                          and observed.get("missing") == [
                              "Player enters the world on the intended character and shares the current profession readback."
                          ])
            if tick == 1200:
                passed = passed and "stale" in observed.get("reason", "")
            (output / f"wake-{tick}.json").write_text(result.stdout)
            comparisons.append(dict(tick=tick, expected=expected, observed=actual, passed=passed))
    print(json.dumps(dict(mode="synthetic", comparisons=comparisons), indent=2))
    return 0 if all(row["passed"] for row in comparisons) else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="new directory for the three saved decisions")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("choose a new output directory")
    sys.exit(rehearse(args.output))
