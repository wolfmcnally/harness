"""Core types, constants, process helpers, and lazy external loaders for harness.v1."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import re
import select
import shutil
import stat
import struct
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
    target = executable if executable is not None else h.cli(vendor)
    require_qualified_runtime_if_pinned(vendor, shutil.which(target) or target)
    p = subprocess.Popen(
        [target, *argv],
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


_TYPED_TERMINAL_ERRORS = frozenset(
    {
        "native-terminal-mode-unavailable",
        "native-terminal-exited",
        "runtime-not-qualified",
        "agy-runtime-changed",
    }
)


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


QUALIFIED_RUNTIMES_SCHEMA = "harness.qualified-runtimes.v1"
MAX_QUALIFIED_RUNTIMES_BYTES = 65536
MAX_QUALIFIED_ENTRIES_PER_PROVIDER = 64
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CDHASH_RE = re.compile(r"^[0-9a-fA-F]{40,64}$")

PROVIDER_EXECUTABLE_SPECS = {
    "agy": {
        "team_id": "EQHXZ8M8AV",
        "identifier": "cli",
        "authorities": (
            "Developer ID Application: Google LLC (EQHXZ8M8AV)",
            "Developer ID Certification Authority",
            "Apple Root CA",
        ),
        "version_re": re.compile(r"^(\d+)\.(\d+)\.(\d+)$"),
        "server_name": "Antigravity ACP Server",
    },
    "claude": {
        "team_id": "Q6L2SF6YDW",
        "identifier": "com.anthropic.claude-code",
        "authorities": (
            "Developer ID Application: Anthropic PBC (Q6L2SF6YDW)",
            "Developer ID Certification Authority",
            "Apple Root CA",
        ),
        "version_re": re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:\s+\(Claude Code\))?$"),
    },
    "codex": {
        "team_id": "2DC432GLL2",
        "identifier": "codex",
        "authorities": (
            "Developer ID Application: OpenAI OpCo, LLC (2DC432GLL2)",
            "Developer ID Certification Authority",
            "Apple Root CA",
        ),
        "version_re": re.compile(r"^(?:codex-cli\s+)?(\d+)\.(\d+)\.(\d+)$"),
    },
}


def parse_provider_version(vendor, text):
    """Parse strict numeric (major, minor, patch) for a supported provider."""
    spec = PROVIDER_EXECUTABLE_SPECS.get(vendor)
    if (
        spec is None
        or not isinstance(text, str)
        or not text
        or "\n" in text
        or "\r" in text
        or "\0" in text
        or len(text) > 200
    ):
        return None
    match = spec["version_re"].fullmatch(text.strip())
    if match is None:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def version_upgrade_allowed(vendor, old_version, new_version):
    """Verify strict monotonic forward version progression (anti-rollback only).

    Never infers behavioral compatibility from version numbers; the normal
    requested native operation reports any real interface incompatibility.
    Downgrades and same-version unexplained byte swaps always refuse.
    """
    old_tuple = parse_provider_version(vendor, old_version)
    new_tuple = parse_provider_version(vendor, new_version)
    if old_tuple is None or new_tuple is None:
        return False, "executable-version-unqualified"
    if new_tuple < old_tuple:
        return False, "executable-version-downgrade"
    if new_tuple == old_tuple:
        return False, "executable-version-unchanged"
    return True, "ok"


def _strict_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate-key")
        result[key] = value
    return result


def _reject_json_constant(_value):
    raise ValueError("json-constant")


def _executable_file_safety(path):
    """Verify canonical regular executable ownership and non-writable permissions."""
    if not isinstance(path, (str, Path)) or "\0" in str(path):
        raise Unavailable("executable-path-invalid")
    try:
        resolved = Path(path).resolve(strict=True)
        if not resolved.is_absolute():
            raise Unavailable("executable-path-invalid")
        info = resolved.lstat()
        parent = resolved.parent.lstat()
    except OSError:
        raise Unavailable("executable-unavailable") from None
    allowed_uids = {os.getuid(), 0}
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid not in allowed_uids
        or bool(stat.S_IMODE(info.st_mode) & 0o022)
        or not os.access(resolved, os.X_OK)
        or not stat.S_ISDIR(parent.st_mode)
        or parent.st_uid not in allowed_uids
        or bool(stat.S_IMODE(parent.st_mode) & 0o002)
    ):
        raise Unavailable("executable-unsafe")
    return resolved, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _file_sha256(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _validate_provenance_object(vendor, provenance):
    spec = PROVIDER_EXECUTABLE_SPECS.get(vendor)
    if spec is None or not isinstance(provenance, dict):
        return False
    expected_keys = {
        "scheme",
        "identifier",
        "team_id",
        "authorities",
        "cdhash",
        "hardened_runtime",
    }
    if set(provenance) != expected_keys:
        return False
    return (
        provenance["scheme"] == "macos-codesign-v1"
        and provenance["identifier"] == spec["identifier"]
        and provenance["team_id"] == spec["team_id"]
        and provenance["authorities"] == list(spec["authorities"])
        and isinstance(provenance["cdhash"], str)
        and bool(_CDHASH_RE.fullmatch(provenance["cdhash"]))
        and provenance["cdhash"] == provenance["cdhash"].lower()
        and provenance["hardened_runtime"] is True
    )


def _macho_slice_covered_end(stream, offset, slice_size):
    """Return signed Mach-O covered extent inside one slice, or None if invalid."""
    stream.seek(offset)
    header = stream.read(32)
    if len(header) < 28:
        return None
    magic = struct.unpack("<I", header[:4])[0]
    if magic == 0xFEEDFACF:
        if len(header) < 32:
            return None
        ncmds = struct.unpack("<I", header[16:20])[0]
        cmd_pos = offset + 32
        seg_cmd = 0x19
    elif magic == 0xFEEDFACE:
        ncmds = struct.unpack("<I", header[16:20])[0]
        cmd_pos = offset + 28
        seg_cmd = 0x01
    else:
        return None
    if ncmds <= 0 or ncmds > 4096:
        return None
    max_end = 0
    has_code_sig = False
    stream.seek(cmd_pos)
    for _ in range(ncmds):
        raw_cmd = stream.read(8)
        if len(raw_cmd) != 8:
            return None
        cmd, cmdsize = struct.unpack("<II", raw_cmd)
        if cmdsize < 8 or cmdsize > 1048576:
            return None
        payload = stream.read(cmdsize - 8)
        if len(payload) != cmdsize - 8:
            return None
        if cmd == seg_cmd:
            if seg_cmd == 0x19 and len(payload) >= 48:
                fileoff, filesize = struct.unpack("<QQ", payload[32:48])
                max_end = max(max_end, fileoff + filesize)
            elif seg_cmd == 0x01 and len(payload) >= 32:
                fileoff, filesize = struct.unpack("<II", payload[24:32])
                max_end = max(max_end, fileoff + filesize)
        elif cmd == 0x1D and len(payload) >= 8:
            dataoff, datasize = struct.unpack("<II", payload[:8])
            if datasize <= 0:
                return None
            has_code_sig = True
            max_end = max(max_end, dataoff + datasize)
    if not has_code_sig or max_end != slice_size:
        return None
    return max_end


def _macho_no_trailing_bytes(resolved):
    """Ensure every byte of a Mach-O executable is covered by signed slices (no trailing tamper)."""
    try:
        file_size = Path(resolved).stat().st_size
        if file_size <= 0:
            raise Unavailable("executable-signature-unverified")
        with Path(resolved).open("rb") as stream:
            lead = stream.read(8)
            if len(lead) < 8:
                raise Unavailable("executable-signature-unverified")
            be_magic = struct.unpack(">I", lead[:4])[0]
            if be_magic in (0xCAFEBABE, 0xCAFEBABF):
                nfat = struct.unpack(">I", lead[4:8])[0]
                if not 1 <= nfat <= 16:
                    raise Unavailable("executable-signature-unverified")
                fmt = ">IIQQII" if be_magic == 0xCAFEBABF else ">IIIII"
                esize = struct.calcsize(fmt)
                slices = []
                for _ in range(nfat):
                    raw = stream.read(esize)
                    if len(raw) != esize:
                        raise Unavailable("executable-signature-unverified")
                    fields = struct.unpack(fmt, raw)
                    slices.append((fields[2], fields[3]))
                max_end = 0
                for off, sz in slices:
                    if off + sz > file_size or _macho_slice_covered_end(stream, off, sz) != sz:
                        raise Unavailable("executable-signature-unverified")
                    max_end = max(max_end, off + sz)
                if max_end != file_size:
                    raise Unavailable("executable-signature-unverified")
            else:
                if _macho_slice_covered_end(stream, 0, file_size) != file_size:
                    raise Unavailable("executable-signature-unverified")
    except OSError:
        raise Unavailable("executable-signature-unverified") from None


def _codesign_provenance(vendor, resolved, *, timeout=5.0):
    """Verify native macOS Mach-O signature without executing the candidate binary."""
    spec = PROVIDER_EXECUTABLE_SPECS.get(vendor)
    if spec is None or sys.platform != "darwin":
        raise Unavailable("executable-provenance-unqualified")
    codesign = "/usr/bin/codesign"
    if not Path(codesign).is_file():
        raise Unavailable("executable-provenance-unqualified")
    _macho_no_trailing_bytes(resolved)
    try:
        verified = subprocess.run(
            [codesign, "--verify", "--strict", "--verbose=2", str(resolved)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if verified.returncode != 0:
            raise Unavailable("executable-signature-unverified")
        detail = subprocess.run(
            [codesign, "-dv", "--verbose=4", str(resolved)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if detail.returncode != 0:
            raise Unavailable("executable-signature-unverified")
    except (OSError, subprocess.SubprocessError):
        raise Unavailable("executable-signature-unverified") from None
    identifier = team_id = cdhash = binary_format = None
    signature_size = None
    hardened_runtime = False
    authorities = []
    for line in (detail.stderr + "\n" + detail.stdout).splitlines():
        if line.startswith("Identifier="):
            if identifier is not None:
                raise Unavailable("executable-signature-unverified")
            identifier = line.split("=", 1)[1].strip()
        elif line.startswith("TeamIdentifier="):
            if team_id is not None:
                raise Unavailable("executable-signature-unverified")
            team_id = line.split("=", 1)[1].strip()
        elif line.startswith("CDHash="):
            if cdhash is not None:
                raise Unavailable("executable-signature-unverified")
            cdhash = line.split("=", 1)[1].strip().lower()
        elif line.startswith("Format="):
            binary_format = line.split("=", 1)[1].strip()
        elif line.startswith("Signature size="):
            raw_size = line.split("=", 1)[1].strip()
            signature_size = int(raw_size) if raw_size.isdigit() else 0
        elif line.startswith("CodeDirectory "):
            hardened_runtime = "(runtime)" in line
        elif line.startswith("Authority="):
            authorities.append(line.split("=", 1)[1].strip())
    if (
        not binary_format
        or not (
            binary_format.startswith("Mach-O") or binary_format.startswith("app bundle with Mach-O")
        )
        or not signature_size
        or not hardened_runtime
    ):
        raise Unavailable("executable-signature-unverified")
    provenance = {
        "scheme": "macos-codesign-v1",
        "identifier": identifier,
        "team_id": team_id,
        "authorities": authorities,
        "cdhash": cdhash,
        "hardened_runtime": hardened_runtime,
    }
    if not _validate_provenance_object(vendor, provenance):
        raise Unavailable("executable-provenance-mismatch")
    return provenance


def verify_executable_provenance(vendor, path, *, timeout=5.0):
    """Verify safe file custody, exact sha256, and cryptographic vendor signature."""
    resolved, before_stamp = _executable_file_safety(path)
    try:
        sha256_hex = _file_sha256(resolved)
    except OSError:
        raise Unavailable("executable-unavailable") from None
    provenance = _codesign_provenance(vendor, resolved, timeout=timeout)
    after_resolved, after_stamp = _executable_file_safety(path)
    if after_resolved != resolved or after_stamp != before_stamp:
        raise Unavailable("executable-changed")
    return {"path": str(resolved), "sha256": sha256_hex, "provenance": provenance}


def observe_executable_provenance(vendor, path, *, timeout=5.0):
    """Non-throwing observation for recording verified provenance when available."""
    try:
        return {"verified": True, **verify_executable_provenance(vendor, path, timeout=timeout)}
    except Unavailable as exc:
        resolved = sha256_hex = None
        try:
            resolved = str(Path(path).resolve(strict=True))
            sha256_hex = _file_sha256(resolved)
        except OSError:
            pass
        return {
            "verified": False,
            "path": resolved,
            "sha256": sha256_hex,
            "reason": str(exc),
        }


def qualified_runtimes_path():
    """Private owner-only manifest path inside Harness's shared state directory."""
    lock = _load_sibling("_harness_session_locks", "harness_lock.py")
    return lock.lock_directory() / "qualified-runtimes.json"


def _read_private_manifest(path):
    path = Path(path).expanduser().absolute()
    if not os.path.lexists(path):
        raise FileNotFoundError(path)
    parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        parent_info = os.fstat(parent_fd)
        if parent_info.st_uid != os.getuid() or stat.S_IMODE(parent_info.st_mode) != 0o700:
            raise Unavailable("qualified-runtimes-unsafe")
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
    finally:
        os.close(parent_fd)
    try:
        before = os.fstat(fd)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != os.getuid()
            or before.st_nlink != 1
            or stat.S_IMODE(before.st_mode) != 0o600
            or before.st_size > MAX_QUALIFIED_RUNTIMES_BYTES
        ):
            raise Unavailable("qualified-runtimes-unsafe")
        body = os.read(fd, MAX_QUALIFIED_RUNTIMES_BYTES + 1)
        after = os.fstat(fd)
        if len(body) > MAX_QUALIFIED_RUNTIMES_BYTES or (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
            before.st_ctime_ns,
        ) != (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        ):
            raise Unavailable("qualified-runtimes-changed")
        return body
    finally:
        os.close(fd)


def load_qualified_runtimes(vendor, *, manifest_path=None):
    """Load strictly validated host-qualified executables for one vendor, or None if absent."""
    if vendor not in PROVIDER_EXECUTABLE_SPECS:
        raise Unavailable("qualified-runtimes-invalid")
    path = Path(manifest_path) if manifest_path is not None else qualified_runtimes_path()
    try:
        raw = _read_private_manifest(path)
    except FileNotFoundError:
        return None
    except OSError:
        raise Unavailable("qualified-runtimes-unsafe") from None
    try:
        doc = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_strict_json_object,
            parse_constant=_reject_json_constant,
        )
    except (ValueError, UnicodeError, RecursionError):
        raise Unavailable("qualified-runtimes-invalid") from None
    if not isinstance(doc, dict) or set(doc) != {"schema", "providers"}:
        raise Unavailable("qualified-runtimes-invalid")
    if doc["schema"] != QUALIFIED_RUNTIMES_SCHEMA:
        raise Unavailable("qualified-runtimes-invalid")
    providers = doc["providers"]
    if not isinstance(providers, dict) or set(providers) - set(PROVIDER_EXECUTABLE_SPECS):
        raise Unavailable("qualified-runtimes-invalid")
    if vendor not in providers:
        return None
    section = providers[vendor]
    if not isinstance(section, dict) or set(section) != {"qualified_executables"}:
        raise Unavailable("qualified-runtimes-invalid")
    entries = section["qualified_executables"]
    if not isinstance(entries, list) or len(entries) > MAX_QUALIFIED_ENTRIES_PER_PROVIDER:
        raise Unavailable("qualified-runtimes-invalid")
    spec = PROVIDER_EXECUTABLE_SPECS[vendor]
    allowed_entry_keys = {"path", "sha256", "version", "provenance", "qualified_at"}
    if "server_name" in spec:
        allowed_entry_keys.add("server_name")
    indexed = {}
    for entry in entries:
        if (
            not isinstance(entry, dict)
            or set(entry) - allowed_entry_keys
            or not {"path", "sha256", "version", "provenance"} <= set(entry)
        ):
            raise Unavailable("qualified-runtimes-invalid")
        entry_path = entry["path"]
        entry_sha = entry["sha256"]
        entry_version = entry["version"]
        if (
            not isinstance(entry_path, str)
            or not entry_path
            or len(entry_path) > 4096
            or "\0" in entry_path
            or not Path(entry_path).is_absolute()
            or os.path.normpath(entry_path) != entry_path
            or not isinstance(entry_sha, str)
            or not _SHA256_RE.fullmatch(entry_sha)
            or parse_provider_version(vendor, entry_version) is None
            or not _validate_provenance_object(vendor, entry["provenance"])
        ):
            raise Unavailable("qualified-runtimes-invalid")
        if "qualified_at" in entry and (
            not isinstance(entry["qualified_at"], str) or len(entry["qualified_at"]) > 100
        ):
            raise Unavailable("qualified-runtimes-invalid")
        if "server_name" in spec and entry.get("server_name") != spec["server_name"]:
            raise Unavailable("qualified-runtimes-invalid")
        key = (entry_path, entry_sha)
        if key in indexed:
            raise Unavailable("qualified-runtimes-duplicate")
        indexed[key] = entry
    return indexed


_VERSIONED_ANCHOR_DIRS = frozenset({"versions", "releases", "Cellar"})
_VERSION_SEGMENT_RE = re.compile(r"(?:^|[^0-9])([0-9]+\.[0-9]+\.[0-9]+)(?:[^0-9]|$)")


def _safe_anchor_dir(directory):
    try:
        info = Path(directory).lstat()
    except OSError:
        return False
    allowed_uids = {os.getuid(), 0}
    return (
        stat.S_ISDIR(info.st_mode)
        and info.st_uid in allowed_uids
        and not bool(stat.S_IMODE(info.st_mode) & 0o022)
    )


def _versioned_anchor_root(path_str):
    parts = Path(path_str).parts
    for idx, part in enumerate(parts):
        if part in _VERSIONED_ANCHOR_DIRS:
            root = Path(*parts[: idx + 1])
            if part == "Cellar" and idx + 1 < len(parts):
                root = Path(*parts[: idx + 2])
            return root
    return None


def _replacement_location_matches(vendor, prior_paths, candidate_resolved):
    """Require same canonical path (agy) or same owned versioned root (claude/codex)."""
    cand_str = str(candidate_resolved)
    if cand_str in prior_paths:
        return True
    if vendor == "agy":
        return False
    for prior in prior_paths:
        anchor = _versioned_anchor_root(prior)
        if anchor is None:
            continue
        try:
            anchor_resolved = anchor.resolve(strict=True)
        except OSError:
            continue
        if _safe_anchor_dir(anchor_resolved) and candidate_resolved.is_relative_to(anchor_resolved):
            return True
    return False


def _read_only_candidate_version(vendor, resolved):
    """Extract read-only metadata version without executing the candidate binary."""
    spec = PROVIDER_EXECUTABLE_SPECS.get(vendor)
    if spec is None:
        return None
    plist_path = Path(resolved).parent.parent / "Info.plist"
    if plist_path.is_file() and not plist_path.is_symlink():
        try:
            if plist_path.stat().st_size <= 65536:
                doc = plistlib.loads(plist_path.read_bytes())
                if (
                    isinstance(doc, dict)
                    and doc.get("CFBundleIdentifier") == spec["identifier"]
                    and isinstance(doc.get("CFBundleShortVersionString"), str)
                ):
                    raw = doc["CFBundleShortVersionString"].strip()
                    if parse_provider_version(vendor, raw) is not None:
                        return raw
        except (OSError, ValueError, TypeError, plistlib.InvalidFileException):
            pass
    anchor = _versioned_anchor_root(str(resolved))
    if anchor is not None:
        try:
            rel_parts = Path(resolved).relative_to(anchor).parts
        except ValueError:
            rel_parts = ()
        for seg in rel_parts:
            match = _VERSION_SEGMENT_RE.search(seg)
            if match is not None:
                candidate = match.group(1)
                if vendor == "codex":
                    candidate = f"codex-cli {candidate}"
                if parse_provider_version(vendor, candidate) is not None:
                    return candidate
    return None


def _max_manifest_version(vendor, entries):
    best_tuple = None
    best_str = None
    for entry in entries:
        ver = entry.get("version")
        parsed = parse_provider_version(vendor, ver)
        if parsed is not None and (best_tuple is None or parsed > best_tuple):
            best_tuple = parsed
            best_str = ver
    return best_str


def verify_qualified_executable_transition(
    vendor,
    prior_executable,
    candidate_path,
    *,
    prior_server=None,
    require_same_path=True,
    manifest_path=None,
    timeout=5.0,
):
    """Qualify a changed executable from a trusted predecessor + live authenticity.

    Never executes the candidate binary and never self-bootstraps from an
    unattested predecessor. Accepts either an explicitly pinned manifest target
    or a routine authentic vendor update at the anchored location whose
    strict codesign provenance and full-file Mach-O integrity verify; anti-rollback
    is enforced pre-spawn when metadata is available and during the normal
    requested native operation.
    """
    if not isinstance(prior_executable, dict):
        raise Unavailable("executable-prior-invalid")
    prior_path = prior_executable.get("path")
    prior_sha = prior_executable.get("sha256")
    if (
        not isinstance(prior_path, str)
        or not prior_path
        or not isinstance(prior_sha, str)
        or not _SHA256_RE.fullmatch(prior_sha)
    ):
        raise Unavailable("executable-prior-invalid")
    resolved, before_stamp = _executable_file_safety(candidate_path)
    resolved_str = str(resolved)
    if require_same_path:
        if prior_path != resolved_str:
            raise Unavailable("executable-path-changed")
    elif not _replacement_location_matches(vendor, {prior_path}, resolved):
        raise Unavailable("executable-path-changed")
    try:
        candidate_sha = _file_sha256(resolved)
    except OSError:
        raise Unavailable("executable-unavailable") from None
    indexed = load_qualified_runtimes(vendor, manifest_path=manifest_path)
    if indexed is not None and not indexed:
        raise Unavailable("executable-transition-unqualified")
    old_entry = indexed.get((prior_path, prior_sha)) if indexed else None
    new_entry = indexed.get((resolved_str, candidate_sha)) if indexed else None
    recorded_provenance = prior_executable.get("provenance")
    recorded_prov_valid = _validate_provenance_object(vendor, recorded_provenance)
    if old_entry is None and not recorded_prov_valid:
        raise Unavailable("executable-transition-unqualified")
    if (
        old_entry is not None
        and recorded_provenance is not None
        and recorded_provenance != old_entry["provenance"]
    ):
        raise Unavailable("executable-prior-provenance-mismatch")
    prior_prov = old_entry["provenance"] if old_entry is not None else recorded_provenance
    # Verify legacy/recorded continuity without inventing fields on prior records.
    spec = PROVIDER_EXECUTABLE_SPECS[vendor]
    recorded_version = prior_executable.get("version")
    if old_entry is not None:
        prior_version = old_entry["version"]
        if recorded_version is not None and recorded_version != prior_version:
            raise Unavailable("executable-prior-version-mismatch")
    else:
        prior_version = (
            prior_server.get("version")
            if isinstance(prior_server, dict) and isinstance(prior_server.get("version"), str)
            else recorded_version
        )
        if recorded_version is not None and prior_version != recorded_version:
            raise Unavailable("executable-prior-version-mismatch")
    if parse_provider_version(vendor, prior_version) is None:
        raise Unavailable("executable-prior-version-mismatch")
    if "server_name" in spec:
        if (
            not isinstance(prior_server, dict)
            or prior_server.get("version") != prior_version
            or prior_server.get("name") != spec["server_name"]
        ):
            raise Unavailable("executable-prior-server-mismatch")
    elif prior_server is not None:
        if not isinstance(prior_server, dict) or prior_server.get("version") != prior_version:
            raise Unavailable("executable-prior-server-mismatch")
    if new_entry is not None:
        allowed, reason = version_upgrade_allowed(vendor, prior_version, new_entry["version"])
        if not allowed:
            raise Unavailable(reason)
    # Cryptographic re-verification of the candidate binary on disk (never executes candidate).
    live = verify_executable_provenance(vendor, resolved, timeout=timeout)
    if live["sha256"] != candidate_sha:
        raise Unavailable("executable-provenance-mismatch")
    if new_entry is not None and live["provenance"] != new_entry["provenance"]:
        raise Unavailable("executable-provenance-mismatch")
    continuity_keys = ("scheme", "identifier", "team_id", "authorities", "hardened_runtime")
    if any(prior_prov[k] != live["provenance"][k] for k in continuity_keys):
        raise Unavailable("executable-provenance-mismatch")
    if live["provenance"]["cdhash"] == prior_prov["cdhash"]:
        raise Unavailable("executable-provenance-mismatch")
    target_version = (
        new_entry["version"]
        if new_entry is not None
        else _read_only_candidate_version(vendor, resolved)
    )
    if target_version is not None:
        allowed, reason = version_upgrade_allowed(vendor, prior_version, target_version)
        if not allowed:
            raise Unavailable(reason)
    after_resolved, after_stamp = _executable_file_safety(candidate_path)
    if after_resolved != resolved or after_stamp != before_stamp:
        raise Unavailable("executable-changed")
    result = {
        "path": resolved_str,
        "sha256": candidate_sha,
        "prior_version": prior_version,
        "version": target_version,
        "provenance": live["provenance"],
    }
    if "server_name" in spec:
        result["server_name"] = spec["server_name"]
    return result


def require_qualified_runtime_if_pinned(vendor, path, *, manifest_path=None, timeout=5.0):
    """Fail closed before executing an unverified binary when the host pins this vendor.

    If qualified-runtimes.json is absent or omits this vendor, returns None so
    unpinned hosts keep existing behavior. If the manifest is unsafe/invalid or
    has no trusted predecessor (qualified_executables: []), fails closed before
    spawn. When pinned with >=1 trusted predecessor, accepts either an exact
    manifest entry or a routine authentic vendor update at the anchored location
    that passes live strict codesign, full-file Mach-O integrity, distinct cdhash,
    and anti-rollback checks without speculative probes.
    """
    reason = "agy-runtime-changed" if vendor == "agy" else "runtime-not-qualified"
    try:
        indexed = load_qualified_runtimes(vendor, manifest_path=manifest_path)
    except Unavailable:
        raise Unavailable(reason) from None
    if indexed is None:
        return None
    if not indexed:
        raise Unavailable(reason)
    try:
        resolved, before_stamp = _executable_file_safety(path)
        candidate_sha = _file_sha256(resolved)
    except (OSError, Unavailable):
        raise Unavailable(reason) from None
    entry = indexed.get((str(resolved), candidate_sha))
    if entry is not None:
        try:
            live = verify_executable_provenance(vendor, resolved, timeout=timeout)
            after_resolved, after_stamp = _executable_file_safety(path)
        except Unavailable:
            raise Unavailable(reason) from None
        if (
            live["sha256"] != candidate_sha
            or live["provenance"] != entry["provenance"]
            or after_resolved != resolved
            or after_stamp != before_stamp
        ):
            raise Unavailable(reason)
        return entry
    prior_paths = {p for p, _ in indexed}
    if not _replacement_location_matches(vendor, prior_paths, resolved):
        raise Unavailable(reason)
    try:
        live = verify_executable_provenance(vendor, resolved, timeout=timeout)
        after_resolved, after_stamp = _executable_file_safety(path)
    except Unavailable:
        raise Unavailable(reason) from None
    if live["sha256"] != candidate_sha or after_resolved != resolved or after_stamp != before_stamp:
        raise Unavailable(reason)
    if live["provenance"]["cdhash"] in {e["provenance"]["cdhash"] for e in indexed.values()}:
        raise Unavailable(reason)
    max_prior = _max_manifest_version(vendor, indexed.values())
    pre_ver = _read_only_candidate_version(vendor, resolved)
    if pre_ver is not None and max_prior is not None:
        allowed, _ = version_upgrade_allowed(vendor, max_prior, pre_ver)
        if not allowed:
            raise Unavailable(reason)
    spec = PROVIDER_EXECUTABLE_SPECS[vendor]
    result = {
        "path": str(resolved),
        "sha256": candidate_sha,
        "provenance": live["provenance"],
        "version": pre_ver,
        "min_version": max_prior,
        "authentic_replacement": True,
    }
    if "server_name" in spec:
        result["server_name"] = spec["server_name"]
    return result


def classify_runtime_qualification(
    vendor,
    path,
    installed_version,
    *,
    observed_provenance=None,
    prior_provenance=None,
    prior_version=None,
    prior_sha256=None,
    manifest_path=None,
):
    """Report whether an installed binary is qualified via manifest or verified continuity.

    Never auto-writes the manifest and never self-bootstraps from unattested bytes.
    """
    prov = (
        observed_provenance
        if observed_provenance is not None
        else observe_executable_provenance(vendor, path)
    )
    if not prov.get("verified"):
        return "installed-unqualified", prov.get("reason") or "executable-signature-unverified"
    try:
        indexed = load_qualified_runtimes(vendor, manifest_path=manifest_path)
    except Unavailable as exc:
        return "installed-unqualified", str(exc)
    entry = indexed.get((prov["path"], prov["sha256"])) if indexed else None
    if entry is not None:
        if entry["provenance"] != prov["provenance"] or entry["version"] != installed_version:
            return "installed-unqualified", "executable-provenance-mismatch"
    else:
        prior_trusted = bool(
            isinstance(prior_provenance, dict)
            and prior_provenance.get("verified")
            and _validate_provenance_object(vendor, prior_provenance.get("provenance"))
        )
        manifest_trusted = bool(
            indexed
            and _replacement_location_matches(vendor, {p for p, _ in indexed}, Path(prov["path"]))
        )
        if not (prior_trusted or manifest_trusted):
            return (
                "installed-unqualified",
                "host-manifest-absent-or-unpinned"
                if indexed is None
                else "executable-not-in-qualified-manifest",
            )
        if (
            prior_trusted
            and prior_sha256 is not None
            and prov["sha256"] != prior_sha256
            and prior_provenance["provenance"].get("cdhash") == prov["provenance"].get("cdhash")
        ):
            return "installed-unqualified", "executable-provenance-mismatch"
    if prior_sha256 is not None and prov["sha256"] != prior_sha256:
        if prior_version is None:
            return "installed-unqualified", "prior-version-unavailable"
        allowed, reason = version_upgrade_allowed(vendor, prior_version, installed_version)
        if not allowed:
            return "installed-unqualified", reason
    return "qualified", "ok"
