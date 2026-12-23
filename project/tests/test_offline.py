#!/usr/bin/env python3
"""Offline tests for `harness`: no vendor CLI, network, or model usage.

python3 tests/test_offline.py
"""

from __future__ import annotations

from contextlib import chdir, nullcontext
from _support import PROJECT, SID, fake_proxy_module, load_cli, load_harness, load_library
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tty
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch
import unittest

HARNESS = PROJECT / "harness"
h = load_harness()
cli = load_cli()


class ParsingTests(unittest.TestCase):
    def test_options_may_be_interspersed(self):
        harness, action, args = cli.parse_cli(
            [
                "new",
                "claude",
                "--model",
                "opus",
                "line 1\nline 2",
                "--effort",
                "high",
                "--name",
                "w",
            ]
        )
        self.assertEqual((harness, action), ("claude", "new"))
        self.assertEqual(
            (args.prompt, args.model, args.effort, args.name),
            ("line 1\nline 2", "opus", "high", "w"),
        )
        _, _, args = cli.parse_cli(["log", "codex", "--n", "25", SID])
        self.assertEqual((args.session_id, args.n), (SID, 25))

    def test_unknown_harness_or_action(self):
        with self.assertRaises(h.HarnessError):
            cli.parse_cli(["gemini", "new", "x"])
        with self.assertRaises(h.HarnessError):
            cli.parse_cli(["claude", "explode", SID])
        with self.assertRaises(h.HarnessError):
            cli.parse_cli(["claude", "steer", SID, "x"])

    def test_session_id_must_be_full_uuid(self):
        self.assertEqual(h.sid(SID.upper()), SID)
        for bad in ("01a1aaab", "not-a-uuid", ""):
            with self.assertRaises(h.HarnessError):
                h.sid(bad)

    def test_prompt_and_name_validation(self):
        self.assertEqual(h.check_prompt("a\r\nb\rc"), "a\r\nb\rc")
        self.assertEqual(h.check_prompt(" a\nb\tc e\u0301 👍🏻 "), " a\nb\tc e\u0301 👍🏻 ")
        for bad in ("", "x\x1b[2J", "x\x03"):
            with self.assertRaises(h.HarnessError):
                h.check_prompt(bad)
        self.assertEqual(h.check_name("worker 1"), "worker 1")
        for bad in ("", "a\nb", "x" * 201):
            with self.assertRaises(h.HarnessError):
                h.check_name(bad)

    def test_cli_reports_errors_without_traceback(self):
        out = subprocess.run(
            [sys.executable, str(HARNESS), "stop", "claude", "nope"], capture_output=True, text=True
        )
        self.assertEqual(out.returncode, 1)
        self.assertIn("full UUID", out.stderr)
        self.assertEqual(out.stdout, "")


class SessionAccessTests(unittest.TestCase):
    """Actual CLI/resolver boundary with temporary namespaces and native metadata fakes."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.rows, self.loaded, self.native_path, self.calls = [], [], None, []
        self.endpoint = "unix:///fixture.sock"
        self.api = h._local_api_module()
        self.proxy = self.api.core._proxy_module()
        self.pages = None
        self.native_id = SID
        owner = self

        def on_open(_harness, _budget, endpoint):
            owner.proxy.validate_endpoint(endpoint)
            owner.calls.append(("endpoint", endpoint))

        def on_request(method, params):
            owner.calls.append((method, dict(params)))
            if method == "thread/loaded/list":
                if owner.pages:
                    return owner.pages(params)
                return {"data": list(owner.loaded), "nextCursor": None}
            if method == "thread/read":
                return {"thread": {"id": owner.native_id, "path": owner.native_path}}
            raise AssertionError("mutating native method " + method)

        for patcher in (
            patch.dict(
                os.environ,
                {
                    "CLAUDE_CONFIG_DIR": str(self.root / "claude"),
                    "CODEX_HOME": str(self.root / "codex"),
                    "HARNESS_STATE_DIR": str(self.root / "locks"),
                },
            ),
            patch.object(h, "cli", return_value=sys.executable),
            patch.object(self.api.core, "_roster", side_effect=lambda *a, **k: list(self.rows)),
            patch.object(
                self.api.core,
                "_proxy_module",
                return_value=fake_proxy_module(
                    on_open=on_open,
                    on_request=on_request,
                    endpoint_identity=((1, 2, 3), (4, 5, 6)),
                ),
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def saved(self, vendor, *, session_id=SID, header_id=SID, archived=False, project="p"):
        if vendor == "claude":
            path = self.root / "claude/projects" / project / (session_id + ".jsonl")
            record = {"sessionId": header_id, "cwd": str(self.root), "type": "user"}
        else:
            directory = "archived_sessions" if archived else "sessions/2026/11/10"
            path = self.root / "codex" / directory / ("rollout-fixture-" + session_id + ".jsonl")
            record = {"type": "session_meta", "payload": {"id": header_id, "cwd": str(self.root)}}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record) + "\n")
        return path

    def job(self, **changes):
        return dict(
            {
                "sessionId": SID,
                "id": SID[:8],
                "kind": "background",
                "startedAt": 123,
                "pid": 456,
                "cwd": str(self.root),
            },
            **changes,
        )

    def resolve(self, vendor=None, endpoint=None, action="attach"):
        return self.api.resolve_cli_target(h, SID, vendor, endpoint, action=action)

    def test_creation_requires_explicit_settings_and_validates_cwd_before_creation(self):
        regular = self.root / "file"
        regular.write_text("fixture")
        workspace, home = self.root / "workspace", self.root / "home"
        workspace.mkdir()
        home.mkdir()
        (self.root / "claude").mkdir()
        isolated_home = patch.dict(
            os.environ,
            {
                "HOME": str(home.resolve()),
                "CLAUDE_CONFIG_DIR": str((self.root / "claude").resolve()),
            },
        )
        isolated_home.start()
        self.addCleanup(isolated_home.stop)
        settings = ["--model", "fixture-model", "--effort", "medium"]
        for vendor in ("claude", "codex"):
            with (
                patch.object(h, vendor + "_new", return_value=SID) as create,
                patch("builtins.print") as emitted,
                patch("sys.stderr"),
            ):
                for missing in (settings[:2], settings[2:], []):
                    with self.assertRaises(SystemExit):
                        cli.main(["new", vendor, "prompt", *missing])
                for invalid in ("", str(regular), str(self.root / "missing")):
                    self.assertEqual(
                        cli.main(["new", vendor, "prompt", *settings, "--cwd", invalid]), 1
                    )
                self.assertFalse(create.called, "invalid input reached worker creation")
                self.assertEqual(
                    cli.main(
                        [
                            "new",
                            vendor,
                            "prompt",
                            *settings,
                            "--name",
                            "fixture-worker",
                            "--cwd",
                            str(workspace),
                        ]
                    ),
                    0,
                    emitted.call_args_list,
                )
                self.assertEqual(
                    create.call_args.args, ("prompt", "fixture-worker", "fixture-model", "medium")
                )
                self.assertEqual(create.call_args.kwargs, {"cwd": str(workspace.resolve())})
                with chdir(workspace):
                    self.assertEqual(
                        cli.main(["new", vendor, "prompt", *settings, "--name", "fixture-worker"]),
                        0,
                        "omitted cwd did not select the invoking workspace",
                    )
                self.assertEqual(
                    create.call_args.kwargs,
                    {"cwd": str(workspace.resolve())},
                    "omitted cwd did not select the invoking workspace",
                )

    def test_claude_creation_passes_explicit_settings_and_cwd_to_the_process(self):
        directory = str(self.root)
        with (
            patch.object(
                h,
                "run",
                return_value=SimpleNamespace(stdout="backgrounded · " + SID[:8], stderr=""),
            ) as run,
            patch.object(h, "wait_until", return_value={"sessionId": SID}),
        ):
            self.assertEqual(h.claude_new("prompt", None, "m-1", "high", cwd=directory), SID)
        self.assertEqual(run.call_args.kwargs["cwd"], directory)
        self.assertEqual(
            run.call_args.args[1], ["--bg", "--model", "m-1", "--effort", "high", "--", "prompt"]
        )

    def test_human_snapshot_uses_the_harness_v1_snapshot_route(self):
        seen = []
        binding = {"vendor": None, "state": "loaded", "endpoint": self.endpoint, "path": None}

        def handle(request, module):
            seen.append(request)
            return {
                "status": "ok",
                "partial": False,
                "truncated": False,
                "reason": "snapshot-observed",
                "data": {"text": "frame", "style": []},
            }

        for vendor in ("claude", "codex"):
            with (
                self.subTest(vendor=vendor),
                patch.object(
                    self.api, "resolve_cli_target", return_value={**binding, "vendor": vendor}
                ),
                patch.object(self.api, "handle_request", side_effect=handle),
                patch.object(h, "tui", side_effect=AssertionError("CLI viewer forbidden")),
                patch("builtins.print") as printed,
            ):
                self.assertEqual(cli.main(["snapshot", vendor, SID, "--timeout", "5"]), 0)
            self.assertEqual(printed.call_args_list[0].args, ("frame",))
        self.assertEqual([r["operation"] for r in seen], ["snapshot", "snapshot"])
        self.assertNotIn("allow_attach", seen[0])
        self.assertEqual(
            {k: seen[1][k] for k in ("allow_attach", "rows", "cols")},
            {"allow_attach": True, "rows": 40, "cols": 132},
        )
        self.assertEqual(seen[1]["target"]["endpoint"], self.endpoint)

    def test_complete_ownership_and_explicit_filters(self):
        self.rows = [self.job()]
        with patch.object(
            self.api.core, "_agy_module", side_effect=AssertionError("implicit agy ownership probe")
        ):
            self.assertEqual(self.resolve()["vendor"], "claude")
        self.loaded = [SID]
        with self.assertRaisesRegex(h.HarnessError, "ambiguous-session-owner"):
            self.resolve()
        self.assertEqual(self.resolve("claude")["job"]["id"], SID[:8])
        self.assertEqual(self.resolve(endpoint=self.endpoint)["vendor"], "codex")
        self.rows, self.loaded = [], []
        self.calls.clear()
        with self.assertRaisesRegex(h.HarnessError, "unknown-session"):
            self.resolve()
        self.assertFalse(any(method == "thread/read" for method, _ in self.calls))

    def test_incomplete_native_coverage_does_not_hide_an_owner(self):
        self.rows = [self.job()]
        for missing in (True, False):
            with self.subTest(missing=missing):
                if missing:
                    guard = patch.object(
                        h,
                        "cli",
                        side_effect=lambda vendor: (
                            "/missing-vendor" if vendor == "codex" else sys.executable
                        ),
                    )
                else:
                    guard = patch.object(
                        self.api.core,
                        "_proxy_module",
                        side_effect=self.api.Unavailable("endpoint unavailable"),
                    )
                with guard:
                    with self.assertRaisesRegex(h.HarnessError, "ownership-incomplete"):
                        self.resolve()
                    self.assertEqual(self.resolve("claude")["vendor"], "claude")
        self.loaded = [SID]
        self.pages = lambda params: {"data": [SID], "nextCursor": "same"}
        with self.assertRaisesRegex(h.HarnessError, "native-loaded-list-incomplete"):
            self.resolve(endpoint=self.endpoint)
        self.pages = None
        with patch.object(self.api.core, "_roster", return_value=[{}]):
            with self.assertRaisesRegex(h.HarnessError, "ownership-roster-identity"):
                self.resolve()

    def test_storage_identity_duplicates_symlinks_and_scan_caps_refuse(self):
        self.saved("claude", header_id="11111111-1111-4111-8111-111111111111")
        with self.assertRaisesRegex(h.HarnessError, "ownership-storage-identity"):
            self.resolve("claude")
        first = self.saved("claude")
        self.saved("claude", project="duplicate")
        with self.assertRaisesRegex(h.HarnessError, "ambiguous-session-storage"):
            self.resolve("claude")
        shutil.rmtree(first.parent.parent / "duplicate")
        link = first.parent.parent / "linked"
        link.symlink_to(first.parent, target_is_directory=True)
        with self.assertRaisesRegex(h.HarnessError, "ownership-storage-symlink"):
            self.resolve("claude")
        link.unlink()
        with self.assertRaisesRegex(h.HarnessError, "deadline"):
            self.api.resolve_cli_target(h, SID, "claude", budget=self.api.Budget(-1))

    def test_large_namespace_requires_complete_streaming_ownership(self):
        active = self.root / "codex/sessions/2026/11/10"
        archived = self.root / "codex/archived_sessions"
        for directory in (active, archived):
            directory.mkdir(parents=True)
            for index in range(6000):
                native_id = f"{index:08x}-0000-4000-8000-000000000000"
                (directory / f"rollout-2026-11-10T00-00-00-{native_id}.jsonl").touch()
        target = self.saved("codex")
        self.native_path = str(target)
        try:
            observed = self.resolve("codex", self.endpoint)
        except h.HarnessError as exc:
            self.fail("complete large namespace must resolve exact ownership: " + str(exc))
        self.assertEqual(
            (observed["session_id"], observed["path"], observed["endpoint"]),
            (SID, str(target), self.endpoint),
            "large namespace selected the wrong association",
        )
        duplicate = self.saved("codex", archived=True)
        self.calls.clear()
        with self.assertRaisesRegex(
            h.HarnessError, "ambiguous-session-storage", msg="late duplicate must refuse ownership"
        ):
            self.resolve("codex", self.endpoint)
        self.assertEqual(self.calls, [], "late duplicate reached native endpoint")
        duplicate.unlink()
        scandir = os.scandir
        for failure in ("unreadable", "deadline"):
            budget = self.api.Budget(25)

            def scan(path):
                if Path(path) == archived:
                    if failure == "unreadable":
                        raise PermissionError("late ownership coverage denied")
                    budget.deadline = 0
                return scandir(path)

            with self.subTest(failure=failure), patch.object(self.api.core.os, "scandir", scan):
                with self.assertRaisesRegex(
                    h.HarnessError,
                    "ownership-incomplete",
                    msg=f"late {failure} coverage must refuse ownership",
                ):
                    self.api.resolve_cli_target(
                        h, SID, "codex", self.endpoint, budget=budget, action="attach"
                    )
            self.assertEqual(self.calls, [], "incomplete late coverage reached native endpoint")

    def test_header_metadata_and_native_path_alias_keep_exact_identity(self):
        saved = self.saved("claude")
        saved.write_text(
            json.dumps({"sessionId": SID, "type": "queue-operation"}) + "\n" + saved.read_text()
        )
        self.rows = [self.job()]
        try:
            observed = self.resolve("claude").get("cwd")
        except h.HarnessError:
            observed = None
        self.assertEqual(observed, str(self.root), "bounded later cwd was refused")
        # A different identity in the bounded prefix never supplies metadata.
        saved.write_text(
            json.dumps({"sessionId": "11111111-1111-4111-8111-111111111111"})
            + "\n"
            + saved.read_text()
        )
        with self.assertRaisesRegex(h.HarnessError, "ownership-storage-identity"):
            self.resolve("claude")
        codex = self.saved("codex")
        alias = self.root / "codex-alias"
        alias.symlink_to(codex.parents[4], target_is_directory=True)
        self.native_path = str(codex.resolve())
        with patch.dict(os.environ, CODEX_HOME=str(alias)):
            try:
                observed = self.resolve("codex", self.endpoint).get("storage_identity")
            except h.HarnessError:
                observed = None
            self.assertEqual(
                observed, (codex.stat().st_dev, codex.stat().st_ino), "canonical alias was refused"
            )
        # A symlink at the reported file itself is not an admitted alias.
        leaf = self.root / "native-alias.jsonl"
        leaf.symlink_to(codex)
        self.native_path = str(leaf)
        with self.assertRaisesRegex(h.HarnessError, "native-storage-association-mismatch"):
            self.resolve("codex", self.endpoint)

    def test_programming_fault_is_not_a_coverage_gap(self):
        with patch.object(
            self.api.storage,
            "_cli_provider_target",
            side_effect=KeyError("fixture programming fault"),
        ):
            caught = None
            try:
                self.resolve()
            except Exception as exc:
                caught = exc
            self.assertIsInstance(caught, KeyError, "programming fault became a coverage outcome")

    def test_codex_saved_requires_exact_endpoint_path_and_archive_is_not_woken(self):
        path = self.saved("codex")
        self.native_path = "/unrelated/rollout-fixture-" + SID + ".jsonl"
        with self.assertRaisesRegex(h.HarnessError, "native-storage-association-mismatch"):
            self.resolve("codex", self.endpoint)
        self.native_path = str(path)
        binding = self.resolve("codex", self.endpoint)
        self.assertEqual((binding["path"], binding["loaded"]), (str(path), False))
        path.unlink()
        self.native_path = str(self.saved("codex", archived=True))
        unarchive = MagicMock(side_effect=self.api.Unavailable("endpoint-unarchive-unqualified"))
        with (
            patch("builtins.print") as output,
            patch.object(h.os, "execvpe") as launch,
            patch.object(self.api.providers, "_codex_unarchive", unarchive),
            patch.object(h.sys.stdin, "isatty", return_value=True),
            patch.object(h.sys.stdout, "isatty", return_value=True),
        ):
            self.assertEqual(cli.main(["attach", "codex", SID]), 1)
        # Archived attach takes the same unarchive route as delivery; its existing
        # endpoint qualification refuses here, before any native exec.
        unarchive.assert_called_once()
        self.assertIn("endpoint-unarchive-unqualified", output.call_args.args[0])
        self.assertFalse(launch.called, "refused target reached native exec")
        # Explicit saved log can remain useful with no daemon; no default RPC.
        self.calls.clear()
        self.assertEqual(self.resolve("codex", action="log")["state"], "archived")
        self.assertEqual(self.calls, [])

    def test_attach_rechecks_incarnation_and_passes_exact_native_argv(self):
        self.rows = [self.job()]
        with (
            patch.object(h.sys.stdin, "isatty", return_value=True),
            patch.object(h.sys.stdout, "isatty", return_value=True),
        ):

            class Executed(Exception):
                pass

            for vendor in ("claude", "codex"):
                self.loaded = [SID]
                with (
                    self.subTest(vendor=vendor),
                    patch.object(h.os, "execvpe", side_effect=Executed) as launch,
                ):
                    with self.assertRaises(Executed):
                        cli.main(
                            ["attach", vendor, SID]
                            + (["--endpoint", self.endpoint] if vendor == "codex" else [])
                        )
                    exe, argv, env = launch.call_args.args
                    expected = (
                        [sys.executable, "attach", SID[:8]]
                        if vendor == "claude"
                        else [
                            sys.executable,
                            "--remote",
                            self.endpoint,
                            "-c",
                            "check_for_update_on_startup=false",
                            "-c",
                            'tui.resume_cwd="session"',
                            "resume",
                            SID,
                        ]
                    )
                    self.assertEqual(
                        (exe, argv, env["CODEX_HOME"]),
                        (sys.executable, expected, str(self.root / "codex")),
                    )
            for changed in (self.job(startedAt=124), self.job(cwd="/changed")):
                reads = iter([[self.job()], [changed]])
                with (
                    self.subTest(changed=json.dumps(changed, sort_keys=True)),
                    patch.object(self.api.core, "_roster", side_effect=lambda *a, **k: next(reads)),
                    patch.object(h.os, "execvpe") as launch,
                    patch("builtins.print"),
                ):
                    self.assertEqual(cli.main(["attach", "claude", SID]), 1)
                self.assertFalse(launch.called, "refused target reached native exec")

    def test_attach_wakes_a_stopped_claude_session_through_the_shared_path(self):
        self.rows = [self.job(pid=None)]
        woken = []

        def ready(request, harness, budget, result):
            woken.append(request["target"]["session_id"])
            return self.job(pid=789, startedAt=999)

        class Executed(Exception):
            pass

        with (
            patch.object(self.api.providers, "_claude_ready", side_effect=ready),
            patch.object(h.os, "execvpe", side_effect=Executed) as launch,
            patch.object(h.sys.stdin, "isatty", return_value=True),
            patch.object(h.sys.stdout, "isatty", return_value=True),
        ):
            with self.assertRaises(Executed):
                cli.main(["attach", "claude", SID])
        self.assertEqual(woken, [SID])
        self.assertEqual(launch.call_args.args[1], [sys.executable, "attach", SID[:8]])

    def test_live_interactive_session_logs_are_readable_and_active_commands_refuse(self):
        self.saved("claude")
        self.rows = [
            {
                "sessionId": SID,
                "kind": "interactive",
                "pid": 321,
                "startedAt": 5,
                "cwd": str(self.root),
            }
        ]
        with patch("builtins.print") as output:
            self.assertEqual(cli.main(["log", "claude", SID]), 0)
        self.assertTrue(output.called)
        with (
            patch("builtins.print") as output,
            patch.object(h.os, "execvpe") as launch,
            patch.object(h.sys.stdin, "isatty", return_value=True),
            patch.object(h.sys.stdout, "isatty", return_value=True),
        ):
            self.assertEqual(cli.main(["attach", "claude", SID]), 1)
        self.assertIn("interactive-claude", output.call_args.args[0])
        self.assertFalse(launch.called, "interactive terminal reached native attach")

    def test_changed_endpoint_and_storage_cannot_rebind(self):
        self.loaded = [SID]
        binding = self.resolve("codex", self.endpoint)
        with patch.object(self.api.core._proxy_module().CodexProxy, "endpoint_identity", "changed"):
            with self.assertRaisesRegex(h.HarnessError, "session-association-changed"):
                self.api.recheck_cli_target(h, binding, self.api.Budget(1), "attach")
        saved = self.saved("claude")
        # A session resumed elsewhere keeps its identity: the live roster cwd governs.
        self.rows = [self.job(cwd="/unrelated")]
        self.assertEqual(self.resolve("claude")["cwd"], "/unrelated")
        self.rows = [self.job()]
        binding = self.resolve("claude")
        replacement = saved.with_suffix(".replacement")
        replacement.write_bytes(saved.read_bytes())
        replacement.replace(saved)
        with self.assertRaisesRegex(h.HarnessError, "session-association-changed"):
            self.api.recheck_cli_target(h, binding, self.api.Budget(1), "attach")

    def test_unreadable_and_changed_storage_are_not_absence(self):
        saved = self.saved("claude")
        with patch.object(
            self.api.core.os, "open", side_effect=PermissionError("fixture denied read")
        ):
            with self.assertRaisesRegex(
                h.HarnessError, "ownership-incomplete.*fixture denied read"
            ):
                self.resolve("claude")
        original = self.api.storage._cli_header

        def changing(*args):
            cwd = original(*args)
            with saved.open("a") as output:
                output.write("{}\n")
            return cwd

        with patch.object(self.api.storage, "_cli_header", side_effect=changing):
            with self.assertRaisesRegex(h.HarnessError, "ownership-storage-changed"):
                self.resolve("claude")

    def test_attach_non_terminal_and_rpc_extra_args_never_discover(self):
        with (
            patch.object(h.sys.stdin, "isatty", return_value=False),
            patch.object(self.api, "resolve_cli_target") as resolve,
            patch.object(cli, "_run_rpc") as rpc,
            patch("builtins.print"),
        ):
            self.assertEqual(cli.main(["attach", SID]), 1)
            self.assertEqual(cli.main(["rpc", "unexpected"]), 1)
        resolve.assert_not_called()
        rpc.assert_not_called()

    def test_stop_uses_exact_endpoint_and_archived_stop_is_native_noop(self):
        path = self.saved("codex")
        self.native_path = str(path)
        self.loaded = [SID]

        def archive(vendor, argv):
            self.assertEqual((vendor, argv), ("codex", ["archive", "--remote", self.endpoint, SID]))
            destination = path.parents[4] / "archived_sessions" / path.name
            destination.parent.mkdir()
            path.replace(destination)

        with patch.object(h, "run", side_effect=archive) as native, patch("builtins.print"):
            self.assertEqual(cli.main(["stop", "codex", SID, "--endpoint", self.endpoint]), 0)
            self.assertEqual(native.call_count, 1)
            native.reset_mock()
            self.calls.clear()
            self.assertEqual(cli.main(["stop", "codex", SID]), 0)
            self.assertFalse(native.called, "archived stop launched a native command")
            self.assertEqual(self.calls, [])
        # If the endpoint-free no-op races back to active, refusal stays typed.
        with (
            patch.object(h, "codex_rollout", return_value=("active", path)),
            patch.object(h, "run") as native,
        ):
            caught = None
            try:
                h.codex_stop(SID, endpoint=None)
            except Exception as exc:
                caught = exc
            self.assertIsInstance(caught, h.HarnessError, "invalid endpoint lost typed refusal")
            self.assertIn("invalid-endpoint", str(caught))
            self.assertFalse(native.called, "invalid endpoint reached archive")

    def test_cli_steer_unarchives_through_the_delivery_route(self):
        self.saved("codex", archived=True)
        calls = []

        def on_request(method, params):
            calls.append((method, params))
            if method == "thread/loaded/list":
                return {"data": [], "nextCursor": None}
            raise AssertionError("unexpected native method " + method)

        with (
            patch.object(
                self.api.core,
                "_proxy_module",
                return_value=fake_proxy_module(on_request=on_request),
            ),
            patch.object(h, "run", side_effect=AssertionError("native CLI forbidden")),
            patch.object(
                self.api.providers,
                "_codex_unarchive",
                side_effect=self.api.Unavailable("endpoint-unarchive-unqualified"),
            ) as unarchive,
        ):
            with self.assertRaisesRegex(h.HarnessError, "endpoint-unarchive-unqualified"):
                self.api._codex_cli_steer(h, SID, "x", self.endpoint)
        unarchive.assert_called_once()
        self.assertEqual(calls, [("thread/loaded/list", {"limit": 100})])

    def test_compaction_selectors_refuse_cross_vendor_before_rpc(self):
        self.rows, self.loaded = [self.job()], [SID]
        with (
            patch.object(
                self.api,
                "handle_request",
                return_value={"status": "ok", "data": {"compaction": {"terminal": "completed"}}},
            ) as native,
            patch("builtins.print") as output,
        ):
            for argv, diagnostic in (
                (["compact-status", "claude", SID, "--turn-id", "t"], "apply only to codex"),
                (["compact-status", "codex", SID, "--boundary-id", "b"], "applies only to claude"),
            ):
                self.assertEqual(cli.main(argv), 1)
                self.assertIn(diagnostic, output.call_args.args[0])
            self.assertFalse(native.called, "cross-vendor selector reached RPC")

    def test_maintenance_cli_exact_scope_budget_and_resolution_refusal(self):
        other = "01a1aaab-9df0-7f00-b89f-ea44e281133e"
        seen_budgets = []

        def resolve(harness, session_id, vendor, endpoint, *, budget, action):
            seen_budgets.append(budget)
            return {"vendor": "codex", "session_id": session_id, "endpoint": self.endpoint}

        with (
            patch.object(self.api, "resolve_cli_target", side_effect=resolve) as resolver,
            patch.object(
                self.api, "handle_request", return_value={"status": "ok", "data": {}}
            ) as native,
            patch("builtins.print"),
        ):
            self.assertEqual(
                cli.main(
                    [
                        "quiescence",
                        "codex",
                        SID,
                        other,
                        "--endpoint",
                        self.endpoint,
                        "--timeout",
                        "2",
                    ]
                ),
                0,
            )
            request = native.call_args.args[0]
            self.assertEqual(
                [t["session_id"] for t in request["scope"]["targets"]],
                [SID, other],
                "CLI must retain every resolved exact target",
            )
            self.assertTrue(
                all(t["endpoint"] == self.endpoint for t in request["scope"]["targets"])
            )
            self.assertIs(seen_budgets[0], seen_budgets[1], "resolution must share one deadline")
            self.assertLessEqual(
                request["timeout_seconds"], 2, "observation cannot renew resolution budget"
            )
            native.reset_mock()
            resolver.side_effect = [
                resolve(h, SID, None, None, budget=seen_budgets[0], action="quiescence"),
                h.HarnessError("ambiguous-cli-session"),
            ]
            self.assertEqual(cli.main(["quiescence", SID, other]), 1)
            self.assertFalse(
                native.called, "one ambiguous member must refuse whole scope before observation"
            )
            resolver.reset_mock()
            self.assertEqual(cli.main(["quiescence", SID, "--timeout", "nan"]), 1)
            self.assertFalse(resolver.called, "invalid timeout must refuse before discovery")
            self.assertEqual(cli.main(["maintenance-plan", "codex", "--component", "cli"]), 0)
            self.assertEqual(native.call_args.args[0]["target"], {"vendor": "codex"})
            self.assertEqual(native.call_args.args[0]["components"], ["cli"])

    def test_listing_filters_and_invalid_deadlines_before_native_calls(self):
        def result(request, harness):
            return {"status": "ok", "data": {"vendors": {"claude": {}, "codex": {}, "agy": {}}}}

        with (
            patch.object(self.api, "handle_request", side_effect=result) as native,
            patch("builtins.print") as output,
        ):
            self.assertEqual(cli.main(["sessions"]), 0)
            self.assertEqual(
                [c.args[0]["target"]["vendor"] for c in native.call_args_list],
                ["claude", "codex"],
                "omitted CLI listing preserves the existing two-provider scope",
            )
            native.reset_mock()
            self.assertEqual(cli.main(["sessions", "codex"]), 0)
            self.assertEqual(
                [c.args[0]["target"] for c in native.call_args_list], [{"vendor": "codex"}]
            )
            native.reset_mock()
            self.assertEqual(cli.main(["sessions", "agy"]), 0)
            self.assertEqual(
                [c.args[0]["target"] for c in native.call_args_list], [{"vendor": "agy"}]
            )
            self.assertEqual(cli.main(["inventory"]), 0)
            self.assertNotIn("target", native.call_args.args[0])
            self.assertEqual(cli.main(["capabilities", "claude"]), 0)
            self.assertEqual(
                json.loads(output.call_args.args[0])["data"]["vendors"], {"claude": {}}
            )
            native.reset_mock()
            for timeout in ("nan", "-1", "26"):
                self.assertEqual(cli.main(["sessions", "--timeout", timeout]), 1)
            with patch.object(self.api, "Budget", return_value=SimpleNamespace(left=lambda: 0.05)):
                self.assertEqual(cli.main(["sessions"]), 1)
            native.assert_not_called()

    def test_listing_preserves_completed_provider_when_shared_budget_expires(self):
        completed = {
            "status": "ok",
            "data": {"sessions": ["fixture"]},
            "target": {"vendor": "claude"},
        }
        for remaining in (0.05, TimeoutError("deadline")):
            with (
                self.subTest(remaining=str(remaining)),
                patch.object(
                    self.api,
                    "Budget",
                    return_value=SimpleNamespace(left=Mock(side_effect=[1, remaining, remaining])),
                ),
                patch.object(self.api, "handle_request", return_value=completed) as native,
                patch("builtins.print") as output,
            ):
                self.assertEqual(cli.main(["sessions"]), 1)
                outcomes = json.loads(output.call_args.args[0])["providers"]
                self.assertEqual(outcomes[0], completed)
                self.assertEqual(
                    (outcomes[1]["target"], outcomes[1]["status"], outcomes[1]["reason"]),
                    ({"vendor": "codex"}, "unavailable", "deadline-exceeded"),
                )
                self.assertEqual(native.call_count, 1)

    def test_native_exec_keeps_terminal_exit_and_releases_setup_lock(self):
        import pty
        import select
        import signal

        native = self.root / "native-client"
        signal_report = self.root / "native-signals.txt"
        lock_source = str(HARNESS.with_name("harness_lock.py"))
        native.write_text(
            "#!" + sys.executable + "\n"
            "import importlib.util,json,os,sys\n"
            f"spec=importlib.util.spec_from_file_location('locks',{lock_source!r})\n"
            "locks=importlib.util.module_from_spec(spec);spec.loader.exec_module(locks)\n"
            f"with locks.session_lock('codex',{SID!r},os.environ['CODEX_HOME']):\n"
            " print(json.dumps({'argv':sys.argv[1:],'tty':os.isatty(0) and os.isatty(1),"
            "'sentinel':os.environ['ACCESS_SENTINEL'],'lock':'available'}),flush=True)\n"
            "sys.exit(37)\n"
        )
        native.chmod(0o700)
        binding = {
            "vendor": "codex",
            "session_id": SID,
            "endpoint": self.endpoint,
            "state": "active",
            "executable": str(native),
        }
        with (
            patch.dict(os.environ, ACCESS_SENTINEL="preserved"),
            patch.object(self.api, "resolve_cli_target", return_value=binding),
            patch.object(self.api, "recheck_cli_target", return_value=binding),
        ):
            child, fd = pty.fork()
            if child == 0:
                try:
                    # pytest captures Python stream objects independently of the
                    # real descriptors that pty.fork just replaced.
                    sys.stdin = os.fdopen(os.dup(0), "r")
                    sys.stdout = os.fdopen(os.dup(1), "w", buffering=1)
                    sys.stderr = os.fdopen(os.dup(2), "w", buffering=1)
                    observed_signals = [
                        getattr(signal, n)
                        for n in ("SIGPIPE", "SIGXFZ", "SIGXFSZ")
                        if hasattr(signal, n)
                    ]
                    for sig in observed_signals:
                        signal.signal(sig, signal.SIG_IGN)
                    native_exec = os.execvpe

                    def capture_exec(*args):
                        signal_report.write_text(
                            json.dumps([int(signal.getsignal(sig)) for sig in observed_signals])
                        )
                        native_exec(*args)

                    os.execvpe = capture_exec
                    os._exit(cli.main(["attach", "codex", SID, "--endpoint", self.endpoint]))
                except BaseException:
                    os._exit(99)
        data, terminal = bytearray(), None
        deadline = time.monotonic() + 5
        try:
            while time.monotonic() < deadline:
                ready, _, _ = select.select([fd], [], [], 0.05)
                if ready:
                    try:
                        chunk = os.read(fd, 65536)
                        data.extend(chunk)
                    except OSError:
                        break
                found, code = os.waitpid(child, os.WNOHANG)
                if found:
                    terminal = code
                    # Drain final output after terminal without another child.
                    while select.select([fd], [], [], 0)[0]:
                        try:
                            chunk = os.read(fd, 65536)
                        except OSError:
                            break
                        if not chunk:
                            break
                        data.extend(chunk)
                    break
            if terminal is None:
                found, code = os.waitpid(child, os.WNOHANG)
                if found:
                    terminal = code
            self.assertIsNotNone(terminal, "owned exec child did not terminate")
        finally:
            if terminal is None:
                os.kill(child, signal.SIGKILL)
                os.waitpid(child, 0)
            os.close(fd)
        self.assertEqual(os.waitstatus_to_exitcode(terminal), 37, data.decode(errors="replace"))
        self.assertTrue(
            all(value == int(signal.SIG_DFL) for value in json.loads(signal_report.read_text())),
            "native exec boundary inherited ignored signals",
        )
        observed = json.loads(data.decode().strip())
        self.assertEqual(
            observed,
            {
                "argv": [
                    "--remote",
                    self.endpoint,
                    "-c",
                    "check_for_update_on_startup=false",
                    "-c",
                    'tui.resume_cwd="session"',
                    "resume",
                    SID,
                ],
                "tty": True,
                "sentinel": "preserved",
                "lock": "available",
            },
        )


class TerminalTextTests(unittest.TestCase):
    def test_log_style_runs_are_literal_and_aligned_to_cleaned_text(self):
        # Claude Code 2.1.322 draws dim text in truecolor grey, not SGR 2; Codex uses SGR 2.
        raw = (
            "\u276f \x1b[38;2;153;153;153m/mcp\x1b[39m ok\r\n"
            "\x1b[2mfaint\x1b[22m \x1b[38;5;244mi\x1b[0m \x1b[31mr\x1b[m "
            "\x1b[38:2::1:2:3mc\x1b[m \x1b[38;2;2;2;2mx\x1b[m \x1b[1;2mb\x1b[0m\x1b[48;5;2my"
        )
        text, runs = h.clean_styled(raw)
        self.assertEqual(text, "\u276f /mcp ok\nfaint i r c x by")
        self.assertEqual(
            [(text[a:b], fg, faint) for a, b, fg, faint in runs],
            [
                ("/mcp", "#999999", False),
                ("faint", None, True),
                ("i", "#808080", False),
                ("r", "red", False),
                ("c", "#010203", False),
                ("x", "#020202", False),
                ("b", None, True),
            ],
        )

    def test_screen_frame_carries_faint_and_colour_through_resets_and_overwrites(self):
        cap = h.ScreenCapture((4, 20))
        cap.write(
            "\x1b[2m\u6f22\u5b57\x1b[22mz  \r\n"
            "\x1b[38;2;153;153;153mgrey\x1b[0m\x1b[2m!\x1b[m\r\n"
            "\x1b[2mold\x1b[m\x1b[3;1Hnew\r\n"
            "\x1b[38;2;2;2;2mn\x1b[m"
        )
        text, runs = cap.screen_frame()
        self.assertEqual(text, cap.screen_text())
        self.assertEqual(text, "\u6f22\u5b57z\ngrey!\nnew\nn")
        self.assertEqual(
            [(text[a:b], fg, faint) for a, b, fg, faint in runs],
            [
                ("\u6f22\u5b57", None, True),
                ("grey", "#999999", False),
                ("!", None, True),
                ("n", "#020202", False),
            ],
        )
        cap.screen.reset()
        cap.write("\x1b[2mq")
        self.assertEqual(cap.screen_frame(), ("q", [[0, 1, None, True]]))
        # Erased cells take no visible fg/faint from the cursor style.
        cap = h.ScreenCapture((2, 10))
        # The erased blanks sit between visible text, so their style would be reported.
        cap.write("abcdefgh\x1b[1;3H\x1b[2m\x1b[38;2;153;153;153m\x1b[K\x1b[m\x1b[1;6Hz")
        self.assertEqual(cap.screen_frame(), ("ab   z", []))

    def test_malformed_sgr_leaves_style_unchanged_in_both_sources(self):
        raw = "\x1b[38;2;9;9;9ma\x1b[38;5;1:2mb\x1b[38;5;300mc\x1b[38;2;1;2mdz"
        text, runs = h.clean_styled(raw)
        self.assertEqual(text, "abcdz")
        self.assertEqual(runs, [[0, 5, "#090909", False]])
        cap = h.ScreenCapture((1, 10))
        cap.write("\x1b[38;2;9;9;9ma\x1b[38;5;300mc")
        self.assertEqual(cap.screen_frame(), ("ac", [[0, 2, "#090909", False]]))

    def test_osc_query_does_not_swallow_screen(self):
        # Regression: the OSC pattern used to run across ESC-backslash
        # terminators and delete everything up to the last one.
        raw = "\x1b]10;?\x1b\\\x1b]11;?\x1b\\\x1b[1;1H? for shortcuts\x1b[2;1Hmore\x1b]0;t\x1b\\"
        self.assertEqual(h.clean_styled(raw)[0], "? for shortcuts" + "more")


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def write_jsonl(self, path: Path, records: list[dict]) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in records))
        return path

    def test_codex_rollout_states(self):
        with patch.dict(os.environ, {"CODEX_HOME": str(self.tmp)}):
            self.assertEqual(h.codex_rollout(SID), ("absent", None))
            active = self.write_jsonl(
                self.tmp / "sessions/2026/11/05" / f"rollout-x-{SID}.jsonl", [{}]
            )
            self.assertEqual(h.codex_rollout(SID), ("active", active))
            active.unlink()
            # Regression: compressed archives (.jsonl.zst) were invisible, so a
            # stopped session looked absent.
            archived = self.tmp / "archived_sessions" / f"rollout-x-{SID}.jsonl.zst"
            archived.parent.mkdir(parents=True)
            archived.write_bytes(b"")
            self.assertEqual(h.codex_rollout(SID), ("archived", archived))

    @unittest.skipIf(shutil.which("zstd") is None, "zstd not installed")
    def test_reads_compressed_rollout(self):
        plain = self.write_jsonl(
            self.tmp / "r.jsonl",
            [{"type": "event_msg", "payload": {"type": "user_message", "message": "hello"}}],
        )
        subprocess.run(["zstd", "-q", str(plain)], check=True)
        lines = h.read_lines(Path(str(plain) + ".zst"))
        self.assertEqual(json.loads(lines[0])["payload"]["message"], "hello")

    def test_claude_log_skips_bookkeeping(self):
        path = self.write_jsonl(
            self.tmp / "t.jsonl",
            [
                {"type": "user", "timestamp": "T1", "message": {"content": "hi"}},
                {
                    "type": "api-request-blob",
                    "content": [{"type": "text", "text": "SYSTEM PROMPT"}],
                },
                {
                    "type": "assistant",
                    "timestamp": "T2",
                    "message": {"content": [{"type": "text", "text": "yo"}]},
                },
                {"type": "system", "subtype": "turn_duration", "durationMs": 5},
                {
                    "type": "system",
                    "subtype": "compact_boundary",
                    "timestamp": "T3",
                    "content": "Compacted",
                },
            ],
        )
        out = h.transcript_tail(path, 10, h.claude_trace_record)
        self.assertEqual(out, "T1 [user] hi\nT2 [assistant] yo\nT3 [system] Compacted")

    def test_codex_prompt_detection(self):
        rec = {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "a\nb"}],
            },
        }
        self.assertTrue(h.codex_has_prompt([rec], "a\nb"))
        self.assertFalse(h.codex_has_prompt([rec], "a"))


try:
    import pyte  # noqa: F401

    HAVE_PYTE = True
except ImportError:
    HAVE_PYTE = False


@unittest.skipUnless(HAVE_PYTE, "pyte not installed")
class SnapshotScreenTests(unittest.TestCase):
    def test_rebuilds_cursor_positioned_screen(self):
        cap = h.ScreenCapture((4, 20))
        cap.write("\x1b[?1049h\x1b[2J\x1b[H\x1b[1;31mtitle\x1b[0m\x1b[3;3Hbody")
        self.assertEqual(cap.screen_text(), "title\n\n  body")

    def test_ignores_keyboard_protocol_sequences_even_when_split(self):
        # Regression from live probes: pyte printed the final byte of these as text.
        cap = h.ScreenCapture((2, 20))
        for chunk in ["ok\x1b[>7u\x1b[>4;0m\x1b[?u", "\x1b[", "<", "u", "\x1b[?6", "n", " done"]:
            cap.write(chunk)
        self.assertEqual(cap.screen_text(), "ok done")

    def test_snapshot_arguments(self):
        _, _, args = cli.parse_cli(["snapshot", "codex", SID, "--cols", "100", "--rows", "30"])
        self.assertEqual((args.cols, args.rows, args.timeout), (100, 30, 10.0))
        with patch("builtins.print"), patch.object(h, "claude_roster") as roster:
            self.assertEqual(cli.main(["snapshot", "claude", SID, "--cols", "100"]), 1)
        roster.assert_not_called()


class CodexFlagsTests(unittest.TestCase):
    def test_flags_use_shared_daemon_and_skip_update_menu(self):
        flags = h.codex_flags()
        self.assertIn("--remote", flags)
        self.assertNotIn("daemon_auto_start", flags)
        self.assertNotIn("--enable", flags)
        self.assertEqual(flags[flags.index("--remote") + 1], "unix://")
        self.assertIn("check_for_update_on_startup=false", flags)

    def test_codex_creation_refuses_unsafe_effort_before_any_process(self):
        with (
            patch.object(h, "codex_new", side_effect=AssertionError("creation reached")),
            patch("sys.stderr"),
        ):
            self.assertEqual(
                cli.main(["new", "codex", "p", "--model", "m", "--effort", 'x"; rm']), 1
            )


class PtyInputTransportTests(unittest.TestCase):
    """Actual PTY modes, no vendor process: unsafe input never emits even framing."""

    def setUp(self):
        self.master, self.slave = os.openpty()
        self.addCleanup(os.close, self.master)
        self.addCleanup(os.close, self.slave)
        tty.setraw(self.slave)
        self.terminal = SimpleNamespace(
            child_fd=self.master,
            isalive=lambda: True,
            send=lambda text: os.write(self.master, text.encode("utf-8")),
        )
        self.previous = getattr(h._operation, "deadline", None)
        self.addCleanup(setattr, h._operation, "deadline", self.previous)

    def fail_without_bytes(self):
        h._operation.deadline = time.monotonic() + 0.025
        before_write = Mock()
        state = {}
        with (
            patch.object(h, "send_terminal") as write,
            patch.object(h, "pump", side_effect=lambda *a: time.sleep(0.001)),
        ):
            with self.assertRaises((h.HarnessError, TimeoutError)):
                h.paste(
                    self.terminal, "literal\r\n🚀", before_write=before_write, stage_state=state
                )
        write.assert_not_called()  # includes opening/closing markers and Enter
        before_write.assert_not_called()
        self.assertFalse(state.get("started", False))
        self.assertFalse(state.get("enter_sent", False))

    def test_each_hazardous_real_terminal_flag_prevents_all_input(self):
        for index, name in [
            (3, "ICANON"),
            (3, "ISIG"),
            (0, "IXON"),
            (0, "IXOFF"),
            (0, "ICRNL"),
            (0, "INLCR"),
            (0, "IGNCR"),
            (0, "ISTRIP"),
        ]:
            flag = getattr(termios, name, 0)
            if not flag:
                continue  # platform lacks this mode, production must likewise ignore absent bits
            with self.subTest(flag=name):
                tty.setraw(self.slave)
                attrs = termios.tcgetattr(self.slave)
                attrs[index] |= flag
                termios.tcsetattr(self.slave, termios.TCSANOW, attrs)
                self.assertTrue(
                    termios.tcgetattr(self.master)[index] & flag,
                    "negative control could not establish hazardous mode",
                )
                self.assertFalse(h.terminal_input_ready(self.terminal))
                self.fail_without_bytes()

    def test_delayed_raw_transition_drains_then_writes_exactly_once(self):
        attrs = termios.tcgetattr(self.slave)
        attrs[3] |= termios.ICANON
        termios.tcsetattr(self.slave, termios.TCSANOW, attrs)
        self.assertFalse(h.terminal_input_ready(self.terminal))
        drain_calls = 0

        def raw_after_drain(*args):
            nonlocal drain_calls
            drain_calls += 1
            if drain_calls == 2:
                tty.setraw(self.slave)
            return True

        h._operation.deadline = time.monotonic() + 1
        writes = []
        callback = Mock(side_effect=lambda: self.assertFalse(writes))
        real_send = h.send_terminal

        def record(p, text):
            writes.append(text)
            real_send(p, text)

        prompt = "literal\r\n e\u0301 👩\u200d💻"
        with (
            patch.object(h, "send_terminal", side_effect=record),
            patch.object(h, "pump", side_effect=raw_after_drain) as drain,
        ):
            h.paste(self.terminal, prompt, before_write=callback)
        callback.assert_called_once()
        self.assertGreater(drain.call_count, 1)
        self.assertTrue(h.terminal_input_ready(self.terminal))
        self.assertEqual(writes, ["\x1b[200~", prompt, "\x1b[201~", "\r"])
        os.set_blocking(self.slave, False)
        self.assertEqual(os.read(self.slave, 4096), "".join(writes).encode("utf-8"))

    def test_dead_child_closed_fd_and_termios_error_emit_zero_bytes(self):
        for failure in ("dead", "closed", "termios"):
            with self.subTest(failure=failure):
                original_fd = self.terminal.child_fd
                self.terminal.isalive = lambda: failure != "dead"
                if failure == "closed":
                    self.terminal.child_fd = -1
                with (
                    patch.object(h.termios, "tcgetattr", side_effect=termios.error("synthetic"))
                    if failure == "termios"
                    else nullcontext()
                ):
                    self.fail_without_bytes()
                self.terminal.child_fd = original_fd

    def test_mode_change_between_attach_and_paste_is_checked_again(self):
        self.assertTrue(h.terminal_input_ready(self.terminal))
        attrs = termios.tcgetattr(self.slave)
        attrs[0] |= termios.IXON
        termios.tcsetattr(self.slave, termios.TCSANOW, attrs)
        self.fail_without_bytes()

    def test_viewer_cleanup_never_escalates_to_sigint_in_cli_mode(self):
        import signal

        alive = iter([True, False])
        terminal = SimpleNamespace(isalive=lambda: next(alive, False), kill=Mock(), close=Mock())
        h._operation.deadline = None
        h.close_tui(terminal)
        terminal.kill.assert_called_once_with(signal.SIGHUP)
        terminal.close.assert_called_once_with(force=False)

        exited = SimpleNamespace(isalive=lambda: False, kill=Mock(), close=Mock())
        h.close_tui(exited)
        exited.kill.assert_not_called()
        exited.close.assert_called_once_with(force=False)

        stubborn_ticks = iter([True, True, True, True, True, False])
        stubborn = SimpleNamespace(
            isalive=lambda: next(stubborn_ticks, False), kill=Mock(), close=Mock()
        )
        with patch.object(h.time, "monotonic", side_effect=[0.0, 0.2, 0.2, 0.21, 0.4]):
            h.close_tui(stubborn)
        self.assertEqual(
            [call.args[0] for call in stubborn.kill.call_args_list],
            [signal.SIGHUP, signal.SIGKILL],
        )
        stubborn.close.assert_called_once_with(force=False)

    def test_cli_prompt_control_bytes_are_restricted_only_for_claude_and_budget_floor_applies(self):
        # Codex and AGY allow literal UTF-8 control characters via CLI steer; Claude refuses.
        api_contract = h._local_api_module()
        api = SimpleNamespace(
            Budget=api_contract.Budget,
            AGY_DELIVERY_TIMEOUT=api_contract.AGY_DELIVERY_TIMEOUT,
            resolve_cli_target=lambda _h, sid_val, vendor, *_a, **_kw: {
                "vendor": vendor,
                "session_id": sid_val,
                "endpoint": "unix:///fixture.sock",
                "state": "active",
            },
            handle_request=MagicMock(return_value={"status": "ok", "data": {}}),
        )
        from contextlib import nullcontext

        for vendor in ("codex", "agy"):
            with (
                self.subTest(vendor=vendor),
                patch.object(h, "_local_api_module", return_value=api),
                patch.object(h, "session_lock", return_value=nullcontext()),
                patch.object(h, "codex_steer") as codex_steer,
                patch("builtins.print"),
            ):
                code = cli.main(["steer", vendor, SID, "a\x1bb"])
                self.assertEqual(code, 0)
                if vendor == "codex":
                    codex_steer.assert_called_once_with(
                        SID, "a\x1bb", endpoint="unix:///fixture.sock"
                    )
                else:
                    request = api.handle_request.call_args.args[0]
                    self.assertEqual(request["prompt"], "a\x1bb")
                    self.assertGreater(
                        request["timeout_seconds"], 369, "AGY steer lost its startup budget"
                    )

        with (
            patch.object(h, "_local_api_module", return_value=api),
            patch.object(h, "claude_steer") as claude_steer,
            patch("sys.stderr"),
        ):
            code = cli.main(["steer", "claude", SID, "a\x1bb"])
        self.assertEqual(code, 1)
        claude_steer.assert_not_called()

        with self.assertRaisesRegex(h.HarnessError, "deadline-exceeded"):
            load_library()._remaining_timeout(SimpleNamespace(left=lambda: 0.05))

    def test_claude_stop_runs_roster_once_and_log_rejects_inode_swap(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "projects" / "work"
            proj.mkdir(parents=True)
            transcript = proj / f"{SID}.jsonl"
            transcript.write_text(json.dumps({"type": "user", "message": {"content": "hi"}}) + "\n")
            with (
                patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(root)}),
                patch.object(h, "session_lock", return_value=nullcontext()),
                patch.object(h, "claude_roster", return_value=[]) as roster,
            ):
                h.claude_stop(SID)
            self.assertEqual(roster.call_count, 1)

            before = transcript.stat()
            replacement = proj / "new.jsonl"
            replacement.write_text(
                json.dumps({"type": "user", "message": {"content": "swapped"}}) + "\n"
            )
            replacement.replace(transcript)
            with self.assertRaisesRegex(h.HarnessError, "session-association-changed"):
                h.transcript_tail(
                    transcript,
                    10,
                    h.claude_trace_record,
                    expected_identity=(before.st_dev, before.st_ino),
                )


class LibraryApiBoundaryTests(unittest.TestCase):
    EXPECTED_PUBLIC = frozenset(
        {"execute", "create_worker", "act_on_session", "resolve_scope", "HarnessError"}
    )

    def test_public_exports_and_cli_ast_boundary(self):
        import ast

        lib = load_library()
        self.assertEqual(set(lib.__all__), self.EXPECTED_PUBLIC)
        self.assertEqual(len(lib.__all__), len(self.EXPECTED_PUBLIC))

        tree = ast.parse((PROJECT / "harness").read_text(encoding="utf-8"))
        stdlib = sys.stdlib_module_names | {"__future__"}
        forbidden_stdlib = {
            "ctypes",
            "fcntl",
            "importlib",
            "os",
            "runpy",
            "select",
            "signal",
            "subprocess",
            "termios",
            "threading",
        }
        lib_aliases = set()
        imported_public_aliases = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    self.assertNotIn(top, forbidden_stdlib)
                    if top == "harness_library":
                        lib_aliases.add(alias.asname or top)
                    else:
                        self.assertIn(top, stdlib, f"non-stdlib CLI import: {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                top = (node.module or "").split(".", 1)[0]
                self.assertNotIn(top, forbidden_stdlib)
                if top == "harness_library":
                    self.assertEqual(node.module, "harness_library")
                    for alias in node.names:
                        self.assertIn(alias.name, self.EXPECTED_PUBLIC)
                        imported_public_aliases.add(alias.asname or alias.name)
                else:
                    self.assertIn(top, stdlib, f"non-stdlib CLI import: {node.module}")
            elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                if node.value.id in lib_aliases:
                    self.assertIn(node.attr, self.EXPECTED_PUBLIC)
                if node.value.id in imported_public_aliases:
                    self.assertFalse(
                        node.attr.startswith("_"),
                        f"private attribute traversal forbidden: {node.value.id}.{node.attr}",
                    )

    def test_real_cli_runs_against_isolated_five_name_stub_with_siblings_absent(self):
        import shutil

        stub_source = r"""
import json, os
from pathlib import Path

__all__ = ("execute", "create_worker", "act_on_session", "resolve_scope", "HarnessError")

class HarnessError(Exception):
    pass

def _record(name, payload):
    with Path(os.environ["STUB_LOG"]).open("a", encoding="utf-8") as out:
        out.write(json.dumps({"fn": name, "payload": payload}) + "\n")

def execute(request):
    _record("execute", {"request": request})
    if not isinstance(request, dict) or not request:
        return {"protocol": "harness.v1", "operation": None, "target": None, "correlation": None, "status": "invalid", "dispatch": "not_started", "evidence": [], "cleanup": "not_needed", "reason": "invalid-request", "observed_at": "2026-12-10T00:00:00Z", "data": {}, "partial": False, "truncated": False}
    if request.get("operation") == "capabilities":
        return {"protocol": "harness.v1", "operation": "capabilities", "status": "ok", "data": {"vendors": {"claude": {"ok": True}, "codex": {"ok": True}}}}
    if request.get("force_invalid"):
        return {"protocol": "harness.v1", "operation": request.get("operation"), "target": None, "correlation": None, "status": "invalid", "reason": "invalid-request"}
    return {"protocol": "harness.v1", "operation": request.get("operation"), "status": "ok", "data": {"echo": request}}

def create_worker(provider, prompt, *, model, effort, cwd=None, name=None, project=None, receipt_path=None, execution_mode=None):
    _record("create_worker", {"provider": provider, "prompt": prompt, "model": model, "effort": effort, "cwd": cwd, "name": name, "project": project, "receipt_path": receipt_path, "execution_mode": execution_mode})
    if name == "fail-partial":
        return {"status": "uncertain", "session_id": "01a1aaab-9df0-7f00-b89f-ea44e281133f", "reason": "receipt-failed", "receipt": "/tmp/r.json"}
    return {"status": "ok", "session_id": "01a1aaab-9df0-7f00-b89f-ea44e281133f"}

def resolve_scope(operation, **kwargs):
    _record("resolve_scope", {"operation": operation, **kwargs})
    if operation == "sessions":
        if kwargs.get("timeout_seconds") == 1.0:
            return {"providers": [{"status": "ok", "target": {"vendor": "claude"}}, {"status": "unavailable", "reason": "deadline-exceeded", "target": {"vendor": "codex"}}], "coverage": "bounded-provider-pages"}
        return {"providers": [{"status": "ok", "target": {"vendor": kwargs.get("provider") or "claude"}}], "coverage": "bounded-provider-pages"}
    return {"targets": [{"vendor": "codex", "session_id": sid, "endpoint": "unix:///stub.sock"} for sid in kwargs["session_ids"]], "timeout_seconds": 9.5}

def act_on_session(action, session_id, **kwargs):
    _record("act_on_session", {"action": action, "session_id": session_id, **kwargs})
    vendor = kwargs.get("provider") or "claude"
    if action == "attach":
        return {"vendor": vendor, "session_id": session_id}
    if action == "log":
        return {"vendor": vendor, "session_id": session_id, "text": "line1\nline2", "partial": True, "truncated": False}
    if action == "snapshot":
        return {"vendor": vendor, "session_id": session_id, "text": "screen-frame", "partial": True, "truncated": True}
    if action in {"steer", "rename", "stop"} and vendor != "agy":
        return {"vendor": vendor, "session_id": session_id}
    if action == "compact":
        terminal = "pending" if kwargs.get("timeout_seconds") == 5.0 else "completed"
        return {"vendor": vendor, "session_id": session_id, "result": {"status": "ok", "data": {"compaction": {"terminal": terminal}}}}
    return {"vendor": vendor, "session_id": session_id, "result": {"status": "ok", "data": {"action": action}}}
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle = root / "bundle"
            bundle.mkdir()
            shutil.copy2(PROJECT / "harness", bundle / "harness")
            (bundle / "harness_library.py").write_text(stub_source, encoding="utf-8")
            link_dir = root / "links"
            link_dir.mkdir()
            symlink = link_dir / "harness"
            symlink.symlink_to(bundle / "harness")
            # Decoys in cwd and PYTHONPATH must never shadow the sibling stub.
            decoy_cwd = root / "cwd"
            decoy_pypath = root / "pypath"
            decoy_cwd.mkdir()
            decoy_pypath.mkdir()
            for decoy_dir in (decoy_cwd, decoy_pypath):
                (decoy_dir / "harness_library.py").write_text(
                    "raise RuntimeError('ambient decoy must not load')\n", encoding="utf-8"
                )
            log_path = root / "calls.jsonl"
            env = {
                "PATH": os.environ.get("PATH", ""),
                "STUB_LOG": str(log_path),
                "PYTHONPATH": str(decoy_pypath),
            }

            def run_cli(argv, *, stdin_data=None, use_symlink=False):
                log_path.write_text("", encoding="utf-8")
                cmd = [sys.executable, str(symlink if use_symlink else bundle / "harness"), *argv]
                if not use_symlink:
                    cmd.insert(1, "-I")
                proc = subprocess.run(
                    cmd,
                    input=stdin_data,
                    text=True,
                    capture_output=True,
                    cwd=decoy_cwd,
                    env=env,
                )
                calls = [
                    json.loads(line)
                    for line in log_path.read_text(encoding="utf-8").splitlines()
                    if line
                ]
                return proc, calls

            # 1. rpc via symlink with ambient decoys in cwd & PYTHONPATH
            proc, calls = run_cli(
                ["rpc"],
                stdin_data='{"protocol":"harness.v1","operation":"capabilities"}\n',
                use_symlink=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(proc.stdout.endswith("\n"))
            self.assertEqual(json.loads(proc.stdout)["status"], "ok")
            self.assertEqual(calls[0]["fn"], "execute")

            # malformed, non-mapping, oversized rpc -> execute({}) -> exit 2
            for bad_input in ("{", "[]", " " * (1024 * 1024 + 1)):
                proc, calls = run_cli(["rpc"], stdin_data=bad_input)
                self.assertEqual(proc.returncode, 2)
                self.assertEqual(json.loads(proc.stdout)["status"], "invalid")
                self.assertEqual(calls, [{"fn": "execute", "payload": {"request": {}}}])

            # extra rpc args -> exit 1, zero calls
            proc, calls = run_cli(["rpc", "extra"])
            self.assertEqual(proc.returncode, 1)
            self.assertEqual(calls, [])

            # 2. new (UUID output, --json, and partial-created error stderr)
            proc, calls = run_cli(
                [
                    "new",
                    "agy",
                    "--model",
                    "m",
                    "--effort",
                    "low",
                    "--execution-mode",
                    "auto",
                    "--name",
                    "w",
                    "hello",
                ]
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), SID)
            self.assertEqual(calls[0]["fn"], "create_worker")
            self.assertEqual(calls[0]["payload"]["execution_mode"], "auto")

            proc, _ = run_cli(
                ["new", "claude", "--model", "m", "--effort", "low", "--name", "fail-partial", "hi"]
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn(f"created session {SID}", proc.stderr)
            self.assertIn("receipt: /tmp/r.json", proc.stderr)

            # 3. structured ops (capabilities vendor filtering, update, inventory)
            proc, calls = run_cli(["capabilities", "claude"])
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout)["data"]["vendors"], {"claude": {"ok": True}})
            self.assertEqual(calls[0]["fn"], "execute")

            proc, calls = run_cli(["update", "codex", "--all", "--dry-run"])
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(calls[0]["payload"]["request"]["components"], ["cli", "daemon"])

            # 4. existing-session mutations, controls, log, snapshot, attach
            proc, calls = run_cli(["steer", "claude", SID, "go"])
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout.strip(), SID)
            self.assertEqual(calls[0]["fn"], "act_on_session")
            self.assertEqual(calls[0]["payload"]["action"], "steer")

            proc, calls = run_cli(["steer", "agy", SID, "go"])
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout)["status"], "ok")

            proc, calls = run_cli(["compact", "claude", SID, "--timeout", "5"])
            self.assertEqual(proc.returncode, 1)
            self.assertEqual(calls[0]["payload"]["action"], "compact")

            proc, calls = run_cli(["log", "agy", "--n", "5", SID])
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout, "line1\nline2\n")
            self.assertIn("bounded native transcript tail", proc.stderr)

            proc, calls = run_cli(["snapshot", "claude", SID])
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout, "screen-frame\n")
            self.assertIn("only the newest text fit", proc.stderr)
            self.assertIn("recent native terminal log", proc.stderr)

            proc, calls = run_cli(["attach", "codex", SID, "--endpoint", "unix:///stub.sock"])
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(calls[0]["fn"], "act_on_session")
            self.assertEqual(calls[0]["payload"]["action"], "attach")
            self.assertEqual(calls[0]["payload"]["endpoint"], "unix:///stub.sock")

            # 5. multi-session scope (quiescence and sessions via resolve_scope)
            proc, calls = run_cli(["quiescence", "codex", SID, "--endpoint", "unix:///stub.sock"])
            self.assertEqual(proc.returncode, 0)
            self.assertEqual([c["fn"] for c in calls], ["resolve_scope", "execute"])
            self.assertEqual(calls[1]["payload"]["request"]["timeout_seconds"], 9.5)

            proc, calls = run_cli(["sessions", "--timeout", "1"])
            self.assertEqual(proc.returncode, 1)
            self.assertEqual(calls[0]["fn"], "resolve_scope")
            self.assertEqual(calls[0]["payload"]["operation"], "sessions")
            body = json.loads(proc.stdout)
            self.assertEqual(body["coverage"], "bounded-provider-pages")
            self.assertEqual(body["providers"][1]["reason"], "deadline-exceeded")

    def test_library_import_has_no_side_effects_and_preserves_state_across_calls(self):
        import hashlib

        # Fresh isolated process: importing harness_library touches no subprocesses or homes.
        probe = r"""
import json, os, subprocess, sys
def _forbid(*a, **k):
    raise AssertionError("forbidden side effect during import")
subprocess.Popen = _forbid
subprocess.run = _forbid
os.execvpe = _forbid
sys.path.insert(0, sys.argv[1])
import harness_library
print(json.dumps(sorted(harness_library.__all__)))
"""
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": tmp,
                "CLAUDE_CONFIG_DIR": str(Path(tmp) / "missing-claude"),
                "CODEX_HOME": str(Path(tmp) / "missing-codex"),
                "HARNESS_AGY_HOME": str(Path(tmp) / "missing-agy"),
            }
            proc = subprocess.run(
                [sys.executable, "-I", "-c", probe, str(PROJECT)],
                text=True,
                capture_output=True,
                env=env,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout), sorted(self.EXPECTED_PUBLIC))

        # State restoration across repeated public calls after success and exception.
        lib = load_library()
        api = h._local_api_module()
        vars(h._operation).clear()
        self.assertEqual(vars(h._operation), {})

        def poison_and_raise(request, harness):
            harness._operation.binding = {"vendor": "claude", "session_id": SID}
            harness._operation.action = "steer"
            harness._operation.deadline = 12345.0
            raise RuntimeError("boom")

        with patch.object(api, "handle_request", side_effect=poison_and_raise):
            with self.assertRaises(RuntimeError):
                lib.execute({"protocol": "harness.v1", "operation": "capabilities"})
        self.assertEqual(vars(h._operation), {})

        with self.assertRaises(lib.HarnessError):
            lib.act_on_session("steer", "not-a-uuid", prompt="hi")
        self.assertEqual(vars(h._operation), {})

        # Capabilities artifact hashes include executable, public library, runtime and siblings.
        caps = lib.execute({"protocol": "harness.v1", "operation": "capabilities"})
        self.assertEqual(caps["status"], "ok")
        artifacts = caps["data"]["artifacts_sha256"]
        for name in (
            "harness",
            "harness_library.py",
            "harness_runtime.py",
            "harness_api.py",
            "harness_core.py",
            "requirements.txt",
        ):
            self.assertIn(name, artifacts)
            expected = hashlib.sha256((PROJECT / name).read_bytes()).hexdigest()
            self.assertEqual(artifacts[name], expected)

        # Standalone RPC wire parity with library execute().
        proc = subprocess.run(
            [sys.executable, "-B", str(PROJECT / "harness"), "rpc"],
            input=json.dumps({"protocol": "harness.v1", "operation": "capabilities"}) + "\n",
            text=True,
            capture_output=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        wire = json.loads(proc.stdout)
        self.assertEqual(wire["status"], "ok")
        self.assertEqual(wire["data"]["artifacts_sha256"], artifacts)

    def test_agy_settings_execution_mode_auto_sets_session_local_and_omission_reads(self):
        import io

        api = h._local_api_module()
        seen = []

        def fake_handle(request, harness):
            seen.append(dict(request))
            return {"status": "ok", "data": {"operation": request["operation"]}}

        with tempfile.TemporaryDirectory() as tmp:
            agy_home = Path(tmp) / "agy-home"
            agy_home.mkdir()
            with (
                patch.dict(os.environ, {"HARNESS_AGY_HOME": str(agy_home)}),
                patch.object(
                    api,
                    "resolve_cli_target",
                    return_value={"vendor": "agy", "session_id": SID},
                ) as resolve,
                patch.object(api, "handle_request", side_effect=fake_handle),
                patch("sys.stdout", new_callable=io.StringIO),
                patch("sys.stderr", new_callable=io.StringIO),
            ):
                # Explicit --execution-mode auto dispatches session-local settings_update (abd6072).
                self.assertEqual(cli.main(["settings", "agy", SID, "--execution-mode", "auto"]), 0)
                self.assertEqual(seen[-1]["operation"], "settings_update")
                self.assertEqual(seen[-1]["target"], {"vendor": "agy", "session_id": SID})
                self.assertEqual(seen[-1]["execution_mode"], "auto")
                self.assertNotIn("model", seen[-1])
                self.assertNotIn("effort", seen[-1])

                # Omission dispatches read-only settings_read.
                self.assertEqual(cli.main(["settings", "agy", SID]), 0)
                self.assertEqual(seen[-1]["operation"], "settings_read")
                self.assertNotIn("execution_mode", seen[-1])

                # Model and effort flags still trigger settings_update without execution_mode.
                self.assertEqual(
                    cli.main(
                        ["settings", "agy", SID, "--model", "fixture-model", "--effort", "low"]
                    ),
                    0,
                )
                self.assertEqual(seen[-1]["operation"], "settings_update")
                self.assertEqual(seen[-1]["model"], "fixture-model")
                self.assertEqual(seen[-1]["effort"], "low")
                self.assertNotIn("execution_mode", seen[-1])

                # Non-agy target still refuses --execution-mode before discovery.
                resolve.reset_mock()
                self.assertEqual(
                    cli.main(["settings", "claude", SID, "--execution-mode", "auto"]), 1
                )
                resolve.assert_not_called()

            # No global settings file or permission policy directory was created or modified.
            self.assertEqual(list(agy_home.iterdir()), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
