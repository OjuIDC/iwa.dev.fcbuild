"""FC27 production alert policy, rolling-window provider forecasting, and read-only shadow evaluation.

Defines the explicit production policy-as-code for real operational alerts:
1. HEARTBEAT_MISSING (CRITICAL)
2. HEARTBEAT_STALE (CRITICAL)
3. POLL_OVERDUE (CRITICAL)
4. PROVIDER_BUDGET_HIGH (WARNING)
5. PROVIDER_BUDGET_EXHAUSTED (CRITICAL)
6. DELIVERY_FAILURES (WARNING / escalated CRITICAL)
7. DELIVERY_DEAD_LETTER (CRITICAL)

Strict boundaries:
- Synthetic OPERATIONS_CANARY is strictly excluded from automatic evaluation.
- Read-only shadow evaluation mode makes zero database writes, zero Discord transport calls,
  zero provider requests, and acquires no polling leases.
- Full redaction of all raw database IDs, Discord snowflakes, tokens, DSNs, and credentials.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Any

from src import settings
from src.fc27_operations_alerts import CANARY_ALERT_TYPE
from src.fc27_operations_status import (
    FC27OperationsStatusSnapshot,
    parse_operations_status_snapshot,
)

AUTHORITATIVE_ATTEMPT_TIMING_UNAVAILABLE = "AUTHORITATIVE_ATTEMPT_TIMING_UNAVAILABLE"
PROVIDER_EVIDENCE_WINDOW_MIN_HOURS = 1
PROVIDER_EVIDENCE_WINDOW_MAX_HOURS = 168
# Provider forecasts use a 24h trailing rolling window per evaluated step.
PROVIDER_ROLLING_WINDOW_HOURS = 24
# Poll-schedule history is a DISTINCT requirement (documented minimum lookback).
# It must never be derived from the 24h provider rolling window.
POLL_SCHEDULE_LOOKBACK_HOURS = 48
# Replay warm-up reason: the full trailing provider window is not yet covered.
INCOMPLETE_TRAILING_PROVIDER_WINDOW = "INCOMPLETE_TRAILING_PROVIDER_WINDOW"


def fetch_provider_attempt_timing_evidence(
    conn: Any,
    window_hours: int = 24,
) -> list[datetime] | None:
    """Fetch authoritative provider-attempt timing evidence for forecasting.

    Reads exclusively through the bounded SECURITY DEFINER function
    ``public.fc27_get_provider_attempt_timing_evidence`` so the least-privilege shadow
    reader never requires direct table SELECT on ``fc27_provider_request_attempts``.

    Returns:
        * ``list[datetime]``: authoritative attempt timestamps (possibly empty for a genuine
          zero-attempt window) when authoritative evidence is available.
        * ``None``: authoritative evidence is unavailable (function absent, permission
          denied, or query error). Callers MUST treat ``None`` as UNKNOWN and MUST NOT
          synthesize attempt timestamps.
    """
    bounded = max(
        PROVIDER_EVIDENCE_WINDOW_MIN_HOURS,
        min(PROVIDER_EVIDENCE_WINDOW_MAX_HOURS, int(window_hours)),
    )
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT attempted_at FROM public.fc27_get_provider_attempt_timing_evidence(%s) "
                "ORDER BY attempted_at ASC;",
                (bounded,),
            )
            rows = cur.fetchall()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return None
    return [row[0] for row in rows]


class AlertDecisionType(str, Enum):
    """Evaluation decision for an alert condition."""

    OPEN = "OPEN"
    KEEP_OPEN = "KEEP_OPEN"
    RESOLVE = "RESOLVE"
    REMAIN_RESOLVED = "REMAIN_RESOLVED"
    UNKNOWN = "UNKNOWN"
    SUPPRESSED = "SUPPRESSED"


class ReplayCapability(str, Enum):
    """Level of historical replay supported from durable source data."""

    FULLY_REPLAYABLE = "FULLY_REPLAYABLE"
    PARTIALLY_REPLAYABLE = "PARTIALLY_REPLAYABLE"
    CURRENT_SNAPSHOT_ONLY = "CURRENT_SNAPSHOT_ONLY"
    NOT_REPLAYABLE = "NOT_REPLAYABLE"


REAL_ALERT_TYPES: tuple[str, ...] = (
    "HEARTBEAT_MISSING",
    "HEARTBEAT_STALE",
    "POLL_OVERDUE",
    "PROVIDER_BUDGET_HIGH",
    "PROVIDER_BUDGET_EXHAUSTED",
    "DELIVERY_FAILURES",
    "DELIVERY_DEAD_LETTER",
)


@dataclass(frozen=True)
class ProviderBudgetForecast:
    """Rolling-window provider attempt capacity forecast."""

    attempts_used: int
    attempts_remaining: int
    next_scheduled_cycle_time: datetime | None
    attempts_required_by_next_cycle: int
    earliest_slot_release: datetime | None
    one_slot_available_at: datetime | None
    three_slots_available_at: datetime | None
    projected_slots_at_next_cycle: int
    is_next_cycle_feasible: bool
    should_open_high: bool
    should_open_exhausted: bool
    reason_category: str


def format_provider_capacity_comparison(
    projected_slots: int,
    required_slots: int,
    *,
    is_sufficient: bool | None = None,
) -> str:
    """Format mathematical comparison between projected slots and required slots.

    Guarantees strict mathematical truth: never emits '>=' when projected < required,
    and never emits '<' when projected >= required.
    """
    comp_op = ">=" if projected_slots >= required_slots else "<"
    if is_sufficient is None:
        is_sufficient = projected_slots >= required_slots
    status = "sufficient" if is_sufficient else "insufficient"
    return f"capacity {status} ({projected_slots} projected, {projected_slots} {comp_op} {required_slots})"


@dataclass(frozen=True)
class FC27AlertDecision:
    """Read-only evaluation decision for one operational alert rule."""

    alert_type: str
    component: str
    severity: str
    decision: AlertDecisionType
    reason_category: str
    summary: str
    observed_value: Any
    trigger_threshold: Any
    recovery_threshold: Any
    snapshot_timestamp: datetime
    projected_next_cycle_state: Mapping[str, Any] | None = None
    suppression_reason: str | None = None

    def to_sanitized_dict(self) -> dict[str, Any]:
        """Convert to sanitized dictionary containing only symbolic, non-sensitive data."""
        data: dict[str, Any] = {
            "alert_type": self.alert_type,
            "component": self.component,
            "severity": self.severity,
            "decision": self.decision.value,
            "reason_category": self.reason_category,
            "summary": self.summary,
            "observed_value": str(self.observed_value),
            "trigger_threshold": str(self.trigger_threshold),
            "recovery_threshold": str(self.recovery_threshold),
            "snapshot_timestamp": self.snapshot_timestamp.isoformat(),
        }
        if self.projected_next_cycle_state:
            data["projected_next_cycle_state"] = dict(self.projected_next_cycle_state)
        if self.suppression_reason:
            data["suppression_reason"] = self.suppression_reason
        return data


@dataclass(frozen=True)
class FC27AlertEvaluationResult:
    """Aggregate result of evaluating an operations status snapshot against policy."""

    snapshot_timestamp: datetime
    decisions: tuple[FC27AlertDecision, ...]
    active_alerts_count: int
    hypothetical_messages_projected: int

    @property
    def opens_count(self) -> int:
        return sum(1 for d in self.decisions if d.decision == AlertDecisionType.OPEN)

    @property
    def resolves_count(self) -> int:
        return sum(1 for d in self.decisions if d.decision == AlertDecisionType.RESOLVE)

    @property
    def suppressed_count(self) -> int:
        return sum(1 for d in self.decisions if d.decision == AlertDecisionType.SUPPRESSED)

    @property
    def unknown_count(self) -> int:
        return sum(1 for d in self.decisions if d.decision == AlertDecisionType.UNKNOWN)


@dataclass(frozen=True)
class FC27OperationsAlertPolicyConfig:
    """Configuration parameters and threshold bounds for production alert policy."""

    enabled: bool = False
    shadow_enabled: bool = False
    shadow_interval_seconds: int = 60
    suppression_seconds: int = 1800
    deployment_grace_seconds: int = 300
    startup_grace_seconds: int = 180
    provider_budget_warning_used: int = 15
    provider_budget_critical_used: int = 18
    provider_budget_rolling_limit: int = 18
    provider_budget_cycle_required: int = 3
    heartbeat_trigger_seconds: int = 300
    heartbeat_recovery_seconds: int = 120
    poll_overdue_seconds: int = 32400
    delivery_warning_seconds: int = 600
    delivery_critical_seconds: int = 1800

    @classmethod
    def from_env(cls, *, strict: bool = False) -> FC27OperationsAlertPolicyConfig:
        """Construct configuration from environment variables with bounds checking."""
        return cls(
            enabled=settings.is_fc27_operations_alert_policy_enabled(strict=strict),
            shadow_enabled=settings.is_fc27_operations_alert_shadow_enabled(strict=strict),
            shadow_interval_seconds=settings.get_fc27_operations_alert_shadow_interval_seconds(strict=strict),
            suppression_seconds=settings.get_fc27_operations_alert_suppression_seconds(strict=strict),
            deployment_grace_seconds=settings.get_fc27_operations_alert_deployment_grace_seconds(strict=strict),
            startup_grace_seconds=180,
            provider_budget_warning_used=settings.get_fc27_operations_provider_budget_warning_used(strict=strict),
            provider_budget_critical_used=settings.get_fc27_operations_provider_budget_critical_used(strict=strict),
            provider_budget_rolling_limit=18,
            provider_budget_cycle_required=3,
            heartbeat_trigger_seconds=settings.get_fc27_operations_heartbeat_trigger_seconds(strict=strict),
            heartbeat_recovery_seconds=settings.get_fc27_operations_heartbeat_recovery_seconds(strict=strict),
            poll_overdue_seconds=settings.get_fc27_operations_poll_overdue_seconds(strict=strict),
            delivery_warning_seconds=settings.get_fc27_operations_delivery_warning_seconds(strict=strict),
            delivery_critical_seconds=settings.get_fc27_operations_delivery_critical_seconds(strict=strict),
        )


class FC27OperationsAlertPolicy:
    """Production operational alert policy engine."""

    def __init__(self, config: FC27OperationsAlertPolicyConfig | None = None) -> None:
        self.config = config or FC27OperationsAlertPolicyConfig()

    @staticmethod
    def rule_replay_capabilities() -> dict[str, ReplayCapability]:
        """Return the historical replay capability mapping for all target alert types."""
        return {
            "HEARTBEAT_MISSING": ReplayCapability.PARTIALLY_REPLAYABLE,
            "HEARTBEAT_STALE": ReplayCapability.CURRENT_SNAPSHOT_ONLY,
            "POLL_OVERDUE": ReplayCapability.FULLY_REPLAYABLE,
            "PROVIDER_BUDGET_HIGH": ReplayCapability.FULLY_REPLAYABLE,
            "PROVIDER_BUDGET_EXHAUSTED": ReplayCapability.FULLY_REPLAYABLE,
            "DELIVERY_FAILURES": ReplayCapability.FULLY_REPLAYABLE,
            "DELIVERY_DEAD_LETTER": ReplayCapability.FULLY_REPLAYABLE,
        }

    def forecast_provider_budget(
        self,
        now: datetime,
        attempt_timestamps: Sequence[datetime],
        next_cycle_time: datetime | None,
        *,
        rolling_window_hours: int = 24,
    ) -> ProviderBudgetForecast:
        """Forecast provider attempt capacity at next scheduled poll cycle.

        Uses PostgreSQL authoritative timestamps for each attempt in the rolling window.
        A slot is released exactly `attempt_time + rolling_window_hours`.
        """
        window_start = now - timedelta(hours=rolling_window_hours)
        valid_attempts = sorted(
            [ts for ts in attempt_timestamps if ts > window_start and ts <= now]
        )
        used = len(valid_attempts)
        limit = self.config.provider_budget_rolling_limit
        remaining = max(0, limit - used)
        req_cycle = self.config.provider_budget_cycle_required

        # Slot release schedules
        slot_release_times = [ts + timedelta(hours=rolling_window_hours) for ts in valid_attempts]
        earliest_release = slot_release_times[0] if slot_release_times else None

        # Slots available at next scheduled cycle
        if next_cycle_time is None:
            # If no next cycle time is scheduled or known, evaluate against current time
            projected_slots = remaining
            is_feasible = remaining >= req_cycle
            one_slot_at = None if remaining >= 1 else (earliest_release)
            three_slots_at = None if remaining >= 3 else (
                slot_release_times[2 - remaining] if len(slot_release_times) > (2 - remaining) else None
            )
            should_high = used >= self.config.provider_budget_warning_used and not is_feasible
            should_exhausted = used >= self.config.provider_budget_critical_used and not is_feasible
            return ProviderBudgetForecast(
                attempts_used=used,
                attempts_remaining=remaining,
                next_scheduled_cycle_time=None,
                attempts_required_by_next_cycle=req_cycle,
                earliest_slot_release=earliest_release,
                one_slot_available_at=one_slot_at,
                three_slots_available_at=three_slots_at,
                projected_slots_at_next_cycle=projected_slots,
                is_next_cycle_feasible=is_feasible,
                should_open_high=should_high,
                should_open_exhausted=should_exhausted,
                reason_category="NO_SCHEDULE_EVIDENCE" if used > 0 else "BUDGET_NORMAL",
            )

        # Slots released before next cycle time
        released_before_next = sum(1 for rel in slot_release_times if rel <= next_cycle_time)
        projected_slots = min(limit, remaining + released_before_next)
        is_feasible = projected_slots >= req_cycle

        # Exact timestamp when 1 slot and 3 slots become available
        needed_for_one = max(0, 1 - remaining)
        needed_for_three = max(0, 3 - remaining)
        one_slot_at = now if needed_for_one == 0 else (
            slot_release_times[needed_for_one - 1] if len(slot_release_times) >= needed_for_one else None
        )
        three_slots_at = now if needed_for_three == 0 else (
            slot_release_times[needed_for_three - 1] if len(slot_release_times) >= needed_for_three else None
        )

        should_high = False
        should_exhausted = False
        reason = "BUDGET_NORMAL"

        if used >= self.config.provider_budget_critical_used:
            # 18 of 18 used
            # Triggers CRITICAL only if next cycle occurs before >= 1 slot restored
            # OR currently due cycle cannot obtain required capacity
            if next_cycle_time <= now:
                if remaining < req_cycle:
                    should_exhausted = True
                    reason = "CURRENT_CYCLE_CAPACITY_BLOCKED"
            elif one_slot_at is None or next_cycle_time < one_slot_at:
                should_exhausted = True
                reason = "NEXT_CYCLE_BLOCKED_BEFORE_FIRST_SLOT"
            elif not is_feasible:
                should_exhausted = True
                reason = "NEXT_CYCLE_CAPACITY_INSUFFICIENT"
            else:
                reason = "CAPACITY_RESTORES_BEFORE_CYCLE"
        elif used >= self.config.provider_budget_warning_used:
            # >= 15 of 18 used
            # Triggers WARNING only if projected attempts available < required for full cycle (3)
            if not is_feasible:
                should_high = True
                reason = "PROJECTED_CAPACITY_BELOW_CYCLE_REQUIREMENT"
            else:
                reason = "CAPACITY_RESTORES_BEFORE_CYCLE"

        return ProviderBudgetForecast(
            attempts_used=used,
            attempts_remaining=remaining,
            next_scheduled_cycle_time=next_cycle_time,
            attempts_required_by_next_cycle=req_cycle,
            earliest_slot_release=earliest_release,
            one_slot_available_at=one_slot_at,
            three_slots_available_at=three_slots_at,
            projected_slots_at_next_cycle=projected_slots,
            is_next_cycle_feasible=is_feasible,
            should_open_high=should_high,
            should_open_exhausted=should_exhausted,
            reason_category=reason,
        )

    def evaluate(
        self,
        snapshot: FC27OperationsStatusSnapshot,
        active_alerts: Sequence[Any] | None = None,
        provider_attempts: Sequence[datetime] | None = None,
        deployment_started_at: datetime | None = None,
        now: datetime | None = None,
    ) -> list[FC27AlertDecision]:
        """Evaluate a snapshot and produce read-only decisions for all 7 real alert rules."""
        db_clock = now or snapshot.database_clock or datetime.now(UTC)
        active_map: dict[tuple[str, str], str] = {}
        if active_alerts:
            for a in active_alerts:
                a_type = getattr(a, "alert_type", None) or (a.get("alert_type") if isinstance(a, dict) else None)
                comp = getattr(a, "component", None) or (a.get("component") if isinstance(a, dict) else None)
                sev = getattr(a, "severity", None) or (a.get("severity") if isinstance(a, dict) else None)
                if a_type and comp and a_type != CANARY_ALERT_TYPE:
                    active_map[(str(a_type), str(comp))] = str(sev or "WARNING")

        decisions: list[FC27AlertDecision] = []

        # ----------------------------------------------------------------------
        # 1. HEARTBEAT_MISSING & 2. HEARTBEAT_STALE
        # ----------------------------------------------------------------------
        for service_key, comp_name, is_known, age_sec, runtime_status, started_age_sec in (
            (
                "fc27-community-worker",
                "community_worker",
                snapshot.runtime.worker_heartbeat_known,
                snapshot.runtime.worker_heartbeat_age_seconds,
                snapshot.runtime.worker_runtime_status,
                snapshot.runtime.worker_started_age_seconds,
            ),
            (
                "fc27-discord-bot",
                "discord_bot",
                snapshot.runtime.bot_heartbeat_known,
                snapshot.runtime.bot_heartbeat_age_seconds,
                snapshot.runtime.bot_runtime_status,
                snapshot.runtime.bot_started_age_seconds,
            ),
        ):
            # Deployment / restart grace check
            effective_started_age = started_age_sec
            if effective_started_age is None and deployment_started_at:
                effective_started_age = max(0.0, (db_clock - deployment_started_at).total_seconds())

            in_startup_grace = (
                effective_started_age is not None
                and effective_started_age <= self.config.startup_grace_seconds
            )
            in_deployment_grace = (
                effective_started_age is not None
                and effective_started_age <= self.config.deployment_grace_seconds
            )

            # Rule 1: HEARTBEAT_MISSING
            is_missing = not is_known or age_sec is None
            is_active_missing = ("HEARTBEAT_MISSING", comp_name) in active_map

            if is_missing:
                if in_startup_grace:
                    decisions.append(
                        FC27AlertDecision(
                            alert_type="HEARTBEAT_MISSING",
                            component=comp_name,
                            severity="CRITICAL",
                            decision=AlertDecisionType.SUPPRESSED,
                            reason_category="STARTUP_GRACE_ACTIVE",
                            summary=f"Heartbeat row missing during initial startup grace ({int(effective_started_age or 0)}s <= {self.config.startup_grace_seconds}s)",
                            observed_value=effective_started_age,
                            trigger_threshold=f"> {self.config.startup_grace_seconds}s without row",
                            recovery_threshold="durable row present and fresh",
                            snapshot_timestamp=db_clock,
                            suppression_reason="STARTUP_GRACE_ACTIVE",
                        )
                    )
                else:
                    decisions.append(
                        FC27AlertDecision(
                            alert_type="HEARTBEAT_MISSING",
                            component=comp_name,
                            severity="CRITICAL",
                            decision=AlertDecisionType.KEEP_OPEN if is_active_missing else AlertDecisionType.OPEN,
                            reason_category="NO_DURABLE_HEARTBEAT_ROW",
                            summary=f"Required service {service_key} has no durable heartbeat row after startup grace",
                            observed_value="NO_ROW",
                            trigger_threshold=f"no row after {self.config.startup_grace_seconds}s",
                            recovery_threshold="durable row present and fresh",
                            snapshot_timestamp=db_clock,
                        )
                    )
            else:
                # Row exists. Is it fresh?
                is_fresh = (age_sec <= self.config.heartbeat_recovery_seconds) and (
                    runtime_status is None or runtime_status.upper() == "READY"
                )
                if is_fresh:
                    decisions.append(
                        FC27AlertDecision(
                            alert_type="HEARTBEAT_MISSING",
                            component=comp_name,
                            severity="CRITICAL",
                            decision=AlertDecisionType.RESOLVE if is_active_missing else AlertDecisionType.REMAIN_RESOLVED,
                            reason_category="HEARTBEAT_ROW_PRESENT_AND_FRESH",
                            summary=f"Durable heartbeat row present and fresh ({int(age_sec)}s <= {self.config.heartbeat_recovery_seconds}s, status: {runtime_status or 'READY'})",
                            observed_value=f"{int(age_sec)}s",
                            trigger_threshold=f"no row after {self.config.startup_grace_seconds}s",
                            recovery_threshold=f"age <= {self.config.heartbeat_recovery_seconds}s and READY",
                            snapshot_timestamp=db_clock,
                        )
                    )
                elif is_active_missing:
                    # Still not fresh enough to fully resolve
                    decisions.append(
                        FC27AlertDecision(
                            alert_type="HEARTBEAT_MISSING",
                            component=comp_name,
                            severity="CRITICAL",
                            decision=AlertDecisionType.KEEP_OPEN,
                            reason_category="HEARTBEAT_NOT_FRESH",
                            summary=f"Heartbeat row exists but not fresh ({int(age_sec)}s, status: {runtime_status})",
                            observed_value=f"{int(age_sec)}s",
                            trigger_threshold=f"no row after {self.config.startup_grace_seconds}s",
                            recovery_threshold=f"age <= {self.config.heartbeat_recovery_seconds}s and READY",
                            snapshot_timestamp=db_clock,
                        )
                    )
                else:
                    decisions.append(
                        FC27AlertDecision(
                            alert_type="HEARTBEAT_MISSING",
                            component=comp_name,
                            severity="CRITICAL",
                            decision=AlertDecisionType.REMAIN_RESOLVED,
                            reason_category="HEARTBEAT_ROW_EXISTS",
                            summary="Heartbeat row exists",
                            observed_value=f"{int(age_sec)}s",
                            trigger_threshold=f"no row after {self.config.startup_grace_seconds}s",
                            recovery_threshold="row present and fresh",
                            snapshot_timestamp=db_clock,
                        )
                    )

            # Rule 2: HEARTBEAT_STALE with Hysteresis
            is_active_stale = ("HEARTBEAT_STALE", comp_name) in active_map
            if age_sec is None or not is_known:
                # If row is missing, HEARTBEAT_MISSING covers it; STALE is UNKNOWN or REMAIN_RESOLVED
                decisions.append(
                    FC27AlertDecision(
                        alert_type="HEARTBEAT_STALE",
                        component=comp_name,
                        severity="CRITICAL",
                        decision=AlertDecisionType.KEEP_OPEN if is_active_stale else AlertDecisionType.UNKNOWN,
                        reason_category="HEARTBEAT_EVIDENCE_ABSENT",
                        summary=f"Heartbeat age unknown for {service_key}",
                        observed_value="UNKNOWN",
                        trigger_threshold=f"> {self.config.heartbeat_trigger_seconds}s",
                        recovery_threshold=f"<= {self.config.heartbeat_recovery_seconds}s and READY",
                        snapshot_timestamp=db_clock,
                    )
                )
            elif age_sec > self.config.heartbeat_trigger_seconds:
                # Trigger threshold crossed (> 300s)
                if in_deployment_grace:
                    decisions.append(
                        FC27AlertDecision(
                            alert_type="HEARTBEAT_STALE",
                            component=comp_name,
                            severity="CRITICAL",
                            decision=AlertDecisionType.SUPPRESSED,
                            reason_category="DEPLOYMENT_GRACE_ACTIVE",
                            summary=f"Heartbeat stale ({int(age_sec)}s) during deployment grace ({int(effective_started_age or 0)}s <= {self.config.deployment_grace_seconds}s)",
                            observed_value=f"{int(age_sec)}s",
                            trigger_threshold=f"> {self.config.heartbeat_trigger_seconds}s",
                            recovery_threshold=f"<= {self.config.heartbeat_recovery_seconds}s and READY",
                            snapshot_timestamp=db_clock,
                            suppression_reason="DEPLOYMENT_GRACE_ACTIVE",
                        )
                    )
                else:
                    decisions.append(
                        FC27AlertDecision(
                            alert_type="HEARTBEAT_STALE",
                            component=comp_name,
                            severity="CRITICAL",
                            decision=AlertDecisionType.KEEP_OPEN if is_active_stale else AlertDecisionType.OPEN,
                            reason_category="HEARTBEAT_AGE_EXCEEDS_TRIGGER",
                            summary=f"{service_key} heartbeat stale by {int(age_sec)}s (threshold: {self.config.heartbeat_trigger_seconds}s)",
                            observed_value=f"{int(age_sec)}s",
                            trigger_threshold=f"> {self.config.heartbeat_trigger_seconds}s",
                            recovery_threshold=f"<= {self.config.heartbeat_recovery_seconds}s and READY",
                            snapshot_timestamp=db_clock,
                        )
                    )
            elif age_sec <= self.config.heartbeat_recovery_seconds and (
                runtime_status is None or runtime_status.upper() == "READY"
            ):
                # Recovery threshold reached (<= 120s and READY)
                decisions.append(
                    FC27AlertDecision(
                        alert_type="HEARTBEAT_STALE",
                        component=comp_name,
                        severity="CRITICAL",
                        decision=AlertDecisionType.RESOLVE if is_active_stale else AlertDecisionType.REMAIN_RESOLVED,
                        reason_category="HEARTBEAT_RECOVERED_FRESH",
                        summary=f"{service_key} heartbeat recovered fresh ({int(age_sec)}s <= {self.config.heartbeat_recovery_seconds}s, status: {runtime_status or 'READY'})",
                        observed_value=f"{int(age_sec)}s",
                        trigger_threshold=f"> {self.config.heartbeat_trigger_seconds}s",
                        recovery_threshold=f"<= {self.config.heartbeat_recovery_seconds}s and READY",
                        snapshot_timestamp=db_clock,
                    )
                )
            else:
                # In hysteresis zone (121s to 300s, or age <= 120s but runtime_status != READY)
                # If currently open -> KEEP_OPEN. If currently resolved -> REMAIN_RESOLVED.
                decisions.append(
                    FC27AlertDecision(
                        alert_type="HEARTBEAT_STALE",
                        component=comp_name,
                        severity="CRITICAL",
                        decision=AlertDecisionType.KEEP_OPEN if is_active_stale else AlertDecisionType.REMAIN_RESOLVED,
                        reason_category="HYSTERESIS_ZONE",
                        summary=f"{service_key} heartbeat in hysteresis zone ({int(age_sec)}s, status: {runtime_status or 'READY'})",
                        observed_value=f"{int(age_sec)}s",
                        trigger_threshold=f"> {self.config.heartbeat_trigger_seconds}s",
                        recovery_threshold=f"<= {self.config.heartbeat_recovery_seconds}s and READY",
                        snapshot_timestamp=db_clock,
                    )
                )

        # ----------------------------------------------------------------------
        # 3. POLL_OVERDUE
        # ----------------------------------------------------------------------
        is_active_poll = ("POLL_OVERDUE", "polling") in active_map
        last_completed = snapshot.polling.last_cycle_completed_at
        active_lease_sec = snapshot.polling.active_lease_age_seconds
        single_flight = (snapshot.polling.single_flight_state or "free").lower()

        if last_completed is None:
            # UNKNOWN never becomes HEALTHY
            decisions.append(
                FC27AlertDecision(
                    alert_type="POLL_OVERDUE",
                    component="polling",
                    severity="CRITICAL",
                    decision=AlertDecisionType.UNKNOWN,
                    reason_category="NO_SCHEDULE_EVIDENCE",
                    summary="No completed scheduled poll cycle recorded in durable evidence",
                    observed_value="NONE",
                    trigger_threshold=f"> {self.config.poll_overdue_seconds}s",
                    recovery_threshold="successful scheduled cycle completion",
                    snapshot_timestamp=db_clock,
                )
            )
        else:
            poll_age_sec = max(0.0, (db_clock - last_completed).total_seconds())

            # Check if cycle is actively running within its normal lease
            is_running_normally = (
                single_flight == "busy"
                and active_lease_sec is not None
                and active_lease_sec <= 1800.0  # normal lease bound (30 minutes)
            )

            # Check if worker is in startup grace
            worker_started_age = snapshot.runtime.worker_started_age_seconds
            if worker_started_age is None and deployment_started_at:
                worker_started_age = max(0.0, (db_clock - deployment_started_at).total_seconds())
            worker_in_startup = (
                worker_started_age is not None
                and worker_started_age <= self.config.startup_grace_seconds
            )

            if is_running_normally:
                decisions.append(
                    FC27AlertDecision(
                        alert_type="POLL_OVERDUE",
                        component="polling",
                        severity="CRITICAL",
                        decision=AlertDecisionType.KEEP_OPEN if is_active_poll else AlertDecisionType.REMAIN_RESOLVED,
                        reason_category="CYCLE_ACTIVELY_RUNNING",
                        summary=f"Poll cycle currently running within valid lease ({int(active_lease_sec or 0)}s)",
                        observed_value=f"{int(poll_age_sec)}s",
                        trigger_threshold=f"> {self.config.poll_overdue_seconds}s",
                        recovery_threshold="successful scheduled cycle completion",
                        snapshot_timestamp=db_clock,
                    )
                )
            elif worker_in_startup and poll_age_sec > self.config.poll_overdue_seconds:
                decisions.append(
                    FC27AlertDecision(
                        alert_type="POLL_OVERDUE",
                        component="polling",
                        severity="CRITICAL",
                        decision=AlertDecisionType.SUPPRESSED,
                        reason_category="STARTUP_GRACE_ACTIVE",
                        summary=f"Worker in startup grace ({int(worker_started_age or 0)}s <= {self.config.startup_grace_seconds}s)",
                        observed_value=f"{int(poll_age_sec)}s",
                        trigger_threshold=f"> {self.config.poll_overdue_seconds}s",
                        recovery_threshold="successful scheduled cycle completion",
                        snapshot_timestamp=db_clock,
                        suppression_reason="STARTUP_GRACE_ACTIVE",
                    )
                )
            elif poll_age_sec > self.config.poll_overdue_seconds:
                decisions.append(
                    FC27AlertDecision(
                        alert_type="POLL_OVERDUE",
                        component="polling",
                        severity="CRITICAL",
                        decision=AlertDecisionType.KEEP_OPEN if is_active_poll else AlertDecisionType.OPEN,
                        reason_category="NO_COMPLETED_SCHEDULED_CYCLE",
                        summary=f"No completed scheduled poll cycle for {int(poll_age_sec)}s (overdue threshold: {self.config.poll_overdue_seconds}s)",
                        observed_value=f"{int(poll_age_sec)}s",
                        trigger_threshold=f"> {self.config.poll_overdue_seconds}s",
                        recovery_threshold="successful scheduled cycle completion",
                        snapshot_timestamp=db_clock,
                    )
                )
            else:
                decisions.append(
                    FC27AlertDecision(
                        alert_type="POLL_OVERDUE",
                        component="polling",
                        severity="CRITICAL",
                        decision=AlertDecisionType.RESOLVE if is_active_poll else AlertDecisionType.REMAIN_RESOLVED,
                        reason_category="SCHEDULED_CYCLE_RECENT",
                        summary=f"Recent scheduled poll cycle completed {int(poll_age_sec)}s ago (<= {self.config.poll_overdue_seconds}s)",
                        observed_value=f"{int(poll_age_sec)}s",
                        trigger_threshold=f"> {self.config.poll_overdue_seconds}s",
                        recovery_threshold="successful scheduled cycle completion",
                        snapshot_timestamp=db_clock,
                    )
                )

        # ----------------------------------------------------------------------
        # 4. PROVIDER_BUDGET_HIGH & 5. PROVIDER_BUDGET_EXHAUSTED
        # ----------------------------------------------------------------------
        # Authoritative attempt timing evidence: NEVER synthesize timestamps. When the
        # bounded evidence function is unavailable, provider-budget rules MUST return
        # UNKNOWN rather than fabricating an even-distribution forecast (which previously
        # produced false-positive PROVIDER_BUDGET_EXHAUSTED decisions).
        attempts_available = provider_attempts is not None
        attempts_list = list(provider_attempts) if attempts_available else []
        next_poll_at = snapshot.polling.next_expected_poll_at

        # Rule 4: PROVIDER_BUDGET_HIGH & Rule 5: PROVIDER_BUDGET_EXHAUSTED
        is_active_high = ("PROVIDER_BUDGET_HIGH", "polling") in active_map
        is_active_exhausted = ("PROVIDER_BUDGET_EXHAUSTED", "polling") in active_map

        if next_poll_at is None:
            # Absence of schedule evidence yields UNKNOWN (never healthy, cannot forecast)
            schedule_observed = (
                f"{len(attempts_list)} attempt timestamps, schedule unknown"
                if attempts_available
                else "attempt timing unavailable, schedule unknown"
            )
            for a_type, is_active, sev in (
                ("PROVIDER_BUDGET_HIGH", is_active_high, "WARNING"),
                ("PROVIDER_BUDGET_EXHAUSTED", is_active_exhausted, "CRITICAL"),
            ):
                decisions.append(
                    FC27AlertDecision(
                        alert_type=a_type,
                        component="polling",
                        severity=sev,
                        decision=AlertDecisionType.KEEP_OPEN if is_active else AlertDecisionType.UNKNOWN,
                        reason_category="NO_SCHEDULE_EVIDENCE",
                        summary="No scheduled poll cycle recorded in durable evidence; cannot forecast next cycle capacity",
                        observed_value=schedule_observed,
                        trigger_threshold="next cycle capacity insufficient",
                        recovery_threshold=f"projected capacity >= {self.config.provider_budget_cycle_required}",
                        snapshot_timestamp=db_clock,
                        projected_next_cycle_state={"reason_category": "NO_SCHEDULE_EVIDENCE"},
                    )
                )
        elif not attempts_available:
            # Authoritative attempt timing evidence unavailable: UNKNOWN, never synthesize.
            for a_type, is_active, sev in (
                ("PROVIDER_BUDGET_HIGH", is_active_high, "WARNING"),
                ("PROVIDER_BUDGET_EXHAUSTED", is_active_exhausted, "CRITICAL"),
            ):
                decisions.append(
                    FC27AlertDecision(
                        alert_type=a_type,
                        component="polling",
                        severity=sev,
                        decision=AlertDecisionType.KEEP_OPEN if is_active else AlertDecisionType.UNKNOWN,
                        reason_category=AUTHORITATIVE_ATTEMPT_TIMING_UNAVAILABLE,
                        summary="Authoritative provider attempt timing evidence unavailable; provider budget capacity cannot be forecast",
                        observed_value="attempt timing unavailable",
                        trigger_threshold=f"= {self.config.provider_budget_critical_used} used and next cycle blocked",
                        recovery_threshold="sufficient capacity restored for next cycle",
                        snapshot_timestamp=db_clock,
                        projected_next_cycle_state={"reason_category": AUTHORITATIVE_ATTEMPT_TIMING_UNAVAILABLE},
                    )
                )
        else:
            forecast = self.forecast_provider_budget(
                now=db_clock,
                attempt_timestamps=attempts_list,
                next_cycle_time=next_poll_at,
            )
            forecast_state = {
                "attempts_used": forecast.attempts_used,
                "attempts_remaining": forecast.attempts_remaining,
                "projected_slots_at_next_cycle": forecast.projected_slots_at_next_cycle,
                "is_next_cycle_feasible": forecast.is_next_cycle_feasible,
                "reason_category": forecast.reason_category,
                "next_cycle_time": next_poll_at.isoformat() if next_poll_at else None,
            }

            # Precedence Rule:
            # PROVIDER_BUDGET_EXHAUSTED (CRITICAL) strictly supersedes PROVIDER_BUDGET_HIGH (WARNING).
            # When EXHAUSTED triggers or is already active, HIGH must be SUPPRESSED.
            if forecast.should_open_exhausted or is_active_exhausted:
                decisions.append(
                    FC27AlertDecision(
                        alert_type="PROVIDER_BUDGET_HIGH",
                        component="polling",
                        severity="WARNING",
                        decision=AlertDecisionType.SUPPRESSED,
                        reason_category="SUPERSEDED_BY_EXHAUSTED",
                        summary="Suppressed because PROVIDER_BUDGET_EXHAUSTED supersedes warning",
                        observed_value=f"{forecast.attempts_used} used, {forecast.projected_slots_at_next_cycle} projected",
                        trigger_threshold=f">= {self.config.provider_budget_warning_used} used and projected < {self.config.provider_budget_cycle_required}",
                        recovery_threshold=f"projected capacity >= {self.config.provider_budget_cycle_required}",
                        snapshot_timestamp=db_clock,
                        suppression_reason="SUPERSEDED_BY_EXHAUSTED",
                        projected_next_cycle_state=forecast_state,
                    )
                )
            elif forecast.should_open_high:
                decisions.append(
                    FC27AlertDecision(
                        alert_type="PROVIDER_BUDGET_HIGH",
                        component="polling",
                        severity="WARNING",
                        decision=AlertDecisionType.KEEP_OPEN if is_active_high else AlertDecisionType.OPEN,
                        reason_category=forecast.reason_category,
                        summary=f"Provider budget high ({forecast.attempts_used}/{self.config.provider_budget_rolling_limit}) and next cycle {format_provider_capacity_comparison(forecast.projected_slots_at_next_cycle, self.config.provider_budget_cycle_required, is_sufficient=False)}",
                        observed_value=f"{forecast.attempts_used} used, {forecast.projected_slots_at_next_cycle} projected",
                        trigger_threshold=f">= {self.config.provider_budget_warning_used} used and projected < {self.config.provider_budget_cycle_required}",
                        recovery_threshold=f"projected capacity >= {self.config.provider_budget_cycle_required}",
                        snapshot_timestamp=db_clock,
                        projected_next_cycle_state=forecast_state,
                    )
                )
            else:
                decisions.append(
                    FC27AlertDecision(
                        alert_type="PROVIDER_BUDGET_HIGH",
                        component="polling",
                        severity="WARNING",
                        decision=AlertDecisionType.RESOLVE if is_active_high else AlertDecisionType.REMAIN_RESOLVED,
                        reason_category=forecast.reason_category,
                        summary=f"Provider budget {format_provider_capacity_comparison(forecast.projected_slots_at_next_cycle, self.config.provider_budget_cycle_required)}",
                        observed_value=f"{forecast.attempts_used} used, {forecast.projected_slots_at_next_cycle} projected",
                        trigger_threshold=f">= {self.config.provider_budget_warning_used} used and projected < {self.config.provider_budget_cycle_required}",
                        recovery_threshold=f"projected capacity >= {self.config.provider_budget_cycle_required}",
                        snapshot_timestamp=db_clock,
                        projected_next_cycle_state=forecast_state,
                    )
                )

            # Rule 5: PROVIDER_BUDGET_EXHAUSTED (CRITICAL)
            if forecast.should_open_exhausted:
                decisions.append(
                    FC27AlertDecision(
                        alert_type="PROVIDER_BUDGET_EXHAUSTED",
                        component="polling",
                        severity="CRITICAL",
                        decision=AlertDecisionType.KEEP_OPEN if is_active_exhausted else AlertDecisionType.OPEN,
                        reason_category=forecast.reason_category,
                        summary=f"Provider budget fully exhausted ({forecast.attempts_used}/{self.config.provider_budget_rolling_limit}) and next cycle {format_provider_capacity_comparison(forecast.projected_slots_at_next_cycle, self.config.provider_budget_cycle_required, is_sufficient=False)}",
                        observed_value=f"{forecast.attempts_used} used, {forecast.projected_slots_at_next_cycle} projected",
                        trigger_threshold=f"= {self.config.provider_budget_critical_used} used and next cycle blocked",
                        recovery_threshold="sufficient capacity restored for next cycle",
                        snapshot_timestamp=db_clock,
                        projected_next_cycle_state=forecast_state,
                    )
                )
            else:
                decisions.append(
                    FC27AlertDecision(
                        alert_type="PROVIDER_BUDGET_EXHAUSTED",
                        component="polling",
                        severity="CRITICAL",
                        decision=AlertDecisionType.RESOLVE if is_active_exhausted else AlertDecisionType.REMAIN_RESOLVED,
                        reason_category=forecast.reason_category,
                        summary=f"Provider budget not exhausted or {format_provider_capacity_comparison(forecast.projected_slots_at_next_cycle, self.config.provider_budget_cycle_required)}",
                        observed_value=f"{forecast.attempts_used} used, {forecast.projected_slots_at_next_cycle} projected",
                        trigger_threshold=f"= {self.config.provider_budget_critical_used} used and next cycle blocked",
                        recovery_threshold="sufficient capacity restored for next cycle",
                        snapshot_timestamp=db_clock,
                        projected_next_cycle_state=forecast_state,
                    )
                )

        # ----------------------------------------------------------------------
        # 6. DELIVERY_FAILURES & 7. DELIVERY_DEAD_LETTER
        # ----------------------------------------------------------------------
        # Excludes OPERATIONS_CANARY records; uses alertable failure metrics
        failed_jobs = snapshot.discord_delivery.jobs_failed
        dead_letters = snapshot.discord_delivery.jobs_dead_lettered
        failed_dest = snapshot.discord_delivery.failed_destination_delivery_count
        oldest_pending_age = snapshot.discord_delivery.oldest_pending_job_age_seconds

        # Total alertable failed deliveries
        alertable_failed_count = failed_jobs + failed_dest

        # Rule 6: DELIVERY_FAILURES (WARNING, escalating to CRITICAL at >= 3 or oldest age > 30 min)
        is_active_failures = ("DELIVERY_FAILURES", "discord_delivery") in active_map

        if alertable_failed_count >= 1:
            escalate_crit = (
                alertable_failed_count >= 3
                or (oldest_pending_age is not None and oldest_pending_age > self.config.delivery_critical_seconds)
            )
            target_sev = "CRITICAL" if escalate_crit else "WARNING"
            reason = "FAILURES_ESCALATED_CRITICAL" if escalate_crit else "DELIVERY_FAILURES_PRESENT"
            decisions.append(
                FC27AlertDecision(
                    alert_type="DELIVERY_FAILURES",
                    component="discord_delivery",
                    severity=target_sev,
                    decision=AlertDecisionType.KEEP_OPEN if is_active_failures else AlertDecisionType.OPEN,
                    reason_category=reason,
                    summary=f"Alertable Discord delivery failures present ({alertable_failed_count} failures, severity: {target_sev})",
                    observed_value=alertable_failed_count,
                    trigger_threshold=">= 1 failed delivery (WARNING), >= 3 or > 30m age (CRITICAL)",
                    recovery_threshold="0 alertable failed deliveries",
                    snapshot_timestamp=db_clock,
                )
            )
        else:
            decisions.append(
                FC27AlertDecision(
                    alert_type="DELIVERY_FAILURES",
                    component="discord_delivery",
                    severity="WARNING",
                    decision=AlertDecisionType.RESOLVE if is_active_failures else AlertDecisionType.REMAIN_RESOLVED,
                    reason_category="NO_ALERTABLE_FAILURES",
                    summary="Zero alertable Discord delivery failures",
                    observed_value=0,
                    trigger_threshold=">= 1 failed delivery",
                    recovery_threshold="0 alertable failed deliveries",
                    snapshot_timestamp=db_clock,
                )
            )

        # Rule 7: DELIVERY_DEAD_LETTER (CRITICAL)
        # Resolves ONLY after reviewed reconciliation clears the condition.
        # Does NOT auto-resolve merely from time aging out.
        is_active_dl = ("DELIVERY_DEAD_LETTER", "discord_delivery") in active_map
        if dead_letters >= 1:
            decisions.append(
                FC27AlertDecision(
                    alert_type="DELIVERY_DEAD_LETTER",
                    component="discord_delivery",
                    severity="CRITICAL",
                    decision=AlertDecisionType.KEEP_OPEN if is_active_dl else AlertDecisionType.OPEN,
                    reason_category="DEAD_LETTER_DELIVERIES_PRESENT",
                    summary=f"Dead-letter Discord deliveries present ({dead_letters} jobs)",
                    observed_value=dead_letters,
                    trigger_threshold=">= 1 dead-letter delivery",
                    recovery_threshold="reconciliation clears all dead letters",
                    snapshot_timestamp=db_clock,
                )
            )
        else:
            decisions.append(
                FC27AlertDecision(
                    alert_type="DELIVERY_DEAD_LETTER",
                    component="discord_delivery",
                    severity="CRITICAL",
                    decision=AlertDecisionType.RESOLVE if is_active_dl else AlertDecisionType.REMAIN_RESOLVED,
                    reason_category="NO_DEAD_LETTERS",
                    summary="Zero dead-letter Discord deliveries",
                    observed_value=0,
                    trigger_threshold=">= 1 dead-letter delivery",
                    recovery_threshold="reconciliation clears all dead letters",
                    snapshot_timestamp=db_clock,
                )
            )

        return decisions


@dataclass(frozen=True)
class FC27ShadowReport:
    """Sanitized report of historical replay or current shadow evaluation."""

    window_hours: int
    evaluation_interval_seconds: int
    snapshots_evaluated: int
    evaluations_by_alert_type: Mapping[str, Mapping[str, int]]
    hypothetical_open_count: int
    hypothetical_resolve_count: int
    hypothetical_suppressed_count: int
    hypothetical_unknown_count: int
    max_concurrent_active_alerts: int
    longest_hypothetical_incident_seconds: float
    projected_discord_messages: int
    actual_discord_messages_sent: int = 0
    actual_database_mutations: int = 0
    actual_provider_requests_made: int = 0
    provider_incomplete_window_intervals: int = 0

    def format_text(self) -> str:
        """Format clean, sanitized text summary under 2000 characters."""
        lines = [
            "**FC27 Alert Policy Shadow Report**",
            f"**Window**: `{self.window_hours} hours` | **Interval**: `{self.evaluation_interval_seconds}s` | **Snapshots**: `{self.snapshots_evaluated}`",
            "",
        ]
        for a_type in REAL_ALERT_TYPES:
            counts = self.evaluations_by_alert_type.get(a_type, {})
            opens = counts.get("OPEN", 0)
            resolves = counts.get("RESOLVE", 0)
            suppressed = counts.get("SUPPRESSED", 0)
            unknown = counts.get("UNKNOWN", 0)
            summary_parts = [f"Would open: {opens}", f"Would resolve: {resolves}"]
            if suppressed > 0:
                summary_parts.append(f"Suppressed: {suppressed}")
            if unknown > 0:
                summary_parts.append(f"Unknown: {unknown}")
            lines.append(f"• **{a_type}**: {', '.join(summary_parts)}")

        lines.extend([
            "",
            f"**Projected Discord Messages**: `{self.projected_discord_messages}`",
            f"**Actual Messages Sent**: `{self.actual_discord_messages_sent}`",
            f"**Database Mutations**: `{self.actual_database_mutations}`",
            f"**Provider Requests**: `{self.actual_provider_requests_made}`",
            f"**Max Concurrent Alerts**: `{self.max_concurrent_active_alerts}`",
            f"**Longest Incident**: `{int(self.longest_hypothetical_incident_seconds)}s`",
        ])
        msg = "\n".join(lines)
        if len(msg) > 1950:
            msg = msg[:1900] + "...\n(truncated)"
        return msg

    def to_dict(self) -> dict[str, Any]:
        """Convert report to sanitized dictionary for local JSON export."""
        return {
            "window_hours": self.window_hours,
            "evaluation_interval_seconds": self.evaluation_interval_seconds,
            "snapshots_evaluated": self.snapshots_evaluated,
            "evaluations_by_alert_type": {k: dict(v) for k, v in self.evaluations_by_alert_type.items()},
            "hypothetical_open_count": self.hypothetical_open_count,
            "hypothetical_resolve_count": self.hypothetical_resolve_count,
            "hypothetical_suppressed_count": self.hypothetical_suppressed_count,
            "hypothetical_unknown_count": self.hypothetical_unknown_count,
            "max_concurrent_active_alerts": self.max_concurrent_active_alerts,
            "longest_hypothetical_incident_seconds": self.longest_hypothetical_incident_seconds,
            "projected_discord_messages": self.projected_discord_messages,
            "actual_discord_messages_sent": self.actual_discord_messages_sent,
            "actual_database_mutations": self.actual_database_mutations,
            "actual_provider_requests_made": self.actual_provider_requests_made,
        }


def adapt_operations_snapshot_to_policy_input(
    snapshot_or_raw: FC27OperationsStatusSnapshot | Mapping[str, Any],
    conn: Any | None = None,
    durable_heartbeat_status: Mapping[str, Any] | None = None,
) -> FC27OperationsStatusSnapshot:
    """Canonical adapter ensuring operations status snapshot has authoritative durable heartbeats.

    Guarantees:
    - Never mutates database or runtime state.
    - If durable heartbeats are already populated and known, preserves them.
    - If conn is provided and heartbeats are missing/unknown, fetches from
      public.fc27_get_service_heartbeat_status() without failing closed.
    - If durable_heartbeat_status mapping is provided directly, merges it.
    - Eliminates false HEARTBEAT_MISSING / HEARTBEAT_STALE alerts when underlying
      PostgreSQL durable heartbeats are healthy.
    """
    hb_status: Mapping[str, Any] | None = durable_heartbeat_status

    if hb_status is None and conn is not None:
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT public.fc27_get_service_heartbeat_status();")
                row = cur.fetchone()
                if row and row[0]:
                    raw_val = row[0]
                    hb_status = json.loads(raw_val) if isinstance(raw_val, str) else raw_val
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            hb_status = None

    if isinstance(snapshot_or_raw, Mapping):
        raw_dict = copy.deepcopy(dict(snapshot_or_raw))
        if hb_status and isinstance(hb_status, Mapping):
            runtime = raw_dict.setdefault("runtime", {})
            for service in ("worker", "bot"):
                info = hb_status.get(service) or {}
                if info.get("known"):
                    runtime[f"{service}_heartbeat_age_seconds"] = info.get("heartbeat_age_seconds")
                    runtime[f"{service}_started_age_seconds"] = info.get("started_age_seconds")
                    runtime[f"{service}_runtime_status"] = info.get("runtime_status")
                    runtime[f"{service}_heartbeat_known"] = True
                else:
                    runtime[f"{service}_heartbeat_age_seconds"] = None
                    runtime[f"{service}_heartbeat_known"] = False
        return parse_operations_status_snapshot(raw_dict)

    snap = snapshot_or_raw
    if hb_status and isinstance(hb_status, Mapping):
        w_info = hb_status.get("worker") or {}
        b_info = hb_status.get("bot") or {}

        updated_runtime = replace(
            snap.runtime,
            worker_heartbeat_known=bool(w_info.get("known", snap.runtime.worker_heartbeat_known)),
            worker_heartbeat_age_seconds=(
                float(w_info["heartbeat_age_seconds"])
                if w_info.get("heartbeat_age_seconds") is not None
                else snap.runtime.worker_heartbeat_age_seconds
            ),
            worker_runtime_status=(
                w_info.get("runtime_status")
                if w_info.get("runtime_status") is not None
                else snap.runtime.worker_runtime_status
            ),
            worker_started_age_seconds=(
                float(w_info["started_age_seconds"])
                if w_info.get("started_age_seconds") is not None
                else snap.runtime.worker_started_age_seconds
            ),
            bot_heartbeat_known=bool(b_info.get("known", snap.runtime.bot_heartbeat_known)),
            bot_heartbeat_age_seconds=(
                float(b_info["heartbeat_age_seconds"])
                if b_info.get("heartbeat_age_seconds") is not None
                else snap.runtime.bot_heartbeat_age_seconds
            ),
            bot_runtime_status=(
                b_info.get("runtime_status")
                if b_info.get("runtime_status") is not None
                else snap.runtime.bot_runtime_status
            ),
            bot_started_age_seconds=(
                float(b_info["started_age_seconds"])
                if b_info.get("started_age_seconds") is not None
                else snap.runtime.bot_started_age_seconds
            ),
        )
        return replace(snap, runtime=updated_runtime)

    return snap


class FC27ShadowEvaluator:
    """Read-only shadow evaluation engine."""

    def __init__(self, policy: FC27OperationsAlertPolicy | None = None) -> None:
        self.policy = policy or FC27OperationsAlertPolicy()

    def evaluate_snapshot(
        self,
        snapshot: FC27OperationsStatusSnapshot,
        active_alerts: Sequence[Any] | None = None,
        provider_attempts: Sequence[datetime] | None = None,
        deployment_started_at: datetime | None = None,
        conn: Any | None = None,
        durable_heartbeat_status: Mapping[str, Any] | None = None,
    ) -> FC27AlertEvaluationResult:
        """Run shadow evaluation on a single operations status snapshot."""
        adapted_snapshot = adapt_operations_snapshot_to_policy_input(
            snapshot,
            conn=conn,
            durable_heartbeat_status=durable_heartbeat_status,
        )
        decisions = self.policy.evaluate(
            snapshot=adapted_snapshot,
            active_alerts=active_alerts,
            provider_attempts=provider_attempts,
            deployment_started_at=deployment_started_at,
        )
        active_count = sum(
            1 for d in decisions if d.decision in (AlertDecisionType.OPEN, AlertDecisionType.KEEP_OPEN)
        )
        # Projected message volume: 1 per OPEN, 1 per RESOLVE, 0 for KEEP_OPEN / REMAIN_RESOLVED / SUPPRESSED / UNKNOWN
        projected = sum(
            1 for d in decisions if d.decision in (AlertDecisionType.OPEN, AlertDecisionType.RESOLVE)
        )
        return FC27AlertEvaluationResult(
            snapshot_timestamp=snapshot.database_clock or datetime.now(UTC),
            decisions=tuple(decisions),
            active_alerts_count=active_count,
            hypothetical_messages_projected=projected,
        )

    def replay_window(
        self,
        conn: Any,
        hours: int = 24,
        interval_seconds: int = 60,
    ) -> FC27ShadowReport:
        """Replay durable historical operations data over a bounded time window.

        Extracts durable provider attempts, poll cycles, heartbeat records, and delivery history.
        Evaluates hypothetical alert lifecycles without any database writes.
        """
        # Bounded limits: hours between 1 and 168 (7 days), interval between 30 and 3600
        bounded_hours = max(1, min(168, int(hours)))
        bounded_interval = max(30, min(3600, int(interval_seconds)))

        # Authoritative database time
        with conn.cursor() as cur:
            cur.execute("SELECT now();")
            row = cur.fetchone()
            db_now: datetime = row[0] if row else datetime.now(UTC)

        window_start = db_now - timedelta(hours=bounded_hours)

        # 1. Fetch authoritative provider-attempt timing evidence via the bounded,
        #    least-privilege SECURITY DEFINER function. NEVER synthesize timestamps.
        #
        #    Evidence horizon: request the function's maximum bounded horizon (168h).
        #    This serves two DISTINCT requirements without conflating their windows:
        #      * provider rolling-budget forecasts: a 24h trailing window per step
        #        (PROVIDER_ROLLING_WINDOW_HOURS); and
        #      * poll-schedule history: locate the latest scheduled cycle before the
        #        replay start (documented minimum POLL_SCHEDULE_LOOKBACK_HOURS=48h; we
        #        look up to the 168h cap so genuine long outages are still detected).
        #    If a required cycle or trailing window predates the available horizon, the
        #    affected rule is treated as UNKNOWN (never fabricated, never zero-assumed).
        evidence_window_hours = PROVIDER_EVIDENCE_WINDOW_MAX_HOURS
        evidence_coverage_start = db_now - timedelta(hours=evidence_window_hours)
        attempt_rows: list[Any] | None
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT attempted_at, invocation_source "
                    "FROM public.fc27_get_provider_attempt_timing_evidence(%s) "
                    "ORDER BY attempted_at ASC;",
                    (evidence_window_hours,),
                )
                attempt_rows = cur.fetchall()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            attempt_rows = None

        attempts_available = attempt_rows is not None
        if attempts_available:
            all_attempts: list[datetime] = [r[0] for r in attempt_rows]
            scheduled_cycle_times: list[datetime] = [r[0] for r in attempt_rows if r[1] == "SCHEDULED_POLL"]
        else:
            all_attempts = []
            scheduled_cycle_times = []

        # 3. Fetch delivery jobs status
        job_rows: list[Any] = []
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT state, created_at
                      FROM public.fc27_discord_jobs
                     WHERE created_at >= %s;
                    """,
                    (window_start,),
                )
                job_rows = cur.fetchall()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            job_rows = []

        # 4. Fetch service heartbeats durable snapshot (table SELECT or helper fallback)
        hb_data: dict[str, dict[str, Any]] = {}
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT service_key, runtime_status, started_at, last_seen_at
                      FROM public.fc27_service_heartbeats;
                    """
                )
                hb_rows = cur.fetchall()
                hb_data = {r[0]: {"status": r[1], "started_at": r[2], "last_seen_at": r[3]} for r in hb_rows}
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT public.fc27_get_service_heartbeat_status();")
                    row = cur.fetchone()
                    if row and row[0]:
                        raw_val = row[0]
                        hb_status = json.loads(raw_val) if isinstance(raw_val, str) else raw_val
                        for s_key, s_field in (("fc27-community-worker", "worker"), ("fc27-discord-bot", "bot")):
                            info = hb_status.get(s_field) or {}
                            if info.get("known"):
                                hb_age = float(info.get("heartbeat_age_seconds") or 0.0)
                                st_age = float(info.get("started_age_seconds") or 0.0)
                                hb_data[s_key] = {
                                    "status": info.get("runtime_status", "READY"),
                                    "started_at": db_now - timedelta(seconds=st_age),
                                    "last_seen_at": db_now - timedelta(seconds=hb_age),
                                }
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
                hb_data = {}

        # Track simulation state across discrete time steps
        step_delta = timedelta(seconds=bounded_interval)
        current_time = window_start + step_delta
        provider_incomplete_window_intervals = 0

        eval_counts: dict[str, dict[str, int]] = {
            a_type: {"OPEN": 0, "KEEP_OPEN": 0, "RESOLVE": 0, "REMAIN_RESOLVED": 0, "SUPPRESSED": 0, "UNKNOWN": 0}
            for a_type in REAL_ALERT_TYPES
        }

        active_hypothetical: dict[tuple[str, str], datetime] = {}
        max_concurrent = 0
        longest_incident_sec = 0.0
        total_projected_msgs = 0
        snapshots_count = 0

        # Run time-step simulation over the window
        while current_time <= db_now:
            snapshots_count += 1

            # Provider rolling 24h window at current_time. The forecast is authoritative
            # ONLY once the full trailing window is covered by fetched evidence.
            provider_window_start_required = current_time - timedelta(hours=PROVIDER_ROLLING_WINDOW_HOURS)
            provider_evidence_complete = (
                attempts_available and evidence_coverage_start <= provider_window_start_required
            )
            step_attempts = [
                ts for ts in all_attempts if ts > provider_window_start_required and ts <= current_time
            ]

            # Last completed scheduled poll cycle before current_time (poll lookback is
            # independent of the provider rolling window; history fetched up to 168h).
            recent_completed = [ts for ts in scheduled_cycle_times if ts <= current_time]
            last_completed = recent_completed[-1] if recent_completed else None
            next_expected = (last_completed + timedelta(hours=4)) if last_completed else None

            # Authoritative forecast only when evidence is complete and a schedule exists.
            forecast = None
            if attempts_available and not provider_evidence_complete:
                # Warm-up: never treat partial evidence as authoritative or as zero usage.
                provider_incomplete_window_intervals += 1
            elif provider_evidence_complete and next_expected is not None:
                forecast = self.policy.forecast_provider_budget(
                    now=current_time,
                    attempt_timestamps=step_attempts,
                    next_cycle_time=next_expected,
                )

            # Check jobs created by current_time
            failed_jobs_count = sum(1 for r in job_rows if r[0] == "failed" and r[1] <= current_time)
            dead_letters_count = sum(1 for r in job_rows if r[0] == "dead_letter" and r[1] <= current_time)

            # Evaluate each real rule hypothetically
            step_decisions: list[tuple[str, str, AlertDecisionType]] = []

            # 1. Budget rules (UNKNOWN when authoritative timing or schedule evidence is missing)
            if forecast is None:
                step_decisions.append(("PROVIDER_BUDGET_HIGH", "polling", AlertDecisionType.UNKNOWN))
                step_decisions.append(("PROVIDER_BUDGET_EXHAUSTED", "polling", AlertDecisionType.UNKNOWN))
            else:
                is_active_high = ("PROVIDER_BUDGET_HIGH", "polling") in active_hypothetical
                if forecast.should_open_high:
                    dec = AlertDecisionType.KEEP_OPEN if is_active_high else AlertDecisionType.OPEN
                else:
                    dec = AlertDecisionType.RESOLVE if is_active_high else AlertDecisionType.REMAIN_RESOLVED
                step_decisions.append(("PROVIDER_BUDGET_HIGH", "polling", dec))

                is_active_ex = ("PROVIDER_BUDGET_EXHAUSTED", "polling") in active_hypothetical
                if forecast.should_open_exhausted:
                    dec = AlertDecisionType.KEEP_OPEN if is_active_ex else AlertDecisionType.OPEN
                else:
                    dec = AlertDecisionType.RESOLVE if is_active_ex else AlertDecisionType.REMAIN_RESOLVED
                step_decisions.append(("PROVIDER_BUDGET_EXHAUSTED", "polling", dec))

            # 2. Poll overdue
            is_active_poll = ("POLL_OVERDUE", "polling") in active_hypothetical
            if last_completed is None:
                dec = AlertDecisionType.UNKNOWN
            else:
                age = (current_time - last_completed).total_seconds()
                if age > self.policy.config.poll_overdue_seconds:
                    dec = AlertDecisionType.KEEP_OPEN if is_active_poll else AlertDecisionType.OPEN
                else:
                    dec = AlertDecisionType.RESOLVE if is_active_poll else AlertDecisionType.REMAIN_RESOLVED
            step_decisions.append(("POLL_OVERDUE", "polling", dec))

            # 3. Delivery rules
            is_active_df = ("DELIVERY_FAILURES", "discord_delivery") in active_hypothetical
            if failed_jobs_count >= 1:
                dec = AlertDecisionType.KEEP_OPEN if is_active_df else AlertDecisionType.OPEN
            else:
                dec = AlertDecisionType.RESOLVE if is_active_df else AlertDecisionType.REMAIN_RESOLVED
            step_decisions.append(("DELIVERY_FAILURES", "discord_delivery", dec))

            is_active_dl = ("DELIVERY_DEAD_LETTER", "discord_delivery") in active_hypothetical
            if dead_letters_count >= 1:
                dec = AlertDecisionType.KEEP_OPEN if is_active_dl else AlertDecisionType.OPEN
            else:
                dec = AlertDecisionType.RESOLVE if is_active_dl else AlertDecisionType.REMAIN_RESOLVED
            step_decisions.append(("DELIVERY_DEAD_LETTER", "discord_delivery", dec))

            # 4. Heartbeat rules (current durable state projected)
            for s_key, c_name in (("fc27-community-worker", "community_worker"), ("fc27-discord-bot", "discord_bot")):
                s_info = hb_data.get(s_key)
                if not s_info:
                    dec_miss = AlertDecisionType.OPEN
                    dec_stale = AlertDecisionType.UNKNOWN
                else:
                    # In replay, we observe durable started_at and status
                    dec_miss = AlertDecisionType.REMAIN_RESOLVED
                    dec_stale = AlertDecisionType.REMAIN_RESOLVED
                step_decisions.append(("HEARTBEAT_MISSING", c_name, dec_miss))
                step_decisions.append(("HEARTBEAT_STALE", c_name, dec_stale))

            # Update simulation lifecycle trackers
            for a_type, comp, dec in step_decisions:
                eval_counts[a_type][dec.value] = eval_counts[a_type].get(dec.value, 0) + 1
                key = (a_type, comp)
                if dec == AlertDecisionType.OPEN:
                    active_hypothetical[key] = current_time
                    total_projected_msgs += 1
                elif dec == AlertDecisionType.RESOLVE and key in active_hypothetical:
                    opened_at = active_hypothetical.pop(key)
                    dur = (current_time - opened_at).total_seconds()
                    longest_incident_sec = max(longest_incident_sec, dur)
                    total_projected_msgs += 1

            max_concurrent = max(max_concurrent, len(active_hypothetical))
            current_time += step_delta

        hyp_open = sum(v.get("OPEN", 0) for v in eval_counts.values())
        hyp_resolve = sum(v.get("RESOLVE", 0) for v in eval_counts.values())
        hyp_suppressed = sum(v.get("SUPPRESSED", 0) for v in eval_counts.values())
        hyp_unknown = sum(v.get("UNKNOWN", 0) for v in eval_counts.values())

        return FC27ShadowReport(
            window_hours=bounded_hours,
            evaluation_interval_seconds=bounded_interval,
            snapshots_evaluated=snapshots_count,
            evaluations_by_alert_type=eval_counts,
            hypothetical_open_count=hyp_open,
            hypothetical_resolve_count=hyp_resolve,
            hypothetical_suppressed_count=hyp_suppressed,
            hypothetical_unknown_count=hyp_unknown,
            max_concurrent_active_alerts=max_concurrent,
            longest_hypothetical_incident_seconds=longest_incident_sec,
            projected_discord_messages=total_projected_msgs,
            actual_discord_messages_sent=0,
            actual_database_mutations=0,
            actual_provider_requests_made=0,
            provider_incomplete_window_intervals=provider_incomplete_window_intervals,
        )
