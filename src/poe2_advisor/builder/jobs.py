"""In-memory async job manager for Phase B passive tree optimization (single concurrent job)."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Coroutine
from dataclasses import dataclass, field
from typing import Any, Literal

from ..build import Stats
from ..codec import InputError
from .optimizer import (
    EVALUATION_MODE,
    OptimizationOutcome,
    OptimizeMethod,
    SearchState,
    TreeObjective,
)

JobState = Literal["running", "paused", "done", "cancelled", "failed"]
MAX_RETAINED_JOBS = 32


@dataclass
class OptimizationJob:
    job_id: str
    slot: str
    method: OptimizeMethod
    objective: TreeObjective
    beam_width: int
    max_evaluations: int
    max_seconds: float
    max_hops: int
    gear_template: str | None
    evaluation_mode: Literal["full_reload"] = EVALUATION_MODE
    started_at: float = field(default_factory=time.monotonic)
    finished_at: float | None = None
    state: JobState = "running"
    evaluated_count: int = 0
    cache_hits: int = 0
    best_stats: Stats | None = None
    best_hard_satisfied: bool = False
    cancel_requested: bool = False
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    outcome: OptimizationOutcome | None = None
    error: InputError | None = None
    warnings: list[str] = field(default_factory=list)
    task: asyncio.Task[None] | None = None
    done_event: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def is_active(self) -> bool:
        return self.state in ("running", "paused")

    def elapsed_seconds(self) -> float:
        end = self.finished_at if self.finished_at is not None else time.monotonic()
        return max(0.0, end - self.started_at)

    def mark_paused(self) -> None:
        if self.state == "running":
            self.state = "paused"

    def mark_resumed(self) -> None:
        if self.state == "paused":
            self.state = "running"

    def record_progress(self, best_state: SearchState, real_evals: int, cache_hits: int) -> None:
        self.evaluated_count = real_evals
        self.cache_hits = cache_hits
        self.best_stats = best_state.evaluated.stats
        self.best_hard_satisfied = best_state.assessment.hard_satisfied


class JobManager:
    """Manages at most one concurrently running optimization job without persistence."""

    def __init__(self) -> None:
        self._jobs: dict[str, OptimizationJob] = {}
        self._order: list[str] = []

    def active_job(self) -> OptimizationJob | None:
        for job in self._jobs.values():
            if job.is_active:
                return job
        return None

    def ensure_no_active_job(self) -> None:
        active = self.active_job()
        if active is not None:
            raise InputError(
                "job_already_running",
                f"Optimization job {active.job_id!r} is already running (state={active.state}).",
                "Wait for it to finish or call poe2_pob_optimize_cancel.",
                context=active.job_id,
            )

    def new_job_id(self) -> str:
        return f"opt-{uuid.uuid4().hex[:10]}"

    def start(
        self,
        job: OptimizationJob,
        runner: Coroutine[Any, Any, OptimizationOutcome],
    ) -> OptimizationJob:
        self.ensure_no_active_job()
        self._jobs[job.job_id] = job
        self._order.append(job.job_id)
        self._evict_old()

        async def _run() -> None:
            try:
                outcome = await runner
                job.outcome = outcome
                job.evaluated_count = outcome.evaluated_count
                job.cache_hits = outcome.cache_hits
                job.best_stats = outcome.best_state.evaluated.stats
                job.best_hard_satisfied = outcome.hard_satisfied
                job.warnings = list(dict.fromkeys(job.warnings + outcome.warnings))
                job.state = "cancelled" if outcome.cancelled else "done"
            except asyncio.CancelledError:
                job.state = "cancelled"
            except InputError as exc:
                job.error = exc
                job.state = "failed"
            except Exception as exc:  # noqa: BLE001
                job.error = InputError(
                    "pob_calc_failed",
                    f"Optimization job failed: {exc}",
                    "Check build validity and retry.",
                )
                job.state = "failed"
            finally:
                job.finished_at = time.monotonic()
                job.done_event.set()

        job.task = asyncio.create_task(_run(), name=f"poe2-opt-{job.job_id}")
        return job

    def get(self, job_id: str) -> OptimizationJob:
        job = self._jobs.get(job_id)
        if job is None:
            raise InputError(
                "job_not_found",
                f"Optimization job {job_id!r} was not found.",
                "Start a job with poe2_pob_optimize_start and use the returned job_id.",
            )
        return job

    async def cancel(self, job_id: str, wait_timeout: float = 5.0) -> OptimizationJob:
        job = self.get(job_id)
        if not job.is_active:
            return job
        job.cancel_requested = True
        job.cancel_event.set()
        try:
            await asyncio.wait_for(job.done_event.wait(), timeout=wait_timeout)
        except TimeoutError:
            # In-flight PoB2 evaluation will exit cleanly at its next boundary.
            pass
        return job

    async def shutdown(self, wait_timeout: float = 2.0) -> None:
        active = [j for j in self._jobs.values() if j.is_active]
        for job in active:
            job.cancel_requested = True
            job.cancel_event.set()
        for job in active:
            try:
                await asyncio.wait_for(job.done_event.wait(), timeout=wait_timeout)
            except TimeoutError:
                if job.task is not None and not job.task.done():
                    job.task.cancel()
                    try:
                        await job.task
                    except (asyncio.CancelledError, Exception):
                        pass
        self._jobs.clear()
        self._order.clear()

    def _evict_old(self) -> None:
        while len(self._order) > MAX_RETAINED_JOBS:
            candidate_id = self._order[0]
            cand = self._jobs.get(candidate_id)
            if cand is not None and cand.is_active:
                break
            self._order.pop(0)
            self._jobs.pop(candidate_id, None)
