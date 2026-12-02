"""Audit a saved, isolated scheduler-pilot bundle without contacting a scheduler."""
import argparse
import json
import os
import re
import stat
from collections import Counter
from pathlib import Path

from ontrack import digest, named, read_json, require, unique_object, valid_receipt_seal
from pilot_timing_recorder import DEADLINE


INVOCATION_EVIDENCE_FIELDS = ("source", "invocation_id", "ref", "started_at")


def invocation_draft(manifest):
    evidence = dict.fromkeys(INVOCATION_EVIDENCE_FIELDS)
    return [dict(run_id=manifest["run_id"], job_label=manifest["job_label"], mode=manifest["mode"],
                 slot=slot, **evidence)
            for slot in manifest["slots"]]


def read_pilot_json(path):
    # A chosen file may change after a GUI selection. Opening nonblocking
    # keeps a pipe from holding an operator read indefinitely.
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        require(stat.S_ISREG(os.fstat(source.fileno()).st_mode), "Choose an ordinary evidence file.")
        size_limit = 1024 * 1024
        raw = source.read(size_limit + 1)
    require(len(raw) <= size_limit, "Evidence exceeds the file size limit.")
    try:
        return json.loads(raw, object_pairs_hook=unique_object,
                          parse_constant=lambda value: require(False, f"invalid constant {value}"))
    except RecursionError:
        raise ValueError("Evidence is nested too deeply.") from None


def read_invocation_rows(path):
    rows = read_pilot_json(path)
    require(isinstance(rows, list) and all(isinstance(row, dict) for row in rows),
            "Invocation records must be a JSON list of objects.")
    return rows


def read_timing_receipt(path, label, slot):
    if path.is_symlink() or not path.is_file():
        return None, None, "timing receipt is not an ordinary file"
    try:
        raw = path.read_bytes()
        receipt = json.loads(raw, object_pairs_hook=unique_object)
    except (OSError, ValueError):
        return None, None, "timing receipt could not be read"
    checksum = digest(raw)
    if (not isinstance(receipt, dict)
            or set(receipt) != {"kind", "label", "nominal_at", "started_at", "finished_at"}
            or receipt["kind"] != "timing_only" or receipt["label"] != label
            or type(receipt["nominal_at"]) is not int or receipt["nominal_at"] != slot
            or type(receipt["started_at"]) is not int or type(receipt["finished_at"]) is not int
            or not slot <= receipt["started_at"] <= receipt["finished_at"] <= slot + DEADLINE):
        return None, checksum, "wrong-slot, wrong-run or late timing receipt"
    return receipt, checksum, None


def audit(bundle):
    manifest = bundle["manifest"]
    run, label, slots = manifest["run_id"], manifest["job_label"], manifest["slots"]
    mode = manifest["mode"]
    require(named(run) and named(label) and mode in ("fixture", "recorded"),
            "invalid pilot identity or mode")
    require(isinstance(slots, list) and len(slots) == 3
            and all(type(at) is int and at >= 0 for at in slots)
            and slots[1] - slots[0] == slots[2] - slots[1] == 600,
            "manifest requires three consecutive ten-minute slots")

    def index(rows, name, *, template_allowed=False):
        require(isinstance(rows, list), f"{name} must be a list")
        indexed, identities, seen_slots = {}, set(), set()
        for row in rows:
            slot, identity = row["slot"], row.get("invocation_id")
            require(row["run_id"] == run and row["job_label"] == label and row["mode"] == mode,
                    f"wrong-run {name}")
            require(type(slot) is int and slot in slots, f"unexpected {name} slot")
            require(slot not in seen_slots, f"duplicate {name}")
            seen_slots.add(slot)
            if template_allowed and all(field in row and row[field] is None for field in INVOCATION_EVIDENCE_FIELDS):
                continue
            if named(identity):
                require(identity not in identities, f"duplicate {name}")
                identities.add(identity)
            else:
                require(template_allowed, f"unexpected {name} ID")
            indexed[slot] = row
        return indexed

    timing_only = manifest.get("scope") == "timing_only"
    invocations = index(bundle["invocations"], "invocation", template_allowed=timing_only)
    if timing_only:
        return audit_timing(bundle, invocations)
    observer, approval = manifest["observer"], manifest["approval"]
    for target in (observer, approval):
        require(set(target) == {"id", "host"} and all(named(v) for v in target.values()),
                "manifest requires exact targets")
    require(observer != approval, "approval and observation targets must be independent")
    receipts = index(bundle["receipts"], "receipt")
    results, seen = [], set()
    source = "fixture_launchd" if mode == "fixture" else "launchd"
    for slot in slots:
        invocation, receipt = invocations.get(slot), receipts.get(slot)
        if invocation is None:
            reason = "missing invocation; trigger unknown"
        elif invocation.get("source") != source:
            reason = "invocation source is not eligible"
        elif receipt is None:
            reason = "missing receipt"
        else:
            reason = check_receipt(invocation, receipt, slot, observer, approval, seen)
        results.append(dict(slot=slot, accepted=reason is None, reason=reason))
    return dict(mode=mode, run_id=run, audit_passed=all(row["accepted"] for row in results),
                live_scheduler_proven=False, slots=results)


def audit_timing(bundle, invocations):
    manifest = bundle["manifest"]
    slots, mode, label = manifest["slots"], manifest["mode"], manifest["job_label"]
    directory = Path(bundle["receipt_directory"])
    require(directory.is_absolute() and directory.is_dir() and directory.name == label,
            "timing receipt directory must be absolute, exist and match the label")
    files = {path.name: path for path in directory.glob("timing-*.json")}
    expected = {f"timing-{slot}.json" for slot in slots}
    require(not files.keys() - expected, "unexpected timing receipt file")
    source = "fixture_launchd" if mode == "fixture" else "launchd"
    ref_counts = Counter(row["ref"] for row in invocations.values()
                         if row.get("source") == source and named(row.get("ref")))
    results = []
    for slot in slots:
        invocation = invocations.get(slot)
        path = files.get(f"timing-{slot}.json")
        reason, sha256 = None, None
        if invocation is None:
            reason = "missing invocation; trigger unknown"
        elif not named(invocation.get("invocation_id")):
            reason = "invocation ID is missing"
        elif (invocation.get("source") != source or not named(invocation.get("ref"))
              or ref_counts[invocation["ref"]] != 1):
            reason = "missing or repeated eligible invocation source"
        elif invocation["ref"].startswith("macos-log:") and not re.fullmatch(r"macos-log:[a-f0-9]{64}", invocation["ref"]):
            reason = "invalid macOS log reference"
        elif type(invocation.get("started_at")) is not int or not slot <= invocation["started_at"] <= slot + DEADLINE:
            reason = "invocation start is outside the exact slot window"
        elif path is None:
            reason = "missing timing receipt"
        else:
            receipt, sha256, reason = read_timing_receipt(path, label, slot)
            if receipt is not None and invocation["started_at"] > receipt["started_at"]:
                reason = "invocation started after the recorder"
        result = dict(slot=slot, accepted=reason is None, reason=reason, receipt_sha256=sha256)
        if result["accepted"] or reason == "missing timing receipt":
            result["supplied_invocation"] = {key: invocation[key] for key in INVOCATION_EVIDENCE_FIELDS}
        results.append(result)
    return dict(mode=mode, scope="timing_only", run_id=manifest["run_id"],
                audit_passed=all(row["accepted"] for row in results),
                live_scheduler_proven=False, observation="not_collected", approval="unknown", slots=results)


def check_receipt(invocation, receipt, slot, observer, approval, seen):
    if (invocation["invocation_id"] != receipt["invocation_id"]
            or not valid_receipt_seal(receipt)):
        return "receipt seal or invocation binding failed"
    watch = receipt.get("watch")
    if not valid_receipt_seal(watch):
        return "inner Watch seal failed"
    wake = watch.get("wake", {})
    if wake.get("kind") != "manual_live" or wake.get("at") != slot:
        return "inner Watch evaluation must bind the pilot slot as manual_live"
    started, checked, finished = invocation.get("started_at"), watch.get("checked_at"), receipt.get("finished_at")
    if (not all(type(at) is int for at in (started, checked, finished))
            or not slot <= started <= checked <= finished <= slot + 120):
        return "late or out-of-order receipt"
    seal, input_digest = watch["receipt_sha256"], watch.get("input_sha256")
    readback = receipt.get("ledger_readback", {})
    if (not named(readback.get("ref")) or readback.get("receipt_sha256") != seal
            or receipt.get("input_sha256") != input_digest
            or not isinstance(input_digest, str) or len(input_digest) != 64
            or any(c not in "0123456789abcdef" for c in input_digest)):
        return "missing matching input or ledger readback"
    evidence = {("seal", seal), ("input", input_digest), ("readback", readback["ref"])}
    lanes = watch.get("lanes", [])
    if (watch.get("state") != "lane_batch" or len(lanes) != 5
            or any("recovery_request" in row or row.get("cursor_handoff") is not False for row in lanes)):
        return "invalid or action-bearing Watch receipt"
    for target, state, fields, fresh_field in (
        (observer, "active_no_restart", ("goal_ref", "task_ref", "work_ref"), "work_ref"),
        (approval, "gated_no_restart", ("goal_ref", "task_ref", "blocker_ref"), "blocker_ref"),
    ):
        matches = [row for row in lanes if row.get("target") == target]
        if (len(matches) != 1 or matches[0].get("state") != state
                or matches[0].get("exact_read_verified") is not True
                or type(matches[0].get("collected_at")) is not int
                or not started <= matches[0]["collected_at"] <= checked
                or not all(named(matches[0].get(field))
                           for field in (*fields, "connector_ref", "turn"))):
            return "missing fresh exact observer or gated approval-job evidence"
        evidence.update({("evidence", matches[0]["connector_ref"]),
                         ("evidence", matches[0][fresh_field])})
    approval_turn = next(row["turn"] for row in lanes if row["target"] == approval)
    pending = receipt.get("pending_approval", {})
    if (pending.get("target") != approval or pending.get("state") != "pending"
            or type(pending.get("at")) is not int or not started <= pending["at"] <= checked
            or not named(pending.get("ref")) or pending.get("turn") != approval_turn):
        return "missing exact pending approval readback"
    evidence.add(("evidence", pending["ref"]))
    if len(evidence) != 8 or evidence & seen:
        return "copied Watch evidence"
    seen.update(evidence)
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    args = parser.parse_args()
    try:
        report = audit(read_json(args.bundle))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        parser.exit(2, f"{error}\n")
    print(json.dumps(report, indent=2))
    return 0 if report["audit_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
