# orchestrator/deadlines.py — emergency deadline computation (Protocols §24.1).
"""Computed once at interruption ingestion by the observation lane, carried
immutably on the Migration Plan, enforced by the Coordinator against a
monotonic clock. Never recomputed from fresh timestamps mid-migration."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone


def _norm(region: str | None) -> str:
    return (region or "").strip().lower()


def wan_allowance_seconds(
    source_region: str | None,
    target_region: str | None,
    home_region: str | None,
    baseline: dict | None = None,
) -> float:
    """Per-pair WAN allowance with default fallback (§24.1, ADR-011).

    Pairs are unordered (`a/b`); allowances are estimates until roadmap M3
    replaces them with measured P95 command-leg latencies.
    """
    exec_cfg = (baseline or {}).get("execution", {})
    table = exec_cfg.get("wan_allowance_seconds", {}) or {}
    default = float(table.get("default", 15.0))
    pairs = table.get("pairs", {}) or {}
    a, b = sorted([_norm(source_region), _norm(target_region or source_region)])
    key = f"{a}/{b}"
    # Home-region legs are folded into the pair allowance.
    _ = _norm(home_region)
    return float(pairs.get(key, default))


def compute_absolute_deadline(
    effective_at: datetime,
    window_seconds: float,
    source_region: str | None = None,
    target_region: str | None = None,
    home_region: str | None = None,
    baseline: dict | None = None,
) -> datetime:
    """absolute_deadline = effective_at + window − wan − skew (§24.1)."""
    exec_cfg = (baseline or {}).get("execution", {})
    skew = float(exec_cfg.get("ingestion_skew_margin_seconds", 5.0))
    wan = wan_allowance_seconds(source_region, target_region, home_region, baseline)
    if effective_at.tzinfo is None:
        effective_at = effective_at.replace(tzinfo=timezone.utc)
    return effective_at + timedelta(seconds=float(window_seconds) - wan - skew)


# Steps the source instance must survive. Once the checkpoint is durable the
# job is recoverable from storage even if the provider reclaims the source:
# provisioning runs alongside these, and transfer, restore, fencing (which then
# only has to prove the source is dead), validation and activation may finish
# after the deadline. This is the single deadline model shared by feasibility,
# planning and the coordinator's budget gate.
DEADLINE_BOUND_STEPS = ("prechecking", "checkpointing", "persisting")


def deadline_critical_seconds(durations, completed=()) -> float:
    """Seconds of deadline-bound work still to do.

    ``durations`` maps step name to estimated seconds (None = unknown).
    Completed steps are skipped. An unknown pending step makes the result
    infinite, so callers fail closed.
    """
    done = {name.lower() for name in completed}
    total = 0.0
    for name in DEADLINE_BOUND_STEPS:
        if name in done:
            continue
        seconds = durations.get(name)
        if seconds is None:
            return float("inf")
        total += float(seconds)
    return total


def remaining_budget_seconds(
    absolute_deadline: datetime | None, now: datetime | None = None
) -> float | None:
    if absolute_deadline is None:
        return None
    now = now or datetime.now(timezone.utc)
    if absolute_deadline.tzinfo is None:
        absolute_deadline = absolute_deadline.replace(tzinfo=timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return (absolute_deadline - now).total_seconds()
