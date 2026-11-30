"""Bounded in-memory review queue with cooperative cancellation."""

import json
import logging
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial
from threading import Event, Lock
from time import monotonic
from uuid import uuid4

from ..review_integrity import integrity

MAX_ACTIVE = 2
MAX_STORED = 32
JOB_TTL = 15 * 60
JOB_DEADLINE = 10 * 60
MAX_JOB_EVENTS = 32
LOGGER = logging.getLogger(__name__)


class ReviewFailure(Exception):
    """A review error whose message is safe to return to the caller."""

    def __init__(self, message: str, *reasons: str, state: str = "failed") -> None:
        super().__init__(message)
        self.integrity = integrity(state, *(reasons or ("review_failed",)))


class JobStopped(Exception):
    """Raised when an agent reaches a cancellation or deadline checkpoint."""


class ReviewsPaused(Exception):
    """Raised when the operator has paused review submissions."""


@dataclass
class JobControl:
    deadline: float
    cancelled: Event = field(default_factory=Event)
    on_progress: Callable[[dict], None] | None = None
    job_id: str | None = None  # names the job's audit file; None for inline reviews

    def progress(self, kind: str, **fields: str | int) -> None:
        if self.on_progress is not None:
            self.on_progress({"kind": kind, **fields})

    def check(self) -> None:
        if self.cancelled.is_set() or monotonic() >= self.deadline:
            raise JobStopped

    def remaining(self) -> float:
        self.check()
        return max(0.001, self.deadline - monotonic())


@dataclass
class ReviewJob:
    control: JobControl
    submitted_at: float
    pr_number: int | None
    events: deque = field(default_factory=lambda: deque(maxlen=MAX_JOB_EVENTS))
    state: str = "queued"
    future: Future | None = None
    finished_at: float | None = None
    result: dict | None = None
    error: str | None = None
    integrity: dict | None = None


class ReviewJobs:
    def __init__(self) -> None:
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="review")
        self._lock = Lock()
        self._jobs: dict[str, ReviewJob] = {}
        self._paused = False
        self._inline_cancellations: set[Event] = set()

    def submit(self, review: Callable[[JobControl], dict], *, pr_number: int | None = None) -> str | None:
        with self._lock:
            if self._paused:
                raise ReviewsPaused
            now = monotonic()
            self._prune(now)
            active = sum(job.future is not None and not job.future.done() for job in self._jobs.values())
            if active >= MAX_ACTIVE or len(self._jobs) >= MAX_STORED:
                return None
            job_id = uuid4().hex
            control = JobControl(now + JOB_DEADLINE, job_id=job_id)
            control.on_progress = partial(self._record_progress, job_id)
            job = ReviewJob(control, now, pr_number)
            job.future = self._executor.submit(self._run, job_id, job, review)
            self._jobs[job_id] = job
            self._transition(job_id, job, "queued")
            return job_id

    @contextmanager
    def inline_review(self):
        control = JobControl(monotonic() + JOB_DEADLINE)
        with self._lock:
            if self._paused:
                raise ReviewsPaused
            self._inline_cancellations.add(control.cancelled)
        try:
            yield control
            with self._lock:
                control.check()
        finally:
            with self._lock:
                self._inline_cancellations.discard(control.cancelled)

    def status(self, job_id: str) -> dict | None:
        with self._lock:
            job = self._lookup(job_id)
            if job is None:
                return None
            response = {"status": job.state}
            if job.result is not None:
                response["result"] = job.result
            if job.error is not None:
                response["error"] = job.error
                response["review_integrity"] = job.integrity
            return response

    def monitor_snapshot(self) -> dict:
        """Build a read-only view without returning the prompt or review result."""
        with self._lock:
            now = monotonic()
            self._prune(now)
            jobs = []
            for job_id, job in reversed(self._jobs.items()):
                self._expire(job_id, job, now)
                end = job.finished_at if job.finished_at is not None else now
                jobs.append({
                    "id": job_id,
                    "pr": job.pr_number,
                    "status": job.state,
                    "elapsed": int(end - job.submitted_at),
                    "events": list(job.events),
                })
            return {
                "worker_busy": any(job.future and job.future.running() for job in self._jobs.values()),
                "queued": sum(job.state == "queued" for job in self._jobs.values()),
                "jobs": jobs,
                "paused": self._paused,
            }

    def cancel(self, job_id: str) -> str | None:
        with self._lock:
            job = self._lookup(job_id)
            if job is None:
                return None
            if job.state in ("queued", "running"):
                self._cancel(job_id, job)
            return job.state

    def pause(self) -> None:
        with self._lock:
            self._paused = True
            self._cancel_active()

    def resume(self) -> None:
        with self._lock:
            self._paused = False

    def close(self) -> None:
        with self._lock:
            self._cancel_active()
            self._executor.shutdown(wait=False, cancel_futures=True)

    def _cancel_active(self) -> None:
        for job_id, job in self._jobs.items():
            if job.state in ("queued", "running"):
                self._cancel(job_id, job)
        for cancelled in self._inline_cancellations:
            cancelled.set()

    def _run(self, job_id: str, job: ReviewJob, review: Callable[[JobControl], dict]) -> None:
        with self._lock:
            if job.state != "queued":
                return
            self._transition(job_id, job, "running")

        failure_integrity = None
        try:
            job.control.check()
            result = review(job.control)
            if not isinstance(result, dict) or not result:
                raise ReviewFailure("Unexpected review failure", "invalid_worker_result")
            error = None
        except JobStopped:
            result, error = None, None
        except ReviewFailure as exc:
            result, error = None, str(exc)
            failure_integrity = exc.integrity
        except Exception:
            result, error = None, "Unexpected review failure"

        # Commit a result and accept cancellation under the same lock.
        with self._lock:
            if job.state == "timed_out":
                return
            if job.control.cancelled.is_set():
                state = "cancelled"
            elif monotonic() >= job.control.deadline:
                state = "timed_out"
            elif result is not None:
                job.result = result
                state = "succeeded"
            else:
                job.error = error or "Unexpected review failure"
                job.integrity = failure_integrity or integrity("failed", "unexpected_review_failure")
                state = "failed"
            self._transition(job_id, job, state)

    def _lookup(self, job_id: str) -> ReviewJob | None:
        now = monotonic()
        self._prune(now)
        job = self._jobs.get(job_id)
        if job is not None:
            self._expire(job_id, job, now)
        return job

    def _expire(self, job_id: str, job: ReviewJob, now: float) -> None:
        if job.state in ("queued", "running") and now >= job.control.deadline:
            if job.future is not None:
                job.future.cancel()
            self._transition(job_id, job, "timed_out")

    def _cancel(self, job_id: str, job: ReviewJob) -> None:
        job.control.cancelled.set()
        if job.state == "queued":
            if job.future is not None:
                job.future.cancel()
            self._transition(job_id, job, "cancelled")
        else:
            self._transition(job_id, job, "cancelling")

    def _transition(self, job_id: str, job: ReviewJob, state: str) -> None:
        now = monotonic()
        job.state = state
        job.events.append({"kind": state, "at": round(now - job.submitted_at, 1)})
        if state not in ("queued", "running", "cancelling"):
            job.finished_at = now
        LOGGER.info("%s", json.dumps({"event": "cobra.review_job", "job_id": job_id, "status": state}))

    def _record_progress(self, job_id: str, event: dict) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None and job.state == "running":
                job.events.append({**event, "at": round(monotonic() - job.submitted_at, 1)})

    def _prune(self, now: float) -> None:
        expired = [
            job_id for job_id, job in self._jobs.items()
            if job.finished_at is not None and now - job.finished_at >= JOB_TTL
            and job.future is not None and job.future.done()
        ]
        for job_id in expired:
            del self._jobs[job_id]
