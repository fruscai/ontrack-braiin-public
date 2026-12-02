"""Executable discovery and read-only Goal-route diagnostics."""
import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

import goal_route_preflight as route


class GoalRoutePreflight(unittest.TestCase):
    def test_discover_binds_latest_turn_and_stable_chat_without_connector(self):
        async def source(command, _name, observe, _timeout):
            self.assertEqual(command[1:4], ["app-server", "proxy", "--sock"])
            turn = dict(id="fixture:turn", status="completed", startedAt=410, completedAt=420)
            chat = {"thread": {"id": "fixture:thread", "status": {"type": "idle"}}}
            replies = {2: chat, 3: {"data": [turn]}, 4: {"goal": None},
                       5: {"data": [dict(turn, status=after_status)]}, 6: chat}

            async def request(number, method, params):
                self.assertNotIn(method, ("thread/resume", "thread/goal/set", "turn/start"))
                self.assertEqual(params["threadId"], "fixture:thread")
                return replies[number]

            return await observe(request)

        after_status = "completed"
        with patch.object(route, "read_app_server", new=AsyncMock(side_effect=source)):
            response, start, finish, result = asyncio.run(
                route.native_read("fixture:thread", sys.executable, discover_turn=True))
            self.assertEqual(result["thread_status"], "idle")
            self.assertEqual(result["latest_turn"]["completedAt"], 420)
            self.assertEqual(response, {"goal": None})
            self.assertLessEqual(start, finish)
            after_status = "inProgress"
            with self.assertRaisesRegex(ValueError, "changed during independent"):
                asyncio.run(route.native_read("fixture:thread", sys.executable, discover_turn=True))

    def test_expected_turn_brackets_native_read(self):
        def run(after):
            thread, expected = "fixture:thread", "fixture:turn"
            sent = []
            goal = {"goal": {"threadId": thread, "status": "active", "objective": "Review fixture."}}
            send = Mock(side_effect=lambda message: sent.append(json.loads(message)))
            replies = iter(({}, {"thread": {"id": thread}}, {"data": [{"id": expected}]},
                            goal, {"data": [{"id": after}]}))
            process = Mock(returncode=None)
            process.stdin.write = send
            process.stdin.drain = AsyncMock()
            process.wait = AsyncMock()
            process.stdout.readline = AsyncMock(
                side_effect=lambda: json.dumps({"id": sent[-1]["id"], "result": next(replies)}).encode())
            with patch.object(route.asyncio, "create_subprocess_exec",
                              new=AsyncMock(return_value=process)) as launch:
                try:
                    result = asyncio.run(route.native_read(thread, sys.executable, expected))
                finally:
                    self.assertEqual([row["method"] for row in sent],
                                     ["initialize", "initialized", "thread/read", route.TURNS_METHOD,
                                      route.METHOD, route.TURNS_METHOD])
                    self.assertEqual(sent[3]["params"], dict(threadId=thread, limit=1,
                                                            itemsView="notLoaded", sortDirection="desc"))
                    self.assertEqual(sent[5]["params"], sent[3]["params"])
                    self.assertEqual(launch.call_args.args[1:4], ("app-server", "proxy", "--sock"))
                    process.kill.assert_called_once()
                    process.wait.assert_awaited_once()
            self.assertEqual(result[0], goal)
            self.assertLessEqual(result[1], result[2])

        run("fixture:turn")
        with self.assertRaisesRegex(ValueError, "expected latest turn"):
            run("fixture:successor")

    def test_preflight_exports_only_bound_observer_evidence(self):
        def schema(args, **_):
            (Path(args[-1]) / "ClientRequest.json").write_text(json.dumps([route.METHOD, route.TURNS_METHOD]))
            return subprocess.CompletedProcess(args, 0)

        thread, turn, stamp = "fixture:thread", "fixture:turn", 600
        identity = dict(createdAt=450, updatedAt=580, tokensUsed=73, timeUsedSeconds=12)
        goal = {"goal": dict(threadId=thread, status="active", objective="Review fixture.", **identity)}
        with (
            patch.object(route, "resolve_codex", return_value=(sys.executable, "fixture")),
            patch.object(route, "SOCKET", Mock(is_socket=Mock(return_value=True))),
            patch.object(route.subprocess, "run", side_effect=schema),
            patch.object(route.time, "time", return_value=stamp),
            patch.object(route, "native_read", new=AsyncMock(return_value=(goal, stamp, stamp + 1))) as native,
        ):
            result = route.preflight(thread, "local", turn)
            native.assert_awaited_once_with(thread, sys.executable, turn)
            self.assertEqual(result["state"], "native_goal_read")
            evidence = result["observer_evidence"]
            self.assertEqual((evidence["status"], evidence["at"], evidence["confirmed_at"], evidence["turn"]),
                             ("active", stamp, stamp + 1, turn))
            self.assertEqual(evidence["target"], {"id": thread, "host": "local"})
            self.assertEqual(len(evidence["objective_sha256"]), 64)
            self.assertEqual(result["native_identity"], dict(created_at=450, updated_at=580,
                                                               tokens_used=73, time_used_seconds=12))
            self.assertFalse(result["qualifies"] or result["dispatch_authorized"])
            for bad in (dict(updatedAt=601), dict(tokensUsed=True), dict(createdAt=None)):
                forged = dict(goal=dict(goal["goal"], **bad))
                native.return_value = (forged, stamp, stamp + 1)
                self.assertNotIn("native_identity", route.preflight(thread, "local", turn))
            native.return_value = ({"goal": None}, stamp, stamp + 1)
            absent = route.preflight(thread, "local", turn)
            self.assertEqual(absent["state"], "no_native_goal")
            self.assertNotIn("observer_evidence", absent)
            native.return_value = (goal, stamp + 1, stamp)
            self.assertEqual(route.preflight(thread, "local", turn)["state"], "read_unverified")

    def test_missing_binary_stops_before_schema_or_proxy(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(route.shutil, "which", return_value=None),
            patch.object(route, "BUNDLED_CODEX", Path(directory) / "missing"),
            patch.object(route.subprocess, "run") as command,
            patch.object(route, "native_read") as native,
        ):
            result = route.preflight("fixture:thread", "local")
            self.assertEqual(result["state"], "executable_missing")
            self.assertNotIn("goal_status", result)
            command.assert_not_called()
            native.assert_not_called()

    def test_schema_distinguishes_missing_method_from_missing_socket(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def schema(method):
                def command(args, **_):
                    self.assertEqual(args[:4], [sys.executable, "app-server",
                                               "generate-json-schema", "--experimental"])
                    (Path(args[-1]) / "ClientRequest.json").write_text(json.dumps({"method": method}))
                    return subprocess.CompletedProcess(args, 0)
                return command

            with (
                patch.object(route, "resolve_codex", return_value=(sys.executable, "fixture")),
                patch.object(route, "SOCKET", root / "missing.sock"),
                patch.object(route, "native_read") as native,
                patch.object(route.subprocess, "run", side_effect=schema("thread/read")) as command,
            ):
                result = route.preflight("fixture:thread", "local")
                self.assertEqual(result["state"], "method_absent")
                self.assertNotIn("goal_status", result)
                command.side_effect = schema(route.METHOD)
                result = route.preflight("fixture:thread", "local")
                self.assertEqual(result["state"], "method_present_transport_missing")
                self.assertEqual(result["method"], route.METHOD)
                self.assertNotIn("acquired_at", result)
                self.assertFalse(result["qualifies"] or result["dispatch_authorized"])
                native.assert_not_called()

    def test_public_cli_uses_installed_bundle_without_codex_on_path(self):
        if not route.BUNDLED_CODEX.is_file() or route.SOCKET.is_socket():
            self.skipTest("requires the installed bundle and absent control socket")
        env = dict(os.environ, PATH="/usr/bin:/bin")
        self.assertIsNone(shutil.which("codex", path=env["PATH"]))
        entry = Path(__file__).with_name("watch.py")
        output = subprocess.check_output(
            [sys.executable, "-B", str(entry), "--goal-preflight", "fixture:thread",
             "--expected-turn", "fixture:turn"],
            env=env, text=True, timeout=12)
        result = json.loads(output)
        self.assertEqual(result["executable"], str(route.BUNDLED_CODEX.resolve()))
        self.assertEqual(result["executable_source"], "ChatGPT bundle")
        self.assertEqual(result["state"], "method_present_transport_missing")
        self.assertNotIn("goal_status", result)
