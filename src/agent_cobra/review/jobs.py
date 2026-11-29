"""Bounded in-memory review queue with cooperative cancellation."""

import json
import logging
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from threading import Event, Lock
from time import monotonic
from uuid import uuid4

MAX_ACTIVE = 2
MAX_STORED = 32
JOB_TTL = 15 * 60
JOB_DEADLINE = 10 * 60
LOGGER = logging.getLogger(__name__)


class ReviewFailure(Exception):
    """A review error whose message is safe to return to the caller."""


class JobStopped(Exception):
    """Raised when an agent reaches a cancellation or deadline checkpoint."""


@dataclass
class JobControl:
    deadline: float
    cancelled: Event = field(default_factory=Event)

    def check(self) -> None:
        if self.cancelled.is_set() or monotonic() >= self.deadline:
            raise JobStopped

    def remaining(self) -> float:
        self.check()
        return max(0.001, self.deadline - monotonic())


@dataclass
class ReviewJob:
    control: JobControl
    state: str = "queued"
    future: Future | None = None
    finished_at: float | None = None
    result: dict | None = None
    error: str | None = None


class ReviewJobs:
    def __init__(self) -> None:
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="review")
        self._lock = Lock()
        self._jobs: dict[str, ReviewJob] = {}

    def submit(self, review: Callable[[JobControl], dict]) -> str | None:
        with self._lock:
            now = monotonic()
            self._prune(now)
            active = sum(job.future is not None and not job.future.done() for job in self._jobs.values())
            if active >= MAX_ACTIVE or len(self._jobs) >= MAX_STORED:
                return None
            job_id = uuid4().hex
            job = ReviewJob(JobControl(now + JOB_DEADLINE))
            job.future = self._executor.submit(self._run, job_id, job, review)
            self._jobs[job_id] = job
            self._transition(job_id, job, "queued")
            return job_id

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
            return response

    def cancel(self, job_id: str) -> str | None:
        with self._lock:
            job = self._lookup(job_id)
            if job is None:
                return None
            if job.state in ("queued", "running"):
                self._cancel(job_id, job)
            return job.state

    def close(self) -> None:
        with self._lock:
            for job_id, job in self._jobs.items():
                if job.state in ("queued", "running"):
                    self._cancel(job_id, job)
            self._executor.shutdown(wait=False, cancel_futures=True)

    def _run(self, job_id: str, job: ReviewJob, review: Callable[[JobControl], dict]) -> None:
        with self._lock:
            if job.state != "queued":
                return
            self._transition(job_id, job, "running")

        try:
            job.control.check()
            result = review(job.control)
            error = None
        except JobStopped:
            result, error = None, None
        except ReviewFailure as exc:
            result, error = None, str(exc)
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
                state = "failed"
            self._transition(job_id, job, state)

    def _lookup(self, job_id: str) -> ReviewJob | None:
        now = monotonic()
        self._prune(now)
        job = self._jobs.get(job_id)
        if job is not None and job.state in ("queued", "running") and now >= job.control.deadline:
            if job.future is not None:
                job.future.cancel()
            self._transition(job_id, job, "timed_out")
        return job

    def _cancel(self, job_id: str, job: ReviewJob) -> None:
        job.control.cancelled.set()
        if job.state == "queued":
            if job.future is not None:
                job.future.cancel()
            self._transition(job_id, job, "cancelled")
        else:
            self._transition(job_id, job, "cancelling")

    def _transition(self, job_id: str, job: ReviewJob, state: str) -> None:
        job.state = state
        if state not in ("queued", "running", "cancelling"):
            job.finished_at = monotonic()
        LOGGER.info("%s", json.dumps({"event": "cobra.review_job", "job_id": job_id, "status": state}))

    def _prune(self, now: float) -> None:
        expired = [
            job_id for job_id, job in self._jobs.items()
            if job.finished_at is not None and now - job.finished_at >= JOB_TTL
            and job.future is not None and job.future.done()
        ]
        for job_id in expired:
            del self._jobs[job_id]
