"""Core types, constants, process helpers, and lazy external loaders for harness.v1."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import select
import stat
import subprocess
import sys
import time
from types import SimpleNamespace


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


def _api_module():
    return _load_sibling("harness_api", "harness_api.py")


def _agy_api():
    worker = _load_sibling("harness_worker", "harness_worker.py")
    storage = _load_sibling("harness_storage", "harness_storage.py")
    return SimpleNamespace(
        _check_protected_scope=worker._check_protected_scope,
        _decode_session_cursor=storage._decode_session_cursor,
        _encoded=_encoded,
        _micros=storage._micros,
        _private_receipts=worker._private_receipts,
        _receipt=storage._receipt,
        _session_cheap_match=storage._session_cheap_match,
        _session_cursor=storage._session_cursor,
        _session_order=storage._session_order,
        _worker_cwd=worker._worker_cwd,
        _WorkerReceipt=worker._WorkerReceipt,
        new_worker_creation=worker.new_worker_creation,
    )


PROTOCOL = "harness.v1"


CONTROL_OPERATIONS = {
    "context_usage",
    "settings_read",
    "settings_update",
    "compact",
    "compact_status",
}
MAINTENANCE_OPERATIONS = {"release_check", "quiescence", "maintenance_plan"}
WORKER_OPERATIONS = {"worker_name", "worker_trust"}
OPERATIONS = (
    {
        "capabilities",
        "observe",
        "deliver",
        "reconcile",
        "trace",
        "snapshot",
        "sessions",
        "rename",
        "cancel",
        "stop",
        "inventory",
        "activity",
        "update",
        "create",
        "daemon_ensure",
    }
    | CONTROL_OPERATIONS
    | MAINTENANCE_OPERATIONS
    | WORKER_OPERATIONS
)


PROVIDER_OPERATIONS = (
    {"capabilities", "inventory", "update", "create"} | MAINTENANCE_OPERATIONS | WORKER_OPERATIONS
)


RELEASE_SOURCES = {
    "claude": "https://api.github.com/repos/anthropics/claude-code/releases/latest",
    "codex": "https://api.github.com/repos/openai/codex/releases/latest",
}


MAX_INPUT = 1024 * 1024


MAX_PROMPT_BYTES = 64 * 1024


MAX_SCAN = 4 * 1024 * 1024


MAX_LINE = 262144


CODEX_MAX_LINE = 1024 * 1024


ZSTD_MACOS_SEARCH_PATH = "/opt/homebrew/bin:/usr/local/bin"


def now():
    return datetime.now(timezone.utc).isoformat()


def _agy_module():
    name = "_harness_agy"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            name, Path(__file__).with_name("harness_agy.py")
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            del sys.modules[name]
            raise
    return sys.modules[name]


def _agy_call(name, *args, **kwargs):
    agy = _agy_module()
    try:
        return getattr(agy, name)(*args, **kwargs)
    except agy.Unavailable as exc:
        raise Unavailable(str(exc)) from None


class Unavailable(Exception):
    pass


class Budget:
    def __init__(self, seconds):
        self.deadline = time.monotonic() + seconds

    def left(self, maximum=None):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("deadline")
        return min(left, maximum) if maximum is not None else left


def response(request):
    req = request if isinstance(request, dict) else {}
    return {
        "protocol": PROTOCOL,
        "operation": req.get("operation")
        if isinstance(req.get("operation"), str) and req.get("operation") in OPERATIONS
        else None,
        "target": None,
        "correlation": None,
        "status": "ok",
        "dispatch": "not_started",
        "evidence": [],
        "cleanup": "not_needed",
        "reason": "ok",
        "observed_at": now(),
        "data": {},
        "partial": False,
        "truncated": False,
    }


_COMMON_FIELDS = frozenset(
    {"protocol", "operation", "target", "correlation", "timeout_seconds", "max_bytes"}
)


OPERATION_FIELDS = {
    "capabilities": _COMMON_FIELDS,
    "create": _COMMON_FIELDS
    | {
        "cwd",
        "managed_directory",
        "model",
        "effort",
        "execution_mode",
        "name",
        "project",
        "prompt",
    },
    "cancel": _COMMON_FIELDS,
    "stop": _COMMON_FIELDS,
    "observe": _COMMON_FIELDS,
    "activity": _COMMON_FIELDS,
    "deliver": _COMMON_FIELDS | {"prompt"},
    "reconcile": _COMMON_FIELDS | {"prompt"},
    "trace": _COMMON_FIELDS | {"limit"},
    "inventory": _COMMON_FIELDS | {"limit"},
    "snapshot": _COMMON_FIELDS | {"allow_attach", "rows", "cols"},
    "sessions": _COMMON_FIELDS
    | {"limit", "query", "state", "sort", "descending", "cursor", "since", "until"},
    "context_usage": _COMMON_FIELDS | {"allow_interactive"},
    "settings_read": _COMMON_FIELDS | {"allow_interactive"},
    "settings_update": _COMMON_FIELDS | {"allow_interactive", "model", "effort", "execution_mode"},
    "compact": _COMMON_FIELDS | {"allow_interactive"},
    "compact_status": _COMMON_FIELDS | {"allow_interactive", "compaction"},
    "rename": _COMMON_FIELDS | {"name", "allow_interactive"},
    "release_check": _COMMON_FIELDS | {"components"},
    "quiescence": _COMMON_FIELDS | {"scope"},
    "maintenance_plan": _COMMON_FIELDS | {"components", "scope"},
    "update": _COMMON_FIELDS | {"components", "dry_run"},
    "worker_name": _COMMON_FIELDS | {"cwd", "project", "name", "constraint"},
    "worker_trust": _COMMON_FIELDS
    | {"cwd", "managed_directory", "dry_run", "expected_plan_sha256"},
    "daemon_ensure": _COMMON_FIELDS,
}


def _run(h, vendor, argv, budget, cwd=None, merge_stderr=False, *, executable=None, env=None):
    """Bound stdout while draining stderr; never include vendor error text in API results."""
    p = subprocess.Popen(
        [executable if executable is not None else h.cli(vendor), *argv],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if merge_stderr else subprocess.DEVNULL,
        cwd=cwd,
        env=env,
    )
    data = bytearray()
    try:
        while True:
            budget.left()
            ready, _, _ = select.select([p.stdout], [], [], min(0.05, budget.left()))
            if ready:
                part = os.read(p.stdout.fileno(), 65536)
                if not part:
                    break
                data.extend(part)
                if len(data) > MAX_SCAN:
                    raise Unavailable("native-output-limit")
        try:
            p.wait(timeout=budget.left())
        except subprocess.TimeoutExpired:
            raise TimeoutError("deadline") from None
        if p.returncode:
            raise Unavailable("native-refused")
        return bytes(data)
    finally:
        if p.poll() is None:
            p.kill()
        try:
            p.wait(timeout=0.1)
        except subprocess.TimeoutExpired:
            pass
        p.stdout.close()


def _roster(h, budget, *, strict=False):
    value = json.loads(_run(h, "claude", ["agents", "--json", "--all"], budget))
    if isinstance(value, dict):
        value = value.get("agents", value.get("sessions"))
    if not isinstance(value, list):
        raise Unavailable("native-schema")
    if strict and not all(isinstance(row, dict) for row in value):
        raise Unavailable("native-schema")
    return [row for row in value if isinstance(row, dict)]


def _string(value, maximum=4096):
    """Native metadata is optional; never reflect structures or giant identifiers."""
    if not isinstance(value, str) or len(value) > maximum:
        return None
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return value


def _pid(value):
    return value if type(value) is int and value > 0 else None


def _start_identity(value):
    if type(value) is int and 0 < value < 2**63:
        return value
    return _string(value, 200) or None


def _root(h, vendor):
    return h.claude_home() / "projects" if vendor == "claude" else h.codex_home()


@contextmanager
def _session_lock(request, h):
    try:
        with h.session_lock(request["target"]["vendor"], request["target"]["session_id"]):
            yield
    except h.HarnessError as exc:
        message = str(exc)
        if message in {
            "session-busy",
            "unsafe-lock-directory",
            "session-association-changed",
        } or message.startswith("ownership-incomplete"):
            raise Unavailable(message) from None
        raise


def _codex_flags(h, endpoint):
    flags = h.codex_flags()
    flags[flags.index("--remote") + 1] = endpoint
    # An explicit remote route connects to an existing server. Do not request
    # a daemon feature change: that can open a restart/configuration modal.
    if flags[:2] in (["--enable", "daemon_auto_start"], ["--disable", "daemon_auto_start"]):
        del flags[:2]
    return flags


def _native_identity(row):
    native_id, stamp = _string(row.get("id"), 200), _start_identity(row.get("startedAt"))
    if not native_id or stamp is None:
        raise Unavailable("native-identity-unavailable")
    return {"native_id": native_id, "start_identity": stamp}


def _mechanical_error(exc):
    # Do not reflect native terminal output, payload fragments or exception text.
    if str(exc) in {"native-terminal-mode-unavailable", "native-terminal-exited"}:
        return str(exc)
    if isinstance(exc, Unavailable) and re.fullmatch(r"[a-z][a-z0-9-]{0,100}", str(exc)):
        return str(exc)
    return "deadline-exceeded" if isinstance(exc, TimeoutError) else "native-transport-error"


def _mechanical(result):
    value = {"operation_completed": False, "stages": {}, "errors": []}
    result["data"]["mechanical"] = value
    return value


def _real_proxy_module():
    name = "_harness_qualified_proxy"
    cached = sys.modules.get(name)
    if cached is not None:
        return cached
    path = Path(__file__).resolve().with_name("harness_proxy.py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


def _proxy_module():
    return _real_proxy_module()


def _codex_default_endpoint(h):
    return "unix://" + str(
        h.codex_home().expanduser().absolute() / "app-server-control/app-server-control.sock"
    )


_CODEX_SOCKET_ROOT = Path("/tmp")


def _check_codex_daemon_directory(directory):
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return
    if (
        not stat.S_ISDIR(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o700
        or info.st_uid != os.geteuid()
    ):
        raise Unavailable("daemon-directory-unqualified")


def _codex_daemon_socket_published(path, protected):
    """Qualify the exact vendor publication, including a dangling reboot alias."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if (
        not stat.S_ISLNK(info.st_mode)
        or info.st_uid != os.geteuid()
        or path.readlink() != protected
    ):
        raise Unavailable("daemon-endpoint-unqualified")
    try:
        info = protected.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
        raise Unavailable("daemon-endpoint-unqualified")
    return True


def _codex_daemon_report(h, command, budget, path, statuses):
    budget.left()
    raw = _run(h, "codex", ["app-server", "daemon", command], budget)
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise Unavailable("daemon-response-invalid") from None
    if (
        not isinstance(data, dict)
        or data.get("status") not in statuses
        or data.get("socketPath") != str(path)
        or data.get("backend") != "pid"
    ):
        raise Unavailable("daemon-response-invalid")
    return data["status"]


def _check_codex_daemon_installation(home):
    # The vendor start command can install a missing package or clear saved feature
    # overrides. This path only starts an existing installation with its saved settings.
    binary = home / "packages/app-server-daemon/current/bin/codex"
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise Unavailable("daemon-installation-unavailable")
    settings_path = home / "app-server-daemon/settings.json"
    try:
        info = settings_path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode):
        raise Unavailable("daemon-settings-unavailable")
    try:
        with settings_path.open("rb") as stream:
            raw = stream.read(65537)
        settings = json.loads(raw) if len(raw) <= 65536 else None
    except (OSError, ValueError, RecursionError):
        raise Unavailable("daemon-settings-unavailable") from None
    if not isinstance(settings, dict) or settings.get("featureOverrides", {}) != {}:
        raise Unavailable("daemon-settings-unavailable")


def _codex_ensure_default_daemon(h, endpoint, budget, evidence):
    """Ensure only the selected home's exact, already-installed managed daemon."""
    home = h.codex_home().expanduser().absolute()
    if endpoint != _codex_default_endpoint(h):
        raise Unavailable("daemon-endpoint-unqualified")
    path = Path(endpoint.removeprefix("unix://"))
    if path.parent.resolve() != path.parent:
        raise Unavailable("daemon-endpoint-unqualified")
    directory = _CODEX_SOCKET_ROOT.resolve() / f"codex-daemon-{os.geteuid()}"
    protected = directory / hashlib.sha256(os.fsencode(path)).hexdigest()
    lock = h._lock_module()
    try:
        with lock.namespace_lock("codex-daemon", home, wait_until=budget.deadline):
            _check_codex_daemon_directory(path.parent)
            _check_codex_daemon_directory(directory)
            if _codex_daemon_socket_published(path, protected):
                try:
                    _codex_daemon_report(h, "version", budget, path, ("running",))
                except Unavailable as exc:
                    if str(exc) != "native-refused":
                        raise
                else:
                    evidence["outcome"] = "already_running"
                    return False

            _check_codex_daemon_directory(home / "app-server-daemon")
            _check_codex_daemon_installation(home)
            evidence.update(attempted=True, outcome="unverified")
            try:
                status = _codex_daemon_report(
                    h, "start", budget, path, ("started", "alreadyRunning")
                )
                _codex_daemon_report(h, "version", budget, path, ("running",))
                if not _codex_daemon_socket_published(path, protected):
                    raise Unavailable("daemon-start-unverified")
            except (OSError, Unavailable):
                raise Unavailable("daemon-start-unverified") from None
            evidence["outcome"] = "confirmed"
            return status == "started"
    except lock.LockUnavailable as exc:
        raise Unavailable(exc.reason) from None


@contextmanager
def _open_codex_proxy_with_start(h, budget, endpoint, evidence, proxy):
    """Try the exact endpoint again only after a cold failure during proxy setup."""
    with ExitStack() as stack:
        try:
            connection = stack.enter_context(proxy.CodexProxy(h, budget, endpoint))
        except proxy.ProxyUnavailable as exc:
            if (
                exc.may_have_sent
                or exc.reason not in {"endpoint-unavailable", "proxy-closed"}
                or endpoint != _codex_default_endpoint(h)
            ):
                raise
            _codex_ensure_default_daemon(h, endpoint, budget, evidence)
            connection = stack.enter_context(proxy.CodexProxy(h, budget, endpoint))
        yield connection


_TYPED_TERMINAL_ERRORS = frozenset({"native-terminal-mode-unavailable", "native-terminal-exited"})


def _classify_error(exc, *, proxy=None, default="native-unavailable"):
    if proxy is not None and isinstance(exc, proxy.ProxyUnavailable):
        return exc.reason
    if isinstance(exc, Unavailable) or str(exc) in _TYPED_TERMINAL_ERRORS:
        return str(exc)
    if isinstance(exc, TimeoutError):
        return "deadline-exceeded"
    return default


def _cleanup_worst(current, candidate):
    order = {"not_needed": 0, "ok": 1, "unknown": 2, "failed": 3}
    return max((current, candidate), key=lambda x: order.get(x, 3))


def _encoded(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
