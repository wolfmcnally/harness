"""Internal Harness native runtime: locks, transport, storage helpers, and terminal handoff.

External Python callers must import `harness_library`, not this private module.
"""

from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from functools import lru_cache, wraps
import importlib.util
import json
import os
from pathlib import Path
import re
import select
import shutil
import signal
import subprocess
import sys
import termios
import threading
import time
from types import SimpleNamespace
from typing import NamedTuple
import uuid

try:
    import pexpect
except ImportError:
    pexpect = None

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
CLAUDE_BG_RE = re.compile(r"backgrounded\s*·\s*([0-9a-f]{8,})", re.I)
CLAUDE_COPY_RE = re.compile(r"started a copy as\s+([0-9a-f]{8,})", re.I)
# CSI, OSC (terminated by BEL or ST; must not run past an ESC), DCS/SOS/PM/APC,
# charset designation, and single-character escapes such as ESC 7 / ESC 8.
ANSI_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[PX^_].*?\x1b\\"
    r"|[()][0-9A-Za-z]|[=>78DEHMNOc])",
    re.S,
)

_operation = threading.local()


def remaining(default: float) -> float:
    deadline = getattr(_operation, "deadline", None)
    if deadline is None:
        return default
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("Operation deadline expired")
    return min(default, left)


class HarnessError(Exception):
    def __init__(self, message, *, created_session_id=None, naming_outcome=None):
        super().__init__(message)
        self.created_session_id = created_session_id
        self.naming_outcome = naming_outcome


class Capture:
    """Minimal write/flush sink for PTY output when no screen capture is attached."""

    def write(self, s: str) -> None:
        pass

    def flush(self) -> None:
        pass


def _lock_module():
    name = "_harness_session_locks"
    cached = sys.modules.get(name)
    if cached is not None:
        return cached
    path = Path(__file__).resolve().with_name("harness_lock.py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


def lock_directory():
    return _lock_module().lock_directory()


@contextmanager
def session_lock(vendor, session_id):
    acp_mod = (
        _local_api_module().core._agy_module()
        if vendor == "agy"
        else _local_api_module().core._grok_module()
        if vendor == "grok"
        else None
    )
    try:
        namespace = (
            acp_mod.Namespace.selected().config
            if acp_mod is not None
            else claude_home() / "projects"
            if vendor == "claude"
            else codex_home()
        )
        with _lock_module().session_lock(vendor, sid(session_id), namespace):
            binding = getattr(_operation, "binding", None)
            if binding and binding["vendor"] == vendor and binding["session_id"] == session_id:
                _local_api_module().recheck_cli_target(
                    sys.modules[__name__], binding, _operation.setup_budget, _operation.action
                )
            yield
    except _lock_module().LockUnavailable as exc:
        raise HarnessError(exc.reason) from None
    except Exception as exc:
        if acp_mod is not None and isinstance(exc, acp_mod.Unavailable):
            raise HarnessError(str(exc)) from None
        raise


def serialized(vendor):
    def decorate(function):
        @wraps(function)
        def locked(session_id, *args, **kwargs):
            with session_lock(vendor, session_id):
                return function(session_id, *args, **kwargs)

        return locked

    return decorate


# Snapshot style evidence: the literal foreground colour and SGR 2 (faint) state of
# each character, reported for the reading agent and never interpreted here.
SGR_RE = re.compile(r"\x1b\[([0-9;:]*)m")


def _colour_tables():
    import pyte.graphics

    return pyte.graphics


def _extended_colour(values, i):
    """(colour, next index) for a 38/48/58 parameter at values[i]; colour None if unknown."""
    graphics = _colour_tables()
    mode = values[i + 1] if i + 1 < len(values) else None
    if mode == 5 and i + 2 < len(values):
        n = values[i + 2]
        valid = type(n) is int and 0 <= n < 256
        return ("#" + graphics.FG_BG_256[n] if valid else None), i + 3
    if mode == 2 and i + 4 < len(values):
        rgb = values[i + 2 : i + 5]
        valid = all(type(v) is int and 0 <= v < 256 for v in rgb)
        return ("#%02x%02x%02x" % tuple(rgb) if valid else None), i + 5
    if mode in (2, 5):  # truncated arguments must not be read as other attributes
        return None, len(values)
    return None, i + 1


def sgr_style(params, fg, faint):
    """Foreground and faint state after one SGR parameter list (ints or colon groups)."""
    graphics = _colour_tables()
    values = list(params) or [0]
    i = 0
    while i < len(values):
        value = values[i]
        if isinstance(value, tuple):  # colon sub-parameters, e.g. 38:2::r:g:b
            head, rest = value[0], [v for v in value[1:] if v is not None]
            if head == 38 and rest[:1] == [2] and len(rest) >= 4:
                fg = (
                    "#%02x%02x%02x" % tuple(rest[-3:])
                    if all(0 <= v < 256 for v in rest[-3:])
                    else fg
                )
            elif head == 38 and rest[:1] == [5] and len(rest) == 2 and 0 <= rest[1] < 256:
                fg = "#" + graphics.FG_BG_256[rest[1]]
            i += 1
            continue
        if value == 0:
            fg, faint = None, False
        elif value == 2:
            faint = True
        elif value == 22:
            faint = False
        elif value == 39:
            fg = None
        elif value in graphics.FG_ANSI:
            fg = graphics.FG_ANSI[value]
        elif value in graphics.FG_AIXTERM:
            fg = graphics.FG_AIXTERM[value]
        elif value in (38, 48, 58):
            colour, i = _extended_colour(values, i)
            if value == 38 and colour is not None:  # malformed colours change nothing
                fg = colour
            continue
        i += 1
    return fg, faint


def _sgr_params(text: str) -> list:
    out = []
    for part in text.split(";") if text else []:
        if ":" in part:
            out.append(tuple(int(x) if x else None for x in part.split(":")))
        else:
            out.append(int(part) if part else 0)
    return out


def style_runs(styles) -> list[list]:
    """[start, end, fg, faint] runs for characters with a non-default style."""
    runs: list[list] = []
    for index, (fg, faint) in enumerate(styles):
        if fg is None and not faint:
            continue
        if runs and runs[-1][1] == index and runs[-1][2:] == [fg, faint]:
            runs[-1][1] = index + 1
        else:
            runs.append([index, index + 1, fg, faint])
    return runs


def clean_styled(s: str) -> tuple[str, list[list]]:
    """clean(S) and its style runs, aligned by Unicode code point."""
    pieces, styles, fg, faint, start = [], [], None, False, 0
    for match in ANSI_RE.finditer(s):
        piece = s[start : match.start()].replace("\r", "")
        pieces.append(piece)
        styles.extend([(fg, faint)] * len(piece))
        sgr = SGR_RE.fullmatch(match.group(0))
        if sgr:
            try:
                fg, faint = sgr_style(_sgr_params(sgr.group(1)), fg, faint)
            except (TypeError, ValueError):
                pass  # a malformed sequence leaves the style unchanged
        start = match.end()
    piece = s[start:].replace("\r", "")
    pieces.append(piece)
    styles.extend([(fg, faint)] * len(piece))
    return "".join(pieces), style_runs(styles)


def cli(harness: str) -> str:
    binding = getattr(_operation, "binding", None)
    if binding and binding["vendor"] == harness:
        return binding["executable"]
    return os.getenv(f"HARNESS_{harness.upper()}_BIN", harness)


def _check_pinned_runtime(harness: str, command: str) -> None:
    if harness not in {"claude", "codex", "agy", "grok"}:
        return
    core = _local_api_module().core
    try:
        core.require_qualified_runtime_if_pinned(harness, shutil.which(command) or command)
    except core.Unavailable as exc:
        raise HarnessError(str(exc)) from None


def run(
    harness: str,
    args: list[str],
    timeout: float = 30.0,
    *,
    allow_failure: bool = False,
    cwd: str | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd = [cli(harness), *args]
    _check_pinned_runtime(harness, cmd[0])
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=remaining(timeout), cwd=cwd
        )
    except FileNotFoundError as exc:
        raise HarnessError(f"{harness} executable not found: {cmd[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise HarnessError(f"{harness} {' '.join(args[:2])}: timed out; result uncertain") from exc
    if result.returncode != 0 and not allow_failure:
        detail = (result.stderr or result.stdout).strip()
        raise HarnessError(
            f"{harness} {' '.join(args[:2])} failed ({result.returncode}): {detail[:1000]}"
        )
    return result


def sid(raw: str) -> str:
    try:
        return str(uuid.UUID(raw))
    except (ValueError, AttributeError) as exc:
        raise HarnessError(f"session-id must be a full UUID, got {raw!r}") from exc


def check_prompt_utf8(text: str) -> str:
    """Validate nonempty UTF-8 prompt bounds shared by all transports."""
    if not text:
        raise HarnessError("prompt cannot be empty")
    if len(text.encode("utf-8")) > 65536:
        raise HarnessError("prompt exceeds 64KiB")
    return text


def check_prompt(text: str) -> str:
    # Preserve literal text. These controls cannot safely cross bracketed PTY
    # framing; all other content is left to the native application.
    check_prompt_utf8(text)
    if "\x1b" in text or "\x7f" in text or any(ord(c) < 32 and c not in "\r\n\t" for c in text):
        raise HarnessError("prompt contains terminal-control characters")
    return text


def check_name(name: str) -> str:
    if (
        not isinstance(name, str)
        or not name.strip()
        or any(ord(c) < 32 or 127 <= ord(c) <= 159 or c in "\u2028\u2029" for c in name)
    ):
        raise HarnessError("name must be a nonempty single line with no control characters")
    if len(name) > 200:
        raise HarnessError("name is longer than 200 characters")
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        raise HarnessError("name must be valid UTF-8") from None
    return name


def same_text(a: str, b: str) -> bool:
    return a.replace("\r\n", "\n").strip() == b.replace("\r\n", "\n").strip()


# ---------------------------------------------------------------- JSONL files


def matching_rollouts(root: Path, session_id: str) -> list[Path]:
    if not root.is_dir():
        return []
    # Single-pass fixed-depth walk (Claude projects/* and Codex YYYY/MM/DD); ignores
    # symlinks and deep subagent trees.
    suffixes = (f"{session_id}.jsonl", f"{session_id}.jsonl.zst")
    paths: list[tuple[float, Path]] = []
    stack = [(root, 0)]
    while stack:
        directory, depth = stack.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if depth < 3:
                            stack.append((Path(entry.path), depth + 1))
                    elif entry.name.endswith(suffixes) and entry.is_file(follow_symlinks=False):
                        paths.append((entry.stat(follow_symlinks=False).st_mtime, Path(entry.path)))
        except OSError:
            continue
    paths.sort(key=lambda item: item[0], reverse=True)
    return [path for _, path in paths]


def iter_lines(path: Path, *, expected_identity=None):
    """Stream lines from a plain or .zst file, respecting _operation.deadline."""
    if path.suffix == ".zst":
        api = _local_api_module()
        try:
            executable = api._zstd_executable()
        except api.Unavailable as exc:
            raise HarnessError(
                f"{exc}: {path.name} needs an existing zstd executable on PATH or in conventional macOS locations"
            ) from None
        deadline = time.monotonic() + remaining(60)
        source = None
        process = None
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                info = os.fstat(fd)
                if (
                    expected_identity is not None
                    and (info.st_dev, info.st_ino) != expected_identity
                ):
                    raise HarnessError("session-association-changed")
                source = os.fdopen(fd, "rb")
            except BaseException:
                if source is None:
                    os.close(fd)
                raise
            try:
                process = subprocess.Popen(
                    [executable, "-dc"],
                    stdin=source,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
            except OSError as exc:
                raise HarnessError(f"Could not launch zstd: {exc}") from None
            out_fd = process.stdout.fileno()
            pending = bytearray()
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise HarnessError("deadline-exceeded")
                ready, _, _ = select.select([out_fd], [], [], min(0.05, left))
                if not ready:
                    continue
                chunk = os.read(out_fd, 65536)
                if not chunk:
                    if pending:
                        yield pending.decode("utf-8", errors="replace").rstrip("\r\n")
                    break
                pending.extend(chunk)
                while True:
                    cut = pending.find(b"\n")
                    if cut < 0:
                        break
                    line = bytes(pending[:cut])
                    del pending[: cut + 1]
                    yield line.decode("utf-8", errors="replace").rstrip("\r")
            left = max(0.01, deadline - time.monotonic())
            try:
                code = process.wait(timeout=left)
            except subprocess.TimeoutExpired:
                raise HarnessError("deadline-exceeded") from None
            if code != 0:
                err = process.stderr.read(300) if process.stderr else b""
                raise HarnessError(
                    f"Could not decompress {path}: {err.decode(errors='replace')[:300]}"
                )
        finally:
            if process is not None:
                if process.poll() is None:
                    process.kill()
                    try:
                        process.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        pass
                if process.stdout is not None:
                    process.stdout.close()
                if process.stderr is not None:
                    process.stderr.close()
            if source is not None:
                source.close()
        return
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if expected_identity is not None and (info.st_dev, info.st_ino) != expected_identity:
            raise HarnessError("session-association-changed")
        stream = os.fdopen(fd, "r", encoding="utf-8", errors="replace")
    except BaseException:
        os.close(fd)
        raise
    with stream:
        for line in stream:
            yield line.rstrip("\r\n")


def read_lines(path: Path) -> list[str]:
    return list(iter_lines(path))


def count_matches(path: Path | None, match) -> int:
    if path is None:
        return 0
    n = 0
    for line in iter_lines(path):
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        n += isinstance(rec, dict) and bool(match(rec))
    return n


# ---------------------------------------------------------------- PTY helpers


def require_pexpect() -> None:
    if pexpect is None:
        raise HarnessError("Missing pexpect: python3 -m pip install pexpect")


def pump(p, seconds: float) -> bool:
    """Keep reading the PTY (so the child never blocks on output). False on EOF."""
    deadline = time.monotonic() + remaining(seconds)
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            return True
        try:
            p.read_nonblocking(65536, timeout=min(0.1, left))
        except pexpect.TIMEOUT:
            pass
        except pexpect.EOF:
            return False


def wait_until(p, check, timeout: float):
    """Poll CHECK() while draining the PTY; return its first truthy value or None."""
    deadline = time.monotonic() + remaining(timeout)
    while True:
        value = check()
        if value:
            return value
        if time.monotonic() > deadline:
            return None
        if p is None:
            time.sleep(remaining(0.3))
        elif not pump(p, 0.3):
            return check() or None


DEFAULT_SIZE = (40, 132)  # (rows, cols) for Codex, whose sessions have no terminal of their own


def tui(
    harness: str,
    argv: list[str],
    timeout: float = 30.0,
    cwd: str | None = None,
    size: tuple[int, int] = DEFAULT_SIZE,
    output: Capture | None = None,
) -> tuple[object, Capture]:
    require_pexpect()
    env = dict(os.environ)
    if env.get("TERM") in (None, "", "dumb"):
        env["TERM"] = "xterm-256color"
    output = output if output is not None else Capture()
    cmd = cli(harness)
    _check_pinned_runtime(harness, cmd)
    try:
        p = pexpect.spawn(
            cmd,
            argv,
            env=env,
            encoding="utf-8",
            cwd=cwd,
            codec_errors="replace",
            timeout=remaining(timeout),
            dimensions=size,
            echo=False,
        )
    except (OSError, pexpect.ExceptionPexpect) as exc:
        raise HarnessError(f"Could not launch {harness}: {exc}") from exc
    p.logfile_read = output
    try:
        # Readiness is process liveness and native terminal input mode, never screen content.
        pump(p, min(0.6, remaining(timeout)))
        if not p.isalive():
            raise HarnessError(f"{harness} terminal exited during startup")
        wait_terminal_input(p, remaining(timeout))
        return p, output
    except Exception:
        close_tui(p)
        raise


def terminal_input_ready(p) -> bool:
    """Observe input-byte transport flags; never inspect or change native state."""
    try:
        fd = p.child_fd
        if type(fd) is not int or fd < 0:
            raise ValueError()
        attrs = termios.tcgetattr(fd)
    except (AttributeError, OSError, ValueError, termios.error):
        raise HarnessError("native-terminal-mode-unavailable") from None
    input_mask = sum(
        getattr(termios, flag, 0) for flag in ("IXON", "IXOFF", "ICRNL", "INLCR", "IGNCR", "ISTRIP")
    )
    local_mask = termios.ICANON | termios.ISIG
    return not (attrs[0] & input_mask or attrs[3] & local_mask)


def wait_terminal_input(p, timeout: float = 5.0) -> None:
    """Drain output until native raw input can carry this operation literally."""
    until = time.monotonic() + remaining(timeout)
    while True:
        if not p.isalive():
            raise HarnessError("native-terminal-exited")
        if terminal_input_ready(p):
            return
        left = min(until - time.monotonic(), remaining(timeout))
        if left <= 0:
            raise HarnessError("native-terminal-mode-unavailable")
        if not pump(p, min(0.05, left)):
            raise HarnessError("native-terminal-exited")


def send_terminal(p, text: str) -> None:
    """API-mode PTY writes obey the same deadline even if the child stops reading."""
    if getattr(_operation, "deadline", None) is None or not hasattr(p, "child_fd"):
        p.send(text)
        return
    fd = p.child_fd
    blocking = os.get_blocking(fd)
    data = memoryview(text.encode("utf-8"))
    os.set_blocking(fd, False)
    try:
        while data:
            ready, writable, _ = select.select([fd], [fd], [], remaining(0.05))
            if ready:
                pump(p, min(0.01, remaining(0.01)))
            if writable:
                try:
                    count = os.write(fd, data[:4096])
                except BlockingIOError:
                    continue
                data = data[count:]
    finally:
        os.set_blocking(fd, blocking)


def send_control(p, char: str) -> None:
    if getattr(_operation, "deadline", None) is None or not hasattr(p, "child_fd"):
        p.sendcontrol(char)
    else:
        send_terminal(p, chr(ord(char.lower()) - ord("a") + 1))


def _close_paste(p, original_deadline, cap=0.25):
    """Best-effort closing marker, within the original overall deadline."""
    previous = getattr(_operation, "deadline", None)
    until = time.monotonic() + cap
    if original_deadline is not None:
        until = min(until, original_deadline)
    try:
        if until <= time.monotonic():
            return False
        _operation.deadline = until
        send_terminal(p, "\x1b[201~")
        return True
    except Exception:
        return False
    finally:
        _operation.deadline = previous


def paste(
    p, value: str, *, before_submit=None, before_write=None, stage_state=None, paste_timeout=None
) -> None:
    state = stage_state if stage_state is not None else {}
    # A readiness failure has emitted zero bytes, including closing/detach keys.
    wait_terminal_input(p)
    if before_write is not None:
        before_write()
    state.update(
        started=True, body_complete=False, closing_marker="not_attempted", enter_sent=False
    )
    original = getattr(_operation, "deadline", None)
    try:
        if paste_timeout is not None:
            until = time.monotonic() + paste_timeout
            _operation.deadline = min(until, original) if original is not None else until
        send_terminal(p, "\x1b[200~")
        send_terminal(p, value)
        state["body_complete"] = True
    finally:
        _operation.deadline = original
        state["closing_marker"] = "complete" if _close_paste(p, original) else "unverified"
    if state["closing_marker"] != "complete":
        raise TimeoutError("paste closing marker unverified")
    pump(p, 0.3)
    if before_submit is not None:
        before_submit()
    send_terminal(p, "\r")
    state["enter_sent"] = True


def close_tui(p) -> None:
    if p.isalive():
        # Only our frontend; never pexpect's SIGINT escalation or terminal Ctrl-C.
        p.kill(signal.SIGHUP)
        until = time.monotonic() + 0.15
        while p.isalive() and time.monotonic() < until:
            time.sleep(0.01)
        if p.isalive():
            p.kill(signal.SIGKILL)
            until = time.monotonic() + 0.15
            while p.isalive() and time.monotonic() < until:
                time.sleep(0.01)
    if not getattr(p, "closed", False):
        if not p.isalive():
            p.close(force=False)
        elif getattr(p, "child_fd", -1) >= 0:
            try:
                os.close(p.child_fd)
            except OSError:
                pass
            p.child_fd = -1
            p.closed = True


# ---------------------------------------------------------------- Claude


def claude_roster() -> list[dict]:
    data = run("claude", ["agents", "--json", "--all"]).stdout
    try:
        parsed = json.loads(data)
    except json.JSONDecodeError as exc:
        raise HarnessError(f"Claude agents did not return JSON: {data[:300]!r}") from exc
    if isinstance(parsed, dict):
        parsed = parsed.get("agents", parsed.get("sessions"))
    if not isinstance(parsed, list):
        raise HarnessError("Unexpected Claude agents JSON shape")
    return [j for j in parsed if isinstance(j, dict)]


def claude_entries(session_id: str) -> list[dict]:
    return [j for j in claude_roster() if j.get("sessionId") == session_id]


def claude_job(session_id: str) -> dict | None:
    matches = [j for j in claude_entries(session_id) if j.get("kind") == "background"]
    if len(matches) > 1:
        raise HarnessError(f"Multiple Claude background jobs have session ID {session_id}")
    return matches[0] if matches else None


def claude_job_by_short(short: str) -> dict | None:
    matches = [j for j in claude_roster() if str(j.get("id", "")).lower() == short.lower()]
    if len(matches) > 1:
        raise HarnessError(f"Multiple Claude background jobs share short ID {short}")
    return matches[0] if matches else None


def claude_running(job: dict | None) -> bool:
    # The roster lists a pid only while a session process exists; a stopped or
    # finished background job keeps its entry with state "done" and no pid.
    return bool(job and job.get("pid"))


def claude_home() -> Path:
    return Path(os.getenv("CLAUDE_CONFIG_DIR", "~/.claude")).expanduser()


def claude_transcript(session_id: str) -> Path | None:
    paths = matching_rollouts(claude_home() / "projects", session_id)
    return paths[0] if paths else None


def claude_tty_size(job: dict) -> tuple[int, int]:
    """(rows, cols) of the terminal the session's own process runs on.

    A viewer's size is imposed on the session and stays after it leaves, so
    `claude attach` must run at exactly this size. This only asks; `stty` run
    as an ordinary child cannot take the device as its controlling terminal.
    """
    pid = job.get("pid")
    out = subprocess.run(
        ["ps", "-o", "tty=", "-p", str(pid)], capture_output=True, text=True, timeout=remaining(10)
    )
    tty = out.stdout.strip()
    if out.returncode != 0 or not tty or tty in ("?", "??", "-"):
        raise HarnessError(
            f"Claude session process {pid} has no terminal, so its size is unknown; "
            "not attaching, because attaching at another size resizes the session"
        )
    flag = "-f" if sys.platform == "darwin" else "-F"
    out = subprocess.run(
        ["stty", flag, f"/dev/{tty}", "size"],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=remaining(10),
    )
    m = re.fullmatch(r"(\d+) (\d+)\s*", out.stdout)
    if out.returncode != 0 or not m or "0" in (m.group(1), m.group(2)):
        raise HarnessError(
            f"Could not read the size of /dev/{tty}; not attaching, because "
            "attaching at another size resizes the session"
        )
    return int(m.group(1)), int(m.group(2))


def claude_attach(job: dict, output: Capture | None = None):
    return tui("claude", ["attach", str(job["id"])], size=claude_tty_size(job), output=output)


def detach_claude(p) -> None:
    # Ctrl+Z is attach's documented "drop back to your shell"; the background
    # session keeps running. Never send Escape here: in the chat it cancels
    # the running turn.
    if not terminal_input_ready(p):
        raise HarnessError("native-terminal-mode-unavailable")
    send_control(p, "z")
    if pump(p, 5.0):
        close_tui(p)  # only the attach frontend; the background job is separate
        if getattr(_operation, "deadline", None) is not None:
            raise HarnessError("detach-unverified")
        return False  # no native detach completion was observed
    return True


def claude_new(
    prompt: str, name: str | None, model: str, effort: str, *, cwd: str | None = None
) -> str:
    argv = ["--bg", "--model", model, "--effort", effort]
    if name is not None:
        argv += ["--name", name]
    argv += ["--", prompt]  # one argv string, including any newlines
    result = run("claude", argv, timeout=60.0, cwd=cwd)
    match = CLAUDE_BG_RE.search(result.stdout + result.stderr)
    if not match:
        raise HarnessError(
            f"Claude didn't report a background job: {(result.stdout + result.stderr)[-1000:]}"
        )
    short = match.group(1)
    job = wait_until(
        None,
        lambda: (lambda j: j if j and j.get("sessionId") else None)(claude_job_by_short(short)),
        12,
    )
    if not job:
        raise HarnessError(
            f"Claude created job {short}, but its full session UUID wasn't available"
        )
    return sid(job["sessionId"])


@serialized("claude")
def claude_steer(session_id: str, prompt: str) -> None:
    # The outer lock covers the whole operation; the shared lock-held delivery
    # core revives the session if needed, exactly as harness.v1 delivery does.
    _local_api_module()._claude_cli_steer(SimpleNamespace(**globals()), session_id, prompt)


@serialized("claude")
def claude_rename(session_id: str, name: str) -> None:
    _local_api_module()._claude_cli_rename(SimpleNamespace(**globals()), session_id, name)


@serialized("claude")
def claude_stop(session_id: str) -> None:
    entries = claude_entries(session_id)
    background = [j for j in entries if j.get("kind") == "background"]
    if len(background) > 1:
        raise HarnessError(f"Multiple Claude background jobs have session ID {session_id}")
    job = background[0] if background else None
    if job is None:
        if any(j.get("pid") for j in entries):
            raise HarnessError(
                f"Claude session {session_id} is an interactive terminal session, "
                "not a background job; close it there"
            )
        if claude_transcript(session_id):
            return  # no managed process; already stopped
        raise HarnessError(f"Unknown Claude session {session_id}")
    if not job.get("id"):
        raise HarnessError("Claude job has no management ID")
    if not claude_running(job):
        return  # already stopped: don't restart or reissue a native stop
    result = run("claude", ["stop", str(job["id"])], allow_failure=True)
    # Wait until the roster agrees, so an immediate steer/rename does not race a
    # half-stopped session (Claude would then fork a copy instead of resuming).
    if not wait_until(None, lambda: not claude_running(claude_job(session_id)), 15.0):
        raise HarnessError(
            f"Claude stop did not take effect: {(result.stderr or result.stdout).strip()}"
        )


# ---------------------------------------------------------------- Codex


def codex_home() -> Path:
    return Path(os.getenv("CODEX_HOME", "~/.codex")).expanduser()


def codex_rollout(session_id: str) -> tuple[str, Path | None]:
    base = codex_home()
    active = matching_rollouts(base / "sessions", session_id)
    archived = matching_rollouts(base / "archived_sessions", session_id)
    if active and archived:
        raise HarnessError(f"Session {session_id} exists in both active and archived Codex storage")
    if active:
        return "active", active[0]
    if archived:
        return "archived", archived[0]
    return "absent", None


def codex_index_path() -> Path:
    return codex_home() / "session_index.jsonl"


def codex_index_name(session_id: str) -> str | None:
    path = codex_index_path()
    if not path.is_file():
        return None
    name = None
    for line in iter_lines(path):
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict) and rec.get("id") == session_id and "thread_name" in rec:
            name = rec["thread_name"]
    return name


def codex_flags() -> list[str]:
    # --remote unix:// attaches the TUI to the shared app-server daemon, so a
    # turn survives the TUI exiting. Without it the TUI runs an embedded
    # server and exiting aborts the turn. The update check is disabled because
    # its menu would otherwise receive our keystrokes.
    argv = [
        "--remote",
        "unix://",
        "-c",
        "check_for_update_on_startup=false",
        "-c",
        'tui.resume_cwd="session"',
    ]
    return argv


def check_setting(value) -> bool:
    """One rule for explicit model/effort values: nonempty, bounded, no edge space or controls."""
    return (
        isinstance(value, str)
        and bool(value)
        and len(value) <= 128
        and value == value.strip()
        and not any(ord(c) < 32 or ord(c) == 127 for c in value)
    )


def codex_message_text(rec: dict, role: str) -> str | None:
    payload = rec.get("payload")
    if not isinstance(payload, dict):
        return None
    if (
        role == "user"
        and payload.get("type") == "user_message"
        and isinstance(payload.get("message"), str)
    ):
        return payload["message"]
    if payload.get("type") == "message" and payload.get("role") == role:
        parts = payload.get("content")
        if isinstance(parts, list):
            return "".join(part.get("text", "") for part in parts if isinstance(part, dict))
    return None


def codex_has_prompt(recs: list[dict], prompt: str) -> bool:
    return any(
        (t := codex_message_text(r, "user")) is not None and same_text(t, prompt) for r in recs
    )


def codex_new(
    prompt: str, name: str | None, model: str, effort: str, *, cwd: str | None = None
) -> str:
    # No terminal UI: create, prompt and name through the daemon's typed RPC, with
    # state taken only from the native response and durable records.
    return _local_api_module()._codex_cli_new(
        SimpleNamespace(**globals()), prompt, name, model, effort, cwd
    )


def codex_check_endpoint(endpoint):
    proxy = _local_api_module().core._proxy_module()
    try:
        proxy.validate_endpoint(endpoint)
    except getattr(proxy, "ProxyUnavailable", ()) as exc:
        raise HarnessError(exc.reason) from None


def _local_api_module():
    cached = sys.modules.get("harness_api")
    if cached is not None:
        return cached
    path = Path(__file__).resolve().with_name("harness_api.py")
    spec = importlib.util.spec_from_file_location("harness_api", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["harness_api"] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop("harness_api", None)
        raise
    return module


@serialized("codex")
def codex_steer(session_id: str, prompt: str, *, endpoint: str) -> None:
    # The outer lock also covers daemon discovery/lifecycle. The API's private
    # lock-held core cannot be selected through a public wire request.
    _local_api_module()._codex_cli_steer(SimpleNamespace(**globals()), session_id, prompt, endpoint)


@serialized("codex")
def codex_rename(session_id: str, name: str, *, endpoint: str) -> None:
    _local_api_module()._codex_cli_rename(SimpleNamespace(**globals()), session_id, name, endpoint)


@serialized("codex")
def codex_stop(session_id: str, *, endpoint: str | None) -> None:
    state, _ = codex_rollout(session_id)
    if state == "archived":
        return  # idempotent
    if state == "absent":
        raise HarnessError(f"Unknown Codex session {session_id}")
    # Archive is the only native *headless* CLI equivalent of stopping/unloading
    # a single Codex thread. It interrupts running work and preserves history.
    # Important: Codex may also archive descendant agent transcripts.
    codex_check_endpoint(endpoint)
    run("codex", ["archive", "--remote", endpoint, session_id])
    new_state, _ = codex_rollout(session_id)
    if new_state != "archived":
        raise HarnessError("Codex archive returned success, but stopped state was not verified")


# ---------------------------------------------------------------- snapshot

# pyte does not understand some sequences current TUIs send (kitty keyboard
# protocol, xterm modifyOtherKeys and other private-marker CSI) and would print
# their final byte as text. They never change what is on screen, so drop them.
UNSUPPORTED_CSI_RE = re.compile(r"\x1b\[[<>=][0-9;:]*[@-~]|\x1b\[\?[0-9;:]*[un]")
SNAPSHOT_QUIET = 0.75  # seconds of silence that count as a settled screen


class ScreenCapture:
    """Capture that rebuilds the visible screen with the pyte emulator."""

    def __init__(self, size: tuple[int, int]):
        try:
            import pyte
        except ImportError as exc:
            raise HarnessError("snapshot needs pyte: python3 -m pip install pyte") from exc
        rows, cols = size
        self.screen = _faint_screen(pyte)(cols, rows)
        self.stream = pyte.Stream(self.screen)
        self.pending = ""
        self.last_output = time.monotonic()

    def write(self, s: str) -> None:
        self.last_output = time.monotonic()
        data = self.pending + s
        # Hold back an escape sequence split across reads, so the filter sees it whole.
        cut = data.rfind("\x1b")
        if cut != -1 and len(data) - cut < 64 and not ANSI_RE.match(data, cut):
            data, self.pending = data[:cut], data[cut:]
        else:
            self.pending = ""
        self.stream.feed(UNSUPPORTED_CSI_RE.sub("", data))

    def flush(self) -> None:
        pass

    def screen_text(self) -> str:
        return self.screen_frame()[0]

    def screen_frame(self) -> tuple[str, list[list]]:
        """The visible text and its style runs, built from the same cells."""
        from wcwidth import wcwidth

        rows = []
        for y in range(self.screen.lines):
            line, text, styles, wide = self.screen.buffer[y], [], [], False
            for x in range(self.screen.columns):
                if wide:  # the stub cell after a wide character
                    wide = False
                    continue
                cell = line[x]
                wide = bool(cell.data) and wcwidth(cell.data[0]) == 2
                fg = None if cell.fg == "default" else cell.fg
                fg = "#" + fg if fg and re.fullmatch(r"[0-9a-f]{6}", fg) else fg
                text.append(cell.data)
                styles.extend([(fg, getattr(cell, "faint", False))] * len(cell.data))
            joined = "".join(text)
            keep = len(joined.rstrip())
            rows.append((joined[:keep], styles[:keep]))
        while rows and not rows[-1][0]:
            rows.pop()
        text, styles = [], []
        for index, (row, row_styles) in enumerate(rows):
            if index:
                text.append("\n")
                styles.append((None, False))
            text.append(row)
            styles.extend(row_styles)
        return "".join(text), style_runs(styles)


@lru_cache(maxsize=1)
def _faint_screen(pyte):
    """pyte 0.8.2 discards SGR 2; carry it as a cell attribute so frames can report it."""
    base = pyte.screens.Char
    FaintChar = NamedTuple(
        "FaintChar", [*((n, base.__annotations__[n]) for n in base._fields), ("faint", bool)]
    )
    FaintChar.__new__.__defaults__ = (
        *(base._field_defaults[n] for n in base._fields[1:]),
        False,
    )

    class FaintScreen(pyte.Screen):
        @property
        def default_char(self):
            return FaintChar(**pyte.Screen.default_char.fget(self)._asdict(), faint=False)

        def _attrs(self):
            attrs = self.cursor.attrs
            return attrs if isinstance(attrs, FaintChar) else FaintChar(**attrs._asdict())

        def reset(self):
            super().reset()
            self.cursor.attrs = self.default_char

        def _erase(self, erase, *args, **kwargs):
            # pyte fills erased cells with the cursor style; blanks carry no visible fg/faint.
            attrs = self._attrs()
            self.cursor.attrs = attrs._replace(fg="default", faint=False)
            try:
                erase(*args, **kwargs)
            finally:
                self.cursor.attrs = attrs

        def erase_in_line(self, *args, **kwargs):
            self._erase(super().erase_in_line, *args, **kwargs)

        def erase_in_display(self, *args, **kwargs):
            self._erase(super().erase_in_display, *args, **kwargs)

        def erase_characters(self, *args, **kwargs):
            self._erase(super().erase_characters, *args, **kwargs)

        def select_graphic_rendition(self, *attrs, **kwargs):
            try:
                _, faint = sgr_style(attrs, None, self._attrs().faint)
            except (TypeError, ValueError):
                faint = self._attrs().faint
            super().select_graphic_rendition(*attrs, **kwargs)
            self.cursor.attrs = self._attrs()._replace(faint=faint)

    return FaintScreen


def settle(p, capture: ScreenCapture, timeout: float) -> bool:
    """Wait for the screen to go quiet. False if it was still changing at the deadline."""
    deadline = time.monotonic() + remaining(timeout)
    while True:
        now = time.monotonic()
        if now - capture.last_output >= SNAPSHOT_QUIET:
            return True
        if now > deadline:
            return False
        if not pump(p, 0.1):
            raise HarnessError("the session viewer exited before the screen could be read")


# ---------------------------------------------------------------- log

# Claude transcripts interleave the conversation with bookkeeping records
# (attachments, settings snapshots, raw API request blobs holding the whole
# system prompt, per-turn hook/duration stats). Only the conversation, and
# system notices that carry text (compaction, local commands), are trace.
CLAUDE_TRACE_TYPES = {"user", "assistant", "queue-operation"}


def claude_trace_record(rec: dict) -> bool:
    if rec.get("type") == "system":
        return isinstance(rec.get("content"), str) and bool(rec["content"].strip())
    return rec.get("type") in CLAUDE_TRACE_TYPES


def trace_record(rec: dict) -> str:
    """Render JSONL events as readable trace lines without dropping metadata."""
    timestamp = rec.get("timestamp") or rec.get("time") or ""
    typ = str(rec.get("type", "event"))
    payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else rec
    event_kind = str(payload.get("type", typ))
    msg = payload.get("message")
    fragments = []
    if isinstance(msg, str):
        fragments.append(msg)
    elif isinstance(msg, dict):
        content = msg.get("content")
        if isinstance(content, str):
            fragments.append(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict):
                    text = part.get("text") or part.get("thinking")
                    if isinstance(text, str):
                        fragments.append(text)
                    elif part.get("type") in {"tool_use", "tool_result"}:
                        fragments.append(
                            json.dumps(part, ensure_ascii=False, separators=(",", ":"))
                        )
    if not fragments and isinstance(payload.get("text"), str):
        fragments.append(payload["text"])
    if not fragments and isinstance(payload.get("content"), str):
        fragments.append(payload["content"])
    if not fragments and isinstance(payload.get("content"), list):
        for part in payload["content"]:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                fragments.append(part["text"])
    if not fragments:
        # Include non-text event metadata, such as tool execution and state transitions.
        fragments.append(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    prefix = f"{timestamp} [{event_kind}] ".lstrip()
    return prefix + "\n".join(fragments)


def transcript_tail(path: Path, n: int, keep=None, *, expected_identity=None) -> str:
    lines = deque(maxlen=n)
    for raw in iter_lines(path, expected_identity=expected_identity):
        try:
            event = json.loads(raw)
            if isinstance(event, dict):
                if keep is not None and not keep(event):
                    continue
                rendered = trace_record(event)
            else:
                rendered = str(event)
        except json.JSONDecodeError:
            rendered = raw
        for line in rendered.splitlines():
            lines.append(line)
    return "\n".join(lines)


def interactive_attach(binding, api, budget):
    """Replace this process with the native client; no terminal proxy or hidden wake."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise HarnessError("attach requires terminal stdin and stdout")
    vendor, session_id = binding["vendor"], binding["session_id"]
    with session_lock(vendor, session_id):
        # session_lock performs the exact binding recheck before exec. Its
        # O_CLOEXEC descriptors deliberately do not outlive this setup seam.
        if vendor == "claude":
            # The shared revival path wakes a stopped or saved-only session first.
            job = api._claude_cli_attach_job(SimpleNamespace(**globals()), session_id)
            argv = [binding["executable"], "attach", str(job["id"])]
        else:
            api._codex_cli_attach_ready(
                SimpleNamespace(**globals()), session_id, binding["endpoint"]
            )
            flags = codex_flags()
            flags[1] = binding["endpoint"]
            argv = [binding["executable"], *flags, "resume", session_id]
        budget.left()
        # Python ignores these at startup. Native exec must start with the
        # shell-style defaults, as subprocess restore_signals does.
        previous_signals = {}
        try:
            for name in ("SIGPIPE", "SIGXFZ", "SIGXFSZ"):
                sig = getattr(signal, name, None)
                if sig is not None:
                    previous_signals[sig] = signal.signal(sig, signal.SIG_DFL)
            os.execvpe(binding["executable"], argv, os.environ.copy())
        finally:
            # Successful exec never returns; restore the wrapper on failure.
            for sig, previous in previous_signals.items():
                signal.signal(sig, previous)
