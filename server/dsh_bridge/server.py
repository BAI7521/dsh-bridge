"""MCP stdio server exposing DeepSeek Harness (dsh) as a worker for a Gemini host."""

from __future__ import annotations

from pathlib import Path
from typing import Any

try:  # MCP Python SDK 2.x
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:  # pragma: no cover - MCP Python SDK 1.x, where it was still FastMCP
    from mcp.server.fastmcp import FastMCP as _Server  # type: ignore[assignment]

from .config import ConfigError, Settings, profile_dir, validate_session_id
from .jobs import JobRegistry
from .patch import PatchError, build_patch
from .runner import probe_version, resolve_dsh, run_task, terminate_all_live

SERVER_NAME = "dsh-bridge"

mcp = _Server(SERVER_NAME, version="0.1.3")
_registry: JobRegistry | None = None


def _jobs() -> JobRegistry:
    """The registry is created lazily against the running event loop."""
    global _registry
    if _registry is None:
        _registry = JobRegistry(Settings.from_env().max_concurrency)
    return _registry


def _writable(directory: Path) -> dict[str, Any]:
    """Probe the profile directory the same way dsh does when it rewrites cordis.yml."""
    probe = directory / ".dsh-bridge-write-probe"
    try:
        probe.write_text("probe", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return {"ok": True}
    except OSError as error:
        return {"ok": False, "error": f"{type(error).__name__}: {error}"}


@mcp.tool(name="dsh_health")
async def dsh_health() -> dict[str, Any]:
    """Probe the local dsh worker: launcher, version, profile readiness, whitelist, model tiers.

    ``available`` is true only when dsh answers ``--version`` AND its profile exists
    AND the profile directory is writable - dsh rewrites ``cordis.yml`` on every run,
    so a read-only profile fails every task with EPERM.
    """
    try:
        settings = Settings.from_env()
    except ConfigError as error:
        return {"available": False, "error": str(error)}

    profile_path = profile_dir(settings.profile)
    profile_ready = (profile_path / "package.json").is_file()
    profile_writable = _writable(profile_path) if profile_path.is_dir() else {"ok": False, "error": "profile directory missing"}

    report: dict[str, Any] = {
        "available": False,
        "server": SERVER_NAME,
        "profile": settings.profile,
        "profile_ready": profile_ready,
        "profile_writable": profile_writable,
        "profile_dir": str(profile_path),
        "allowed_roots": [str(root) for root in settings.allowed_roots],
        "model_tiers": {"flash": settings.model_flash, "reasoner": settings.model_reasoner},
        "provider": settings.provider,
        "approval_policy": settings.approval_policy,
        "default_timeout_sec": settings.default_timeout,
        "max_wait_sec": settings.max_wait,
        "track_artifacts": settings.track_artifacts,
    }

    try:
        executable = resolve_dsh(settings)
    except ConfigError as error:
        report["error"] = str(error)
        return report
    report["executable"] = executable

    code, version, probe_error = await probe_version(executable)
    report["version"] = version
    if code != 0:
        report["error"] = probe_error or f"dsh --version exited with code {code}"

    problems: list[str] = []
    if not profile_ready:
        problems.append(
            f"profile {settings.profile!r} is missing; run `dsh {settings.profile} --help` once"
        )
    if not profile_writable.get("ok"):
        problems.append(
            "profile directory is not writable; dsh rewrites cordis.yml on every run and will fail"
        )
    if code != 0:
        problems.append("dsh --version failed")

    report["available"] = not problems
    if problems:
        report["problems"] = problems
    return report


@mcp.tool(name="dsh_run")
async def dsh_run(
    task: str,
    workspace_dir: str | None = None,
    model_tier: str = "flash",
    wait_sec: int = 90,
    timeout_sec: int | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Delegate one task to dsh. Returns the result, or a job_id when it needs longer than wait_sec.

    Args:
        task: The full instruction for the worker; it does not see this conversation.
        workspace_dir: Directory the worker runs in; must sit under DSH_BRIDGE_ALLOWED_ROOTS.
        model_tier: "flash" for routine work, "reasoner" for root-cause and design work.
        wait_sec: Seconds to block before returning a running job (capped by DSH_BRIDGE_MAX_WAIT).
        timeout_sec: Hard limit for the run; defaults to DSH_BRIDGE_DEFAULT_TIMEOUT.
        session_id: A previous trajectory_id to continue in the same dsh session.
    """
    if not task.strip():
        return {"status": "error", "error": "task must not be empty"}

    try:
        settings = Settings.from_env()
        workspace = settings.resolve_workspace(workspace_dir)
        model = settings.model_for(model_tier)
        # Fail fast on bad arguments instead of queueing a job that can only fail:
        # the session id reaches cmd.exe and the patch text reaches the YAML loader.
        session_id = validate_session_id(session_id)
        build_patch(model, settings.approval_policy, provider=settings.provider)
    except (ConfigError, PatchError) as error:
        return {"status": "error", "error": str(error)}

    limit = settings.max_wait
    wait = max(0, min(int(wait_sec), limit))
    total = max(10, int(timeout_sec or settings.default_timeout))

    registry = _jobs()
    job = registry.submit(
        workspace=str(workspace),
        task_preview=task,
        factory=lambda on_progress: run_task(
            settings=settings,
            task=task,
            workspace=workspace,
            model=model,
            timeout_sec=total,
            session_id=session_id or None,
            on_progress=on_progress,
        ),
    )
    payload = await registry.wait(job.id, wait)
    if payload.get("status") in {"queued", "running"}:
        payload["hint"] = "still running; poll with dsh_job(job_id=..., wait_sec=...)"
    return payload


@mcp.tool(name="dsh_job")
async def dsh_job(
    job_id: str | None = None,
    wait_sec: int = 30,
    cancel: bool = False,
) -> dict[str, Any]:
    """Poll a background dsh job (or list jobs when job_id is omitted); cancel=true kills it.

    A running job reports ``progress`` with the latest tool events, so a poller can
    tell work from a stall.

    Args:
        job_id: Job returned by dsh_run.
        wait_sec: Long-poll window in seconds, capped by DSH_BRIDGE_MAX_WAIT.
        cancel: Kill the job and its process tree instead of waiting.
    """
    registry = _jobs()
    if job_id is None:
        return {"status": "ok", "jobs": registry.all()}

    if cancel:
        return await registry.cancel(job_id)

    try:
        settings = Settings.from_env()
    except ConfigError as error:
        return {"status": "error", "error": str(error)}
    wait = max(0, min(int(wait_sec), settings.max_wait))
    return await registry.wait(job_id, wait)


def main() -> None:
    """Entry point for `python -m dsh_bridge.server`."""
    try:
        mcp.run()
    finally:
        # The host may just close the pipe: never leave a dsh tree behind.
        terminate_all_live()


if __name__ == "__main__":
    main()
