from common_time import utc_now
import logging
import math
from dataclasses import dataclass, replace
from datetime import datetime

logger = logging.getLogger(__name__)

# WorkloadObservation.source for progress that arrived without the worker's
# observed_at; such observations never contribute to a measured rate.
UNTIMESTAMPED_SOURCE = "untimestamped"
# Recent observations behind the measured rate and its lower bound.
RATE_WINDOW_OBSERVATIONS = 10
# The lower bound's fastest pace is taken over this many consecutive
# intervals, so one short interval with a progress jump (quantized progress,
# report jitter) cannot make the job look nearly done.
LOWER_BOUND_SPAN_INTERVALS = 3


def _span_rate(earlier, later):
    elapsed = later.observed_at.timestamp() - earlier.observed_at.timestamp()
    return (later.progress - earlier.progress) / elapsed if elapsed > 0 else None


@dataclass
class WorkloadObservation:
    job_id: str
    execution_epoch: int
    progress: float | None
    checkpoint_size_bytes: int | None
    checkpoint_duration_seconds: float | None
    cpu_utilization: float | None
    memory_utilization: float | None
    observed_at: datetime
    observation_confidence: float
    source: str = "worker"


@dataclass
class WorkloadEstimate:
    job_id: str
    execution_epoch: int
    progress: float | None
    remaining_runtime_seconds: float | None
    expected_completion_at: datetime | None
    prediction_confidence: float
    checkpoint_size_estimate_bytes: int | None
    checkpoint_duration_estimate_seconds: float | None
    estimated_at: datetime
    estimator_version: str
    model_version: str
    observation_snapshot_version: str
    # Remaining-work evidence for the arbitrage gate (ADR-025). Defaults
    # describe "no measured evidence", so hand-built estimates fail closed.
    remaining_runtime_basis: str = "none"  # measured_rate | type_heuristic | none
    remaining_runtime_lower_bound_seconds: float | None = None
    rate_observation_count: int = 0
    rate_window_seconds: float = 0.0
    observed_at: datetime | None = None


@dataclass
class EstimatorConfig:
    estimator_version: str = "v2-rule-based-1"
    model_version: str = "v2-heuristic-1"
    min_confidence_for_estimate: float = 0.3
    default_checkpoint_overhead_factor: float = 1.2


class WorkloadEstimator:
    def __init__(self, config: EstimatorConfig | None = None):
        self.config = config or EstimatorConfig()
        self._observation_history: dict[str, list[WorkloadObservation]] = {}
        self._last_estimates: dict[str, WorkloadEstimate] = {}
        # job_id -> (epoch, progress/s) measured over the epoch before the
        # current one, to compare a restored job's pace with its own (ADR-027).
        self._previous_epoch_rate: dict[str, tuple[int, float]] = {}

    @staticmethod
    def _mean_rate(history):
        if len(history) < 2:
            return None
        elapsed = history[-1].observed_at.timestamp() - history[0].observed_at.timestamp()
        gained = history[-1].progress - history[0].progress
        return gained / elapsed if elapsed > 0 and gained > 0 else None

    def restore_rate_ratio(self, job_id, execution_epoch, min_window_seconds=120.0):
        """Current-epoch rate / previous-epoch rate once the current epoch
        has min_window_seconds of measured progress; otherwise None."""
        previous = self._previous_epoch_rate.get(job_id)
        history = self._observation_history.get(job_id, [])
        if (
            previous is None or previous[0] + 1 != execution_epoch or not history
            or history[-1].execution_epoch != execution_epoch
            or history[-1].observed_at.timestamp() - history[0].observed_at.timestamp()
            < min_window_seconds
        ):
            return None
        rate = self._mean_rate(history)
        return rate / previous[1] if rate else None

    def _aged(self, previous: WorkloadEstimate) -> WorkloadEstimate:
        """``previous`` re-issued now, with remaining time reduced by the wait."""
        now = utc_now()
        elapsed = max((now - previous.estimated_at).total_seconds(), 0.0)
        remaining = previous.remaining_runtime_seconds - elapsed
        lower = previous.remaining_runtime_lower_bound_seconds
        if lower is not None:
            lower -= elapsed
        if remaining <= 0 or (lower is not None and lower <= 0):
            # The job may already have finished; nothing measured remains.
            return self._conservative_estimate(
                previous.job_id, previous.execution_epoch, "unknown"
            )
        return replace(
            previous,
            remaining_runtime_seconds=remaining,
            remaining_runtime_lower_bound_seconds=lower,
            estimated_at=now,
        )

    def estimate(
        self,
        job_id: str,
        execution_epoch: int,
        workload_type: str,
        observation: WorkloadObservation | None = None,
        checkpoint_history: list[dict] | None = None,
    ) -> WorkloadEstimate:
        if observation is None:
            return self._conservative_estimate(job_id, execution_epoch, workload_type)

        if (
            observation.progress is None
            or not math.isfinite(observation.progress)
            or not 0 <= observation.progress <= 1
            or observation.execution_epoch != execution_epoch
            or observation.observation_confidence
            < self.config.min_confidence_for_estimate
        ):
            return self._conservative_estimate(job_id, execution_epoch, workload_type)

        history = self._observation_history.get(job_id, [])
        if (
            history
            and history[-1].execution_epoch == execution_epoch
            and observation.observed_at <= history[-1].observed_at
        ):
            previous = self._last_estimates.get(job_id)
            if (
                previous is not None
                and observation.observed_at == history[-1].observed_at
                and observation.progress == history[-1].progress
            ):
                # Same progress report as last tick (workloads write progress
                # less often than the controller ticks): keep the measured
                # estimate, aged by the time since, instead of "unknown".
                return self._aged(previous)
            return self._conservative_estimate(job_id, execution_epoch, workload_type)
        # An observation without a worker timestamp cannot measure a rate:
        # recording it would pair real progress with the controller's clock.
        timestamped = observation.source != UNTIMESTAMPED_SOURCE
        if timestamped:
            self._record_observation(job_id, observation)

        remaining_runtime = self._predict_remaining_runtime(
            workload_type, observation.progress, observation
        )
        evidence = (
            self._rate_evidence(job_id, observation.progress, remaining_runtime)
            if timestamped
            else None
        )
        if evidence is None:
            evidence = {
                "remaining_runtime_basis": (
                    "type_heuristic" if remaining_runtime is not None else "none"
                ),
                "remaining_runtime_lower_bound_seconds": None,
                "rate_observation_count": 0,
                "rate_window_seconds": 0.0,
            }

        checkpoint_size_est = self._predict_checkpoint_size(
            observation, checkpoint_history
        )
        checkpoint_duration_est = self._predict_checkpoint_duration(
            observation, checkpoint_history
        )

        estimate = WorkloadEstimate(
            job_id=job_id,
            execution_epoch=execution_epoch,
            progress=observation.progress,
            remaining_runtime_seconds=remaining_runtime,
            expected_completion_at=(
                utc_now() + timedelta(seconds=remaining_runtime)
                if remaining_runtime is not None
                else None
            ),
            prediction_confidence=min(observation.observation_confidence, 0.9),
            checkpoint_size_estimate_bytes=checkpoint_size_est,
            checkpoint_duration_estimate_seconds=checkpoint_duration_est,
            estimated_at=utc_now(),
            estimator_version=self.config.estimator_version,
            model_version=self.config.model_version,
            observation_snapshot_version=observation.observed_at.isoformat(),
            observed_at=observation.observed_at if timestamped else None,
            **evidence,
        )
        if remaining_runtime is not None and timestamped:
            self._last_estimates[job_id] = estimate
        else:
            self._last_estimates.pop(job_id, None)
        return estimate

    def _rate_evidence(self, job_id, progress, remaining_runtime):
        """Describe how ``remaining_runtime`` was measured, with a lower bound.

        Returns None unless the point estimate came from measured progress
        (two or more ordered observations in the current epoch). The lower
        bound assumes the fastest pace seen in any recent interval continues,
        which is the shortest plausible remaining run and therefore the
        horizon least favourable to a migration that must pay back its cost.
        """
        history = self._observation_history.get(job_id, [])[-RATE_WINDOW_OBSERVATIONS:]
        if remaining_runtime is None or len(history) < 2:
            return None
        last, previous = history[-1], history[-2]
        if not (
            last.progress > previous.progress
            and last.observed_at.timestamp() > previous.observed_at.timestamp()
        ):
            # _predict_remaining_runtime fell back to the type heuristic.
            return None
        span = min(LOWER_BOUND_SPAN_INTERVALS, len(history) - 1)
        rates = [
            rate for rate in (
                _span_rate(history[i], history[i + span])
                for i in range(len(history) - span)
            ) if rate is not None
        ]
        fastest = max(rates, default=0.0)
        if fastest <= 0:
            return None
        lower = min(remaining_runtime, (1.0 - progress) / fastest)
        return {
            "remaining_runtime_basis": "measured_rate",
            "remaining_runtime_lower_bound_seconds": lower,
            "rate_observation_count": len(history),
            "rate_window_seconds": (
                history[-1].observed_at.timestamp() - history[0].observed_at.timestamp()
            ),
        }

    def _predict_remaining_runtime(
        self, workload_type: str, progress: float, observation: WorkloadObservation
    ) -> float | None:
        if progress <= 0 or progress >= 1.0:
            return None

        history = self._observation_history.get(observation.job_id, [])
        if len(history) < 2:
            return self._heuristic_remaining_runtime(
                workload_type, progress, observation
            )

        last, previous = history[-1], history[-2]
        if (
            last.progress <= previous.progress
            or last.observed_at.timestamp() <= previous.observed_at.timestamp()
        ):
            return self._heuristic_remaining_runtime(
                workload_type, progress, observation
            )

        # Mean pace over the recent window, not just the last interval.
        rate = _span_rate(history[-RATE_WINDOW_OBSERVATIONS:][0], last)
        if not rate or rate <= 0:
            return None

        remaining_progress = 1.0 - progress
        return remaining_progress / rate

    def _heuristic_remaining_runtime(
        self, workload_type: str, progress: float, observation: WorkloadObservation
    ) -> float | None:
        type_defaults = {
            "short": 300,
            "medium": 3600,
            "long": 86400,
            "stateful": 7200,
        }
        base_duration = type_defaults.get(workload_type.lower(), 3600)
        if progress > 0:
            return base_duration * (1.0 - progress) / max(progress, 0.01)
        return base_duration

    def _predict_checkpoint_size(
        self, observation: WorkloadObservation, history: list[dict] | None
    ) -> int | None:
        if observation.checkpoint_size_bytes is not None:
            est = int(
                observation.checkpoint_size_bytes
                * self.config.default_checkpoint_overhead_factor
            )
            if history:
                avg_actual = sum(h.get("size_bytes", 0) for h in history) / len(history)
                est = int((est + avg_actual) / 2)
            return est
        if history:
            avg = sum(h.get("size_bytes", 0) for h in history) / len(history)
            return int(avg * self.config.default_checkpoint_overhead_factor)
        return None

    def _predict_checkpoint_duration(
        self, observation: WorkloadObservation, history: list[dict] | None
    ) -> float | None:
        if observation.checkpoint_duration_seconds is not None:
            est = (
                observation.checkpoint_duration_seconds
                * self.config.default_checkpoint_overhead_factor
            )
            if history:
                avg_actual = sum(h.get("duration_seconds", 0) for h in history) / len(
                    history
                )
                est = (est + avg_actual) / 2
            return est
        if history:
            avg = sum(h.get("duration_seconds", 0) for h in history) / len(history)
            return avg * self.config.default_checkpoint_overhead_factor
        return None

    def _conservative_estimate(
        self, job_id: str, execution_epoch: int, workload_type: str
    ) -> WorkloadEstimate:
        return WorkloadEstimate(
            job_id=job_id,
            execution_epoch=execution_epoch,
            progress=None,
            remaining_runtime_seconds=None,
            expected_completion_at=None,
            prediction_confidence=0.1,
            checkpoint_size_estimate_bytes=None,
            checkpoint_duration_estimate_seconds=None,
            estimated_at=utc_now(),
            estimator_version=self.config.estimator_version,
            model_version=self.config.model_version,
            observation_snapshot_version="none",
        )

    def _record_observation(self, job_id: str, observation: WorkloadObservation):
        history = self._observation_history.setdefault(job_id, [])
        if history and history[-1].execution_epoch != observation.execution_epoch:
            rate = self._mean_rate(history)
            if rate:
                self._previous_epoch_rate[job_id] = (history[-1].execution_epoch, rate)
            history.clear()
        if (
            history
            and observation.observed_at.timestamp()
            <= history[-1].observed_at.timestamp()
        ):
            return
        if history and observation.progress < history[-1].progress:
            history.clear()
        self._observation_history[job_id].append(observation)
        if len(self._observation_history[job_id]) > 50:
            self._observation_history[job_id].pop(0)


from datetime import timedelta
