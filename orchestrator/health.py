"""Readiness reports controller progress and authority, separately from liveness."""

import time
from threading import Lock


class ControllerHealth:
    def __init__(self, lease_check=None, max_tick_age=60, clock=time.monotonic):
        self.lease_check, self.max_tick_age, self.clock = (
            lease_check,
            max_tick_age,
            clock,
        )
        self._lock, self.last_tick, self.error = Lock(), None, "not initialized"
        self.backlog, self.job_errors = {}, {}

    def tick(self, *, error=None, backlog=None, job_errors=None):
        with self._lock:
            if error is None:
                self.last_tick = self.clock()
            self.error = error
            self.backlog = backlog or {}
            self.job_errors = dict(job_errors or {})

    def report(self):
        with self._lock:
            age = None if self.last_tick is None else self.clock() - self.last_tick
            reasons = [self.error] if self.error else []
            if age is None or age > self.max_tick_age:
                reasons.append("controller tick is stale")
            if self.job_errors:
                reasons.append("job processing errors")
            if any(self.backlog.values()):
                reasons.append("recovery or cleanup requires attention")
            try:
                if self.lease_check:
                    self.lease_check()
            except Exception:
                reasons.append("control-plane lease is unavailable")
            return {
                "ready": not reasons,
                "reasons": reasons,
                "last_tick_age_seconds": age,
                "backlog": dict(self.backlog),
                "job_errors": dict(self.job_errors),
            }
