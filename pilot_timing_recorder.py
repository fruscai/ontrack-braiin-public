#!/usr/bin/python3
"""Record one timing-only sample in an existing isolated pilot directory."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time
from uuid import uuid4

DEADLINE = 120
OBSERVATION_TIMEOUT = 5
GOAL_CHECK_TIMEOUT = 20


def service_fields(output, target, destination):
    lines = output.splitlines()
    if not lines or lines[0].strip() != target + " = {":
        return None
    fields = {}
    for name in ("path", "program", "pid", "immediate reason"):
        prefix = name + " = "
        found = [line.strip()[len(prefix):] for line in lines if line.strip().startswith(prefix)]
        if len(found) > 1:
            return None
        if found:
            fields[name] = found[0]
    if (fields.get("path") != str(destination / "pilot.plist")
            or fields.get("program") != str(destination / "timing-only-recorder")):
        return None
    return fields


def observe_launchd(destination, label, run=subprocess.run):
    uid, pid = os.getuid(), os.getpid()
    target = f"gui/{uid}/{label}"
    try:
        result = run(["/bin/launchctl", "print", target], capture_output=True, text=True,
                     timeout=OBSERVATION_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return None
    output = result.stdout.strip()
    if result.returncode != 0 or len(output) > 32768:
        return None
    fields = service_fields(output, target, destination)
    if fields is None or fields.get("pid") != str(pid):
        return None
    return dict(kind="launchd_process_observation", target=target, uid=uid, pid=pid,
                observed_at=int(time.time()), launchctl_print=output)


def observe_launch_reason(destination, label, initial, run=subprocess.run):
    target = initial["target"]
    try:
        result = run(["/bin/launchctl", "blame", target], capture_output=True, text=True,
                     timeout=OBSERVATION_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return None
    reason = result.stdout.strip()
    if result.returncode != 0 or not reason or len(reason) > 2048:
        return None
    observed_at = int(time.time())
    final = observe_launchd(destination, label, run)
    if final is None or (final["target"], final["pid"]) != (target, initial["pid"]):
        return None
    if not initial["observed_at"] <= observed_at <= final["observed_at"]:
        return None
    return dict(kind="launchd_debug_reason", target=target, pid=initial["pid"],
                reason=reason, observed_at=observed_at, final_readback=final)


def read_workspace_json(directory, filename):
    try:
        fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > 8192:
                return None
            raw = source.read()
        value = json.loads(raw)
    except (OSError, ValueError):
        return None
    return value, sha256(raw).hexdigest()


def manifest_binding(directory, label, slots):
    saved = read_workspace_json(directory, "manifest.json")
    if saved is None:
        return None
    manifest, checksum = saved
    if (isinstance(manifest, dict) and manifest.get("mode") == "recorded"
            and manifest.get("scope") == "timing_only" and manifest.get("job_label") == label
            and manifest.get("slots") == slots):
        return saved
    return None


def goal_observer_command(destination, interpreter):
    folder = destination / "goal-observer"
    return [interpreter, "-E", "-s", "-B", str(folder / "goal_stall_check.py"), str(folder / "scope.json")]


def record_optional_goal(directory, destination, slot, timing, observation, binding):
    manifest, checksum = binding
    config = manifest.get("goal_observer")
    if not isinstance(config, dict):
        return
    now = int(time.time())
    if now + GOAL_CHECK_TIMEOUT > slot + DEADLINE:
        return
    saved = read_workspace_json(directory, "operator-actions.json")
    if not saved:
        return
    journal, _ = saved
    if not isinstance(journal, dict) or journal.get("manifest_sha256") != checksum:
        return
    actions = journal.get("actions")
    target = f"gui/{os.getuid()}/{manifest['job_label']}"
    start = actions.get("start") if isinstance(actions, dict) else None
    if (journal.get("run_id") != manifest.get("run_id") or not isinstance(start, dict)
            or start.get("target") != target or "stop" in actions):
        return
    folder = destination / "goal-observer"
    files = config.get("files")
    interpreter = config.get("interpreter")
    if (not folder.is_dir() or folder.is_symlink() or not isinstance(files, dict)
            or set(files) != {"ontrack.py", "goal_stall_check.py", "goal_route_preflight.py", "scope.json"}
            or not isinstance(interpreter, str) or not Path(interpreter).is_absolute()
            or not os.access(interpreter, os.X_OK)):
        return
    try:
        for name, expected in files.items():
            path = folder / name
            if path.is_symlink() or not path.is_file() or sha256(path.read_bytes()).hexdigest() != expected:
                return
        result = subprocess.run(goal_observer_command(destination, interpreter),
                                capture_output=True, text=True, timeout=GOAL_CHECK_TIMEOUT)
        check = json.loads(result.stdout)
        if (result.returncode != 0 or not isinstance(check, dict)
                or check.get("kind") != "goal_stall_check" or check.get("target") != config.get("target")
                or check.get("recovery_authorized") is not False
                or type(check.get("checked_at")) is not int or not now <= check["checked_at"] <= slot + DEADLINE):
            return
        body = dict(slot=slot, manifest_sha256=checksum, timing_sha256=sha256(timing).hexdigest(),
                    invocation_sha256=sha256(observation).hexdigest(), check=check)
        publish(directory, f"goal-check-{slot}.json", (json.dumps(body, sort_keys=True) + "\n").encode(),
                check["checked_at"], slot + DEADLINE)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        # The expected timing files are already durable if the optional read fails.
        pass


def publish(directory, filename, body, not_before, expires):
    temporary = f".timing-{uuid4().hex}.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(body)
            output.flush()
            os.fsync(output.fileno())
        if not not_before <= int(time.time()) <= expires:
            raise ValueError("clock moved backward or slot deadline elapsed before publishing")
        os.link(temporary, filename, src_dir_fd=directory, dst_dir_fd=directory)
    finally:
        os.unlink(temporary, dir_fd=directory)


def slot_status(slots, now, recorded):
    slot = next((at for at in slots if at <= now <= at + DEADLINE), None)
    if slot is None:
        return "outside_slot", None
    if slot in recorded:
        return "duplicate", slot
    return "eligible", slot


def record(label, destination, slots, deadline, *, observe=None, observe_reason=None):
    if (not re.fullmatch(r"local\.ontrack\.timing\.[a-z0-9][a-z0-9.-]*", label)
            or not destination.is_absolute() or destination.resolve() != destination
            or destination.name != label or destination.parent.name != "scheduler-pilot"):
        raise ValueError("expected an absolute, non-aliased scheduler-pilot/LABEL directory")
    if (deadline != DEADLINE or len(slots) != 3
            or any(type(at) is not int or at < 0 or at % 600 for at in slots)
            or slots[1] - slots[0] != 600 or slots[2] - slots[1] != 600):
        raise ValueError("expected three distinct ten-minute slots and the fixed 120-second deadline")
    started = int(time.time())
    status, slot = slot_status(slots, started, ())
    if status != "eligible":
        raise ValueError("outside the exact pilot slot window")

    directory = os.open(destination, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        filename = f"timing-{slot}.json"
        try:
            os.stat(filename, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise FileExistsError("timing receipt already exists for this slot")
        binding = None
        if observe is not None and started + OBSERVATION_TIMEOUT <= slot + DEADLINE:
            binding = manifest_binding(directory, label, slots)
        observation = observe(destination, label) if binding else None
        finished = int(time.time())
        if not started <= finished <= slot + DEADLINE:
            raise ValueError("clock moved backward or slot deadline elapsed before recording")
        payload = dict(kind="timing_only", label=label, nominal_at=slot,
                       started_at=started, finished_at=finished)
        body = (json.dumps(payload, sort_keys=True) + "\n").encode()
        try:
            publish(directory, filename, body, finished, slot + DEADLINE)
        except FileExistsError:
            raise FileExistsError("timing receipt already exists for this slot") from None
        if observation and started <= observation["observed_at"] <= finished:
            proof = dict(observation, slot=slot, timing_sha256=sha256(body).hexdigest(),
                         manifest_sha256=binding[1])
            proof_body = (json.dumps(proof, sort_keys=True) + "\n").encode()
            try:
                publish(directory, f"invocation-{slot}.json", proof_body, finished, slot + DEADLINE)
            except (OSError, ValueError):
                # The timing file remains valid without a published observation.
                pass
            else:
                record_optional_goal(directory, destination, slot, body, proof_body, binding)
                if observe_reason is not None and int(time.time()) + 2 * OBSERVATION_TIMEOUT <= slot + DEADLINE:
                    cause = observe_reason(destination, label, observation)
                    if cause is not None:
                        linked = dict(cause, slot=slot, manifest_sha256=binding[1],
                                      timing_sha256=sha256(body).hexdigest(),
                                      invocation_sha256=sha256(proof_body).hexdigest())
                        try:
                            publish(directory, f"launch-reason-{slot}.json",
                                    (json.dumps(linked, sort_keys=True) + "\n").encode(),
                                    cause["final_readback"]["observed_at"], slot + DEADLINE)
                        except (OSError, ValueError):
                            pass
    finally:
        os.close(directory)
    return payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", required=True)
    parser.add_argument("--destination", required=True, type=Path)
    parser.add_argument("--deadline-seconds", required=True, type=int)
    parser.add_argument("--slots", nargs=3, required=True, type=int)
    args = parser.parse_args()
    try:
        receipt = record(args.label, args.destination, args.slots, args.deadline_seconds,
                         observe=observe_launchd, observe_reason=observe_launch_reason)
    except (OSError, ValueError) as error:
        parser.exit(2, f"{error}\n")
    print(json.dumps(receipt, sort_keys=True))


if __name__ == "__main__":
    main()
