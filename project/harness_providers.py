"""Claude and Codex delivery, revival, renaming, observation, snapshots, and CLI wrappers."""

from __future__ import annotations

from contextlib import ExitStack, nullcontext
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import select
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace
import uuid


def _load_sibling(module_name: str, filename: str):
    cached = sys.modules.get(module_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(
        module_name, Path(__file__).resolve().with_name(filename)
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    return module


_core = _load_sibling("harness_core", "harness_core.py")
_storage = _load_sibling("harness_storage", "harness_storage.py")


def _claude_session_dir(h, sid, budget):
    """The session's latest native project context, for a rosterless resume only.

    Claude's own prompt history (history.jsonl) records the session's project on
    every prompt; unlike transcript record cwds it does not follow the agent's shell,
    and it records a real move (a resume from another directory). Only the project,
    sessionId and timestamp fields are read; prompt text is never kept or reflected.
    """
    latest, projects = None, {}
    path = h.claude_home() / "history.jsonl"
    try:
        with path.open("rb") as stream:
            for raw in stream:
                budget.left()
                if sid.encode() not in raw:
                    continue
                try:
                    record = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(record, dict) or record.get("sessionId") != sid:
                    continue
                project, stamp = record.get("project"), record.get("timestamp")
                if isinstance(project, str) and project and type(stamp) is int:
                    if latest is None or stamp > latest:
                        latest, projects = stamp, {}
                    if stamp == latest:
                        projects[os.path.realpath(project)] = project
    except OSError:
        projects = {}
    if not projects:
        raise _core.Unavailable("session-context-unavailable")
    if len(projects) > 1:
        # Equal latest stamps naming different real directories: never pick by order.
        raise _core.Unavailable("session-context-ambiguous")
    return next(iter(projects.values()))


def _claude_worktree(path, budget):
    """The worktree Claude's own transcript names for the session, or None.

    Claude writes worktree-state records (worktreeSession.worktreePath) into the
    transcript of a --worktree session. Only identical repeated markers have been
    observed: they carry no timestamp and no clearing form is known. So any marker
    that is unparseable, lacks an absolute worktree path, or names a second directory leaves
    the context unresolved and refuses rather than choosing one by file order.
    """
    paths = set()

    def scan(raw):
        if b'"worktree-state"' not in raw:
            return
        try:
            record = json.loads(raw)
        except ValueError:
            raise _core.Unavailable("session-context-ambiguous") from None
        if not isinstance(record, dict) or record.get("type") != "worktree-state":
            return
        state = record.get("worktreeSession")
        worktree = state.get("worktreePath") if isinstance(state, dict) else None
        # Only a nonempty absolute native path names a directory; a relative one
        # would resolve against Harness's own cwd.
        if not (isinstance(worktree, str) and os.path.isabs(worktree) and "\0" not in worktree):
            raise _core.Unavailable("session-context-ambiguous")
        paths.add(os.path.realpath(worktree))

    try:
        stream = path.open("rb")
    except OSError:
        raise _core.Unavailable("session-context-unavailable") from None
    if path.suffix == ".zst":
        process = None
        try:
            process = _storage._open_zstd(
                [], stdin=stream, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
            )
            out = process.stdout
            pending = bytearray()
            total = 0
            limit = 64 * 1024 * 1024
            while True:
                budget.left()
                ready, _, _ = select.select([out], [], [], min(0.05, budget.left()))
                if not ready:
                    continue
                part = os.read(out.fileno(), 65536)
                if not part:
                    _storage._zstd_eof(process, budget)
                    if pending:
                        scan(bytes(pending))
                    break
                total += len(part)
                if total > limit:
                    raise _core.Unavailable("session-context-unavailable")
                pending.extend(part)
                while True:
                    cut = pending.find(b"\n")
                    if cut < 0:
                        break
                    line = bytes(pending[:cut])
                    del pending[: cut + 1]
                    scan(line)
        except _core.Unavailable as exc:
            if str(exc) == "session-context-ambiguous":
                raise
            raise _core.Unavailable("session-context-unavailable") from None
        except OSError:
            raise _core.Unavailable("session-context-unavailable") from None
        finally:
            if process is not None:
                if process.stdout is not None:
                    process.stdout.close()
                if process.poll() is None:
                    process.kill()
                    try:
                        process.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        pass
            stream.close()
    else:
        with stream:
            for raw in stream:
                budget.left()
                scan(raw)
    if len(paths) > 1:
        raise _core.Unavailable("session-context-ambiguous")
    return next(iter(paths), None)


def _claude_ready(request, h, budget, result):
    """The one Claude revival path: return the live background job, waking it if needed.

    Identity is the full session UUID with exactly one native storage. A stopped job
    respawns in its own native context; a rosterless session resumes in its native
    project directory. No stamp is carried between operations: the caller binds input
    to the returned live process with _claude_post_identity.
    """
    resolved_cli = shutil.which(h.cli("claude"))
    _core.require_qualified_runtime_if_pinned("claude", resolved_cli or h.cli("claude"))
    sid = request["target"]["session_id"]
    lifecycle = result["data"].setdefault("lifecycle", {})
    wake = lifecycle.setdefault("wake", {"attempted": False, "outcome": "not_requested"})
    path, _ = _storage._locate(request, h, budget, result)
    rows = [row for row in _core._roster(h, budget) if row.get("sessionId") == sid]
    if len(rows) > 1:
        raise _core.Unavailable("ambiguous-native-identity")
    row = rows[0] if rows else None
    if row and row.get("pid") is not None and not _core._pid(row.get("pid")):
        raise _core.Unavailable("native-schema")
    if row and row.get("kind") != "background" and not _core._pid(row.get("pid")):
        row = None  # a closed terminal session is saved history; resume it
    if row and row.get("kind") != "background":
        result["data"]["observed_native_identity"] = {
            "native_id": _core._string(row.get("id"), 200),
            "start_identity": _core._start_identity(row.get("startedAt")),
        }
        raise _core.Unavailable(
            "interactive-claude-management-id-unsupported"
            if not row.get("id")
            else "interactive-claude-input-unsupported"
        )
    if row and _core._pid(row.get("pid")):
        result["data"]["native_identity"] = _core._native_identity(row)
        return row
    if row:
        if row.get("id") != sid[:8]:
            raise _core.Unavailable("native-identity-mismatch")
        argv, cwd = ["respawn", row["id"]], None
    else:
        if path is None:
            raise _core.Unavailable("unknown-session")
        cwd = _claude_session_dir(h, sid, budget)
        worktree = _claude_worktree(path, budget)
        if worktree is not None and os.path.realpath(worktree) != os.path.realpath(cwd):
            # A respawned --worktree job records its launch root in history while it
            # works in the worktree: neither source settles the context, so refuse.
            raise _core.Unavailable("session-context-ambiguous")
        if not Path(cwd).is_dir():
            raise _core.Unavailable("session-workspace-unavailable")
        argv = ["--bg", "--resume", sid]
    wake.update(attempted=True, outcome="possible", method=argv[0])
    try:
        output = _core._run(h, "claude", argv, budget, cwd=cwd, merge_stderr=True)
    except _core.Unavailable as exc:
        if str(exc) == "native-refused":
            raise _core.Unavailable("native-wake-failed") from None
        raise
    if copy := h.CLAUDE_COPY_RE.search(output.decode("utf-8", "replace")):
        # Report the copy; stopping or removing a session is a separate action.
        wake.update(outcome="copy_refused", copied_native_id=copy.group(1))
        raise _core.Unavailable("native-copy-refused")
    delay = 0.1
    while True:
        rows = [entry for entry in _core._roster(h, budget) if entry.get("sessionId") == sid]
        if len(rows) > 1:
            raise _core.Unavailable("ambiguous-native-identity")
        if rows and _core._pid(rows[0].get("pid")):
            observed = rows[0]
            identity = _core._native_identity(observed)
            result["data"]["observed_native_identity"] = identity
            if observed.get("kind") != "background":
                raise _core.Unavailable("interactive-claude-input-unsupported")
            if identity["native_id"] != sid[:8]:
                raise _core.Unavailable("native-identity-mismatch")
            result["data"]["native_identity"] = identity
            result["data"].pop("observed_native_identity", None)
            wake["outcome"] = "confirmed"
            result["data"]["revived"] = True
            return observed
        time.sleep(min(delay, budget.left()))
        delay = min(0.5, delay * 1.5)


def _claude_input_status(row):
    """Refuse input unless Claude itself reports the live job idle or busy.

    Claude's roster status reads "waiting" while the frontend shows a plan-approval,
    question or permission dialog (measured for ExitPlanMode, AskUserQuestion and a
    Bash permission prompt), and a dialog's default action takes Enter. Busy input is
    queued natively; any other or missing status is unknown and refuses.
    """
    status = row.get("status")
    if status == "waiting":
        raise _core.Unavailable("native-dialog-pending")
    if status not in ("idle", "busy"):
        raise _core.Unavailable("native-status-unknown")


def _claude_reported_job(request, h, budget, job):
    """The live job's roster row once it reports a status (a fresh wake briefly omits it)."""
    sid = request["target"]["session_id"]
    deadline = time.monotonic() + min(2.0, budget.left())
    while job.get("status") is None and time.monotonic() < deadline:
        time.sleep(0.1)
        rows = [row for row in _core._roster(h, budget) if row.get("sessionId") == sid]
        if len(rows) != 1:
            raise _core.Unavailable(
                "ambiguous-native-identity" if rows else "native-identity-unavailable"
            )
        if any(rows[0].get(k) != job.get(k) for k in ("id", "pid", "startedAt")):
            raise _core.Unavailable("native-identity-changed")
        job = rows[0]
    return job


def _claude_post_identity(request, h, budget, job, result):
    sid = request["target"]["session_id"]
    rows = [row for row in _core._roster(h, budget) if row.get("sessionId") == sid]
    if len(rows) != 1:
        raise _core.Unavailable(
            "ambiguous-native-identity" if rows else "native-identity-unavailable"
        )
    row = rows[0]
    identity = _core._native_identity(row)
    if (
        job.get("sessionId") != sid
        or row.get("kind") != "background"
        or not _core._pid(row.get("pid"))
        or _core._pid(row.get("pid")) != _core._pid(job.get("pid"))
        or identity != _core._native_identity(job)
    ):
        result["data"]["observed_native_identity"] = identity
        result["data"].setdefault("lifecycle", {}).setdefault("attach", {}).update(
            outcome="identity_changed", same_session_revival_possible=True
        )
        if not result["data"].get("revived", False):
            result["data"].pop("native_identity", None)
        raise _core.Unavailable("native-identity-changed")
    result["data"]["native_identity"] = identity
    result["data"].pop("observed_native_identity", None)
    result["data"].setdefault("lifecycle", {}).setdefault("attach", {})["outcome"] = (
        "identity_verified"
    )
    # Rechecked on this last roster read before input; the attach viewer sent nothing.
    _claude_input_status(row)


def _codex_unarchive(request, h, budget, result):
    lifecycle = result["data"]["lifecycle"]
    # The headless unarchive command has no qualified explicit-endpoint option.
    # It is safe only when the existing default daemon identifies this route.
    version = json.loads(_core._run(h, "codex", ["app-server", "daemon", "version"], budget))
    if (
        not isinstance(version, dict)
        or version.get("status") != "running"
        or version.get("socketPath") != request["target"]["endpoint"][7:]
    ):
        raise _core.Unavailable("endpoint-unarchive-unqualified")
    operation = lifecycle["unarchive"]
    operation.update(attempted=True, outcome="possible")
    _core._run(h, "codex", ["unarchive", request["target"]["session_id"]], budget)
    _, state = _storage._locate(request, h, budget, result)
    if state != "active":
        raise _core.Unavailable("unarchive-state-unverified")
    operation["outcome"] = "confirmed"


def _require_delivery_reserve(request, budget):
    payload_bytes = len(request["prompt"].encode("utf-8"))
    reserve = {
        "paste_seconds": 0.5 + payload_bytes / 8192,
        "closing_seconds": 0.25,
        "receipt_seconds": 2.0,
        "cleanup_seconds": 1.5 if request["target"]["vendor"] == "claude" else 3.0,
    }
    if (
        budget.left()
        < reserve["paste_seconds"] + reserve["closing_seconds"] + reserve["cleanup_seconds"] + 0.8
    ):
        raise _core.Unavailable("deadline-reserve-insufficient")
    return reserve


def _deliver(request, h, budget, result):
    if request["target"]["vendor"] == "codex":
        return _codex_deliver(request, h, budget, result)
    with _core._session_lock(request, h):
        _claude_deliver_locked(request, h, budget, result)


CLAUDE_SUBMIT_SETTLE = 1.0


CLAUDE_SUBMIT_RETRIES = 8


def _claude_confirm_submit(request, h, budget, result, boundary, p, job, paste_state, reserve):
    """Observe that Enter submitted the paste; repeat only the submit key while it has not.

    A freshly respawned Claude can leave a completed bracketed paste in its composer and
    ignore the first Enter. Only within this operation, through the same viewer, and only
    while the same verified process still reports idle with no native evidence of this
    input past the pre-input fence, Enter is written again; a busy or changed worker means
    a submission may be under way, so retrying stops. The payload is never written twice,
    and without a fence nothing is retried.
    """
    lifecycle = result["data"]["lifecycle"]
    paste_state["submit_attempts"] = 1
    lifecycle["staged_draft"] = "enter_sent"
    if boundary is None:
        return
    floor = reserve["cleanup_seconds"] + reserve["closing_seconds"]
    while True:
        settle = time.monotonic() + CLAUDE_SUBMIT_SETTLE
        while True:
            try:
                remaining = budget.left()
            except TimeoutError:
                return
            if time.monotonic() >= settle or remaining <= floor:
                break
            window = {"partial": False, "truncated": False}
            try:
                evidence = _storage._appended_evidence(request, h, budget, window, boundary)
            except (_core.Unavailable, OSError, TimeoutError):
                result["partial"] = True
                return
            if evidence:
                _storage._receipt(result, evidence)
                lifecycle["staged_draft"] = (
                    "submitted" if result["dispatch"] == "confirmed" else "queued"
                )
                return
            wait = min(0.1, max(0, settle - time.monotonic()), max(0, remaining - floor))
            if not h.pump(p, wait):
                raise _core.Unavailable("native-terminal-exited")
        try:
            remaining = budget.left()
        except TimeoutError:
            return
        if paste_state["submit_attempts"] > CLAUDE_SUBMIT_RETRIES or remaining <= floor:
            return
        try:
            current = _control_claude_job(h, request, budget, job, require_idle=True)
        except (_core.Unavailable, TimeoutError):
            return
        if current.get("pid") != job.get("pid"):
            return
        h.send_terminal(p, "\r")
        paste_state["submit_attempts"] += 1


def _claude_deliver_locked(request, h, budget, result):
    """Lock-held Claude delivery core shared by harness.v1 and the human CLI."""
    result["data"].update(revived=False)
    mechanical = _core._mechanical(result)
    lifecycle = {
        "setup": {"attempted": True, "outcome": "possible"},
        "wake": {"attempted": False, "outcome": "not_requested"},
        "unarchive": {"attempted": False, "outcome": "not_requested"},
    }
    result["data"]["lifecycle"] = lifecycle
    sid = request["target"]["session_id"]
    job = _claude_ready(request, h, budget, result)
    if job.get("sessionId") != sid:
        raise _core.Unavailable("native-identity-mismatch")
    # A pending dialog refuses before any viewer attaches, so no key reaches it.
    job = _claude_reported_job(request, h, budget, job)
    _claude_input_status(job)
    lifecycle["attach"] = {
        "attempted": True,
        "outcome": "possible",
        "same_session_revival_possible": True,
    }
    result["cleanup"] = "unknown"
    p, capture = h.claude_attach(job)
    lifecycle["attach"]["outcome"] = "attached"
    mechanical["stages"]["attach"] = "completed"
    boundary, reserve, failure = None, None, None
    paste_state = {}
    lifecycle["paste"] = paste_state
    try:
        _claude_post_identity(request, h, budget, job, result)
        reserve = _require_delivery_reserve(request, budget)
        mandatory = (
            reserve["paste_seconds"] + reserve["closing_seconds"] + reserve["cleanup_seconds"] + 0.8
        )
        boundary = _storage._optional_boundary(request, h, budget, result, mandatory)
        lifecycle["setup"]["outcome"] = "confirmed"

        def before_write():
            result["dispatch"], result["status"] = "possible", "uncertain"
            result["reason"] = "input-evidence-unresolved"

        h.paste(
            p,
            request["prompt"],
            stage_state=paste_state,
            before_write=before_write,
            paste_timeout=reserve["paste_seconds"],
        )
        mechanical["stages"]["paste_submit"] = "completed"
        _claude_confirm_submit(request, h, budget, result, boundary, p, job, paste_state, reserve)
        h.send_control(p, "x")
        h.send_control(p, "s")
        mechanical["stages"]["send_now"] = "completed"
    except Exception as exc:
        failure = exc
        mechanical["errors"].append({"stage": "input", "reason": _core._mechanical_error(exc)})
    finally:
        if paste_state.get("started") and not paste_state.get("enter_sent"):
            lifecycle["staged_draft"] = "retained"
            lifecycle["stage_uncertainty"] = (
                "full" if paste_state.get("body_complete") else "partial"
            )
        # Detach only this viewer, even after partial input; never send more
        # submission keys or controls that interrupt the background worker.
        try:
            if not paste_state.get("started") and failure is not None:
                mechanical["stages"]["detach"] = "skipped-before-input-error"
            elif not paste_state.get("started") or paste_state.get("closing_marker") == "complete":
                if h.detach_claude(p) is False:
                    raise _core.Unavailable("detach-unverified")
                mechanical["stages"]["detach"] = "completed"
            else:
                mechanical["stages"]["detach"] = "skipped-unclosed-paste"
            result["cleanup"] = "ok"
        except Exception as exc:
            result["cleanup"] = "failed"
            mechanical["errors"].append({"stage": "detach", "reason": _core._mechanical_error(exc)})
            if failure is None:
                failure = exc
        try:
            h.close_tui(p)
        except Exception as exc:
            result["cleanup"] = "failed"
            mechanical["errors"].append(
                {"stage": "viewer_cleanup", "reason": _core._mechanical_error(exc)}
            )
            if failure is None:
                failure = exc
    mechanical["operation_completed"] = failure is None
    # Observation never keeps an attached viewer alive or gates input.
    if boundary is not None and paste_state.get("enter_sent") and result["dispatch"] != "confirmed":
        try:
            _poll_codex_receipt(
                request,
                h,
                _core.Budget(min(2.0, budget.left())),
                result,
                boundary,
                0.05,
                require_confirmed=result["dispatch"] == "queued",
            )
        except Exception:
            result["partial"] = True
    if failure is not None:
        raise failure


def _codex_loaded(request, h, budget, result):
    proxy = _core._proxy_module()
    endpoint, sid = request["target"]["endpoint"], request["target"]["session_id"]
    try:
        with proxy.CodexProxy(h, budget, endpoint) as connection:
            loaded = _storage._codex_is_loaded(connection, sid, budget, result)
            if loaded and request["operation"] == "observe":
                try:
                    thread = _name_thread(connection, sid)
                    result["data"].update(
                        name=thread["name"],
                        name_source="native-thread-metadata",
                        name_observed=thread["name"] is not None,
                        name_observed_at=_core.now(),
                    )
                except (_core.Unavailable, proxy.ProxyUnavailable, TimeoutError) as exc:
                    result["partial"] = True
                    result["data"]["name_reason"] = (
                        exc.reason
                        if isinstance(exc, proxy.ProxyUnavailable)
                        else str(exc)
                        if isinstance(exc, _core.Unavailable)
                        else "deadline-exceeded"
                    )
    except proxy.ProxyUnavailable as exc:
        raise _core.Unavailable(exc.reason) from None
    if not loaded:
        raise _core.Unavailable("native-session-not-loaded")
    result["data"].update(exists=True, state="loaded", managed=True)
    result["evidence"] = [
        {
            "kind": "native-association",
            "source": "native-loaded-list",
            "session_id": sid,
            "endpoint": endpoint,
            "observed_at": _core.now(),
        }
    ]


def _codex_input_state(connection, sid, *, thread=None):
    thread = _storage._codex_read_thread(connection, sid) if thread is None else thread
    status = thread["status"]
    state = status.get("type")
    if state not in {"active", "idle"}:
        raise _core.Unavailable("native-state-unavailable")
    if state == "idle":
        return state, None, False  # Loaded empty threads may have no persisted history.
    page = connection.request(
        "thread/turns/list",
        {"threadId": sid, "limit": 1, "sortDirection": "desc", "itemsView": "summary"},
    )
    turns = page.get("data")
    if not isinstance(turns, list) or len(turns) > 1:
        raise _core.Unavailable("native-schema")
    latest = turns[0] if turns else None
    if latest is not None:
        if (
            not isinstance(latest, dict)
            or not _core._string(latest.get("id"), 200)
            or latest.get("itemsView") != "summary"
            or not isinstance(latest.get("items"), list)
        ):
            raise _core.Unavailable("native-schema")
    if latest is None or latest.get("status") != "inProgress":
        raise _core.Unavailable("native-state-raced")
    # Only a turn carrying user input is steerable. A compaction turn shows no items
    # while it runs (its contextCompaction item appears at completion) and rejects
    # steer; an ordinary turn shows its userMessage within its first instant.
    steerable = any(
        isinstance(item, dict) and item.get("type") == "userMessage" for item in latest["items"]
    )
    return state, latest["id"], not steerable


def _require_codex_rpc_reserve(request, budget):
    reserve = {
        "rpc_seconds": 1.0 + len(request["prompt"].encode("utf-8")) / 65536,
        "receipt_seconds": 2.0,
        "cleanup_seconds": 0.25,
    }
    if budget.left() < reserve["rpc_seconds"] + reserve["cleanup_seconds"]:
        raise _core.Unavailable("deadline-reserve-insufficient")
    return reserve


def _poll_codex_receipt(
    request, h, budget, result, boundary, cleanup_seconds, *, require_confirmed=False
):
    last_partial = False
    last_truncated = False
    while True:
        window = {"partial": False, "truncated": False}
        evidence = _storage._appended_evidence(request, h, budget, window, boundary)
        last_partial = window["partial"]
        last_truncated = window["truncated"]
        if evidence:
            _storage._receipt(result, evidence)
            if not require_confirmed or result["dispatch"] == "confirmed":
                return
        if budget.left() <= cleanup_seconds:
            if result["dispatch"] != "confirmed":
                if last_partial:
                    result["partial"] = True
                if last_truncated:
                    result["truncated"] = True
            return
        time.sleep(min(0.05, max(0, budget.left() - cleanup_seconds)))


def _codex_refuse_active_elsewhere(path, budget):
    """Refuse to resume a thread another app-server has loaded.

    A Codex app-server keeps the rollout of every thread it has loaded open, and closes
    it when the thread leaves it (measured for a created and a resumed-idle thread on
    owned private servers). Only processes whose command begins with "codex" are
    examined; a full process scan costs more than a delivery budget. The requested endpoint has not loaded this thread, so any
    other holder is a second live driver: resuming would start a duplicate. An
    unverifiable answer refuses as well; nothing is sent either way.
    """
    lsof = shutil.which("lsof") or ("/usr/sbin/lsof" if os.path.exists("/usr/sbin/lsof") else None)
    if lsof is None:
        raise _core.Unavailable("native-activity-unverifiable")
    try:
        probe = subprocess.run(
            [lsof, "-a", "-c", "codex", "-F", "p", "--", str(path)],
            capture_output=True,
            text=True,
            timeout=max(0.1, min(3.0, budget.left())),
        )
    except (OSError, subprocess.TimeoutExpired):
        raise _core.Unavailable("native-activity-unverifiable") from None
    holders = {
        line[1:] for line in probe.stdout.splitlines() if line[:1] == "p" and line[1:].isdigit()
    } - {str(os.getpid())}
    if holders:
        raise _core.Unavailable("native-session-active-elsewhere")
    # lsof exits 1 with no output when no process has the file open; anything else is unknown.
    if probe.returncode not in (0, 1) or (probe.returncode == 1 and probe.stderr.strip()):
        raise _core.Unavailable("native-activity-unverifiable")


def _codex_bind_existing(connection, request, h, budget, result):
    """Require a loaded exact UUID or resume only its identified saved history."""
    sid = request["target"]["session_id"]
    lifecycle = result["data"]["lifecycle"]
    if not _storage._codex_is_loaded(connection, sid, budget, result):
        # Resume requires a positively identified saved existing thread.
        # A loaded exact thread instead needs no persisted first turn.
        path, state = _storage._locate(request, h, budget, result)
        if path is None:
            raise _core.Unavailable("unknown-session")
        _codex_refuse_active_elsewhere(path, budget)
        if state == "archived":
            _codex_unarchive(request, h, budget, result)
        _storage._snapshot_storage_identity(request, h, budget, result)
        lifecycle["resume"].update(attempted=True, outcome="possible")
        resumed = connection.resume_existing(sid)
        thread = resumed.get("thread")
        if not isinstance(thread, dict) or thread.get("id") != sid:
            raise _core.Unavailable("native-identity-mismatch")
        if not _storage._codex_is_loaded(connection, sid, budget, result):
            raise _core.Unavailable("native-session-not-loaded")
        lifecycle["resume"]["outcome"] = "confirmed"
        result["data"]["revived"] = True


def _codex_daemon_ensure_op(request, h, budget, result):
    """Idempotently ensure the default managed Codex daemon is running for this endpoint."""
    endpoint = request["target"]["endpoint"]
    evidence = {"attempted": False, "outcome": "not_requested"}
    result["data"]["daemon_start"] = evidence
    started = _core._codex_ensure_default_daemon(h, endpoint, budget, evidence)
    result["data"].update(status="running", started=started)
    result["reason"] = "daemon-started" if started else "daemon-already-running"


def _codex_deliver(request, h, budget, result):
    with _core._session_lock(request, h):
        _codex_deliver_locked(request, h, budget, result, start_daemon=True)


def _codex_deliver_locked(request, h, budget, result, *, start_daemon=False):
    """Private core: callers must already hold the namespace/vendor/UUID lock."""
    result["data"].update(revived=False)
    mechanical = _core._mechanical(result)
    lifecycle = {
        "setup": {"attempted": True, "outcome": "possible"},
        "unarchive": {"attempted": False, "outcome": "not_requested"},
        "resume": {"attempted": False, "outcome": "not_requested"},
        "rpc": {"attempted": False, "outcome": "not_started"},
    }
    result["data"]["lifecycle"] = lifecycle
    proxy = _core._proxy_module()
    sid = request["target"]["session_id"]
    boundary, reserve, failure = None, None, None
    result["cleanup"] = "unknown"
    evidence = {"attempted": False, "outcome": "not_requested"}
    result["data"]["daemon_start"] = evidence
    with_proxy = ExitStack()
    try:
        endpoint = request["target"]["endpoint"]
        connection = with_proxy.enter_context(
            _core._open_codex_proxy_with_start(h, budget, endpoint, evidence, proxy)
            if start_daemon
            else proxy.CodexProxy(h, budget, endpoint)
        )
        _codex_bind_existing(connection, request, h, budget, result)
        observed, expected_turn, unsteerable = _codex_input_state(connection, sid)
        if unsteerable:
            # Nothing is sent: delivery waits for this turn to end (turn/start later).
            raise _core.Unavailable("native-turn-not-steerable")
        lifecycle["rpc"].update(
            method="turn/steer" if expected_turn else "turn/start",
            observed_state=observed,
            expected_turn_id=expected_turn,
            idle_race_possible=expected_turn is None,
        )
        mechanical["stages"]["target"] = "verified"
        # Storage is optional observation for an already-loaded exact UUID.
        reserve = _require_codex_rpc_reserve(request, budget)
        boundary = _storage._optional_boundary(
            request, h, budget, result, reserve["rpc_seconds"] + reserve["cleanup_seconds"]
        )
        client_id = str(uuid.uuid4())
        result["data"]["client_message_id"] = client_id
        # Leave evidence/cleanup time even if the native response is lost.
        connection.budget = _core.Budget(budget.left() - reserve["cleanup_seconds"])
        lifecycle["setup"]["outcome"] = "confirmed"

        def before_send():
            result["dispatch"], result["status"] = "possible", "uncertain"
            result["reason"] = "input-evidence-unresolved"
            lifecycle["rpc"].update(attempted=True, outcome="possible")

        admission = connection.submit_text(
            sid,
            request["prompt"],
            expected_turn_id=expected_turn,
            client_message_id=client_id,
            before_send=before_send,
        )
        lifecycle["rpc"]["outcome"] = "acknowledged"
        mechanical["stages"]["native_rpc"] = "acknowledged"
        turn = admission.get("turn") if isinstance(admission, dict) else None
        result["data"]["rpc_admission"] = {
            "received": True,
            "native_turn_id": _core._string(admission.get("turnId"), 200)
            or (_core._string(turn.get("id"), 200) if isinstance(turn, dict) else None),
        }
    except Exception as exc:
        failure = exc
        if isinstance(exc, proxy.ProxyUnavailable) and getattr(exc, "may_have_sent", False):
            result["dispatch"], result["status"] = "possible", "uncertain"
            lifecycle["rpc"].update(attempted=True, outcome="possible")
    finally:
        try:
            with_proxy.__exit__(type(failure) if failure is not None else None, failure, None)
            result["cleanup"] = "ok"
        except Exception:
            result["cleanup"] = "failed"
            if failure is None:
                failure = _core.Unavailable("proxy-cleanup-unverified")
    mechanical["operation_completed"] = failure is None
    if failure is not None:
        mechanical["errors"].append(
            {
                "stage": "native_rpc_or_cleanup",
                "reason": failure.reason
                if isinstance(failure, proxy.ProxyUnavailable)
                else _core._mechanical_error(failure),
            }
        )
    if result["cleanup"] == "ok":
        mechanical["stages"]["proxy_cleanup"] = "completed"
    if result["dispatch"] == "possible":
        if failure is not None:
            result["data"]["rpc_error"] = (
                failure.reason
                if isinstance(failure, proxy.ProxyUnavailable)
                else "native-rpc-unavailable"
            )
        try:
            if boundary is not None and reserve is not None:
                _poll_codex_receipt(
                    request, h, _core.Budget(min(2.0, budget.left())), result, boundary, 0.05
                )
        except Exception:
            pass  # possible remains possible; absence never proves nonexecution
        if result["dispatch"] == "possible":
            result["status"], result["reason"] = "uncertain", "input-evidence-unresolved"
        return
    if failure is not None:
        if isinstance(failure, proxy.ProxyUnavailable):
            raise _core.Unavailable(failure.reason) from None
        raise failure


def _codex_cli_context(h, sid, endpoint):
    try:
        _core._proxy_module().validate_endpoint(endpoint)
    except Exception:
        raise h.HarnessError("native-endpoint-unavailable") from None
    request = {
        "protocol": _core.PROTOCOL,
        "operation": "deliver",
        "target": {"vendor": "codex", "session_id": sid, "endpoint": endpoint},
        "timeout_seconds": 25,
        "max_bytes": 32768,
    }
    result = _core.response(request)
    result["target"] = request["target"]
    return request, _core.Budget(25), result


def _cli_steer_core(h, request, budget, result, deliver_fn):
    previous = getattr(h._operation, "deadline", None)
    h._operation.deadline = budget.deadline
    try:
        deliver_fn(request, h, budget, result)
        if not result["data"]["mechanical"]["operation_completed"]:
            raise h.HarnessError("native-input-uncertain: do not replay")
        if result["dispatch"] not in {"confirmed", "queued"}:
            print(
                "warning: steering mechanics completed; native input unobserved, do not replay",
                file=sys.stderr,
            )
    except h.HarnessError:
        raise
    except Exception as exc:
        reason = _core._mechanical_error(exc)
        suffix = ": input possible; do not replay" if result["dispatch"] != "not_started" else ""
        raise h.HarnessError(reason + suffix) from None
    finally:
        h._operation.deadline = previous


def _codex_cli_steer(h, sid, prompt, endpoint):
    request, budget, result = _codex_cli_context(h, sid, endpoint)
    request["prompt"] = prompt
    _cli_steer_core(h, request, budget, result, _codex_deliver_locked)


def _claude_cli_context(h, sid, operation="deliver"):
    """Request, budget and result for a human CLI call into the shared Claude core."""
    request = {
        "protocol": _core.PROTOCOL,
        "operation": operation,
        "target": {"vendor": "claude", "session_id": sid},
        "timeout_seconds": 25,
        "max_bytes": 32768,
    }
    result = _core.response(request)
    result["target"] = request["target"]
    return request, _core.Budget(25), result


def _claude_cli_steer(h, sid, prompt):
    request, budget, result = _claude_cli_context(h, sid)
    request["prompt"] = prompt
    _cli_steer_core(h, request, budget, result, _claude_deliver_locked)


def _claude_cli_rename(h, sid, name):
    h.check_name(name)
    request, budget, result = _claude_cli_context(h, sid, "rename")
    request.update(name=name, allow_interactive=True)
    _rename_result(result, name)
    previous = getattr(h._operation, "deadline", None)
    h._operation.deadline = budget.deadline
    try:
        _rename_claude(request, h, budget, result)
    except Exception as exc:
        reason = str(exc) if isinstance(exc, _core.Unavailable) else _core._mechanical_error(exc)
        suffix = ": input possible; do not replay" if result["dispatch"] != "not_started" else ""
        raise h.HarnessError(reason + suffix) from None
    finally:
        h._operation.deadline = previous
    if result.get("status") == "uncertain":
        print("warning: rename mechanics completed; native name unobserved", file=sys.stderr)


def _claude_cli_attach_job(h, sid):
    """Wake through the shared path and return the live background job to attach."""
    request, budget, result = _claude_cli_context(h, sid)
    try:
        return _claude_ready(request, h, budget, result)
    except _core.Unavailable as exc:
        raise h.HarnessError(str(exc)) from None


def _codex_cli_attach_ready(h, sid, endpoint):
    """Unarchive an archived thread through the shared route before a human resume."""
    request, budget, result = _codex_cli_context(h, sid, endpoint)
    result["data"]["lifecycle"] = {"unarchive": {"attempted": False, "outcome": "not_requested"}}
    try:
        # A loaded thread may have no saved rollout yet; the native resume handles it.
        _, state = _storage._locate(request, h, budget, result)
        if state == "archived":
            _codex_unarchive(request, h, budget, result)
    except _core.Unavailable as exc:
        raise h.HarnessError(str(exc)) from None


def _codex_cli_new(h, prompt, name, model, effort, cwd):
    """Create, prompt and optionally name one Codex thread through typed native RPC.

    Requested settings are launch input; the response's model and reasoning effort are
    the provider's launch metadata and must match before any user input is sent.
    """
    endpoint = _core._codex_default_endpoint(h)
    h.codex_check_endpoint(endpoint)
    budget = _core.Budget(25)
    proxy = _core._proxy_module()
    previous = getattr(h._operation, "deadline", None)
    h._operation.deadline = budget.deadline
    thread_id = None
    stage = "connect"
    try:
        with _core._open_codex_proxy_with_start(h, budget, endpoint, {}, proxy) as connection:
            stage = "resolve" if model in CODEX_MODEL_FAMILIES else "create"
            if stage == "resolve":
                choices = _control_catalog(connection)
                model = _resolve_codex_model(model, choices)
                choice = next(row for row in choices if row["model"] == model)
                if effort not in choice["efforts"]:
                    raise _core.Unavailable("unsupported-effort")
            stage = "create"  # Every later failure may involve thread/start.
            created = connection.start_thread(
                model, effort, cwd or os.getcwd(), before_send=lambda: None
            )
            thread = created.get("thread")
            try:
                thread_id = h.sid(thread.get("id")) if isinstance(thread, dict) else None
            except h.HarnessError:
                thread_id = None
            stage = "created"  # an acknowledged thread/start may have created a thread
            if thread_id is None:
                raise _core.Unavailable("native-create-schema")
            observed = (created.get("model"), created.get("reasoningEffort"))
            if observed != (model, effort):
                raise h.HarnessError(
                    f"native-settings-mismatch: thread {thread_id} reports model "
                    f"{observed[0]!r} and effort {observed[1]!r}; no input was sent"
                )
            stage = "prompt"
            connection.submit_text(
                thread_id,
                prompt,
                expected_turn_id=None,
                client_message_id=None,
                before_send=lambda: None,
            )
    except h.HarnessError as exc:
        exc.created_session_id = thread_id
        raise
    except Exception as exc:
        if stage in {"connect", "resolve"}:
            # No thread/start was attempted; never copy raw vendor exception text.
            reason = _core._mechanical_error(exc)
            if isinstance(exc, proxy.ProxyUnavailable):
                reason = (
                    exc.reason
                    if re.fullmatch(r"[a-z][a-z0-9-]{0,100}", exc.reason)
                    else "native-model-catalog-unavailable"
                )
            error = h.HarnessError(reason)
            if stage == "resolve":
                error.model_resolution_reason = reason
            else:
                error.pre_create_reason = reason
            raise error from None
        reason = (
            exc.reason if isinstance(exc, proxy.ProxyUnavailable) else _core._mechanical_error(exc)
        )
        sent = stage != "create" or (isinstance(exc, proxy.ProxyUnavailable) and exc.may_have_sent)
        possible = {
            "create": "creation",
            "created": "creation",
            "prompt": "input",
        }[stage]
        where = f" (thread {thread_id})" if thread_id else ""
        raise h.HarnessError(
            reason + where + (f": {possible} possible; do not replay" if sent else ""),
            created_session_id=thread_id,
        ) from None
    finally:
        h._operation.deadline = previous
    # Acknowledgments are mechanical; the durable rollout and index are the evidence.
    # Neither proves the first turn continued after the proxy closed.
    if not h.wait_until(
        None,
        lambda: (
            h.count_matches(
                h.codex_rollout(thread_id)[1], lambda r: h.codex_has_prompt([r], prompt)
            )
            > 0
        ),
        10,
    ):
        raise h.HarnessError(
            f"Codex session {thread_id} does not show the initial prompt",
            created_session_id=thread_id,
        )
    if name is not None:
        # Naming waits for the durable prompt record: a thread/name/set sent in the
        # creation session, before the thread is materialized, was refused natively
        # (owned-fixture qualification, Codex 0.166.0). The qualified rename route
        # binds the now-existing thread in its own session, once.
        try:
            h.codex_rename(thread_id, name, endpoint=endpoint)
        except h.HarnessError as exc:
            raise h.HarnessError(
                f"Codex session {thread_id} was created and prompted, but naming failed: {exc}",
                created_session_id=thread_id,
                naming_outcome="uncertain",
            ) from None
    if name is not None and not h.wait_until(
        None, lambda: h.codex_index_name(thread_id) == name, 5
    ):
        raise h.HarnessError(
            f"Codex session {thread_id} started, but its name was not recorded",
            created_session_id=thread_id,
            naming_outcome="uncertain",
        )
    return thread_id


def _codex_cli_rename(h, sid, name, endpoint):
    """Human CLI Codex rename through the same route as harness.v1 rename."""
    h.check_name(name)
    request, budget, result = _codex_cli_context(h, sid, endpoint)
    request.update(operation="rename", name=name)
    _rename_result(result, name)
    previous = getattr(h._operation, "deadline", None)
    h._operation.deadline = budget.deadline
    proxy = _core._proxy_module()
    try:
        _rename_codex(request, h, budget, result, proxy)
    except Exception as exc:
        reason = (
            exc.reason
            if isinstance(exc, proxy.ProxyUnavailable)
            else str(exc)
            if isinstance(exc, _core.Unavailable)
            else _core._mechanical_error(exc)
        )
        possible = result["dispatch"] == "possible" or (
            isinstance(exc, proxy.ProxyUnavailable) and exc.may_have_sent
        )
        raise h.HarnessError(
            reason + (": name change possible; do not replay" if possible else "")
        ) from None
    finally:
        h._operation.deadline = previous
    rename = result["data"]["rename"]
    if not rename["no_op"] and not rename["observed_match"]:
        print("warning: rename mechanics completed; native name unobserved", file=sys.stderr)


def _validate_rename(request, h):
    if set(request) - {
        "protocol",
        "operation",
        "target",
        "correlation",
        "timeout_seconds",
        "max_bytes",
        "name",
        "allow_interactive",
    }:
        raise ValueError("rename-fields")
    try:
        h.check_name(request.get("name"))
    except h.HarnessError:
        raise ValueError("name") from None
    if request.get("max_bytes", 32768) < 8192:
        raise ValueError("rename-response-budget")
    if "allow_interactive" in request and (
        request["target"]["vendor"] != "claude" or type(request["allow_interactive"]) is not bool
    ):
        raise ValueError("allow-interactive")
    if request["target"]["vendor"] == "claude" and "endpoint" in request["target"]:
        raise ValueError("target-fields")


def _name_fields(name, source):
    if name is not None and _core._string(name, 200) is None:
        raise _core.Unavailable("native-name-invalid")
    return {
        "observed_name": name,
        "name_observed": name is not None,
        "source": source,
        "observed_at": _core.now(),
    }


def _name_thread(connection, sid):
    thread = connection.request("thread/read", {"threadId": sid, "includeTurns": False}).get(
        "thread"
    )
    if not isinstance(thread, dict) or thread.get("id") != sid:
        raise _core.Unavailable("native-identity-mismatch")
    if "name" not in thread:
        raise _core.Unavailable("native-name-readback-unavailable")
    _name_fields(thread["name"], "native-thread-metadata")
    return thread


def _name_codex_observation(connection, request, h, budget, result):
    sid = request["target"]["session_id"]
    loaded = _storage._codex_is_loaded(connection, sid, budget, result)
    thread = _name_thread(connection, sid)
    if _storage._codex_is_loaded(connection, sid, budget, result) != loaded:
        raise _core.Unavailable("native-disposition-changed")
    native_path = thread.get("path")
    if native_path is not None and _core._string(native_path, 4096) is None:
        raise _core.Unavailable("native-storage-association-unavailable")
    # A persisted thread must be bound to the endpoint's returned path, not a
    # local same-UUID filename from an unrelated daemon namespace.
    storage = None
    if native_path:
        p = Path(native_path)
        if (
            not p.is_absolute()
            or os.path.normpath(native_path) != native_path
            or not re.fullmatch(r"rollout-(?:.+-)?" + re.escape(sid) + r"\.jsonl(?:\.zst)?", p.name)
        ):
            raise _core.Unavailable("native-storage-association-unavailable")
        storage = "archived" if p.parent.name == "archived_sessions" else "saved"
    if not loaded and storage is None:
        raise _core.Unavailable("native-storage-association-unavailable")
    if loaded and storage == "archived":
        raise _core.Unavailable("native-disposition-unverified")
    endpoint_identity = getattr(connection, "endpoint_identity", None)
    if endpoint_identity is None:
        raise _core.Unavailable("native-endpoint-identity-unavailable")
    fields = _name_fields(thread["name"], "native-thread-metadata")
    fields.update(
        identity={
            "session_id": sid,
            "endpoint_identity_sha256": hashlib.sha256(
                json.dumps(endpoint_identity, separators=(",", ":")).encode()
            ).hexdigest(),
            "native_path_sha256": hashlib.sha256(native_path.encode()).hexdigest()
            if native_path
            else None,
        },
        state={"loaded": loaded, "storage": storage},
    )
    return fields


def _name_claude_observation(request, h, budget):
    sid = request["target"]["session_id"]
    rows = [row for row in _core._roster(h, budget) if row.get("sessionId") == sid]
    if len(rows) > 1:
        raise _core.Unavailable("ambiguous-native-identity")
    if not rows:
        # A saved-only session exists without a roster name; it is not running.
        if _storage._locate(request, h, budget, {"partial": False})[0] is None:
            raise _core.Unavailable("unknown-session")
        fields = _name_fields(None, "native-agent-roster")
        fields.update(
            identity={"session_id": sid, "native_id": None, "start_identity": None, "pid": None},
            state={"kind": None, "running": False, "native_state": None},
        )
        return fields
    row = rows[0]
    native = _core._native_identity(row)
    fields = _name_fields(row.get("name"), "native-agent-roster")
    fields.update(
        identity={"session_id": sid, **native, "pid": _core._pid(row.get("pid"))},
        state={
            "kind": _core._string(row.get("kind"), 100),
            "running": _core._pid(row.get("pid")) is not None,
            "native_state": _core._string(row.get("state"), 100),
        },
    )
    return fields


def _name_same_association(before, after):
    # Native activity may change while the same process/job remains associated.
    return before["identity"] == after["identity"] and {
        key: value for key, value in before["state"].items() if key != "native_state"
    } == {key: value for key, value in after["state"].items() if key != "native_state"}


def _name_result_observation(data, after):
    data["after"] = after
    data["observed_match"] = (
        after["observed_name"] == data["requested_name"] if after["name_observed"] else None
    )
    data["association_preserved"] = _name_same_association(data["before"], after)
    if not data["association_preserved"]:
        raise _core.Unavailable("native-identity-or-disposition-changed")


def _rename_codex(request, h, budget, result, proxy):
    data = result["data"]["rename"]
    lifecycle = result["data"]["lifecycle"]
    connection = proxy.CodexProxy(h, budget, request["target"]["endpoint"])
    lifecycle["proxy"] = {"attempted": True, "outcome": "unknown"}
    result["cleanup"] = "unknown"
    original_deadline = budget.deadline
    try:
        try:
            connection.__enter__()
        except Exception:
            lifecycle["proxy"]["outcome"] = "failed"
            raise
        lifecycle["proxy"]["outcome"] = "succeeded"
        data["before"] = _name_codex_observation(connection, request, h, budget, result)
        if data["before"]["observed_name"] == request["name"]:
            _name_result_observation(
                data, _name_codex_observation(connection, request, h, budget, result)
            )
            if not data["observed_match"]:
                raise _core.Unavailable("native-name-raced")
            data.update(no_op=True, acknowledged=False)
            result["reason"] = "native-name-already-matched"
            return
        if data["before"]["state"]["storage"] == "archived":
            # The one Codex revival route; the association is re-observed afterwards.
            _codex_unarchive(request, h, budget, result)
            data["before"] = _name_codex_observation(connection, request, h, budget, result)
        if budget.left() < 1.25:
            raise _core.Unavailable("deadline-reserve-insufficient")
        # Protect owned-process cleanup and do not spend it on another setter.
        budget.deadline -= 1.0
        if _core._encoded(result) + 3072 > request.get("max_bytes", 32768) - 1:
            raise _core.Unavailable("rename-response-budget-insufficient")

        def before_send():
            result["dispatch"] = "possible"
            data["attempted"] = True

        connection.set_name(
            request["target"]["session_id"], request["name"], before_send=before_send
        )
        data["acknowledged"] = True
        while True:
            _name_result_observation(
                data, _name_codex_observation(connection, request, h, budget, result)
            )
            if data["observed_match"]:
                result["reason"] = "native-name-observed"
                break
            time.sleep(min(0.05, budget.left()))
    finally:
        budget.deadline = original_deadline
        try:
            connection.close()
        except Exception:
            result.update(cleanup="failed", status="uncertain", reason="native-cleanup-failed")
        else:
            result["cleanup"] = "ok"


def _rename_claude(request, h, budget, result):
    data = result["data"]["rename"]
    data["before"] = _name_claude_observation(request, h, budget)
    if data["before"]["observed_name"] == request["name"]:
        _name_result_observation(data, _name_claude_observation(request, h, budget))
        if not data["observed_match"]:
            raise _core.Unavailable("native-name-raced")
        data.update(no_op=True, acknowledged=False)
        result["reason"] = "native-name-already-matched"
        return
    if not request.get("allow_interactive", False):
        raise _core.Unavailable("interactive-control-not-allowed")
    _claude_rename_core(request, h, budget, result)


def _claude_rename_core(request, h, budget, result):
    """The one Claude rename: shared revival, bound attach, literal /rename, readback.

    Used by harness.v1 rename and the human CLI. The caller holds the session lock.
    """
    data, lifecycle = result["data"]["rename"], result["data"]["lifecycle"]
    # The shared wake reports under this operation's documented revive row.
    lifecycle["wake"] = lifecycle["revive"]
    try:
        job = _claude_ready(request, h, budget, result)
    finally:
        lifecycle["revive"] = lifecycle.pop("wake")
    # A pending dialog refuses before any viewer attaches, so no key reaches it.
    job = _claude_reported_job(request, h, budget, job)
    _claude_input_status(job)
    # The association is observed on the live process the input will reach.
    data["before"] = _name_claude_observation(request, h, budget)
    lifecycle["attach"] = {"attempted": True, "outcome": "possible"}
    result["cleanup"] = "unknown"
    p, _ = h.claude_attach(job)
    lifecycle["attach"]["outcome"] = "attached"
    try:
        _claude_post_identity(request, h, budget, job, result)
        if budget.left() < 3.0:
            # Refuse before the setter rather than spend the cleanup and readback reserve.
            raise _core.Unavailable("deadline-reserve-insufficient")
        result["dispatch"], data["attempted"] = "possible", True
        h.paste(p, "/rename " + request["name"])
        if h.detach_claude(p) is False:
            raise _core.Unavailable("detach-unverified")
    finally:
        try:
            h.close_tui(p)
            result["cleanup"] = "ok"
        except Exception:
            result["cleanup"] = "failed"
    # The roster is the source of truth; the echoed command is not success.
    deadline = time.monotonic() + min(10.0, budget.left())
    while True:
        after = _name_claude_observation(request, h, budget)
        if after["observed_name"] == request["name"] or time.monotonic() >= deadline:
            break
        time.sleep(0.2)
    _name_result_observation(data, after)
    data["acknowledged"] = None
    if data["observed_match"]:
        result.update(status="ok", reason="native-name-observed")
    else:
        result.update(status="uncertain", reason="native-name-unobserved")


def _rename_result(result, name):
    """The one rename evidence shape for harness.v1 and the human CLI."""
    result["data"].update(
        rename={
            "requested_name": name,
            "before": None,
            "after": None,
            "attempted": False,
            "acknowledged": None,
            "observed_match": None,
            "no_op": False,
            "association_preserved": None,
        },
        lifecycle={
            key: {"attempted": False, "outcome": "not_requested"}
            for key in ("attach", "revive", "resume", "unarchive", "daemon_start")
        },
    )


def _rename(request, h, budget, result):
    proxy = _core._proxy_module() if request["target"]["vendor"] == "codex" else None
    _rename_result(result, request["name"])
    with _core._session_lock(request, h):
        try:
            if request["target"]["vendor"] == "codex":
                _rename_codex(request, h, budget, result, proxy)
            else:
                _rename_claude(request, h, budget, result)
        except Exception as exc:
            reason = _core._classify_error(exc, proxy=proxy, default="native-rename-unavailable")
            result.update(
                status="uncertain"
                if result["dispatch"] == "possible" or result["cleanup"] == "failed"
                else "unavailable",
                reason=reason,
            )
            if (
                proxy is not None
                and isinstance(exc, proxy.ProxyUnavailable)
                and exc.native_code is not None
            ):
                result["data"]["native_error_code"] = exc.native_code


def _observe(request, h, budget, result):
    path, state = _storage._locate(request, h, budget, result)
    vendor, sid = request["target"]["vendor"], request["target"]["session_id"]
    if vendor == "claude":
        rows = [r for r in _core._roster(h, budget) if r.get("sessionId") == sid]
        live = [r for r in rows if _core._pid(r.get("pid"))]
        if len(rows) > 1:
            raise _core.Unavailable("ambiguous-native-identity")
        row = live[0] if live else rows[0] if rows else {}
        result["data"] = {
            "exists": bool(row or path),
            "state": "running" if live else state or "absent",
            "managed": bool(live and row.get("kind") == "background"),
            "name": _core._string(row.get("name"), 200),
            "name_source": "native-agent-roster" if row else None,
            "name_observed": _core._string(row.get("name"), 200) is not None,
            "name_observed_at": _core.now() if row else None,
            "cwd": _core._string(row.get("cwd")),
            "native_id": _core._string(row.get("id"), 200),
            "pid": _core._pid(row.get("pid")),
            "start_identity": _core._start_identity(row.get("startedAt")),
        }
        if row.get("name") is not None and _core._string(row.get("name"), 200) is None:
            result["partial"] = True
            result["data"]["name_reason"] = "native-name-invalid"
        if not row and not path:
            raise _core.Unavailable("unknown-session")
    else:
        result["data"] = {
            "exists": path is not None,
            "storage_exists": path is not None,
            "storage_state": state,
            "state": state or "absent",
            "managed": None,
            "endpoint": request["target"]["endpoint"],
            "name": None,
            "name_source": None,
            "name_observed": False,
            "name_observed_at": None,
        }
        # Only the exact caller endpoint's native loaded list proves management.
        # Saved metadata or an absent loaded association never implies unmanaged.
        _codex_loaded(request, h, budget, result)


def _codex_snapshot(request, h, budget, result):
    if not request.get("allow_attach", False):
        raise _core.Unavailable("atomic-existing-only-attach-unqualified")
    with _core._session_lock(request, h):
        before = _storage._snapshot_storage_identity(request, h, budget, result)
        observation = _core.response(request)
        _codex_loaded(request, h, budget, observation)
        if budget.left() <= 1.5:
            raise _core.Unavailable("snapshot-budget-unavailable")
        rows, cols = request.get("rows", 40), request.get("cols", 132)
        capture = h.ScreenCapture((rows, cols))
        capture_budget = _core.Budget(budget.left() - 1.25)
        previous = getattr(h._operation, "deadline", None)
        p, settled = None, False
        lifecycle = {
            "temporary_viewer": True,
            "daemon_start_requested": False,
            "unarchive_requested": False,
            "prompt_sent": False,
            "preloaded": True,
            "same_session_reload_race_possible": True,
            "viewer": {"attempted": True, "outcome": "possible"},
        }
        result["data"]["lifecycle"] = lifecycle
        result["cleanup"] = "unknown"
        try:
            h._operation.deadline = capture_budget.deadline
            p, _ = h.tui(
                "codex",
                _core._codex_flags(h, request["target"]["endpoint"])
                + ["resume", request["target"]["session_id"]],
                timeout=capture_budget.left(),
                size=(rows, cols),
                output=capture,
            )
            lifecycle["viewer"]["outcome"] = "attached"
            result["cleanup"] = "unknown"
            try:
                settled = h.settle(p, capture, capture_budget.left())
            except TimeoutError:
                pass  # Keep a bounded partial frame while preserving cleanup time.
            text, runs = capture.screen_frame()
        finally:
            h._operation.deadline = previous
            if p is not None:
                try:
                    h.close_tui(p)  # Only our viewer: no terminal keys or navigation.
                    result["cleanup"] = "ok"
                    lifecycle["viewer"]["outcome"] = "closed"
                except Exception:
                    result["cleanup"] = "failed"
                    lifecycle["viewer"]["outcome"] = "cleanup_failed"
        if _storage._snapshot_storage_identity(request, h, budget, result) != before:
            raise _core.Unavailable("storage-identity-changed")
        observation = _core.response(request)
        _codex_loaded(request, h, budget, observation)
        result["evidence"] = observation["evidence"]
        data = {
            "text": "",
            "style": [],
            "source": "native-terminal-screen",
            "rows": rows,
            "cols": cols,
            "lifecycle": lifecycle,
        }
        result["data"] = data
        room = request.get("max_bytes", 32768) - _core._encoded(result) - 32
        data["text"], data["style"], cut = _storage._snapshot_evidence(text, runs, room)
        result["truncated"] |= cut
        result["partial"] |= not settled or bool(capture.pending)
        result["reason"] = "snapshot-observed"


def _snapshot(request, h, budget, result):
    if request["target"]["vendor"] == "codex":
        return _codex_snapshot(request, h, budget, result)
    sid = request["target"]["session_id"]

    def identity():
        rows = [row for row in _core._roster(h, budget) if row.get("sessionId") == sid]
        if len(rows) != 1:
            raise _core.Unavailable("native-identity-unavailable")
        row = rows[0]
        key = (
            sid,
            _core._string(row.get("id"), 200),
            _core._pid(row.get("pid")),
            _core._start_identity(row.get("startedAt")),
        )
        if row.get("kind") != "background" or any(v is None for v in key):
            raise _core.Unavailable("live-identity-unavailable")
        return key

    before = identity()
    text = _core._run(h, "claude", ["logs", before[1]], budget).decode("utf-8", "replace")
    if identity() != before:
        raise _core.Unavailable("native-identity-changed")
    # This native read-only log is terminal history, not an exact screen frame.
    text, runs = h.clean_styled(text)
    room = request.get("max_bytes", 32768) - _core._encoded(result) - 120
    text, runs, cut = _storage._snapshot_evidence(text, runs, room)
    result["truncated"] |= cut
    result["data"] = {"text": text, "style": runs, "source": "native-terminal-log"}
    result["partial"] = True


def _control_catalog(connection):
    choices, cursor, seen = [], None, set()
    for _ in range(5):
        params = {"limit": 100}
        if cursor is not None:
            params["cursor"] = cursor
        page = connection.request("model/list", params)
        rows = page.get("data")
        if not isinstance(rows, list) or len(rows) > 100:
            raise _core.Unavailable("native-model-catalog-invalid")
        for row in rows:
            if not isinstance(row, dict) or not _core._string(row.get("model"), 128):
                raise _core.Unavailable("native-model-catalog-invalid")
            levels = row.get("supportedReasoningEfforts")
            if not isinstance(levels, list) or len(levels) > 32:
                raise _core.Unavailable("native-model-catalog-invalid")
            if any(
                not isinstance(level, dict) or not _core._string(level.get("reasoningEffort"), 128)
                for level in levels
            ):
                raise _core.Unavailable("native-model-catalog-invalid")
            choices.append(
                {
                    "model": row["model"],
                    "efforts": [v["reasoningEffort"] for v in levels],
                    "default_effort": row.get("defaultReasoningEffort"),
                }
            )
        cursor = page.get("nextCursor")
        if cursor is None:
            return choices
        if not _core._string(cursor, 4096) or cursor in seen:
            raise _core.Unavailable("native-model-catalog-incomplete")
        seen.add(cursor)
    raise _core.Unavailable("native-model-catalog-incomplete")


CODEX_MODEL_FAMILIES = frozenset(("sol", "astra"))


def _resolve_codex_model(model, choices):
    """Resolve a family using only unambiguous numeric target-catalog identifiers."""
    if model not in CODEX_MODEL_FAMILIES:
        return model
    candidates = []
    for row in choices:
        match = re.fullmatch(
            r"gpt-((?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*))*)-" + model, row["model"]
        )
        if match is None:
            continue
        version = tuple(int(part) for part in match[1].split("."))
        while len(version) > 1 and version[-1] == 0:
            version = version[:-1]
        candidates.append((version, row["model"]))
    if not candidates:
        raise _core.Unavailable("model-family-unavailable")
    newest = max(version for version, _ in candidates)
    matches = [identifier for version, identifier in candidates if version == newest]
    if len(matches) != 1:
        raise _core.Unavailable("model-family-ambiguous")
    return matches[0]


def _control_claude_job(h, request, budget, expected=None, *, require_idle=True):
    sid = request["target"]["session_id"]
    rows = [x for x in _core._roster(h, budget) if x.get("sessionId") == sid]
    if len(rows) != 1:
        raise _core.Unavailable("native-identity-unavailable")
    job = rows[0]
    if job.get("kind") != "background" or not _core._pid(job.get("pid")):
        raise _core.Unavailable("running-background-worker-required")
    if expected is not None and any(
        job.get(k) != expected.get(k) for k in ("sessionId", "id", "pid", "startedAt")
    ):
        raise _core.Unavailable("native-identity-changed")
    if not _core._string(job.get("id"), 200) or _core._start_identity(job.get("startedAt")) is None:
        raise _core.Unavailable("native-identity-unavailable")
    if require_idle and job.get("status") != "idle":
        raise _core.Unavailable("native-session-not-idle")
    return job
