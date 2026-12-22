"""New-worker boundaries against isolated configuration; never native providers."""

import json
import hashlib
import io
import os
from pathlib import Path
import unittest
from unittest.mock import patch
import tempfile
import runpy
import shutil
import subprocess
import sys

from _support import SID, load_cli, load_harness

h = load_harness()
cli = load_cli()


class CreationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.config = self.home / ".claude"
        self.config.mkdir(parents=True)
        self.cwd = self.root / "My.Project"
        self.cwd.mkdir()
        self.file = self.config / ".claude.json"
        self.api = h._local_api_module()
        environment = patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "CLAUDE_CONFIG_DIR": str(self.config),
                "HARNESS_STATE_DIR": str(self.root / "state"),
            },
        )
        environment.start()
        self.addCleanup(environment.stop)
        for variable in ("CLAUDE_CODE_IGNORE_PERSISTED_TRUST", "CLAUDE_CODE_CUSTOM_OAUTH_URL"):
            os.environ.pop(variable, None)

    def request(self, operation="worker_trust", **changes):
        request = {
            "protocol": "harness.v1",
            "operation": operation,
            "target": {"vendor": "claude"},
            "cwd": str(self.cwd),
        }
        if operation == "worker_trust":
            request.update(managed_directory=str(self.cwd), dry_run=True)
        request.update(changes)
        return request

    def plan(self):
        result = self.api.handle_request(self.request(), h)
        self.assertEqual(result["status"], "ok", result)
        return result["data"]["plan"]

    def apply(self, plan, correlation="attempt-one"):
        return self.api.handle_request(
            self.request(
                dry_run=False, correlation=correlation, expected_plan_sha256=plan["plan_sha256"]
            ),
            h,
        )

    def seed(self):
        value = {
            "unrelated": {"fixture-account": "preserve-me"},
            "projects": {
                "other-project": {"hasTrustDialogAccepted": False, "permissions": ["retain"]},
                str(self.cwd): {"allowedTools": ["unchanged"]},
            },
        }
        self.file.write_text(json.dumps(value))
        self.file.chmod(0o600)
        return value

    def cli_bundle(self):
        bundle = self.root / "bundle 'quoted" / "project"
        bundle.mkdir(parents=True)
        for name in (
            "harness",
            "harness_library.py",
            "harness_runtime.py",
            "harness_api.py",
            "harness_core.py",
            "harness_worker.py",
            "harness_storage.py",
            "harness_providers.py",
            "harness_controls.py",
            "harness_maintenance.py",
            "harness_proxy.py",
            "harness_lock.py",
            "harness_agy.py",
            "harness_agy_acp.py",
            "harness_agy_store.py",
            "requirements.txt",
        ):
            shutil.copyfile(Path(h.__file__).parent / name, bundle / name)
        installer = runpy.run_path(str(Path(h.__file__).with_name("install_cli.py")))["install"]
        return bundle / "harness", installer

    def test_cli_launcher_uses_qualified_runtime_instead_of_ambient_python(self):
        entrypoint, install = self.cli_bundle()
        commands = self.root / "commands"
        commands.mkdir()
        launcher = commands / "harness"
        launcher.symlink_to(entrypoint)
        result = install(
            sys.executable, str(entrypoint), str(launcher), expected_link=str(entrypoint)
        )
        self.assertEqual(result["state"], "installed")
        self.assertFalse(launcher.is_symlink())
        self.assertEqual(
            install(sys.executable, str(entrypoint), str(launcher))["state"], "unchanged"
        )
        launcher.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "Existing launcher differs"):
            install(sys.executable, str(entrypoint), str(launcher))
        restored = install(
            sys.executable, str(entrypoint), str(launcher), expected_sha256=result["sha256"]
        )
        self.assertEqual(restored["state"], "installed")
        self.assertEqual(launcher.stat().st_mode & 0o777, 0o755)
        marker = self.root / "ambient-python-ran"
        wrong = commands / "python3"
        wrong.write_text(f"#!/bin/sh\n/usr/bin/touch '{marker}'\nexit 89\n")
        wrong.chmod(0o755)
        poisoned = self.root / "poisoned"
        poisoned.mkdir()
        (poisoned / "coolname.py").write_text("raise RuntimeError('ambient module imported')\n")
        environment = dict(
            os.environ,
            PATH=str(commands),
            PYTHONHOME="/missing-python-home",
            PYTHONPATH=str(poisoned),
        )
        completed = subprocess.run(
            [str(launcher), "rpc"],
            input=json.dumps(self.request("worker_name")),
            capture_output=True,
            text=True,
            cwd=self.cwd,
            env=environment,
            timeout=15,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        reply = json.loads(completed.stdout)
        self.assertEqual(reply["status"], "ok", reply)
        self.assertEqual(reply["dispatch"], "not_started")
        self.assertEqual(reply["data"]["canonical_cwd"], str(self.cwd))
        self.assertTrue(reply["data"]["name"].startswith("my-project-"))
        self.assertFalse(marker.exists(), "ambient Python selected")
        self.assertFalse((self.root / "state").exists(), "pure launcher check wrote worker state")

    def test_cli_launcher_refuses_unprovisioned_runtime_and_unexpected_target(self):
        entrypoint, install = self.cli_bundle()
        launcher = self.root / "harness-cli"
        launcher.symlink_to(entrypoint)
        empty = self.root / "empty-runtime"
        subprocess.run(
            [sys.executable, "-m", "venv", "--without-pip", str(empty)],
            check=True,
            capture_output=True,
            timeout=30,
        )
        with self.assertRaisesRegex(ValueError, "dependency probe failed"):
            install(
                str(empty / "bin/python"),
                str(entrypoint),
                str(launcher),
                expected_link=str(entrypoint),
            )
        self.assertEqual(os.readlink(launcher), str(entrypoint))
        with self.assertRaisesRegex(ValueError, "Existing launcher differs"):
            install(sys.executable, str(entrypoint), str(launcher))
        self.assertEqual(os.readlink(launcher), str(entrypoint))

    def test_missing_name_dependency_precedes_receipt_and_native_launch(self):
        with (
            patch.dict(sys.modules, {"coolname": None}),
            patch.object(
                h, "claude_new", side_effect=AssertionError("dependency failure launched")
            ) as native,
            patch("sys.stderr", io.StringIO()) as errors,
        ):
            result = cli.main(
                [
                    "new",
                    "claude",
                    "p",
                    "--model",
                    "opus",
                    "--effort",
                    "medium",
                    "--cwd",
                    str(self.cwd),
                ]
            )
        self.assertEqual(result, 1)
        self.assertIn("naming-dependency-unavailable", errors.getvalue())
        native.assert_not_called()
        self.assertFalse(
            (self.root / "state").exists(), "dependency failure reserved a creation receipt"
        )

    def test_name_precedence_and_constraint(self):
        with patch("coolname.generate_slug", return_value="brave-otter") as draw:
            result = self.api.handle_request(self.request("worker_name"), h)
            self.assertEqual(
                result["data"],
                {
                    "name": "my-project-brave-otter",
                    "prefix": "my-project",
                    "source": "generated",
                    "canonical_cwd": str(self.cwd),
                },
            )
            draw.assert_called_once_with(2)
            alias = self.cwd.with_name(self.cwd.name.upper())
            if alias.exists() and alias.stat().st_ino == self.cwd.stat().st_ino:
                aliased = self.api.handle_request(self.request("worker_name", cwd=str(alias)), h)
                self.assertEqual(
                    aliased["data"]["canonical_cwd"],
                    str(self.cwd),
                    "canonical key retained a case alias",
                )
            result = self.api.handle_request(self.request("worker_name", project="Team"), h)
            self.assertEqual(result["data"]["name"], "Team-brave-otter")
            draw.reset_mock()
            result = self.api.handle_request(
                self.request("worker_name", name="Exact name", project="ignored"), h
            )
            self.assertEqual(result["data"]["name"], "Exact name")
            draw.assert_not_called()
            result = self.api.handle_request(
                self.request("worker_name", name="Exact name", constraint="bus-handle"), h
            )
            self.assertEqual(result["reason"], "name-constraint-violated")
            draw.assert_not_called()
        actual = self.api.handle_request(self.request("worker_name", constraint="bus-handle"), h)
        self.assertRegex(actual["data"]["name"], r"^my-project-[a-z]+-[a-z]+$")
        self.assertEqual(actual["dispatch"], "not_started")
        self.assertFalse((self.root / "state").exists(), "pure naming wrote state")

    def test_plan_is_read_only_and_refuses_broader_scope(self):
        renamed = self.cwd.with_name("Café.项目")
        self.cwd.rename(renamed)
        self.cwd = renamed
        before = self.seed()
        raw = self.file.read_bytes()
        plan = self.plan()
        self.assertEqual(plan["key"], ["projects", str(self.cwd), "hasTrustDialogAccepted"])
        self.assertNotIn("preserve-me", json.dumps(plan))
        self.assertEqual(plan["schema"], "harness.worker-trust-plan.v1")
        self.assertEqual(plan["canonical_cwd"], str(self.cwd))
        self.assertEqual(
            plan["directory_identity"],
            {
                "device": self.cwd.stat().st_dev,
                "inode": self.cwd.stat().st_ino,
            },
        )
        self.assertEqual(
            plan["config_directory"],
            {
                "path": str(self.config),
                "device": self.config.stat().st_dev,
                "inode": self.config.stat().st_ino,
            },
        )
        projection = {k: v for k, v in plan.items() if k != "plan_sha256"}
        expected_digest = hashlib.sha256(
            json.dumps(
                projection, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
        ).hexdigest()
        self.assertEqual(plan["plan_sha256"], expected_digest, "full public plan digest")
        replacement = self.config / "replacement"
        replacement.write_bytes(raw + b"\n")
        replacement.chmod(0o600)
        os.replace(replacement, self.file)
        self.assertEqual(self.plan(), plan, "unrelated replacement changed trust plan")
        self.config.rename(self.root / "replaced-config")
        self.config.mkdir()
        self.file.write_bytes(raw)
        self.file.chmod(0o600)
        self.assertNotEqual(
            self.plan()["plan_sha256"], plan["plan_sha256"], "config identity unbound"
        )
        self.assertFalse((self.root / "state").exists(), "dry-run wrote state")
        self.assertEqual(json.loads(raw), before)
        for directory in (self.home, self.root, self.config):
            result = self.api.handle_request(
                self.request(cwd=str(directory), managed_directory=str(directory)), h
            )
            self.assertEqual(result["reason"], "trust-protected-scope")
        alias = self.home.with_name(self.home.name.upper())
        if alias.exists() and alias.stat().st_ino == self.home.stat().st_ino:
            result = self.api.handle_request(
                self.request(cwd=str(alias), managed_directory=str(alias)), h
            )
            self.assertEqual(
                result["reason"], "trust-protected-scope", "case alias bypassed home identity"
            )
        mismatch = self.api.handle_request(self.request(managed_directory=str(self.root)), h)
        self.assertEqual(mismatch["reason"], "trust-directory-mismatch")
        self.assertNotIn("plan", mismatch["data"], "mismatched scope returned a write plan")
        self.assertEqual(self.file.read_bytes(), raw)

    def test_repository_root_remains_manageable(self):
        self.seed()
        raw = self.file.read_bytes()
        (self.cwd / ".git").mkdir()
        result = self.api.handle_request(self.request(), h)
        self.assertEqual(result["status"], "ok", "ordinary repository root refused")
        self.assertEqual(result["data"]["plan"]["canonical_cwd"], str(self.cwd))
        self.assertEqual(self.file.read_bytes(), raw)
        self.assertFalse((self.root / "state").exists())

    def git_workspaces(self):
        """Real detached worktrees, with no global Git config, signing or native launch."""
        repository = self.root / "repository"
        repository.mkdir()
        environment = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)

        def git(*args):
            return subprocess.run(
                ["git", "-C", str(repository), *args],
                env=environment,
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            ).stdout.strip()

        git("init", "--initial-branch=master")
        git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--allow-empty",
            "-m",
            "fixture",
        )
        nested = repository / "nested-worktree"
        adjacent = self.root / "adjacent-worktree"
        for directory in (nested, adjacent):
            git("worktree", "add", "--detach", str(directory), "HEAD")
        subdir = repository / "child"
        subdir.mkdir()
        nested_repo = repository / "nested-repository"
        nested_repo.mkdir()
        subprocess.run(
            ["git", "-C", str(nested_repo), "init", "--initial-branch=master"],
            env=environment,
            capture_output=True,
            check=True,
            timeout=10,
        )
        return (self.cwd, repository, subdir, nested_repo, nested, adjacent)

    def test_git_layout_uses_exact_plan_and_idempotent_apply(self):
        directories = self.git_workspaces()
        expected = self.seed()
        for directory in directories:
            expected["projects"][str(directory)] = {"retain": "fixture"}
        self.file.write_text(json.dumps(expected))
        for number, directory in enumerate(directories):
            with self.subTest(directory=directory.name):
                raw, mode = self.file.read_bytes(), self.file.stat().st_mode
                marker = directory / ".git"
                marker_bytes = marker.read_bytes() if marker.is_file() else None
                request = self.request(cwd=str(directory), managed_directory=str(directory))
                result = self.api.handle_request(request, h)
                self.assertEqual(result["status"], "ok", result)
                plan = result["data"]["plan"]
                self.assertEqual(
                    plan["key"], ["projects", str(directory), "hasTrustDialogAccepted"]
                )
                self.assertEqual(self.file.read_bytes(), raw, "dry run changed config")
                applied = self.api.handle_request(
                    request
                    | {
                        "dry_run": False,
                        "correlation": f"layout-{number}",
                        "expected_plan_sha256": plan["plan_sha256"],
                    },
                    h,
                )
                self.assertEqual(
                    (applied["status"], applied["dispatch"]), ("ok", "possible"), applied
                )
                expected["projects"][str(directory)]["hasTrustDialogAccepted"] = True
                self.assertEqual(
                    json.loads(self.file.read_bytes()), expected, "non-exact trust write"
                )
                self.assertEqual(self.file.stat().st_mode, mode)
                raw, stamp = self.file.read_bytes(), self.file.stat().st_mtime_ns
                unchanged_plan = self.api.handle_request(request, h)["data"]["plan"]
                unchanged = self.api.handle_request(
                    request
                    | {
                        "dry_run": False,
                        "correlation": f"layout-noop-{number}",
                        "expected_plan_sha256": unchanged_plan["plan_sha256"],
                    },
                    h,
                )
                self.assertEqual(unchanged["status"], "ok", unchanged)
                self.assertIs(unchanged["data"]["trust"]["unchanged"], True)
                self.assertEqual(
                    (self.file.read_bytes(), self.file.stat().st_mtime_ns), (raw, stamp)
                )
                if marker_bytes is not None:
                    self.assertEqual(marker.read_bytes(), marker_bytes, "Git pointer changed")

    def test_topology_observation_keeps_identity_encoding_and_safety_joins(self):
        value = self.seed()
        value["projects"][str(self.cwd)]["hasTrustDialogAccepted"] = True
        self.file.write_text(json.dumps(value))
        (self.cwd / ".git").write_text("gitdir: fixture")
        original = self.api.worker._trust_snapshot

        def replace_after_wrapper(*args, **kwargs):
            self.cwd.rename(self.root / "old-cwd")
            self.cwd.mkdir()
            (self.cwd / ".git").write_text("gitdir: fixture")
            return original(*args, **kwargs)

        with patch.object(self.api.worker, "_trust_snapshot", side_effect=replace_after_wrapper):
            result = self.api.handle_request(self.request(), h)
        self.assertEqual(result["reason"], "trust-directory-changed")
        self.assertEqual(result["data"], {}, "identity failure exposed a write plan")
        self.file.write_text('{"projects":[] }')
        result = self.api.handle_request(self.request(), h)
        self.assertEqual(result["reason"], "trust-config-invalid")
        self.assertEqual(result["data"], {})
        result = self.api.handle_request(
            self.request(cwd=str(self.home), managed_directory=str(self.home)), h
        )
        self.assertEqual(result["reason"], "trust-protected-scope")
        self.assertEqual(result["data"], {})
        self.seed()

        # macOS refuses invalid-byte filenames, so model the resolver's text boundary.
        class UnencodablePath(type(self.cwd)):
            def __str__(self):
                return super().__str__() + "\udcff"

            def __fspath__(self):
                return super().__str__()

        resolver = self.api.worker._worker_cwd
        broken = UnencodablePath(self.cwd)

        def resolve(directory):
            if directory in (str(self.cwd), str(broken)):
                return broken, (self.cwd.stat().st_dev, self.cwd.stat().st_ino)
            return resolver(directory)

        with patch.object(self.api.worker, "_worker_cwd", side_effect=resolve):
            result = self.api.handle_request(self.request(), h)
        self.assertEqual(result["reason"], "cwd-unavailable")
        self.assertEqual(result["data"], {})

    def test_linked_worktree_creation_applies_exact_trust_before_launch(self):
        directory = self.git_workspaces()[-1]
        for number, before in enumerate((True, False, None)):
            value = self.seed()
            value["projects"][str(directory)] = {"hasTrustDialogAccepted": before}
            self.file.write_text(json.dumps(value))
            raw = self.file.read_bytes()

            def launch(*args, **kwargs):
                expected = json.loads(raw)
                expected["projects"][str(directory)]["hasTrustDialogAccepted"] = True
                self.assertEqual(
                    json.loads(self.file.read_bytes()), expected, "launch before exact trust"
                )
                return SID

            output = io.StringIO()
            with (
                patch.object(h, "claude_new", side_effect=launch) as native,
                patch("sys.stdout", output),
            ):
                code = cli.main(
                    [
                        "new",
                        "claude",
                        "p",
                        "--model",
                        "m",
                        "--effort",
                        "low",
                        "--cwd",
                        str(directory),
                        "--name",
                        "fixture",
                        "--json",
                        "--receipt",
                        str(self.root / f"worktree-cli-{number}.json"),
                    ]
                )
            self.assertEqual(code, 0)
            native.assert_called_once_with("p", "fixture", "m", "low", cwd=str(directory))
            record = json.loads(output.getvalue())
            self.assertEqual(record["creation"], "created")
            self.assertEqual(
                record["trust_plan"]["key"], ["projects", str(directory), "hasTrustDialogAccepted"]
            )
            self.assertIs(record["trust_before_launch"], True)
            self.assertIs(record["trust"]["data"]["trust"]["unchanged"], before is True)
            if before is True:
                self.assertEqual(self.file.read_bytes(), raw)

    def test_managed_alias_retarget_is_rechecked_under_lock(self):
        self.seed()
        alias, other = self.root / "managed-alias", self.root / "other-managed"
        other.mkdir()
        alias.symlink_to(self.cwd, target_is_directory=True)
        request = self.request(managed_directory=str(alias))
        plan = self.api.handle_request(request, h)["data"]["plan"]
        request.update(
            dry_run=False, correlation="alias-change", expected_plan_sha256=plan["plan_sha256"]
        )
        original_mkdir, original_snapshot = Path.mkdir, self.api.worker._trust_snapshot
        snapshots = 0

        def retarget_at_lock(path, *args, **kwargs):
            returned = original_mkdir(path, *args, **kwargs)
            if path == Path(str(self.file) + ".lock"):
                alias.unlink()
                alias.symlink_to(other, target_is_directory=True)
            return returned

        def restore_after_refresh(cwd, **kwargs):
            nonlocal snapshots
            snapshots += 1
            result = original_snapshot(cwd, **kwargs)
            if snapshots == 2:
                # Only a dropped attestation wrapper can reach this observation.
                alias.unlink()
                alias.symlink_to(self.cwd, target_is_directory=True)
            return result

        raw = self.file.read_bytes()
        with (
            patch.object(Path, "mkdir", retarget_at_lock),
            patch.object(self.api.worker, "_trust_snapshot", side_effect=restore_after_refresh),
        ):
            result = self.api.handle_request(request, h)
        self.assertEqual(
            result["reason"], "trust-directory-mismatch", "retargeted attestation reached write"
        )
        self.assertEqual((result["status"], result["dispatch"]), ("unavailable", "not_started"))
        self.assertEqual(self.file.read_bytes(), raw)

    def test_unsafe_config_replacement_during_read_has_typed_refusal(self):
        self.seed()
        original = self.api.worker._safe_directory
        checks = 0

        def change_before_recheck(directory, **kwargs):
            nonlocal checks
            if directory == self.config:
                checks += 1
                if checks == 2:
                    self.config.chmod(0o777)
            return original(directory, **kwargs)

        raw = self.file.read_bytes()
        with patch.object(self.api.worker, "_safe_directory", side_effect=change_before_recheck):
            result = self.api.handle_request(self.request(), h)
        self.assertEqual(result["reason"], "trust-config-unsafe", "post-read unsafe config untyped")
        self.assertEqual(result["dispatch"], "not_started")
        self.assertNotIn("plan", result["data"])
        self.assertEqual(self.file.read_bytes(), raw)
        self.config.chmod(0o755)

    def test_apply_descriptor_is_bound_to_the_digested_config_directory(self):
        self.seed()
        plan, raw = self.plan(), self.file.read_bytes()
        saved, displaced = self.root / "selected-config", self.root / "unselected-config"
        original_open = self.api.core.os.open
        original_snapshot = self.api.worker._managed_trust_snapshot
        original_save = self.api.worker._WorkerReceipt.save
        observations, armed, swapped = 0, False, False

        def restore_selected():
            nonlocal swapped
            if swapped:
                self.config.rename(displaced)
                saved.rename(self.config)
                swapped = False

        def observe(*args, **kwargs):
            nonlocal observations, armed
            observations += 1
            if observations == 3:
                # A missed descriptor binding would otherwise survive this ABA swap.
                restore_selected()
            result = original_snapshot(*args, **kwargs)
            if observations == 2:
                armed = True
            return result

        def open_directory(path, flags, *args, **kwargs):
            nonlocal armed, swapped
            if armed and path == self.config and flags & os.O_DIRECTORY:
                armed = False
                self.config.rename(saved)
                self.config.mkdir()
                self.file.write_bytes(raw)
                self.file.chmod(0o600)
                swapped = True
            return original_open(path, flags, *args, **kwargs)

        def save_outcome(receipt, value):
            if value["status"] == "unavailable":
                # Restore the selected path before the owned lock's ordinary cleanup.
                restore_selected()
            return original_save(receipt, value)

        with (
            patch.object(self.api.worker, "_managed_trust_snapshot", side_effect=observe),
            patch.object(self.api.core.os, "open", side_effect=open_directory),
            patch.object(self.api.worker._WorkerReceipt, "save", save_outcome),
        ):
            result = self.apply(plan, "descriptor-swap")
        self.assertEqual(
            (result["status"], result["dispatch"]),
            ("unavailable", "not_started"),
            "unselected descriptor reached trust write",
        )
        self.assertEqual(result["reason"], "trust-config-changed")
        self.assertEqual(self.file.read_bytes(), raw)
        self.assertEqual((displaced / ".claude.json").read_bytes(), raw)

    def test_apply_preserves_unrelated_config_and_is_idempotent(self):
        expected = self.seed()
        plan = self.plan()
        expected["new-unrelated-write"] = "still-preserved"
        self.file.write_text(json.dumps(expected))
        result = self.apply(plan)
        self.assertEqual((result["status"], result["dispatch"]), ("ok", "possible"), result)
        expected["projects"][str(self.cwd)]["hasTrustDialogAccepted"] = True
        self.assertEqual(json.loads(self.file.read_bytes()), expected)
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        raw, stamp = self.file.read_bytes(), self.file.stat().st_mtime_ns
        unchanged = self.apply(self.plan(), "second-attempt")
        self.assertTrue(unchanged["data"]["trust"]["unchanged"])
        self.assertEqual(unchanged["dispatch"], "not_started")
        self.assertEqual((self.file.read_bytes(), self.file.stat().st_mtime_ns), (raw, stamp))

    def test_unsafe_config_and_changed_plan_refuse_before_write(self):
        self.seed()
        plan = self.plan()
        value = json.loads(self.file.read_bytes())
        value["projects"][str(self.cwd)]["hasTrustDialogAccepted"] = True
        self.file.write_text(json.dumps(value))
        before = self.file.read_bytes()
        self.assertEqual(self.apply(plan)["reason"], "trust-plan-changed")
        self.assertEqual(self.file.read_bytes(), before)
        for body in ('{"projects":{},"projects":{}}', '{"projects":[]}'):
            self.file.write_text(body)
            self.assertEqual(
                self.api.handle_request(self.request(), h)["reason"], "trust-config-invalid"
            )
            self.assertEqual(self.file.read_text(), body)

    def _assert_linked_config_refuses(self, hardlink):
        self.seed()
        plan, raw = self.plan(), self.file.read_bytes()
        target = self.root / "valid-linked-config"
        target.write_bytes(raw)
        target.chmod(0o600)
        self.file.unlink()
        if hardlink:
            os.link(target, self.file)
        else:
            self.file.symlink_to(target)
        result = self.apply(plan)
        self.assertEqual(result["reason"], "trust-config-unsafe", result)
        self.assertEqual((result["status"], result["dispatch"]), ("unavailable", "not_started"))
        self.assertEqual(target.read_bytes(), raw)
        self.assertEqual(self.file.is_symlink(), not hardlink)
        self.assertEqual(target.stat().st_nlink, 2 if hardlink else 1)

    def test_symlink_config_with_valid_json_refuses_real_apply(self):
        self._assert_linked_config_refuses(False)

    def test_shared_config_with_valid_json_refuses_real_apply(self):
        self._assert_linked_config_refuses(True)

    def test_concurrent_config_or_directory_replacement_refuses(self):
        self.seed()
        original = self.api.worker._trust_snapshot
        for kind in ("config", "directory", "config-directory"):
            plan = self.plan()
            calls = 0

            def interleave(*args, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 3:
                    if kind == "config":
                        value = json.loads(self.file.read_bytes())
                        value["concurrent"] = "must survive"
                        self.file.write_text(json.dumps(value))
                    elif kind == "config-directory":
                        previous = self.root / "old-config"
                        self.config.rename(previous)
                        self.config.mkdir()
                        self.file.write_bytes((previous / ".claude.json").read_bytes())
                    else:
                        self.cwd.rename(self.root / "old-directory")
                        self.cwd.mkdir()
                return original(*args, **kwargs)

            with patch.object(self.api.worker, "_trust_snapshot", side_effect=interleave):
                result = self.apply(plan, kind)
            self.assertEqual(
                result["status"], "unavailable", "concurrent change reached trust write"
            )
            self.assertEqual(result["dispatch"], "not_started")
            value = json.loads(self.file.read_bytes())
            self.assertNotIn("hasTrustDialogAccepted", value["projects"][str(self.cwd)])
            self.assertEqual(value["concurrent"], "must survive")

    def test_write_uncertainty_receipt_and_replay_never_reapply(self):
        self.seed()
        plan = self.plan()
        original = self.api.worker._trust_snapshot
        failed = False

        def lose_observation(*args, **kwargs):
            nonlocal failed
            if (
                json.loads(self.file.read_bytes())["projects"][str(self.cwd)].get(
                    "hasTrustDialogAccepted"
                )
                is True
            ):
                failed = True
                raise self.api.Unavailable("lost-observation")
            return original(*args, **kwargs)

        with patch.object(self.api.worker, "_trust_snapshot", side_effect=lose_observation):
            result = self.apply(plan)
        self.assertTrue(failed)
        self.assertEqual((result["status"], result["dispatch"]), ("uncertain", "possible"))
        receipt = Path(result["data"]["trust"]["receipt"])
        self.assertEqual(json.loads(receipt.read_bytes())["dispatch"], "possible")
        with patch.object(
            self.api.core.os, "replace", side_effect=AssertionError("replayed write")
        ):
            replay = self.apply(plan)
        self.assertEqual(replay["reason"], "trust-receipt-exists")
        self.assertEqual(replay["dispatch"], "possible")
        self.assertEqual(replay["status"], "uncertain")
        self.assertEqual(replay["data"]["receipt_outcome"]["reason"], "trust-write-unverified")
        self.assertEqual(self.apply(self.plan())["reason"], "trust-receipt-mismatch")
        receipt.write_text("[]")
        self.assertEqual(self.apply(plan)["reason"], "trust-receipt-invalid")
        lock = Path(str(self.file) + ".lock")
        lock.mkdir()
        busy = self.apply(self.plan(), "new-attempt")
        self.assertEqual(busy["reason"], "trust-config-busy")
        self.assertTrue(lock.is_dir(), "removed foreign lock")

    def test_creation_retains_one_name_and_created_uuid_after_naming_failure(self):
        path = self.root / "launch.json"

        def create(*args, **kwargs):
            retained = json.loads(path.read_bytes())
            self.assertEqual(retained["creation"], "possible")
            self.assertEqual(retained["name"], args[1])
            self.assertEqual(kwargs["cwd"], str(self.cwd))
            raise h.HarnessError(
                "fixture naming failed", created_session_id=SID, naming_outcome="uncertain"
            )

        with (
            patch.object(h, "codex_new", side_effect=create) as native,
            patch.object(
                self.api,
                "handle_request",
                side_effect=AssertionError("Codex must not inspect Claude trust"),
            ) as trust_preparation,
            patch("coolname.generate_slug", return_value="calm-lynx") as draw,
        ):
            record = self.api.new_worker_creation(
                h, "codex", "p", "m", "high", cwd=str(self.cwd), receipt_path=str(path)
            )
            self.assertFalse(trust_preparation.called, "Codex must not inspect Claude trust")
            self.assertEqual(record["session_id"], SID)
            self.assertEqual(record["reason"], "naming-unverified")
            self.assertEqual(
                (record["creation"], record["naming"], record["status"]),
                ("created", "uncertain", "uncertain"),
            )
            draw.assert_called_once_with(2)
            with self.assertRaisesRegex(self.api.Unavailable, "creation-receipt-exists"):
                self.api.new_worker_creation(
                    h, "codex", "p", "m", "high", cwd=str(self.cwd), receipt_path=str(path)
                )
            native.assert_called_once()
            draw.assert_called_once()

    def test_worker_request_shapes_refuse_before_effects(self):
        self.seed()
        raw = self.file.read_bytes()
        invalid = [
            self.request(project="not-a-trust-field"),
            self.request(dry_run=None),
            self.request(target={"vendor": "codex"}),
            self.request(target={"vendor": "claude", "session_id": SID}),
            self.request(max_bytes=1024),
            self.request(dry_run=False),
            self.request(dry_run=False, expected_plan_sha256="0" * 64),
            self.request(dry_run=False, correlation="attempt"),
            self.request("worker_name", target={"vendor": "claude", "endpoint": "unix:///fixture"}),
        ]
        for request in invalid:
            result = self.api.handle_request(request, h)
            self.assertEqual(
                (result["status"], result["reason"]), ("invalid", "invalid-request"), request
            )
        self.assertFalse((self.root / "state").exists())
        self.assertEqual(self.file.read_bytes(), raw)

    def test_cli_project_json_and_joint_trust_flags(self):
        base = ["new", "claude", "p", "--model", "m", "--effort", "high", "--cwd", str(self.cwd)]
        for number, initial in enumerate((None, False, True)):
            before = self.seed()
            if initial is not None:
                before["projects"][str(self.cwd)]["hasTrustDialogAccepted"] = initial
                self.file.write_text(json.dumps(before))
            raw, mode = self.file.read_bytes(), self.file.stat().st_mode
            output = io.StringIO()

            def create(*args, **kwargs):
                observed = json.loads(self.file.read_bytes())
                self.assertIs(
                    observed["projects"][str(self.cwd)]["hasTrustDialogAccepted"],
                    True,
                    "automatic trust missing before native launch",
                )
                return SID

            with (
                patch.object(h, "claude_new", side_effect=create) as native,
                patch("coolname.generate_slug", return_value="calm-otter"),
                patch("sys.stdout", output),
            ):
                self.assertEqual(
                    cli.main(
                        base
                        + [
                            "--project",
                            "Team",
                            "--json",
                            "--receipt",
                            str(self.root / f"cli-{number}.json"),
                        ]
                    ),
                    0,
                )
            result = json.loads(output.getvalue())
            native.assert_called_once()
            self.assertEqual(result["name"], "Team-calm-otter")
            self.assertEqual(native.call_args.args[1], result["name"])
            self.assertEqual(
                json.loads(Path(result["receipt"]).read_bytes())["name"], result["name"]
            )
            expected = before
            expected["projects"][str(self.cwd)]["hasTrustDialogAccepted"] = True
            self.assertEqual(
                json.loads(self.file.read_bytes()),
                expected,
                "automatic trust changed unrelated config",
            )
            self.assertEqual(self.file.stat().st_mode, mode)
            if initial is True:
                self.assertEqual(self.file.read_bytes(), raw, "trusted creation rewrote config")
                self.assertTrue(result["trust"]["data"]["trust"]["unchanged"])
        with (
            patch.object(h, "claude_new", side_effect=AssertionError("invalid CLI launched")),
            patch.object(h, "codex_new", side_effect=AssertionError("invalid CLI launched")),
            patch("sys.stderr", io.StringIO()),
        ):
            for flags in (["--managed-directory", str(self.cwd)], ["--trust-plan", "0" * 64]):
                with self.assertRaises(SystemExit):
                    cli.main(base + flags)
            codex = ["new", "codex", *base[2:]]
            with self.assertRaises(SystemExit):
                cli.main(codex + ["--managed-directory", str(self.cwd), "--trust-plan", "0" * 64])

    def test_subdirectory_creation_uses_exact_child_trust_and_refuses_failed_preparation(self):
        (self.cwd / ".git").mkdir()
        subdir = self.cwd / "child"
        subdir.mkdir()
        for number, parent_trust in enumerate((None, False, True)):
            value = self.seed()
            value["projects"][str(self.cwd)]["hasTrustDialogAccepted"] = parent_trust
            self.file.write_text(json.dumps(value))
            with patch.object(h, "claude_new", return_value=SID) as native:
                record = self.api.new_worker_creation(
                    h,
                    "claude",
                    "p",
                    "m",
                    "low",
                    cwd=str(subdir),
                    name="fixture",
                    receipt_path=str(self.root / f"subdir-{number}.json"),
                )
            native.assert_called_once_with("p", "fixture", "m", "low", cwd=str(subdir))
            self.assertEqual(record["creation"], "created")
            value["projects"][str(subdir)] = {"hasTrustDialogAccepted": True}
            self.assertEqual(
                json.loads(self.file.read_bytes()), value, "parent trust influenced exact child"
            )
        refusal = {
            "status": "unavailable",
            "dispatch": "not_started",
            "cleanup": "not_needed",
            "reason": "trust-config-busy",
            "data": {},
        }
        for number, change in enumerate(
            (
                {},
                {"status": "uncertain"},
                {"dispatch": "possible"},
                {"cleanup": "failed"},
                {"reason": "trust-protected-scope"},
            )
        ):
            with (
                patch.object(self.api, "handle_request", return_value=refusal | change),
                patch.object(h, "claude_new") as native,
            ):
                record = self.api.new_worker_creation(
                    h,
                    "claude",
                    "p",
                    "m",
                    "low",
                    cwd=str(subdir),
                    name="fixture",
                    receipt_path=str(self.root / f"refuse-{number}.json"),
                )
            native.assert_not_called()
            self.assertEqual(record["creation"], "not_started")
        initial = self.api.handle_request(self.request(), h)
        with (
            patch.object(self.api, "handle_request", side_effect=[initial, refusal]),
            patch.object(h, "claude_new") as native,
        ):
            record = self.api.new_worker_creation(
                h,
                "claude",
                "p",
                "m",
                "low",
                cwd=str(self.cwd),
                name="fixture",
                receipt_path=str(self.root / "apply-refusal.json"),
            )
        native.assert_not_called()
        self.assertEqual(record["reason"], "trust-config-busy")
        self.assertEqual(record["creation"], "not_started")

    def test_combined_trust_effect_survives_launch_failure_or_refusal(self):
        self.seed()
        receipt_path = self.root / "combined.json"

        def failed_native(*args, **kwargs):
            self.assertIs(
                json.loads(self.file.read_bytes())["projects"][str(self.cwd)][
                    "hasTrustDialogAccepted"
                ],
                True,
            )
            self.assertEqual(json.loads(receipt_path.read_bytes())["creation"], "possible")
            raise h.HarnessError("fixture native failure")

        with patch.object(h, "claude_new", side_effect=failed_native) as native:
            result = self.api.new_worker_creation(
                h,
                "claude",
                "p",
                "m",
                "high",
                cwd=str(self.cwd),
                receipt_path=str(receipt_path),
            )
        native.assert_called_once()
        self.assertEqual((result["status"], result["creation"]), ("uncertain", "possible"))
        self.assertEqual(result["trust"]["status"], "ok")
        self.assertTrue(result["trust"]["data"]["trust"]["applied"])
        self.assertEqual(json.loads(receipt_path.read_bytes())["trust"]["dispatch"], "possible")
        uncertain = {
            "status": "uncertain",
            "dispatch": "possible",
            "reason": "trust-write-unverified",
            "data": {},
        }
        initial = self.api.handle_request(self.request(), h)
        self.assertEqual(initial["status"], "ok")
        with (
            patch.object(self.api, "handle_request", side_effect=[initial, uncertain]),
            patch.object(h, "claude_new", side_effect=AssertionError("uncertain trust launched")),
        ):
            result = self.api.new_worker_creation(
                h,
                "claude",
                "p",
                "m",
                "high",
                cwd=str(self.cwd),
                receipt_path=str(self.root / "uncertain.json"),
            )
        self.assertEqual((result["status"], result["creation"]), ("uncertain", "not_started"))
        original = self.api.handle_request
        for change in ("bit", "config-directory"):
            self.seed()

            def lose_prelaunch(request, module):
                reply = original(request, module)
                self.assertEqual(reply["status"], "ok")
                if request["dry_run"]:
                    return reply
                if change == "bit":
                    self.file.write_text('{"projects":{}}')
                else:
                    raw = self.file.read_bytes()
                    self.config.rename(self.root / "retained-config")
                    self.config.mkdir()
                    self.file.write_bytes(raw)
                    self.file.chmod(0o600)
                return reply

            with (
                patch.object(self.api, "handle_request", side_effect=lose_prelaunch),
                patch.object(
                    h, "claude_new", side_effect=AssertionError(f"unsafe {change} reached launch")
                ),
            ):
                result = self.api.new_worker_creation(
                    h,
                    "claude",
                    "p",
                    "m",
                    "high",
                    cwd=str(self.cwd),
                    receipt_path=str(self.root / f"lost-trust-{change}.json"),
                )
            self.assertEqual((result["status"], result["creation"]), ("uncertain", "not_started"))
            self.assertEqual(result["reason"], "trust-before-launch-unverified")
