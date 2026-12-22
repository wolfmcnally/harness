#!/usr/bin/env python3
"""Live qualification of `harness` against the installed vendor CLIs.

    python3 tests/live.py claude      # Claude Code only
    python3 tests/live.py codex       # Codex only
    python3 tests/live.py agy         # Antigravity CLI only
    python3 tests/live.py both        # Claude and Codex, Claude first
    python3 tests/live.py all         # Claude, Codex and Antigravity

Options:
    --cwd DIR    directory the test sessions run in (default: the folder that
                 contains this project).
    --cleanup    afterwards remove the test sessions (claude rm / codex delete /
                 agy conversations clean) instead of leaving them stopped or
                 archived, and remove a temporary agy trustedWorkspaces entry
                 added during the run.

Claude and agy creation can set the exact cwd trust entry in the selected real
configuration. An already-trusted entry is not rewritten; an ordinary repository
subdirectory retains native trust verification instead. Separate live-run approval
must name the exact disposable directory, configuration namespace and intended
trust effect. This script never runs in routine gates.

This starts real sessions and spends a little model usage: cheap models, low
effort, and prompts that only ask for literal replies or a list of numbers.
Every check reads the vendor's own records (Claude roster and transcript,
Codex rollout and session index, Antigravity transcript and settings), not the
harness's claims.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import time
import unittest

PROJECT = Path(__file__).resolve().parent.parent
HARNESS = PROJECT / "harness"
UUID_LINE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\n$")
OPTS = argparse.Namespace(cwd=str(PROJECT.parent), cleanup=False)


def harness(*args: str, timeout: float = 240) -> subprocess.CompletedProcess[str]:
    out = subprocess.run(
        [sys.executable, str(HARNESS), *args],
        cwd=OPTS.cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    sys.stderr.write(
        f"    $ harness {' '.join(a if len(a) < 60 else a[:57] + '...' for a in args)}"
        f" -> {out.returncode}\n"
    )
    return out


def harness_rpc(payload: dict, timeout: float = 120) -> dict:
    out = subprocess.run(
        [sys.executable, str(HARNESS), "rpc"],
        cwd=OPTS.cwd,
        input=json.dumps(payload, ensure_ascii=False) + "\n",
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    sys.stderr.write(f"    $ harness rpc {payload.get('operation')} -> {out.returncode}\n")
    if out.returncode != 0:
        raise AssertionError(
            f"rpc {payload.get('operation')} failed ({out.returncode}): {out.stderr.strip()}"
        )
    return json.loads(out.stdout)


def wait_for(what: str, check, timeout: float = 120, interval: float = 1.0):
    deadline = time.monotonic() + timeout
    while True:
        value = check()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError(f"TIMED OUT after {timeout:.0f}s waiting for {what}")
        time.sleep(interval)


def jsonl(path: Path) -> list[dict]:
    if path.suffix == ".zst":
        data = subprocess.run(["zstd", "-dc", str(path)], capture_output=True, check=True).stdout
        lines = data.decode(errors="replace").splitlines()
    else:
        lines = path.read_text(errors="replace").splitlines()
    out = []
    for line in lines:
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def tool_banner(name: str) -> None:
    exe = shutil.which(os.getenv(f"HARNESS_{name.upper()}_BIN", name))
    if exe is None:
        raise unittest.SkipTest(f"{name} is not installed")
    version = subprocess.run([exe, "--version"], capture_output=True, text=True).stdout.strip()
    sys.stderr.write(f"\n[{name}] {exe} :: {version}\n")


class HarnessCase(unittest.TestCase):
    def ok(self, out: subprocess.CompletedProcess[str]) -> str:
        self.assertEqual(
            out.returncode,
            0,
            f"stdout: {out.stdout.strip()}\nstderr: {out.stderr.strip()}",
        )
        return out.stdout

    def ok_uuid(self, out: subprocess.CompletedProcess[str]) -> str:
        stdout = self.ok(out)
        self.assertRegex(stdout, UUID_LINE, "stdout must be exactly one full UUID")
        return stdout.strip()


# ------------------------------------------------------------------ Claude


def claude_roster() -> list[dict]:
    out = subprocess.run(
        ["claude", "agents", "--json", "--all"], capture_output=True, text=True, check=True
    )
    return json.loads(out.stdout)


def claude_job(session_id: str) -> dict | None:
    jobs = [
        j
        for j in claude_roster()
        if j.get("sessionId") == session_id and j.get("kind") == "background"
    ]
    assert len(jobs) <= 1, f"duplicate background jobs for {session_id}: {jobs}"
    return jobs[0] if jobs else None


def claude_transcript(session_id: str) -> list[dict]:
    root = Path(os.getenv("CLAUDE_CONFIG_DIR", "~/.claude")).expanduser() / "projects"
    paths = list(root.rglob(f"{session_id}.jsonl"))
    return jsonl(paths[0]) if paths else []


def claude_texts(session_id: str, role: str) -> list[str]:
    out = []
    for r in claude_transcript(session_id):
        if r.get("type") != role:
            continue
        content = (r.get("message") or {}).get("content")
        if isinstance(content, str):
            out.append(content)
        elif isinstance(content, list):
            out.append(
                "".join(
                    p.get("text", "")
                    for p in content
                    if isinstance(p, dict) and p.get("type") == "text"
                )
            )
    return out


def claude_size(session_id: str) -> str:
    """'ROWS COLS' of the session process's own terminal."""
    pid = claude_job(session_id)["pid"]
    tty = subprocess.run(
        ["ps", "-o", "tty=", "-p", str(pid)], capture_output=True, text=True
    ).stdout.strip()
    flag = "-f" if sys.platform == "darwin" else "-F"
    return subprocess.run(
        ["stty", flag, f"/dev/{tty}", "size"], capture_output=True, text=True
    ).stdout.strip()


def claude_idle(session_id: str) -> bool:
    job = claude_job(session_id)
    return bool(job and job.get("pid") and job.get("status") == "idle")


class ClaudeLive(HarnessCase):
    @classmethod
    def setUpClass(cls):
        tool_banner("claude")

    def test_lifecycle(self):
        tag = secrets.token_hex(3).upper()
        name = f"harness-live-{tag.lower()}"
        sys.stderr.write(f"  [claude] new\n")
        s = self.ok_uuid(
            harness(
                "new",
                "claude",
                f"Reply with exactly: NEW-{tag}",
                "--model",
                "haiku",
                "--name",
                name,
                "--effort",
                "low",
            )
        )
        self.addCleanup(self.cleanup, s)
        job = wait_for("roster entry", lambda: claude_job(s), 30)
        self.assertEqual(job["name"], name)
        wait_for(
            "first reply", lambda: any(f"NEW-{tag}" in t for t in claude_texts(s, "assistant"))
        )
        wait_for("idle", lambda: claude_idle(s))
        size = claude_size(s)
        self.assertRegex(size, r"^\d+ \d+$")

        sys.stderr.write("  [claude] steer (multiline, idle)\n")
        multi = f"This message has three lines.\nReply with exactly: MULTI-{tag}\nNothing else."
        self.assertEqual(self.ok(harness("steer", "claude", s, multi)).strip(), s)
        self.assertEqual(
            claude_texts(s, "user").count(multi),
            1,
            "multiline prompt must arrive as exactly one user message",
        )
        wait_for(
            "multiline reply",
            lambda: any(f"MULTI-{tag}" in t for t in claude_texts(s, "assistant")),
        )
        wait_for("idle", lambda: claude_idle(s))
        self.assertEqual(claude_size(s), size, "steer must not resize the session")

        sys.stderr.write("  [claude] snapshot\n")
        records, pid = len(claude_transcript(s)), claude_job(s)["pid"]
        screen = self.ok(harness("snapshot", "claude", s))
        self.assertIn(f"MULTI-{tag}", screen)
        self.assertLessEqual(len(screen.splitlines()), int(size.split()[0]))
        self.assertEqual(
            len(claude_transcript(s)), records, "snapshot must not add to the transcript"
        )
        self.assertEqual((claude_job(s)["pid"], claude_size(s)), (pid, size))

        sys.stderr.write("  [claude] rename\n")
        renamed = f"{name}-renamed"
        self.ok(harness("rename", "claude", s, renamed))
        self.assertEqual(claude_job(s)["name"], renamed)
        self.assertEqual(claude_size(s), size, "rename must not resize the session")

        sys.stderr.write("  [claude] log\n")
        log = self.ok(harness("log", "claude", s, "--n", "4"))
        self.assertTrue(0 < len(log.splitlines()) <= 4, log)
        self.assertNotIn("api-request", log)

        sys.stderr.write("  [claude] stop, stop again\n")
        self.ok(harness("stop", "claude", s))
        self.assertFalse(claude_job(s).get("pid"), "stopped job must have no process")
        self.ok(harness("stop", "claude", s))
        refused = harness("snapshot", "claude", s)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("won't restart", refused.stderr)
        self.assertFalse(claude_job(s).get("pid"), "snapshot must not restart a stopped session")

        sys.stderr.write("  [claude] steer revives the stopped session\n")
        self.ok(harness("steer", "claude", s, f"Reply with exactly: REVIVED-{tag}"))
        wait_for(
            "revived reply",
            lambda: any(f"REVIVED-{tag}" in t for t in claude_texts(s, "assistant")),
        )
        self.assertTrue(claude_job(s).get("pid"))
        same_name = [j for j in claude_roster() if j.get("name") == renamed]
        self.assertEqual(len(same_name), 1, f"revival must not fork a copy: {same_name}")
        wait_for("idle", lambda: claude_idle(s))
        size = claude_size(s)  # a revived session is a new process with its own terminal

        sys.stderr.write("  [claude] steer while busy\n")
        self.ok(
            harness(
                "steer",
                "claude",
                s,
                "Write the integers from 1 to 1500, one per line, "
                "as plain text with no code block.",
            )
        )
        self.assertEqual(claude_job(s).get("status"), "busy", "precondition: session busy")
        self.ok(harness("steer", "claude", s, f"Also write the word BUSY{tag} on its own line."))
        wait_for(
            "busy-steer reply",
            lambda: any(f"BUSY{tag}" in t for t in claude_texts(s, "assistant")),
            180,
        )
        self.assertEqual(claude_size(s), size, "steer must not resize the session")

        sys.stderr.write("  [claude] stop\n")
        self.ok(harness("stop", "claude", s))
        self.assertFalse(claude_job(s).get("pid"))

    def cleanup(self, session_id: str):
        job = claude_job(session_id)
        if job and job.get("pid"):
            subprocess.run(["claude", "stop", job["id"]], capture_output=True)
        if OPTS.cleanup and job:
            subprocess.run(["claude", "rm", job["id"]], capture_output=True)
        sys.stderr.write(
            f"  [claude] test session: {session_id}"
            f"{' (removed)' if OPTS.cleanup else ' (left stopped)'}\n"
        )


# ------------------------------------------------------------------ Codex


def codex_home() -> Path:
    return Path(os.getenv("CODEX_HOME", "~/.codex")).expanduser()


def codex_state(session_id: str) -> tuple[str, Path | None]:
    for state, sub in (("active", "sessions"), ("archived", "archived_sessions")):
        hits = [
            p
            for pat in (f"*{session_id}.jsonl", f"*{session_id}.jsonl.zst")
            for p in (codex_home() / sub).rglob(pat)
        ]
        if hits:
            return state, hits[0]
    return "absent", None


def codex_records(session_id: str) -> list[dict]:
    _, path = codex_state(session_id)
    return jsonl(path) if path else []


def codex_texts(session_id: str, role: str) -> list[str]:
    out = []
    for r in codex_records(session_id):
        p = r.get("payload") or {}
        if (
            r.get("type") == "response_item"
            and p.get("type") == "message"
            and p.get("role") == role
        ):
            out.append(
                "".join(c.get("text", "") for c in p.get("content") or [] if isinstance(c, dict))
            )
    return out


def codex_events(session_id: str) -> list[str]:
    return [
        (r.get("payload") or {}).get("type")
        for r in codex_records(session_id)
        if r.get("type") == "event_msg"
    ]


def codex_idle(session_id: str) -> bool:
    ev = [
        e
        for e in codex_events(session_id)
        if e in ("task_started", "task_complete", "turn_aborted")
    ]
    return bool(ev) and ev[-1] != "task_started"


def codex_name(session_id: str) -> str | None:
    name = None
    for r in jsonl(codex_home() / "session_index.jsonl"):
        if r.get("id") == session_id:
            name = r.get("thread_name")
    return name


def codex_config_model() -> str | None:
    cfg = codex_home() / "config.toml"
    if cfg.is_file():
        m = re.search(r'(?m)^model\s*=\s*"([^"]+)"', cfg.read_text())
        return m.group(1) if m else None
    return None


class CodexLive(HarnessCase):
    @classmethod
    def setUpClass(cls):
        tool_banner("codex")

    def test_lifecycle(self):
        tag = secrets.token_hex(3).upper()
        name = f"harness-live-{tag.lower()}"
        model = codex_config_model()
        args = ["--name", name, "--effort", "low"] + (["--model", model] if model else [])
        # Long enough to still be running at detach: exercises "Run in background".
        sys.stderr.write("  [codex] new (detaches mid-turn)\n")
        s = self.ok_uuid(
            harness(
                "new",
                "codex",
                "Write the integers from 1 to 800, one per line, "
                f"as plain text with no code block. Then on the final line write: NEW-{tag}",
                *args,
            )
        )
        self.addCleanup(self.cleanup, s)
        self.assertEqual(codex_state(s)[0], "active")
        self.assertEqual(codex_name(s), name)
        wait_for("first turn to finish", lambda: codex_idle(s), 180)
        self.assertNotIn("turn_aborted", codex_events(s), "detaching must not abort the turn")
        self.assertTrue(any(f"NEW-{tag}" in t for t in codex_texts(s, "assistant")))

        sys.stderr.write("  [codex] steer (multiline, idle)\n")
        multi = f"This message has three lines.\nReply with exactly: MULTI-{tag}\nNothing else."
        self.assertEqual(self.ok(harness("steer", "codex", s, multi)).strip(), s)
        self.assertEqual(
            codex_texts(s, "user").count(multi),
            1,
            "multiline prompt must arrive as exactly one user message",
        )
        wait_for(
            "multiline reply", lambda: any(f"MULTI-{tag}" in t for t in codex_texts(s, "assistant"))
        )
        wait_for("idle", lambda: codex_idle(s))

        sys.stderr.write("  [codex] snapshot\n")
        users = len(codex_texts(s, "user"))
        screen = self.ok(harness("snapshot", "codex", s, "--cols", "120", "--rows", "30"))
        self.assertIn(f"MULTI-{tag}", screen)
        self.assertLessEqual(len(screen.splitlines()), 30)
        self.assertEqual(len(codex_texts(s, "user")), users, "snapshot must send no input")
        self.assertTrue(codex_idle(s))

        sys.stderr.write("  [codex] steer while busy\n")
        self.ok(
            harness(
                "steer",
                "codex",
                s,
                "Write the integers from 1 to 1500, one per line, "
                "as plain text with no code block.",
            )
        )
        self.assertFalse(codex_idle(s), "precondition: turn still running")
        self.ok(
            harness(
                "steer", "codex", s, f"Also write the word BUSY{tag} on its own line at the end."
            )
        )
        wait_for("busy turn to finish", lambda: codex_idle(s), 240)
        self.assertNotIn("turn_aborted", codex_events(s))
        self.assertTrue(any(f"BUSY{tag}" in t for t in codex_texts(s, "assistant")))

        sys.stderr.write("  [codex] rename\n")
        renamed = f"{name}-renamed"
        self.ok(harness("rename", "codex", s, renamed))
        self.assertEqual(codex_name(s), renamed)

        sys.stderr.write("  [codex] log\n")
        log = self.ok(harness("log", "codex", s, "--n", "4"))
        self.assertTrue(0 < len(log.splitlines()) <= 4, log)

        sys.stderr.write("  [codex] stop, stop again\n")
        self.ok(harness("stop", "codex", s))
        self.assertEqual(codex_state(s)[0], "archived")
        self.ok(harness("stop", "codex", s))
        refused = harness("snapshot", "codex", s)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("snapshot-active-storage-required", refused.stderr)
        self.assertEqual(codex_state(s)[0], "archived", "snapshot must not unarchive")

        sys.stderr.write("  [codex] archived steer revives through the shared path\n")
        self.ok(harness("steer", "codex", s, f"Reply with exactly: REVIVED-{tag}"))
        self.assertEqual(codex_state(s)[0], "active", "steer must unarchive and resume")
        wait_for(
            "revived reply",
            lambda: any(f"REVIVED-{tag}" in t for t in codex_texts(s, "assistant")),
            240,
        )

    def cleanup(self, session_id: str):
        if codex_state(session_id)[0] == "active":
            subprocess.run(["codex", "archive", session_id], capture_output=True)
        if OPTS.cleanup:
            subprocess.run(["codex", "delete", "--force", session_id], capture_output=True)
        sys.stderr.write(
            f"  [codex] test session: {session_id}"
            f"{' (deleted)' if OPTS.cleanup else ' (left archived)'}\n"
        )


# ------------------------------------------------------------------ Antigravity


def agy_home() -> Path:
    return Path(os.getenv("HARNESS_AGY_HOME", "~/.gemini")).expanduser()


def agy_config_dir() -> Path:
    return agy_home() / "antigravity-cli"


def agy_settings_path() -> Path:
    return agy_config_dir() / "settings.json"


def agy_settings() -> dict:
    path = agy_settings_path()
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def agy_transcript_path(session_id: str) -> Path:
    return (
        agy_config_dir() / "brain" / session_id / ".system_generated" / "logs" / "transcript.jsonl"
    )


def agy_records(session_id: str) -> list[dict]:
    path = agy_transcript_path(session_id)
    return jsonl(path) if path.is_file() else []


def agy_texts(session_id: str, row_type: str, source: str) -> list[str]:
    out = []
    for row in agy_records(session_id):
        if row.get("type") == row_type and row.get("source") == source:
            content = row.get("content")
            if isinstance(content, str):
                out.append(content)
    return out


def agy_observe(session_id: str) -> dict:
    return harness_rpc(
        {
            "protocol": "harness.v1",
            "operation": "observe",
            "target": {"vendor": "agy", "session_id": session_id},
        }
    )


def agy_idle(session_id: str) -> bool:
    reply = agy_observe(session_id)
    return (
        reply.get("status") == "ok"
        and reply.get("data", {}).get("activity", {}).get("state") == "idle"
    )


def agy_remove_trusted_workspace(canonical_cwd: str) -> None:
    path = agy_settings_path()
    if not path.is_file():
        return
    data = json.loads(path.read_text(encoding="utf-8"))
    trusted = data.get("trustedWorkspaces")
    if not isinstance(trusted, list) or canonical_cwd not in trusted:
        return
    data["trustedWorkspaces"] = [entry for entry in trusted if entry != canonical_cwd]
    body = (
        json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")
    tmp = path.with_name(f".live-cleanup-{secrets.token_hex(6)}.json")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


class AgyLive(HarnessCase):
    @classmethod
    def setUpClass(cls):
        tool_banner("agy")

    def test_lifecycle(self):
        tag = secrets.token_hex(3).upper()
        name = f"harness-live-{tag.lower()}"
        model = os.getenv("HARNESS_AGY_LIVE_MODEL", "gemini-4-neon")
        canonical_cwd = str(Path(OPTS.cwd).resolve(strict=True))
        before_settings = agy_settings()
        pre_trusted = canonical_cwd in before_settings.get("trustedWorkspaces", [])
        if OPTS.cleanup and not pre_trusted:
            self.addCleanup(agy_remove_trusted_workspace, canonical_cwd)

        sys.stderr.write("  [agy] new (default verified Auto mode)\n")
        created_raw = self.ok(
            harness(
                "new",
                "agy",
                "--model",
                model,
                "--effort",
                "low",
                "--name",
                name,
                "--cwd",
                canonical_cwd,
                "--json",
                f"Reply with exactly: NEW-{tag}",
            )
        )
        created = json.loads(created_raw)
        self.assertEqual(created.get("status"), "ok", created)
        s = created["session_id"]
        self.assertRegex(s + "\n", UUID_LINE)
        self.addCleanup(self.cleanup, s)
        self.assertEqual(
            created.get("creation_settings", {}).get("execution_mode"), "auto", created
        )
        after_settings = agy_settings()
        self.assertIn(canonical_cwd, after_settings.get("trustedWorkspaces", []))
        for key, value in before_settings.items():
            if key != "trustedWorkspaces":
                self.assertEqual(after_settings.get(key), value)
        wait_for(
            "first agy reply",
            lambda: any(f"NEW-{tag}" in t for t in agy_texts(s, "PLANNER_RESPONSE", "MODEL")),
        )
        wait_for("agy idle", lambda: agy_idle(s))

        sys.stderr.write("  [agy] observe/activity and read-only permission schema\n")
        observed = agy_observe(s)
        self.assertEqual(observed["status"], "ok")
        self.assertTrue(observed["data"]["exists"])
        self.assertEqual(observed["data"]["activity"]["state"], "idle")
        self.assertEqual(observed["data"]["permissions"]["schema"], "harness.agy-permissions.v1")
        self.assertEqual(observed["data"]["permissions"]["resolution"], "unavailable")

        sys.stderr.write("  [agy] steer (multiline, idle) + reconcile receipt\n")
        multi = f"This message has three lines.\nReply with exactly: MULTI-{tag}\nNothing else."
        steered = json.loads(self.ok(harness("steer", "agy", s, multi)))
        self.assertEqual(steered["status"], "ok", steered)
        correlation = steered["correlation"]
        wait_for(
            "multiline agy reply",
            lambda: any(f"MULTI-{tag}" in t for t in agy_texts(s, "PLANNER_RESPONSE", "MODEL")),
        )
        wait_for("agy idle after multiline", lambda: agy_idle(s))
        reconciled = harness_rpc(
            {
                "protocol": "harness.v1",
                "operation": "reconcile",
                "target": {"vendor": "agy", "session_id": s},
                "correlation": correlation,
                "prompt": multi,
            }
        )
        self.assertEqual(reconciled["dispatch"], "confirmed", reconciled)
        self.assertEqual(reconciled["evidence"][0]["payload_transform"], "agy-user-request-v1")

        sys.stderr.write("  [agy] settings read/update and context\n")
        settings_before = json.loads(self.ok(harness("settings", "agy", s)))
        self.assertEqual(settings_before["status"], "ok", settings_before)
        self.assertEqual(settings_before["data"]["settings"]["execution_mode"], "auto")
        self.assertEqual(settings_before["data"]["settings"]["effort"], "low")
        settings_updated = json.loads(self.ok(harness("settings", "agy", s, "--effort", "medium")))
        self.assertEqual(settings_updated["status"], "ok", settings_updated)
        settings_after = json.loads(self.ok(harness("settings", "agy", s)))
        self.assertEqual(settings_after["data"]["settings"]["effort"], "medium")
        context = json.loads(self.ok(harness("context", "agy", s)))
        self.assertEqual(context["status"], "ok", context)
        self.assertIsInstance(context["data"]["context"]["used_tokens"], int)
        self.assertGreater(context["data"]["context"]["capacity_tokens"], 0)

        sys.stderr.write("  [agy] cancel active turn + native log (1.5.22 canceled rows)\n")
        busy = json.loads(
            self.ok(
                harness(
                    "steer",
                    "agy",
                    s,
                    "Write the integers from 1 to 1500, one per line, "
                    "as plain text with no code block.",
                )
            )
        )
        self.assertEqual(busy["status"], "ok", busy)
        cancelled = json.loads(self.ok(harness("cancel", "agy", s)))
        self.assertEqual(cancelled["status"], "ok", cancelled)
        wait_for("agy idle after cancel", lambda: agy_idle(s))
        log = self.ok(harness("log", "agy", s, "--n", "4"))
        self.assertTrue(0 < len(log.splitlines()) <= 4, log)

        sys.stderr.write("  [agy] compact / compact-status\n")
        compact_out = harness("compact", "agy", s)
        compact_reply = json.loads(compact_out.stdout)
        if compact_reply.get("reason") != "agy-compact-unadvertised":
            boundary_id = compact_reply["data"]["compaction"]["boundary_id"]

            def compact_done():
                status_reply = harness_rpc(
                    {
                        "protocol": "harness.v1",
                        "operation": "compact_status",
                        "target": {"vendor": "agy", "session_id": s},
                        "compaction": {"boundary_id": boundary_id},
                    }
                )
                return status_reply["data"]["compaction"]["terminal"] == "completed"

            wait_for("agy compaction checkpoint", compact_done, 120)
            wait_for("agy idle after compact", lambda: agy_idle(s))

        sys.stderr.write("  [agy] stop, stop again, observe unknown\n")
        stopped = json.loads(self.ok(harness("stop", "agy", s)))
        self.assertEqual(stopped["status"], "ok", stopped)
        self.assertEqual(stopped["cleanup"], "ok", stopped)
        stopped_again = json.loads(self.ok(harness("stop", "agy", s)))
        self.assertEqual(stopped_again["status"], "ok", stopped_again)
        after_stop = agy_observe(s)
        self.assertTrue(after_stop["data"]["exists"])
        self.assertEqual(after_stop["data"]["activity"]["state"], "unknown")

        sys.stderr.write("  [agy] steer revives same UUID without replaying old prompts\n")
        before_user_count = len(agy_texts(s, "USER_INPUT", "USER_EXPLICIT"))
        revived = json.loads(
            self.ok(harness("steer", "agy", s, f"Reply with exactly: REVIVED-{tag}"))
        )
        self.assertEqual(revived["status"], "ok", revived)
        wait_for(
            "revived agy reply",
            lambda: any(f"REVIVED-{tag}" in t for t in agy_texts(s, "PLANNER_RESPONSE", "MODEL")),
        )
        wait_for("agy idle after revival", lambda: agy_idle(s))
        self.assertEqual(
            len(agy_texts(s, "USER_INPUT", "USER_EXPLICIT")),
            before_user_count + 1,
            "revival must send only the new prompt and never replay earlier input",
        )
        revived_settings = json.loads(self.ok(harness("settings", "agy", s)))
        self.assertEqual(revived_settings["data"]["settings"]["effort"], "medium")
        self.assertEqual(revived_settings["data"]["settings"]["execution_mode"], "auto")

        sys.stderr.write("  [agy] sessions discovery\n")
        listed = json.loads(self.ok(harness("sessions", "agy")))
        self.assertEqual(len(listed["providers"]), 1, listed)
        agy_page = listed["providers"][0]
        self.assertEqual(agy_page["status"], "ok", agy_page)
        self.assertTrue(agy_page["data"]["native_discovery_complete"], agy_page)
        self.assertIn(s, {row["session_id"] for row in agy_page["data"]["sessions"]})

        sys.stderr.write("  [agy] final stop\n")
        final_stop = json.loads(self.ok(harness("stop", "agy", s)))
        self.assertEqual(final_stop["status"], "ok", final_stop)
        self.assertEqual(final_stop["cleanup"], "ok", final_stop)

    def cleanup(self, session_id: str):
        harness("stop", "agy", session_id)
        if OPTS.cleanup:
            exe = os.getenv("HARNESS_AGY_BIN", "agy")
            subprocess.run(
                [exe, "conversations", "clean", "--yes", session_id],
                capture_output=True,
                text=True,
            )
        sys.stderr.write(
            f"  [agy] test session: {session_id}"
            f"{' (cleaned)' if OPTS.cleanup else ' (left stopped)'}\n"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("harness", choices=["claude", "codex", "agy", "both", "all"])
    parser.add_argument("--cwd", default=OPTS.cwd)
    parser.add_argument("--cleanup", action="store_true")
    args = parser.parse_args()
    OPTS.cwd, OPTS.cleanup = str(Path(args.cwd).resolve()), args.cleanup
    cases = {
        "claude": [ClaudeLive],
        "codex": [CodexLive],
        "agy": [AgyLive],
        "both": [ClaudeLive, CodexLive],
        "all": [ClaudeLive, CodexLive, AgyLive],
    }[args.harness]
    suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromTestCase(c) for c in cases)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
