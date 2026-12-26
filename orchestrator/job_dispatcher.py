"""Bounded per-job execution with an independent emergency lane and no queue."""

import itertools
import logging
from concurrent.futures import ThreadPoolExecutor
from threading import RLock, BoundedSemaphore

log = logging.getLogger(__name__)


class JobDispatcher:
    def __init__(self, workers=8, emergency_workers=2):
        self._pools = {
            False: ThreadPoolExecutor(max_workers=workers, thread_name_prefix="job"),
            True: ThreadPoolExecutor(
                max_workers=emergency_workers, thread_name_prefix="emergency"
            ),
        }
        self._slots = {
            False: BoundedSemaphore(workers),
            True: BoundedSemaphore(emergency_workers),
        }
        self._lock, self._active, self._coordinators, self.errors = RLock(), {}, {}, {}
        self._ticks, self._started = itertools.count(1), {}
        self._probes = ThreadPoolExecutor(max_workers=16, thread_name_prefix="notice")

    def notices(self, jobs, reader):
        def read(job):
            try:
                return job["job_id"], reader(job)
            except Exception as exc:
                log.warning("Notice probe failed for %s: %s", job["job_id"], exc)
                return job["job_id"], None

        return dict(self._probes.map(read, jobs))

    def register_coordinator(self, job_id, coordinator):
        with self._lock:
            self._coordinators[job_id] = coordinator

    def last_started(self, job_ids):
        """Start order of these jobs; the rest are forgotten so this stays small."""
        with self._lock:
            self._started = {j: n for j, n in self._started.items() if j in job_ids}
            return dict(self._started)

    def submit(self, job_id, function, emergency=False, interruption=None):
        with self._lock:
            if job_id in self._active:
                if emergency and job_id in self._coordinators:
                    coordinator = self._coordinators[job_id]
                    if interruption is None:
                        coordinator.request_preemption()
                    else:
                        coordinator.request_preemption(interruption)
                return False
            if not self._slots[emergency].acquire(blocking=False):
                return False
            self._active[job_id] = None
            self._started[job_id] = next(self._ticks)

            def run():
                try:
                    function()
                    with self._lock:
                        self.errors.pop(job_id, None)
                except Exception as exc:
                    with self._lock:
                        self.errors[job_id] = str(exc)
                    log.exception("Job iteration failed for %s", job_id)
                finally:
                    with self._lock:
                        self._active.pop(job_id, None)
                        self._coordinators.pop(job_id, None)
                    self._slots[emergency].release()

            self._active[job_id] = self._pools[emergency].submit(run)
            return True

    def close(self):
        self._probes.shutdown(wait=True, cancel_futures=True)
        for pool in self._pools.values():
            pool.shutdown(wait=True, cancel_futures=False)


class BackgroundMaintenance:
    """Slow provider cleanup must not block interruption polling."""

    def __init__(self):
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="maintenance")
        self.future = None
        self.error = None

    def submit(self, function):
        if self.future is not None and not self.future.done():
            return False

        def run():
            try:
                function()
                self.error = None
            except Exception as exc:
                self.error = str(exc)
                log.exception("Maintenance sweep failed")

        self.future = self.pool.submit(run)
        return True

    def close(self):
        self.pool.shutdown(wait=True)
