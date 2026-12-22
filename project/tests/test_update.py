"""Offline update boundaries. Rejecting fake providers; no installed app/service use."""

from _support import PROJECT, load_api, load_cli, load_harness
import io
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

FAKE = r"""import json, os, sys, time
from pathlib import Path
args=sys.argv[1:]
with open(os.environ['UPDATE_CALLS'], 'a') as f: f.write(json.dumps(args)+'\n')
p=Path(os.environ['UPDATE_STATE']); s=json.loads(p.read_text())
if args == ['--version']:
    print('codex-cli '+s['cli']); sys.exit()
if args in (['update','--help'], ['app-server','daemon','update','--help']):
    print('Usage: fake '+ ' '.join(args[:-1])+' [OPTIONS]'); sys.exit()
if args == ['app-server','daemon','version']:
    print(json.dumps({'status':s['state'], 'managedCodexVersion':s['daemon'],
      'appServerVersion':s['running'], 'managedCodexPath':str(p.parent/'managed/codex'),
      'socketPath':str(p.parent/'daemon.sock')})); sys.exit()
if args == ['update']:
    s['cli']='2.0.0'; s['updater_pid']=os.getpid(); p.write_text(json.dumps(s))
    mode=s.get('mode')
    if mode=='nonzero': sys.exit(3)
    if mode=='hang': time.sleep(60)
    if mode=='output': print('x'*300000)
    print('native update completed'); sys.exit()
if args == ['app-server','daemon','update']:
    old=s['daemon']; s['daemon']='2.0.0'
    if s['state']=='running': s['running']='2.0.0'
    if s.get('bad_restore')=='stopped': s['state']='notRunning'; s['running']=None
    if s.get('bad_restore')=='version': s['running']='1.0.0'
    p.write_text(json.dumps(s))
    print(json.dumps({'status':'noUpdate' if old==s['daemon'] else 'updated',
      'installedVersion':s['daemon'], 'runningVersion':s['running'],
      'managedCodexPath':str(p.parent/'managed/codex'), 'message':'not reflected'})); sys.exit()
print('FAKE REFUSED',file=sys.stderr); sys.exit(97)
"""


class UpdateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.h = load_harness()
        cls.cli = load_cli()
        cls.api = load_api()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.calls = self.root / "calls.jsonl"
        self.state = self.root / "state.json"
        self.write_state()
        binary = self.root / ".local/share/claude/versions/1.0.0"
        binary.parent.mkdir(parents=True)
        binary.write_text("#!" + sys.executable + "\n" + FAKE)
        binary.chmod(0o755)
        launcher = self.root / "bin/codex"
        launcher.parent.mkdir()
        launcher.symlink_to(binary)
        self.launcher = launcher
        self.env = patch.dict(
            os.environ,
            {
                "HOME": str(self.root),
                "CODEX_HOME": str(self.root / "codex"),
                "CLAUDE_CONFIG_DIR": str(self.root / "claude"),
                "HARNESS_STATE_DIR": str(self.root / "locks"),
                "HARNESS_CODEX_BIN": str(launcher),
                "HARNESS_CLAUDE_BIN": str(launcher),
                "UPDATE_CALLS": str(self.calls),
                "UPDATE_STATE": str(self.state),
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.platform = patch.object(self.api.sys, "platform", "darwin")
        self.platform.start()
        self.addCleanup(self.platform.stop)

    def write_state(self, **changes):
        self.state.write_text(
            json.dumps(
                {
                    "cli": "1.0.0",
                    "daemon": "1.0.0",
                    "running": "1.0.0",
                    "state": "running",
                    **changes,
                }
            )
        )

    def log(self):
        return (
            [json.loads(line) for line in self.calls.read_text().splitlines()]
            if self.calls.exists()
            else []
        )

    def request(self, **changes):
        return {
            "protocol": "harness.v1",
            "operation": "update",
            "target": {"vendor": "codex"},
            "timeout_seconds": 8,
            **changes,
        }

    def invoke(self, **changes):
        return self.api.handle_request(self.request(**changes), self.h)

    def app(self, name="Codex", version="1.0.0", bundle="com.openai.codex"):
        app = self.root / (name + ".app")
        info = app / "Contents/Info.plist"
        info.parent.mkdir(parents=True, exist_ok=True)
        info.write_bytes(
            plistlib.dumps({"CFBundleIdentifier": bundle, "CFBundleShortVersionString": version})
        )
        return app

    def test_dry_run_and_invalid_selection_never_mutate(self):
        result = self.invoke(dry_run=True)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["dispatch"], "not_started", "DRY RUN INVOKED UPDATER")
        self.assertNotIn(["update"], self.log(), "DRY RUN INVOKED UPDATER")
        self.assertFalse((self.root / "locks").exists(), "DRY RUN CREATED MUTATION LOCK")
        for invalid in (
            {"dry_run": 1},
            {"components": []},
            {"components": ["cli", "cli"]},
            {"target": {}},
            {"target": {"vendor": "codex", "session_id": "ignored"}},
            {"app_path": "/tmp/Other.app"},
            {"desktop_method": "native-menu"},
            {"components": ["desktop"]},
            {"components": ["cli", "desktop"]},
            {"command": "anything"},
        ):
            with self.subTest(shape=str(invalid)):
                before = self.log()
                self.assertEqual(
                    self.invoke(**invalid)["status"], "invalid", "REMOVED UPDATE INPUT ACCEPTED"
                )
                self.assertEqual(self.log(), before, "INVALID UPDATE REACHED PROVIDER")
        mixed = self.invoke(target={"vendor": "claude"}, components=["cli", "daemon"])
        self.assertEqual(mixed["status"], "unavailable")
        self.assertNotIn(["update"], self.log(), "MIXED UNSUPPORTED SELECTION MUTATED")

    def test_cli_all_selects_independent_components(self):
        for vendor, expected in (
            ("claude", ["cli"]),
            ("codex", ["cli", "daemon"]),
        ):
            _, action, args = self.cli.parse_cli(["update", vendor, "--all", "--dry-run"])
            with (
                patch.object(self.api, "handle_request", return_value={"status": "ok"}) as handle,
                patch("sys.stdout", new_callable=io.StringIO),
            ):
                code = self.cli._cli_update(vendor, args)
            self.assertEqual(action, "update")
            self.assertEqual(code, 0)
            self.assertEqual(
                handle.call_args.args[0]["components"],
                expected,
                "ALL MUST SELECT INDEPENDENT COMPONENTS",
            )
        with self.assertRaises(self.h.HarnessError):
            self.cli.parse_cli(["update"])
        with patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit):
            self.cli.parse_cli(["update", "codex", "--all", "--component", "cli"])

    def test_native_updates_order_and_versions(self):
        result = self.invoke(components=["daemon", "cli"])
        self.assertEqual(result["status"], "ok", result)
        mutations = [c for c in self.log() if c in (["update"], ["app-server", "daemon", "update"])]
        self.assertEqual(
            mutations,
            [["update"], ["app-server", "daemon", "update"]],
            "UPDATE ORDER OR ONCE CONTRACT",
        )
        rows = result["data"]["update"]["rows"]
        self.assertEqual(
            [r["before"]["installed_version"] for r in rows], ["codex-cli 1.0.0", "1.0.0"]
        )
        self.assertEqual(
            [r["after"]["installed_version"] for r in rows], ["codex-cli 2.0.0", "2.0.0"]
        )
        self.assertEqual(rows[1]["restoration"], "native-service-state-and-version-verified")
        self.assertIsNone(rows[0]["after"]["running_version"], "INSTALLED IS NOT RUNNING VERSION")
        again = self.invoke(components=["cli", "daemon"])
        self.assertEqual(again["status"], "ok", again)
        self.assertTrue(
            all(r["version_change"] == "unchanged" for r in again["data"]["update"]["rows"])
        )

    def test_possible_failure_stops_later_components(self):
        for mode in ("nonzero", "output", "hang"):
            with self.subTest(mode=mode):
                self.write_state(mode=mode)
                self.calls.unlink(missing_ok=True)
                result = self.invoke(
                    components=["cli", "daemon"], timeout_seconds=1 if mode == "hang" else 8
                )
                self.assertEqual(result["status"], "uncertain", result)
                self.assertEqual(result["dispatch"], "possible")
                self.assertEqual(
                    result["data"]["update"]["rows"][0]["restoration"],
                    "unverified",
                    "FAILED UPDATE RESTORATION WAS REASSURING",
                )
                self.assertEqual(self.log().count(["update"]), 1, "UNCERTAIN UPDATE REPLAYED")
                self.assertNotIn(
                    ["app-server", "daemon", "update"],
                    self.log(),
                    "CONTINUED AFTER POSSIBLE UPDATE FAILURE",
                )
                self.assertTrue(result["data"]["update"]["rows"][0]["attempted"])
                pid = json.loads(self.state.read_text())["updater_pid"]
                with self.assertRaises(ProcessLookupError, msg="OWNED UPDATER SURVIVED CLEANUP"):
                    os.kill(pid, 0)

    def test_daemon_restoration_preserves_disposition(self):
        self.write_state(state="notRunning", running=None)
        stopped = self.invoke(components=["daemon"])
        self.assertEqual(stopped["status"], "ok", stopped)
        self.assertIsNone(stopped["data"]["update"]["rows"][0]["after"]["running_version"])
        for fault in ("stopped", "version"):
            self.write_state(bad_restore=fault)
            result = self.invoke(components=["daemon"])
            self.assertEqual(
                result["status"], "uncertain", "DAEMON RESTORATION FALSE SUCCESS: " + str(result)
            )
            self.assertEqual(result["reason"], "daemon-restoration-unverified")

    def test_provider_lock_excludes_other_namespace(self):
        locks = self.h._lock_module()
        with (
            locks.provider_update_lock("codex"),
            patch.dict(os.environ, {"CODEX_HOME": str(self.root / "other")}),
        ):
            result = self.invoke()
        self.assertEqual(result["status"], "unavailable", "GLOBAL UPDATE LOCK BYPASSED")
        self.assertEqual(self.log(), [], "LOCK REFUSAL CALLED PROVIDER")
        self.assertEqual(
            result["reason"], "update-in-progress", "UPDATE LOCK MISREPORTED AS SESSION"
        )

    def test_desktop_inventory_keeps_both_bundles(self):
        apps = self.root / "Applications"
        apps.mkdir()
        first = self.app()
        second = self.app("ChatGPT", "2.0.0")
        first, second = first.rename(apps / first.name), second.rename(apps / second.name)
        real_path = Path

        def local_path(value):
            return self.root / "system-apps" if str(value) == "/Applications" else real_path(value)

        with patch.object(self.api.maintenance, "Path", side_effect=local_path) as paths:
            paths.home.return_value = self.root
            inventory = self.api.maintenance._installed_desktop("codex")
            self.assertEqual(
                {entry["version"] for entry in inventory["bundles"] if "version" in entry},
                {"1.0.0", "2.0.0"},
                "OPENAI BUNDLE INVENTORY COLLAPSED",
            )
            self.assertEqual(inventory["reason"], "app-version-unverified")

    def test_exited_updater_does_not_signal_surviving_service(self):
        go = self.root / "descendant-go"
        finished = self.root / "descendant-finished"
        child_code = (
            "import time,pathlib; go=pathlib.Path("
            + repr(str(go))
            + "); end=time.monotonic()+4\n"
            + "while not go.exists() and time.monotonic()<end: time.sleep(0.01)\n"
            + "pathlib.Path("
            + repr(str(finished))
            + ").write_text('done')"
        )
        leader_code = (
            "import subprocess,sys; subprocess.Popen([sys.executable,'-c',"
            + repr(child_code)
            + "])"
        )
        child = self.api.maintenance._update_child(
            [sys.executable, "-c", leader_code], self.api.Budget(0.35)
        )
        # Signal the surviving descendant only after _update_child returned and
        # its cleanup window elapsed. A group signal would kill it before it sees go.
        go.write_text("go")
        end = time.monotonic() + 2
        while not finished.exists() and time.monotonic() < end:
            time.sleep(0.01)
        self.assertTrue(finished.exists(), "UPDATER SIGNALLED SURVIVING SERVICE")
        self.assertEqual(child["exit_code"], 0)
        self.assertIsNotNone(child["reason"], "SURVIVING DESCENDANT FALSE SUCCESS")
        self.assertEqual(child["cleanup"], "unknown")

    def test_updater_context_belongs_to_selected_launcher(self):
        hints = (
            "CODEX_MANAGED_BY_VITE_PLUS",
            "CODEX_MANAGED_BY_PNPM",
            "CODEX_MANAGED_BY_NPM",
            "CODEX_MANAGED_BY_BUN",
        )
        outer = {key: "borrowed-not-a-boolean" for key in hints}
        observed = self.root / "context.json"
        native = self.root / "context-native"
        native.write_text(
            "#!"
            + sys.executable
            + "\n"
            + """
import json,os,sys
from pathlib import Path
args=sys.argv[1:]
state=Path(os.environ['UPDATE_STATE'])
if args == ['--version']:
    print('codex-cli '+json.loads(state.read_text())['cli'])
elif args == ['update','--help']:
    print('Usage: codex update [OPTIONS]')
elif args == ['update']:
    keys=('CODEX_MANAGED_BY_VITE_PLUS','CODEX_MANAGED_BY_PNPM',
          'CODEX_MANAGED_BY_NPM','CODEX_MANAGED_BY_BUN')
    Path(os.environ['UPDATE_CONTEXT_LOG']).write_text(json.dumps(
        {'argv':args,'hints':{k:os.environ[k] for k in keys if k in os.environ}}))
    value=json.loads(state.read_text()); value['cli']='2.0.0'
    state.write_text(json.dumps(value))
else:
    raise SystemExit(97)
"""
        )
        native.chmod(0o755)
        shim = self.root / "context-shim"
        shim.write_text(
            "#!" + sys.executable + "\n" + "import os,sys\n"
            "os.environ['CODEX_MANAGED_BY_NPM']='fresh-selected-launcher'\n"
            "os.execv(sys.executable,[sys.executable," + repr(str(native)) + ",*sys.argv[1:]])\n"
        )
        shim.chmod(0o755)
        # Launcher's own witness runs before the deliberately failing direct
        # case in the admission plant; no readiness/version call logs hints.
        for target in (shim, native):
            with self.subTest(launcher=target.name):
                self.write_state()
                with patch.dict(
                    os.environ,
                    {
                        **outer,
                        "HARNESS_CODEX_BIN": str(target),
                        "UPDATE_CONTEXT_LOG": str(observed),
                    },
                ):
                    result = self.invoke()
                    self.assertEqual(result["status"], "ok", result)
                    self.assertEqual({k: os.environ[k] for k in hints}, outer)
                witness = json.loads(observed.read_text())
                self.assertEqual(witness["argv"], ["update"])
                if target == shim:
                    self.assertEqual(
                        witness["hints"].get("CODEX_MANAGED_BY_NPM"),
                        "fresh-selected-launcher",
                        "SELECTED LAUNCHER HINT LOST",
                    )
                else:
                    self.assertEqual(witness["hints"], {}, "UPDATER BORROWED PARENT INSTALLATION")
                self.assertEqual(
                    result["data"]["update"]["rows"][0]["after"]["installed_version"],
                    "codex-cli 2.0.0",
                )

    def test_reply_limit_preserves_attempted_update(self):
        observe = self.api.maintenance._update_observation

        def inflated(*args, **kwargs):
            return {**observe(*args, **kwargs), "extra_metadata": "x" * 16000}

        with patch.object(self.api.maintenance, "_update_observation", side_effect=inflated):
            result = self.invoke(max_bytes=8192)
        self.assertEqual(result["status"], "uncertain", "OVERSIZED UPDATE FALSE SUCCESS")
        self.assertTrue(result["truncated"])
        self.assertTrue(
            result["data"]["update"]["rows"][0]["attempted"], "ATTEMPTED UPDATE LOST IN TRUNCATION"
        )
        self.assertLessEqual(
            len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()) + 1, 8192
        )

    def test_update_cleanup_uses_harness_v1_enum_values(self):
        normal = self.invoke()
        self.assertEqual(normal["status"], "ok")
        self.assertEqual(normal["cleanup"], "not_needed")
        self.write_state(mode="hang")
        timed_out = self.invoke(timeout_seconds=0.3)
        self.assertEqual(timed_out["cleanup"], "ok")
        self.assertIn(timed_out["cleanup"], {"not_needed", "ok", "failed", "unknown"})

    def test_cross_provider_version_relations_and_update_provenance_guards(self):
        core = self.api.core
        # Anti-rollback version rules across agy, claude, and codex (no version-based capability inference).
        self.assertEqual(core.version_upgrade_allowed("agy", "1.6.1", "1.6.2"), (True, "ok"))
        self.assertEqual(core.version_upgrade_allowed("agy", "1.6.1", "2.0.0"), (True, "ok"))
        self.assertEqual(
            core.version_upgrade_allowed("agy", "1.6.2", "1.6.1"),
            (False, "executable-version-downgrade"),
        )
        self.assertEqual(
            core.version_upgrade_allowed("agy", "1.6.2", "1.6.2"),
            (False, "executable-version-unchanged"),
        )
        self.assertEqual(
            core.version_upgrade_allowed(
                "claude", "2.1.354 (Claude Code)", "2.1.355 (Claude Code)"
            ),
            (True, "ok"),
        )
        self.assertEqual(
            core.version_upgrade_allowed(
                "claude", "2.1.355 (Claude Code)", "2.1.354 (Claude Code)"
            ),
            (False, "executable-version-downgrade"),
        )
        self.assertEqual(
            core.version_upgrade_allowed("codex", "codex-cli 0.179.0", "codex-cli 0.179.1"),
            (True, "ok"),
        )
        self.assertEqual(
            core.version_upgrade_allowed("codex", "codex-cli 0.179.0", "codex-cli 0.180.0"),
            (True, "ok"),
        )
        self.assertEqual(
            core.version_upgrade_allowed("codex", "codex-cli 0.179.1", "codex-cli 0.179.0"),
            (False, "executable-version-downgrade"),
        )

        # Full-file Mach-O integrity rejects scripts and trailing-byte tamper past LC_CODE_SIGNATURE.
        import plistlib
        import struct

        macho_path = self.root / "mini-macho"
        hdr = struct.pack("<IIIIIIII", 0xFEEDFACF, 0x0100000C, 0, 2, 1, 16, 0, 0)
        lc_cs = struct.pack("<IIII", 0x1D, 16, 48, 16)
        macho_bytes = hdr + lc_cs + (b"\x00" * 16)
        macho_path.write_bytes(macho_bytes)
        core._macho_no_trailing_bytes(macho_path)
        macho_path.write_bytes(macho_bytes + b"\xff")
        with self.assertRaises(core.Unavailable) as trail_err:
            core._macho_no_trailing_bytes(macho_path)
        self.assertEqual(str(trail_err.exception), "executable-signature-unverified")
        with self.assertRaises(core.Unavailable) as script_err:
            core._macho_no_trailing_bytes(self.launcher)
        self.assertEqual(str(script_err.exception), "executable-signature-unverified")

        # Downgrade during native update fails closed and stops later components.
        self.write_state(cli="2.5.0")
        downgrade = self.invoke(components=["cli", "daemon"])
        self.assertEqual(downgrade["status"], "uncertain", downgrade)
        self.assertEqual(downgrade["reason"], "update-version-downgrade-unqualified")
        self.assertNotIn(["app-server", "daemon", "update"], self.log())

        # Verified prior binary losing provenance after update fails closed.
        self.write_state(cli="1.0.0")
        before_prov = {
            "verified": True,
            "path": str(self.launcher.resolve()),
            "sha256": "a" * 64,
            "provenance": {
                "scheme": "macos-codesign-v1",
                "identifier": "codex",
                "team_id": "2DC432GLL2",
                "authorities": [
                    "Developer ID Application: OpenAI OpCo, LLC (2DC432GLL2)",
                    "Developer ID Certification Authority",
                    "Apple Root CA",
                ],
                "cdhash": "71b26ff7757f04bdc045b552592d742da9d86aed",
                "hardened_runtime": True,
            },
        }
        after_unverified = {
            "verified": False,
            "path": str(self.launcher.resolve()),
            "sha256": "b" * 64,
            "reason": "executable-signature-unverified",
        }
        with patch.object(
            core, "observe_executable_provenance", side_effect=[before_prov, after_unverified]
        ):
            unverified_after = self.invoke(components=["cli"])
        self.assertEqual(unverified_after["status"], "uncertain", unverified_after)
        self.assertEqual(unverified_after["reason"], "update-executable-provenance-unqualified")
        self.assertEqual(
            unverified_after["data"]["update"]["rows"][0]["runtime_qualification"],
            "installed-unqualified",
        )

        # Routine authentic forward vendor update from verified predecessor qualifies cleanly
        # without manual manifest edits; same-cdhash swap refuses fail-closed.
        after_signed_forward = {
            **before_prov,
            "sha256": "c" * 64,
            "provenance": {**before_prov["provenance"], "cdhash": "8" * 40},
        }
        self.write_state(cli="1.0.0")
        with patch.object(
            core,
            "observe_executable_provenance",
            side_effect=[before_prov, after_signed_forward],
        ):
            forward_ok = self.invoke(components=["cli"])
        self.assertEqual(forward_ok["status"], "ok", forward_ok)
        self.assertEqual(
            forward_ok["data"]["update"]["rows"][0]["runtime_qualification"],
            "qualified",
        )
        self.write_state(cli="1.0.0")
        with patch.object(
            core,
            "observe_executable_provenance",
            side_effect=[before_prov, {**before_prov, "sha256": "f" * 64}],
        ):
            same_cdhash_fail = self.invoke(components=["cli"])
        self.assertEqual(same_cdhash_fail["status"], "uncertain", same_cdhash_fail)
        self.assertEqual(same_cdhash_fail["reason"], "update-executable-provenance-unqualified")

        # Prior provenance unavailable + no manifest: no self-bootstrap (stays installed-unqualified).
        prior_unverified = {
            "verified": False,
            "path": str(self.launcher.resolve()),
            "sha256": "d" * 64,
            "reason": "executable-signature-unverified",
        }
        with patch.object(
            core,
            "observe_executable_provenance",
            side_effect=[prior_unverified, after_signed_forward],
        ):
            unqual_installed = self.invoke(components=["cli"])
        self.assertEqual(unqual_installed["status"], "ok", unqual_installed)
        self.assertEqual(
            unqual_installed["data"]["update"]["rows"][0]["runtime_qualification"],
            "installed-unqualified",
        )
        self.assertEqual(
            unqual_installed["data"]["update"]["rows"][0]["runtime_qualification_reason"],
            "host-manifest-absent-or-unpinned",
        )

        # Pinned host manifest for claude/codex accepts routine authentic forward updates in
        # anchored versioned roots without manual digest edits, while refusing unsigned/foreign/downgrades.
        manifest_path = core.qualified_runtimes_path()
        manifest_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        manifest_path.parent.chmod(0o700)
        codex_prov = before_prov["provenance"]
        codex_new_prov = {**codex_prov, "cdhash": "9" * 40}
        claude_prov = {
            "scheme": "macos-codesign-v1",
            "identifier": "com.anthropic.claude-code",
            "team_id": "Q6L2SF6YDW",
            "authorities": [
                "Developer ID Application: Anthropic PBC (Q6L2SF6YDW)",
                "Developer ID Certification Authority",
                "Apple Root CA",
            ],
            "cdhash": "a384a7b0fd36233cb23faa51e6e36855ccdac091",
            "hardened_runtime": True,
        }
        claude_new_prov = {**claude_prov, "cdhash": "b495b8c10e47344dc340bb62f7f47966ddedb102"}
        releases_root = self.root / ".codex/packages/standalone/releases"
        codex_old_bin = releases_root / "0.179.0-aarch64-apple-darwin/bin/codex"
        codex_new_bin = releases_root / "0.179.1-aarch64-apple-darwin/bin/codex"
        codex_down_bin = releases_root / "0.178.0-aarch64-apple-darwin/bin/codex"
        foreign_codex_bin = self.root / "foreign-codex"
        for p in (codex_old_bin, codex_new_bin, codex_down_bin, foreign_codex_bin):
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("#!/bin/sh\nexit 0\n")
            p.chmod(0o755)
        claude_versions = self.root / ".local/share/claude/versions/bundles"
        claude_old_bin = claude_versions / "2.1.354@old/claude.app/Contents/MacOS/claude"
        claude_new_bin = claude_versions / "2.1.355@new/claude.app/Contents/MacOS/claude"
        claude_down_bin = claude_versions / "2.1.353@down/claude.app/Contents/MacOS/claude"
        for p, ver in (
            (claude_old_bin, "2.1.354"),
            (claude_new_bin, "2.1.355"),
            (claude_down_bin, "2.1.353"),
        ):
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("#!/bin/sh\nexit 0\n")
            p.chmod(0o755)
            (p.parent.parent / "Info.plist").write_bytes(
                plistlib.dumps(
                    {
                        "CFBundleIdentifier": "com.anthropic.claude-code",
                        "CFBundleShortVersionString": ver,
                    }
                )
            )
        manifest_path.write_text(
            json.dumps(
                {
                    "schema": "harness.qualified-runtimes.v1",
                    "providers": {
                        "codex": {
                            "qualified_executables": [
                                {
                                    "path": str(codex_old_bin.resolve(strict=True)),
                                    "sha256": core._file_sha256(codex_old_bin),
                                    "version": "codex-cli 0.179.0",
                                    "provenance": codex_prov,
                                }
                            ]
                        },
                        "claude": {
                            "qualified_executables": [
                                {
                                    "path": str(claude_old_bin.resolve(strict=True)),
                                    "sha256": core._file_sha256(claude_old_bin),
                                    "version": "2.1.354",
                                    "provenance": claude_prov,
                                }
                            ]
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        manifest_path.chmod(0o600)
        # Routine authentic forward update in anchored versioned root succeeds without manifest edit.
        with patch.object(core, "_codesign_provenance", return_value=codex_new_prov):
            codex_ok = core.require_qualified_runtime_if_pinned("codex", codex_new_bin)
        self.assertTrue(codex_ok["authentic_replacement"])
        self.assertEqual(codex_ok["version"], "codex-cli 0.179.1")
        with patch.object(core, "_codesign_provenance", return_value=claude_new_prov):
            claude_ok = core.require_qualified_runtime_if_pinned("claude", claude_new_bin)
        self.assertTrue(claude_ok["authentic_replacement"])
        self.assertEqual(claude_ok["version"], "2.1.355")
        # Foreign path, downgrade, and unsigned replacement all refuse fail-closed before spawn.
        with patch.object(
            core, "_codesign_provenance", side_effect=AssertionError("foreign path probed")
        ):
            with self.assertRaises(core.Unavailable) as foreign_err:
                core.require_qualified_runtime_if_pinned("codex", foreign_codex_bin)
        self.assertEqual(str(foreign_err.exception), "runtime-not-qualified")
        with patch.object(core, "_codesign_provenance", return_value=codex_new_prov):
            with self.assertRaises(core.Unavailable) as down_codex_err:
                core.require_qualified_runtime_if_pinned("codex", codex_down_bin)
        self.assertEqual(str(down_codex_err.exception), "runtime-not-qualified")
        with patch.object(core, "_codesign_provenance", return_value=claude_new_prov):
            with self.assertRaises(core.Unavailable) as down_claude_err:
                core.require_qualified_runtime_if_pinned("claude", claude_down_bin)
        self.assertEqual(str(down_claude_err.exception), "runtime-not-qualified")
        with self.assertRaises(core.Unavailable) as unsigned_codex_err:
            core.require_qualified_runtime_if_pinned("codex", codex_new_bin)
        self.assertEqual(str(unsigned_codex_err.exception), "runtime-not-qualified")
        # Unpinned provider (agy) stays unaffected when only codex/claude are pinned.
        self.assertIsNone(core.require_qualified_runtime_if_pinned("agy", self.launcher))

        # Explicitly configured empty or malformed provider selection must fail closed
        # rather than silently counting as unpinned/authorized.
        for bad_provider_doc in (
            {
                "schema": "harness.qualified-runtimes.v1",
                "providers": {"codex": {"qualified_executables": []}},
            },
            {"schema": "harness.qualified-runtimes.v1", "providers": {"codex": {}}},
            {"schema": "harness.qualified-runtimes.v1", "providers": {"codex": None}},
        ):
            manifest_path.write_text(json.dumps(bad_provider_doc), encoding="utf-8")
            manifest_path.chmod(0o600)
            with patch.object(
                core,
                "_codesign_provenance",
                side_effect=AssertionError("empty/malformed config probed"),
            ):
                with self.assertRaises(core.Unavailable) as bad_err:
                    core.require_qualified_runtime_if_pinned("codex", self.launcher)
            self.assertEqual(str(bad_err.exception), "runtime-not-qualified")
            if bad_provider_doc["providers"]["codex"] == {"qualified_executables": []}:
                self.assertIsNone(core.require_qualified_runtime_if_pinned("claude", self.launcher))
                # Shared _core._run, harness_runtime.run, and harness_runtime.tui must all refuse
                # before spawning an unpinned/absent codex binary when codex is explicitly pinned.
                with (
                    patch.object(
                        core.subprocess, "Popen", side_effect=AssertionError("_run spawned codex")
                    ),
                    patch.object(
                        self.h.subprocess,
                        "run",
                        side_effect=AssertionError("runtime.run spawned codex"),
                    ),
                    patch.object(
                        self.h.pexpect,
                        "spawn",
                        side_effect=AssertionError("runtime.tui spawned codex"),
                    ),
                ):
                    with self.assertRaises(core.Unavailable) as run_err:
                        core._run(self.h, "codex", ["--version"], self.api.Budget(5))
                    self.assertEqual(str(run_err.exception), "runtime-not-qualified")
                    with self.assertRaises(self.h.HarnessError) as hrun_err:
                        self.h.run("codex", ["--version"])
                    self.assertEqual(str(hrun_err.exception), "runtime-not-qualified")
                    with self.assertRaises(self.h.HarnessError) as htui_err:
                        self.h.tui("codex", ["resume", "11111111-1111-4111-8111-111111111111"])
                    self.assertEqual(str(htui_err.exception), "runtime-not-qualified")
                    inv = self.api.handle_request(
                        {
                            "protocol": "harness.v1",
                            "operation": "inventory",
                            "target": {"vendor": "codex"},
                        },
                        self.h,
                    )
                    self.assertEqual(
                        inv["data"]["providers"][0]["installed_cli"]["reason"],
                        "runtime-not-qualified",
                    )
                    self.assertIsNone(inv["data"]["providers"][0]["installed_cli"]["version"])
        manifest_path.unlink()

        # Mid-operation launcher symlink swap fails recheck_cli_target with session-association-changed.
        alt_binary = self.root / ".local/share/claude/versions/2.0.0"
        alt_binary.write_text("#!" + sys.executable + "\n" + FAKE)
        alt_binary.chmod(0o755)
        sid = "11111111-1111-4111-8111-111111111111"
        binding = {
            "vendor": "claude",
            "session_id": sid,
            "executable": str(self.launcher),
            "executable_target": str(self.launcher.resolve(strict=True)),
            "namespace": str(self.root / "claude"),
            "endpoint": None,
            "path": None,
            "storage_identity": None,
            "cwd": None,
            "state": None,
            "job_identity": None,
            "endpoint_identity": None,
            "loaded": None,
        }
        with patch.object(
            self.api.storage,
            "resolve_cli_target",
            return_value={**binding, "executable_target": str(alt_binary.resolve(strict=True))},
        ):
            with self.assertRaises(self.h.HarnessError) as exc:
                self.api.recheck_cli_target(self.h, binding, self.api.Budget(5), "steer")
        self.assertEqual(str(exc.exception), "session-association-changed")
