"""Bounded, in-memory queue for background PR reviews."""

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from threading import Lock
from time import monotonic
from uuid import uuid4

MAX_ACTIVE = 2
MAX_STORED = 32
JOB_TTL = 15 * 60


class ReviewJobs:
    def __init__(self) -> None:
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="review")
        self._lock = Lock()
        self._jobs: dict[str, tuple[float, Future]] = {}

    def _prune(self, now: float) -> None:
        expired = [
            job_id for job_id, (created, future) in self._jobs.items()
            if future.done() and now - created >= JOB_TTL
        ]
        for job_id in expired:
            del self._jobs[job_id]

    def submit(self, review: Callable[[], dict]) -> str | None:
        with self._lock:
            now = monotonic()
            self._prune(now)
            active = sum(not future.done() for _, future in self._jobs.values())
            if active >= MAX_ACTIVE or len(self._jobs) >= MAX_STORED:
                return None
            job_id = uuid4().hex
            self._jobs[job_id] = now, self._executor.submit(review)
            return job_id

    def status(self, job_id: str) -> dict | None:
        with self._lock:
            self._prune(monotonic())
            job = self._jobs.get(job_id)
        if job is None:
            return None
        _, future = job
        if not future.done():
            return {"status": "running" if future.running() else "queued"}
        try:
            return {"status": "succeeded", "result": future.result()}
        except ReviewFailure as error:
            return {"status": "failed", "error": str(error)}
        except Exception:
            return {"status": "failed", "error": "Unexpected review failure"}

    def close(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)


class ReviewFailure(Exception):
    """A review error whose message is safe to return to the caller."""
