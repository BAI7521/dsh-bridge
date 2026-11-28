"""Background job registry so long dsh runs survive a host RPC timeout."""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

MAX_FINISHED = 50
KEEP_SECONDS = 3600.0
ProgressCallback = Callable[[dict], None]
WorkFactory = Callable[[ProgressCallback], Awaitable[dict]]


@dataclass
class Job:
    id: str
    workspace: str
    task_preview: str
    created_at: float
    status: str = "queued"
    result: dict[str, Any] | None = None
    error: str = ""
    progress: dict[str, Any] = field(default_factory=dict)
    task: asyncio.Task | None = field(default=None, repr=False)
    started_at: float | None = None
    finished_at: float | None = None

    @property
    def done(self) -> bool:
        return self.task is not None and self.task.done()

    @property
    def running(self) -> bool:
        return self.status in {"queued", "running"}

    def snapshot(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "job_id": self.id,
            "status": self.status,
            "workspace": self.workspace,
            "task_preview": self.task_preview,
            "elapsed_sec": round((self.finished_at or time.monotonic()) - self.created_at, 1),
        }
        if self.result is not None:
            payload.update(self.result)
            payload["job_id"] = self.id
            payload["status"] = self.result.get("status", self.status)
        if self.running and self.progress:
            payload["progress"] = dict(self.progress)
        if self.error:
            payload["error"] = self.error
        return payload


class JobRegistry:
    """Runs submitted work under a concurrency cap and answers status polls."""

    def __init__(self, max_concurrency: int = 2) -> None:
        self._jobs: dict[str, Job] = {}
        self._semaphore = asyncio.Semaphore(max(1, max_concurrency))

    def submit(self, *, workspace: str, task_preview: str, factory: WorkFactory) -> Job:
        self._prune()
        job = Job(
            id=f"job-{uuid.uuid4().hex[:10]}",
            workspace=workspace,
            task_preview=task_preview[:160],
            created_at=time.monotonic(),
        )
        self._jobs[job.id] = job
        job.task = asyncio.create_task(self._drive(job, factory))
        return job

    async def _drive(self, job: Job, factory: WorkFactory) -> None:
        def on_progress(payload: dict) -> None:
            if job.running:
                job.progress.update(payload)

        try:
            async with self._semaphore:
                job.status = "running"
                job.started_at = time.monotonic()
                job.result = await factory(on_progress)
                job.status = str(job.result.get("status", "success"))
        except asyncio.CancelledError:
            job.status = "cancelled"
            raise
        except Exception as exc:  # noqa: BLE001 - surfaced to the host as data
            job.status = "failed"
            job.error = f"{type(exc).__name__}: {exc}"
        finally:
            job.finished_at = time.monotonic()
            job.progress.clear()

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def all(self) -> list[dict[str, Any]]:
        self._prune()
        return [job.snapshot() for job in sorted(self._jobs.values(), key=lambda j: j.created_at)]

    async def wait(self, job_id: str, wait_sec: int) -> dict[str, Any]:
        job = self._jobs.get(job_id)
        if job is None:
            return {"status": "error", "error": f"unknown job_id {job_id!r}"}
        if job.task is not None and not job.task.done() and wait_sec > 0:
            try:
                # shield: a cancelled poll must not cancel the work it is watching.
                await asyncio.wait_for(asyncio.shield(job.task), timeout=float(wait_sec))
            except asyncio.TimeoutError:
                pass
        return job.snapshot()

    async def cancel(self, job_id: str) -> dict[str, Any]:
        job = self._jobs.get(job_id)
        if job is None:
            return {"status": "error", "error": f"unknown job_id {job_id!r}"}
        if job.task is not None and not job.task.done():
            job.task.cancel()
            try:
                await job.task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001 - cancellation must survive a failing run
                pass
            snapshot = job.snapshot()
            snapshot["cancelled"] = True
            return snapshot
        snapshot = job.snapshot()
        snapshot["cancelled"] = False
        snapshot["note"] = "job already finished; nothing to cancel"
        return snapshot

    async def cancel_all(self) -> int:
        """Cancel every job still running; used on host shutdown."""
        pending = [job for job in self._jobs.values() if not job.done]
        for job in pending:
            if job.task is not None:
                job.task.cancel()
        for job in pending:
            if job.task is not None:
                try:
                    await job.task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
        return len(pending)

    def _prune(self) -> None:
        finished = [
            (job_id, job)
            for job_id, job in self._jobs.items()
            if job.done and job.finished_at is not None
        ]
        now = time.monotonic()
        stale = [job_id for job_id, job in finished if now - job.finished_at > KEEP_SECONDS]
        for job_id in stale:
            self._jobs.pop(job_id, None)
        finished = [(job_id, job) for job_id, job in finished if job_id in self._jobs]
        if len(finished) > MAX_FINISHED:
            finished.sort(key=lambda item: item[1].finished_at or 0.0)
            for job_id, _ in finished[: len(finished) - MAX_FINISHED]:
                self._jobs.pop(job_id, None)
