# orchestrator/pool_lifecycle.py — pool lifecycle (Track C3).
"""Candidate-pool lifecycle (Protocols §7.4.2).

Lifecycle: ACTIVE → DEGRADED → RETIRING → RETIRED (DEGRADED may recover to
ACTIVE; RETIRED is terminal). Eligibility: ACTIVE always; DEGRADED only for
non-emergency; RETIRING/RETIRED never.

Per-pool migration limits are enforced by storage/pool_reservations.py.
"""

from __future__ import annotations

from enum import Enum
from typing import Any


class PoolLifecycle(str, Enum):
    ACTIVE = "ACTIVE"
    DEGRADED = "DEGRADED"
    RETIRING = "RETIRING"
    RETIRED = "RETIRED"


LEGAL_TRANSITIONS: dict[str, frozenset] = {
    "ACTIVE": frozenset({"DEGRADED", "RETIRING"}),
    "DEGRADED": frozenset({"ACTIVE", "RETIRING"}),
    "RETIRING": frozenset({"RETIRED"}),
    "RETIRED": frozenset(),
}


class IllegalLifecycleTransition(ValueError):
    pass


def normalize_lifecycle(value: Any) -> str:
    name = getattr(value, "name", value)
    text = str(name if name is not None else "ACTIVE").upper()
    if "." in text:
        text = text.rsplit(".", 1)[1]
    if text not in LEGAL_TRANSITIONS:
        raise ValueError(f"unknown pool lifecycle: {value!r}")
    return text


def transition_lifecycle(current: Any, target: Any) -> str:
    """Legal lifecycle advance; raises IllegalLifecycleTransition otherwise."""
    cur, tgt = normalize_lifecycle(current), normalize_lifecycle(target)
    if tgt != cur and tgt not in LEGAL_TRANSITIONS[cur]:
        raise IllegalLifecycleTransition(
            f"illegal pool lifecycle transition {cur} → {tgt}"
        )
    return tgt


def eligible_for_regime(lifecycle: Any, regime: Any) -> bool:
    """Pool-lifecycle eligibility gate (independent of compat/readiness).

    `regime` is a MigrationRegime or its value string; EMERGENCY excludes
    DEGRADED pools (Protocols §7.4.2).
    """
    life = normalize_lifecycle(lifecycle)
    if life in ("RETIRING", "RETIRED"):
        return False
    regime_name = getattr(regime, "name", regime)
    if life == "DEGRADED" and str(regime_name).upper() == "EMERGENCY":
        return False
    return True
