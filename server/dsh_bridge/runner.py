"""Run one ``dsh --profile <name>`` task and normalise its NDJSON event stream."""

from __future__ import annotations

import asyncio
import atexit
import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .config import ConfigError, Settings, validate_session_id
from .patch import build_patch

USAGE_KEYS = (
    "inputTokens",
    "outputTokens",
    "totalTokens",
    "cacheReadTokens",
    "cacheWriteTokens",
    "reasoningTokens",
)
SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".next",
    ".turbo",
    "dist",
    "build",
    "target",
    "obj",
    "out",
    "coverage",
    ".dsh-bridge-tmp",
}
MAX_SCANNED = 8000
SCRATCH_DIR_NAME = ".dsh-bridge-tmp"
PROGRESS_INTERVAL = 0.4
PROGRESS_TOOL_LINES = 6
CREATE_BREAKAWAY_FROM_JOB = 0x01000000

# Pids of dsh runs still alive, so a host shutdown does not leave orphan trees.
_live_pids: dict[int, str] = {}


def _register(pid: int, label: str) -> None:
    _live_pids[pid] = label


def _unregister(pid: int) -> None:
    _live_pids.pop(pid, None)


def _kill_pid_tree(pid: int) -> None:
    """Best-effort kill of one process and its descendants."""
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        return
    try:
        os.killpg(os.getpgid(pid), signal.SIGKILL)
    except (OSError, ProcessLookupError):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def terminate_all_live() -> None:
    """Kill every dsh tree this process started; registered with atexit."""
    for pid in list(_live_pids):
        _kill_pid_tree(pid)
    _live_pids.clear()


atexit.register(terminate_all_live)


@dataclass
class ParsedRun:
    session_id: str = ""
    final_text: str = ""
    texts: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=dict)

    @property
    def summary(self) -> str:
        if self.final_text.strip():
            return self.final_text.strip()
        if self.texts:
            return self.texts[-1].strip()
        if self.errors:
            return "; ".join(self.errors)[:2000]
        return ""


def _apply_event(parsed: ParsedRun, event: object) -> None:
    if not isinstance(event, dict):
        return
    kind = event.get("type")
    if kind == "session":
        session_id = event.get("sessionId")
        if isinstance(session_id, str):
            parsed.session_id = session_id
    elif kind == "text":
        text = event.get("text")
        if isinstance(text, str) and text.strip():
            parsed.texts.append(text)
    elif kind == "final":
        text = event.get("text")
        if isinstance(text, str):
            parsed.final_text = text
    elif kind == "error":
        message = event.get("message") or event.get("code") or "unknown error"
        parsed.errors.append(str(message))
    elif kind in {"tool_call", "tool_result"}:
        name = event.get("name") or event.get("tool") or ""
        phase = "call" if kind == "tool_call" else "result"
        parsed.tools.append(f"{phase}: {name}".strip(": "))
    elif kind == "status":
        usage = event.get("usage")
        if isinstance(usage, dict):
            for key in USAGE_KEYS:
                value = usage.get(key)
                if isinstance(value, int):
                    parsed.usage[key] = parsed.usage.get(key, 0) + value


def parse_events(stdout_text: str) -> ParsedRun:
    """Project the ``--json`` event stream (session/text/tool_*/status/final/error)."""
    parsed = ParsedRun()
    for raw in stdout_text.splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        _apply_event(parsed, event)
    return parsed


class _EventTail:
    """Reads only the bytes appended since the last poll, for live progress."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.offset = 0
        self.buffer = ""
        self.parsed = ParsedRun()

    def poll(self) -> ParsedRun:
        try:
            with open(self.path, "rb") as handle:
                handle.seek(self.offset)
                chunk = handle.read()
                self.offset += len(chunk)
        except OSError:
            return self.parsed
        if not chunk:
            return self.parsed
        self.buffer += chunk.decode("utf-8", errors="replace")
        lines = self.buffer.split("\n")
        self.buffer = lines.pop()
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            _apply_event(self.parsed, event)
        return self.parsed


def resolve_dsh(settings: Settings) -> str:
    """Locate the dsh launcher on PATH or as an absolute path."""
    found = shutil.which(settings.dsh_bin)
    if found:
        # PowerShell shims cannot be exec'd as a child process; prefer the .cmd one.
        if found.lower().endswith(".ps1"):
            sibling = Path(found).with_suffix(".cmd")
            if sibling.is_file():
                return str(sibling)
        return found
    candidate = Path(settings.dsh_bin).expanduser()
    if candidate.is_file():
        return str(candidate)
    raise ConfigError(
        f"dsh executable {settings.dsh_bin!r} not found; set DSH_BIN to the dsh launcher path"
    )


def _wrap(cmd: list[str]) -> list[str]:
    """A .cmd/.bat launcher cannot be exec'd directly on Windows; route it through cmd.exe."""
    if os.name == "nt" and cmd[0].lower().endswith((".cmd", ".bat")):
        return ["cmd.exe", "/d", "/c", *cmd]
    return cmd


async def probe_version(executable: str, timeout_sec: int = 60) -> tuple[int | None, str, str]:
    """Run ``<dsh> --version`` with file-backed stdio; returns (code, text, error)."""
    with tempfile.TemporaryDirectory(prefix="dsh-bridge-probe-") as tmp:
        out_path = Path(tmp) / "out.txt"
        err_path = Path(tmp) / "err.txt"
        stdin_file = open(os.devnull, "rb")
        stdout_file = open(out_path, "wb")
        stderr_file = open(err_path, "wb")
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *_wrap([executable, "--version"]),
                stdin=stdin_file,
                stdout=stdout_file,
                stderr=stderr_file,
            )
            await asyncio.wait_for(proc.wait(), timeout=float(timeout_sec))
        except asyncio.TimeoutError:
            # Kill before the temp dir is removed: on Windows a surviving child
            # keeps the redirected files open and cleanup raises PermissionError.
            if proc is not None:
                await _terminate(proc)
            return None, "", f"dsh --version timed out after {timeout_sec}s"
        except OSError as error:
            return None, "", f"{type(error).__name__}: {error}"
        finally:
            stdin_file.close()
            stdout_file.close()
            stderr_file.close()
        text = (_read_text(out_path) or _read_text(err_path)).strip()
        return proc.returncode, text.splitlines()[0] if text else "", ""


async def _terminate(proc: asyncio.subprocess.Process) -> None:
    """Kill the whole process tree; dsh spawns tools of its own."""
    _unregister(proc.pid)
    if proc.returncode is None:
        await asyncio.to_thread(_kill_pid_tree, proc.pid)
    try:
        await asyncio.wait_for(proc.wait(), timeout=5)
    except asyncio.TimeoutError:
        pass


def _recent_artifacts(root: Path, since: float, limit: int = 20) -> list[str]:
    """Files touched since the task started, skipping dependency and build trees."""
    found: list[str] = []
    stack = [root]
    scanned = 0
    while stack and scanned < MAX_SCANNED:
        current = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            continue
        for entry in entries:
            scanned += 1
            if scanned >= MAX_SCANNED:
                break
            try:
                if entry.is_dir(follow_symlinks=False):
                    if entry.name in SKIP_DIRS:
                        continue
                    stack.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False):
                    if entry.stat().st_mtime >= since:
                        found.append(str(Path(entry.path).relative_to(root)))
            except OSError:
                continue
    found.sort()
    return found[:limit]


def _tail(text: str, limit: int = 1500) -> str:
    text = text.strip()
    return text if len(text) <= limit else "…" + text[-limit:]


def _scratch_dir(workspace: Path) -> Path:
    """Prefer the OS temp dir; fall back inside the workspace if that is not writable."""
    try:
        return Path(tempfile.mkdtemp(prefix="dsh-bridge-"))
    except OSError:
        path = workspace / SCRATCH_DIR_NAME
        path.mkdir(parents=True, exist_ok=True)
        return path


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


async def _spawn(cmd: list[str], workspace: Path, env: dict, stdin_file, stdout_file, stderr_file):
    """Start dsh, leaving an enclosing job object when the host put us in one.

    MCP hosts on Windows spawn the server inside a Job Object. A job that filters
    tokens leaves this child unable to write outside its own scope, which shows up
    inside dsh as EPERM while it rewrites its profile. Breakaway restores a normal
    token; if the job forbids it, fall back to a plain spawn.
    """
    kwargs = {
        "cwd": str(workspace),
        "stdin": stdin_file,
        "stdout": stdout_file,
        "stderr": stderr_file,
        "env": env,
    }
    if os.name != "nt":
        return await asyncio.create_subprocess_exec(
            *_wrap(cmd), **kwargs, start_new_session=True
        )
    try:
        return await asyncio.create_subprocess_exec(
            *_wrap(cmd), **kwargs, creationflags=CREATE_BREAKAWAY_FROM_JOB
        )
    except OSError:
        return await asyncio.create_subprocess_exec(*_wrap(cmd), **kwargs)


def _progress_payload(parsed: ParsedRun, started_at: float) -> dict:
    return {
        "elapsed_sec": round(time.time() - started_at, 1),
        "tool_events": parsed.tools[-PROGRESS_TOOL_LINES:],
        "last_text": _tail(parsed.texts[-1], 300) if parsed.texts else "",
    }


async def run_task(
    *,
    settings: Settings,
    task: str,
    workspace: Path,
    model: str,
    timeout_sec: int,
    session_id: str | None = None,
    on_progress: Callable[[dict], None] | None = None,
) -> dict:
    """Execute one task and return a JSON-serialisable result."""
    executable = resolve_dsh(settings)
    session_id = validate_session_id(session_id)
    started_at = time.time()
    scratch = _scratch_dir(workspace)
    patch_path = scratch / "patch.yml"
    task_path = scratch / "task.txt"
    stdout_path = scratch / "stdout.ndjson"
    stderr_path = scratch / "stderr.txt"

    patch_path.write_text(
        build_patch(model, settings.approval_policy, provider=settings.provider),
        encoding="utf-8",
    )
    task_path.write_text(task, encoding="utf-8")

    def artifacts() -> list[str]:
        return _recent_artifacts(workspace, started_at) if settings.track_artifacts else []

    try:
        cmd = [
            executable,
            "--profile",
            settings.profile,
            "--patch",
            str(patch_path),
            "--json",
        ]
        if session_id:
            cmd.extend(["--session-id", session_id])
        cmd.append("-")

        env = os.environ.copy()
        env.setdefault("PYTHONIOENCODING", "utf-8")

        # File-backed stdio rather than pipes: asyncio builds subprocess stdio
        # from named pipes on Windows, and sandboxed environments can refuse
        # those, which surfaces as a confusing EPERM inside the child. Files
        # also keep partial output readable after a timeout kill.
        stdin_file = open(task_path, "rb")
        stdout_file = open(stdout_path, "wb")
        stderr_file = open(stderr_path, "wb")
        tail = _EventTail(stdout_path)
        try:
            proc = await _spawn(cmd, workspace, env, stdin_file, stdout_file, stderr_file)
            _register(proc.pid, str(workspace))
            deadline = time.monotonic() + float(timeout_sec)
            try:
                while proc.returncode is None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise asyncio.TimeoutError
                    try:
                        await asyncio.wait_for(
                            asyncio.shield(proc.wait()),
                            timeout=min(PROGRESS_INTERVAL, remaining),
                        )
                    except asyncio.TimeoutError:
                        pass
                    if on_progress is not None:
                        on_progress(_progress_payload(tail.poll(), started_at))
            except asyncio.TimeoutError:
                await _terminate(proc)
                partial = parse_events(_read_text(stdout_path))
                return {
                    "status": "timeout",
                    "trajectory_id": partial.session_id or session_id or "",
                    "summary": (
                        f"dsh did not finish within {timeout_sec}s; the process tree was killed."
                    ),
                    "artifacts": artifacts(),
                    "usage": partial.usage,
                    "logs_tail": _tail("\n".join(partial.tools + [_read_text(stderr_path)])),
                    "exit_code": proc.returncode,
                    "elapsed_sec": round(time.time() - started_at, 1),
                }
            except asyncio.CancelledError:
                await _terminate(proc)
                raise
            finally:
                _unregister(proc.pid)
        finally:
            for handle in (stdin_file, stdout_file, stderr_file):
                handle.close()

        parsed = parse_events(_read_text(stdout_path))
        stderr_text = _read_text(stderr_path)
        succeeded = proc.returncode == 0 and not parsed.errors

        summary = parsed.summary
        if not summary:
            summary = (
                f"dsh exited with code {proc.returncode}."
                if proc.returncode
                else "dsh returned no assistant message."
            )

        log_lines = [line for line in (parsed.tools + [stderr_text]) if line]
        return {
            "status": "success" if succeeded else "failed",
            "trajectory_id": parsed.session_id or session_id or "",
            "summary": summary,
            "artifacts": artifacts(),
            "usage": parsed.usage,
            "logs_tail": _tail("\n".join(log_lines)),
            "exit_code": proc.returncode,
            "elapsed_sec": round(time.time() - started_at, 1),
        }
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
