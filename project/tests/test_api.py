#!/usr/bin/env python3
"""Offline contract checks. Vendor calls are confined to rejecting fake CLIs."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from _support import (
    ByteProxyFixture,
    OTHER,
    PROJECT,
    SID,
    fake_proxy_module,
    load_api,
    load_cli,
    load_harness,
    load_proxy,
)
import json
import errno
import hashlib
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch, MagicMock


def verified_post_identity(request, h, budget, job, result):
    """Stand-in for a passed post-attach recheck: the attach is then verified."""
    result["data"]["lifecycle"]["attach"]["outcome"] = "identity_verified"


class ApiCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.h = load_harness()
        cls.cli_module = load_cli()
        cls.api = load_api()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.calls = self.root / "calls.jsonl"
        self.roster = self.root / "roster.json"
        self.roster.write_text("[]")
        self.fake = self.root / "vendor"
        self.fake.write_text(
            "#!"
            + sys.executable
            + "\n"
            + """import json, os, sys, time
with open(os.environ["HARNESS_TEST_CALL_LOG"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
time.sleep(float(os.environ.get("HARNESS_TEST_DELAY", "0")))
if len(sys.argv)>1 and sys.argv[1]=="agents":
    print(open(os.environ["HARNESS_TEST_ROSTER"]).read())
elif len(sys.argv)>1 and sys.argv[1] in ("respawn", "--bg") and os.environ.get("HARNESS_TEST_ROSTER_AFTER_RESPAWN"):
    if os.environ.get("HARNESS_TEST_CWD_LOG"):
        open(os.environ["HARNESS_TEST_CWD_LOG"], "a").write(os.getcwd() + "\\n")
    open(os.environ["HARNESS_TEST_ROSTER"], "w").write(open(os.environ["HARNESS_TEST_ROSTER_AFTER_RESPAWN"]).read())
    print(os.environ.get("HARNESS_TEST_WAKE_OUTPUT", "respawned"))
elif len(sys.argv)>1 and sys.argv[1]=="logs":
    print(os.environ.get("HARNESS_TEST_LOG_TEXT", "SYNTHETIC TERMINAL OUTPUT"))
    replacement=os.environ.get("HARNESS_TEST_ROSTER_AFTER_LOGS")
    if replacement:
        open(os.environ["HARNESS_TEST_ROSTER"], "w").write(open(replacement).read())
else:
    print("FAKE_VENDOR_REFUSED",file=sys.stderr)
    sys.exit(64)
"""
        )
        self.fake.chmod(0o755)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for name in ("claude", "codex"):
            (self.bin / name).symlink_to(self.fake)
        lsof = self.bin / "lsof"
        lsof.write_text(
            "#!/bin/sh\n"
            'if [ -n "$HARNESS_TEST_LSOF" ]; then cat "$HARNESS_TEST_LSOF"; exit $(cat "$HARNESS_TEST_LSOF.rc" 2>/dev/null || echo 0); fi\n'
            "exit 1\n"
        )
        lsof.chmod(0o755)
        self.env = {
            "CLAUDE_CONFIG_DIR": str(self.root / "claude"),
            "CODEX_HOME": str(self.root / "codex"),
            "HARNESS_CLAUDE_BIN": str(self.fake),
            "HARNESS_CODEX_BIN": str(self.fake),
            "HARNESS_AGY_BIN": str(self.fake),
            "HARNESS_AGY_HOME": str(self.root / "gemini"),
            "HARNESS_TEST_CALL_LOG": str(self.calls),
            "HARNESS_TEST_ROSTER": str(self.roster),
            "HARNESS_STATE_DIR": str(self.root / "harness-state"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PATH": str(self.bin) + os.pathsep + os.defpath,
        }
        self.environ = patch.dict(os.environ, self.env)
        self.environ.start()
        self.addCleanup(self.environ.stop)
        # Conventional lookup must never borrow an installed host decoder.
        decoder_search = patch.object(self.api.core, "ZSTD_MACOS_SEARCH_PATH", str(self.bin))
        decoder_search.start()
        self.addCleanup(decoder_search.stop)

    def request(self, operation="observe", vendor="claude", **kw):
        target = {"vendor": vendor, "session_id": SID}
        if vendor == "codex":
            target["endpoint"] = "unix://" + str(self.root / "daemon.sock")
        return {
            "protocol": "harness.v1",
            "operation": operation,
            "target": target,
            "correlation": "attempt-123",
            "timeout_seconds": 1,
            **kw,
        }

    def invoke(self, req):
        result = self.api.handle_request(req, self.h)
        self.assertEqual(result["protocol"], "harness.v1")
        self.assertIn(result["status"], ("ok", "unavailable", "invalid", "uncertain"))
        self.assertIn(result["dispatch"], ("not_started", "possible", "queued", "confirmed"))
        self.assertIn("cleanup", result)
        self.assertIsInstance(result["evidence"], list)
        return result

    def cli(self, text):
        return subprocess.run(
            [sys.executable, "-B", str(PROJECT / "harness"), "rpc"],
            input=text,
            text=True,
            capture_output=True,
            timeout=5,
            env=dict(os.environ),
        )

    def records(self, vendor, records, sid=SID, archived=False):
        if vendor == "claude":
            path = self.root / "claude" / "projects" / "isolated" / (sid + ".jsonl")
        else:
            sub = "archived_sessions" if archived else "sessions"
            path = self.root / "codex" / sub / ("rollout-test-" + sid + ".jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in records))
        return path

    def native_calls(self):
        return (
            [json.loads(s) for s in self.calls.read_text().splitlines()]
            if self.calls.exists()
            else []
        )

    def assert_no_mutation(self):
        for argv in self.native_calls():
            allowed = (
                argv[0] == "agents"
                or (len(argv) == 2 and argv[0] == "logs" and argv[1] == "native-short")
                or argv[:2] == ["app-server", "proxy"]
                or argv[:3] == ["app-server", "daemon", "version"]
            )
            self.assertTrue(allowed, "diagnostic invoked a native mutation: " + repr(argv))


class MaintenanceTests(ApiCase):
    def request_maintenance(self, operation="quiescence", **kwargs):
        return {"protocol": "harness.v1", "operation": operation, "timeout_seconds": 1, **kwargs}

    def targets(self, count=2, long=False):
        return [
            {
                "vendor": "codex",
                "session_id": f"01a1aaab-9df0-7f00-b89f-{i:012d}",
                "endpoint": "unix:///" + ("x" * 3900 if long else "tmp") + f"/{i}.sock",
            }
            for i in range(count)
        ]

    def sample(self, states, cleanups=None):
        rows = iter(zip(states, cleanups or ["ok"] * len(states)))

        def activity(request, h, budget, result):
            state, cleanup = next(rows)
            result.update(
                cleanup=cleanup,
                partial=state == "unknown",
                data={
                    "identity": dict(request["target"]),
                    "activity": {
                        "state": state,
                        "reason": "synthetic-" + state,
                        "source": "fake-native",
                        "observed_at": "2026-11-10T00:00:00Z",
                    },
                },
            )

        return activity

    def test_maintenance_validation_refuses_ambiguous_scope_and_extra_controls(self):
        target = self.targets(1)[0]
        requests = [
            self.request_maintenance(
                scope={"targets": [target, dict(target, endpoint="unix:///else.sock")]}
            ),
            self.request_maintenance(target={"vendor": "codex"}, scope={"targets": [target]}),
            self.request_maintenance(scope={"targets": [dict(target, endpoint=None)]}),
            self.request_maintenance(scope={"targets": []}),
            self.request_maintenance(scope={"targets": [target]}, max_bytes=4096),
            self.request_maintenance("release_check", channel="stable"),
            self.request_maintenance("release_check", components=["cli", "cli"]),
            self.request_maintenance("release_check", url="https://example.invalid"),
            self.request_maintenance(
                "maintenance_plan", target={"vendor": "claude"}, scope={"targets": [target]}
            ),
        ]
        with patch.object(
            self.api.maintenance, "_maintenance", side_effect=AssertionError("must validate first")
        ):
            for index, request in enumerate(requests):
                with self.subTest(case=str(index)):
                    self.assertEqual(
                        self.invoke(request)["status"],
                        "invalid",
                        "unsafe maintenance shape reached observation",
                    )
        self.assertFalse(self.native_calls(), "invalid maintenance cannot invoke provider")

    def test_quiescence_requires_every_native_idle_and_aggregates_cleanup(self):
        for states, cleanup, expected, expected_cleanup in (
            (["idle", "idle"], ["ok", "not_needed"], True, "ok"),
            (["executing", "unknown"], ["ok", "not_needed"], False, "ok"),
            (["idle", "unknown"], ["ok", "not_needed"], None, "ok"),
            (["idle", "idle"], ["ok", "failed"], None, "failed"),
            (["idle", "idle"], ["unknown", "not_needed"], None, "unknown"),
        ):
            with self.subTest(states="/".join(states), cleanup="/".join(cleanup)):
                with patch.object(
                    self.api.maintenance, "_activity", side_effect=self.sample(states, cleanup)
                ) as native:
                    result = self.invoke(
                        self.request_maintenance(scope={"targets": self.targets()})
                    )
                self.assertIs(
                    result["data"]["scope"]["quiescent"],
                    expected,
                    "incomplete activity cannot certify idle",
                )
                self.assertEqual(
                    result["cleanup"], expected_cleanup, "member cleanup must reach envelope"
                )
                self.assertEqual(result["status"], "unavailable" if expected is None else "ok")
                self.assertEqual(
                    [c.args[0]["target"] for c in native.call_args_list], self.targets()
                )
                self.assertEqual(result["data"]["scope"]["cooperative_lock_state"], "not-observed")
                self.assertEqual(result["dispatch"], "not_started")
                if "unknown" in states:
                    index = states.index("unknown")
                    scope = result["data"]["scope"]
                    self.assertEqual(
                        (scope["members"][index]["reason"], scope["coverage_gaps"][-1]),
                        ("synthetic-unknown", {"member": index, "reason": "synthetic-unknown"}),
                        "unknown native reason must survive aggregation and coverage",
                    )
        claude = {"vendor": "claude", "session_id": SID}
        with patch.object(
            self.api.maintenance, "_activity", side_effect=self.sample(["idle"])
        ) as native:
            self.invoke(self.request_maintenance(scope={"targets": [claude]}))
        self.assertEqual(
            native.call_args.args[0]["target"], claude, "Claude target must remain exact"
        )

    def test_quiescence_budget_retains_unattempted_and_fair_shares(self):
        observed = []

        def stall(request, h, budget, result):
            observed.append(budget.left())
            raise TimeoutError("synthetic timeout")

        with patch.object(self.api.maintenance, "_activity", side_effect=stall):
            result = self.invoke(self.request_maintenance(scope={"targets": self.targets(3)}))
        self.assertLess(observed[0], 0.5, "first member must not consume the whole scope budget")
        self.assertEqual(len(result["data"]["scope"]["members"]), 3)
        self.assertIsNone(result["data"]["scope"]["quiescent"], "deadline cannot certify all-idle")
        expired = self.api.Budget(0)
        result = self.api.response({"operation": "quiescence"})
        with patch.object(
            self.api.maintenance, "_activity", side_effect=AssertionError("expired observation")
        ):
            self.api.maintenance._quiescence(
                {"scope": {"targets": self.targets()}}, self.h, expired, result
            )
        self.assertEqual(result["data"]["scope"]["observed"], 0)
        self.assertEqual(len(result["data"]["scope"]["coverage_gaps"]), 2)

    def test_quiescence_byte_loss_invalidates_positive_aggregate(self):
        targets = self.targets(50, long=True)
        with patch.object(
            self.api.maintenance, "_activity", side_effect=self.sample(["idle"] * 50)
        ):
            result = self.invoke(
                self.request_maintenance(scope={"targets": targets}, max_bytes=8192)
            )
        scope = result["data"]["scope"]
        self.assertLessEqual(
            len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()) + 1, 8192
        )
        self.assertIsNone(scope["quiescent"], "lost scope evidence must invalidate true")
        self.assertEqual(scope["requested"], 50)
        self.assertEqual(scope["coverage_gaps"], ["response-limit"])
        self.assertTrue(result["partial"] and result["truncated"])
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(len(scope["digest"]), 64)

    def release_value(self, vendor="codex"):
        if vendor == "agy":
            return {
                "$schema": "https://antigravity.google/schemas/v1/releases.json",
                "schemaVersion": 1,
                "latest": {"cli": {"version": "1.2.3", "date": "2026-11-10"}},
            }
        repo, tag = (
            ("openai/codex", "rust-v1.2.3")
            if vendor == "codex"
            else ("anthropics/claude-code", "v1.2.3")
        )
        return {
            "draft": False,
            "prerelease": False,
            "tag_name": tag,
            "html_url": f"https://github.com/{repo}/releases/tag/{tag}",
            "published_at": "2026-11-10T00:00:00Z",
        }

    def http(self, raw, vendor="codex", error=None, status=200, url=None):
        stream = MagicMock()
        stream.__enter__.return_value = stream
        stream.status = status
        stream.geturl.return_value = url or self.api.RELEASE_SOURCES[vendor]
        stream.read.return_value = raw
        opener = MagicMock()
        opener.open.side_effect = error
        opener.open.return_value = stream
        with patch.object(
            self.api.maintenance.urllib.request, "build_opener", return_value=opener
        ) as build:
            result = self.api.maintenance._release_http(vendor, 1)
        return result, stream, opener, build

    def test_release_http_binds_repository_schema_proxy_and_size(self):
        for vendor in ("claude", "codex", "agy"):
            with self.subTest(vendor=vendor):
                raw = json.dumps(self.release_value(vendor)).encode()
                result, stream, opener, build = self.http(raw, vendor)
                self.assertEqual(result["release"]["version"], "1.2.3")
                self.assertEqual(result["response_bytes"], len(raw))
                self.assertEqual(stream.read.call_args.args, (self.api.MAX_LINE + 1,))
                self.assertEqual(
                    build.call_args.args[0].proxies,
                    {},
                    "ambient proxy credentials must not be used",
                )
                request = opener.open.call_args.args[0]
                self.assertEqual(request.full_url, self.api.RELEASE_SOURCES[vendor])
                self.assertEqual(request.get_header("User-agent"), "Harness-release-check")
                self.assertTrue(
                    any(
                        isinstance(arg, self.api.maintenance._NoReleaseRedirect)
                        for arg in build.call_args.args
                    ),
                    "redirect refusal handler must be installed",
                )
        for options in ({"status": 203}, {"url": "https://example.invalid/release"}):
            with self.subTest(response=str(options)):
                result, *_ = self.http(json.dumps(self.release_value()).encode(), **options)
                self.assertEqual(
                    (result["release"], result["reason"]),
                    (None, "release-http-status"),
                    "noncanonical HTTP response cannot supply release evidence",
                )
        for error, expected in (
            (self.api.maintenance.ssl.SSLError("fixture TLS"), "release-tls-unverified"),
            (
                self.api.maintenance.urllib.error.URLError(
                    self.api.maintenance.ssl.SSLError("fixture TLS")
                ),
                "release-tls-unverified",
            ),
            (
                self.api.maintenance.urllib.error.URLError(TimeoutError("fixture connect")),
                "deadline-exceeded",
            ),
        ):
            with self.subTest(error=type(error).__name__, expected=expected):
                result, *_ = self.http(b"", error=error)
                self.assertEqual(
                    result["reason"], expected, "TLS and wrapped timeout must retain cause"
                )
        for value in (
            dict(self.release_value(), html_url="https://example.invalid"),
            dict(self.release_value(), draft=True),
            dict(self.release_value(), prerelease=True),
            dict(self.release_value(), published_at="yesterday"),
            dict(self.release_value(), tag_name="v1.2.3"),
        ):
            with self.subTest(payload=json.dumps(value)):
                result, *_ = self.http(json.dumps(value).encode())
                self.assertIsNone(
                    result["release"], "untrusted release identity must not be accepted"
                )
        for raw in (b"x" * (self.api.MAX_LINE + 1), b"{", b"\xff"):
            with self.subTest(kind=str(len(raw))):
                result, *_ = self.http(raw)
                self.assertIsNone(
                    result["release"], "oversized or malformed release must be unavailable"
                )
        with self.assertRaisesRegex(self.api.Unavailable, "release-redirect-refused"):
            self.api.maintenance._NoReleaseRedirect().redirect_request(
                None, None, 302, "", {}, "https://example.invalid"
            )

    def test_release_rate_limit_is_explicit_and_never_retried(self):
        from email.message import Message

        for code, headers, expected in (
            (429, {"Retry-After": "12"}, "release-rate-limited"),
            (
                403,
                {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1794299000"},
                "release-rate-limited",
            ),
            (403, {}, "release-http-status"),
        ):
            with self.subTest(code=str(code), headers=str(headers)):
                message = Message()
                for key, value in headers.items():
                    message[key] = value
                error = self.api.maintenance.urllib.error.HTTPError(
                    self.api.RELEASE_SOURCES["codex"], code, "fixture", message, None
                )
                result, _, opener, _ = self.http(b"", error=error)
                self.assertEqual(
                    result["reason"], expected, "rate limits require typed diagnostics"
                )
                self.assertEqual(opener.open.call_count, 1, "release calls must never retry")
                self.assertEqual(result["http_status"], code)

    def test_release_child_deadline_and_output_limit_reap_owned_process(self):
        original = subprocess.Popen
        children = []
        for body, reason in (
            ("import time; time.sleep(10)", "deadline-exceeded"),
            (
                "import sys; sys.stdout.write('x'*10000); sys.stdout.flush()",
                "release-helper-output-limit",
            ),
        ):

            def launch(argv, **kwargs):
                self.assertEqual(argv[:2], [sys.executable, "-I"])
                self.assertEqual(argv[3:5], ["--release-fetch", "codex"])
                child = original([sys.executable, "-I", "-c", body], **kwargs)
                children.append(child)
                return child

            with (
                self.subTest(reason=reason),
                patch.object(self.api.maintenance.subprocess, "Popen", side_effect=launch),
            ):
                result = self.api.maintenance._fetch_release(
                    "codex", self.api.Budget(0.1 if reason == "deadline-exceeded" else 2)
                )
            self.assertEqual(
                result["reason"], reason, "DNS/body stalls and excess output must stop"
            )
            self.assertEqual(result["cleanup"], "ok", "owned fetch child must be reaped")
            self.assertIsNotNone(
                children[-1].returncode, "fetch child cannot outlive a returned result"
            )

    def test_release_child_failed_cleanup_removes_release_claim(self):
        child = MagicMock()
        child.stdout.fileno.return_value = 10
        child.poll.return_value = None
        child.wait.side_effect = subprocess.TimeoutExpired("owned-fake", 0.25)
        with (
            patch.object(self.api.maintenance.subprocess, "Popen", return_value=child),
            patch.object(
                self.api.maintenance.select, "select", return_value=([child.stdout], [], [])
            ),
            patch.object(self.api.core.os, "read", return_value=b""),
        ):
            result = self.api.maintenance._fetch_release("codex", self.api.Budget(1))
        self.assertEqual(result["cleanup"], "failed", "unreaped fetch must surface cleanup failure")
        self.assertIsNone(result["release"])
        child.kill.assert_called_once()

    def test_release_plan_keeps_unknown_versions_impact_and_provider_failures(self):
        def installed(h, vendor, budget):
            return {
                "version": (
                    "codex-cli 1.0.0"
                    if vendor == "codex"
                    else "1.2.3"
                    if vendor == "agy"
                    else "1.2.3 (Claude Code)"
                ),
                "source": "fake-version",
            }

        def fetch(vendor, budget):
            return {
                "release": self.api.maintenance._release_document(
                    vendor, self.release_value(vendor)
                ),
                "reason": None,
                "cleanup": "ok",
            }

        with (
            patch.object(self.api.maintenance, "_installed_cli", side_effect=installed),
            patch.object(
                self.api.maintenance,
                "_installed_desktop",
                return_value={"version": "9.0.0", "source": "fake-plist"},
            ),
            patch.object(self.api.maintenance, "_fetch_release", side_effect=fetch),
        ):
            release = self.invoke(self.request_maintenance("release_check", components=["cli"]))
            plan = self.invoke(self.request_maintenance("maintenance_plan"))
            empty_target = self.invoke(
                self.request_maintenance("maintenance_plan", target={}, components=["cli"])
            )
            explicit_agy = [
                self.invoke(
                    self.request_maintenance(
                        operation, target={"vendor": "agy"}, components=["cli"]
                    )
                )
                for operation in ("release_check", "maintenance_plan")
            ]
        self.assertEqual(
            [r["comparison"] for r in release["data"]["components"]], ["equal", "older"]
        )
        self.assertEqual(
            release["status"], "ok", "omitted provider retains the existing release scope"
        )
        self.assertFalse(
            plan["data"]["execution"]["supported"], "planning must not enable execution"
        )
        self.assertEqual(
            sorted({row["vendor"] for row in plan["data"]["components"]}),
            ["claude", "codex"],
            "omitted maintenance scope must not expand with provider support",
        )
        self.assertEqual(
            (empty_target["status"], [row["vendor"] for row in empty_target["data"]["components"]]),
            ("ok", ["claude", "codex"]),
            "empty target retains the same release readiness scope as omission",
        )
        for explicit in explicit_agy:
            self.assertEqual(
                (explicit["status"], [row["vendor"] for row in explicit["data"]["components"]]),
                ("ok", ["agy"]),
                "explicit agy uses the official releases.json feed",
            )
            self.assertEqual(explicit["data"]["components"][0]["comparison"], "equal")
            self.assertEqual(
                explicit["data"]["components"][0]["distribution"], "vendor-releases-json"
            )
        daemon = next(
            r
            for r in plan["data"]["components"]
            if r["vendor"] == "codex" and r["component"] == "daemon"
        )
        self.assertEqual(daemon["impact"], "shared-daemon-and-hosted-sessions")
        self.assertFalse(daemon["full_impact_known"])
        self.assertTrue(all(r["running"]["version"] is None for r in plan["data"]["components"]))
        self.assertEqual(plan["data"]["session_coverage"], "unknown-no-scope")
        self.assertEqual(
            plan["status"], "unavailable", "unqualified components cannot become complete"
        )
        with patch.object(
            self.api.maintenance, "_installed_cli", side_effect=TimeoutError("early")
        ):
            failed = self.invoke(self.request_maintenance("release_check", components=["cli"]))
        self.assertEqual(
            [r["vendor"] for r in failed["data"]["components"]],
            ["claude", "codex"],
            "early failure must retain later providers",
        )
        self.assertTrue(all(r["release"] is None for r in failed["data"]["components"]))
        with (
            patch.object(self.api.maintenance, "_installed_cli", side_effect=installed),
            patch.object(
                self.api.maintenance,
                "_fetch_release",
                return_value={"release": None, "reason": "release-rate-limited", "cleanup": "ok"},
            ),
        ):
            missed = self.invoke(self.request_maintenance("release_check", components=["cli"]))
        self.assertEqual(
            (
                [r["retrieved_at"] is not None for r in release["data"]["components"]],
                [r["retrieved_at"] for r in missed["data"]["components"]],
            ),
            ([True, True], [None, None]),
            "retrieval freshness belongs only to valid release evidence",
        )
        with (
            patch.object(
                self.api.maintenance,
                "_installed_cli",
                return_value={"version": "codex-cli 1.2.3-alpha.1", "source": "fake-version"},
            ),
            patch.object(self.api.maintenance, "_fetch_release", side_effect=fetch),
        ):
            incomparable = self.invoke(
                self.request_maintenance(
                    "release_check", target={"vendor": "codex"}, components=["cli"]
                )
            )
        row = incomparable["data"]["components"][0]
        self.assertEqual(
            (row["comparison"], row["reason"]),
            ("unknown", "installed-version-unparsed-or-unavailable"),
            "prerelease installed version cannot imply stable ordering",
        )
        original = self.api.maintenance._release_rows
        budgets = []

        def releases(request, h, budget, result):
            budgets.append(budget.left())
            original(request, h, budget, result)

        with (
            patch.object(self.api.maintenance, "_release_rows", side_effect=releases),
            patch.object(self.api.maintenance, "_activity", side_effect=self.sample(["idle"])),
        ):
            scoped = self.invoke(
                self.request_maintenance(
                    "maintenance_plan",
                    target={"vendor": "codex"},
                    components=["daemon"],
                    scope={"targets": self.targets(1)},
                )
            )
        self.assertEqual(
            (
                scoped["data"]["components"][0]["impact"],
                scoped["data"]["scope"]["quiescent"],
                0 < budgets[0] < 0.55,
            ),
            ("shared-daemon-and-hosted-sessions", True, True),
            "single-session plan must retain shared impact and reserve activity budget",
        )

    def test_plan_observation_error_retains_unsupported_execution_and_terminal_gaps(self):
        with patch.object(
            self.api.maintenance, "_activity", side_effect=RuntimeError("fixture shape failure")
        ):
            result = self.invoke(
                self.request_maintenance(
                    "maintenance_plan",
                    target={"vendor": "codex"},
                    components=["daemon"],
                    scope={"targets": self.targets()},
                )
            )
        data, scope = result["data"], result["data"]["scope"]
        self.assertEqual(
            (
                data["execution"]["supported"],
                data["session_coverage"],
                bool(data["steps"]),
                data["components"][0]["impact"],
                scope["quiescent"],
                len(scope["coverage_gaps"]),
                scope["observation_finished_at"] is not None,
                result["cleanup"],
            ),
            (
                False,
                "explicit-targets-only",
                True,
                "shared-daemon-and-hosted-sessions",
                None,
                2,
                True,
                "unknown",
            ),
            "unexpected observation must retain unsupported plan and terminal unknown coverage",
        )
        with (
            patch.object(
                self.api.maintenance,
                "_installed_cli",
                side_effect=RuntimeError("fixture version failure"),
            ),
            patch.object(
                self.api.maintenance, "_activity", side_effect=self.sample(["idle", "idle"])
            ),
            patch.object(
                self.api.maintenance,
                "_fetch_release",
                side_effect=AssertionError("must not fetch after version failure"),
            ),
        ):
            failed_release = self.invoke(
                self.request_maintenance(
                    "maintenance_plan", components=["cli"], scope={"targets": self.targets()}
                )
            )
        self.assertEqual(
            (
                [r["reason"] for r in failed_release["data"]["components"]],
                failed_release["data"]["execution"]["supported"],
                failed_release["data"]["scope"]["quiescent"],
                failed_release["status"],
                failed_release["cleanup"],
            ),
            (
                [
                    "release-observation-error",
                    "release-observation-error",
                ],
                False,
                True,
                "unavailable",
                "unknown",
            ),
            "release exception must retain later providers and cannot be erased by idle scope",
        )

    def test_maintenance_capabilities_never_probe_network_or_vendors(self):
        with (
            patch.object(
                self.api.maintenance, "_fetch_release", side_effect=AssertionError("network")
            ),
            patch.object(self.api.maintenance, "_activity", side_effect=AssertionError("native")),
        ):
            result = self.invoke({"protocol": "harness.v1", "operation": "capabilities"})
        data = result["data"]["maintenance_evidence"]
        self.assertFalse(data["execution_supported"], "capability listing cannot qualify execution")
        self.assertEqual(data["network_operations"], ["release_check", "maintenance_plan"])
        self.assertEqual(data["release_sources"], self.api.RELEASE_SOURCES)
        self.assertEqual(data["running_versions"], "unknown")
        self.assertIn("no-barrier", data["quiescence"])
        self.assertFalse(self.native_calls())


class LifecycleEvidenceTests(ApiCase):
    def setUp(self):
        super().setUp()
        self.fake.write_text(
            self.fake.read_text().replace(
                'if len(sys.argv)>1 and sys.argv[1]=="agents":',
                'if sys.argv[1:]==["--version"]:\n    print("fixture-cli 1.2.3")\nelif len(sys.argv)>1 and sys.argv[1]=="agents":',
            )
        )
        # Never inspect the test host's desktop installation.
        self.desktop_function = self.api.maintenance._installed_desktop
        self.desktop = patch.object(
            self.api.maintenance,
            "_installed_desktop",
            return_value={"version": None, "reason": "fixture-absent", "source": "fake-plist"},
        )
        self.desktop.start()
        self.addCleanup(self.desktop.stop)

    def inventory(self, **kwargs):
        return self.invoke(
            {"protocol": "harness.v1", "operation": "inventory", "timeout_seconds": 2, **kwargs}
        )

    def test_strict_evidence_requests_refuse_before_native_work(self):
        cases = [
            {"operation": "inventory", "target": {"session_id": SID}},
            {"operation": "inventory", "query": "anything"},
            {"operation": "inventory", "max_bytes": 4096},
            self.request(
                "activity",
                "claude",
                target={"vendor": "claude", "session_id": SID, "endpoint": "unix:///other"},
            ),
            self.request("activity", "codex", sort="name"),
            self.request("activity", "codex", target={"vendor": "codex", "session_id": SID}),
        ]
        for case in cases:
            with self.subTest(case=case):
                result = self.invoke({"protocol": "harness.v1", **case})
                self.assertEqual(
                    (result["status"], result["dispatch"]),
                    ("invalid", "not_started"),
                    "strict lifecycle request admission",
                )
        self.assertEqual(self.native_calls(), [], "invalid lifecycle requests cannot spawn")

    def inventory_rows(self, count=8):
        self.roster.write_text(
            json.dumps(
                [
                    {"sessionId": v7(i), "id": f"job-{i}", "state": "done", "name": "c" * 1800}
                    for i in range(count)
                ]
            )
        )
        for i in range(count):
            self.records("codex", [{"type": "session_meta", "payload": {"id": v7(i)}}], sid=v7(i))
        (self.root / "codex" / "session_index.jsonl").write_text(
            "".join(
                json.dumps({"id": v7(i), "thread_name": "x" * 1800}) + "\n" for i in range(count)
            )
        )

    def test_inventory_fair_rows_and_byte_loss_never_claim_complete(self):
        self.inventory_rows()
        result = self.inventory(limit=4)
        self.assertEqual(
            [row["vendor"] for row in self.inventory(target={})["data"]["providers"]],
            ["claude", "codex"],
            "empty inventory target preserves the existing provider scope",
        )
        self.assertEqual(
            result["status"], "ok", "default inventory retains successful public status"
        )
        rows = result["data"]["sessions"]
        self.assertEqual(
            [(r["vendor"], r.get("enumeration_disposition")) for r in rows],
            [("claude", "done"), ("claude", "done"), ("codex", "active"), ("codex", "active")],
            "inventory preserves both providers' row shares without an implicit third provider",
        )
        self.assertTrue(result["truncated"], "inventory row limits must report truncation")
        result = self.inventory(max_bytes=8192)
        data = result["data"]
        counts = {
            v: sum(r["vendor"] == v for r in data["sessions"]) for v in ("claude", "codex", "agy")
        }
        self.assertLess(
            len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()),
            8192,
            "inventory must fit encoded byte budget",
        )
        self.assertFalse(data["complete"], "byte-trimmed inventory cannot claim complete")
        self.assertTrue(
            all(not p["complete"] for p in data["providers"] if counts[p["vendor"]] < 8),
            "every dropped provider must lose completeness",
        )
        self.assertNotIn("next_cursor", data, "inventory cannot export a cursor past dropped rows")
        self.assertTrue(
            all(counts[v] for v in ("claude", "codex")),
            "byte budget must retain both nonempty providers when rows fit",
        )

    def test_inventory_absence_unsafe_root_and_unreadable_are_distinct(self):
        absent = self.inventory(target={"vendor": "codex"})
        self.assertTrue(
            absent["data"]["complete"], "observed absent namespace is a complete empty inventory"
        )
        self.assertEqual(
            absent["data"]["providers"][0]["namespace"][0]["state"],
            "absent",
            "namespace absence must be observed",
        )
        base = self.root / "codex"
        base.mkdir()
        (base / "sessions").symlink_to(self.root, target_is_directory=True)
        unsafe = self.inventory(target={"vendor": "codex"})
        self.assertFalse(unsafe["data"]["complete"], "symlinked namespace is a coverage gap")
        original = Path.lstat

        def denied(p, *args, **kwargs):
            if p == base:
                raise PermissionError("synthetic denied stat")
            return original(p, *args, **kwargs)

        with patch.object(Path, "lstat", denied):
            denied_result = self.inventory(target={"vendor": "codex"})
        self.assertEqual(
            denied_result["data"]["providers"][0]["namespace"][0]["state"],
            "unreadable",
            "stat failure is not absence",
        )
        with patch.object(
            self.api.maintenance,
            "_inventory_path",
            return_value={"path": "x" * 9000, "state": "unreadable", "source": "fake-stat"},
        ):
            compact = self.inventory(target={"vendor": "codex"}, max_bytes=8192)
        self.assertIn(
            "namespace-inaccessible-or-unsafe",
            compact["data"]["providers"][0]["coverage_gaps"],
            "compact inventory must preserve original gap reasons",
        )

    def test_inventory_installed_version_is_exact_executable_not_running(self):
        result = self.inventory(target={"vendor": "codex"})
        provider = result["data"]["providers"][0]
        self.assertEqual(
            (provider["installed_cli"]["executable"], provider["installed_cli"]["version"]),
            (str(self.fake), "fixture-cli 1.2.3"),
            "installed version must identify the executable actually invoked",
        )
        self.assertEqual(
            provider["running_versions"],
            {
                "cli": None,
                "daemon": None,
                "desktop": None,
                "reason": "running-version-not-observed",
            },
            "installed version cannot populate running versions",
        )
        self.assertEqual(
            self.native_calls(),
            [["--version"]],
            "inventory cannot query daemon or native session versions",
        )
        with (
            patch.object(self.h, "cli", return_value="codex"),
            patch.object(self.api.maintenance.shutil, "which", return_value=None),
            patch.object(self.api.Path, "exists", return_value=True),
        ):
            missing = self.inventory(target={"vendor": "codex"})
        self.assertEqual(
            missing["data"]["providers"][0]["installed_cli"]["reason"],
            "executable-not-found",
            "bare executable lookup must ignore cwd names",
        )
        system_apps, user_home = self.root / "apps", self.root / "home"
        plist = system_apps / "Codex.app" / "Contents" / "Info.plist"
        plist.parent.mkdir(parents=True)
        fake_path = MagicMock(
            side_effect=lambda value: system_apps if value == "/Applications" else Path(value)
        )
        fake_path.home.return_value = user_home
        with (
            patch.object(self.api.maintenance, "Path", fake_path),
            patch.object(self.api.sys, "platform", "darwin"),
            patch.object(self.api.maintenance, "_installed_desktop", self.desktop_function),
        ):
            for bundle_id, expected in (("com.openai.codex", "5.2"), ("unrelated.bundle", None)):
                plist.write_bytes(
                    self.api.maintenance.plistlib.dumps(
                        {"CFBundleIdentifier": bundle_id, "CFBundleShortVersionString": "5.2"}
                    )
                )
                desktop = self.inventory(target={"vendor": "codex"})["data"]["providers"][0][
                    "installed_desktop"
                ]
                self.assertEqual(
                    desktop["version"], expected, "desktop version requires exact bundle identity"
                )
            plist.write_bytes(
                self.api.maintenance.plistlib.dumps(
                    {"CFBundleIdentifier": "com.openai.codex", "CFBundleShortVersionString": "5.2"}
                )
            )
            duplicate = user_home / "Applications" / "Codex.app" / "Contents" / "Info.plist"
            duplicate.parent.mkdir(parents=True)
            duplicate.write_bytes(plist.read_bytes())
            desktop = self.inventory(target={"vendor": "codex"})["data"]["providers"][0][
                "installed_desktop"
            ]
            self.assertEqual(
                (desktop["version"], desktop["reason"]),
                (None, "app-version-unverified"),
                "ambiguous desktop bundles cannot establish one installed version",
            )

    def test_inventory_deadline_retains_both_provider_metadata(self):
        with patch.dict(os.environ, {"HARNESS_TEST_DELAY": "0.3"}):
            result = self.inventory(timeout_seconds=0.1)
        self.assertEqual(
            [p["vendor"] for p in result["data"]["providers"]],
            ["claude", "codex"],
            "slow first provider cannot erase later provider metadata",
        )
        self.assertFalse(result["data"]["complete"], "deadline must leave inventory incomplete")
        self.assertTrue(result["partial"], "deadline incompleteness must reach the envelope")
        # The first budget read follows both providers' metadata initialization.
        with patch.object(self.api.Budget, "left", side_effect=TimeoutError("deadline")):
            early = self.inventory()
        self.assertEqual(
            (early["status"], early["partial"], early["data"]["complete"]),
            ("unavailable", True, False),
            "early metadata deadline cannot claim complete inventory",
        )

    def codex_activity(
        self,
        statuses,
        *,
        loaded=True,
        turn_status="inProgress",
        wrong_id=False,
        cleanup_error=False,
    ):
        methods = []
        proxy = self.api.core._proxy_module()
        endpoint = self.request("activity", "codex")["target"]["endpoint"]
        remaining = iter(statuses)
        loaded_states = iter(loaded) if isinstance(loaded, list) else None

        class Connection:
            cleanup = "ok"

            def request(inner, method, params):
                methods.append(method)
                if method == "thread/loaded/list":
                    self.assertEqual(params, {"limit": 100})
                    present = next(loaded_states) if loaded_states is not None else loaded
                    return {"data": [SID] if present else [], "nextCursor": None}
                if method == "thread/read":
                    self.assertEqual(params, {"threadId": SID, "includeTurns": False})
                    return {
                        "thread": {
                            "id": OTHER if wrong_id else SID,
                            "status": next(remaining),
                            "turns": [],
                            "updatedAt": 123,
                        }
                    }
                if method == "thread/turns/list":
                    self.assertEqual(
                        params,
                        {
                            "threadId": SID,
                            "limit": 1,
                            "sortDirection": "desc",
                            "itemsView": "summary",
                        },
                    )
                    return {
                        "data": [
                            {
                                "id": "exact-turn",
                                "status": turn_status,
                                "itemsView": "summary",
                                "items": [],
                            }
                        ]
                    }
                raise AssertionError("unexpected native activity method: " + method)

        @contextmanager
        def opened(h, budget, actual_endpoint):
            self.assertEqual(actual_endpoint, endpoint)
            yield Connection()

        def factory(h, budget, actual_endpoint):
            manager = opened(h, budget, actual_endpoint)
            manager.cleanup = "failed" if cleanup_error else "ok"
            return manager

        module = fake_proxy_module(factory)
        with patch.object(self.api.core, "_proxy_module", return_value=module):
            result = self.invoke(self.request("activity", "codex"))
        return result, methods

    def test_codex_activity_requires_loaded_stable_corroborated_native_state(self):
        idle = {"type": "idle"}
        active = {"type": "active", "activeFlags": []}
        for status, expected in (
            (idle, "idle"),
            (active, "executing"),
            ({"type": "active", "activeFlags": ["waitingOnApproval"]}, "unknown"),
        ):
            with self.subTest(status=json.dumps(status, sort_keys=True)):
                result, methods = self.codex_activity([status] * 3)
                self.assertEqual(
                    result["data"]["activity"]["state"],
                    expected,
                    "positive activity needs qualified stable native evidence",
                )
                self.assertEqual(
                    methods.count("thread/read"),
                    2,
                    "activity reads thread status before and after without a redundant third RPC",
                )
                self.assertTrue(
                    set(methods) <= {"thread/loaded/list", "thread/read", "thread/turns/list"},
                    "activity native methods must stay read-only",
                )
        for kwargs, statuses in (
            ({"loaded": False}, []),
            ({"wrong_id": True}, [idle]),
            ({"turn_status": "completed"}, [active] * 2),
            ({}, [idle, active]),
            ({}, [active, idle]),
            ({"loaded": [True, False]}, [idle] * 2),
        ):
            with self.subTest(
                kwargs=json.dumps(kwargs, sort_keys=True),
                statuses=json.dumps(statuses, sort_keys=True),
            ):
                result, _ = self.codex_activity(statuses, **kwargs)
                self.assertEqual(
                    (result["status"], result["data"]["activity"]["state"]),
                    ("unavailable", "unknown"),
                    "unloaded identity or turn race cannot be positive activity",
                )

    def test_claude_activity_requires_exact_live_background_idle_twice(self):
        row = {
            "sessionId": SID,
            "id": "owned-job",
            "pid": 123,
            "startedAt": 100,
            "kind": "background",
            "status": "idle",
            "state": "working",
        }
        for change in (
            {},
            {"pid": None},
            {"kind": "interactive"},
            {"state": "done"},
            {"state": "done", "pid": None},
            {"state": None},
            {"state": "unrecognized"},
            {"status": "busy"},
            {"startedAt": None},
        ):
            current = {**row, **change}
            with (
                self.subTest(change=change),
                patch.object(self.api.core, "_roster", return_value=[current]),
            ):
                result = self.invoke(self.request("activity"))
                self.assertEqual(
                    result["data"]["activity"]["state"],
                    "idle" if change in ({}, {"state": "done"}) else "unknown",
                    "only a stable live background idle tuple is positive",
                )
                self.assertEqual(
                    result["data"]["storage_disposition"],
                    {"state": None, "reason": "storage-not-observed"},
                    "roster job state cannot become storage disposition",
                )
        with patch.object(
            self.api.core, "_roster", side_effect=[[row], [{**row, "startedAt": 101}]]
        ):
            result = self.invoke(self.request("activity"))
        self.assertEqual(
            result["reason"],
            "native-identity-or-state-changed",
            "replacement job cannot inherit activity custody",
        )
        with patch.object(
            self.api.core, "_roster", side_effect=[[row], [{**row, "state": "done"}]]
        ):
            state_race = self.invoke(self.request("activity"))
        self.assertEqual(
            state_race["reason"],
            "native-identity-or-state-changed",
            "changed job state must invalidate the sampled idle tuple",
        )
        with patch.object(
            self.api.core, "_roster", side_effect=[[row], [{**row, "status": "busy"}]]
        ):
            raced = self.invoke(self.request("activity"))
        self.assertEqual(
            raced["reason"],
            "native-identity-or-state-changed",
            "changed roster status must invalidate association",
        )

    def attention_row(self):
        # Synthetic schema fixture from docs/claude-agent-json-state.txt.
        # This is not a captured native prompt or rendered/JSON qualification.
        return {
            "sessionId": SID,
            "id": "owned-job",
            "pid": 123,
            "startedAt": 100,
            "kind": "background",
            "status": "waiting",
            "state": "blocked",
            "waitingFor": "input needed",
        }

    def test_claude_attention_preserves_unknown_activity_and_envelope(self):
        for reason in (
            "input needed",
            "permission prompt",
            "sandbox request",
            "worker request",
            "dialog open",
        ):
            row = {**self.attention_row(), "waitingFor": reason}
            with (
                self.subTest(reason=reason),
                patch.object(self.api.core, "_roster", return_value=[row]),
            ):
                result = self.invoke(self.request("activity"))
            activity = dict(result["data"]["activity"])
            activity.pop("observed_at")
            self.assertEqual(
                (
                    result["status"],
                    result["partial"],
                    result["reason"],
                    result["dispatch"],
                    result["data"]["coverage_gaps"],
                    result["data"]["native_job_state"],
                    result["data"]["native_waiting_for"],
                    activity,
                ),
                (
                    "unavailable",
                    True,
                    "native-state-unqualified",
                    "not_started",
                    ["native-state-unqualified"],
                    "blocked",
                    reason,
                    {
                        "state": "unknown",
                        "native_status": "waiting",
                        "source": "native-agent-roster",
                        "last_activity_at": None,
                        "last_activity_reason": "native-activity-time-unqualified",
                        "reason": "native-state-unqualified",
                        "attention": "needs_input",
                    },
                ),
                "qualified prompt reports attention without changing activity authority",
            )

    def test_claude_attention_rejects_unsupported_and_retained_rows(self):
        row = self.attention_row()
        for change in (
            {"status": "idle"},
            {"status": "busy"},
            {"status": None},
            {"state": "working"},
            {"state": "done"},
            {"state": "stopped"},
            {"state": None},
            {"kind": "interactive"},
            {"pid": None},
            {"pid": True},
            {"pid": 0},
            {"id": ""},
            {"startedAt": None},
            {"waitingFor": None},
            {"waitingFor": "unsupported"},
            {"waitingFor": "Input needed"},
            {"waitingFor": "input needed "},
            {"waitingFor": "x" * 101},
            {"waitingFor": ["input needed"]},
        ):
            with (
                self.subTest(change=str(change)),
                patch.object(self.api.core, "_roster", return_value=[{**row, **change}]),
            ):
                result = self.invoke(self.request("activity"))
            self.assertNotIn(
                "attention",
                result["data"]["activity"],
                "unsupported or retained row cannot claim input attention",
            )

    def test_claude_attention_discards_raced_or_unavailable_evidence(self):
        row = self.attention_row()
        for label, reads in (
            ("waiting reason", [[row], [{**row, "waitingFor": "permission prompt"}]]),
            ("identity", [[row], [{**row, "pid": 124}]]),
            ("missing", [[row], []]),
            ("duplicate", [[row], [row, dict(row)]]),
            ("failed read", [[row], OSError("synthetic failure")]),
            ("unsupported read", [[row], self.api.Unavailable("native-schema")]),
        ):
            with (
                self.subTest(case=label),
                patch.object(self.api.core, "_roster", side_effect=reads),
            ):
                result = self.invoke(self.request("activity"))
            self.assertEqual(
                (
                    "attention" in result["data"]["activity"],
                    result["data"].get("native_waiting_for"),
                ),
                (False, None),
                "raced evidence cannot retain attention or a stable waiting reason",
            )

    def test_claude_attention_discards_expired_observation(self):
        row = self.attention_row()
        budget = SimpleNamespace(left=MagicMock(side_effect=TimeoutError("expired")))
        result = {"status": "ok", "partial": False, "dispatch": "not_started"}
        with patch.object(self.api.core, "_roster", return_value=[row]):
            self.api.maintenance._activity(self.request("activity"), self.h, budget, result)
        self.assertEqual(
            ("attention" in result["data"]["activity"], result["reason"]),
            (False, "deadline-exceeded"),
            "expired prompt observation cannot report attention",
        )

    def test_claude_attention_cannot_establish_quiescence(self):
        with patch.object(self.api.core, "_roster", return_value=[self.attention_row()]):
            result = self.invoke(
                {
                    "protocol": "harness.v1",
                    "operation": "quiescence",
                    "scope": {"targets": [self.request("activity")["target"]]},
                    "timeout_seconds": 1,
                }
            )
        self.assertEqual(
            (result["data"]["scope"]["quiescent"], result["status"]),
            (None, "unavailable"),
            "input attention is not a quiescence certificate",
        )

    def test_activity_cleanup_and_timestamps_never_create_false_certainty(self):
        result, _ = self.codex_activity([{"type": "idle"}] * 3, cleanup_error=True)
        self.assertEqual(
            result["data"]["activity"]["state"],
            "unknown",
            "failed cleanup cannot retain positive activity",
        )
        self.assertEqual(
            (result["status"], result["reason"], result["cleanup"]),
            ("unavailable", "proxy-cleanup-unverified", "failed"),
            "silent proxy cleanup failure must be reported conservatively",
        )
        result, _ = self.codex_activity([{"type": "idle"}] * 3)
        self.assertIsNone(
            result["data"]["activity"]["last_activity_at"],
            "thread metadata time is not last activity",
        )
        self.assertIsNone(
            result["data"]["running_versions"]["daemon"],
            "proxy traffic is not running version evidence",
        )
        self.assertEqual(
            result["dispatch"], "not_started", "activity observation never dispatches work"
        )


class ValidationTests(ApiCase):
    def test_rejects_invalid_identity_and_bounds_before_native_input(self):
        cases = []
        for changes in (
            {"protocol": "unrecognized"},
            {"operation": "shell"},
            {"timeout_seconds": 0},
            {"timeout_seconds": 26},
            {"timeout_seconds": True},
            {"max_bytes": 100},
            {"limit": 0},
            {"limit": True},
        ):
            cases.append(self.request(**changes))
        for target in (
            {"vendor": "unknown", "session_id": SID},
            {"vendor": "claude", "session_id": "../secret"},
            {"vendor": "codex", "session_id": SID, "endpoint": "unix://"},
            {"vendor": "codex", "session_id": SID, "endpoint": "https://example.invalid"},
        ):
            cases.append(self.request(target=target))
        for req in cases:
            with self.subTest(req=json.dumps(req, sort_keys=True, default=str)):
                result = self.invoke(req)
                self.assertEqual(result["status"], "invalid")
                self.assertEqual(result["dispatch"], "not_started")
        self.assertEqual(self.native_calls(), [])

    def test_capabilities_explicitly_negotiate_identity_and_revival_receipts(self):
        result = self.invoke({"protocol": "harness.v1", "operation": "capabilities"})
        self.assertEqual(result["status"], "ok")
        self.assertEqual(
            result["data"]["features"]["claude"],
            {"shared_revival": True, "interactive_input": False},
        )
        self.assertIs(result["data"]["features"]["codex"]["shared_revival"], True)
        self.assertEqual(
            sorted(result["data"]["features"]["claude"]),
            ["interactive_input", "shared_revival"],
        )
        profile = result["data"]["input_profiles"]["claude"]
        self.assertFalse(profile.get("nfc_required", False))
        self.assertFalse(profile.get("staging_requires_visible_fit", False))
        self.assertEqual(self.native_calls(), [])

    def test_advertised_prompt_limit_counts_exact_utf8_bytes(self):
        result = self.invoke({"protocol": "harness.v1", "operation": "capabilities"})
        self.assertEqual(result["data"]["max_prompt_bytes"], 65536)
        for operation in ("deliver", "reconcile"):
            for prompt in ("x" * 65537, "é" * 32769):
                with self.subTest(operation=operation, bytes=len(prompt.encode())):
                    result = self.invoke(self.request(operation, prompt=prompt))
                    self.assertEqual(result["status"], "invalid")
                    self.assertEqual(result["dispatch"], "not_started")
        self.assertEqual(self.native_calls(), [])
        prompt = "é" * 32768
        self.records(
            "claude",
            [
                {
                    "type": "user",
                    "sessionId": SID,
                    "uuid": "max-input",
                    "message": {"content": prompt},
                }
            ],
        )
        result = self.invoke(self.request("reconcile", prompt=prompt))
        self.assertEqual(result["dispatch"], "confirmed")
        self.assertEqual(self.native_calls(), [])

    def test_small_response_budget_refuses_before_custody_information_could_be_lost(self):
        request = self.request(
            "deliver",
            prompt="literal payload",
            max_bytes=8191,
            correlation="c" * 200,
        )
        with self.assertRaisesRegex(ValueError, "^custody-response-budget$"):
            self.api.validate(request, self.h)
        result = self.invoke(request)
        self.assertEqual(result["status"], "invalid")
        self.assertEqual(result["dispatch"], "not_started")
        self.assertEqual(self.native_calls(), [])

    def test_operation_fields_and_create_target_and_endpoint_grammar_are_strict(self):
        # create requires explicit target.vendor; cancel/stop/observe/deliver/capabilities reject stray fields.
        create_base = {
            "protocol": "harness.v1",
            "operation": "create",
            "cwd": "/tmp",
            "managed_directory": "/tmp",
            "model": "m",
            "effort": "low",
            "correlation": "c1",
        }
        for label, bad in (
            ("create-missing-target", create_base),
            ("create-empty-target", {**create_base, "target": {}}),
            ("cancel-prompt", self.request("cancel", vendor="agy", prompt="x")),
            ("stop-query", self.request("stop", vendor="agy", query="x")),
            ("observe-rows", self.request("observe", rows=20)),
            ("deliver-query", self.request("deliver", prompt="hi", query="x")),
            (
                "capabilities-prompt",
                {"protocol": "harness.v1", "operation": "capabilities", "prompt": "x"},
            ),
            (
                "endpoint-root-slash",
                self.request(
                    "observe",
                    vendor="codex",
                    target={"vendor": "codex", "session_id": SID, "endpoint": "unix:///"},
                ),
            ),
            (
                "endpoint-trailing-slash",
                self.request(
                    "observe",
                    vendor="codex",
                    target={"vendor": "codex", "session_id": SID, "endpoint": "unix:///tmp/x/"},
                ),
            ),
            (
                "endpoint-over-4096",
                self.request(
                    "observe",
                    vendor="codex",
                    target={
                        "vendor": "codex",
                        "session_id": SID,
                        "endpoint": "unix:///" + "a" * 4096,
                    },
                ),
            ),
        ):
            with self.subTest(case=label):
                result = self.invoke(bad)
                self.assertEqual((result["status"], result["dispatch"]), ("invalid", "not_started"))

        # Valid space-containing endpoint passes validate() identically to harness_proxy.validate_endpoint.
        spaced = self.request(
            "observe",
            vendor="codex",
            target={
                "vendor": "codex",
                "session_id": SID,
                "endpoint": "unix:///tmp/with space.sock",
            },
        )
        self.api.validate(spaced, self.h)

        # capabilities.data.session_naming reflects implemented mechanical-pty Claude rename & shared revival.
        caps = self.invoke({"protocol": "harness.v1", "operation": "capabilities"})
        naming = caps["data"]["session_naming"]
        self.assertEqual(naming["claude"]["transport"], "mechanical-pty")
        self.assertNotIn("unavailable_reason", naming["claude"])
        self.assertIs(naming["wake"], True)

    def test_controls_and_rename_preserve_terminal_mode_errors_and_session_association_changed(
        self,
    ):
        self.records("claude", [])
        live = {
            "sessionId": SID,
            "id": SID[:8],
            "kind": "background",
            "pid": 456,
            "startedAt": 200,
            "state": "working",
            "status": "idle",
            "name": "old",
        }
        self.roster.write_text(json.dumps([live]))
        with (
            patch.object(self.h, "claude_attach", return_value=(object(), self.h.Capture())),
            patch.object(
                self.api.providers, "_claude_post_identity", side_effect=verified_post_identity
            ),
            patch.object(
                self.h,
                "paste",
                side_effect=self.h.HarnessError("native-terminal-mode-unavailable"),
            ),
            patch.object(self.h, "close_tui"),
        ):
            renamed = self.invoke(
                self.request("rename", name="new", allow_interactive=True, timeout_seconds=10)
            )
        self.assertEqual(
            (renamed["status"], renamed["dispatch"], renamed["reason"]),
            ("uncertain", "possible", "native-terminal-mode-unavailable"),
        )

        with (
            patch.object(self.h, "claude_attach", return_value=(object(), self.h.Capture())),
            patch.object(
                self.api.providers, "_claude_post_identity", side_effect=verified_post_identity
            ),
            patch.object(
                self.h,
                "wait_terminal_input",
                side_effect=self.h.HarnessError("native-terminal-mode-unavailable"),
            ),
            patch.object(self.h, "close_tui", side_effect=OSError("close failed")),
        ):
            compacted = self.invoke(
                self.request("compact", allow_interactive=True, timeout_seconds=10)
            )
        self.assertEqual(
            (compacted["status"], compacted["dispatch"], compacted["reason"], compacted["cleanup"]),
            ("uncertain", "not_started", "native-terminal-mode-unavailable", "failed"),
        )

        with patch.object(
            self.h, "session_lock", side_effect=self.h.HarnessError("session-association-changed")
        ):
            refused = self.invoke(self.request("context_usage"))
        self.assertEqual(
            (refused["status"], refused["reason"]),
            ("unavailable", "session-association-changed"),
        )

    def test_module_loading_and_io_optimizations_preserve_safety_invariants(self):
        # 1. Proxy and lock modules share cached identities; Claude paths never import proxy/agy.
        self.assertIs(self.api.core._proxy_module(), self.api.core._proxy_module())
        self.assertIs(
            self.h._lock_module().LockUnavailable,
            self.api.core._agy_module().harness_lock.LockUnavailable,
        )
        self.records("claude", [])
        with patch.object(
            self.api.core, "_proxy_module", side_effect=AssertionError("proxy forbidden")
        ):
            res = self.invoke(self.request("settings_read"))
        self.assertEqual(res["status"], "ok")
        with (
            patch.object(self.api.core, "_agy_module", side_effect=AssertionError("agy forbidden")),
            patch.object(self.api.storage, "_sessions", side_effect=OSError("disk error")),
        ):
            inv = self.invoke(
                {
                    "protocol": "harness.v1",
                    "operation": "inventory",
                    "target": {"vendor": "claude"},
                }
            )
        self.assertTrue(inv["partial"])

        # 2. _codex_is_loaded rejects empty or repeated nextCursor.
        for bad_cursor in ("", "loop"):
            pages = iter(
                [
                    {"data": [], "nextCursor": bad_cursor},
                    {"data": [], "nextCursor": bad_cursor},
                ]
            )
            conn = SimpleNamespace(request=lambda _m, _p: next(pages))
            scratch = {"partial": False}
            with self.assertRaisesRegex(self.api.Unavailable, "native-loaded-list-incomplete"):
                self.api.storage._codex_is_loaded(conn, SID, self.api.Budget(2), scratch)

        # 3. _appended_evidence skips _locate when file size has not grown, then locates on append.
        path = self.records("claude", [])
        req = self.request("deliver", prompt="literal payload")
        budget = self.api.Budget(5)
        window = {"partial": False, "truncated": False}
        boundary = self.api.storage._receipt_boundary(req, self.h, budget, window)
        with patch.object(
            self.api.storage, "_locate", side_effect=AssertionError("no locate at same size")
        ):
            self.assertEqual(
                self.api.storage._appended_evidence(req, self.h, budget, window, boundary), []
            )
        with path.open("a") as stream:
            stream.write(
                json.dumps(
                    {
                        "type": "user",
                        "sessionId": SID,
                        "uuid": "u-new",
                        "message": {"content": "literal payload"},
                    }
                )
                + "\n"
            )
        real_locate = self.api.storage._locate
        with patch.object(self.api.storage, "_locate", side_effect=real_locate) as locate_spy:
            evidence = self.api.storage._appended_evidence(req, self.h, budget, window, boundary)
        self.assertEqual(locate_spy.call_count, 1)
        self.assertEqual(len(evidence), 1)

        # 4. _records spawns zstd once for a compressed Codex rollout.
        import zlib

        codex_path = self.records(
            "codex",
            [
                {"type": "session_meta", "payload": {"id": SID}},
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "hi"}],
                    },
                },
            ],
        )
        zst_path = codex_path.with_suffix(".jsonl.zst")
        zst_path.write_bytes(zlib.compress(codex_path.read_bytes()))
        codex_path.unlink()
        decoder = self.bin / "zstd"
        decoder.write_text(
            "#!"
            + sys.executable
            + "\nimport sys, zlib\nassert sys.argv[1] == '-dc'\n"
            + "sys.stdout.buffer.write(zlib.decompress(sys.stdin.buffer.read()))\n"
        )
        decoder.chmod(0o755)
        real_open = self.api.storage._open_zstd
        with patch.object(self.api.storage, "_open_zstd", side_effect=real_open) as zstd_spy:
            traced = self.invoke(self.request("trace", vendor="codex", timeout_seconds=5))
        self.assertEqual(traced["status"], "ok")
        self.assertEqual(zstd_spy.call_count, 1)

    def test_cli_returns_one_json_error_for_malformed_input(self):
        for data in ("{", "[]", "null", "{}"):
            with self.subTest(data=json.dumps(data, sort_keys=True, default=str)):
                out = self.cli(data)
                self.assertEqual(out.returncode, 2, out.stderr)
                result = json.loads(out.stdout)
                self.assertEqual(result["status"], "invalid")
                self.assertNotIn("Traceback", out.stderr)
        self.assertEqual(self.native_calls(), [])

    def test_cli_bounds_request_input_before_vendor_dispatch(self):
        out = self.cli(" " * (1024 * 1024 + 1))
        self.assertEqual(out.returncode, 2, out.stderr)
        self.assertEqual(json.loads(out.stdout)["status"], "invalid")
        self.assertEqual(self.native_calls(), [])

    def test_utf8_cli_byte_cap_includes_final_newline(self):
        self.records(
            "claude", [{"type": "user", "sessionId": SID, "message": {"content": 'é\\"' * 10000}}]
        )
        with patch.dict(os.environ, {"PYTHONIOENCODING": "ascii"}):
            out = self.cli(json.dumps(self.request("trace", max_bytes=1024)))
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout)["status"], "ok")
        self.assertLessEqual(len(out.stdout.encode("utf-8")), 1024)

    def test_response_compaction_cannot_erase_possible_dispatch(self):
        result = self.api.response(self.request("deliver", prompt="literal payload"))
        result.update(
            status="uncertain",
            dispatch="possible",
            correlation="x" * 5000,
            data={"details": "y" * 10000},
        )
        self.api._bound(result, 1024)
        self.assertEqual(result["dispatch"], "possible")
        self.assertEqual(result["status"], "uncertain")
        self.assertTrue(result["truncated"])

    def test_malformed_operation_is_not_reflected_as_an_unbounded_response(self):
        out = self.cli(json.dumps({"protocol": "harness.v1", "operation": "x" * 100000}))
        self.assertEqual(out.returncode, 2, out.stderr)
        self.assertEqual(json.loads(out.stdout)["status"], "invalid")
        self.assertLess(len(out.stdout.encode()), 4096)
        self.assertEqual(self.native_calls(), [])

    def test_symlinked_cli_finds_its_qualified_sibling_module(self):
        link = self.root / "harness-link"
        link.symlink_to(PROJECT / "harness")
        out = subprocess.run(
            [sys.executable, "-B", str(link), "rpc"],
            input=json.dumps({"protocol": "harness.v1", "operation": "capabilities"}),
            text=True,
            capture_output=True,
            timeout=5,
            cwd=str(self.root),
            env=dict(os.environ),
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout)["protocol"], "harness.v1")
        self.assertEqual(self.native_calls(), [])


class ReconciliationTests(ApiCase):
    def test_exact_user_input_is_observed_without_any_send(self):
        for vendor in ("claude", "codex"):
            with self.subTest(vendor=vendor):
                record = (
                    {
                        "type": "user",
                        "sessionId": SID,
                        "uuid": "native-user-1",
                        "message": {"content": "attempt-123 exact payload"},
                    }
                    if vendor == "claude"
                    else {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "id": "native-user-1",
                            "content": [
                                {"type": "input_text", "text": "attempt-123 exact payload"}
                            ],
                        },
                    }
                )
                records = (
                    [{"type": "session_meta", "payload": {"id": SID}}] if vendor == "codex" else []
                ) + [record]
                self.records(vendor, records)
                req = self.request("reconcile", vendor=vendor, prompt="attempt-123 exact payload")
                result = self.invoke(req)
                self.assertEqual(result["dispatch"], "confirmed")
                self.assertTrue(result["evidence"])
                self.assertEqual(result["target"], req["target"])
                self.assertEqual(result["correlation"], "attempt-123")
        self.assert_no_mutation()

    def test_dequeue_does_not_erase_queue_acceptance_or_invent_user_consumption(self):
        prompt = "literal payload"
        self.records(
            "claude",
            [
                {
                    "type": "queue-operation",
                    "operation": "enqueue",
                    "sessionId": SID,
                    "uuid": "queued",
                    "content": prompt,
                },
                {
                    "type": "queue-operation",
                    "operation": "dequeue",
                    "sessionId": SID,
                    "uuid": "dequeued",
                    "content": prompt,
                },
            ],
        )
        result = self.invoke(self.request("reconcile", prompt=prompt))
        self.assertEqual(result["dispatch"], "queued")
        self.assertTrue(result["evidence"])
        self.assertTrue(all(e["kind"] == "queued" for e in result["evidence"]))
        self.assertEqual(result["evidence"][0]["queue_state"], "consumption-unverified")
        self.assertEqual(self.native_calls(), [])

    def test_queue_receipt_does_not_become_confirmed_user_input(self):
        self.records(
            "claude",
            [
                {
                    "type": "queue-operation",
                    "operation": "enqueue",
                    "sessionId": SID,
                    "content": "attempt-123 exact payload",
                }
            ],
        )
        result = self.invoke(self.request("reconcile", prompt="attempt-123 exact payload"))
        self.assertNotEqual(result["dispatch"], "confirmed")
        self.assert_no_mutation()

    def test_whitespace_variant_and_wrong_session_record_are_not_exact_evidence(self):
        for record in (
            {"type": "user", "sessionId": SID, "message": {"content": " exact payload "}},
            {"type": "user", "sessionId": OTHER, "message": {"content": "exact payload"}},
        ):
            with self.subTest(record=json.dumps(record, sort_keys=True, default=str)):
                self.records("claude", [record])
                result = self.invoke(self.request("reconcile", prompt="exact payload"))
                self.assertNotEqual(result["dispatch"], "confirmed")
        self.assert_no_mutation()

    def test_absent_evidence_never_claims_safe_nonexecution(self):
        self.records("claude", [{"type": "assistant", "message": {"content": "exact payload"}}])
        result = self.invoke(self.request("reconcile", prompt="exact payload"))
        self.assertEqual(result["status"], "uncertain")
        self.assertEqual(result["dispatch"], "possible")
        self.assert_no_mutation()

    def test_compressed_codex_history_beyond_four_mib_retains_recent_receipt_and_trace(self):
        # Fake only decompression: exercise the actual bounded streaming reader,
        # native identity verification, recent-record ring, receipt and trace.
        prompt = "recent exact compressed-history payload"
        path = self.records(
            "codex", [{"type": "session_meta", "payload": {"id": SID}}], archived=True
        )
        filler = {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "x" * 65536}],
            },
        }
        with path.open("a") as stream:
            for _ in range(80):
                stream.write(json.dumps(filler) + "\n")
            self.assertGreater(stream.tell(), 4 * 1024 * 1024)
            stream.write(
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "id": "recent-compressed-user",
                            "content": [{"type": "input_text", "text": prompt}],
                        },
                    }
                )
                + "\n"
            )
        compressed = path.with_suffix(".jsonl.zst")
        path.rename(compressed)
        self.assertLess(compressed.stat().st_size, 64 * 1024 * 1024)
        decoder = self.bin / "zstd"
        decoder.write_text(
            "#!" + sys.executable + "\n" + "import shutil, sys\n"
            "assert sys.argv[1] == '-dc'\n"
            "try:\n"
            "    with (open(sys.argv[2], 'rb') if len(sys.argv) == 3 else sys.stdin.buffer) as stream:\n"
            "        shutil.copyfileobj(stream, sys.stdout.buffer, 65536)\n"
            "except BrokenPipeError:\n"
            "    pass\n"
        )
        decoder.chmod(0o755)
        reconciled = self.invoke(
            self.request("reconcile", vendor="codex", prompt=prompt, timeout_seconds=3)
        )
        traced = self.invoke(
            self.request("trace", vendor="codex", limit=1, max_bytes=1024, timeout_seconds=3)
        )
        with self.subTest(operation="reconcile"):
            self.assertEqual(reconciled["dispatch"], "confirmed")
            self.assertEqual(reconciled["evidence"][-1]["native_item_id"], "recent-compressed-user")
        with self.subTest(operation="trace"):
            self.assertEqual(len(traced["data"]["records"]), 1)
            self.assertEqual(traced["data"]["records"][-1]["text"], prompt)
            self.assertLessEqual(
                len(json.dumps(traced, ensure_ascii=False, separators=(",", ":")).encode()) + 1,
                1024,
            )
        self.assertTrue(reconciled["truncated"])
        self.assertTrue(traced["truncated"])
        self.assertEqual(self.native_calls(), [])

    def test_codex_rollout_identity_mismatch_is_not_target_evidence(self):
        self.records(
            "codex",
            [
                {"type": "session_meta", "payload": {"id": OTHER}},
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "exact payload"}],
                    },
                },
            ],
        )
        result = self.invoke(self.request("reconcile", vendor="codex", prompt="exact payload"))
        self.assertNotEqual(result["dispatch"], "confirmed")
        self.assert_no_mutation()

    def test_user_proof_survives_later_matching_queue_receipts_and_output_trim(self):
        prompt = "exact payload"
        records = [
            {"type": "user", "sessionId": SID, "uuid": "user-proof", "message": {"content": prompt}}
        ]
        records += [
            {
                "type": "queue-operation",
                "operation": "enqueue",
                "sessionId": SID,
                "uuid": str(i),
                "content": prompt,
            }
            for i in range(110)
        ]
        self.records("claude", records)
        for cap in (1024, 32768):
            result = self.invoke(self.request("reconcile", prompt=prompt, max_bytes=cap))
            self.assertEqual(result["dispatch"], "confirmed")
            self.assertTrue(any(e["kind"] == "user-input" for e in result["evidence"]))

    def test_reconcile_observes_literal_composer_prefix_without_sending_input(self):
        self.records(
            "claude",
            [
                {
                    "type": "user",
                    "sessionId": SID,
                    "uuid": "native-user",
                    "message": {"content": "! historical literal payload"},
                }
            ],
        )
        result = self.invoke(self.request("reconcile", prompt="! historical literal payload"))
        self.assertEqual(result["dispatch"], "confirmed")
        self.assertTrue(result["evidence"])
        self.assertEqual(self.native_calls(), [])

    def test_codex_missing_rollout_identity_cannot_confirm_input(self):
        self.records(
            "codex",
            [
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "exact payload"}],
                    },
                }
            ],
        )
        result = self.invoke(self.request("reconcile", vendor="codex", prompt="exact payload"))
        self.assertNotEqual(result["dispatch"], "confirmed")
        self.assertEqual(self.native_calls(), [])

    def test_recent_input_after_large_history_remains_observable(self):
        for vendor in ("claude", "codex"):
            with self.subTest(vendor=vendor):
                header = (
                    [{"type": "session_meta", "payload": {"id": SID}}] if vendor == "codex" else []
                )
                path = self.records(vendor, header)
                padding = json.dumps({"type": "bookkeeping", "padding": "x" * 1000}) + "\n"
                receipt = (
                    {
                        "type": "user",
                        "sessionId": SID,
                        "uuid": "recent-user",
                        "message": {"content": "recent exact payload"},
                    }
                    if vendor == "claude"
                    else {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "id": "recent-user",
                            "content": [{"type": "input_text", "text": "recent exact payload"}],
                        },
                    }
                )
                with path.open("a") as stream:
                    for _ in range(5000):
                        stream.write(padding)
                    stream.write(json.dumps(receipt) + "\n")
                result = self.invoke(
                    self.request(
                        "reconcile", vendor=vendor, prompt="recent exact payload", timeout_seconds=2
                    )
                )
                self.assertEqual(result["dispatch"], "confirmed")
        self.assert_no_mutation()

    def test_exact_session_lookup_is_not_lost_behind_5000_unrelated_files(self):
        noise = self.root / "claude" / "projects" / "noise"
        noise.mkdir(parents=True)
        for i in range(5100):
            (noise / ("noise-" + str(i))).touch()
        self.records(
            "claude",
            [
                {
                    "type": "user",
                    "sessionId": SID,
                    "uuid": "real-input",
                    "message": {"content": "exact payload"},
                }
            ],
        )
        result = self.invoke(self.request("reconcile", prompt="exact payload", timeout_seconds=3))
        self.assertEqual(result["dispatch"], "confirmed")
        self.assert_no_mutation()

    def test_oversized_native_record_id_cannot_expand_receipt_envelope(self):
        self.records(
            "claude",
            [
                {
                    "type": "user",
                    "sessionId": SID,
                    "uuid": "x" * 20000,
                    "message": {"content": "exact payload"},
                }
            ],
        )
        result = self.invoke(self.request("reconcile", prompt="exact payload", max_bytes=1024))
        self.assertEqual(result["dispatch"], "confirmed")
        self.assertLessEqual(
            len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()), 1024
        )


class DeliveryPhaseTests(ApiCase):
    @contextmanager
    def terminal_fixture(
        self, record_kind="user", paste_error=None, detach_error=None, attach_error=None
    ):
        path = self.records("claude", [])
        controls, submitted = [], []

        class Terminal:
            def getwinsize(self):
                return (40, 200)

            def sendcontrol(self, key):
                controls.append(key)

        terminal = Terminal()
        job = {
            "sessionId": SID,
            "id": "exact-native",
            "pid": 123,
            "kind": "background",
            "status": "idle",
        }

        def paste(p, prompt, before_submit=None, **kwargs):
            if kwargs.get("before_write"):
                kwargs["before_write"]()
            state = kwargs.get("stage_state")
            if state is not None:
                state.update(
                    started=True, body_complete=True, closing_marker="complete", enter_sent=False
                )
            self.assertIs(p, terminal)
            submitted.append(prompt)
            if before_submit:
                before_submit()
            if state is not None:
                state["enter_sent"] = True
            if paste_error:
                raise paste_error
            record = (
                {
                    "type": "queue-operation",
                    "operation": "enqueue",
                    "sessionId": SID,
                    "content": prompt,
                    "uuid": "new-queue",
                }
                if record_kind == "queue"
                else {
                    "type": "user",
                    "sessionId": SID,
                    "uuid": "new-user",
                    "message": {"content": prompt},
                }
            )
            with path.open("a") as stream:
                stream.write(json.dumps(record) + "\n")

        real_poll = self.api.providers._poll_codex_receipt

        def fast_poll(req, h, b, *args, **kwargs):
            return real_poll(req, h, self.api.Budget(min(0.05, b.left())), *args, **kwargs)

        patches = [
            patch.object(
                self.api.providers,
                "_require_delivery_reserve",
                return_value={
                    "paste_seconds": 0.01,
                    "closing_seconds": 0.01,
                    "receipt_seconds": 0.02,
                    "cleanup_seconds": 0.01,
                },
            ),
            patch.object(self.api.providers, "CLAUDE_SUBMIT_SETTLE", 0.02),
            patch.object(self.api.providers, "CLAUDE_SUBMIT_RETRIES", 0),
            patch.object(self.api.providers, "_poll_codex_receipt", side_effect=fast_poll),
            patch.object(self.api.providers, "_claude_ready", return_value=job),
            patch.object(
                self.api.providers, "_claude_post_identity", side_effect=verified_post_identity
            ),
            patch.object(
                self.h,
                "claude_attach",
                side_effect=attach_error,
                return_value=(terminal, self.h.Capture()),
            ),
            patch.object(self.h, "paste", side_effect=paste),
            patch.object(self.h, "pump", return_value=True),
            patch.object(self.h, "detach_claude", side_effect=detach_error),
            patch.object(self.h, "close_tui"),
        ]
        with ExitStack() as stack:
            mocks = [stack.enter_context(p) for p in patches]
            yield submitted, controls, mocks

    def test_unverified_false_detach_signal_preserves_receipt_but_fails_cleanup(self):
        with self.terminal_fixture(), patch.object(self.h, "detach_claude", return_value=False):
            result = self.invoke(self.request("deliver", prompt="literal payload"))
        self.assertEqual(result["dispatch"], "confirmed")
        self.assertTrue(result["evidence"])
        self.assertEqual(result["cleanup"], "failed")

    def test_confirmed_and_queued_evidence_survive_detach_failure(self):
        for kind, dispatch in (("user", "confirmed"), ("queue", "queued")):
            with (
                self.subTest(kind=kind),
                self.terminal_fixture(
                    record_kind=kind, detach_error=TimeoutError("PRIVATE_DETACH_DETAIL")
                ) as (submitted, _, _),
            ):
                result = self.invoke(self.request("deliver", prompt="attempt-123 exact payload"))
                self.assertEqual(result["dispatch"], dispatch)
                self.assertEqual(result["status"], "ok")
                self.assertEqual(result["cleanup"], "failed")
                self.assertEqual(len(submitted), 1)
                self.assertTrue(result["evidence"])
                self.assertNotIn("PRIVATE_DETACH_DETAIL", json.dumps(result))

    def test_timeout_before_input_is_distinct_from_timeout_during_paste(self):
        for phase, expected in (("attach", "not_started"), ("paste", "possible")):
            with (
                self.subTest(phase=phase),
                self.terminal_fixture(
                    attach_error=TimeoutError("PRIVATE_SETUP_DETAIL")
                    if phase == "attach"
                    else None,
                    paste_error=TimeoutError("PRIVATE_INPUT_DETAIL") if phase == "paste" else None,
                ) as (submitted, _, _),
            ):
                result = self.invoke(self.request("deliver", prompt="attempt-123 exact payload"))
                self.assertEqual(result["dispatch"], expected)
                # No input in either phase; an interrupted attach may itself have revived
                # the session, so neither is a safe not_started retry candidate.
                self.assertEqual(result["status"], "uncertain")
                self.assertEqual(len(submitted), 0 if phase == "attach" else 1)
                self.assertNotIn("PRIVATE_", json.dumps(result))

    def test_session_contention_cannot_submit_and_reconcile_never_replays(self):
        with self.terminal_fixture() as (submitted, _, _):
            req = self.request("deliver", prompt="attempt-123 exact payload")
            with self.api.core._session_lock(req, self.h):
                result = self.invoke(req)
            self.assertEqual(result["dispatch"], "not_started")
            self.assertEqual(result["status"], "unavailable")
            self.assertEqual(submitted, [])
            result = self.invoke(req)
            self.assertEqual(result["dispatch"], "confirmed")
            for _ in range(2):
                result = self.invoke(self.request("reconcile", prompt="attempt-123 exact payload"))
                self.assertEqual(result["dispatch"], "confirmed")
            self.assertEqual(submitted, ["attempt-123 exact payload"])

    def test_mismatched_claude_readiness_identity_cannot_submit(self):
        self.records("claude", [])
        with (
            patch.object(self.api.providers, "_claude_ready", return_value={"sessionId": OTHER}),
            patch.object(self.h, "claude_attach") as attach,
            patch.object(self.h, "paste") as submit,
        ):
            result = self.invoke(self.request("deliver", prompt="exact payload"))
        self.assertEqual(result["dispatch"], "not_started")
        self.assertEqual(result["reason"], "native-identity-mismatch")
        attach.assert_not_called()
        submit.assert_not_called()

    def test_insufficient_preinput_reserve_is_unsent_and_closes_only_viewer(self):
        real_reserve = self.api.providers._require_delivery_reserve
        with (
            self.terminal_fixture() as (submitted, controls, _),
            patch.object(self.api.providers, "_require_delivery_reserve", side_effect=real_reserve),
            patch.object(self.h, "send_terminal") as write,
            patch.object(self.h, "detach_claude") as detach,
            patch.object(self.h, "close_tui") as close,
        ):
            result = self.invoke(
                self.request("deliver", prompt="literal payload", timeout_seconds=1)
            )
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["dispatch"], "not_started")
        self.assertEqual(result["reason"], "deadline-reserve-insufficient")
        self.assertEqual(submitted, [])
        self.assertEqual(controls, [])
        write.assert_not_called()
        detach.assert_not_called()
        close.assert_called_once()
        self.assertEqual(result["cleanup"], "ok")
        self.assertFalse(result["data"]["mechanical"]["operation_completed"])

    def test_missing_append_boundary_does_not_block_mechanical_delivery(self):
        with (
            self.terminal_fixture() as (submitted, controls, _),
            patch.object(self.api.storage, "_receipt_boundary", return_value=None),
            patch.object(self.h, "detach_claude") as detach,
        ):
            result = self.invoke(self.request("deliver", prompt="literal payload"))
        self.assertEqual(result["dispatch"], "possible")
        self.assertEqual(result["status"], "uncertain")
        self.assertEqual(submitted, ["literal payload"])
        self.assertEqual(controls, ["x", "s"])
        detach.assert_called_once()
        self.assertIs(result["data"]["mechanical"]["operation_completed"], True)
        self.assertFalse(result["evidence"])

    def test_compaction_cannot_relabel_historical_input_as_this_delivery(self):
        prompt = "historical exact payload"
        old = {
            "type": "user",
            "sessionId": SID,
            "uuid": "historical-user",
            "message": {"content": prompt},
        }
        with self.terminal_fixture(), patch.object(self.h, "paste") as submit:
            path = self.records("claude", [old])
            with path.open("a") as stream:
                padding = json.dumps({"type": "bookkeeping", "padding": "x" * 1000}) + "\n"
                for _ in range(5000):
                    stream.write(padding)
            submit.side_effect = lambda *_, **kw: (
                kw["before_write"](),
                path.write_text(json.dumps(old) + "\n"),
            )
            result = self.invoke(self.request("deliver", prompt=prompt, timeout_seconds=0.5))
        self.assertEqual(result["dispatch"], "possible")
        self.assertEqual(result["status"], "uncertain")
        self.assertFalse(result["evidence"])
        submit.assert_called_once()

    def test_codex_endpoint_alias_cannot_bypass_exact_session_lock(self):
        first = self.request("deliver", vendor="codex", prompt="exact payload")
        second = self.request("deliver", vendor="codex", prompt="exact payload")
        second["target"]["endpoint"] = "unix://" + str(self.root / "alternate.sock")
        with self.api.core._session_lock(first, self.h):
            result = self.invoke(second)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["dispatch"], "not_started")
        self.assertEqual(result["reason"], "session-busy")
        self.assertEqual(self.native_calls(), [])

    def test_tui_normalizes_only_missing_or_dumb_term(self):
        for current, expected in (
            (None, "xterm-256color"),
            ("", "xterm-256color"),
            ("dumb", "xterm-256color"),
            ("screen-256color", "screen-256color"),
        ):
            with self.subTest(term=current):
                terminal = MagicMock()
                terminal.isalive.return_value = True
                fake = SimpleNamespace(
                    spawn=MagicMock(return_value=terminal), ExceptionPexpect=RuntimeError
                )
                env = dict(os.environ)
                env.pop("TERM", None)
                if current is not None:
                    env["TERM"] = current
                with (
                    patch.dict(os.environ, env, clear=True),
                    patch.object(self.h, "pexpect", fake),
                    patch.object(self.h, "require_pexpect"),
                    patch.object(self.h, "wait_terminal_input"),
                    patch.object(self.h, "pump", return_value=True),
                ):
                    self.h.tui("claude", [])
                self.assertEqual(fake.spawn.call_args.kwargs["env"]["TERM"], expected)
        self.assertEqual(self.native_calls(), [])


class MechanicalDeliveryTests(ApiCase):
    terminal_fixture = DeliveryPhaseTests.terminal_fixture

    def test_literal_payloads_are_not_admitted_by_screen_or_text_heuristics(self):
        for prompt in (
            " leading ",
            "\nfirst\nmiddle\nlast\n",
            "e\u0301 é 👍🏻 👩\u200d💻",
            "/literal",
            "!literal",
            "# & ? prefix",
            "❯ › quoted",
            "\u0301literal\u200b",
        ):
            with (
                self.subTest(prompt=repr(prompt)),
                self.terminal_fixture() as (submitted, controls, _),
            ):
                result = self.invoke(self.request("deliver", prompt=prompt))
                self.assertEqual(submitted, [prompt])
                self.assertEqual(controls, ["x", "s"])
                self.assertEqual(result["dispatch"], "confirmed")
                self.assertIs(result["data"]["mechanical"]["operation_completed"], True)
                self.assertNotIn("work_completed", result["data"])

    def test_terminal_framing_control_errors_happen_before_native_input(self):
        for prompt in ("x\x00", "x\x03", "x\x1b[201~", "x\x7f"):
            with (
                self.subTest(prompt=repr(prompt)),
                self.terminal_fixture() as (submitted, controls, _),
            ):
                result = self.invoke(self.request("deliver", prompt=prompt))
                self.assertEqual(result["status"], "invalid")
                self.assertEqual(result["dispatch"], "not_started")
                self.assertFalse(submitted)
                self.assertFalse(controls)

    def test_incomplete_or_nonsensical_capture_does_not_block_input_or_detach(self):
        for text in ("", "\x1b[", "Allow this command? Yes / No", "retained draft without footer"):
            capture = self.h.Capture()
            capture.write(text)
            with (
                self.subTest(text=text),
                self.terminal_fixture() as (submitted, controls, _),
                patch.object(
                    self.h,
                    "claude_attach",
                    return_value=(
                        SimpleNamespace(sendcontrol=lambda key: controls.append(key)),
                        capture,
                    ),
                ),
                patch.object(
                    self.h, "paste", side_effect=lambda *a, **kw: kw["before_write"]()
                ) as paste,
                patch.object(self.h, "detach_claude") as detach,
            ):
                result = self.invoke(
                    self.request("deliver", prompt="literal payload", timeout_seconds=0.1)
                )
                paste.assert_called_once()
                detach.assert_called_once()
                self.assertEqual(controls, ["x", "s"])
                self.assertEqual(result["dispatch"], "possible")
                self.assertIs(result["data"]["mechanical"]["operation_completed"], True)

    def test_detach_precedes_optional_native_observation(self):
        order = []
        actual = self.api.providers._poll_codex_receipt
        actual_evidence = self.api.storage._appended_evidence
        polls = [0]

        def delayed_evidence(*args, **kwargs):
            polls[0] += 1
            if polls[0] == 3:
                path = next((self.root / "claude" / "projects").rglob(f"{SID}.jsonl"))
                with path.open("a") as stream:
                    stream.write(
                        json.dumps(
                            {
                                "type": "user",
                                "sessionId": SID,
                                "uuid": "after-detach",
                                "message": {"content": "literal payload"},
                            }
                        )
                        + "\n"
                    )
            return actual_evidence(*args, **kwargs)

        with (
            self.terminal_fixture(record_kind="queue"),
            patch.object(self.api.providers, "CLAUDE_SUBMIT_SETTLE", 0.05),
            patch.object(self.api.providers, "CLAUDE_SUBMIT_RETRIES", 0),
            patch.object(self.h, "detach_claude", side_effect=lambda *a: order.append("detach")),
            patch.object(self.api.storage, "_appended_evidence", side_effect=delayed_evidence),
            patch.object(
                self.api.providers,
                "_poll_codex_receipt",
                side_effect=lambda *a, **kw: (order.append("observe"), actual(*a, **kw))[1],
            ),
        ):
            result = self.invoke(self.request("deliver", prompt="literal payload"))
        self.assertEqual(result["dispatch"], "confirmed")
        self.assertEqual(order[0], "detach")
        self.assertIn("observe", order)

    def test_claude_confirm_submit_drains_pty_and_isolates_observation_errors(self):
        pumps = []
        with (
            self.terminal_fixture(record_kind="queue") as (_submitted, controls, _mocks),
            patch.object(self.api.providers, "CLAUDE_SUBMIT_SETTLE", 0.05),
            patch.object(self.api.providers, "CLAUDE_SUBMIT_RETRIES", 0),
            patch.object(
                self.api.storage,
                "_appended_evidence",
                side_effect=[[], self.api.Unavailable("append-receipt-unqualified"), []],
            ),
            patch.object(
                self.h,
                "pump",
                side_effect=lambda p, seconds=0.05: (pumps.append(seconds), True)[1],
            ),
        ):
            result = self.invoke(self.request("deliver", prompt="literal payload"))
        self.assertTrue(pumps, "submit confirmation must drain PTY via pump instead of sleep")
        self.assertEqual(controls, ["x", "s"])
        self.assertIs(result["data"]["mechanical"]["operation_completed"], True)
        self.assertEqual(result["data"]["mechanical"]["stages"]["send_now"], "completed")
        self.assertTrue(result["partial"])

    def test_mechanical_tui_attach_uses_liveness_without_footer_matching(self):
        terminal = MagicMock()
        terminal.isalive.return_value = True
        fake = SimpleNamespace(
            spawn=MagicMock(return_value=terminal), ExceptionPexpect=RuntimeError
        )
        with (
            patch.object(self.h, "pexpect", fake),
            patch.object(self.h, "require_pexpect"),
            patch.object(self.h, "pump", return_value=True),
            patch.object(self.h, "wait_terminal_input") as transport,
        ):
            self.h.tui("claude", [])
        transport.assert_called_once()
        # No screen-reading readiness exists to fall back on.
        for name in ("wait_screen", "CLAUDE_READY_RE", "CODEX_READY_RE", "STARTUP_ERROR_RE"):
            self.assertFalse(hasattr(self.h, name), name)

    def test_paste_preserves_literal_text_and_sends_one_completed_frame_then_enter(self):
        for prompt in (" \r\n e\u0301\n👍🏻\n❯ /literal ", "?\n!\n#\n&"):
            writes = []
            terminal = SimpleNamespace(send=lambda text: writes.append(text))
            stage = {}
            with (
                self.subTest(prompt=repr(prompt)),
                patch.object(self.h, "pump", return_value=True),
                patch.object(self.h, "wait_terminal_input"),
            ):
                self.h.paste(terminal, prompt, stage_state=stage)
            self.assertEqual(writes, ["\x1b[200~", prompt, "\x1b[201~", "\r"])
            self.assertIs(stage["enter_sent"], True)

    def test_optional_history_error_does_not_spend_transport_budget_or_block_delivery(self):
        budgets = []

        def unavailable(request, h, budget, result):
            budgets.append(budget.left())
            raise TimeoutError("PRIVATE_HISTORY_CAPTURE")

        with (
            self.terminal_fixture() as (submitted, controls, _),
            patch.object(self.api.storage, "_receipt_boundary", side_effect=unavailable),
            patch.object(self.h, "detach_claude") as detach,
        ):
            result = self.invoke(
                self.request("deliver", prompt="literal payload", timeout_seconds=3)
            )
        self.assertEqual(submitted, ["literal payload"])
        self.assertEqual(controls, ["x", "s"])
        detach.assert_called_once()
        self.assertTrue(budgets)
        self.assertLessEqual(budgets[0], 0.25)
        self.assertIs(result["data"]["mechanical"]["operation_completed"], True)
        self.assertEqual(result["dispatch"], "possible")
        self.assertNotIn("PRIVATE_HISTORY_CAPTURE", json.dumps(result))

    def test_partial_body_or_unclosed_frame_never_submits_or_sends_cleanup_keys(self):
        for body_complete, closing in ((False, "complete"), (True, "failed")):

            def fail(p, prompt, **kw):
                if kw.get("before_write"):
                    kw["before_write"]()
                kw["stage_state"].update(
                    started=True,
                    body_complete=body_complete,
                    closing_marker=closing,
                    enter_sent=False,
                )
                raise TimeoutError("PRIVATE_CAPTURE_OR_PAYLOAD")

            with (
                self.subTest(body_complete=body_complete, closing=closing),
                self.terminal_fixture() as (_, controls, _),
                patch.object(self.h, "paste", side_effect=fail),
                patch.object(self.h, "detach_claude") as detach,
                patch.object(self.h, "close_tui") as close,
            ):
                result = self.invoke(
                    self.request("deliver", prompt="literal payload", timeout_seconds=0.1)
                )
                self.assertEqual(result["dispatch"], "possible")
                self.assertFalse(controls)
                self.assertIs(result["data"]["mechanical"]["operation_completed"], False)
                self.assertNotIn("PRIVATE_CAPTURE_OR_PAYLOAD", json.dumps(result))
                if closing == "failed":
                    detach.assert_not_called()
                close.assert_called_once()

    def test_human_claude_commands_use_the_shared_core_under_the_lock(self):
        module = SimpleNamespace(_claude_cli_steer=MagicMock(), _claude_cli_rename=MagicMock())

        def check_locked(*args):
            self.assertEqual(args[1], SID)
            with self.assertRaisesRegex(self.h.HarnessError, "session-busy"):
                with self.h.session_lock("claude", SID):
                    self.fail("CLI bypassed shared lock")

        module._claude_cli_steer.side_effect = check_locked
        module._claude_cli_rename.side_effect = check_locked
        prompt = " /literal\r\ne\u0301\n👍🏻 ❯ "
        with (
            patch.object(self.h, "_local_api_module", return_value=module),
            patch.object(self.h, "claude_attach", side_effect=AssertionError("CLI-only attach")),
            patch.object(self.h, "paste", side_effect=AssertionError("CLI-only paste")),
        ):
            self.h.claude_steer(SID, prompt)
            self.h.claude_rename(SID, "synthetic worker")
        self.assertEqual(module._claude_cli_steer.call_args.args[1:], (SID, prompt))
        self.assertEqual(module._claude_cli_rename.call_args.args[1:], (SID, "synthetic worker"))
        for helper in (module._claude_cli_steer, module._claude_cli_rename):
            namespace = helper.call_args.args[0]
            self.assertIs(namespace._operation, self.h._operation)
            self.assertIs(namespace.session_lock, self.h.session_lock)

    def test_transport_readiness_failure_is_not_started_and_sends_zero_keys(self):
        actual_paste = self.h.paste
        with (
            self.terminal_fixture() as (submitted, controls, _),
            patch.object(self.h, "paste", actual_paste),
            patch.object(
                self.h,
                "wait_terminal_input",
                side_effect=self.h.HarnessError("native-terminal-mode-unavailable"),
            ),
            patch.object(self.h, "terminal_input_ready", return_value=False),
            patch.object(self.h, "send_terminal") as write,
            patch.object(self.h, "detach_claude") as detach,
            patch.object(self.h, "close_tui") as close,
        ):
            result = self.invoke(self.request("deliver", prompt="literal payload"))
        self.assertEqual(result["dispatch"], "not_started")
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["reason"], "native-terminal-mode-unavailable")
        self.assertEqual(
            result["data"]["mechanical"]["errors"][0]["reason"], "native-terminal-mode-unavailable"
        )
        self.assertFalse(result["data"]["mechanical"]["operation_completed"])
        self.assertFalse(submitted)
        self.assertFalse(controls)
        write.assert_not_called()
        detach.assert_not_called()
        close.assert_called_once()

    def test_human_codex_commands_use_typed_core_under_shared_lock_without_terminal(self):
        module = SimpleNamespace(_codex_cli_steer=MagicMock(), _codex_cli_rename=MagicMock())

        def check_locked(*args):
            self.assertEqual(args[1], SID)
            with self.assertRaisesRegex(self.h.HarnessError, "session-busy"):
                with self.h.session_lock("codex", SID):
                    self.fail("typed CLI bypassed shared lock")

        module._codex_cli_steer.side_effect = check_locked
        module._codex_cli_rename.side_effect = check_locked
        with (
            patch.object(self.h, "_local_api_module", return_value=module),
            patch.object(self.h, "tui", side_effect=AssertionError("TUI forbidden")),
            patch.object(self.h, "paste", side_effect=AssertionError("paste forbidden")),
        ):
            prompt = " literal\r\nUnicode: 👩\u200d💻 e\u0301 "
            self.h.codex_steer(SID, prompt, endpoint="unix:///fixture.sock")
            self.h.codex_rename(SID, "synthetic worker", endpoint="unix:///fixture.sock")
        module._codex_cli_steer.assert_called_once()
        module._codex_cli_rename.assert_called_once()
        self.assertEqual(
            module._codex_cli_steer.call_args.args[1:], (SID, prompt, "unix:///fixture.sock")
        )
        self.assertEqual(
            module._codex_cli_rename.call_args.args[1:],
            (SID, "synthetic worker", "unix:///fixture.sock"),
        )
        for helper in (module._codex_cli_steer, module._codex_cli_rename):
            namespace = helper.call_args.args[0]
            self.assertIs(namespace._operation, self.h._operation)
            self.assertIs(namespace.session_lock, self.h.session_lock)


class CodexCliNameBindingTests(ApiCase):
    def test_cli_rename_uses_the_structured_rename_route_and_never_replays(self):
        proxy = load_proxy()

        seen = []

        def route(request, h, budget, result, module):
            seen.append((request["operation"], request["name"], sorted(result["data"]["rename"])))
            result["dispatch"] = "possible"
            raise proxy.ProxyUnavailable("proxy-closed", may_have_sent=True)

        with (
            patch.object(self.api.providers, "_rename_codex", side_effect=route),
            patch.object(self.h, "tui", side_effect=AssertionError("TUI forbidden")),
            patch.object(self.h, "paste", side_effect=AssertionError("paste forbidden")),
        ):
            with self.assertRaisesRegex(self.h.HarnessError, "name change possible; do not replay"):
                self.api._codex_cli_rename(
                    self.h, SID, "synthetic name", "unix://" + str(self.root / "daemon.sock")
                )
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][:2], ("rename", "synthetic name"))
        self.assertIn("association_preserved", seen[0][2])


class NativeAssociationTests(ApiCase):
    def observe_pages(self, pages):
        calls = []
        page_index = 0
        connection = MagicMock()
        connection.__enter__.return_value = connection

        def request(method, params):
            nonlocal page_index
            calls.append((method, params))
            if method == "thread/loaded/list":
                page = pages[page_index]
                page_index += 1
                return page
            self.assertEqual(method, "thread/read")
            self.assertEqual(params, {"threadId": SID, "includeTurns": False})
            self.assertGreater(page_index, 0)
            self.assertIn(SID, pages[page_index - 1].get("data", []))
            return {"thread": {"id": SID, "name": "canonical native worker"}}

        connection.request.side_effect = request
        module = fake_proxy_module(MagicMock(return_value=connection))
        req = self.request("observe", vendor="codex")
        with (
            patch.object(self.api.core, "_proxy_module", return_value=module),
            patch.object(
                self.api.core,
                "_codex_ensure_default_daemon",
                side_effect=AssertionError("start forbidden"),
            ),
        ):
            result = self.invoke(req)
        self.assertEqual(module.CodexProxy.call_args.args[2], req["target"]["endpoint"])
        self.assertEqual(
            [method for method, _ in calls if method != "thread/loaded/list"],
            ["thread/read"] if result["data"]["managed"] else [],
        )
        self.assertEqual(self.native_calls(), [])
        return result, calls

    def test_exact_native_loaded_association_and_pagination(self):
        result, calls = self.observe_pages(
            [{"data": [OTHER], "nextCursor": "next"}, {"data": [SID]}]
        )
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["data"]["managed"])
        self.assertEqual(result["data"]["state"], "loaded")
        self.assertEqual(calls[1][1], {"limit": 100, "cursor": "next"})
        self.assertEqual(calls[2], ("thread/read", {"threadId": SID, "includeTurns": False}))
        self.assertEqual(
            (
                result["data"]["name"],
                result["data"]["name_source"],
                result["data"]["name_observed"],
                result["partial"],
            ),
            ("canonical native worker", "native-thread-metadata", True, False),
        )
        self.assertEqual(result["evidence"][0]["session_id"], SID)
        self.assertEqual(
            result["evidence"][0]["endpoint"], self.request(vendor="codex")["target"]["endpoint"]
        )

    def test_absent_malformed_or_unbounded_loaded_list_is_not_management_proof(self):
        for pages in (
            [{"data": [OTHER]}],
            [{"data": [{"id": SID}]}],
            [{"data": [], "nextCursor": "next"}] * 5,
        ):
            with self.subTest(pages=json.dumps(pages, sort_keys=True)):
                result, calls = self.observe_pages(pages)
                self.assertEqual(result["status"], "unavailable")
                self.assertIsNone(result["data"]["managed"])
                self.assertLessEqual(len(calls), 5)


class TerminalDeadlineTests(ApiCase):
    def test_saturated_terminal_write_times_out_and_restores_blocking_mode(self):
        # A subprocess hard limit also catches regressions to a blocking os.write.
        # Raw slave input has finite buffering and no reader; no vendor runs.
        code = r"""import json, os, runpy, sys, time, tty
h = runpy.run_path(sys.argv[1])
master, slave = os.openpty()
try:
    tty.setraw(slave)
    os.set_blocking(master, True)
    terminal = type("Terminal", (), {"child_fd": master, "isalive": lambda self: True})()
    h["_operation"].deadline = time.monotonic() + 0.1
    started = time.monotonic()
    try:
        h["send_terminal"](terminal, "x" * (8 * 1024 * 1024))
    except TimeoutError:
        print(json.dumps({"timed_out": True, "elapsed": time.monotonic() - started,
                          "blocking": os.get_blocking(master)}))
    else:
        print(json.dumps({"timed_out": False}))
finally:
    os.close(master)
    os.close(slave)
"""
        out = subprocess.run(
            [sys.executable, "-B", "-c", code, str(PROJECT / "harness_runtime.py")],
            text=True,
            capture_output=True,
            timeout=3,
            env=dict(os.environ),
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        result = json.loads(out.stdout)
        self.assertTrue(result["timed_out"])
        self.assertTrue(result["blocking"])
        self.assertLess(result["elapsed"], 1)
        self.assertEqual(self.native_calls(), [])

    def test_saturated_paste_body_and_closing_marker_obey_overall_deadline(self):
        # Real PTY buffering, no slave reader or vendor. A child hard timeout
        # protects the runner against a regression to blocking terminal writes.
        code = r"""import json, os, runpy, sys, time, tty
h = runpy.run_path(sys.argv[1])
master, slave = os.openpty()
try:
    tty.setraw(slave)
    os.set_blocking(master, True)
    terminal = type("Terminal", (), {"child_fd": master, "isalive": lambda self: True})()
    original = time.monotonic() + 0.3
    h["_operation"].deadline = original
    state = {}
    started = time.monotonic()
    try:
        h["paste"](terminal, "x" * 65536, stage_state=state, paste_timeout=0.05,
                   before_submit=lambda: (_ for _ in ()).throw(AssertionError("submit forbidden")))
    except TimeoutError:
        print(json.dumps({"elapsed": time.monotonic()-started, "state": state,
                          "blocking": os.get_blocking(master),
                          "deadline_restored": h["_operation"].deadline == original}))
    else:
        raise AssertionError("saturated paste unexpectedly completed")
finally:
    os.close(master)
    os.close(slave)
"""
        out = subprocess.run(
            [sys.executable, "-B", "-c", code, str(PROJECT / "harness_runtime.py")],
            text=True,
            capture_output=True,
            timeout=3,
            env=dict(os.environ),
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        result = json.loads(out.stdout)
        self.assertLess(result["elapsed"], 1)
        self.assertTrue(result["blocking"])
        self.assertTrue(result["deadline_restored"])
        self.assertIs(result["state"]["started"], True)
        self.assertIs(result["state"]["body_complete"], False)
        self.assertEqual(result["state"]["closing_marker"], "unverified")
        self.assertIs(result["state"]["enter_sent"], False)
        self.assertEqual(self.native_calls(), [])


class DiagnosticTests(ApiCase):
    def test_trace_is_exact_session_only_and_excludes_request_blobs(self):
        self.records(
            "claude",
            [
                {"type": "user", "sessionId": SID, "message": {"content": "VISIBLE-USER"}},
                {"type": "api-request-blob", "content": "PRIVATE-SYSTEM-PROMPT"},
                {"type": "assistant", "sessionId": SID, "message": {"content": "VISIBLE-REPLY"}},
            ],
        )
        self.records(
            "claude", [{"type": "user", "message": {"content": "UNRELATED-SESSION"}}], sid=OTHER
        )
        result = self.invoke(self.request("trace", max_bytes=1024, limit=10))
        self.assertEqual(result["status"], "ok")
        data = json.dumps(result["data"])
        self.assertIn("VISIBLE-USER", data)
        self.assertIn("VISIBLE-REPLY", data)
        self.assertNotIn("PRIVATE-SYSTEM-PROMPT", data)
        self.assertNotIn("UNRELATED-SESSION", data)
        self.assert_no_mutation()

    def test_giant_record_keeps_serialized_response_bounded(self):
        self.records(
            "claude", [{"type": "user", "sessionId": SID, "message": {"content": ('\\"é' * 20000)}}]
        )
        result = self.invoke(self.request("trace", max_bytes=1024, limit=10))
        self.assertTrue(result["truncated"] or result["partial"])
        self.assertLessEqual(
            len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()), 1024
        )
        self.assert_no_mutation()

    def live_claude_row(self):
        return {
            "sessionId": SID,
            "id": "native-short",
            "pid": 123,
            "startedAt": 1793844000000,
            "kind": "background",
        }

    def test_live_claude_snapshot_uses_only_bounded_read_only_logs(self):
        self.roster.write_text(json.dumps([self.live_claude_row()]))
        with (
            patch.object(
                self.api.providers, "_claude_ready", side_effect=AssertionError("revive forbidden")
            ),
            patch.object(self.h, "claude_attach", side_effect=AssertionError("attach forbidden")),
            patch.object(self.h, "tui", side_effect=AssertionError("terminal forbidden")),
        ):
            result = self.invoke(self.request("snapshot", max_bytes=1024))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["dispatch"], "not_started")
        self.assertTrue(result["partial"])
        self.assertIn("SYNTHETIC TERMINAL OUTPUT", result["data"]["text"])
        self.assertEqual(result["data"]["source"], "native-terminal-log")
        self.assertEqual(self.native_calls().count(["logs", "native-short"]), 1)
        self.assertLessEqual(
            len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()), 1024
        )
        self.assert_no_mutation()

    def test_snapshot_style_runs_are_raw_evidence_within_the_byte_bound(self):
        self.roster.write_text(json.dumps([self.live_claude_row()]))
        grey = "\x1b[38;2;153;153;153m"
        raw = "\u276f " + grey + "/mcp\x1b[39m\n" + ("a" + grey + "b\x1b[39m") * 3000
        for limit in (1024, 8192):
            with self.subTest(limit=limit), patch.dict(os.environ, {"HARNESS_TEST_LOG_TEXT": raw}):
                result = self.invoke(self.request("snapshot", max_bytes=limit))
            data = result["data"]
            self.assertTrue(result["truncated"])
            self.assertLessEqual(
                len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()), limit
            )
            self.assertTrue(data["style"])
            for start, end, fg, faint in data["style"]:
                self.assertTrue(0 <= start < end <= len(data["text"]))
                self.assertEqual(
                    (data["text"][start:end], fg, faint), ("b" * (end - start), "#999999", False)
                )
        with patch.dict(os.environ, {"HARNESS_TEST_LOG_TEXT": raw[:40]}):
            data = self.invoke(self.request("snapshot"))["data"]
        self.assertEqual(data["text"][:6], "\u276f /mcp")
        self.assertEqual(data["style"][0], [2, 6, "#999999", False])
        self.assert_no_mutation()

    def test_snapshot_escaped_log_output_obeys_entire_response_cap(self):
        self.roster.write_text(json.dumps([self.live_claude_row()]))
        with patch.dict(os.environ, {"HARNESS_TEST_LOG_TEXT": '\\"é' * 5000}):
            result = self.invoke(self.request("snapshot", max_bytes=1024))
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["truncated"])
        self.assertLessEqual(
            len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()), 1024
        )
        self.assert_no_mutation()

    def test_snapshot_identity_change_discards_observed_text(self):
        for field, value in (
            ("sessionId", OTHER),
            ("id", "replacement"),
            ("pid", 456),
            ("startedAt", 1793847600000),
        ):
            with self.subTest(field=field):
                before = self.live_claude_row()
                after = {**before, field: value}
                replacement = self.root / "roster-after.json"
                replacement.write_text(json.dumps([after]))
                self.roster.write_text(json.dumps([before]))
                with patch.dict(
                    os.environ,
                    {
                        "HARNESS_TEST_ROSTER_AFTER_LOGS": str(replacement),
                        "HARNESS_TEST_LOG_TEXT": "DO_NOT_RELEASE_CHANGED_IDENTITY",
                    },
                ):
                    result = self.invoke(self.request("snapshot"))
                self.assertEqual(result["status"], "unavailable")
                self.assertEqual(result["dispatch"], "not_started")
                self.assertNotIn("DO_NOT_RELEASE_CHANGED_IDENTITY", json.dumps(result))
        self.assert_no_mutation()

    def test_unverifiable_or_ambiguous_live_identity_never_reads_logs(self):
        row = self.live_claude_row()
        cases = [
            [{k: v for k, v in row.items() if k != "startedAt"}],
            [{**row, "pid": 0}],
            [{**row, "kind": "interactive"}],
            [row, {**row, "id": "another-short"}],
        ]
        for rows in cases:
            with self.subTest(rows=json.dumps(rows, sort_keys=True)):
                self.roster.write_text(json.dumps(rows))
                result = self.invoke(self.request("snapshot"))
                self.assertEqual(result["status"], "unavailable")
                self.assertEqual(result["dispatch"], "not_started")
        self.assertFalse(any(argv[0] == "logs" for argv in self.native_calls()))
        self.assert_no_mutation()

    def test_stopped_or_archived_snapshot_cannot_start_or_revive(self):
        for vendor in ("claude", "codex"):
            with self.subTest(vendor=vendor):
                self.records(vendor, [{}], archived=vendor == "codex")
                with (
                    patch.object(
                        self.api.providers,
                        "_claude_ready",
                        side_effect=AssertionError("revive forbidden"),
                    ) as ready,
                    patch.object(
                        self.api.providers,
                        "_codex_bind_existing",
                        side_effect=AssertionError("resume forbidden"),
                    ) as resume,
                    patch.object(
                        self.api.core,
                        "_codex_ensure_default_daemon",
                        side_effect=AssertionError("start forbidden"),
                    ),
                ):
                    result = self.invoke(self.request("snapshot", vendor=vendor))
                self.assertEqual(result["status"], "unavailable")
                self.assertEqual(result["dispatch"], "not_started")
                # Snapshot is running-only: neither shared revival path may be entered.
                self.assertEqual((ready.call_count, resume.call_count), (0, 0), "revival entered")
        self.assert_no_mutation()


class EnumerationTests(ApiCase):
    def test_compressed_readers_resolve_existing_decoder_outside_service_path(self):
        path = self.records(
            "codex",
            [{"type": "session_meta", "payload": {"id": SID, "cwd": str(self.root)}}],
            archived=True,
        )
        packed = path.with_suffix(".jsonl.zst")
        path.rename(packed)
        arm, intel = self.root / "arm-bin", self.root / "intel-bin"
        arm.mkdir()
        intel.mkdir()
        decoder = (
            "#!" + sys.executable + "\nimport shutil, sys\n"
            "assert sys.argv[1] == '-dc'\n"
            "source = open(sys.argv[2], 'rb') if len(sys.argv) == 3 else sys.stdin.buffer\n"
            "shutil.copyfileobj(source, sys.stdout.buffer)\n"
        )

        def observe(call):
            try:
                return call()
            except Exception as exc:
                return type(exc).__name__ + ":" + str(exc)

        for selection, selected in (("path", self.bin), ("arm", arm), ("intel", intel)):
            with self.subTest(selection=json.dumps(selection, sort_keys=True)):
                for directory in (self.bin, arm, intel):
                    candidate = directory / "zstd"
                    candidate.write_text(
                        decoder if directory == selected else "#!" + sys.executable + "\nexit(23)\n"
                    )
                    candidate.chmod(0o755)
                    if directory != selected and directory in (self.bin, arm):
                        if selection != "path" and (directory == self.bin or selection == "intel"):
                            candidate.unlink()
                with (
                    patch.dict(os.environ, {"PATH": str(self.bin)}),
                    patch.object(self.api.sys, "platform", "darwin"),
                    patch.object(
                        self.api.core,
                        "ZSTD_MACOS_SEARCH_PATH",
                        os.pathsep.join(map(str, (arm, intel))),
                    ),
                    patch.object(self.h, "_local_api_module", return_value=self.api),
                ):

                    def page_observation():
                        page = self.invoke(
                            self.request("sessions", "codex", target={"vendor": "codex"})
                        )
                        return (
                            [(row["session_id"], row["cwd"]) for row in page["data"]["sessions"]],
                            page["partial"],
                        )

                    def binding_observation():
                        binding = self.api.resolve_cli_target(self.h, SID, "codex", action="log")
                        return binding["path"], binding["storage_identity"]

                    observed = (
                        observe(page_observation),
                        observe(binding_observation),
                        observe(lambda: json.loads(self.h.read_lines(packed)[0])["payload"]["id"]),
                    )
                info = packed.stat()
                self.assertEqual(
                    observed,
                    (
                        ([(SID, str(self.root))], False),
                        (str(packed), (info.st_dev, info.st_ino)),
                        SID,
                    ),
                    "COMPRESSED READER RESOLUTION FAILED",
                )
        self.assertEqual(self.native_calls(), [])

    def test_compressed_dependency_gaps_are_distinct_from_unreadable_storage(self):
        path = self.records(
            "codex", [{"type": "session_meta", "payload": {"id": SID}}], archived=True
        )
        path.rename(path.with_suffix(".jsonl.zst"))
        decoder = self.bin / "zstd"
        for failure, category, reason in (
            ("absent", "decompressor_unavailable", "zstd-unavailable"),
            ("spawn", "decompressor_unavailable", "zstd-unavailable"),
            ("decode", "decompression_failed", "compressed-storage-unavailable"),
            ("resource", "unreadable", None),
            ("file", "unreadable", None),
        ):
            with self.subTest(failure=failure), ExitStack() as stack:
                if failure == "absent":
                    stack.enter_context(
                        patch.object(self.api.maintenance.shutil, "which", return_value=None)
                    )
                else:
                    decoder.write_text("#!" + sys.executable + "\nexit(17)\n")
                    decoder.chmod(0o755)
                if failure in {"spawn", "resource"}:
                    problem = (
                        PermissionError(errno.EACCES, "fixture decoder denied")
                        if failure == "spawn"
                        else OSError(errno.EMFILE, "fixture descriptors exhausted")
                    )
                    stack.enter_context(
                        patch.object(self.api.maintenance.subprocess, "Popen", side_effect=problem)
                    )
                if failure == "file":
                    opened = self.api.Path.open

                    def deny_packed(candidate, *args, **kwargs):
                        if candidate == path.with_suffix(".jsonl.zst"):
                            raise PermissionError(errno.EACCES, "fixture storage denied")
                        return opened(candidate, *args, **kwargs)

                    stack.enter_context(
                        patch.object(self.api.Path, "open", autospec=True, side_effect=deny_packed)
                    )
                # Resolve the saved log owner without opening a native endpoint.
                # The absent-decoder lookup patch must still allow provider lookup.
                stack.enter_context(patch.object(self.h, "cli", return_value=sys.executable))
                if failure == "absent":
                    self.api.maintenance.shutil.which.side_effect = lambda command, **kw: (
                        None if command == "zstd" else sys.executable
                    )
                stack.enter_context(
                    patch.object(
                        self.api.maintenance, "_installed_cli", return_value={"version": None}
                    )
                )
                stack.enter_context(
                    patch.object(
                        self.api.maintenance, "_installed_desktop", return_value={"version": None}
                    )
                )
                page = self.invoke(self.request("sessions", "codex", target={"vendor": "codex"}))
                inventory = self.invoke(
                    {
                        "protocol": "harness.v1",
                        "operation": "inventory",
                        "target": {"vendor": "codex"},
                        "timeout_seconds": 2,
                    }
                )
                skipped = page["data"]["skipped"]
                gaps = inventory["data"]["providers"][0]["coverage_gaps"]
                if reason:
                    with self.assertRaisesRegex(
                        self.h.HarnessError, reason, msg="HEADER DECODER FAILURE MISCLASSIFIED"
                    ):
                        self.api.resolve_cli_target(self.h, SID, "codex", action="log")
                self.assertEqual(
                    (
                        page["data"]["sessions"],
                        page["partial"],
                        {key: value for key, value in skipped.items() if value},
                        inventory["data"]["complete"],
                        reason in gaps if reason else "zstd-unavailable" not in gaps,
                    ),
                    ([], True, {category: 1}, False, True),
                    "COMPRESSED GAP MISCLASSIFIED",
                )
        self.assertEqual(self.native_calls(), [])

    def test_literal_query_and_stable_sort_use_only_metadata(self):
        self.roster.write_text(
            json.dumps(
                [
                    {
                        "id": "short-a",
                        "sessionId": SID,
                        "name": "worker[1]",
                        "cwd": "/isolated/a",
                        "state": "done",
                        "kind": "background",
                        "pid": None,
                    },
                    {
                        "id": "short-b",
                        "sessionId": OTHER,
                        "name": "worker1",
                        "cwd": "/isolated/b",
                        "state": "done",
                        "kind": "background",
                        "pid": None,
                    },
                ]
            )
        )
        req = self.request(
            "sessions",
            target={"vendor": "claude"},
            query="worker[1]",
            sort="name",
            descending=False,
            limit=10,
        )
        result = self.invoke(req)
        self.assertEqual(result["status"], "ok")
        self.assertEqual([r["session_id"] for r in result["data"]["sessions"]], [SID])
        self.assert_no_mutation()

    def test_saved_sessions_require_native_identity_and_expose_only_metadata(self):
        for vendor in ("claude", "codex"):
            with self.subTest(vendor=vendor):
                if vendor == "claude":
                    good = [
                        {
                            "type": "user",
                            "sessionId": SID,
                            "cwd": "/isolated/saved",
                            "message": {"content": "PRIVATE_TRANSCRIPT_TEXT"},
                        }
                    ]
                    bad = [
                        {
                            "type": "user",
                            "sessionId": SID,
                            "cwd": "/wrong",
                            "message": {"content": "PRIVATE_WRONG_SESSION"},
                        }
                    ]
                else:
                    good = [
                        {"type": "session_meta", "payload": {"id": SID, "cwd": "/isolated/saved"}},
                        {
                            "type": "response_item",
                            "payload": {
                                "type": "message",
                                "role": "user",
                                "content": [
                                    {"type": "input_text", "text": "PRIVATE_TRANSCRIPT_TEXT"}
                                ],
                            },
                        },
                    ]
                    bad = [{"type": "session_meta", "payload": {"id": SID, "cwd": "/wrong"}}]
                self.records(vendor, good)
                self.records(vendor, bad, sid=OTHER)
                result = self.invoke(
                    self.request(
                        "sessions", target={"vendor": vendor}, query="/isolated/saved", sort="cwd"
                    )
                )
                self.assertEqual(result["status"], "ok")
                rows = result["data"]["sessions"]
                self.assertEqual([r["session_id"] for r in rows], [SID])
                self.assertEqual(rows[0]["cwd"], "/isolated/saved")
                self.assertIsNone(rows[0]["managed"])
                self.assertNotIn("PRIVATE_", json.dumps(result))
        self.assert_no_mutation()

    def test_session_limit_and_diagnostic_deadline_are_explicit(self):
        self.roster.write_text(
            json.dumps(
                [
                    {"id": "short-a", "sessionId": SID, "name": "a", "state": "done"},
                    {"id": "short-b", "sessionId": OTHER, "name": "b", "state": "done"},
                ]
            )
        )
        result = self.invoke(
            self.request(
                "sessions", target={"vendor": "claude"}, sort="name", descending=False, limit=1
            )
        )
        self.assertEqual(len(result["data"]["sessions"]), 1)
        self.assertTrue(result["truncated"] or result["partial"])
        started = time.monotonic()
        with patch.dict(os.environ, {"HARNESS_TEST_DELAY": "2"}):
            result = self.invoke(self.request("observe", timeout_seconds=0.1))
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual(result["dispatch"], "not_started")
        self.assertNotEqual(result["status"], "ok")
        self.assert_no_mutation()

        self.records("codex", [{"type": "session_meta", "payload": {"id": SID}}], archived=True)
        with patch.object(
            self.api.storage, "_verify_session", side_effect=TimeoutError("deadline")
        ):
            page = self.invoke(self.request("sessions", "codex", target={"vendor": "codex"}))
        self.assertEqual(
            (
                page["status"],
                page["partial"],
                page["data"]["complete"],
                page["data"]["skipped"]["unreadable"],
                page["data"]["next_cursor"],
            ),
            ("ok", True, False, 0, None),
            "DISCOVERY DEADLINE BECAME UNREADABLE",
        )


def v7(i):
    return f"01a1aaab-9df0-7f00-b89f-ea44e28113{i:02x}"


class PagedEnumerationTests(ApiCase):
    """Cheap candidate pass, page-only header reads, keyset cursor and partial pages."""

    def rollouts(self, count, base_ns=1_800_000_000_000_000_000, step_ns=1_000_000_000):
        sids = []
        for i in range(count):
            sid = v7(i)
            path = self.records(
                "codex",
                [{"type": "session_meta", "payload": {"id": sid, "cwd": f"/isolated/{i}"}}],
                sid=sid,
            )
            os.utime(path, ns=(base_ns + i * step_ns, base_ns + i * step_ns))
            sids.append(sid)
        return sids  # oldest first

    def sessions(self, vendor="codex", **kw):
        kw.setdefault("timeout_seconds", 5)
        return self.invoke(self.request("sessions", target={"vendor": vendor}, **kw))

    def page_all(self, **kw):
        seen, cursor = [], None
        for _ in range(20):
            extra = dict(kw, cursor=cursor) if cursor else kw
            result = self.sessions(**extra)
            self.assertEqual(result["status"], "ok")
            seen.extend(r["session_id"] for r in result["data"]["sessions"])
            cursor = result["data"]["next_cursor"]
            if not cursor:
                self.assertTrue(result["data"]["complete"])
                return seen
        self.fail("paging did not terminate")

    def test_newest_first_reads_only_returned_headers(self):
        sids = self.rollouts(3)
        with patch.object(
            self.api.storage, "_verify_session", wraps=self.api.storage._verify_session
        ) as verify:
            result = self.sessions(limit=2, descending=True)
        self.assertEqual(result["status"], "ok")
        rows = result["data"]["sessions"]
        self.assertEqual([r["session_id"] for r in rows], [sids[2], sids[1]])
        self.assertEqual(verify.call_count, 2)
        self.assertEqual(rows[0]["cwd"], "/isolated/2")
        self.assertTrue(rows[0]["updated_at"] > rows[1]["updated_at"])
        self.assertTrue(rows[0]["created_at"].startswith("20"))  # UUIDv7 embedded time
        self.assertFalse(result["data"]["complete"])
        self.assertTrue(result["truncated"])
        self.assertIsNotNone(result["data"]["next_cursor"])
        self.assertEqual(result["data"]["total_candidates"], 3)
        self.assert_no_mutation()

    def test_cursor_pages_every_session_once_and_is_bound_to_parameters(self):
        sids = self.rollouts(5)
        self.assertEqual(self.page_all(limit=2, descending=True), list(reversed(sids)))
        self.assertEqual(self.page_all(limit=2, sort="session_id"), sorted(sids))
        cursor = self.sessions(limit=2, descending=True)["data"]["next_cursor"]
        for changes in (
            {"descending": False},
            {"sort": "name"},
            {"query": "x"},
            {"state": "archived"},
        ):
            result = self.sessions(**{"limit": 2, "descending": True, "cursor": cursor, **changes})
            self.assertEqual(result["status"], "invalid", changes)
        for bad in ("", "not-base64!", "e30", "x" * 20000):
            self.assertEqual(self.sessions(cursor=bad)["status"], "invalid")
        for name, value in (("cursor", cursor), ("since", "2026-01-01T00:00:00Z")):
            self.assertEqual(
                self.invoke(self.request("trace", **{name: value}))["status"], "invalid"
            )

    def test_response_bound_reanchors_cursor_to_last_kept_row(self):
        sids = self.rollouts(6)
        index = self.root / "codex" / "session_index.jsonl"
        index.write_text(
            "".join(json.dumps({"id": sid, "thread_name": "N" * 150}) + "\n" for sid in sids)
        )
        result = self.sessions(limit=6, descending=True, max_bytes=1500)
        self.assertEqual(result["status"], "ok")
        kept = result["data"]["sessions"]
        self.assertTrue(0 < len(kept) < 6)
        self.assertTrue(result["truncated"])
        self.assertFalse(result["data"]["complete"])
        self.assertLessEqual(len(json.dumps(result, separators=(",", ":")).encode()), 1500)
        self.assertEqual(
            self.page_all(limit=6, descending=True, max_bytes=1500), list(reversed(sids))
        )
        # A valid incoming name cursor can itself exceed a smaller next-page
        # budget. Re-anchoring to that cursor must not escape the wire cap.
        index.write_text(
            "".join(json.dumps({"id": sid, "thread_name": "N" * 1500}) + "\n" for sid in sids)
        )
        cursor = self.sessions(limit=1, sort="name")["data"]["next_cursor"]
        self.assertGreater(len(cursor), 1024)
        out = self.cli(
            json.dumps(
                self.request(
                    "sessions",
                    target={"vendor": "codex"},
                    sort="name",
                    cursor=cursor,
                    max_bytes=1024,
                )
            )
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertLessEqual(len(out.stdout.encode("utf-8")), 1024, "entire RPC reply must fit")
        bounded = json.loads(out.stdout)
        self.assertEqual(bounded["status"], "unavailable")
        self.assertEqual(bounded["reason"], "response-limit")
        self.assertTrue(bounded["partial"] and bounded["truncated"])
        self.assertEqual(bounded["data"], {})
        self.assert_no_mutation()

    def test_deadline_returns_verified_rows_and_resumable_cursor(self):
        sids = self.rollouts(4)
        real = self.api.storage._verify_session
        calls = []

        def slow(row, vendor, budget):
            calls.append(row["session_id"])
            failure = real(row, vendor, budget)
            if len(calls) == 2:
                budget.deadline = 0
            return failure

        with patch.object(self.api.storage, "_verify_session", side_effect=slow):
            result = self.sessions(limit=4, descending=True, timeout_seconds=1)
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["partial"])
        self.assertFalse(result["data"]["complete"])
        first = [r["session_id"] for r in result["data"]["sessions"]]
        self.assertEqual(first, [sids[3], sids[2]])
        rest = self.sessions(limit=4, descending=True, cursor=result["data"]["next_cursor"])
        self.assertEqual([r["session_id"] for r in rest["data"]["sessions"]], [sids[1], sids[0]])
        self.assertTrue(rest["data"]["complete"])

    def test_claude_updated_at_from_transcript_and_time_filters_precede_header_reads(self):
        old = self.records("claude", [{"type": "user", "sessionId": SID, "cwd": "/isolated/old"}])
        new = self.records(
            "claude", [{"type": "user", "sessionId": OTHER, "cwd": "/isolated/new"}], sid=OTHER
        )
        os.utime(old, ns=(1_700_000_000_000_000_000,) * 2)
        os.utime(new, ns=(1_800_000_000_000_000_000,) * 2)
        subagent = new.parent / OTHER / "subagents" / "agent-a.jsonl"
        subagent.parent.mkdir(parents=True)
        subagent.write_text(json.dumps({"type": "user", "sessionId": OTHER}) + "\n")
        result = self.sessions("claude", descending=True)
        rows = result["data"]["sessions"]
        self.assertEqual([r["session_id"] for r in rows], [OTHER, SID])
        self.assertTrue(all(r["updated_at"] for r in rows))
        self.assertEqual(result["data"]["unsupported_fields"], [])
        self.assertEqual(result["data"]["total_matched"], 2)
        self.assertFalse(result["partial"])
        with patch.object(
            self.api.storage, "_verify_session", wraps=self.api.storage._verify_session
        ) as verify:
            result = self.sessions("claude", since="2025-01-01T00:00:00Z")
        self.assertEqual([r["session_id"] for r in result["data"]["sessions"]], [OTHER])
        self.assertEqual(verify.call_count, 1)
        result = self.sessions("claude", until="2025-01-01T00:00:00+00:00")
        self.assertEqual([r["session_id"] for r in result["data"]["sessions"]], [SID])
        for bad in ("2025-01-01T00:00:00", "yesterday", 5):
            self.assertEqual(self.sessions("claude", since=bad)["status"], "invalid")
        self.assert_no_mutation()

    def test_identity_mismatch_is_counted_and_large_prefix_is_not_a_gap(self):
        sids = self.rollouts(2)
        self.records(
            "codex",
            [{"type": "session_meta", "payload": {"id": sids[0], "cwd": "/wrong"}}],
            sid=v7(9),
        )
        big = [
            {
                "type": "user",
                "sessionId": SID,
                "cwd": "/isolated/big",
                "message": {"content": "P" * 1000},
            }
        ] * 100
        self.records("claude", big)
        result = self.sessions()
        self.assertEqual(sorted(r["session_id"] for r in result["data"]["sessions"]), sorted(sids))
        self.assertEqual(result["data"]["skipped"]["identity_mismatch"], 1)
        self.assertTrue(result["partial"])
        result = self.sessions("claude")
        self.assertEqual([r["cwd"] for r in result["data"]["sessions"]], ["/isolated/big"])
        self.assertFalse(result["partial"])
        self.assertNotIn("PPPP", json.dumps(result))


class CodexSnapshotTests(ApiCase):
    @contextmanager
    def viewer(
        self,
        pages=None,
        text="ISOLATED SCREEN",
        settled=True,
        settle_error=None,
        on_settle=None,
        close_error=None,
    ):
        requests = []
        connection = MagicMock()
        connection.__enter__.return_value = connection

        def native_request(method, params):
            requests.append((method, params))
            if pages is None:
                return {"data": [SID]}
            return pages[len(requests) - 1]

        connection.request.side_effect = native_request
        module = fake_proxy_module(MagicMock(return_value=connection))
        terminal = SimpleNamespace()
        for name in ("send", "sendcontrol", "sendline", "write"):
            setattr(
                terminal, name, MagicMock(side_effect=AssertionError("terminal input forbidden"))
            )

        def tui(vendor, argv, **kw):
            capture = kw["output"]
            self.assertIsInstance(capture, self.h.ScreenCapture)
            capture.write(text)
            return terminal, capture

        def settle(*args, **kw):
            if on_settle:
                on_settle()
            if settle_error:
                raise settle_error
            return settled

        with ExitStack() as stack:
            stack.enter_context(patch.object(self.api.core, "_proxy_module", return_value=module))
            spawn = stack.enter_context(patch.object(self.h, "tui", side_effect=tui))
            stack.enter_context(patch.object(self.h, "settle", side_effect=settle))
            close = stack.enter_context(patch.object(self.h, "close_tui", side_effect=close_error))
            for name in (
                "paste",
                "send_terminal",
                "send_control",
            ):
                stack.enter_context(
                    patch.object(self.h, name, side_effect=AssertionError(name + " forbidden"))
                )
            stack.enter_context(
                patch.object(
                    self.api.core,
                    "_codex_ensure_default_daemon",
                    side_effect=AssertionError("diagnostic started a daemon"),
                )
            )
            yield spawn, close, module, requests
        for name in ("send", "sendcontrol", "sendline", "write"):
            getattr(terminal, name).assert_not_called()
        self.assertTrue(all(method == "thread/loaded/list" for method, _ in requests))
        self.assertEqual(self.native_calls(), [])

    def active(self):
        return self.records("codex", [{"type": "session_meta", "payload": {"id": SID}}])

    def snapshot(self, **kw):
        return self.request("snapshot", vendor="codex", allow_attach=True, timeout_seconds=5, **kw)

    def test_opt_in_snapshot_uses_exact_endpoint_and_only_owns_temporary_viewer(self):
        self.active()
        req = self.snapshot(rows=20, cols=60)
        with self.viewer() as (spawn, close, module, requests):
            result = self.invoke(req)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["dispatch"], "not_started")
        self.assertEqual(result["cleanup"], "ok")
        self.assertIn("ISOLATED SCREEN", result["data"]["text"])
        self.assertEqual(result["data"]["source"], "native-terminal-screen")
        self.assertEqual((result["data"]["rows"], result["data"]["cols"]), (20, 60))
        self.assertEqual(
            result["data"]["lifecycle"],
            {
                "temporary_viewer": True,
                "daemon_start_requested": False,
                "unarchive_requested": False,
                "prompt_sent": False,
                "preloaded": True,
                "same_session_reload_race_possible": True,
                "viewer": {"attempted": True, "outcome": "closed"},
            },
        )
        argv = spawn.call_args.args[1]
        self.assertNotIn("daemon_auto_start", argv)
        self.assertEqual(argv[argv.index("--remote") + 1], req["target"]["endpoint"])
        self.assertEqual(argv[-2:], ["resume", SID])
        self.assertEqual(spawn.call_args.kwargs["size"], (20, 60))
        self.assertTrue(
            all(
                call.args[2] == req["target"]["endpoint"]
                for call in module.CodexProxy.call_args_list
            )
        )
        self.assertGreaterEqual(len(requests), 2)
        close.assert_called_once()

    def test_default_snapshot_remains_strict_even_for_active_storage(self):
        self.active()
        with self.viewer() as (spawn, close, _, requests):
            result = self.invoke(self.request("snapshot", vendor="codex"))
        self.assertEqual(result["status"], "unavailable")
        spawn.assert_not_called()
        close.assert_not_called()
        self.assertEqual(requests, [])

    def test_snapshot_rejects_bad_opt_in_and_dimensions_before_native_calls(self):
        cases = (
            {"allow_attach": "true"},
            {"allow_attach": 1},
            {"rows": True},
            {"rows": 9},
            {"rows": 201},
            {"cols": False},
            {"cols": 19},
            {"cols": 501},
        )
        for changes in cases:
            with (
                self.subTest(changes=json.dumps(changes, sort_keys=True)),
                self.viewer() as (spawn, close, _, requests),
            ):
                req = self.snapshot()
                req.update(changes)
                result = self.invoke(req)
                self.assertEqual(result["status"], "invalid")
                spawn.assert_not_called()
                self.assertEqual(requests, [])

    def test_absent_archived_or_mismatched_storage_cannot_open_viewer(self):
        for state in ("absent", "archived", "mismatch"):
            with self.subTest(state=state), self.viewer() as (spawn, close, _, _):
                for path in (
                    (self.root / "codex").rglob("*.jsonl") if (self.root / "codex").exists() else []
                ):
                    path.unlink()
                if state != "absent":
                    self.records(
                        "codex",
                        [
                            {
                                "type": "session_meta",
                                "payload": {"id": OTHER if state == "mismatch" else SID},
                            }
                        ],
                        archived=state == "archived",
                    )
                result = self.invoke(self.snapshot())
                self.assertEqual(result["status"], "unavailable")
                spawn.assert_not_called()
                close.assert_not_called()

    def test_unloaded_or_changed_native_association_discards_frame(self):
        self.active()
        for pages, expected_spawns in (([{"data": []}], 0), ([{"data": [SID]}, {"data": []}], 1)):
            with (
                self.subTest(pages=json.dumps(pages, sort_keys=True)),
                self.viewer(pages=pages, text="PRIVATE UNQUALIFIED FRAME") as (spawn, close, _, _),
            ):
                result = self.invoke(self.snapshot())
            self.assertEqual(result["status"], "unavailable")
            self.assertNotIn("PRIVATE UNQUALIFIED FRAME", json.dumps(result))
            self.assertEqual(spawn.call_count, expected_spawns)
            self.assertEqual(close.call_count, expected_spawns)

    def test_changed_local_identity_discards_frame_and_closes_own_viewer(self):
        path = self.active()

        def change():
            replacement = path.with_suffix(".replacement")
            replacement.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": SID}}) + "\n"
            )
            replacement.replace(path)

        with self.viewer(on_settle=change, text="PRIVATE REPLACED FRAME") as (_, close, _, _):
            result = self.invoke(self.snapshot())
        self.assertEqual(result["status"], "unavailable")
        self.assertNotIn("PRIVATE REPLACED FRAME", json.dumps(result))
        self.assertNotIn("text", result["data"])
        self.assertEqual(
            result["data"]["lifecycle"]["viewer"], {"attempted": True, "outcome": "closed"}
        )
        close.assert_called_once()

    def test_busy_timeout_and_escaped_screen_remain_bounded_and_partial(self):
        self.active()
        for error in (None, TimeoutError("PRIVATE_TIMEOUT")):
            with (
                self.subTest(error=type(error).__name__),
                self.viewer(text=('\\"é' * 5000), settled=False, settle_error=error) as (
                    _,
                    close,
                    _,
                    _,
                ),
            ):
                result = self.invoke(self.snapshot(rows=200, cols=500, max_bytes=1024))
            self.assertEqual(result["status"], "ok")
            self.assertTrue(result["partial"])
            self.assertLessEqual(
                len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()), 1024
            )
            self.assertNotIn("PRIVATE_TIMEOUT", json.dumps(result))
            close.assert_called_once()

    def test_snapshot_contention_never_opens_viewer(self):
        self.active()
        req = self.snapshot()
        with self.viewer() as (spawn, close, _, requests), self.api.core._session_lock(req, self.h):
            result = self.invoke(req)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["dispatch"], "not_started")
        spawn.assert_not_called()
        close.assert_not_called()
        self.assertEqual(requests, [])

    def test_snapshot_failed_viewer_start_retains_attempt_without_frame(self):
        self.active()
        with (
            self.viewer() as (_, close, _, _),
            patch.object(self.h, "tui", side_effect=TimeoutError("PRIVATE_VIEWER_START")),
        ):
            result = self.invoke(self.snapshot())
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["cleanup"], "unknown")
        self.assertEqual(
            result["data"]["lifecycle"]["viewer"], {"attempted": True, "outcome": "possible"}
        )
        self.assertNotIn("text", result["data"])
        self.assertNotIn("PRIVATE_VIEWER_START", json.dumps(result))
        close.assert_not_called()

    def test_close_failure_is_separate_from_observed_screen(self):
        self.active()
        with self.viewer(close_error=RuntimeError("PRIVATE_CLEANUP")) as (_, close, _, _):
            result = self.invoke(self.snapshot())
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["cleanup"], "failed")
        self.assertNotIn("PRIVATE_CLEANUP", json.dumps(result))
        close.assert_called_once()


SHORT = SID[:8]


class RevivalPathTests(ApiCase):
    """The one shared Claude revival path: exact UUID and storage, fresh process binding."""

    stopped = {"sessionId": SID, "id": SHORT, "startedAt": 100, "pid": None, "kind": "background"}
    awakened = {**stopped, "pid": 456, "startedAt": 200, "status": "idle"}

    def deliver(self, **kw):
        return self.invoke(self.request("deliver", prompt="literal payload", **kw))

    def wake_to(self, rows, output="respawned"):
        replacement = self.root / "after-wake.json"
        replacement.write_text(json.dumps(rows))
        return patch.dict(
            os.environ,
            {
                "HARNESS_TEST_ROSTER_AFTER_RESPAWN": str(replacement),
                "HARNESS_TEST_WAKE_OUTPUT": output,
                "HARNESS_TEST_CWD_LOG": str(self.root / "wake-cwd.log"),
            },
        )

    def history(self, *entries):
        path = self.root / "claude" / "history.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "".join(
                json.dumps(
                    {
                        "display": "PRIVATE PROMPT",
                        "pastedContents": {},
                        "project": project,
                        "sessionId": sid,
                        "timestamp": stamp,
                    }
                )
                + "\n"
                for sid, project, stamp in entries
            )
        )

    def test_removed_identity_fields_are_invalid_before_any_native_call(self):
        self.records("claude", [])
        for fields in (
            {"expected_identity": {"native_id": SHORT, "start_identity": "100"}},
            {"require_existing_identity": True},
        ):
            with self.subTest(fields=",".join(sorted(fields))):
                result = self.deliver(**fields)
                self.assertEqual((result["status"], result["dispatch"]), ("invalid", "not_started"))
                result = self.invoke(self.request("rename", name="x", **fields))
                self.assertEqual(result["status"], "invalid")
        self.assertEqual(self.native_calls(), [])

    def test_stopped_job_respawns_once_and_reports_the_revival(self):
        self.records("claude", [])
        self.roster.write_text(json.dumps([self.stopped]))
        with (
            self.wake_to([self.awakened]),
            patch.object(self.h, "claude_attach", side_effect=TimeoutError("synthetic pending")),
            patch.object(self.h, "paste") as paste,
        ):
            result = self.deliver(timeout_seconds=3)
        self.assertEqual(result["dispatch"], "not_started")
        self.assertIs(result["data"]["revived"], True)
        self.assertEqual(result["data"]["lifecycle"]["wake"]["method"], "respawn")
        self.assertEqual(
            result["data"]["native_identity"], {"native_id": SHORT, "start_identity": 200}
        )
        self.assertEqual(self.native_calls().count(["respawn", SHORT]), 1)
        self.assertFalse(any("--bg" in argv for argv in self.native_calls()))
        paste.assert_not_called()

    def test_rosterless_session_resumes_in_its_latest_native_project(self):
        old, new = self.root / "project-a", self.root / "project-b"
        old.mkdir()
        new.mkdir()
        self.records("claude", [{"type": "user", "sessionId": SID, "cwd": str(old / "sub")}])
        self.history((SID, str(old), 1), (OTHER, str(self.root), 9), (SID, str(new), 5))
        with (
            self.wake_to([self.awakened]),
            patch.object(self.h, "claude_attach", side_effect=TimeoutError("synthetic pending")),
        ):
            result = self.deliver(timeout_seconds=3)
        self.assertIs(result["data"]["revived"], True)
        self.assertIn(["--bg", "--resume", SID], self.native_calls())
        self.assertEqual((self.root / "wake-cwd.log").read_text().split(), [os.path.realpath(new)])
        self.assertNotIn("PRIVATE PROMPT", json.dumps(result))

    def test_rosterless_context_missing_or_gone_refuses_before_any_wake(self):
        self.records("claude", [{"type": "user", "sessionId": SID, "cwd": str(self.root)}])
        (self.root / "a").mkdir()
        (self.root / "b").mkdir()
        for entries, reason in (
            ((), "session-context-unavailable"),
            (((OTHER, str(self.root), 1),), "session-context-unavailable"),
            (((SID, str(self.root / "gone"), 1),), "session-workspace-unavailable"),
            (
                ((SID, str(self.root / "a"), 7), (SID, str(self.root / "b"), 7)),
                "session-context-ambiguous",
            ),
        ):
            with self.subTest(reason=reason, entries=len(entries)):
                self.history(*entries)
                self.calls.unlink(missing_ok=True)
                with patch.object(self.h, "claude_attach") as attach:
                    result = self.deliver()
                self.assertEqual((result["dispatch"], result["reason"]), ("not_started", reason))
                # Setup is attempted on every delivery but is not a native effect: this
                # refusal stays a positively safe not_started candidate.
                self.assertEqual(result["data"]["lifecycle"]["setup"]["attempted"], True)
                self.assertEqual(result["status"], "unavailable")
                attach.assert_not_called()
                self.assertTrue(all(argv[0] == "agents" for argv in self.native_calls()))

    def worktree_state(self, *paths):
        """Claude --worktree transcript markers, as Claude repeats them."""
        return [
            {
                "type": "worktree-state",
                "sessionId": SID,
                "worktreeSession": {"worktreePath": str(p), "originalCwd": str(self.root)},
            }
            for p in paths
        ]

    def test_rosterless_worktree_session_resumes_where_both_records_agree(self):
        tree = self.root / "repo" / ".claude" / "worktrees" / "w"
        tree.mkdir(parents=True)
        self.records(
            "claude",
            [
                {"type": "user", "sessionId": SID, "cwd": str(tree)},
                *self.worktree_state(tree, tree),
                {"type": "user", "sessionId": SID, "content": 'quoted "worktree-state" text'},
            ],
        )
        self.history((SID, str(tree), 1))
        with (
            self.wake_to([self.awakened]),
            patch.object(self.h, "claude_attach", side_effect=TimeoutError("synthetic pending")),
        ):
            result = self.deliver(timeout_seconds=3)
        self.assertIs(result["data"]["revived"], True, result["reason"])
        self.assertEqual((self.root / "wake-cwd.log").read_text().split(), [os.path.realpath(tree)])

    def test_rosterless_worktree_context_unresolved_refuses_before_any_wake(self):
        tree = self.root / "repo" / ".claude" / "worktrees" / "w"
        other = self.root / "repo" / ".claude" / "worktrees" / "v"
        tree.mkdir(parents=True)
        other.mkdir(parents=True)
        marker = {"type": "worktree-state", "sessionId": SID}
        cases = {
            "launch-root history": (self.worktree_state(tree), self.root / "repo", None),
            "missing session": ([*self.worktree_state(tree), marker], tree, None),
            "null session": (
                [*self.worktree_state(tree), {**marker, "worktreeSession": None}],
                tree,
                None,
            ),
            "string session": ([{**marker, "worktreeSession": "w"}], tree, None),
            "two worktrees": (self.worktree_state(tree, other), tree, None),
            "relative path": (self.worktree_state(os.path.relpath(tree)), tree, None),
            "empty path": (self.worktree_state(""), os.getcwd(), None),
            "nul path": (self.worktree_state(str(tree) + "\0"), tree, None),
            "unparseable marker": (self.worktree_state(tree), tree, '{"type":"worktree-state",'),
        }
        for label, (markers, project, raw) in cases.items():
            with self.subTest(label):
                path = self.records(
                    "claude", [{"type": "user", "sessionId": SID, "cwd": str(tree)}, *markers]
                )
                if raw:
                    with path.open("a") as stream:
                        stream.write(raw + "\n")
                self.history((SID, str(project), 1))
                self.calls.unlink(missing_ok=True)
                result = self.deliver()
                self.assertEqual(
                    (result["status"], result["dispatch"], result["reason"]),
                    ("unavailable", "not_started", "session-context-ambiguous"),
                )
                self.assertFalse(result["data"]["lifecycle"]["wake"]["attempted"])
                self.assertTrue(all(argv[0] == "agents" for argv in self.native_calls()))

    def test_revival_refusals_happen_before_any_input(self):
        live_interactive = {**self.awakened, "kind": "interactive"}
        cases = [
            ([live_interactive], None, "interactive-claude-input-unsupported"),
            ([self.stopped, self.stopped], None, "ambiguous-native-identity"),
            ([{**self.stopped, "id": "0badc0de"}], None, "native-identity-mismatch"),
            ([self.stopped], "Claude started a copy as 0badc0de", "native-copy-refused"),
        ]
        self.records("claude", [])
        for rows, output, reason in cases:
            with self.subTest(reason=reason):
                self.roster.write_text(json.dumps(rows))
                self.calls.unlink(missing_ok=True)
                with (
                    self.wake_to([self.awakened], output or "respawned"),
                    patch.object(self.h, "claude_attach") as attach,
                    patch.object(self.h, "paste") as paste,
                ):
                    result = self.deliver(timeout_seconds=3)
                self.assertEqual((result["dispatch"], result["reason"]), ("not_started", reason))
                attach.assert_not_called()
                paste.assert_not_called()
                self.assertFalse(
                    any(argv[:1] == ["stop"] or argv[:1] == ["rm"] for argv in self.native_calls())
                )

    def test_codex_active_controls_resume_through_the_shared_helper(self):
        class Stop(Exception):
            pass

        for operation in ("context_usage", "settings_read", "settings_update", "compact"):
            with (
                self.subTest(operation=operation),
                patch.object(self.api.providers, "_codex_bind_existing", side_effect=Stop) as bind,
                patch.object(self.api.core, "_proxy_module", return_value=fake_proxy_module()),
            ):
                fields = {"model": "m"} if operation == "settings_update" else {}
                self.invoke(self.request(operation, "codex", **fields))
            self.assertEqual(bind.call_count, 1, operation)

    def test_cli_steer_and_rename_revive_through_the_shared_core_and_never_replay(self):
        """The real CLI wrappers and API helpers: one respawn, one input, no replay."""
        for action, value, typed in (
            ("steer", "literal payload", "literal payload"),
            ("rename", "synthetic worker", "/rename synthetic worker"),
        ):
            with self.subTest(action=action):
                self.records("claude", [])
                self.roster.write_text(json.dumps([self.stopped]))
                self.calls.unlink(missing_ok=True)
                pasted = []

                def paste(p, text, **kwargs):
                    if "before_write" in kwargs:
                        kwargs["before_write"]()
                    pasted.append(text)

                with (
                    self.wake_to([{**self.awakened, "status": "idle"}]),
                    patch.object(self.h, "_local_api_module", return_value=self.api),
                    patch.object(self.api.providers, "CLAUDE_SUBMIT_SETTLE", 0),
                    patch.object(self.api.providers, "CLAUDE_SUBMIT_RETRIES", 0),
                    patch.object(
                        self.h, "claude_attach", return_value=(object(), self.h.Capture())
                    ),
                    patch.object(self.h, "paste", side_effect=paste),
                    patch.object(self.h, "pump", return_value=True),
                    patch.object(self.h, "send_terminal"),
                    patch.object(self.h, "send_control"),
                    patch.object(self.h, "detach_claude", return_value=False) as detach,
                    patch.object(self.h, "close_tui"),
                ):
                    with self.assertRaisesRegex(
                        self.h.HarnessError, r"detach-unverified:.*do not replay"
                    ):
                        getattr(self.h, "claude_" + action)(SID, value)
                detach.assert_called_once()
                self.assertEqual(pasted, [typed])
                self.assertEqual(self.native_calls().count(["respawn", SHORT]), 1)

    def test_revived_delivery_repeats_only_enter_until_native_submission(self):
        """A respawned composer can keep the completed paste and ignore the first Enter."""
        for status, effective, expected, enters_expected in (
            ("idle", 2, ("ok", "confirmed", "submitted"), 2),
            ("idle", None, ("uncertain", "possible", "enter_sent"), None),
            ("busy", None, ("uncertain", "possible", "enter_sent"), 1),
        ):
            with self.subTest(status=status, effective_enter=str(effective)):
                path = self.records("claude", [])
                self.roster.write_text(json.dumps([self.stopped]))
                pasted, enters = [], []

                def paste(p, text, **kwargs):
                    kwargs["before_write"]()
                    kwargs["stage_state"].update(
                        started=True, body_complete=True, closing_marker="complete", enter_sent=True
                    )
                    pasted.append(text)
                    enters.append("\r")

                def send_terminal(p, data):
                    enters.append(data)
                    if data == "\r" and len(enters) == effective:
                        with path.open("a") as stream:
                            record = {
                                "type": "user",
                                "sessionId": SID,
                                "uuid": "u2",
                                "message": {"content": "literal payload"},
                            }
                            stream.write(json.dumps(record) + "\n")

                real_poll = self.api.providers._poll_codex_receipt

                def fast_poll(req, h, b, *args, **kwargs):
                    return real_poll(req, h, self.api.Budget(min(0.05, b.left())), *args, **kwargs)

                with (
                    self.wake_to([{**self.awakened, "status": status}]),
                    patch.object(
                        self.api.providers,
                        "_require_delivery_reserve",
                        return_value={
                            "paste_seconds": 0.01,
                            "closing_seconds": 0.01,
                            "receipt_seconds": 0.04,
                            "cleanup_seconds": 0.01,
                        },
                    ),
                    patch.object(self.api.providers, "CLAUDE_SUBMIT_SETTLE", 0.02),
                    patch.object(self.api.providers, "CLAUDE_SUBMIT_RETRIES", 2),
                    patch.object(self.api.providers, "_poll_codex_receipt", side_effect=fast_poll),
                    patch.object(
                        self.h, "claude_attach", return_value=(object(), self.h.Capture())
                    ),
                    patch.object(self.h, "paste", side_effect=paste),
                    patch.object(self.h, "pump", return_value=True),
                    patch.object(self.h, "send_terminal", side_effect=send_terminal),
                    patch.object(self.h, "send_control"),
                    patch.object(self.h, "detach_claude", return_value=True),
                    patch.object(self.h, "close_tui"),
                    patch.object(self.api.providers, "_claude_post_identity"),
                ):
                    result = self.invoke(
                        self.request("deliver", prompt="literal payload", timeout_seconds=10)
                    )
                lifecycle = result["data"]["lifecycle"]
                self.assertEqual(
                    (result["status"], result["dispatch"], lifecycle["staged_draft"]), expected
                )
                self.assertEqual(pasted, ["literal payload"])
                self.assertTrue(all(key == "\r" for key in enters))
                self.assertEqual(len(enters), enters_expected or 3)
                self.assertEqual(lifecycle["paste"]["submit_attempts"], len(enters))

    def test_compressed_claude_worktree_marker_refuses_ambiguous_rosterless_resume(self):
        import zlib

        launch = self.root / "launch"
        worktree = self.root / "wt"
        launch.mkdir()
        worktree.mkdir()
        project_dir = self.root / "claude" / "projects" / "work"
        project_dir.mkdir(parents=True, exist_ok=True)
        zst_path = project_dir / f"{SID}.jsonl.zst"
        marker = (
            json.dumps(
                {
                    "type": "worktree-state",
                    "worktreeSession": {"worktreePath": str(worktree)},
                }
            ).encode()
            + b"\n"
        )
        compressed = zlib.compress(marker)
        self.assertNotIn(b'"worktree-state"', compressed)
        zst_path.write_bytes(compressed)
        decoder = self.bin / "zstd"
        decoder.write_text(
            "#!"
            + sys.executable
            + "\nimport sys, zlib\nassert sys.argv[1] == '-dc'\n"
            + "sys.stdout.buffer.write(zlib.decompress(sys.stdin.buffer.read()))\n"
        )
        decoder.chmod(0o755)
        history = self.root / "claude" / "history.jsonl"
        history.write_text(
            json.dumps({"sessionId": SID, "project": str(launch), "timestamp": 100}) + "\n"
        )
        self.roster.write_text("[]")
        result = self.invoke(self.request("deliver", prompt="literal payload"))
        self.assertEqual(
            (result["status"], result["dispatch"], result["reason"]),
            ("unavailable", "not_started", "session-context-ambiguous"),
        )
        self.assertEqual(self.native_calls(), [["agents", "--json", "--all"]])

    def test_claude_rename_binds_cli_deadline_and_refuses_pending_dialog_before_attach(self):
        self.records("claude", [])
        waiting = {
            **self.awakened,
            "name": "old",
            "status": "waiting",
        }
        self.roster.write_text(json.dumps([waiting]))
        with patch.object(self.h, "claude_attach") as attach:
            result = self.invoke(
                self.request("rename", name="new", allow_interactive=True, timeout_seconds=10)
            )
        self.assertEqual(
            (result["status"], result["dispatch"], result["reason"]),
            ("unavailable", "not_started", "native-dialog-pending"),
        )
        attach.assert_not_called()

        observed_deadlines = []

        def check_deadline(req, h_mod, budget, res):
            observed_deadlines.append(h_mod._operation.deadline)
            res.update(status="ok", reason="native-name-observed")

        self.h._operation.deadline = None
        with (
            patch.object(self.h, "_local_api_module", return_value=self.api),
            patch.object(self.api.providers, "_rename_claude", side_effect=check_deadline),
        ):
            self.h.claude_rename(SID, "new")
        self.assertEqual(len(observed_deadlines), 1)
        self.assertIsNotNone(observed_deadlines[0])
        self.assertIsNone(self.h._operation.deadline)

    def test_delivery_into_a_pending_dialog_is_refused_before_any_key(self):
        """A plan-approval dialog takes Enter as consent: no viewer, no key, still pending."""
        plan = {"type": "tool_use", "id": "toolu_plan", "name": "ExitPlanMode", "input": {}}
        path = self.records(
            "claude",
            [{"type": "assistant", "sessionId": SID, "uuid": "a1", "message": {"content": [plan]}}],
        )
        before = path.read_bytes()
        for status, reason in (
            ("waiting", "native-dialog-pending"),
            ("asking", "native-status-unknown"),
        ):
            with self.subTest(status=status):
                self.roster.write_text(json.dumps([{**self.awakened, "status": status}]))
                with (
                    patch.object(self.h, "claude_attach") as attach,
                    patch.object(self.h, "paste") as paste,
                    patch.object(self.h, "send_terminal") as send_terminal,
                    patch.object(self.h, "send_control") as send_control,
                    patch.object(self.h, "detach_claude") as detach,
                ):
                    result = self.deliver(timeout_seconds=10)
                self.assertEqual(
                    (result["status"], result["dispatch"], result["reason"]),
                    ("unavailable", "not_started", reason),
                )
                for keys in (attach, paste, send_terminal, send_control, detach):
                    keys.assert_not_called()
                self.assertEqual(path.read_bytes(), before)

    def test_dialog_raised_after_attach_is_refused_before_input(self):
        """The last roster read before input rechecks; the viewer closes without Ctrl+Z."""
        self.records("claude", [])
        self.roster.write_text(json.dumps([self.awakened]))

        def attach(job):
            self.roster.write_text(json.dumps([{**self.awakened, "status": "waiting"}]))
            return object(), self.h.Capture()

        with (
            patch.object(self.h, "claude_attach", side_effect=attach),
            patch.object(self.h, "paste") as paste,
            patch.object(self.h, "send_terminal") as send_terminal,
            patch.object(self.h, "send_control") as send_control,
            patch.object(self.h, "detach_claude") as detach,
            patch.object(self.h, "close_tui") as close,
        ):
            result = self.deliver(timeout_seconds=10)
        self.assertEqual(
            (result["status"], result["dispatch"], result["reason"]),
            ("unavailable", "not_started", "native-dialog-pending"),
        )
        for keys in (paste, send_terminal, send_control, detach):
            keys.assert_not_called()
        close.assert_called_once()

    def test_compact_after_revival_reaches_input_once_idle(self):
        self.records("claude", [])
        self.roster.write_text(json.dumps([self.stopped]))
        sent = []
        with (
            self.wake_to([{**self.awakened, "status": "idle", "state": "working"}]),
            patch.object(self.h, "claude_attach", return_value=(object(), None)),
            patch.object(self.h, "wait_terminal_input"),
            patch.object(self.h, "send_terminal", side_effect=lambda p, t: sent.append(t)),
            patch.object(self.h, "close_tui"),
        ):
            result = self.invoke(
                self.request("compact", "claude", allow_interactive=True, timeout_seconds=2)
            )
        self.assertIs(result["data"]["revived"], True)
        self.assertEqual(self.native_calls().count(["respawn", SHORT]), 1)
        self.assertEqual(sent, ["/compact", "\r"])

    def test_codex_compact_status_is_passive_and_never_resumes(self):
        with (
            patch.object(
                self.api.providers,
                "_codex_bind_existing",
                side_effect=AssertionError("resume forbidden"),
            ) as bind,
            patch.object(self.api.storage, "_codex_is_loaded", return_value=False),
            patch.object(self.api.core, "_proxy_module", return_value=fake_proxy_module()),
        ):
            result = self.invoke(
                self.request("compact_status", "codex", compaction={"turn_id": "t", "item_id": "i"})
            )
        self.assertEqual(bind.call_count, 0)
        self.assertEqual(result["reason"], "native-session-not-loaded")

    def test_lifecycle_side_effects_survive_response_truncation(self):
        """Side-effect rows survive truncation; mechanical setup is never one."""
        cases = [
            # A refusal after a performed wake.
            (
                {
                    "wake": {"attempted": True, "outcome": "possible", "method": "respawn"},
                    "attach": {"attempted": False, "outcome": "not_requested"},
                },
                {
                    "wake": {"attempted": True, "outcome": "possible"},
                    "attach": {"attempted": False, "outcome": "not_requested"},
                },
                "unavailable",
            ),
            # A clean pre-wake refusal: setup is attempted on every delivery.
            (
                {
                    "setup": {"attempted": True, "outcome": "possible"},
                    "wake": {"attempted": False, "outcome": "not_requested"},
                },
                {"wake": {"attempted": False, "outcome": "not_requested"}},
                "unavailable",
            ),
            # Attach attempted without an explicit wake may itself have revived the session.
            (
                {
                    "setup": {"attempted": True, "outcome": "confirmed"},
                    "wake": {"attempted": False, "outcome": "not_requested"},
                    "attach": {
                        "attempted": True,
                        "outcome": "possible",
                        "same_session_revival_possible": True,
                    },
                },
                {
                    "wake": {"attempted": False, "outcome": "not_requested"},
                    "attach": {"attempted": True, "outcome": "possible"},
                },
                "unavailable",
            ),
        ]
        for lifecycle, kept, status in cases:
            with self.subTest(rows=",".join(sorted(lifecycle))):
                result = self.api.response(self.request("deliver", prompt="x"))
                result.update(status="unavailable", reason="native-wake-failed")
                result["data"] = {
                    "revived": False,
                    "lifecycle": lifecycle,
                    "mechanical": {"errors": [{"stage": "setup", "reason": "x" * 20000}]},
                }
                self.api._bound(result, 8191)
                self.assertTrue(result["truncated"])
                self.assertEqual((result["dispatch"], result["status"]), ("not_started", status))
                self.assertEqual(result["data"]["lifecycle"], kept)
                self.assertIs(result["data"]["revived"], False)

    def test_duplicated_storage_refuses_even_for_a_live_row(self):
        self.records("claude", [])
        other = self.root / "claude" / "projects" / "duplicate" / (SID + ".jsonl")
        other.parent.mkdir(parents=True)
        other.write_text(json.dumps({"type": "user", "sessionId": SID}) + "\n")
        self.roster.write_text(json.dumps([self.awakened]))
        with patch.object(self.h, "claude_attach") as attach:
            result = self.deliver()
        self.assertEqual(result["dispatch"], "not_started")
        self.assertEqual(result["reason"], "ambiguous-session-storage")
        attach.assert_not_called()

    def test_postwake_process_change_cannot_reach_input(self):
        self.records("claude", [])
        changed = {**self.awakened, "pid": 789, "startedAt": 300}
        self.roster.write_text(json.dumps([self.stopped]))

        def attach(job, **kwargs):
            self.roster.write_text(json.dumps([changed]))
            return object(), self.h.Capture()

        with (
            self.wake_to([self.awakened]),
            patch.object(self.h, "claude_attach", side_effect=attach),
            patch.object(self.h, "close_tui"),
            patch.object(self.h, "paste") as paste,
        ):
            result = self.deliver(timeout_seconds=3)
        self.assertEqual(
            (result["dispatch"], result["reason"]), ("not_started", "native-identity-changed")
        )
        # A verified earlier wake does not verify the later attach, which may itself
        # have revived the session: the refusal is uncertain, never a safe retry.
        self.assertEqual(result["status"], "uncertain")
        self.assertIs(result["data"]["revived"], True)
        self.assertEqual(
            result["data"]["native_identity"], {"native_id": SHORT, "start_identity": 200}
        )
        self.assertEqual(
            result["data"]["observed_native_identity"], {"native_id": SHORT, "start_identity": 300}
        )
        paste.assert_not_called()

    def test_live_background_row_is_used_without_wake(self):
        self.records("claude", [])
        self.roster.write_text(json.dumps([self.awakened]))
        with patch.object(
            self.h, "claude_attach", side_effect=TimeoutError("synthetic readiness")
        ) as attach:
            result = self.deliver()
        self.assertIs(result["data"]["revived"], False)
        self.assertEqual(result["data"]["lifecycle"]["wake"]["attempted"], False)
        attach.assert_called_once()
        self.assertTrue(all(argv[0] == "agents" for argv in self.native_calls()))


class LookupAndRevivalTests(ApiCase):
    @contextmanager
    def unloaded_proxy(self):
        outer = self

        def on_request(method, params):
            outer.assertEqual(method, "thread/loaded/list")
            return {"data": []}

        def on_resume(sid):
            raise outer.api.Unavailable("synthetic-readiness")

        module = fake_proxy_module(on_request=on_request, on_resume=on_resume)
        with patch.object(self.api.core, "_proxy_module", return_value=module) as factory:
            yield factory

    def test_incomplete_other_storage_scan_cannot_be_treated_as_unique_target(self):
        self.records("codex", [{"type": "session_meta", "payload": {"id": SID}}])
        archived = self.root / "codex" / "archived_sessions"
        archived.mkdir()
        scandir = os.scandir

        def scan(path):
            if Path(path) == archived:
                raise PermissionError("synthetic incomplete archive lookup")
            return scandir(path)

        with (
            self.unloaded_proxy(),
            patch.object(self.api.core.os, "scandir", side_effect=scan),
            patch.object(self.h, "tui") as tui,
            patch.object(self.h, "paste") as paste,
        ):
            result = self.invoke(self.request("deliver", vendor="codex", prompt="literal payload"))
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["dispatch"], "not_started")
        self.assertEqual(result["reason"], "storage-lookup-incomplete")
        tui.assert_not_called()
        paste.assert_not_called()
        self.assertEqual(self.native_calls(), [])

    def test_ambiguous_active_and_archived_storage_refuses_before_native_input(self):
        meta = [{"type": "session_meta", "payload": {"id": SID}}]
        self.records("codex", meta)
        self.records("codex", meta, archived=True)
        with self.unloaded_proxy(), patch.object(self.h, "tui") as tui:
            result = self.invoke(self.request("deliver", vendor="codex", prompt="literal payload"))
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["dispatch"], "not_started")
        self.assertEqual(result["reason"], "ambiguous-session-storage")
        tui.assert_not_called()
        self.assertEqual(self.native_calls(), [])

    def test_unarchive_requires_matching_daemon_and_verified_active_state(self):
        for mode in ("wrong-endpoint", "unchanged", "move"):
            with self.subTest(mode=mode):
                for path in (
                    (self.root / "codex").rglob("*.jsonl") if (self.root / "codex").exists() else []
                ):
                    path.unlink()
                self.calls.unlink(missing_ok=True)
                path = self.records(
                    "codex", [{"type": "session_meta", "payload": {"id": SID}}], archived=True
                )
                req = self.request("deliver", vendor="codex", prompt="literal payload")
                endpoint = req["target"]["endpoint"][7:]
                version = {
                    "status": "running",
                    "socketPath": endpoint if mode != "wrong-endpoint" else endpoint + ".other",
                }
                commands = []

                def native(h, vendor, argv, budget, cwd=None):
                    commands.append(argv)
                    if argv == ["app-server", "daemon", "version"]:
                        return json.dumps(version).encode()
                    self.assertEqual(argv, ["unarchive", SID])
                    if mode == "move":
                        active = self.root / "codex" / "sessions" / path.name
                        active.parent.mkdir(exist_ok=True)
                        path.rename(active)
                    return b"{}"

                with (
                    patch.object(self.api.core, "_run", side_effect=native),
                    self.unloaded_proxy() as proxy_module,
                    patch.object(self.h, "tui") as tui,
                    patch.object(self.h, "paste") as paste,
                ):
                    result = self.invoke(req)
                self.assertEqual(result["dispatch"], "not_started")
                # An attempted but unverified unarchive is a native effect: uncertain.
                self.assertEqual(
                    result["status"], "unavailable" if mode == "wrong-endpoint" else "uncertain"
                )
                paste.assert_not_called()
                if mode == "wrong-endpoint":
                    self.assertNotIn(["unarchive", SID], commands)
                    tui.assert_not_called()
                elif mode == "unchanged":
                    self.assertIn(["unarchive", SID], commands)
                    self.assertEqual(result["reason"], "unarchive-state-unverified")
                    tui.assert_not_called()
                else:
                    self.assertEqual(
                        result["data"]["lifecycle"]["unarchive"]["outcome"], "confirmed"
                    )
                    proxy_module.assert_called_once()
                    tui.assert_not_called()
                self.assertEqual(self.native_calls(), [])


class ClaudeWrappedReceiptTests(ApiCase):
    USER_ID = "72a5eb55-cbc1-4cca-a48c-ed70d7d3440c"

    @staticmethod
    def wrapped(prompt, opening="2dd6", closing=None):
        closing = opening if closing is None else closing
        return (
            '\n\n<pasted_content id="'
            + opening
            + '">\n'
            + prompt
            + '\n</pasted_content id="'
            + closing
            + '">\n'
        )

    @staticmethod
    def compact(prompt, opening="2dd6", closing=None):
        closing = opening if closing is None else closing
        return (
            '<pasted_content id="'
            + opening
            + '">\n'
            + prompt
            + '\n</pasted_content id="'
            + closing
            + '">'
        )

    def user(self, text, **changes):
        return {
            "type": "user",
            "sessionId": SID,
            "uuid": self.USER_ID,
            "message": {"content": text},
            **changes,
        }

    def test_capabilities_name_exact_transforms_and_hash_definitions(self):
        result = self.invoke({"protocol": "harness.v1", "operation": "capabilities"})
        self.assertEqual(
            result["data"]["receipt_payload_transforms"],
            {
                "claude": ["claude-pasted-content-v1", "claude-pasted-content-v2"],
                "codex": [],
                "agy": ["agy-user-request-v1"],
                "grok": ["grok-user-request-v1"],
            },
        )
        self.assertEqual(
            result["data"]["receipt_hashes"],
            {
                "submitted_content_sha256": "sha256-exact-prompt-utf8",
                "native_text_sha256": "sha256-exact-native-text-utf8",
                "fingerprint": "sha256-sorted-json-native-item-projection",
            },
        )

    def test_generic_821_byte_payload_preserves_native_876_byte_identity_and_trace(self):
        # Generic text reproduces the measured container sizes without consumer schema.
        prompt = "literal café\n" + "x" * (821 - len("literal café\n".encode("utf-8")))
        native = self.compact(prompt)
        self.assertEqual(len(prompt.encode("utf-8")), 821)
        self.assertEqual(len(native.encode("utf-8")), 876)
        self.records("claude", [self.user(native)])
        result = self.invoke(self.request("reconcile", prompt=prompt))
        self.assertEqual(result["dispatch"], "confirmed")
        evidence = result["evidence"][0]
        self.assertEqual(evidence["payload_transform"], "claude-pasted-content-v2")
        self.assertEqual(evidence["native_item_id"], self.USER_ID)
        self.assertEqual(
            evidence["submitted_content_sha256"], hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        )
        self.assertEqual(
            evidence["native_text_sha256"], hashlib.sha256(native.encode("utf-8")).hexdigest()
        )
        projection = {
            "kind": "user",
            "role": "user",
            "text": native,
            "timestamp": None,
            "native_item_id": self.USER_ID,
        }
        self.assertEqual(
            evidence["fingerprint"],
            hashlib.sha256(json.dumps(projection, sort_keys=True).encode()).hexdigest(),
        )
        trace = self.invoke(self.request("trace"))
        self.assertEqual(trace["data"]["records"][0], projection)
        self.assertEqual(self.native_calls(), [])

    def test_tight_response_budget_preserves_complete_compact_receipt_or_uncertainty(self):
        prompt = "literal café\nsecond line"
        native = self.compact(prompt)
        rows = [
            self.user(native, uuid="72a5eb55-cbc1-4cca-a48c-" + format(index, "012x"))
            for index in range(30)
        ]
        self.records("claude", rows)
        reference = self.invoke(self.request("reconcile", prompt=prompt))
        expected = reference["evidence"][-1]
        critical = (
            "kind",
            "session_id",
            "native_item_id",
            "fingerprint",
            "submitted_content_sha256",
            "native_text_sha256",
            "payload_transform",
            "source",
        )
        for cap in (1024, 1536):
            with self.subTest(cap=cap):
                result = self.invoke(self.request("reconcile", prompt=prompt, max_bytes=cap))
                encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode(
                    "utf-8"
                )
                self.assertLessEqual(len(encoded) + 1, cap)
                self.assertTrue(result["truncated"])
                if result["evidence"]:
                    self.assertEqual(result["dispatch"], "confirmed")
                    self.assertEqual(len(result["evidence"]), 1)
                    compact = result["evidence"][0]
                    self.assertEqual(
                        {key: compact[key] for key in critical},
                        {key: expected[key] for key in critical},
                    )
                    self.assertEqual(compact["payload_transform"], "claude-pasted-content-v2")
                else:
                    self.assertEqual(result["dispatch"], "possible")
                    self.assertEqual(result["status"], "uncertain")
                    self.assertEqual(result["reason"], "response-limit")
                if cap == 1536:
                    self.assertTrue(
                        result["evidence"], "the qualified compact receipt should fit this budget"
                    )
        # Force the existing final fallback independently of timestamp lengths.
        fallback = json.loads(json.dumps(reference))
        fallback["correlation"] = "x" * 5000
        self.api._bound(fallback, 1023)
        self.assertEqual(fallback["evidence"], [])
        self.assertEqual(fallback["dispatch"], "possible")
        self.assertEqual(fallback["status"], "uncertain")
        self.assertEqual(fallback["reason"], "response-limit")
        self.assertTrue(fallback["truncated"])
        encoded = json.dumps(fallback, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.assertLessEqual(len(encoded) + 1, 1024)
        self.assertEqual(self.native_calls(), [])

    def test_plain_exact_has_priority_even_for_wrapper_looking_text(self):
        for prompt in (
            self.compact("literal"),
            self.wrapped("literal"),
            'literal <pasted_content id="ffff">',
            "literal </pasted_content",
        ):
            with self.subTest(prompt=prompt):
                self.records("claude", [self.user(prompt, uuid=None)])
                result = self.invoke(self.request("reconcile", prompt=prompt))
                self.assertEqual(result["dispatch"], "confirmed")
                evidence = result["evidence"][0]
                self.assertNotIn("payload_transform", evidence)
                digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
                self.assertEqual(evidence["native_text_sha256"], digest)
                self.assertEqual(evidence["submitted_content_sha256"], digest)

    def test_additive_hashes_are_exact_utf8_for_plain_receipts_of_both_vendors(self):
        prompt = "literal café\nsecond line"
        digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        for vendor in ("claude", "codex"):
            with self.subTest(vendor=vendor):
                row = (
                    self.user(prompt)
                    if vendor == "claude"
                    else {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "id": self.USER_ID,
                            "content": [{"type": "input_text", "text": prompt}],
                        },
                    }
                )
                rows = (
                    [{"type": "session_meta", "payload": {"id": SID}}] if vendor == "codex" else []
                ) + [row]
                self.records(vendor, rows)
                result = self.invoke(self.request("reconcile", vendor=vendor, prompt=prompt))
                self.assertEqual(result["dispatch"], "confirmed")
                evidence = result["evidence"][0]
                self.assertEqual(evidence["submitted_content_sha256"], digest)
                self.assertEqual(evidence["native_text_sha256"], digest)
                self.assertNotIn("payload_transform", evidence)
        self.assertEqual(self.native_calls(), [])

    def test_compact_only_actual_user_with_canonical_uuid_confirms(self):
        prompt = "literal payload"
        for identity in (
            None,
            "",
            "native-user",
            self.USER_ID.upper(),
            self.USER_ID.replace("-", ""),
            12,
        ):
            with self.subTest(identity=json.dumps(identity, sort_keys=True)):
                self.records("claude", [self.user(self.compact(prompt), uuid=identity)])
                result = self.invoke(self.request("reconcile", prompt=prompt))
                self.assertEqual(result["dispatch"], "possible")
                self.assertFalse(result["evidence"])
        missing_identity = self.user(self.compact(prompt))
        del missing_identity["uuid"]
        self.records("claude", [missing_identity])
        self.assertFalse(self.invoke(self.request("reconcile", prompt=prompt))["evidence"])
        self.records("claude", [self.user(self.compact(prompt), sessionId=OTHER)])
        self.assertFalse(self.invoke(self.request("reconcile", prompt=prompt))["evidence"])

    def test_compact_queue_transitions_never_invent_second_input(self):
        prompt = "literal payload"
        native = self.compact(prompt)
        enqueue = {
            "type": "queue-operation",
            "operation": "enqueue",
            "sessionId": SID,
            "uuid": None,
            "content": native,
        }
        for transition, expected in (
            (None, "queued"),
            ("dequeue", "queued"),
            ("remove", "possible"),
        ):
            with self.subTest(transition=json.dumps(transition, sort_keys=True)):
                rows = [enqueue]
                if transition:
                    rows.append({**enqueue, "operation": transition})
                self.records("claude", rows)
                result = self.invoke(self.request("reconcile", prompt=prompt))
                self.assertEqual(result["dispatch"], expected)
                if result["evidence"]:
                    self.assertEqual(len(result["evidence"]), 1)
                    self.assertEqual(result["evidence"][0]["kind"], "queued")
                    self.assertIsNone(result["evidence"][0]["native_item_id"])
                    if transition == "dequeue":
                        self.assertEqual(
                            result["evidence"][0]["queue_state"], "consumption-unverified"
                        )
        self.records("claude", [enqueue, self.user(native)])
        result = self.invoke(self.request("reconcile", prompt=prompt))
        self.assertEqual(result["dispatch"], "confirmed")
        self.assertEqual([e["kind"] for e in result["evidence"]], ["queued", "user-input"])
        self.assertEqual(self.native_calls(), [])

    def test_compact_nonexact_grammar_and_content_refuses_mapping(self):
        prompt = "literal café\nsecond line"
        native = self.compact(prompt)
        cases = [
            "EXTRA" + native,
            native + "EXTRA",
            "\n" + native,
            native + "\n",
            "\n\n" + native,
            "\n" + native + "\n",
            native + "\n\n",
            self.compact(prompt, closing="abcd"),
            self.compact(prompt, opening="ABCD"),
            self.compact(prompt, opening="abc"),
            self.compact(prompt, opening="abcde"),
            native.replace('id="2dd6">', 'id="2dd6" extra="x">', 1),
            native + self.compact(prompt, opening="abcd"),
            self.compact(" " + prompt),
            self.compact(prompt + " "),
            self.compact(prompt.replace("é", "e\u0301")),
            self.compact(prompt.replace("second line", "second  line")),
        ]
        for text in cases:
            with self.subTest(text=text):
                self.records("claude", [self.user(text)])
                result = self.invoke(self.request("reconcile", prompt=prompt))
                self.assertEqual(result["dispatch"], "possible")
                self.assertFalse(result["evidence"])

    def test_mapped_inner_delimiter_is_ambiguous_for_both_forms(self):
        for prompt in (
            "literal <pasted_content",
            "literal </pasted_content",
            self.compact("nested"),
        ):
            for wrap in (self.wrapped, self.compact):
                with self.subTest(prompt=prompt, form=wrap.__name__):
                    self.records("claude", [self.user(wrap(prompt))])
                    result = self.invoke(self.request("reconcile", prompt=prompt))
                    self.assertEqual(result["dispatch"], "possible")
                    self.assertFalse(result["evidence"])

    def test_exact_native_whole_wrapper_confirms_original_prompt_without_rewriting_trace(self):
        prompt = "literal header\nsecond line"
        native = self.wrapped(prompt)
        self.records(
            "claude",
            [
                {
                    "type": "user",
                    "sessionId": SID,
                    "uuid": "native-wrapped-input",
                    "message": {"content": native},
                }
            ],
        )
        result = self.invoke(self.request("reconcile", prompt=prompt))
        self.assertEqual(result["dispatch"], "confirmed")
        self.assertTrue(result["evidence"])
        self.assertEqual(result["evidence"][0]["payload_transform"], "claude-pasted-content-v1")
        trace = self.invoke(self.request("trace"))
        self.assertEqual(trace["data"]["records"][0]["text"], native)
        self.assertEqual(self.native_calls(), [])

    def test_wrapper_mismatch_extra_text_or_multiple_blocks_never_confirms_original_prompt(self):
        prompt = "literal header\nsecond line"
        native = self.wrapped(prompt)
        cases = [
            self.wrapped(prompt, closing="abcd"),
            "EXTRA" + native,
            native + "EXTRA",
            self.wrapped(prompt + " changed"),
            native + self.wrapped(prompt, opening="abcd"),
            self.wrapped(" " + prompt),
            native.replace('id="2dd6">', 'id="2dd6" extra="x">', 1),
        ]
        for text in cases:
            with self.subTest(text=text):
                self.records(
                    "claude", [{"type": "user", "sessionId": SID, "message": {"content": text}}]
                )
                result = self.invoke(self.request("reconcile", prompt=prompt))
                self.assertEqual(result["dispatch"], "possible")
                self.assertFalse(result["evidence"])
        self.assertEqual(self.native_calls(), [])

    def test_delivery_uses_only_new_exact_wrapped_native_receipt_and_never_replays(self):
        prompt = "literal header\nsecond line"
        for form, exact in (("v1", True), ("v1", False), ("v2", True), ("v2", False)):
            with self.subTest(form=form, exact=exact):
                path = self.records("claude", [])
                submitted, controls = [], []
                terminal = SimpleNamespace(
                    getwinsize=lambda: (40, 200), sendcontrol=lambda key: controls.append(key)
                )
                capture = self.h.Capture()

                def paste(p, value, before_submit=None, **kwargs):
                    if kwargs.get("before_write"):
                        kwargs["before_write"]()
                    state = kwargs.get("stage_state")
                    if state is not None:
                        state.update(
                            started=True,
                            body_complete=True,
                            closing_marker="complete",
                            enter_sent=False,
                        )
                    submitted.append(value)
                    if before_submit:
                        before_submit()
                    if state is not None:
                        state["enter_sent"] = True
                    native = (self.wrapped if form == "v1" else self.compact)(
                        value if exact else value + " changed"
                    )
                    with path.open("a") as stream:
                        stream.write(
                            json.dumps(
                                {
                                    "type": "user",
                                    "sessionId": SID,
                                    "uuid": self.USER_ID,
                                    "message": {"content": native},
                                }
                            )
                            + "\n"
                        )

                job = {
                    "sessionId": SID,
                    "id": "native-short",
                    "pid": 123,
                    "startedAt": 1793844000000,
                    "kind": "background",
                    "status": "idle",
                }
                real_poll = self.api.providers._poll_codex_receipt

                def fast_poll(req, h, b, *args, **kwargs):
                    return real_poll(req, h, self.api.Budget(min(0.05, b.left())), *args, **kwargs)

                with (
                    patch.object(
                        self.api.providers,
                        "_require_delivery_reserve",
                        return_value={
                            "paste_seconds": 0.01,
                            "closing_seconds": 0.01,
                            "receipt_seconds": 0.02,
                            "cleanup_seconds": 0.01,
                        },
                    ),
                    patch.object(self.api.providers, "CLAUDE_SUBMIT_SETTLE", 0.02),
                    patch.object(self.api.providers, "CLAUDE_SUBMIT_RETRIES", 0),
                    patch.object(self.api.providers, "_poll_codex_receipt", side_effect=fast_poll),
                    patch.object(self.api.providers, "_claude_ready", return_value=job),
                    patch.object(
                        self.api.providers,
                        "_claude_post_identity",
                        side_effect=verified_post_identity,
                    ),
                    patch.object(self.h, "claude_attach", return_value=(terminal, capture)),
                    patch.object(self.h, "paste", side_effect=paste),
                    patch.object(self.h, "pump", return_value=True),
                    patch.object(self.h, "detach_claude"),
                    patch.object(self.h, "close_tui"),
                ):
                    result = self.invoke(self.request("deliver", prompt=prompt))
                    observed = self.invoke(self.request("reconcile", prompt=prompt))
                self.assertEqual(result["dispatch"], "confirmed" if exact else "possible")
                self.assertEqual(observed["dispatch"], "confirmed" if exact else "possible")
                self.assertEqual(submitted, [prompt])
        self.assertEqual(self.native_calls(), [])


class RefusalIdentityTests(ApiCase):
    def test_interactive_refusal_exposes_only_unverified_observation(self):
        self.records("claude", [])
        row = {
            "sessionId": SID,
            "id": "unverified-interactive",
            "startedAt": 1793844000001,
            "pid": 123,
            "kind": "interactive",
        }
        self.roster.write_text(json.dumps([row]))
        with (
            patch.object(self.h, "claude_attach") as attach,
            patch.object(self.h, "paste") as paste,
        ):
            result = self.invoke(
                self.request(
                    "deliver",
                    prompt="literal payload",
                )
            )
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["dispatch"], "not_started")
        self.assertEqual(result["reason"], "interactive-claude-input-unsupported")
        self.assertIsNone(result["data"].get("native_identity"))
        self.assertEqual(
            result["data"]["observed_native_identity"],
            {"native_id": "unverified-interactive", "start_identity": 1793844000001},
        )
        self.assertIs(result["data"]["revived"], False)
        attach.assert_not_called()
        paste.assert_not_called()
        self.assertTrue(all(argv[0] == "agents" for argv in self.native_calls()))

    def test_changed_native_id_during_wake_never_becomes_attested_identity(self):
        self.records("claude", [])
        old = {
            "sessionId": SID,
            "id": SID[:8],
            "startedAt": 1793844000000,
            "pid": None,
            "kind": "background",
        }
        replacement = {
            **old,
            "id": "unverified-replacement",
            "pid": 456,
            "startedAt": 1793847600000,
            "status": "idle",
        }
        self.roster.write_text(json.dumps([old]))
        after = self.root / "after-respawn.json"
        after.write_text(json.dumps([replacement]))
        with (
            patch.dict(os.environ, {"HARNESS_TEST_ROSTER_AFTER_RESPAWN": str(after)}),
            patch.object(self.h, "claude_attach") as attach,
            patch.object(self.h, "paste") as paste,
        ):
            result = self.invoke(
                self.request(
                    "deliver",
                    prompt="literal payload",
                    timeout_seconds=3,
                )
            )
        # The wake ran but is not verified: no input, yet never a safe retry candidate.
        self.assertEqual(result["status"], "uncertain")
        self.assertEqual(result["dispatch"], "not_started")
        self.assertEqual(result["reason"], "native-identity-mismatch")
        self.assertNotEqual(
            (result["data"].get("native_identity") or {}).get("native_id"), "unverified-replacement"
        )
        self.assertEqual(
            result["data"]["observed_native_identity"],
            {"native_id": "unverified-replacement", "start_identity": 1793847600000},
        )
        self.assertIs(result["data"]["revived"], False)
        attach.assert_not_called()
        paste.assert_not_called()


class PasteClosingDeadlineTests(ApiCase):
    def test_body_failure_attempts_only_bounded_closing_marker_and_never_enter(self):
        prompt = "literal payload"
        writes, closing_remaining = [], []
        terminal = SimpleNamespace()
        original_deadline = time.monotonic() + 10

        def send(text):
            writes.append(text)
            if text == prompt:
                raise TimeoutError("synthetic body failure")
            if text == "\x1b[201~":
                closing_remaining.append(self.h._operation.deadline - time.monotonic())

        terminal.send = send
        stage = {}
        before_submit = MagicMock()
        with (
            patch.object(self.h._operation, "deadline", original_deadline, create=True),
            patch.object(self.h, "pump", return_value=True),
            patch.object(self.h, "wait_terminal_input"),
        ):
            with self.assertRaises(TimeoutError):
                self.h.paste(
                    terminal,
                    prompt,
                    before_submit=before_submit,
                    stage_state=stage,
                    paste_timeout=0.1,
                )
            self.assertEqual(self.h._operation.deadline, original_deadline)
        self.assertEqual(writes, ["\x1b[200~", prompt, "\x1b[201~"])
        self.assertTrue(closing_remaining)
        self.assertGreater(closing_remaining[0], 0)
        self.assertLessEqual(closing_remaining[0], 0.25)
        self.assertIs(stage["started"], True)
        self.assertIs(stage["body_complete"], False)
        self.assertEqual(stage["closing_marker"], "complete")
        self.assertIs(stage["enter_sent"], False)
        before_submit.assert_not_called()
        self.assertEqual(self.native_calls(), [])

    def test_forced_claude_viewer_close_is_not_reported_as_verified_detach(self):
        with (
            patch.object(self.h._operation, "deadline", time.monotonic() + 10, create=True),
            patch.object(self.h, "send_control"),
            patch.object(self.h, "pump", return_value=True),
            patch.object(self.h, "terminal_input_ready", return_value=True),
            patch.object(self.h, "close_tui") as close,
        ):
            try:
                detached = self.h.detach_claude(object())
            except self.h.HarnessError:
                detached = False
            self.assertIs(detached, False)
        close.assert_called_once()


class TypedCodexDeliveryTests(ApiCase):
    @contextmanager
    def transport(
        self,
        prompt="literal payload",
        *,
        active=False,
        flags=None,
        thread_id=SID,
        summaries=None,
        loaded=True,
        receipt=True,
        failure=None,
        before_failure=False,
        prior=False,
        rewrite=False,
    ):
        """Real public proxy shaping + API/records, fake only native transport."""
        proxy = load_proxy()
        meta = {"type": "session_meta", "payload": {"id": SID}}

        def user(text, ident):
            return {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "id": ident,
                    "content": [{"type": "input_text", "text": text}],
                },
            }

        path = self.records("codex", [meta] + ([user(prompt, "old-input")] if prior else []))
        calls, endpoints = [], []
        outer = self
        association = [loaded]

        class Native(proxy.CodexProxy):
            def __enter__(self):
                endpoints.append(self.endpoint)
                self.proc = object()
                return self

            def __exit__(self, *args):
                self.proc = None

            def _check_endpoint(self):
                pass

            def _request(self, method, params, before_write=None):
                calls.append((method, params))
                if method == "thread/loaded/list":
                    return {"data": [SID] if association[0] else []}
                if method == "thread/resume":
                    association[0] = True
                    return {"thread": {"id": thread_id}}
                if method == "thread/read":
                    outer.assertEqual(params, {"threadId": SID, "includeTurns": False})
                    return {
                        "thread": {
                            "id": thread_id,
                            "status": {
                                "type": "active",
                                "activeFlags": [] if flags is None else flags,
                            }
                            if active
                            else {"type": "idle"},
                            "turns": [],
                        }
                    }
                if method == "thread/turns/list":
                    outer.assertEqual(
                        params,
                        {
                            "threadId": SID,
                            "limit": 1,
                            "sortDirection": "desc",
                            "itemsView": "summary",
                        },
                    )
                    return {
                        "data": summaries
                        if summaries is not None
                        else (
                            [
                                {
                                    "id": "active-turn",
                                    "status": "inProgress",
                                    "itemsView": "summary",
                                    "items": [{"type": "userMessage", "id": "running-input"}],
                                }
                            ]
                            if active
                            else []
                        )
                    }
                outer.assertIn(method, ("turn/start", "turn/steer"))
                outer.assertIsNotNone(before_write)
                if before_failure:
                    raise proxy.ProxyUnavailable(failure or "proxy-closed")
                before_write()
                if receipt:
                    with path.open("w" if rewrite else "a") as stream:
                        if rewrite:
                            stream.write(json.dumps(meta) + "\n")
                        stream.write(json.dumps(user(prompt, "new-input")) + "\n")
                if failure:
                    raise proxy.ProxyUnavailable(failure)
                return (
                    {"turnId": "active-turn"}
                    if method == "turn/steer"
                    else {"turn": {"id": "accepted-turn", "status": "inProgress", "items": []}}
                )

        module = fake_proxy_module(Native)
        with ExitStack() as stack:
            stack.enter_context(patch.object(self.api.core, "_proxy_module", return_value=module))
            stack.enter_context(
                patch.object(
                    self.api.providers,
                    "_require_codex_rpc_reserve",
                    return_value={
                        "rpc_seconds": 0.01,
                        "receipt_seconds": 0.02,
                        "cleanup_seconds": 0.02,
                    },
                )
            )
            for name in (
                "tui",
                "paste",
                "send_terminal",
                "send_control",
            ):
                stack.enter_context(
                    patch.object(
                        self.h, name, side_effect=AssertionError("TUI fallback forbidden: " + name)
                    )
                )
            yield path, calls, endpoints
        self.assertEqual(self.native_calls(), [])

    def deliver(self, prompt, **kw):
        return self.invoke(
            self.request("deliver", vendor="codex", prompt=prompt, timeout_seconds=0.2, **kw)
        )

    def test_literal_payloads_reach_one_native_typed_start_and_exact_append(self):
        for prompt in (
            " \n\t\r\n",
            "/clear",
            "!literal",
            "# & ? prefix",
            "quoted ❯\n› marker",
            "\x00\x01\x1b\r\t",
            "👍🏻 👩\u200d💻 e\u0301",
        ):
            with self.subTest(prompt=repr(prompt)), self.transport(prompt) as (_, calls, endpoints):
                result = self.deliver(prompt)
                self.assertEqual(result["dispatch"], "confirmed")
                self.assertEqual(result["status"], "ok")
                self.assertIs(result["data"]["lifecycle"]["rpc"]["idle_race_possible"], True)
                mutations = [(m, p) for m, p in calls if m in ("turn/start", "turn/steer")]
                self.assertEqual(len(mutations), 1)
                method, params = mutations[0]
                self.assertEqual(method, "turn/start")
                self.assertEqual(set(params), {"threadId", "input", "clientUserMessageId"})
                self.assertEqual(params["threadId"], SID)
                self.assertEqual(
                    params["input"], [{"type": "text", "text": prompt, "text_elements": []}]
                )
                self.assertEqual(endpoints, [self.request(vendor="codex")["target"]["endpoint"]])
                readonly = self.invoke(self.request("reconcile", vendor="codex", prompt=prompt))
                self.assertEqual(readonly["dispatch"], "confirmed")
                self.assertEqual(len([1 for m, _ in calls if m.startswith("turn/")]), 1)

    def test_compaction_turn_is_never_steered_and_stays_not_started(self):
        """A compaction turn rejects steer; delivery waits instead of becoming uncertain."""
        # Native shape measured on an owned thread: a running compaction turn lists no
        # items; its contextCompaction item appears only at completion.
        compaction = [
            {"id": "compaction-turn", "status": "inProgress", "itemsView": "summary", "items": []}
        ]
        with self.transport(active=True, summaries=compaction) as (_, calls, _):
            result = self.deliver("literal payload")
        self.assertEqual(
            (result["status"], result["dispatch"], result["reason"]),
            ("unavailable", "not_started", "native-turn-not-steerable"),
        )
        self.assertFalse([m for m, _ in calls if m in ("turn/start", "turn/steer")])

    def test_active_turn_steers_exact_observed_turn_without_overrides(self):
        with self.transport(active=True) as (_, calls, _):
            result = self.deliver("literal payload")
        self.assertEqual(result["dispatch"], "confirmed")
        mutation = [(m, p) for m, p in calls if m in ("turn/start", "turn/steer")]
        self.assertEqual(len(mutation), 1)
        self.assertIs(result["data"]["lifecycle"]["rpc"]["idle_race_possible"], False)
        self.assertEqual(mutation[0][0], "turn/steer")
        self.assertEqual(mutation[0][1]["expectedTurnId"], "active-turn")
        self.assertEqual(
            set(mutation[0][1]), {"threadId", "input", "clientUserMessageId", "expectedTurnId"}
        )

    def test_inconsistent_turn_or_wrong_thread_errors_before_native_mutation(self):
        for kwargs in ({"active": True, "summaries": []}, {"thread_id": OTHER}):
            with (
                self.subTest(kwargs=json.dumps(kwargs, sort_keys=True)),
                self.transport(**kwargs) as (_, calls, _),
            ):
                result = self.deliver("literal payload")
                self.assertEqual(result["dispatch"], "not_started")
                self.assertEqual(result["status"], "unavailable")
                self.assertFalse([m for m, _ in calls if m in ("turn/start", "turn/steer")])

    def test_native_active_flags_are_not_harness_admission_policy_or_approval_responses(self):
        for flag in ("waitingOnApproval", "waitingOnUserInput", "future-unknown-flag"):
            with (
                self.subTest(flag=flag),
                self.transport(active=True, flags=[flag]) as (_, calls, _),
            ):
                result = self.deliver("literal payload")
                self.assertEqual(result["dispatch"], "confirmed")
                mutation = [(m, p) for m, p in calls if m in ("turn/start", "turn/steer")]
                self.assertEqual(len(mutation), 1)
                self.assertEqual(mutation[0][0], "turn/steer")
                self.assertEqual(
                    set(mutation[0][1]),
                    {"threadId", "input", "clientUserMessageId", "expectedTurnId"},
                )
                self.assertFalse(
                    [m for m, _ in calls if "approval" in m.lower() or "respond" in m.lower()]
                )

    def test_loaded_thread_without_saved_rollout_submits_once_with_uncertain_observation(self):
        with self.transport(receipt=False) as (path, calls, _):
            path.unlink()
            result = self.deliver("literal payload")
        self.assertEqual(result["dispatch"], "possible")
        self.assertEqual(result["status"], "uncertain")
        self.assertFalse(result["evidence"])
        self.assertEqual(len([m for m, _ in calls if m in ("turn/start", "turn/steer")]), 1)
        self.assertFalse(
            [m for m, _ in calls if m in ("thread/start", "thread/fork", "thread/resume")]
        )
        self.assertIs(result["data"]["mechanical"]["operation_completed"], True)

    def test_loaded_identity_with_mismatched_storage_can_send_but_cannot_claim_new_receipt(self):
        with self.transport() as (path, calls, _):
            path.write_text(json.dumps({"type": "session_meta", "payload": {"id": OTHER}}) + "\n")
            result = self.deliver("literal payload")
        self.assertEqual(result["dispatch"], "possible")
        self.assertFalse(result["evidence"])
        self.assertIs(result["data"]["mechanical"]["operation_completed"], True)
        self.assertEqual(len([m for m, _ in calls if m in ("turn/start", "turn/steer")]), 1)
        self.assertFalse(
            [m for m, _ in calls if m in ("thread/start", "thread/fork", "thread/resume")]
        )

    def test_unknown_unloaded_thread_cannot_be_created_or_submitted(self):
        with self.transport(receipt=False, loaded=False) as (path, calls, _):
            path.unlink()
            result = self.deliver("literal payload")
        self.assertEqual(result["dispatch"], "not_started")
        self.assertFalse(
            [
                m
                for m, _ in calls
                if m in ("turn/start", "turn/steer", "thread/start", "thread/fork", "thread/resume")
            ]
        )

    def test_ack_without_new_append_cannot_confirm_historical_identical_input(self):
        with self.transport(receipt=False, prior=True) as (_, calls, _):
            result = self.deliver("literal payload")
        self.assertEqual(result["dispatch"], "possible")
        self.assertEqual(result["status"], "uncertain")
        self.assertFalse(result["evidence"])
        self.assertEqual(len([m for m, _ in calls if m in ("turn/start", "turn/steer")]), 1)

    def test_lost_reply_or_native_error_after_write_preserves_possible_or_exact_receipt(self):
        for receipt, failure in (
            (False, "proxy-closed"),
            (True, "proxy-closed"),
            (False, "invalid-response"),
            (False, "endpoint-changed"),
            (False, "native-request-failed"),
        ):
            with (
                self.subTest(receipt=receipt, failure=failure),
                self.transport(receipt=receipt, failure=failure) as (_, calls, _),
            ):
                result = self.deliver("literal payload")
                self.assertEqual(result["dispatch"], "confirmed" if receipt else "possible")
                self.assertEqual(len([m for m, _ in calls if m in ("turn/start", "turn/steer")]), 1)
                self.assertEqual(bool(result["evidence"]), receipt)

    def test_error_before_first_write_is_unsent_and_never_retried(self):
        with self.transport(before_failure=True, failure="endpoint-changed") as (_, calls, _):
            result = self.deliver("literal payload")
        self.assertEqual(result["dispatch"], "not_started")
        self.assertFalse(result["evidence"])
        self.assertEqual(len([m for m, _ in calls if m in ("turn/start", "turn/steer")]), 1)

    def test_missing_boundary_still_submits_once_without_claiming_receipt(self):
        with (
            self.transport() as (_, calls, _),
            patch.object(self.api.storage, "_receipt_boundary", return_value=None),
        ):
            result = self.deliver("literal payload")
        self.assertEqual(result["dispatch"], "possible")
        self.assertEqual(len([m for m, _ in calls if m in ("turn/start", "turn/steer")]), 1)
        self.assertFalse(result["evidence"])
        self.assertIs(result["data"]["mechanical"]["operation_completed"], True)

    def test_rewrite_receipt_is_uncertain_then_readonly_reconcile_can_observe(self):
        with self.transport(prior=True, rewrite=True) as (_, calls, _):
            result = self.deliver("literal payload")
            historical = self.invoke(
                self.request("reconcile", vendor="codex", prompt="literal payload")
            )
        self.assertEqual(result["dispatch"], "possible")
        self.assertEqual(historical["dispatch"], "confirmed")
        self.assertEqual(len([m for m, _ in calls if m in ("turn/start", "turn/steer")]), 1)

    def test_worst_case_json_escaped_64k_payload_has_new_receipt_and_bounded_reply(self):
        prompt = "\x00" * 65536
        with self.transport(prompt) as (path, _, _):
            result = self.deliver(prompt, max_bytes=8192)
            self.assertGreater(max(map(len, path.read_bytes().splitlines())), 262144)
            historical = self.invoke(self.request("reconcile", vendor="codex", prompt=prompt))
        self.assertEqual(result["dispatch"], "confirmed")
        self.assertEqual(historical["dispatch"], "confirmed")
        self.assertLessEqual(
            len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()) + 1, 8192
        )

    def test_cold_thread_held_by_another_app_server_is_refused_before_resume(self):
        """A rollout held open by another codex process means a second live driver."""
        listing = self.root / "lsof.out"
        for output, code, reason in (
            ("p4242\n", 0, "native-session-active-elsewhere"),
            ("", 2, "native-activity-unverifiable"),
        ):
            with self.subTest(reason=reason):
                listing.write_text(output)
                (self.root / "lsof.out.rc").write_text(str(code))
                with (
                    patch.dict(os.environ, {"HARNESS_TEST_LSOF": str(listing)}),
                    self.transport(loaded=False) as (_, calls, _),
                ):
                    result = self.deliver("literal payload")
                self.assertEqual(
                    (result["status"], result["dispatch"], result["reason"]),
                    ("unavailable", "not_started", reason),
                )
                self.assertFalse(any(method == "thread/resume" for method, _ in calls))

    def test_resume_preserves_exact_identity_and_never_creates_new_thread(self):
        with self.transport(loaded=False) as (_, calls, _):
            result = self.deliver("literal payload")
        self.assertEqual(result["dispatch"], "confirmed")
        resumes = [p for m, p in calls if m == "thread/resume"]
        self.assertEqual(resumes, [{"threadId": SID, "excludeTurns": True}])
        self.assertEqual(result["data"]["lifecycle"]["resume"]["outcome"], "confirmed")
        self.assertFalse([m for m, _ in calls if m in ("thread/start", "thread/fork")])

    def test_real_rpc_reserve_refuses_tiny_deadline_before_first_write(self):
        actual = self.api.providers._require_codex_rpc_reserve
        with (
            self.transport() as (_, calls, _),
            patch.object(self.api.providers, "_require_codex_rpc_reserve", side_effect=actual),
        ):
            result = self.deliver("literal payload")
        self.assertEqual(result["dispatch"], "not_started")
        self.assertFalse([m for m, _ in calls if m in ("turn/start", "turn/steer")])

    def test_invalid_empty_surrogate_and_oversize_payloads_never_open_proxy(self):
        for prompt in ("", "\ud800", "é" * 32769):
            with (
                self.subTest(prompt=repr(prompt[:10])),
                patch.object(self.api.core, "_proxy_module") as module,
            ):
                result = self.deliver(prompt)
                self.assertEqual(result["status"], "invalid")
                self.assertEqual(result["dispatch"], "not_started")
                module.assert_not_called()


class SessionControlTests(ApiCase):
    @contextmanager
    def control_rpc(self, mode="completed", models=None, initial_model="native-a", efforts=None):
        proxy = load_proxy()
        thread = {
            "id": SID,
            "turns": [],
            "model": initial_model,
            "reasoningEffort": "low",
            "status": {"type": "idle"},
            "cwd": "/fixture",
            "approvalPolicy": "never",
            "sandbox": {"type": "readOnly"},
        }
        updates, compacted, full_reads, metadata_reads, summary_reads = [], [], [], [], []
        if mode == "status-conflict":
            thread["status"] = {"type": "active"}
        rpc = MagicMock()

        def request(method, params):
            if method == "thread/loaded/list":
                return {"data": [SID], "nextCursor": None}
            if method == "thread/read":
                metadata_reads.append(1)
                if mode == "status-race" and len(metadata_reads) > 2:
                    thread["status"] = {"type": "active"}
                return {"thread": json.loads(json.dumps(thread))}
            if method == "model/list":
                if mode == "catalog-incomplete":
                    return {"data": [], "nextCursor": "repeated"}
                catalog_models = ["native-a", "native-b"] if models is None else list(models)
                if mode == "large-catalog":
                    catalog_models += ["unused-" + str(i) + "x" * 110 for i in range(90)]
                return {
                    "data": [
                        {
                            "model": m,
                            "defaultReasoningEffort": "low",
                            "supportedReasoningEfforts": [
                                {"reasoningEffort": effort}
                                for effort in (efforts or {}).get(m, ("low", "medium"))
                            ],
                        }
                        for m in catalog_models
                    ]
                }
            if method == "thread/turns/list":
                if compacted and params["itemsView"] == "summary":
                    summary_reads.append(1)
                old = {
                    "id": "old",
                    "status": "completed",
                    "completedAt": 1,
                    "items": [{"type": "contextCompaction", "id": "old-item"}],
                }
                if mode == "status-conflict":
                    old["status"] = "interrupted"
                if not compacted or mode == "slow-compact" and len(summary_reads) < 245:
                    return {"data": [old]}
                new = {
                    "id": "new",
                    "status": "completed",
                    "completedAt": 5,
                    "items": [{"type": "contextCompaction", "id": "new-item"}],
                }
                if mode == "early-interrupted":
                    new.update(status="interrupted", completedAt=None)
                if mode == "ordinary-turn":
                    new["items"] = [{"type": "agentMessage", "id": "ordinary"}]
                if params["itemsView"] == "full":
                    full_reads.append(1)
                if mode == "single-terminal" and len(full_reads) > 1 or mode.startswith("events"):
                    new.update(status="inProgress", completedAt=None)
                rows = [new, old]
                if params.get("cursor") == "old":
                    rows = [old]
                rows = rows[: params["limit"]]
                if params["itemsView"] == "summary":
                    rows = [{**r, "items": []} for r in rows]
                return {"data": rows, "nextCursor": "old" if rows[0]["id"] == "new" else None}
            raise AssertionError("Unexpected native method: " + method)

        def update(sid, values, *, before_send):
            before_send()
            updates.append((sid, dict(values)))
            if mode != "readback-mismatch":
                if "model" in values:
                    thread["model"] = "sol" if mode == "alias-echo" else values["model"]
                if "effort" in values:
                    thread["reasoningEffort"] = values["effort"]
            return {}

        def compact(sid, *, before_send):
            before_send()
            compacted.append(sid)
            if mode == "lost-compact":
                raise proxy.ProxyUnavailable("native-request-failed", True, -32600)
            if mode in {"early-interrupted", "completed-active"}:
                thread["status"] = {"type": "active"}
            return {}

        rpc.request.side_effect = request
        rpc.update_settings.side_effect = update
        rpc.compact.side_effect = compact

        def events():
            if mode.startswith("events") and compacted:
                turn_id = "new" if mode == "events-matching" else "unrelated"
                return [
                    {
                        "method": "item/completed",
                        "params": {
                            "threadId": SID,
                            "turnId": turn_id,
                            "item": {"id": "new-item", "type": "contextCompaction"},
                        },
                    },
                    {
                        "method": "turn/completed",
                        "params": {"threadId": SID, "turn": {"id": turn_id, "status": "completed"}},
                    },
                ]
            return []

        rpc.take_events.side_effect = events
        proxy_cls = MagicMock()
        proxy_cls.return_value.__enter__.return_value = rpc
        module = fake_proxy_module(proxy_cls)
        with (
            patch.object(self.api.core, "_proxy_module", return_value=module),
            patch.object(self.api.core.time, "sleep", return_value=None),
        ):
            yield updates, compacted

    def test_control_schema_refuses_ignored_and_unsafe_fields_before_transport(self):
        invalid = [
            self.request("settings_update", "codex"),
            self.request("settings_update", "codex", model="bad\nmodel"),
            self.request("settings_update", "codex", model="native-a", prompt="hidden input"),
            self.request("context_usage", "codex", model="native-a"),
            self.request("context_usage", "codex", allow_interactive=True),
            self.request("context_usage", "claude", allow_interactive=1),
            self.request("observe", "claude", allow_interactive=True),
            self.request("compact_status", "codex", compaction={"turn_id": "x"}),
            self.request("context_usage", "codex", timeout_seconds=26),
            self.request("compact", "codex", timeout_seconds=121),
            self.request("settings_read", "codex", max_bytes=1024),
        ]
        with patch.object(self.api.core, "_proxy_module") as opened:
            outcomes = [self.invoke(req)["status"] for req in invalid]
        self.assertEqual((outcomes, opened.call_count), (["invalid"] * len(invalid), 0))

    def test_session_settings_validate_native_accepted_values_and_never_restore(self):
        outcomes = []
        for model, effort, mode in [
            ("invented", "low", "completed"),
            ("native-b", "ultra", "completed"),
            ("native-b", "medium", "readback-mismatch"),
            ("native-b", "medium", "completed"),
        ]:
            with self.control_rpc(mode) as (updates, _):
                result = self.invoke(
                    self.request("settings_update", "codex", model=model, effort=effort)
                )
            outcomes.append((result["status"], result["dispatch"], updates))
        self.assertEqual(
            outcomes,
            [
                ("unavailable", "not_started", []),
                ("unavailable", "not_started", []),
                ("uncertain", "possible", [(SID, {"model": "native-b", "effort": "medium"})]),
                ("ok", "possible", [(SID, {"model": "native-b", "effort": "medium"})]),
            ],
        )

    def test_family_settings_resolve_canonical_values_and_preserve_requested_values(self):
        for family in ("sol", "astra"):
            with self.subTest(family=family):
                with self.control_rpc(models=[f"gpt-6.9-{family}", f"gpt-6.10-{family}"]) as (
                    updates,
                    _,
                ):
                    result = self.invoke(self.request("settings_update", "codex", model=family))
                settings = result["data"]["settings"]
                self.assertEqual(
                    (
                        result["status"],
                        settings["requested"],
                        settings.get("resolved"),
                        settings["observed"],
                        updates,
                    ),
                    (
                        "ok",
                        {"model": family},
                        {"model": f"gpt-6.10-{family}"},
                        {"model": f"gpt-6.10-{family}", "effort": "low"},
                        [(SID, {"model": f"gpt-6.10-{family}"})],
                    ),
                    "canonical settings resolution",
                )
        with self.control_rpc(models=["gpt-7-sol"], initial_model="gpt-7-sol") as (updates, _):
            result = self.invoke(self.request("settings_update", "codex", model="sol"))
        self.assertEqual(
            (result["dispatch"], result["data"]["settings"].get("no_op"), updates),
            ("not_started", True, []),
            "canonical settings resolution",
        )

    def test_family_settings_failures_never_succeed_on_alias_or_ambiguous_catalog(self):
        for models, mode, effort, reason, dispatch, efforts in [
            (["gpt-7-astra"], "completed", "low", "model-family-unavailable", "not_started", None),
            (
                ["gpt-7-sol", "gpt-7.0-sol"],
                "completed",
                "low",
                "model-family-ambiguous",
                "not_started",
                None,
            ),
            (
                ["gpt-7-sol", "gpt-7-sol"],
                "completed",
                "low",
                "model-family-ambiguous",
                "not_started",
                None,
            ),
            (["gpt-7-sol"], "completed", "high", "unsupported-effort", "not_started", None),
            (
                ["gpt-6-sol", "gpt-7-sol"],
                "completed",
                "high",
                "unsupported-effort",
                "not_started",
                {"gpt-6-sol": ["high"], "gpt-7-sol": ["low"]},
            ),
            (
                [],
                "catalog-incomplete",
                "low",
                "native-model-catalog-incomplete",
                "not_started",
                None,
            ),
            (
                ["gpt-7-sol"],
                "alias-echo",
                "low",
                "native-settings-readback-mismatch",
                "possible",
                None,
            ),
        ]:
            with self.subTest(mode=mode, reason=reason, models=str(models)):
                with self.control_rpc(mode, models=models, efforts=efforts) as (updates, _):
                    result = self.invoke(
                        self.request("settings_update", "codex", model="sol", effort=effort)
                    )
                self.assertEqual(
                    (result["reason"], result["dispatch"], len(updates)),
                    (reason, dispatch, 0 if dispatch == "not_started" else 1),
                    "family settings refusal and canonical readback",
                )

    def test_compaction_requires_new_item_and_terminal_evidence_without_subscription(self):
        outcomes = []
        for mode in (
            "completed",
            "ordinary-turn",
            "early-interrupted",
            "lost-compact",
            "single-terminal",
            "completed-active",
            "events-matching",
            "events-wrong-join",
        ):
            with self.control_rpc(mode) as (_, calls):
                result = self.invoke(self.request("compact", "codex"))
            outcomes.append(
                (result["status"], result["data"].get("compaction", {}).get("terminal"), calls)
            )
        self.assertEqual(
            outcomes,
            [
                ("ok", "completed", [SID]),
                ("uncertain", "unknown", [SID]),
                ("uncertain", "unknown", [SID]),
                ("uncertain", "unknown", [SID]),
                ("uncertain", "unknown", [SID]),
                ("uncertain", "unknown", [SID]),
                ("ok", "completed", [SID]),
                ("uncertain", "unknown", [SID]),
            ],
        )

    def test_compact_status_reconciles_exact_item_and_refuses_raced_metadata(self):
        outcomes = []
        for mode, item in (
            ("completed", "old-item"),
            ("completed", "wrong"),
            ("status-race", "old-item"),
            ("status-conflict", "old-item"),
        ):
            with self.control_rpc(mode):
                result = self.invoke(
                    self.request(
                        "compact_status", "codex", compaction={"turn_id": "old", "item_id": item}
                    )
                )
            outcomes.append(
                (result["status"], result["data"]["compaction"]["terminal"], result["dispatch"])
            )
        self.assertEqual(
            outcomes,
            [
                ("ok", "completed", "not_started"),
                ("uncertain", "unknown", "not_started"),
                ("uncertain", "unknown", "not_started"),
                ("uncertain", "unknown", "not_started"),
            ],
        )

    def test_codex_compaction_observation_covers_the_requested_long_budget(self):
        with self.control_rpc("slow-compact") as (_, calls):
            result = self.invoke(self.request("compact", "codex", timeout_seconds=120))
        self.assertEqual(
            (result["status"], result["data"]["compaction"]["terminal"], calls),
            ("ok", "completed", [SID]),
        )

    def test_compaction_wire_avoids_large_prior_history_without_widening_byte_limit(self):
        fixture = ByteProxyFixture()
        self.addCleanup(fixture.close)
        prepared = fixture.client("control-large-history")
        request = self.request("compact", "codex", timeout_seconds=3)
        request["target"].update(
            session_id="11111111-1111-4111-8111-111111111111",
            endpoint="unix://" + str(fixture.sockpath),
        )
        with (
            patch.object(self.h, "cli", side_effect=prepared.h.cli),
            patch.object(self.api.core, "_proxy_module", return_value=fixture.proxy),
        ):
            result = self.invoke(request)
        requests = json.loads(fixture.record.read_text())
        turns = [v["params"] for v in requests if v["method"] == "thread/turns/list"]
        self.assertEqual(
            (
                result["status"],
                result["data"].get("compaction", {}).get("terminal"),
                sum(v["method"] == "thread/compact/start" for v in requests),
            ),
            ("ok", "completed", 1),
        )
        self.assertTrue(all(v["limit"] == 1 for v in turns))
        self.assertEqual([v["itemsView"] for v in turns[:4]], ["summary"] * 4)
        self.assertEqual(fixture.proxy._LIMIT, 4194304)

    def test_cli_endpoint_discovery_consumes_the_control_deadline(self):
        binding = {
            "vendor": "codex",
            "session_id": SID,
            "endpoint": "unix:///fixture.sock",
            "state": "active",
        }
        api = SimpleNamespace(
            Budget=self.api.Budget,
            resolve_cli_target=MagicMock(return_value=binding),
            handle_request=MagicMock(return_value={"status": "ok", "data": {}}),
        )
        with (
            patch.object(self.h, "_local_api_module", return_value=api),
            patch.object(self.h.time, "monotonic", side_effect=[10, 11]),
            patch.object(self.h, "run", side_effect=AssertionError("daemon discovery forbidden")),
            patch("builtins.print"),
        ):
            outcome = self.cli_module.main(["context", "codex", SID, "--timeout", "3"])
        self.assertEqual(outcome, 0)
        target = api.handle_request.call_args.args[0]
        self.assertEqual(
            (target["timeout_seconds"], target["target"]["endpoint"]), (2, "unix:///fixture.sock")
        )
        self.assertEqual(api.resolve_cli_target.call_args.kwargs["budget"].deadline, 13)

    def test_compact_status_wire_locates_older_target_without_reading_unrelated_bodies(self):
        fixture = ByteProxyFixture()
        self.addCleanup(fixture.close)
        prepared = fixture.client("control-status-history")
        request = self.request(
            "compact_status", "codex", compaction={"turn_id": "target", "item_id": "compact"}
        )
        request["target"].update(
            session_id="11111111-1111-4111-8111-111111111111",
            endpoint="unix://" + str(fixture.sockpath),
        )
        with (
            patch.object(self.h, "cli", side_effect=prepared.h.cli),
            patch.object(self.api.core, "_proxy_module", return_value=fixture.proxy),
        ):
            result = self.invoke(request)
        requests = json.loads(fixture.record.read_text())
        full = [
            v["params"]
            for v in requests
            if v["method"] == "thread/turns/list" and v["params"]["itemsView"] == "full"
        ]
        self.assertEqual(
            (
                result["status"],
                result["data"]["compaction"]["terminal"],
                result["dispatch"],
                [v.get("cursor") for v in full],
            ),
            ("ok", "completed", "not_started", ["8"]),
        )

    def test_settings_noop_and_unknown_protected_fields_are_reported_honestly(self):
        with self.control_rpc() as (updates, _):
            same = self.invoke(self.request("settings_update", "codex", model="native-a"))
            self.assertEqual(
                (same["dispatch"], same["data"]["settings"].get("no_op"), updates),
                ("not_started", True, []),
            )
        with self.control_rpc() as (updates, _):
            changed = self.invoke(
                self.request("settings_update", "codex", model="native-b", effort="low")
            )
        settings = changed["data"]["settings"]
        self.assertEqual(
            (
                updates,
                settings["protected_settings_match"],
                settings["protected_settings_comparisons"],
            ),
            (
                [(SID, {"model": "native-b"})],
                None,
                {"cwd": True, "approvalPolicy": True, "approvalsReviewer": None, "sandbox": True},
            ),
        )

    def test_context_uses_recent_native_tokens_and_keeps_model_change_stale(self):
        self.records(
            "codex",
            [
                {"type": "session_meta", "payload": {"id": SID}},
                {"type": "turn_context", "payload": {"model": "old-model", "turn_id": "prior"}},
                {
                    "type": "event_msg",
                    "timestamp": "2026-11-07T01:00:00Z",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "last_token_usage": {"total_tokens": 120},
                            "total_token_usage": {"total_tokens": 9000},
                            "model_context_window": None,
                        },
                    },
                },
            ],
        )
        with self.control_rpc():
            result = self.invoke(self.request("context_usage", "codex"))
        value = result["data"]["context"]
        self.assertEqual(
            (
                value["used_tokens"],
                value["capacity_tokens"],
                value["cumulative_usage"]["total_tokens"],
                value["freshness"],
                value["observed_at"],
            ),
            (120, None, 9000, "model-changed", "2026-11-07T01:00:00Z"),
        )

    def test_control_response_bound_retains_settings_when_catalog_is_truncated(self):
        with self.control_rpc("large-catalog"):
            result = self.invoke(
                self.request("settings_update", "codex", model="native-b", max_bytes=8192)
            )
        settings = result["data"].get("settings", {})
        self.assertEqual(
            (
                result["status"],
                settings.get("applied"),
                settings.get("observed"),
                settings.get("choices_truncated"),
            ),
            ("ok", True, {"model": "native-b", "effort": "low"}, True),
        )

    def test_claude_compact_revives_a_stopped_job_and_refuses_a_busy_one(self):
        self.records("claude", [])
        busy = {
            "id": SID[:8],
            "sessionId": SID,
            "pid": 123,
            "kind": "background",
            "startedAt": 1,
            "status": "busy",
        }
        stopped = {"id": SID[:8], "sessionId": SID, "kind": "background", "startedAt": 1}
        after = self.root / "after-respawn.json"
        after.write_text(json.dumps([{**busy, "pid": 456, "startedAt": 2, "status": "busy"}]))
        outcomes = []
        for row in (busy, stopped):
            self.roster.write_text(json.dumps([row]))
            self.calls.unlink(missing_ok=True)
            with (
                patch.dict(os.environ, {"HARNESS_TEST_ROSTER_AFTER_RESPAWN": str(after)}),
                patch.object(self.h, "claude_attach") as attach,
            ):
                result = self.invoke(
                    self.request("compact", "claude", allow_interactive=True, timeout_seconds=0.15)
                )
            outcomes.append(
                (
                    result["dispatch"],
                    attach.call_count,
                    [argv[0] for argv in self.native_calls()].count("respawn"),
                )
            )
        # A busy live job is never woken or attached; a stopped job is woken once
        # through the shared path and then waits for its own idle state before input.
        self.assertEqual(outcomes, [("not_started", 0, 0), ("not_started", 0, 1)])

    def claude_assistant(self, uuid, model="claude-opus-5-5", effort="medium", **extra):
        record = {
            "type": "assistant",
            "sessionId": SID,
            "uuid": uuid,
            "timestamp": "2026-11-10T21:23:15.143Z",
            "requestedModel": model,
            "effort": effort,
            "message": {
                "model": model,
                "usage": {
                    "input_tokens": 2,
                    "cache_creation_input_tokens": 51767,
                    "cache_read_input_tokens": 30457,
                    "output_tokens": 118,
                },
            },
        }
        record.update(extra)
        return record

    def test_claude_reads_come_only_from_durable_transcript_never_the_screen(self):
        # A custom status line or any screen text naming other settings cannot matter:
        # no viewer is constructed or attached for a read.
        self.records(
            "claude",
            [
                self.claude_assistant("first", model="claude-haiku-5-5", effort="low"),
                self.claude_assistant("latest"),
                self.claude_assistant("side", model="claude-fable-5-2", isSidechain=True),
                {**self.claude_assistant("other", model="claude-fable-5-2"), "sessionId": OTHER},
                self.claude_assistant("synthetic", model="<synthetic>"),
                {
                    "type": "user",
                    "sessionId": SID,
                    "message": {"content": "Haiku 5.5 with max effort"},
                },
            ],
        )
        with (
            patch.object(self.h, "ScreenCapture") as screen,
            patch.object(self.h, "claude_attach") as attach,
        ):
            context = self.invoke(self.request("context_usage", "claude"))
            settings = self.invoke(self.request("settings_read", "claude"))
        self.assertEqual((screen.call_count, attach.call_count), (0, 0))
        self.assertEqual(
            (
                context["status"],
                context["dispatch"],
                context["data"]["context"]["used_tokens"],
                context["data"]["context"]["model"],
                context["data"]["context"]["turn_id"],
                context["data"]["context"]["freshness"],
                context["data"]["context"]["capacity_tokens"],
                settings["data"]["settings"]["observed"],
                settings["data"]["settings"]["freshness"],
                settings["dispatch"],
            ),
            (
                "ok",
                "not_started",
                82226,
                "claude-opus-5-5",
                "latest",
                "last-response",
                None,
                {"model": "claude-opus-5-5", "effort": "medium"},
                "last-response",
                "not_started",
            ),
        )

    def test_claude_reads_report_compaction_staleness_and_unknown_without_inventing(self):
        boundary = {
            "type": "system",
            "subtype": "compact_boundary",
            "sessionId": SID,
            "uuid": "b",
            "compactMetadata": {"trigger": "manual"},
        }
        self.records("claude", [self.claude_assistant("latest"), boundary])
        stale = self.invoke(self.request("context_usage", "claude"))["data"]["context"]
        self.records("claude", [boundary])
        unknown = self.invoke(self.request("context_usage", "claude"))
        self.assertEqual((stale["freshness"], stale["used_tokens"]), ("compacted-since", 82226))
        self.assertEqual(
            (
                unknown["reason"],
                unknown["data"]["context"]["used_tokens"],
                unknown["data"]["context"]["freshness"],
            ),
            ("context-usage-unknown", None, "unknown"),
        )

    def test_claude_transcript_reads_cover_long_and_compressed_storage(self):
        boundary = {
            "type": "system",
            "subtype": "compact_boundary",
            "sessionId": SID,
            "uuid": "late",
            "compactMetadata": {"trigger": "manual"},
        }
        filler = {"type": "user", "sessionId": SID, "message": {"content": "x" * 4096}}
        self.records("claude", [filler] * 1200 + [boundary, self.claude_assistant("tail")])
        status = self.invoke(
            self.request("compact_status", "claude", compaction={"boundary_id": "late"})
        )
        context = self.invoke(self.request("context_usage", "claude"))
        self.assertEqual(status["data"]["compaction"]["terminal"], "completed")
        self.assertEqual(
            (context["data"]["context"]["turn_id"], context["partial"], context["truncated"]),
            ("tail", False, False),
        )
        path = self.records("claude", [self.claude_assistant("hidden")])
        path.rename(path.with_name(path.name + ".zst"))
        with patch.object(
            self.api.storage, "_locate", return_value=(path.with_name(path.name + ".zst"), "saved")
        ):
            packed = self.invoke(self.request("context_usage", "claude"))
        self.assertEqual(
            (packed["data"]["context"]["used_tokens"], packed["partial"]), (None, True)
        )

    def test_claude_compact_refused_submission_reports_unsubmitted_input(self):
        self.records("claude", [])
        # Revival check, control job, post-attach check, "/compact" check, then busy at "\r".
        rows = iter(["idle", "idle", "idle", "idle", "busy"])
        row = {"id": "job", "sessionId": SID, "pid": 123, "kind": "background", "startedAt": 1}
        sent = []
        with ExitStack() as stack:
            stack.enter_context(
                patch.object(
                    self.api.core,
                    "_roster",
                    side_effect=lambda h, b: [{**row, "status": next(rows, "busy")}],
                )
            )
            stack.enter_context(
                patch.object(self.h, "claude_attach", return_value=(object(), None))
            )
            stack.enter_context(patch.object(self.h, "wait_terminal_input"))
            stack.enter_context(
                patch.object(self.h, "send_terminal", side_effect=lambda p, t: sent.append(t))
            )
            stack.enter_context(patch.object(self.h, "close_tui"))
            result = self.invoke(self.request("compact", "claude", allow_interactive=True))
        self.assertEqual(sent, ["/compact"])
        self.assertEqual(
            (
                result["status"],
                result["dispatch"],
                result["cleanup"],
                result["data"]["lifecycle"]["unsubmitted_input"],
            ),
            ("uncertain", "possible", "failed", True),
        )

    def test_claude_settings_update_is_unavailable_before_any_native_input(self):
        with patch.object(self.h, "claude_attach") as attach:
            result = self.invoke(
                self.request("settings_update", "claude", model="Haiku 5.5", effort="medium")
            )
        self.assertEqual(
            (result["status"], result["dispatch"], result["reason"], attach.call_count),
            ("unavailable", "not_started", "claude-structured-settings-control-unavailable", 0),
        )

    def claude_compact(self, mode, close_error=False):
        prior = {
            "sessionId": SID,
            "type": "system",
            "subtype": "compact_boundary",
            "uuid": "prior",
            "compactMetadata": {"trigger": "manual"},
        }
        source = self.records("claude", [prior])
        sent = []

        def send(p, value):
            sent.append(value)
            if value == "\r" and mode != "no-boundary":
                row = {
                    **prior,
                    "uuid": "new",
                    "sessionId": OTHER if mode == "other-session" else SID,
                    "compactMetadata": {
                        "trigger": "auto" if mode == "auto" else "manual",
                        "preTokens": 900,
                        "postTokens": 100,
                    },
                }
                with source.open("a") as stream:
                    stream.write(json.dumps(row) + "\n")

        row = {
            "id": "job",
            "sessionId": SID,
            "pid": 123,
            "kind": "background",
            "startedAt": 1,
            "status": "idle",
        }
        with ExitStack() as stack:
            stack.enter_context(patch.object(self.api.core, "_roster", return_value=[row]))
            screen = stack.enter_context(patch.object(self.h, "ScreenCapture"))
            attach = stack.enter_context(
                patch.object(self.h, "claude_attach", return_value=(object(), None))
            )
            stack.enter_context(patch.object(self.h, "wait_terminal_input"))
            stack.enter_context(patch.object(self.h, "send_terminal", side_effect=send))
            stack.enter_context(patch.object(self.h, "pump", return_value=True))
            stack.enter_context(
                patch.object(self.h, "close_tui", side_effect=OSError() if close_error else None)
            )
            result = self.invoke(
                self.request("compact", "claude", allow_interactive=True, timeout_seconds=0.3)
            )
        self.assertEqual(screen.call_count, 0)
        self.assertEqual(attach.call_args.kwargs, {})
        return result, sent

    def test_claude_compaction_completes_only_on_a_new_correlated_boundary(self):
        outcomes = []
        for mode in ("completed", "auto", "other-session", "no-boundary"):
            result, sent = self.claude_compact(mode)
            data = result["data"]["compaction"]
            outcomes.append(
                (
                    mode,
                    result["status"],
                    result["dispatch"],
                    data["terminal"],
                    data["boundary_id"],
                    sent,
                    result["cleanup"],
                )
            )
        self.assertEqual(
            outcomes,
            [
                ("completed", "ok", "possible", "completed", "new", ["/compact", "\r"], "ok"),
                ("auto", "uncertain", "possible", "unknown", None, ["/compact", "\r"], "ok"),
                (
                    "other-session",
                    "uncertain",
                    "possible",
                    "unknown",
                    None,
                    ["/compact", "\r"],
                    "ok",
                ),
                ("no-boundary", "uncertain", "possible", "unknown", None, ["/compact", "\r"], "ok"),
            ],
        )
        result, _ = self.claude_compact("completed", close_error=True)
        self.assertEqual((result["status"], result["cleanup"]), ("ok", "failed"))

    def test_claude_compact_status_reconciles_the_exact_durable_boundary(self):
        boundary = {
            "type": "system",
            "subtype": "compact_boundary",
            "sessionId": SID,
            "uuid": "b1",
            "compactMetadata": {"trigger": "manual", "preTokens": 5, "postTokens": 1},
        }
        self.records("claude", [boundary])
        found = self.invoke(
            self.request("compact_status", "claude", compaction={"boundary_id": "b1"})
        )
        missing = self.invoke(
            self.request("compact_status", "claude", compaction={"boundary_id": "b2"})
        )
        self.assertEqual(
            (
                found["status"],
                found["data"]["compaction"]["terminal"],
                missing["status"],
                missing["data"]["compaction"]["terminal"],
            ),
            ("ok", "completed", "uncertain", "unknown"),
        )
        self.records("claude", [{**boundary, "sessionId": OTHER}])
        foreign = self.invoke(
            self.request("compact_status", "claude", compaction={"boundary_id": "b1"})
        )
        self.assertEqual(
            (foreign["status"], foreign["reason"], foreign["dispatch"]),
            ("unavailable", "native-identity-mismatch", "not_started"),
        )


class CodexCreationTests(ApiCase):
    def create(
        self,
        response=None,
        failure=None,
        name="fixture name",
        durable=1,
        *,
        model="gpt-fixture",
        effort="medium",
        pages=None,
        combined=False,
    ):
        calls = []
        catalog_pages = iter(pages or [])

        proxy = load_proxy()

        def on_open(h, budget, endpoint):
            calls.append(("open", endpoint))

        def on_close(*args):
            calls.append(("close",))

        def on_request(method, params):
            calls.append((method, params))
            page = next(catalog_pages)
            if page == "transport":
                raise proxy.ProxyUnavailable("raw native error must not escape", True)
            if page == "endpoint":
                raise proxy.ProxyUnavailable("endpoint-changed", True)
            if page == "approval":
                raise proxy.ProxyUnavailable("native-input-required", True)
            if isinstance(page, Exception):
                raise page
            return page

        def on_start(model, effort, cwd, *, before_send):
            calls.append(("thread/start", model, effort, cwd))
            before_send()
            return response or {
                "thread": {"id": SID},
                "model": model,
                "reasoningEffort": effort,
            }

        def on_submit(thread_id, prompt, *, expected_turn_id, client_message_id, before_send):
            calls.append(("turn/start", thread_id, prompt, expected_turn_id))
            if failure == "prompt":
                raise proxy.ProxyUnavailable("proxy-closed", True)

        def on_set_name(thread_id, name, *, before_send):
            raise AssertionError("naming inside the creation session is refused natively")

        def rename(thread_id, value, *, endpoint):
            calls.append(("rename", thread_id, value))
            if failure == "rename":
                raise self.h.HarnessError(
                    "native-request-failed: name change possible; do not replay"
                )

        def durable_prompt(path, match):
            calls.append(("durable-prompt",))
            return durable

        module = fake_proxy_module(
            on_open=on_open,
            on_close=on_close,
            on_request=on_request,
            on_start=on_start,
            on_submit=on_submit,
            on_set_name=on_set_name,
            validate_endpoint=lambda endpoint: None,
        )
        with (
            patch.object(self.api.core, "_proxy_module", return_value=module),
            patch.object(self.h, "_local_api_module", return_value=self.api),
            patch.object(
                self.api.core,
                "_codex_ensure_default_daemon",
                side_effect=AssertionError("warm creation must not invoke daemon start"),
            ),
            patch.object(self.h, "tui", side_effect=AssertionError("terminal forbidden")),
            patch.object(self.h, "wait_until", side_effect=lambda p, check, t: check()),
            patch.object(self.h, "codex_rollout", return_value=("active", None)),
            patch.object(self.h, "count_matches", side_effect=durable_prompt),
            patch.object(self.h, "codex_rename", side_effect=rename),
            patch.object(self.h, "codex_index_name", return_value=name),
        ):
            try:
                if combined:
                    outcome = self.api.new_worker_creation(
                        self.h,
                        "codex",
                        "first prompt",
                        model,
                        effort,
                        name=name,
                        cwd=str(self.root),
                        receipt_path=self.root / "creation.json",
                    )
                else:
                    outcome = self.h.codex_new("first prompt", name, model, effort, cwd="/work")
            except self.h.HarnessError as exc:
                outcome = exc
        return outcome, calls

    def catalog(self, *models, efforts=("medium",)):
        return {
            "data": [
                {
                    "model": model,
                    "supportedReasoningEfforts": [{"reasoningEffort": v} for v in efforts],
                }
                for model in models
            ],
            "nextCursor": None,
        }

    def test_family_creation_selects_numeric_latest_from_complete_target_catalog(self):
        for family in ("sol", "astra"):
            with self.subTest(family=family):
                page = self.catalog(
                    f"gpt-6.9-{family}",
                    f"gpt-6.10-{family}",
                    f"gpt-7-{family}",
                    family,
                    f"gpt-99-{family}-preview",
                    f"gpt-99.01-{family}",
                    f"gpt-９９-{family}",
                )
                page["nextCursor"] = "later"
                outcome, calls = self.create(
                    model=family, pages=[page, self.catalog(f"gpt-10.2-{family}")]
                )
                self.assertEqual(
                    [c[1] for c in calls if c[0] == "thread/start"],
                    [f"gpt-10.2-{family}"],
                    "family numeric catalog selection",
                )
        outcome, calls = self.create(
            model="sol", pages=[self.catalog("gpt-6.9-sol", "gpt-6.10-sol")]
        )
        self.assertEqual(
            [c[1] for c in calls if c[0] == "thread/start"],
            ["gpt-6.10-sol"],
            "family numeric catalog selection",
        )

    def test_full_model_creation_preserves_identifier_without_catalog_selection(self):
        for model in ("gpt-6.2-sol", "provider/custom-model", "gpt-99-sol-preview"):
            with self.subTest(model=model):
                outcome, calls = self.create(model=model)
                self.assertEqual(
                    (
                        outcome,
                        [c[1] for c in calls if c[0] == "thread/start"],
                        [c for c in calls if c[0] == "model/list"],
                    ),
                    (SID, [model], []),
                    "exact model creation without catalog prerequisite",
                )

    def test_family_resolution_failures_refuse_before_worker_creation(self):
        mixed = self.catalog("gpt-6-sol")
        mixed["data"] += self.catalog("gpt-7-sol", efforts=("low",))["data"]
        cases = [
            (self.catalog("gpt-7-astra", "sol"), "medium", "model-family-unavailable"),
            (self.catalog("gpt-7-sol", "gpt-7.0-sol"), "medium", "model-family-ambiguous"),
            (self.catalog("gpt-7-sol", "gpt-7-sol"), "medium", "model-family-ambiguous"),
            ({"data": [], "nextCursor": "again"}, "medium", "native-model-catalog-incomplete"),
            ({"data": "invalid"}, "medium", "native-model-catalog-invalid"),
            (self.catalog("gpt-7-sol", efforts=("low",)), "medium", "unsupported-effort"),
            (mixed, "medium", "unsupported-effort"),
            (TimeoutError(), "medium", "deadline-exceeded"),
            ("transport", "medium", "native-model-catalog-unavailable"),
            ("endpoint", "medium", "endpoint-changed"),
            ("approval", "medium", "native-input-required"),
        ]
        for page, effort, reason in cases:
            with self.subTest(reason=reason, page=str(page)):
                pages = (
                    [page, page] if isinstance(page, dict) and page.get("nextCursor") else [page]
                )
                outcome, calls = self.create(model="sol", effort=effort, pages=pages)
                self.assertEqual(
                    (
                        str(outcome),
                        getattr(outcome, "model_resolution_reason", None),
                        [c for c in calls if c[0] == "thread/start"],
                    ),
                    (reason, reason, []),
                    "family resolution refuses before creation",
                )

    def test_family_creation_attests_canonical_model_before_prompt(self):
        outcome, calls = self.create(
            model="sol",
            pages=[self.catalog("gpt-7-sol")],
            response={"thread": {"id": SID}, "model": "sol", "reasoningEffort": "medium"},
        )
        self.assertEqual(
            (
                "native-settings-mismatch" in str(outcome),
                getattr(outcome, "model_resolution_reason", None),
                [c for c in calls if c[0] == "turn/start"],
            ),
            (True, None, []),
            "canonical model attestation before prompt",
        )

    def test_combined_creation_preserves_preflight_reason_but_not_postlaunch_certainty(self):
        outcome, calls = self.create(model="sol", pages=[self.catalog()], combined=True)
        before = (
            outcome["status"],
            outcome["creation"],
            outcome["reason"],
            outcome["session_id"],
            [c for c in calls if c[0] == "thread/start"],
        )
        (self.root / "creation.json").unlink()
        outcome, _ = self.create(
            model="sol", pages=[self.catalog("gpt-7-sol")], combined=True, failure="prompt"
        )
        self.assertEqual(
            (before, (outcome["status"], outcome["creation"])),
            (
                ("unavailable", "not_started", "model-family-unavailable", None, []),
                ("uncertain", "created"),
            ),
            "combined receipt preserves preflight and postlaunch distinction",
        )

    def test_creation_uses_typed_rpc_with_explicit_settings_and_no_permission_fields(self):
        outcome, calls = self.create()
        self.assertEqual(outcome, SID)
        self.assertEqual(
            [c[0] for c in calls],
            ["open", "thread/start", "turn/start", "close", "durable-prompt", "rename"],
        )
        self.assertEqual(calls[-1], ("rename", SID, "fixture name"))

    def test_naming_waits_for_the_durable_prompt_and_reports_creation_on_failure(self):
        outcome, calls = self.create(durable=0)
        self.assertIsInstance(outcome, self.h.HarnessError)
        self.assertIn("does not show the initial prompt", str(outcome))
        self.assertNotIn("rename", [c[0] for c in calls])
        outcome, calls = self.create(failure="rename")
        self.assertIsInstance(outcome, self.h.HarnessError)
        self.assertIn("was created and prompted, but naming failed", str(outcome))
        self.assertIn("name change possible; do not replay", str(outcome))
        self.assertEqual([c[0] for c in calls].count("rename"), 1)
        self.assertEqual(calls[1], ("thread/start", "gpt-fixture", "medium", "/work"))
        self.assertEqual(calls[2], ("turn/start", SID, "first prompt", None))

    def test_settings_mismatch_refuses_before_any_user_input(self):
        for observed in ({"model": "other"}, {"reasoningEffort": "high"}):
            response = {
                "thread": {"id": SID},
                "model": "gpt-fixture",
                "reasoningEffort": "medium",
                **observed,
            }
            outcome, calls = self.create(response)
            self.assertIsInstance(outcome, self.h.HarnessError)
            self.assertIn("native-settings-mismatch", str(outcome))
            self.assertIn(SID, str(outcome))
            self.assertNotIn("turn/start", [c[0] for c in calls])

    def test_unusable_create_reply_still_reports_possible_creation(self):
        outcome, calls = self.create({"thread": {"id": "not-a-uuid"}})
        self.assertIsInstance(outcome, self.h.HarnessError)
        self.assertIn("creation possible; do not replay", str(outcome))
        self.assertNotIn("turn/start", [c[0] for c in calls])

    def test_lost_prompt_reply_is_possible_input_never_replayed(self):
        outcome, calls = self.create(failure="prompt")
        self.assertIsInstance(outcome, self.h.HarnessError)
        self.assertIn("input possible; do not replay", str(outcome))
        self.assertEqual([c[0] for c in calls].count("turn/start"), 1)
        self.assertNotIn("rename", [c[0] for c in calls])

    def test_proxy_thread_start_sends_only_model_effort_and_cwd(self):
        proxy = load_proxy()

        connection = proxy.CodexProxy.__new__(proxy.CodexProxy)
        connection.h = self.h
        connection.create_attempted = connection.create_started = False
        connection.proc = object()
        sent = []
        connection._request = lambda method, params, before_write=None: (
            before_write(),
            sent.append((method, params)),
            {"thread": {"id": SID}},
        )[2]
        connection._check_endpoint = lambda: None
        connection.start_thread("m", "low", "/w", before_send=lambda: None)
        self.assertEqual(
            sent,
            [
                (
                    "thread/start",
                    {"model": "m", "config": {"model_reasoning_effort": "low"}, "cwd": "/w"},
                )
            ],
        )
        with self.assertRaises(proxy.ProxyUnavailable):
            connection.start_thread("m", "low", "/w", before_send=lambda: None)


class SessionNamingTests(ApiCase):
    def codex_name(
        self,
        *,
        req=None,
        loaded=True,
        archived=False,
        current="before",
        observed_id=SID,
        missing_name=False,
        lost=False,
        mismatch=False,
        disposition_race=False,
        identity_race=False,
        cleanup_failure=False,
        setup_failure=False,
        loaded_samples=None,
        thread_samples=None,
    ):
        proxy = load_proxy()

        req = req or self.request("rename", vendor="codex", name="after", timeout_seconds=2)
        outer = self
        calls, writes = [], []

        class Native:
            endpoint_identity = ((1, 2), (3, 4))

            def __init__(self, h, budget, endpoint):
                outer.assertEqual(endpoint, req["target"]["endpoint"])
                self.name = current
                self.loaded_reads = 0
                self.thread_reads = 0

            def __enter__(self):
                if setup_failure:
                    raise proxy.ProxyUnavailable("setup-refused", False)
                return self

            def __exit__(self, *_):
                self.close()

            def close(self):
                calls.append(("close", {}))
                if cleanup_failure:
                    raise RuntimeError("synthetic cleanup failure")

            def request(self, method, params):
                calls.append((method, params))
                if method == "thread/loaded/list":
                    live = not loaded if writes and disposition_race else loaded
                    if loaded_samples is not None:
                        live = loaded_samples[min(self.loaded_reads, len(loaded_samples) - 1)]
                    self.loaded_reads += 1
                    return {"data": [SID] if live else [], "nextCursor": None}
                outer.assertEqual(method, "thread/read")
                outer.assertEqual(params, {"threadId": SID, "includeTurns": False})
                folder = "archived_sessions" if archived else "sessions"
                if writes and identity_race:
                    self.endpoint_identity = ((1, 99), (3, 4))
                thread = {
                    "id": observed_id,
                    "path": str(outer.root / "codex" / folder / ("rollout-" + SID + ".jsonl")),
                    "turns": [],
                }
                if not missing_name:
                    thread["name"] = self.name
                if thread_samples is not None:
                    thread.update(thread_samples[min(self.thread_reads, len(thread_samples) - 1)])
                self.thread_reads += 1
                return {"thread": thread}

            def set_name(self, sid, name, *, before_send):
                before_send()
                writes.append((sid, name))
                self.name = "unobserved" if mismatch else name
                if lost:
                    raise proxy.ProxyUnavailable("reply-lost", True)
                return {}

        module = fake_proxy_module(Native)
        with (
            patch.object(self.api.core, "_proxy_module", return_value=module),
            patch.object(
                self.api.core,
                "_codex_ensure_default_daemon",
                side_effect=AssertionError("daemon start"),
            ),
            patch.object(self.h, "tui", side_effect=AssertionError("attach")),
            patch.object(
                self.h, "codex_index_name", side_effect=AssertionError("index is not canonical")
            ),
        ):
            result = self.invoke(req)
        return result, calls, writes

    def test_exact_canonical_readback_and_literal_single_setter(self):
        desired = " worker 👩\u200d💻 e\u0301 "
        req = self.request("rename", vendor="codex", name=desired, timeout_seconds=2)
        result, calls, writes = self.codex_name(req=req)
        self.assertEqual(
            (result["status"], result["dispatch"], result["cleanup"]), ("ok", "possible", "ok")
        )
        data = result["data"]["rename"]
        self.assertEqual(writes, [(SID, desired)])
        self.assertEqual(data["before"]["observed_name"], "before")
        self.assertEqual(data["after"]["observed_name"], desired)
        self.assertEqual(data["after"]["source"], "native-thread-metadata")
        self.assertEqual(data["before"]["identity"], data["after"]["identity"])
        self.assertTrue(data["attempted"] and data["acknowledged"] and data["observed_match"])
        self.assertFalse(data["no_op"])
        self.assertEqual(result["evidence"], [])
        self.assertTrue(
            all(
                not row["attempted"]
                for key, row in result["data"]["lifecycle"].items()
                if key != "proxy"
            )
        )
        self.assertEqual({m for m, _ in calls}, {"thread/loaded/list", "thread/read", "close"})

    def test_unloaded_no_wake_and_archived_unarchive_or_observed_noop(self):
        for archived, same in ((False, False), (True, False), (True, True)):
            with (
                self.subTest(archived=archived, same=same),
                patch.object(
                    self.api.providers,
                    "_codex_unarchive",
                    side_effect=self.api.Unavailable("endpoint-unarchive-unqualified"),
                ) as unarchive,
            ):
                result, _, writes = self.codex_name(
                    loaded=False, archived=archived, current="after" if same else "before"
                )
                if archived and not same:
                    # An archived rename takes the shared unarchive route first; here its
                    # existing endpoint qualification refuses before any naming write.
                    unarchive.assert_called_once()
                    self.assertEqual(
                        (result["status"], result["dispatch"]), ("unavailable", "not_started")
                    )
                    self.assertEqual(result["reason"], "endpoint-unarchive-unqualified")
                    self.assertFalse(writes)
                else:
                    self.assertEqual(result["status"], "ok")
                    self.assertEqual(len(writes), 0 if same else 1)
                    self.assertFalse(result["data"]["rename"]["after"]["state"]["loaded"])
                    self.assertEqual(result["data"]["rename"]["no_op"], same)

    def test_identity_and_schema_refuse_before_mutating(self):
        for options, reason in (
            ({"observed_id": OTHER}, "native-identity-mismatch"),
            ({"missing_name": True}, "native-name-readback-unavailable"),
        ):
            with self.subTest(options=json.dumps(options, sort_keys=True)):
                result, _, writes = self.codex_name(**options)
                self.assertEqual(result["dispatch"], "not_started")
                self.assertEqual(result["reason"], reason)
                self.assertFalse(writes)

    def test_noop_observes_identity_twice_and_never_sends(self):
        result, calls, writes = self.codex_name(current="after")
        self.assertEqual((result["status"], result["dispatch"]), ("ok", "not_started"))
        self.assertTrue(result["data"]["rename"]["no_op"])
        self.assertEqual(sum(m == "thread/read" for m, _ in calls), 2)
        self.assertFalse(writes)

    def test_lost_reply_cleanup_and_post_write_races_never_replay(self):
        for options in (
            {"lost": True},
            {"cleanup_failure": True},
            {"disposition_race": True},
            {"loaded": False, "disposition_race": True},
            {"identity_race": True},
        ):
            with self.subTest(options=json.dumps(options, sort_keys=True)):
                result, _, writes = self.codex_name(**options)
                self.assertEqual((result["status"], result["dispatch"]), ("uncertain", "possible"))
                self.assertEqual(writes, [(SID, "after")])
                if options.get("cleanup_failure"):
                    self.assertEqual(result["cleanup"], "failed")

    def test_short_budget_refuses_and_ack_without_name_is_uncertain(self):
        req = self.request("rename", vendor="codex", name="after", timeout_seconds=0.1)
        result, _, writes = self.codex_name(req=req)
        self.assertEqual(result["reason"], "deadline-reserve-insufficient")
        self.assertEqual(result["dispatch"], "not_started")
        self.assertFalse(writes)
        req["timeout_seconds"] = 1.3
        result, _, writes = self.codex_name(req=req, mismatch=True)
        self.assertEqual((result["status"], result["dispatch"]), ("uncertain", "possible"))
        self.assertTrue(result["data"]["rename"]["acknowledged"])
        self.assertFalse(result["data"]["rename"]["observed_match"])
        self.assertEqual(len(writes), 1)

    def test_initial_disposition_race_prevents_setter_and_cleans_up(self):
        result, calls, writes = self.codex_name(loaded_samples=[True, False])
        self.assertEqual(
            (result["status"], result["dispatch"], result["reason"], result["cleanup"]),
            ("unavailable", "not_started", "native-disposition-changed", "ok"),
        )
        self.assertEqual(writes, [])
        self.assertEqual(calls[-1], ("close", {}))

    def test_codex_noop_reobserves_name_and_association(self):
        changed_path = str(self.root / "other" / ("rollout-" + SID + ".jsonl"))
        for options, reason in (
            ({"thread_samples": [{}, {"name": "changed"}]}, "native-name-raced"),
            (
                {"thread_samples": [{}, {"path": changed_path}]},
                "native-identity-or-disposition-changed",
            ),
            ({"loaded_samples": [True, True, True, False]}, "native-disposition-changed"),
        ):
            with self.subTest(reason=reason):
                result, _, writes = self.codex_name(current="after", **options)
                self.assertEqual(
                    (result["status"], result["dispatch"], result["reason"], result["cleanup"]),
                    ("unavailable", "not_started", reason, "ok"),
                )
                self.assertFalse(result["data"]["rename"]["no_op"])
                self.assertEqual(writes, [])

    def test_storage_binding_rejects_malformed_or_missing_paths_and_latches_changes(self):
        for native_path in (
            None,
            "",
            7,
            "relative/rollout-" + SID + ".jsonl",
            "/tmp/rollout-" + SID + "-other.jsonl",
            "/tmp/rollout-" + OTHER + ".jsonl",
            "/tmp/../tmp/rollout-" + SID + ".jsonl",
        ):
            with self.subTest(native_path=native_path):
                result, _, writes = self.codex_name(
                    loaded=False, thread_samples=[{"path": native_path}]
                )
                self.assertEqual(
                    (result["status"], result["dispatch"], result["reason"], result["cleanup"]),
                    ("unavailable", "not_started", "native-storage-association-unavailable", "ok"),
                )
                self.assertEqual(writes, [])
        result, _, writes = self.codex_name(thread_samples=[{"path": None}])
        self.assertEqual(result["status"], "ok")
        self.assertIsNone(result["data"]["rename"]["after"]["state"]["storage"])
        self.assertEqual(writes, [(SID, "after")])
        changed_path = str(self.root / "other" / ("rollout-" + SID + ".jsonl.zst"))
        result, _, writes = self.codex_name(thread_samples=[{}, {"path": changed_path}])
        self.assertEqual(
            (result["status"], result["dispatch"], result["reason"], result["cleanup"]),
            ("uncertain", "possible", "native-identity-or-disposition-changed", "ok"),
        )
        self.assertFalse(result["data"]["rename"]["association_preserved"])
        self.assertEqual(writes, [(SID, "after")])

    def test_reply_budget_retains_complete_name_evidence_or_refuses_before_write(self):
        desired, current = "💻" * 200, "🚀" * 200
        req = self.request(
            "rename",
            vendor="codex",
            name=desired,
            correlation="📦" * 200,
            timeout_seconds=2,
            max_bytes=8192,
        )
        result, _, writes = self.codex_name(req=req, current=current)
        self.assertEqual((result["status"], result["dispatch"]), ("ok", "possible"))
        self.assertLessEqual(self.api.core._encoded(result) + 1, req["max_bytes"])
        self.assertFalse(result["truncated"])
        data = result["data"]["rename"]
        self.assertEqual(
            (
                data["requested_name"],
                data["before"]["observed_name"],
                data["after"]["observed_name"],
            ),
            (desired, current, desired),
        )
        self.assertEqual(data["before"]["identity"], data["after"]["identity"])
        self.assertTrue(data["attempted"] and data["acknowledged"] and data["observed_match"])
        self.assertEqual(result["data"]["lifecycle"]["proxy"]["outcome"], "succeeded")
        self.assertEqual(writes, [(SID, desired)])
        req["target"]["endpoint"] = "unix:///" + "e" * 3000
        result, _, writes = self.codex_name(req=req, current=current)
        self.assertEqual(
            (result["status"], result["dispatch"], result["reason"], result["cleanup"]),
            ("unavailable", "not_started", "rename-response-budget-insufficient", "ok"),
        )
        self.assertEqual(writes, [])
        self.assertLessEqual(self.api.core._encoded(result) + 1, req["max_bytes"])

    def test_oversized_post_mutation_projection_never_reports_synchronized_success(self):
        original = self.api.providers._rename

        def oversized(request, h, budget, result):
            original(request, h, budget, result)
            self.assertEqual(result["dispatch"], "possible")
            self.assertTrue(result["data"]["rename"]["observed_match"])
            result["data"]["rename"]["after"]["source"] = "oversized-projection" * 1000

        req = self.request(
            "rename", vendor="codex", name="after", timeout_seconds=2, max_bytes=8192
        )
        with patch.object(self.api.providers, "_rename", side_effect=oversized):
            result, _, writes = self.codex_name(req=req)
        self.assertEqual(
            (result["status"], result["dispatch"], result["reason"], result["cleanup"]),
            ("uncertain", "possible", "response-limit", "ok"),
        )
        self.assertTrue(result["truncated"])
        self.assertLessEqual(self.api.core._encoded(result) + 1, req["max_bytes"])
        self.assertEqual(writes, [(SID, "after")])

    def test_proxy_setup_failure_reports_failed_lifecycle_before_mutation(self):
        result, calls, writes = self.codex_name(setup_failure=True)
        self.assertEqual(
            (result["status"], result["dispatch"], result["cleanup"], result["reason"]),
            ("unavailable", "not_started", "ok", "setup-refused"),
        )
        self.assertEqual(result["data"]["lifecycle"]["proxy"]["outcome"], "failed")
        self.assertEqual((calls, writes), ([("close", {})], []))

    def test_oversized_before_mutation_projection_remains_not_started(self):
        original = self.api.providers._rename

        def oversized(request, h, budget, result):
            original(request, h, budget, result)
            self.assertEqual(result["dispatch"], "not_started")
            result["data"]["rename"]["before"]["source"] = "oversized-projection" * 1000

        req = self.request(
            "rename", vendor="codex", name="after", timeout_seconds=2, max_bytes=8192
        )
        with patch.object(self.api.providers, "_rename", side_effect=oversized):
            result, _, writes = self.codex_name(req=req, current="after")
        self.assertEqual(
            (result["status"], result["dispatch"], result["reason"], result["cleanup"]),
            ("unavailable", "not_started", "response-limit", "ok"),
        )
        self.assertTrue(result["truncated"])
        self.assertLessEqual(self.api.core._encoded(result) + 1, req["max_bytes"])
        self.assertEqual(writes, [])

    def test_claude_present_unusable_name_is_not_reported_as_absent(self):
        row = {
            "sessionId": SID,
            "id": "native-short",
            "kind": "background",
            "startedAt": 100,
            "state": "done",
        }
        for name in (7, "x" * 201, "\ud800"):
            with self.subTest(name=repr(name)):
                self.roster.write_text(json.dumps([{**row, "name": name}]))
                renamed = self.invoke(self.request("rename", name="different"))
                self.assertEqual(
                    (renamed["status"], renamed["dispatch"], renamed["reason"]),
                    ("unavailable", "not_started", "native-name-invalid"),
                )
                observed = self.invoke(self.request("observe"))
                self.assertEqual(observed["data"].get("name_reason"), "native-name-invalid")
                self.assertTrue(observed["partial"])
                self.assertIsNone(observed["data"]["name"])
                self.assertFalse(observed["data"]["name_observed"])
        self.assert_no_mutation()

    def test_claude_activity_transition_preserves_same_job_noop(self):
        row = {
            "sessionId": SID,
            "id": "native-short",
            "kind": "background",
            "startedAt": 100,
            "pid": 123,
            "state": "working",
            "name": "same",
        }
        with patch.object(
            self.api.core, "_roster", side_effect=[[row], [{**row, "state": "idle"}]]
        ):
            result = self.invoke(self.request("rename", name="same"))
        self.assertEqual(
            (result["status"], result["dispatch"], result["reason"]),
            ("ok", "not_started", "native-name-already-matched"),
        )
        data = result["data"]["rename"]
        self.assertTrue(data["no_op"] and data["association_preserved"])
        self.assertEqual(data["before"]["identity"], data["after"]["identity"])
        self.assertEqual(data["after"]["state"]["native_state"], "idle")
        self.assertEqual(self.native_calls(), [])

    def test_strict_fields_and_utf8_name_bounds_precede_vendor(self):
        for bad in (
            None,
            False,
            1,
            "",
            "  ",
            "x" * 201,
            "x\n",
            "x\x7f",
            "x\u0085",
            "x\u2028",
            "x\u2029",
            "x\ud800",
        ):
            with self.subTest(bad=repr(bad)):
                result = self.invoke(self.request("rename", name=bad))
                self.assertEqual((result["status"], result["dispatch"]), ("invalid", "not_started"))
        for fields in (
            {"allow_wake": True},
            {"model": "x"},
            {"prompt": "x"},
            {"max_bytes": 1024},
            {"limit": 1},
        ):
            with self.subTest(fields=json.dumps(fields, sort_keys=True)):
                result = self.invoke(self.request("rename", name="after", **fields))
                self.assertEqual(result["status"], "invalid")
        for vendor, fields in (
            ("codex", {"allow_interactive": True}),
            ("codex", {"allow_interactive": False}),
            ("claude", {"allow_interactive": 1}),
        ):
            with self.subTest(vendor=vendor, fields=json.dumps(fields, sort_keys=True)):
                result = self.invoke(self.request("rename", vendor=vendor, name="after", **fields))
                self.assertEqual((result["status"], result["dispatch"]), ("invalid", "not_started"))
        result = self.invoke(self.request("observe", name="irrelevant"))
        self.assertEqual((result["status"], result["dispatch"]), ("invalid", "not_started"))
        self.assertFalse(self.native_calls())

    def test_claude_same_name_noop_never_wakes_and_mutation_needs_interactive_consent(self):
        row = {
            "sessionId": SID,
            "id": SID[:8],
            "kind": "background",
            "startedAt": 100,
            "state": "done",
            "name": "same",
        }
        self.roster.write_text(json.dumps([row]))
        with patch.object(self.h, "claude_attach", side_effect=AssertionError("attach forbidden")):
            result = self.invoke(self.request("rename", name="same"))
            self.assertEqual((result["status"], result["dispatch"]), ("ok", "not_started"))
            self.assertTrue(result["data"]["rename"]["no_op"])
            self.assertEqual(result["data"]["rename"]["after"]["identity"]["pid"], None)
            result = self.invoke(self.request("rename", name="different"))
            self.assertEqual(result["reason"], "interactive-control-not-allowed")
            self.assertEqual(result["dispatch"], "not_started")
        self.assert_no_mutation()

    def test_claude_rename_revives_through_the_shared_path_and_reads_the_roster_back(self):
        self.records("claude", [])
        stopped = {
            "sessionId": SID,
            "id": SID[:8],
            "kind": "background",
            "startedAt": 100,
            "state": "done",
            "name": "old",
        }
        live = {**stopped, "pid": 456, "startedAt": 200, "state": "working", "status": "idle"}
        after = self.root / "after-respawn.json"
        after.write_text(json.dumps([live]))
        self.roster.write_text(json.dumps([stopped]))
        typed = []

        def paste(p, text, **kwargs):
            typed.append(text)
            self.roster.write_text(json.dumps([{**live, "name": "new"}]))

        with (
            patch.dict(os.environ, {"HARNESS_TEST_ROSTER_AFTER_RESPAWN": str(after)}),
            patch.object(self.h, "claude_attach", return_value=(object(), self.h.Capture())),
            patch.object(self.h, "paste", side_effect=paste),
            patch.object(self.h, "detach_claude", return_value=True),
            patch.object(self.h, "close_tui"),
        ):
            result = self.invoke(
                self.request("rename", name="new", allow_interactive=True, timeout_seconds=10)
            )
        rename = result["data"]["rename"]
        self.assertEqual((result["status"], result["reason"]), ("ok", "native-name-observed"))
        self.assertEqual(typed, ["/rename new"])
        self.assertTrue(rename["observed_match"] and rename["association_preserved"])
        self.assertEqual(result["data"]["lifecycle"]["revive"]["method"], "respawn")
        self.assertEqual(self.native_calls().count(["respawn", SID[:8]]), 1)

    def test_claude_noop_reobserves_custody_name_and_unique_uuid_without_attach(self):
        row = {
            "sessionId": SID,
            "id": "native-short",
            "kind": "background",
            "startedAt": 100,
            "state": "done",
            "name": "same",
        }
        for after, reason in (
            ([{**row, "name": "changed"}], "native-name-raced"),
            ([{**row, "name": None}], "native-name-raced"),
            ([{**row, "startedAt": 101}], "native-identity-or-disposition-changed"),
            ([{**row, "pid": 123}], "native-identity-or-disposition-changed"),
            ([row, row], "ambiguous-native-identity"),
            ([], "unknown-session"),
        ):
            with (
                self.subTest(after=after),
                patch.object(self.api.core, "_roster", side_effect=[[row], after]) as roster,
                patch.object(
                    self.h, "claude_attach", side_effect=AssertionError("attach forbidden")
                ),
            ):
                result = self.invoke(self.request("rename", name="same"))
                self.assertEqual(
                    (result["status"], result["dispatch"], result["reason"], result["cleanup"]),
                    ("unavailable", "not_started", reason, "not_needed"),
                )
                self.assertFalse(result["data"]["rename"]["no_op"])
                self.assertFalse(result["data"]["rename"]["attempted"])
                self.assertEqual(roster.call_count, 2)
        self.assertEqual(self.native_calls(), [])

    def test_observe_name_is_canonical_or_explicitly_unknown(self):
        req = self.request("observe", vendor="codex")
        result, _, writes = self.codex_name(req=req)
        self.assertEqual(result["data"]["name"], "before")
        self.assertEqual(result["data"]["name_source"], "native-thread-metadata")
        self.assertTrue(result["data"]["name_observed"])
        self.assertFalse(writes)
        result, _, _ = self.codex_name(req=req, missing_name=True)
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["partial"])
        self.assertFalse(result["data"]["name_observed"])
        self.assertIsNone(result["data"]["name"])
        self.assertEqual(result["data"]["name_reason"], "native-name-readback-unavailable")


class CodexDaemonEnsureTests(ApiCase):
    def setup_daemon(self, *, start_exit=0, wrong_socket=False, delay=0, installed=True):
        root = Path(tempfile.mkdtemp(dir="/tmp", prefix="")).resolve()
        self.addCleanup(shutil.rmtree, root)
        home = root / "codex"
        path = home / "app-server-control/app-server-control.sock"
        protected = root / f"codex-daemon-{os.geteuid()}" / hashlib.sha256(bytes(path)).hexdigest()
        journal = root / "calls"
        fake = home / "packages/app-server-daemon/current/bin/codex" if installed else root / "cli"
        fake.parent.mkdir(parents=True, exist_ok=True)
        fake.write_text(
            f"#!{sys.executable}\n"
            "import json, socket, sys, time\n"
            "from pathlib import Path\n"
            f"with open({str(journal)!r}, 'a') as out: out.write(sys.argv[-1] + '\\n')\n"
            f"path = Path({str(path)!r})\n"
            f"protected = Path({str(protected)!r})\n"
            "if sys.argv[1:] == ['app-server', 'daemon', 'start']:\n"
            f"    time.sleep({delay!r})\n"
            f"    if {start_exit!r}: sys.exit({start_exit!r})\n"
            "    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)\n"
            "    protected.parent.mkdir(mode=0o700, exist_ok=True)\n"
            "    path.unlink(missing_ok=True)\n"
            "    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:\n"
            "        sock.bind(str(protected))\n"
            "    path.symlink_to(protected)\n"
            "    path.with_suffix('.ready').touch()\n"
            "    status = 'started'\n"
            "elif sys.argv[1:] == ['app-server', 'daemon', 'version'] and path.with_suffix('.ready').exists():\n"
            "    status = 'running'\n"
            "else: sys.exit(2)\n"
            f"print(json.dumps(dict(status=status, backend='pid', socketPath={str(root / 'wrong.sock' if wrong_socket else path)!r})))\n"
        )
        fake.chmod(0o755)
        env = patch.dict(
            os.environ,
            {
                "CODEX_HOME": str(home),
                "HARNESS_CODEX_BIN": str(fake),
                "HARNESS_STATE_DIR": str(root / "locks"),
            },
        )
        env.start()
        self.addCleanup(env.stop)
        socket_root = patch.object(self.api.core, "_CODEX_SOCKET_ROOT", root)
        socket_root.start()
        self.addCleanup(socket_root.stop)
        return (
            "unix://" + str(path),
            path,
            lambda: journal.read_text().splitlines() if journal.exists() else [],
        )

    def ensure(self, endpoint, **fields):
        return self.invoke(
            {
                "protocol": "harness.v1",
                "operation": "daemon_ensure",
                "target": {"vendor": "codex", "endpoint": endpoint},
                **fields,
            }
        )

    def request(self, operation, endpoint, **fields):
        return self.invoke(
            {
                "protocol": "harness.v1",
                "operation": operation,
                "target": {"vendor": "codex", "session_id": SID, "endpoint": endpoint},
                **fields,
            }
        )

    def test_concurrent_cold_default_then_warm_uses_one_start(self):
        from concurrent.futures import ThreadPoolExecutor

        endpoint, _, calls = self.setup_daemon(delay=0.25)
        project = Path(__file__).resolve().parents[1]
        isolated_rpc = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import harness_core, harness_library
harness_core._CODEX_SOCKET_ROOT = Path(sys.argv[2])
result = harness_library.execute(json.loads(sys.stdin.read()))
sys.stdout.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\\n")
raise SystemExit(2 if result["status"] == "invalid" else 0)
"""
        request = json.dumps(
            {
                "protocol": "harness.v1",
                "operation": "daemon_ensure",
                "timeout_seconds": 5,
                "target": {"vendor": "codex", "endpoint": endpoint},
            }
        )

        def ensure_independently():
            return json.loads(
                subprocess.check_output(
                    [
                        sys.executable,
                        "-c",
                        isolated_rpc,
                        str(project),
                        str(self.api.core._CODEX_SOCKET_ROOT),
                    ],
                    input=request,
                    text=True,
                    timeout=7,
                )
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(ensure_independently) for _ in range(2)]
            results = [future.result(timeout=8) for future in futures]
        self.assertEqual(
            [row["status"] for row in results],
            ["ok", "ok"],
            f"COLD_START_DUPLICATED: {results!r} {calls()!r}",
        )
        self.assertEqual(
            sorted(row["data"]["started"] for row in results),
            [False, True],
            "COLD_START_DUPLICATED",
        )
        self.assertEqual(self.ensure(endpoint)["reason"], "daemon-already-running")
        self.assertEqual(calls(), ["start", "version", "version", "version"])

    def test_lock_wait_obeys_caller_deadline(self):
        endpoint, _, calls = self.setup_daemon()
        with self.h._lock_module().namespace_lock("codex-daemon", self.h.codex_home()):
            result = self.ensure(endpoint, timeout_seconds=0.15)
        self.assertEqual(
            (result["status"], result["dispatch"], result["reason"]),
            ("unavailable", "not_started", "deadline-exceeded"),
            "COLD_LOCK_DEADLINE_LOST",
        )
        self.assertEqual(calls(), [])

    def test_cli_worker_launch_starts_before_creating_one_thread(self):
        _, _, calls = self.setup_daemon()
        proxy = self.api.core._real_proxy_module()
        created = []

        def on_open(h, budget, endpoint):
            proxy._endpoint_identity(proxy.validate_endpoint(endpoint))

        def on_start(model, effort, cwd, *, before_send):
            before_send()
            self.assertEqual(calls(), ["start", "version"])
            created.append(cwd)
            return {"thread": {"id": SID}, "model": model, "reasoningEffort": effort}

        module = fake_proxy_module(
            on_open=on_open, on_start=on_start, on_submit=lambda *a, **kw: {}
        )
        with (
            patch.object(self.api.core, "_proxy_module", return_value=module),
            patch.object(self.h, "_local_api_module", return_value=self.api),
            patch.object(self.h, "count_matches", return_value=1),
        ):
            sid = self.h.codex_new("hello", None, "gpt-6.2-sol", "high", cwd=str(self.root))
        self.assertEqual(sid, SID)
        self.assertEqual(created, [str(self.root)])

    def test_cold_delivery_resumes_saved_thread_and_never_retries_possible_input(self):
        endpoint, socket_path, calls = self.setup_daemon()
        proxy = self.api.core._real_proxy_module()
        sessions = self.h.codex_home() / "sessions"
        sessions.mkdir()
        rollout = sessions / f"rollout-test-{SID}.jsonl"
        rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": SID}}) + "\n")
        resumed, sends = [], []

        def on_open(h, budget, endpoint):
            proxy._endpoint_identity(proxy.validate_endpoint(endpoint))
            if not socket_path.with_suffix(".ready").exists():
                raise proxy.ProxyUnavailable("proxy-closed")

        def on_request(method, params):
            if method == "thread/loaded/list":
                return {"data": resumed[:], "nextCursor": None}
            if method == "thread/read":
                return {"thread": {"id": SID, "status": {"type": "idle"}, "turns": []}}
            raise AssertionError(method)

        def on_resume(sid):
            resumed.append(sid)
            return {"thread": {"id": sid}}

        def on_submit(sid, prompt, *, expected_turn_id, client_message_id, before_send):
            before_send()
            sends.append((sid, prompt))
            raise proxy.ProxyUnavailable("proxy-closed", may_have_sent=True)

        socket_path.parent.mkdir(mode=0o700)
        protected = (
            self.api.core._CODEX_SOCKET_ROOT
            / f"codex-daemon-{os.geteuid()}"
            / hashlib.sha256(bytes(socket_path)).hexdigest()
        )
        socket_path.symlink_to(protected)
        module = fake_proxy_module(
            on_open=on_open, on_request=on_request, on_resume=on_resume, on_submit=on_submit
        )
        with (
            patch.object(self.api.core, "_proxy_module", return_value=module),
            patch.object(self.api.providers, "_codex_refuse_active_elsewhere") as guard,
        ):
            result = self.request("deliver", endpoint, prompt="single input", timeout_seconds=5)
        self.assertIsNotNone(guard.call_args, "COLD_DELIVERY_NEVER_RESUMED")
        self.assertEqual(guard.call_args.args[0], rollout)
        self.assertEqual((result["status"], result["dispatch"]), ("uncertain", "possible"))
        self.assertEqual(
            result["data"]["daemon_start"], {"attempted": True, "outcome": "confirmed"}
        )
        self.assertEqual(resumed, [SID])
        self.assertEqual(sends, [(SID, "single input")])
        self.assertEqual(calls(), ["start", "version"])

    def test_unverified_start_and_uninstalled_daemon_fail_before_input(self):
        for options, reason, expected_calls in (
            ({"wrong_socket": True}, "daemon-start-unverified", ["start"]),
            ({"start_exit": 2}, "daemon-start-unverified", ["start"]),
            ({"installed": False}, "daemon-installation-unavailable", []),
        ):
            with self.subTest(options=options):
                endpoint, _, calls = self.setup_daemon(**options)
                result = self.request("deliver", endpoint, prompt="untouched", timeout_seconds=5)
                self.assertEqual(
                    (result["status"], result["dispatch"], result["reason"]),
                    ("unavailable", "not_started", reason),
                    "UNQUALIFIED_START_RESULT_ACCEPTED",
                )
                self.assertEqual(calls(), expected_calls)

    def test_custom_observation_and_retained_features_refuse_without_start(self):
        endpoint, path, calls = self.setup_daemon()
        custom = "unix://" + str(path.with_name("custom.sock"))
        self.assertEqual(self.ensure(custom)["reason"], "daemon-endpoint-unqualified")
        self.assertEqual(
            self.request("deliver", custom, prompt="untouched")["reason"], "endpoint-unavailable"
        )
        for operation, fields in (
            ("observe", {}),
            ("trace", {}),
            ("activity", {}),
            ("snapshot", {"allow_attach": True}),
            ("compact_status", {"compaction": {"turn_id": "t", "item_id": "i"}}),
            ("reconcile", {"prompt": "untouched"}),
        ):
            self.assertNotEqual(self.request(operation, endpoint, **fields)["status"], "invalid")
        settings = Path(os.environ["CODEX_HOME"]) / "app-server-daemon/settings.json"
        settings.parent.mkdir(mode=0o700)
        saved = '{"featureOverrides": {"example": true}}'
        settings.write_text(saved)
        self.assertEqual(self.ensure(endpoint)["reason"], "daemon-settings-unavailable")
        self.assertEqual(settings.read_text(), saved)
        path.parent.mkdir(mode=0o700)
        path.symlink_to(path.with_name("unrelated.sock"))
        self.assertEqual(
            self.ensure(endpoint)["reason"],
            "daemon-endpoint-unqualified",
            "CUSTOM_PUBLICATION_ACCEPTED",
        )
        self.assertEqual(calls(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
