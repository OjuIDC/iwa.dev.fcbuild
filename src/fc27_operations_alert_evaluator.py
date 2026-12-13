"""Gated periodic production operations-alert evaluator.

Wires the shadow-verified alert policy (`FC27OperationsAlertPolicy`) into the
Discord bot runtime through durable alert synchronization
(`FC27AlertManager.record_alert` / `resolve_alert` / `reserve_alert_delivery`).

Safety boundaries:
- Execution requires BOTH `FC27_OPERATIONS_ALERTS_ENABLED=true` and
  `FC27_OPERATIONS_ALERT_POLICY_ENABLED=true`; otherwise no loop runs, no
  snapshot is fetched, and no database writes or delivery reservations occur.
- The evaluator never sends Discord messages and holds no transport; delivery
  remains the dispatcher's independently gated responsibility.
- Provider-budget decisions use authoritative attempt timing fetched through
  the bounded SECURITY DEFINER evidence function. When that evidence is
  unavailable the policy yields UNKNOWN and this module fails closed for the
  affected decisions: no transitions are synthesized and no timestamps are
  invented.
- Durable sync mirrors EvaluateAndSync's idempotent record/resolve/reserve
  primitives, but is driven by policy decisions (the shadow-verified source of
  truth) rather than raw thresholds, preserving forecast parity and UNKNOWN
  semantics.
- The synthetic OPERATIONS_CANARY type is excluded from automatic evaluation.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import psycopg

from src import settings
from src.fc27_alert_policy import (
    REAL_ALERT_TYPES,
    AlertDecisionType,
    FC27AlertDecision,
    FC27OperationsAlertPolicy,
    adapt_operations_snapshot_to_policy_input,
    fetch_provider_attempt_timing_evidence,
)
from src.fc27_operations_alerts import (
    CANARY_ALERT_TYPE,
    CANARY_SEVERITY,
    FC27AlertManager,
    build_operations_alert_marker,
)
from src.fc27_operations_status import (
    FC27OperationsStatusSnapshot,
    fetch_operations_status_snapshot,
)

logger = logging.getLogger(__name__)

_REAL_ALERT_TYPE_SET = frozenset(REAL_ALERT_TYPES)


@dataclass(frozen=True)
class FC27OperationsAlertEvaluatorConfig:
    """Runtime configuration for the gated production alert evaluator."""

    alerts_enabled: bool = False
    policy_enabled: bool = False
    evaluation_interval_seconds: int = 60
    destination_key: str = ""
    suppression_seconds: int = 1800

    @property
    def enabled(self) -> bool:
        """Evaluation runs only when both independent gates are enabled."""
        return bool(self.alerts_enabled and self.policy_enabled)

    @classmethod
    def from_env(cls, *, strict: bool = False) -> FC27OperationsAlertEvaluatorConfig:
        """Construct configuration from environment and settings helpers."""
        return cls(
            alerts_enabled=settings.is_fc27_operations_alerts_enabled(strict=strict),
            policy_enabled=settings.is_fc27_operations_alert_policy_enabled(strict=strict),
            evaluation_interval_seconds=(
                settings.get_fc27_operations_alert_evaluation_interval_seconds(strict=strict)
            ),
            destination_key=settings.get_fc27_operations_alert_destination(strict=strict),
            suppression_seconds=settings.get_fc27_operations_alert_suppression_seconds(
                strict=strict
            ),
        )


@dataclass
class FC27OperationsEvaluationCycleResult:
    """Sanitized outcome counts for one evaluation cycle."""

    skipped_reason: str | None = None
    fail_closed: bool = False
    decisions_count: int = 0
    unknown_count: int = 0
    suppressed_count: int = 0
    record_calls: int = 0
    resolve_calls: int = 0
    notifications_count: int = 0
    opened_count: int = 0
    resolved_count: int = 0
    reservations_made: int = 0


def _sync_decision_record(
    decision: FC27AlertDecision,
    alert_manager: Any,
    destination_key: str,
    result: FC27OperationsEvaluationCycleResult,
) -> None:
    result.record_calls += 1
    notif = alert_manager.record_alert(
        decision.alert_type,
        decision.component,
        decision.severity,
        decision.summary,
    )
    if not notif:
        return
    result.notifications_count += 1
    if getattr(notif, "is_new", False):
        result.opened_count += 1
        if destination_key:
            _, digest = build_operations_alert_marker(
                str(notif.alert_id),
                "OPEN",
                decision.alert_type,
                decision.component,
                destination_key,
            )
            reserved = alert_manager.reserve_alert_delivery(
                str(notif.alert_id), "OPEN", destination_key, digest
            )
            if reserved is not None:
                result.reservations_made += 1


def _sync_decision_resolve(
    decision: FC27AlertDecision,
    alert_manager: Any,
    destination_key: str,
    result: FC27OperationsEvaluationCycleResult,
) -> None:
    result.resolve_calls += 1
    resolution = alert_manager.resolve_alert(decision.alert_type, decision.component)
    if not getattr(resolution, "was_resolved", False):
        return
    result.resolved_count += 1
    alert_id = getattr(resolution, "alert_id", None)
    if alert_id and destination_key:
        _, digest = build_operations_alert_marker(
            str(alert_id),
            "RESOLVED",
            decision.alert_type,
            decision.component,
            destination_key,
        )
        reserved = alert_manager.reserve_alert_delivery(
            str(alert_id), "RESOLVED", destination_key, digest
        )
        if reserved is not None:
            result.reservations_made += 1


def sync_policy_decisions(
    decisions: Sequence[FC27AlertDecision],
    alert_manager: Any,
    destination_key: str = "",
) -> FC27OperationsEvaluationCycleResult:
    """Synchronize policy decisions into durable alert lifecycle records.

    OPEN/KEEP_OPEN decisions record (deduplicated by the manager/storage
    procedure); RESOLVE/REMAIN_RESOLVED decisions resolve idempotently.
    UNKNOWN and SUPPRESSED decisions perform no writes. Delivery reservations
    are created only on first OPEN and on actual resolution, making repeated
    cycles idempotent. The canary type can never be recorded or resolved here.
    """
    result = FC27OperationsEvaluationCycleResult(decisions_count=len(decisions))
    for decision in decisions:
        if decision.alert_type == CANARY_ALERT_TYPE or decision.alert_type not in _REAL_ALERT_TYPE_SET:
            continue
        if decision.severity == CANARY_SEVERITY:
            continue
        if decision.decision == AlertDecisionType.UNKNOWN:
            result.unknown_count += 1
            continue
        if decision.decision == AlertDecisionType.SUPPRESSED:
            result.suppressed_count += 1
            continue
        if decision.decision in (AlertDecisionType.OPEN, AlertDecisionType.KEEP_OPEN):
            _sync_decision_record(decision, alert_manager, destination_key, result)
        elif decision.decision in (AlertDecisionType.RESOLVE, AlertDecisionType.REMAIN_RESOLVED):
            _sync_decision_resolve(decision, alert_manager, destination_key, result)
    return result


@contextmanager
def _reader_connection(conn_or_uri: Any):
    if isinstance(conn_or_uri, str):
        with psycopg.connect(conn_or_uri) as conn:
            yield conn
    else:
        yield conn_or_uri


def run_operations_evaluation_cycle(
    config: FC27OperationsAlertEvaluatorConfig,
    *,
    reader_conn_or_uri: Any,
    writer_conn_or_uri: Any = None,
    policy: FC27OperationsAlertPolicy | None = None,
    alert_manager: Any = None,
    snapshot_fetcher: Callable[[Any], FC27OperationsStatusSnapshot] | None = None,
    provider_evidence_fetcher: Callable[[Any], Sequence[datetime] | None] | None = None,
) -> FC27OperationsEvaluationCycleResult:
    """Execute one bounded evaluation cycle.

    Fails closed (zero writes) when either enable gate is false, when the
    destination key is numeric, or when no reader connection is configured.
    Missing authoritative provider evidence marks the result fail-closed and
    leaves every affected decision UNKNOWN with no durable transition.
    """
    if not config.alerts_enabled:
        return FC27OperationsEvaluationCycleResult(skipped_reason="ALERTS_DISABLED")
    if not config.policy_enabled:
        return FC27OperationsEvaluationCycleResult(skipped_reason="POLICY_DISABLED")

    destination_key = (config.destination_key or "").strip()
    if destination_key.isdecimal():
        return FC27OperationsEvaluationCycleResult(
            skipped_reason="DESTINATION_KEY_MUST_BE_SYMBOLIC", fail_closed=True
        )
    if reader_conn_or_uri is None:
        return FC27OperationsEvaluationCycleResult(
            skipped_reason="READER_URI_UNAVAILABLE", fail_closed=True
        )

    effective_policy = policy or FC27OperationsAlertPolicy()
    with _reader_connection(reader_conn_or_uri) as conn:
        if snapshot_fetcher is not None:
            snapshot = snapshot_fetcher(conn)
        else:
            snapshot = fetch_operations_status_snapshot(conn)
        adapted = adapt_operations_snapshot_to_policy_input(snapshot, conn=conn)

        if provider_evidence_fetcher is not None:
            provider_attempts = provider_evidence_fetcher(conn)
        else:
            provider_attempts = fetch_provider_attempt_timing_evidence(conn, window_hours=24)

        manager = alert_manager
        if manager is None:
            manager = FC27AlertManager(
                writer_conn_or_uri,
                suppression_seconds=config.suppression_seconds,
                destination_key=destination_key,
            )
        active_alerts = manager.get_active_alerts()

        decisions = effective_policy.evaluate(
            snapshot=adapted,
            active_alerts=active_alerts,
            provider_attempts=provider_attempts,
        )

    result = sync_policy_decisions(decisions, manager, destination_key)
    if provider_attempts is None:
        result.fail_closed = True
    return result


async def run_operations_evaluation_cycle_async(
    cycle_fn: Callable[[], FC27OperationsEvaluationCycleResult],
    cycle_lock: asyncio.Lock,
) -> FC27OperationsEvaluationCycleResult | None:
    """Run one cycle under single-flight protection.

    Returns None without invoking the cycle when another evaluation is
    already in flight.
    """
    if cycle_lock.locked():
        return None
    async with cycle_lock:
        return await asyncio.to_thread(cycle_fn)


async def run_operations_alert_evaluator_loop(
    *,
    config: FC27OperationsAlertEvaluatorConfig,
    reader_conn_or_uri_factory: Callable[[], Any],
    writer_conn_or_uri_factory: Callable[[], Any],
    stop_event: asyncio.Event,
    ready_fn: Callable[[], bool] | None = None,
    policy: FC27OperationsAlertPolicy | None = None,
    alert_manager_factory: Callable[[], Any] | None = None,
    snapshot_fetcher: Callable[[Any], FC27OperationsStatusSnapshot] | None = None,
    provider_evidence_fetcher: Callable[[Any], Sequence[datetime] | None] | None = None,
) -> None:
    """Run recurring evaluation cycles until stop_event is set.

    Cycles are skipped until ready_fn reports runtime readiness (gateway
    connected and bot ready). Cycle failures are isolated: they are logged by
    sanitized error category and never terminate the loop or the bot.
    """
    if not config.enabled:
        logger.info("Operations alert evaluator is disabled; loop exiting.")
        return

    logger.info(
        "Starting operations alert evaluator loop (interval: %ds)",
        config.evaluation_interval_seconds,
    )
    cycle_lock = asyncio.Lock()

    while not stop_event.is_set():
        try:
            ready = True
            if ready_fn is not None:
                try:
                    ready = bool(ready_fn())
                except Exception:  # noqa: BLE001 - readiness probe failure fails closed
                    ready = False
            if not ready:
                logger.debug("Operations alert evaluator waiting for runtime readiness")
            else:

                def _cycle() -> FC27OperationsEvaluationCycleResult:
                    manager = alert_manager_factory() if alert_manager_factory else None
                    return run_operations_evaluation_cycle(
                        config,
                        reader_conn_or_uri=reader_conn_or_uri_factory(),
                        writer_conn_or_uri=writer_conn_or_uri_factory(),
                        policy=policy,
                        alert_manager=manager,
                        snapshot_fetcher=snapshot_fetcher,
                        provider_evidence_fetcher=provider_evidence_fetcher,
                    )

                cycle_result = await run_operations_evaluation_cycle_async(_cycle, cycle_lock)
                if cycle_result is None:
                    logger.warning("Operations alert evaluation overlap skipped (single-flight)")
                elif cycle_result.skipped_reason:
                    logger.info(
                        "Operations alert evaluation cycle skipped reason=%s",
                        cycle_result.skipped_reason,
                    )
                else:
                    logger.info(
                        "Operations alert evaluation cycle: decisions=%d unknown=%d "
                        "records=%d resolves=%d reservations=%d fail_closed=%s",
                        cycle_result.decisions_count,
                        cycle_result.unknown_count,
                        cycle_result.record_calls,
                        cycle_result.resolve_calls,
                        cycle_result.reservations_made,
                        str(cycle_result.fail_closed).lower(),
                    )
        except asyncio.CancelledError:
            break
        except Exception as exc:  # noqa: BLE001 - failure isolation: never crash the bot
            logger.warning(
                "Operations alert evaluation cycle failed error_category=%s",
                type(exc).__name__,
            )

        try:
            await asyncio.wait_for(
                stop_event.wait(), timeout=float(config.evaluation_interval_seconds)
            )
        except TimeoutError:
            pass
        except asyncio.CancelledError:
            break

    logger.info("Operations alert evaluator loop stopped.")


__all__ = [
    "FC27OperationsAlertEvaluatorConfig",
    "FC27OperationsEvaluationCycleResult",
    "run_operations_alert_evaluator_loop",
    "run_operations_evaluation_cycle",
    "run_operations_evaluation_cycle_async",
    "sync_policy_decisions",
]
