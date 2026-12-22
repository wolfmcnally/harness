#!/usr/bin/env python3
"""Isolated cooperative-lock tests. No vendor process or network access."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from _support import PROJECT, SID, load_api, load_harness

sys.path.insert(0, str(PROJECT))
import harness_lock as locks


class LockTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.env = patch.dict(
            os.environ, {"HOME": str(self.root), "HARNESS_STATE_DIR": str(self.root / "locks")}
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.namespace = self.root / "vendor"

    def hold(self, vendor="codex", sid=SID, namespace=None):
        return locks.session_lock(vendor, sid, namespace or self.namespace)

    def child_attempt(self, **changes):
        script = """import sys
sys.path.insert(0, sys.argv[1])
from harness_lock import session_lock, LockUnavailable
try:
    with session_lock("codex", sys.argv[2], sys.argv[3]): print("acquired")
except LockUnavailable as exc: print(exc.reason)
"""
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", **changes)
        return subprocess.run(
            [sys.executable, "-B", "-c", script, str(PROJECT), SID, str(self.namespace)],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout.strip()

    def test_cross_process_and_release(self):
        with self.hold():
            self.assertEqual(self.child_attempt(), "session-busy")
        self.assertEqual(self.child_attempt(), "acquired")
        self.assertEqual(len(list(locks.lock_directory().glob("*.lock"))), 1)

    def test_default_ignores_tmpdir(self):
        del os.environ["HARNESS_STATE_DIR"]
        self.assertEqual(locks.lock_directory(), self.root / ".local/state/harness/locks")
        with self.hold():
            self.assertEqual(
                self.child_attempt(TMPDIR=str(self.root / "other-tmp")), "session-busy"
            )

    def test_identity_canonicalization_and_namespace(self):
        with self.hold():
            with self.assertRaises(locks.LockUnavailable) as failure:
                with self.hold(sid=SID.upper(), namespace=self.namespace / ".." / "vendor"):
                    self.fail("same canonical identity acquired")
            self.assertEqual(failure.exception.reason, "session-busy")
            with self.hold(vendor="claude"), self.hold(namespace=self.root / "other"):
                pass

    def test_modes_and_body_exception(self):
        with self.hold():
            root = locks.lock_directory()
            self.assertEqual(root.stat().st_mode & 0o777, 0o700)
            self.assertEqual(next(root.iterdir()).stat().st_mode & 0o777, 0o600)
        with self.assertRaisesRegex(OSError, "body"):
            with self.hold():
                raise OSError("body")
        with self.hold():
            pass

    def test_unsafe_directory(self):
        root = locks.lock_directory()
        root.mkdir(mode=0o755)
        with self.assertRaisesRegex(locks.LockUnavailable, "unsafe-lock-directory"):
            with self.hold():
                pass
        root.rmdir()
        target = self.root / "target"
        target.mkdir(mode=0o700)
        root.symlink_to(target, target_is_directory=True)
        with self.assertRaisesRegex(locks.LockUnavailable, "unsafe-lock-directory"):
            with self.hold():
                pass

    def test_unsafe_lock_files(self):
        with self.hold():
            lock = next(locks.lock_directory().iterdir())
        lock.chmod(0o644)
        with self.assertRaisesRegex(locks.LockUnavailable, "unsafe-lock-directory"):
            with self.hold():
                pass
        lock.unlink()
        target = self.root / "target"
        target.write_text("keep")
        lock.symlink_to(target)
        with self.assertRaisesRegex(locks.LockUnavailable, "unsafe-lock-directory"):
            with self.hold():
                pass
        self.assertEqual(target.read_text(), "keep")
        lock.unlink()
        os.mkfifo(lock, mode=0o600)
        with self.assertRaisesRegex(locks.LockUnavailable, "unsafe-lock-directory"):
            with self.hold():
                pass


class EntryPointLockTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.h = load_harness()
        cls.api = load_api()

    def setUp(self):
        LockTests.setUp(self)
        patcher = patch.dict(
            os.environ,
            {
                "CLAUDE_CONFIG_DIR": str(self.root / "claude"),
                "CODEX_HOME": str(self.root / "codex"),
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_api_lock_blocks_every_cli_attach_or_mutation(self):
        for vendor in ("claude", "codex"):
            request = {
                "target": {"vendor": vendor, "session_id": SID, "endpoint": "unix:///irrelevant"}
            }
            with self.subTest(vendor=vendor), self.api.core._session_lock(request, self.h):
                for operation, args in (
                    ("steer", ("synthetic",)),
                    ("rename", ("name",)),
                    ("stop", ()),
                ):
                    with (
                        self.subTest(operation=operation),
                        patch.object(self.h, "run", side_effect=AssertionError("native call")),
                        patch.object(
                            self.h.pexpect, "spawn", side_effect=AssertionError("native spawn")
                        ),
                    ):
                        with self.assertRaisesRegex(
                            (self.h.HarnessError, locks.LockUnavailable), "session-busy"
                        ):
                            getattr(self.h, vendor + "_" + operation)(
                                SID,
                                *args,
                                **({"endpoint": "unix:///irrelevant"} if vendor == "codex" else {}),
                            )

    def test_api_lock_blocks_cli_subprocesses_with_fake_vendors(self):
        calls = self.root / "native-calls"
        fake = self.root / "reject-vendor"
        fake.write_text(
            "#!"
            + sys.executable
            + "\nfrom pathlib import Path\n"
            + "Path("
            + repr(str(calls))
            + ").write_text('unexpected')\nraise SystemExit(90)\n"
        )
        fake.chmod(0o700)
        env = dict(
            os.environ,
            HARNESS_CLAUDE_BIN=str(fake),
            HARNESS_CODEX_BIN=str(fake),
            PYTHONDONTWRITEBYTECODE="1",
        )
        for vendor in ("claude", "codex"):
            request = {"target": {"vendor": vendor, "session_id": SID}}
            with self.api.core._session_lock(request, self.h):
                for operation, args in (
                    ("steer", ["synthetic"]),
                    ("rename", ["name"]),
                    ("stop", []),
                    ("snapshot", []),
                ):
                    with self.subTest(vendor=vendor, operation=operation):
                        result = subprocess.run(
                            [
                                sys.executable,
                                "-B",
                                str(PROJECT / "harness"),
                                operation,
                                vendor,
                                SID,
                                *args,
                            ],
                            env=env,
                            text=True,
                            capture_output=True,
                            timeout=5,
                        )
                        self.assertEqual(result.returncode, 1, result.stderr)
                        self.assertIn("session-busy", result.stderr)
                        self.assertFalse(calls.exists(), result.stderr)

    def test_cli_wrapper_blocks_api_before_native_calls(self):
        class Finished(Exception):
            pass

        for vendor, hook in (("claude", "_local_api_module"), ("codex", "_local_api_module")):
            request = {"target": {"vendor": vendor, "session_id": SID}}

            def intercepted(*args):
                with self.assertRaisesRegex(Exception, "session-busy"):
                    with self.api.core._session_lock(request, self.h):
                        self.fail("API bypassed CLI lock")
                raise Finished

            with self.subTest(vendor=vendor), patch.object(self.h, hook, side_effect=intercepted):
                with self.assertRaises(Finished):
                    getattr(self.h, vendor + "_steer")(
                        SID,
                        "synthetic",
                        **({"endpoint": "unix:///irrelevant"} if vendor == "codex" else {}),
                    )


if __name__ == "__main__":
    unittest.main()
