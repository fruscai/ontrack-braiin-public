"""Check an existing local Codex App Server route without starting a server."""
import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time

from ontrack import digest, named, require

SOCKET = Path.home() / ".codex/app-server-control/app-server-control.sock"
BUNDLED_CODEX = Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex")
METHOD = "thread/goal/get"
TURNS_METHOD = "thread/turns/list"
STATUSES = {"active", "blocked", "paused", "usageLimited", "budgetLimited", "complete"}


def resolve_codex():
    on_path = shutil.which("codex")
    candidates = [("PATH", Path(on_path))] if on_path else []
    candidates.append(("ChatGPT bundle", BUNDLED_CODEX))
    for source, path in candidates:
        exact = path.resolve()
        if exact.is_file() and os.access(exact, os.X_OK):
            return str(exact), source
    return None


async def read_app_server(command, client_name, observe, timeout):
    process = await asyncio.create_subprocess_exec(
        *command,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL)

    async def send(message):
        process.stdin.write((json.dumps(message) + "\n").encode())
        await process.stdin.drain()

    async def request(number, method, params):
        await send(dict(jsonrpc="2.0", id=number, method=method, params=params))
        while line := await process.stdout.readline():
            response = json.loads(line)
            if response.get("id") != number or "method" in response:
                continue
            require("error" not in response, f"existing local server rejected {method}")
            return response["result"]
        raise ValueError(f"proxy closed before responding to {method}")

    async def initialized_observation():
        await request(1, "initialize", {
            "clientInfo": {"name": client_name, "version": "1"},
            "capabilities": {"experimentalApi": True},
        })
        await send(dict(jsonrpc="2.0", method="initialized"))
        return await observe(request)

    try:
        return await asyncio.wait_for(initialized_observation(), timeout=timeout)
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
        await process.wait()


async def native_read(thread_id, binary, expected_turn=None, *, discover_turn=False):
    async def observe(request):
        chat = await request(2, "thread/read", {"threadId": thread_id, "includeTurns": False})
        require(chat["thread"]["id"] == thread_id, "server returned a different thread")
        if expected_turn is None and not discover_turn:
            goal = await request(3, METHOD, {"threadId": thread_id})
            return goal, int(time.time()), None
        query = dict(threadId=thread_id, limit=1, itemsView="notLoaded", sortDirection="desc")

        async def latest_turn(number):
            latest = await request(number, TURNS_METHOD, query)
            rows = latest.get("data")
            require(isinstance(rows, list) and len(rows) == 1 and named(rows[0].get("id")),
                    "owning server did not identify one exact latest turn")
            return {key: rows[0].get(key) for key in ("id", "status", "startedAt", "completedAt")}

        before = await latest_turn(3)
        if expected_turn is not None:
            require(before["id"] == expected_turn, "owning server did not return the expected latest turn")
        goal = await request(4, METHOD, {"threadId": thread_id})
        acquired_at = int(time.time())
        after = await latest_turn(5)
        if discover_turn:
            final_chat = await request(6, "thread/read", {"threadId": thread_id, "includeTurns": False})
            thread_status = chat["thread"].get("status", {}).get("type")
            require(final_chat["thread"]["id"] == thread_id and named(thread_status)
                    and final_chat["thread"].get("status", {}).get("type") == thread_status
                    and before == after and named(after["status"]),
                    "thread or latest turn changed during independent Goal read")
            return goal, acquired_at, int(time.time()), dict(thread_status=thread_status, latest_turn=after)
        require(after["id"] == expected_turn, "owning server did not return the expected latest turn")
        return goal, acquired_at, int(time.time())

    return await read_app_server(
        [binary, "app-server", "proxy", "--sock", str(SOCKET)], "ontrack-goal-preflight", observe, 8)


def parse_goal(thread, response, acquired_at):
    if not isinstance(response, dict) or "goal" not in response:
        return {"state": "read_unverified", "reason": "server response has no native Goal field"}
    goal = response["goal"]
    if goal is None:
        return {"state": "no_native_goal", "acquired_at": acquired_at}
    if (not isinstance(goal, dict) or goal.get("threadId") != thread
            or not named(goal.get("status")) or goal["status"] not in STATUSES
            or not named(goal.get("objective"))):
        return {"state": "read_unverified", "reason": "native Goal response has mismatched identity or missing status"}
    result = dict(state="native_goal_read", acquired_at=acquired_at,
                  goal_status=goal["status"], goal_objective=goal["objective"],
                  server_goal_updated_at=goal.get("updatedAt"))
    identity = dict(created_at=goal.get("createdAt"), updated_at=goal.get("updatedAt"),
                    tokens_used=goal.get("tokensUsed"), time_used_seconds=goal.get("timeUsedSeconds"))
    if (all(type(value) is int and value >= 0 for value in identity.values())
            and identity["created_at"] <= identity["updated_at"] <= acquired_at):
        result["native_identity"] = identity
    return result


def preflight(thread, host, expected_turn=None, *, discover_turn=False):
    require(named(thread), "exact thread ID required")
    require(expected_turn is None or named(expected_turn), "exact expected turn ID required")
    require(not (discover_turn and expected_turn is not None), "use either a known or a discovered turn")
    result = dict(target=dict(id=thread, host=host), dispatch_authorized=False,
                  qualifies=False, checked_at=int(time.time()))
    if host != "local":
        return dict(result, state="unsupported_host",
                    reason="this local App Server route cannot authenticate a cloud host")
    executable = resolve_codex()
    if executable is None:
        return dict(result, state="executable_missing",
                    reason="no executable Codex CLI on PATH or in the installed ChatGPT bundle")
    binary, binary_source = executable
    result.update(executable=binary, executable_source=binary_source)
    try:
        with tempfile.TemporaryDirectory(prefix="ontrack-goal-schema-") as directory:
            completed = subprocess.run(
                [binary, "app-server", "generate-json-schema", "--experimental", "--out", directory],
                capture_output=True, timeout=8, check=False)
            schemas = Path(directory)
            requests = list(schemas.rglob("ClientRequest.json"))
            if completed.returncode != 0 or not requests:
                return dict(result, state="schema_unverified",
                            reason="Codex CLI did not supply a readable client request schema")
            available = any(f'"{METHOD}"' in path.read_text() for path in requests)
            turns_available = (expected_turn is None and not discover_turn) or any(
                f'"{TURNS_METHOD}"' in path.read_text() for path in requests)
    except (OSError, subprocess.TimeoutExpired):
        return dict(result, state="schema_unverified",
                    reason="Codex CLI schema read failed or timed out")
    if not available:
        return dict(result, state="method_absent", reason="installed protocol does not expose the Goal read")
    if not turns_available:
        return dict(result, state="turn_read_method_absent", method=METHOD,
                    reason="installed protocol cannot independently bind this Goal read to the expected turn")
    if not SOCKET.is_socket():
        return dict(result, state="method_present_transport_missing", method=METHOD,
                    reason="existing local App Server control socket is absent", socket=str(SOCKET))
    try:
        if discover_turn:
            response, acquired_at, confirmed_at, discovered = asyncio.run(
                native_read(thread, binary, discover_turn=True))
            result.update(discovered)
            expected_turn = discovered["latest_turn"]["id"]
        else:
            response, acquired_at, confirmed_at = asyncio.run(native_read(thread, binary, expected_turn))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, asyncio.TimeoutError) as error:
        return dict(result, state="read_unverified", method=METHOD, reason=str(error))
    if expected_turn is not None:
        if type(confirmed_at) is not int or not result["checked_at"] <= acquired_at <= confirmed_at:
            return dict(result, state="read_unverified", method=METHOD,
                        reason="native Goal observation clock did not advance consistently")
        result["turn"] = expected_turn
    parsed = parse_goal(thread, response, acquired_at)
    output = dict(result, method=METHOD, **parsed)
    if parsed["state"] != "native_goal_read":
        return output
    output["host_binding"] = "verified local proxy route and exact server thread read"
    if expected_turn is not None:
        output["observer_evidence"] = dict(
            source="codex_app_server.thread/goal/get", target=result["target"],
            turn=expected_turn, collector_host=socket.gethostname(), at=acquired_at,
            confirmed_at=confirmed_at, status=parsed["goal_status"],
            objective_sha256=digest(parsed["goal_objective"].encode()),
            ref=f"codex-app-server:thread/goal/get/{thread}/{expected_turn}@{acquired_at}")
    return output
