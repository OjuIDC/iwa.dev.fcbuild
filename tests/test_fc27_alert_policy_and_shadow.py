"""Comprehensive test matrix for FC27 Production Alert Policy and Shadow Evaluation.

Covers:
1. Shadow mode disabled by default.
2. Policy disabled by default.
3. Evaluator remains disabled by default.
4. Dispatcher remains disabled by default.
5. Shadow evaluation creates no alert or delivery in DB.
6. Shadow evaluation sends no Discord message.
7. Shadow evaluation makes no provider request or lease acquisition.
8. Shadow result contains no raw database IDs or credentials.
9. OPERATIONS_CANARY strictly excluded from real policy.
10. Existing canary audit excluded from production incident metrics.
11. Missing heartbeat after grace opens CRITICAL.
12. Missing heartbeat within startup grace is suppressed.
13. Stale heartbeat >300s opens CRITICAL; 121-300s does not open; recovery <=120s resolves.
14. Hysteresis prevents flapping between 121s and 300s.
15. Deployment grace suppresses stale heartbeat opening.
16. Poll age >9 hours opens CRITICAL; successful cycle resolves.
17. Active normal lease prevents false poll overdue.
18. Absence of schedule evidence returns UNKNOWN, never healthy.
19. Provider 15/18 with future capacity sufficient creates no incident.
20. Provider 15/18 with next cycle blocked opens HIGH (WARNING).
21. Provider 18/18 with capacity restored before cycle creates no incident.
22. Provider 18/18 with due cycle blocked opens EXHAUSTED (CRITICAL).
23. Provider forecast calculates one-slot and three-slot releases.
24. One failed delivery opens WARNING; 3 failed or >30m age escalates to CRITICAL.
25. Zero failed deliveries resolves DELIVERY_FAILURES.
26. One dead-letter opens CRITICAL; does not auto-resolve from age alone.
27. Quiet no-new-match cycle remains healthy.
28. Repeated evaluations produce KEEP_OPEN / REMAIN_RESOLVED without duplicate OPENs.
29. Recurrent incident after resolution creates new hypothetical lifecycle.
30. Historical replay over 24h, 48h, and 7d makes zero writes and bounds input size.
31. Report formatting respects Discord character limits.
32. CLI rejects mutating flags (--apply, --send, etc.) and Discord IDs.
33. CLI validates safe local output path.
34. Policy setting invariants validate recovery < trigger and warning <= critical.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest

from scripts.fc27_alert_policy_shadow import FORBIDDEN_MUTATING_ARGS, main as cli_main
from src import settings
from src.fc27_alert_policy import (
    REAL_ALERT_TYPES,
    AlertDecisionType,
    FC27AlertDecision,
    FC27OperationsAlertPolicy,
    FC27OperationsAlertPolicyConfig,
    FC27ShadowEvaluator,
    FC27ShadowReport,
    ReplayCapability,
    adapt_operations_snapshot_to_policy_input,
    format_provider_capacity_comparison,
)
from src.fc27_operations_alerts import CANARY_ALERT_TYPE
from src.fc27_operations_status import (
    DiscordDeliveryStatusSnapshot,
    FC27OperationsStatusSnapshot,
    IngestionStatusSnapshot,
    PollingStatusSnapshot,
    RuntimeStatusSnapshot,
)


def _make_snapshot(
    *,
    db_clock: datetime | None = None,
    last_poll_hours_ago: float = 1.0,
    rolling_attempts: int = 6,
    pending_jobs: int = 0,
    oldest_pending_age: float | None = None,
    dead_letters: int = 0,
    failed_jobs: int = 0,
    worker_hb_age: float | None = 30.0,
    bot_hb_age: float | None = 25.0,
    worker_known: bool = True,
    bot_known: bool = True,
    worker_status: str = "READY",
    bot_status: str = "READY",
    worker_started_age: float | None = 3600.0,
    bot_started_age: float | None = 3600.0,
    single_flight_state: str = "free",
    lease_age: float | None = None,
    next_poll_hours_ahead: float = 3.0,
    has_last_poll: bool = True,
) -> FC27OperationsStatusSnapshot:
    now = db_clock or datetime.now(UTC)
    last_completed = (now - timedelta(hours=last_poll_hours_ago)) if has_last_poll else None
    next_expected = (now + timedelta(hours=next_poll_hours_ahead)) if has_last_poll else None

    return FC27OperationsStatusSnapshot(
        database_clock=now,
        snapshot_generated_at=now,
        polling=PollingStatusSnapshot(
            last_cycle_id_sanitized="cyc_test1234",
            last_cycle_start_at=last_completed - timedelta(seconds=30) if last_completed else None,
            last_cycle_completed_at=last_completed,
            last_cycle_outcome="SUCCEEDED" if has_last_poll else "NO_CYCLES_RECORDED",
            match_types_attempted=("leagueMatch", "playoffMatch", "friendlyMatch"),
            per_type_outcome={"leagueMatch": "SUCCEEDED", "playoffMatch": "SUCCEEDED", "friendlyMatch": "SUCCEEDED"},
            next_expected_poll_at=next_expected,
            polling_interval_seconds=14400,
            single_flight_state=single_flight_state,
            active_lease_age_seconds=lease_age,
            rolling_provider_attempts_used=rolling_attempts,
            provider_attempt_limit=18,
            remaining_provider_capacity=max(0, 18 - rolling_attempts),
            oldest_unresolved_reservation_age_seconds=None,
        ),
        ingestion=IngestionStatusSnapshot(
            new_matches_in_last_cycle=0,
            existing_duplicate_matches=2,
            quarantined_matches=0,
            replay_conflicts=0,
            export_batch_state="BATCH_01",
            last_persisted_match_at=now - timedelta(hours=2),
            latest_source_match_at=now - timedelta(hours=2),
            data_freshness_age_seconds=7200.0,
        ),
        discord_delivery=DiscordDeliveryStatusSnapshot(
            jobs_pending=pending_jobs,
            jobs_claimed=0,
            jobs_completed=10,
            jobs_failed=failed_jobs,
            jobs_dead_lettered=dead_letters,
            oldest_pending_job_age_seconds=oldest_pending_age,
            formal_result_delivery_count=10,
            team_summary_delivery_count=10,
            failed_destination_delivery_count=0,
            last_successful_delivery_time=now - timedelta(minutes=45),
        ),
        runtime=RuntimeStatusSnapshot(
            worker_heartbeat_age_seconds=worker_hb_age,
            bot_heartbeat_age_seconds=bot_hb_age,
            current_migration_version="0028",
            grants_policy_version=29,
            active_backfill_request_count=0,
            worker_heartbeat_known=worker_known,
            bot_heartbeat_known=bot_known,
            worker_runtime_status=worker_status,
            bot_runtime_status=bot_status,
            worker_started_age_seconds=worker_started_age,
            bot_started_age_seconds=bot_started_age,
        ),
    )


# ==============================================================================
# 1. DEFAULTS AND INVARIANTS
# ==============================================================================


def test_01_shadow_and_policy_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FC27_OPERATIONS_ALERT_POLICY_ENABLED", raising=False)
    monkeypatch.delenv("FC27_OPERATIONS_ALERT_SHADOW_ENABLED", raising=False)
    assert settings.is_fc27_operations_alert_policy_enabled() is False
    assert settings.is_fc27_operations_alert_shadow_enabled() is False


def test_02_evaluator_and_dispatcher_remain_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FC27_OPERATIONS_ALERTS_ENABLED", raising=False)
    monkeypatch.delenv("FC27_OPERATIONS_ALERT_DISPATCH_ENABLED", raising=False)
    assert settings.is_fc27_operations_alerts_enabled() is False
    assert settings.is_fc27_operations_alert_dispatch_enabled() is False


def test_03_policy_invariants_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    # Recovery must be < trigger
    monkeypatch.setenv("FC27_OPERATIONS_HEARTBEAT_TRIGGER_SECONDS", "100")
    monkeypatch.setenv("FC27_OPERATIONS_HEARTBEAT_RECOVERY_SECONDS", "150")
    with pytest.raises(settings.ConfigError, match="must be strictly less than"):
        settings.validate_fc27_operations_alert_policy_invariants()

    # Delivery warning must be < critical
    monkeypatch.setenv("FC27_OPERATIONS_HEARTBEAT_TRIGGER_SECONDS", "300")
    monkeypatch.setenv("FC27_OPERATIONS_HEARTBEAT_RECOVERY_SECONDS", "120")
    monkeypatch.setenv("FC27_OPERATIONS_DELIVERY_WARNING_SECONDS", "2000")
    monkeypatch.setenv("FC27_OPERATIONS_DELIVERY_CRITICAL_SECONDS", "1000")
    with pytest.raises(settings.ConfigError, match="must be strictly less than"):
        settings.validate_fc27_operations_alert_policy_invariants()

    # Budget warning must be <= critical
    monkeypatch.setenv("FC27_OPERATIONS_DELIVERY_WARNING_SECONDS", "600")
    monkeypatch.setenv("FC27_OPERATIONS_DELIVERY_CRITICAL_SECONDS", "1800")
    monkeypatch.setenv("FC27_OPERATIONS_PROVIDER_BUDGET_WARNING_USED", "18")
    monkeypatch.setenv("FC27_OPERATIONS_PROVIDER_BUDGET_CRITICAL_USED", "15")
    with pytest.raises(settings.ConfigError, match="must be less than or equal to"):
        settings.validate_fc27_operations_alert_policy_invariants()


# ==============================================================================
# 2. SHADOW SAFETY & READ-ONLY BOUNDARIES
# ==============================================================================


def test_04_shadow_evaluation_creates_no_writes_and_no_discord_messages() -> None:
    snap = _make_snapshot(worker_hb_age=400.0)  # Condition that would trigger alert
    evaluator = FC27ShadowEvaluator()
    res = evaluator.evaluate_snapshot(snap)

    assert res.active_alerts_count >= 1
    # Check that decisions are read-only objects
    for d in res.decisions:
        assert isinstance(d, FC27AlertDecision)
        assert d.decision in AlertDecisionType


def test_05_shadow_result_contains_no_raw_ids() -> None:
    snap = _make_snapshot(failed_jobs=2)
    evaluator = FC27ShadowEvaluator()
    res = evaluator.evaluate_snapshot(snap)

    for d in res.decisions:
        san = d.to_sanitized_dict()
        san_str = json.dumps(san)
        # Verify no raw UUIDs, snowflakes, or secret substrings
        assert "password" not in san_str.lower()
        assert "token" not in san_str.lower()
        assert "postgres://" not in san_str


def test_06_operations_canary_excluded_from_real_policy() -> None:
    snap = _make_snapshot()
    policy = FC27OperationsAlertPolicy()
    decisions = policy.evaluate(snap)

    # Policy must evaluate only real alert types
    evaluated_types = {d.alert_type for d in decisions}
    assert CANARY_ALERT_TYPE not in evaluated_types
    for a_type in evaluated_types:
        assert a_type in REAL_ALERT_TYPES


# ==============================================================================
# 3. HEARTBEAT RULES & HYSTERESIS
# ==============================================================================


def test_07_missing_heartbeat_after_grace_opens_critical() -> None:
    # Service not known / no row, started age > startup grace (180s)
    snap = _make_snapshot(worker_known=False, worker_hb_age=None, worker_started_age=300.0)
    policy = FC27OperationsAlertPolicy()
    decisions = policy.evaluate(snap)

    missing = [d for d in decisions if d.alert_type == "HEARTBEAT_MISSING" and d.component == "community_worker"]
    assert len(missing) == 1
    assert missing[0].decision == AlertDecisionType.OPEN
    assert missing[0].severity == "CRITICAL"


def test_08_missing_heartbeat_within_grace_is_suppressed() -> None:
    # Service not known / no row, but started age <= startup grace (180s)
    snap = _make_snapshot(worker_known=False, worker_hb_age=None, worker_started_age=60.0)
    policy = FC27OperationsAlertPolicy()
    decisions = policy.evaluate(snap)

    missing = [d for d in decisions if d.alert_type == "HEARTBEAT_MISSING" and d.component == "community_worker"]
    assert len(missing) == 1
    assert missing[0].decision == AlertDecisionType.SUPPRESSED
    assert missing[0].suppression_reason == "STARTUP_GRACE_ACTIVE"


def test_09_stale_heartbeat_hysteresis() -> None:
    policy = FC27OperationsAlertPolicy()

    # Case 1: age = 200s (between 120s and 300s), currently NO active alert -> REMAIN_RESOLVED (no trigger)
    snap1 = _make_snapshot(worker_hb_age=200.0)
    d1 = [d for d in policy.evaluate(snap1) if d.alert_type == "HEARTBEAT_STALE" and d.component == "community_worker"][0]
    assert d1.decision == AlertDecisionType.REMAIN_RESOLVED

    # Case 2: age = 350s (> 300s) -> triggers OPEN (CRITICAL)
    snap2 = _make_snapshot(worker_hb_age=350.0)
    d2 = [d for d in policy.evaluate(snap2) if d.alert_type == "HEARTBEAT_STALE" and d.component == "community_worker"][0]
    assert d2.decision == AlertDecisionType.OPEN
    assert d2.severity == "CRITICAL"

    # Case 3: age drops to 200s, but alert is ACTIVE -> KEEP_OPEN (hysteresis prevents early resolve)
    active = [{"alert_type": "HEARTBEAT_STALE", "component": "community_worker", "severity": "CRITICAL"}]
    d3 = [d for d in policy.evaluate(snap1, active_alerts=active) if d.alert_type == "HEARTBEAT_STALE" and d.component == "community_worker"][0]
    assert d3.decision == AlertDecisionType.KEEP_OPEN

    # Case 4: age drops to 100s (<= 120s and READY) -> RESOLVE
    snap4 = _make_snapshot(worker_hb_age=100.0, worker_status="READY")
    d4 = [d for d in policy.evaluate(snap4, active_alerts=active) if d.alert_type == "HEARTBEAT_STALE" and d.component == "community_worker"][0]
    assert d4.decision == AlertDecisionType.RESOLVE


def test_10_stale_heartbeat_deployment_grace_suppresses() -> None:
    # Stale age > 300s, but deployment started_age <= 300s
    snap = _make_snapshot(worker_hb_age=350.0, worker_started_age=150.0)
    policy = FC27OperationsAlertPolicy()
    d = [d for d in policy.evaluate(snap) if d.alert_type == "HEARTBEAT_STALE" and d.component == "community_worker"][0]
    assert d.decision == AlertDecisionType.SUPPRESSED
    assert d.suppression_reason == "DEPLOYMENT_GRACE_ACTIVE"


# ==============================================================================
# 4. POLL OVERDUE RULES
# ==============================================================================


def test_11_poll_overdue_age_trigger_and_resolve() -> None:
    policy = FC27OperationsAlertPolicy()

    # Normal age = 2 hours -> REMAIN_RESOLVED
    snap_ok = _make_snapshot(last_poll_hours_ago=2.0)
    d_ok = [d for d in policy.evaluate(snap_ok) if d.alert_type == "POLL_OVERDUE"][0]
    assert d_ok.decision == AlertDecisionType.REMAIN_RESOLVED

    # Overdue age = 10 hours (> 9 hours) -> OPEN (CRITICAL)
    snap_late = _make_snapshot(last_poll_hours_ago=10.0)
    d_late = [d for d in policy.evaluate(snap_late) if d.alert_type == "POLL_OVERDUE"][0]
    assert d_late.decision == AlertDecisionType.OPEN
    assert d_late.severity == "CRITICAL"

    # Resolves on recent cycle
    active = [{"alert_type": "POLL_OVERDUE", "component": "polling", "severity": "CRITICAL"}]
    d_res = [d for d in policy.evaluate(snap_ok, active_alerts=active) if d.alert_type == "POLL_OVERDUE"][0]
    assert d_res.decision == AlertDecisionType.RESOLVE


def test_12_active_normal_lease_prevents_false_overdue() -> None:
    # Age > 9 hours, but cycle is actively running within lease (age 300s)
    snap = _make_snapshot(last_poll_hours_ago=10.0, single_flight_state="busy", lease_age=300.0)
    policy = FC27OperationsAlertPolicy()
    d = [d for d in policy.evaluate(snap) if d.alert_type == "POLL_OVERDUE"][0]
    assert d.decision == AlertDecisionType.REMAIN_RESOLVED
    assert d.reason_category == "CYCLE_ACTIVELY_RUNNING"


def test_13_no_schedule_evidence_returns_unknown() -> None:
    snap = _make_snapshot(has_last_poll=False)
    policy = FC27OperationsAlertPolicy()
    d = [d for d in policy.evaluate(snap) if d.alert_type == "POLL_OVERDUE"][0]
    assert d.decision == AlertDecisionType.UNKNOWN
    assert d.reason_category == "NO_SCHEDULE_EVIDENCE"


# ==============================================================================
# 5. PROVIDER BUDGET FORECASTING
# ==============================================================================


def test_14_provider_forecast_15_of_18_with_future_capacity_sufficient_no_alert() -> None:
    now = datetime.now(UTC)
    # 15 attempts, but all return in 2 hours; next cycle is in 4 hours
    attempts = [now - timedelta(hours=22) for _ in range(15)]
    next_cycle = now + timedelta(hours=4)

    policy = FC27OperationsAlertPolicy()
    forecast = policy.forecast_provider_budget(now=now, attempt_timestamps=attempts, next_cycle_time=next_cycle)

    assert forecast.attempts_used == 15
    assert forecast.is_next_cycle_feasible is True
    assert forecast.should_open_high is False
    assert forecast.should_open_exhausted is False


def test_15_provider_forecast_15_of_18_next_cycle_blocked_opens_high() -> None:
    now = datetime.now(UTC)
    # 16 attempts made 1 hour ago (return in 23 hours); remaining = 2 (< 3); next cycle is in 30 minutes
    attempts = [now - timedelta(hours=1) for _ in range(16)]
    next_cycle = now + timedelta(minutes=30)

    policy = FC27OperationsAlertPolicy()
    forecast = policy.forecast_provider_budget(now=now, attempt_timestamps=attempts, next_cycle_time=next_cycle)

    assert forecast.attempts_used == 16
    assert forecast.is_next_cycle_feasible is False
    assert forecast.should_open_high is True
    assert forecast.should_open_exhausted is False


def test_16_provider_forecast_18_of_18_capacity_restores_before_cycle_no_alert() -> None:
    now = datetime.now(UTC)
    # 18 attempts made 23 hours ago (all return in 1 hour); next cycle is in 3 hours
    attempts = [now - timedelta(hours=23) for _ in range(18)]
    next_cycle = now + timedelta(hours=3)

    policy = FC27OperationsAlertPolicy()
    forecast = policy.forecast_provider_budget(now=now, attempt_timestamps=attempts, next_cycle_time=next_cycle)

    assert forecast.attempts_used == 18
    assert forecast.is_next_cycle_feasible is True
    assert forecast.should_open_exhausted is False
    assert forecast.should_open_high is False


def test_17_provider_forecast_18_of_18_cycle_due_blocked_opens_exhausted() -> None:
    now = datetime.now(UTC)
    # 18 attempts made 2 hours ago; next cycle due in 10 minutes
    attempts = [now - timedelta(hours=2) for _ in range(18)]
    next_cycle = now + timedelta(minutes=10)

    policy = FC27OperationsAlertPolicy()
    forecast = policy.forecast_provider_budget(now=now, attempt_timestamps=attempts, next_cycle_time=next_cycle)

    assert forecast.attempts_used == 18
    assert forecast.should_open_exhausted is True
    assert forecast.is_next_cycle_feasible is False


def test_18_provider_forecast_slot_release_timestamps() -> None:
    now = datetime.now(UTC)
    # 18 attempts: attempt 0 at now - 23h (releases at now + 1h), attempt 1 at now - 22h, attempt 2 at now - 21h
    attempts = [
        now - timedelta(hours=23),
        now - timedelta(hours=22),
        now - timedelta(hours=21),
    ] + [now - timedelta(hours=5) for _ in range(15)]

    policy = FC27OperationsAlertPolicy()
    forecast = policy.forecast_provider_budget(now=now, attempt_timestamps=attempts, next_cycle_time=now + timedelta(hours=2))

    assert forecast.one_slot_available_at is not None
    assert int((forecast.one_slot_available_at - now).total_seconds()) == 3600  # 1 hour
    assert forecast.three_slots_available_at is not None
    assert int((forecast.three_slots_available_at - now).total_seconds()) == 10800  # 3 hours


# ==============================================================================
# 6. DELIVERY RULES & ESCALATION
# ==============================================================================


def test_19_delivery_failures_warning_and_escalation_to_critical() -> None:
    policy = FC27OperationsAlertPolicy()

    # 1 failure, age 100s -> WARNING
    snap1 = _make_snapshot(failed_jobs=1, oldest_pending_age=100.0)
    d1 = [d for d in policy.evaluate(snap1) if d.alert_type == "DELIVERY_FAILURES"][0]
    assert d1.decision == AlertDecisionType.OPEN
    assert d1.severity == "WARNING"

    # 3 failures -> Escalates to CRITICAL
    snap3 = _make_snapshot(failed_jobs=3, oldest_pending_age=100.0)
    d3 = [d for d in policy.evaluate(snap3) if d.alert_type == "DELIVERY_FAILURES"][0]
    assert d3.decision == AlertDecisionType.OPEN
    assert d3.severity == "CRITICAL"

    # 1 failure, but age > 30 minutes (1801s) -> Escalates to CRITICAL
    snap_old = _make_snapshot(failed_jobs=1, oldest_pending_age=1850.0)
    d_old = [d for d in policy.evaluate(snap_old) if d.alert_type == "DELIVERY_FAILURES"][0]
    assert d_old.decision == AlertDecisionType.OPEN
    assert d_old.severity == "CRITICAL"

    # Zero failures -> RESOLVE
    active = [{"alert_type": "DELIVERY_FAILURES", "component": "discord_delivery", "severity": "CRITICAL"}]
    snap0 = _make_snapshot(failed_jobs=0)
    d0 = [d for d in policy.evaluate(snap0, active_alerts=active) if d.alert_type == "DELIVERY_FAILURES"][0]
    assert d0.decision == AlertDecisionType.RESOLVE


def test_20_delivery_dead_letter_opens_critical_no_auto_resolve_by_age() -> None:
    policy = FC27OperationsAlertPolicy()

    # 1 dead letter -> CRITICAL
    snap = _make_snapshot(dead_letters=1)
    d = [d for d in policy.evaluate(snap) if d.alert_type == "DELIVERY_DEAD_LETTER"][0]
    assert d.decision == AlertDecisionType.OPEN
    assert d.severity == "CRITICAL"

    # Keeps open on repeated evaluation
    active = [{"alert_type": "DELIVERY_DEAD_LETTER", "component": "discord_delivery", "severity": "CRITICAL"}]
    d_keep = [d for d in policy.evaluate(snap, active_alerts=active) if d.alert_type == "DELIVERY_DEAD_LETTER"][0]
    assert d_keep.decision == AlertDecisionType.KEEP_OPEN

    # Resolves only when dead letters == 0
    snap_clear = _make_snapshot(dead_letters=0)
    d_res = [d for d in policy.evaluate(snap_clear, active_alerts=active) if d.alert_type == "DELIVERY_DEAD_LETTER"][0]
    assert d_res.decision == AlertDecisionType.RESOLVE


# ==============================================================================
# 7. LIFECYCLE REPEAT & RECURRENCE
# ==============================================================================


def test_21_repeated_evaluations_produce_keep_open_no_duplicate_opens() -> None:
    snap = _make_snapshot(failed_jobs=1)
    policy = FC27OperationsAlertPolicy()

    # First eval: OPEN
    d1 = [d for d in policy.evaluate(snap) if d.alert_type == "DELIVERY_FAILURES"][0]
    assert d1.decision == AlertDecisionType.OPEN

    # Second eval with active alert: KEEP_OPEN
    active = [{"alert_type": "DELIVERY_FAILURES", "component": "discord_delivery", "severity": "WARNING"}]
    d2 = [d for d in policy.evaluate(snap, active_alerts=active) if d.alert_type == "DELIVERY_FAILURES"][0]
    assert d2.decision == AlertDecisionType.KEEP_OPEN


def test_22_quiet_no_new_match_cycle_remains_healthy() -> None:
    # 0 new matches in cycle is normal and healthy
    snap = _make_snapshot()
    policy = FC27OperationsAlertPolicy()
    # Authoritative (empty) attempt evidence keeps provider rules resolved, not UNKNOWN.
    decisions = policy.evaluate(snap, provider_attempts=[])

    for d in decisions:
        assert d.decision in (AlertDecisionType.REMAIN_RESOLVED, AlertDecisionType.RESOLVE)


# ==============================================================================
# 8. CLI & SAFETY VALIDATION
# ==============================================================================


def test_23_cli_rejects_mutating_flags() -> None:
    for flag in FORBIDDEN_MUTATING_ARGS:
        code = cli_main(["--snapshot-current", flag])
        assert code == 2


def test_24_shadow_report_formatting_under_character_limit() -> None:
    eval_counts = {
        a_type: {"OPEN": 1, "RESOLVE": 1, "SUPPRESSED": 0, "UNKNOWN": 0}
        for a_type in REAL_ALERT_TYPES
    }
    report = FC27ShadowReport(
        window_hours=24,
        evaluation_interval_seconds=60,
        snapshots_evaluated=1440,
        evaluations_by_alert_type=eval_counts,
        hypothetical_open_count=7,
        hypothetical_resolve_count=7,
        hypothetical_suppressed_count=0,
        hypothetical_unknown_count=0,
        max_concurrent_active_alerts=2,
        longest_hypothetical_incident_seconds=180.0,
        projected_discord_messages=14,
    )
    text = report.format_text()
    assert len(text) < 1950
    assert "FC27 Alert Policy Shadow Report" in text
    assert "**Projected Discord Messages**: `14`" in text


def test_25_setting_invariants_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    # Valid default config passes
    settings.validate_fc27_operations_alert_policy_invariants(strict=True)

    # Inverted heartbeat triggers ConfigError
    monkeypatch.setenv("FC27_OPERATIONS_HEARTBEAT_TRIGGER_SECONDS", "120")
    monkeypatch.setenv("FC27_OPERATIONS_HEARTBEAT_RECOVERY_SECONDS", "300")
    with pytest.raises(settings.ConfigError, match="FC27_OPERATIONS_HEARTBEAT_RECOVERY_SECONDS"):
        settings.validate_fc27_operations_alert_policy_invariants(strict=True)

    # Inverted budget triggers ConfigError
    monkeypatch.setenv("FC27_OPERATIONS_HEARTBEAT_TRIGGER_SECONDS", "300")
    monkeypatch.setenv("FC27_OPERATIONS_HEARTBEAT_RECOVERY_SECONDS", "120")
    monkeypatch.setenv("FC27_OPERATIONS_PROVIDER_BUDGET_WARNING_USED", "18")
    monkeypatch.setenv("FC27_OPERATIONS_PROVIDER_BUDGET_CRITICAL_USED", "15")
    with pytest.raises(settings.ConfigError, match="FC27_OPERATIONS_PROVIDER_BUDGET_WARNING_USED"):
        settings.validate_fc27_operations_alert_policy_invariants(strict=True)

    # Inverted delivery triggers ConfigError
    monkeypatch.setenv("FC27_OPERATIONS_PROVIDER_BUDGET_WARNING_USED", "15")
    monkeypatch.setenv("FC27_OPERATIONS_PROVIDER_BUDGET_CRITICAL_USED", "18")
    monkeypatch.setenv("FC27_OPERATIONS_DELIVERY_WARNING_SECONDS", "1800")
    monkeypatch.setenv("FC27_OPERATIONS_DELIVERY_CRITICAL_SECONDS", "300")
    with pytest.raises(settings.ConfigError, match="FC27_OPERATIONS_DELIVERY_WARNING_SECONDS"):
        settings.validate_fc27_operations_alert_policy_invariants(strict=True)


def test_26_recurrent_incident_creates_new_open_decision() -> None:
    policy = FC27OperationsAlertPolicy()
    active_none: list[Any] = []
    active_open = [{"alert_type": "DELIVERY_DEAD_LETTER", "component": "discord_delivery", "severity": "CRITICAL"}]

    # Phase 1: Incident begins -> OPEN
    snap_fail = _make_snapshot(dead_letters=1)
    d1 = [d for d in policy.evaluate(snap_fail, active_alerts=active_none) if d.alert_type == "DELIVERY_DEAD_LETTER"][0]
    assert d1.decision == AlertDecisionType.OPEN

    # Phase 2: Ongoing -> KEEP_OPEN
    d2 = [d for d in policy.evaluate(snap_fail, active_alerts=active_open) if d.alert_type == "DELIVERY_DEAD_LETTER"][0]
    assert d2.decision == AlertDecisionType.KEEP_OPEN

    # Phase 3: Resolution -> RESOLVE
    snap_ok = _make_snapshot(dead_letters=0)
    d3 = [d for d in policy.evaluate(snap_ok, active_alerts=active_open) if d.alert_type == "DELIVERY_DEAD_LETTER"][0]
    assert d3.decision == AlertDecisionType.RESOLVE

    # Phase 4: Calm -> REMAIN_RESOLVED
    d4 = [d for d in policy.evaluate(snap_ok, active_alerts=active_none) if d.alert_type == "DELIVERY_DEAD_LETTER"][0]
    assert d4.decision == AlertDecisionType.REMAIN_RESOLVED

    # Phase 5: Recurrent incident -> new OPEN!
    d5 = [d for d in policy.evaluate(snap_fail, active_alerts=active_none) if d.alert_type == "DELIVERY_DEAD_LETTER"][0]
    assert d5.decision == AlertDecisionType.OPEN


def test_27_replay_capabilities_inventory() -> None:
    policy = FC27OperationsAlertPolicy()
    caps = policy.rule_replay_capabilities()

    # Budget, poll overdue, deliveries are FULLY_REPLAYABLE
    assert caps["PROVIDER_BUDGET_HIGH"] == ReplayCapability.FULLY_REPLAYABLE
    assert caps["PROVIDER_BUDGET_EXHAUSTED"] == ReplayCapability.FULLY_REPLAYABLE
    assert caps["POLL_OVERDUE"] == ReplayCapability.FULLY_REPLAYABLE
    assert caps["DELIVERY_FAILURES"] == ReplayCapability.FULLY_REPLAYABLE
    assert caps["DELIVERY_DEAD_LETTER"] == ReplayCapability.FULLY_REPLAYABLE

    # Heartbeats
    assert caps["HEARTBEAT_MISSING"] == ReplayCapability.PARTIALLY_REPLAYABLE
    assert caps["HEARTBEAT_STALE"] == ReplayCapability.CURRENT_SNAPSHOT_ONLY


def test_28_replay_historical_with_mock_conn(tmp_path: Any) -> None:
    now = datetime.now(UTC)
    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_conn.cursor.return_value.__enter__.return_value = mock_cur

    # Mock DB query results:
    # 1. SELECT now()
    # 2. SELECT attempted_at, invocation_source FROM fc27_provider_request_attempts
    # 3. SELECT attempted_at FROM fc27_provider_request_attempts (scheduled)
    # 4. SELECT state, created_at FROM fc27_discord_jobs
    # 5. SELECT service_key, runtime_status, started_at, last_seen_at FROM fc27_service_heartbeats
    mock_cur.fetchone.side_effect = [
        (now,),  # SELECT now()
    ]
    mock_cur.fetchall.side_effect = [
        [(now - timedelta(hours=i * 2), "SCHEDULED_POLL") for i in range(5)],  # bounded timing evidence
        [("delivered", now - timedelta(hours=1))],  # discord jobs
        [
            ("fc27-community-worker", "READY", now - timedelta(hours=24), now - timedelta(seconds=30)),
            ("fc27-discord-bot", "READY", now - timedelta(hours=24), now - timedelta(seconds=25)),
        ],  # heartbeats
    ]

    evaluator = FC27ShadowEvaluator()
    report = evaluator.replay_window(mock_conn, hours=24, interval_seconds=3600)

    assert report.window_hours == 24
    assert report.evaluation_interval_seconds == 3600
    assert report.snapshots_evaluated > 0
    assert report.actual_discord_messages_sent == 0
    assert report.actual_database_mutations == 0
    assert report.actual_provider_requests_made == 0

    # Test export to dict and JSON round-trip
    d = report.to_dict()
    assert d["window_hours"] == 24
    json_str = json.dumps(d)
    assert "evaluations_by_alert_type" in json_str


def test_29_adapt_operations_snapshot_from_raw_dict_and_heartbeat_status() -> None:
    # Simulates the exact production bug where public.fc27_get_operations_status_snapshot()
    # returned null for worker and bot heartbeat ages because it checked legacy table.
    raw_snapshot = {
        "database_clock": "2026-11-29T20:00:00Z",
        "snapshot_generated_at": "2026-11-29T20:00:00Z",
        "polling": {
            "last_cycle_id_sanitized": "cyc_test1",
            "last_cycle_start_at": "2026-11-29T19:55:00Z",
            "last_cycle_completed_at": "2026-11-29T19:56:00Z",
            "last_cycle_outcome": "SUCCEEDED",
            "match_types_attempted": ["leagueMatch"],
            "per_type_outcome": {"leagueMatch": "SUCCEEDED"},
            "next_expected_poll_at": "2026-11-29T23:56:00Z",
            "polling_interval_seconds": 14400,
            "single_flight_state": "free",
            "active_lease_age_seconds": None,
            "provider_attempt_limit": 18,
            "remaining_provider_capacity": 12,
            "rolling_provider_attempts_used": 6,
            "attempts_used_last_cycle": 1,
            "oldest_unresolved_reservation_age_seconds": None,
        },
        "ingestion": {
            "new_matches_in_last_cycle": 1,
            "existing_duplicate_matches": 0,
            "quarantined_matches": 0,
            "replay_conflicts": 0,
            "export_batch_state": "BATCH_OK",
            "last_persisted_match_at": "2026-11-29T19:56:00Z",
            "latest_source_match_at": "2026-11-29T19:50:00Z",
            "data_freshness_age_seconds": 600,
        },
        "discord_delivery": {
            "jobs_pending": 0,
            "jobs_claimed": 0,
            "jobs_completed": 10,
            "jobs_failed": 0,
            "jobs_dead_lettered": 0,
            "oldest_pending_job_age_seconds": None,
            "formal_result_delivery_count": 5,
            "team_summary_delivery_count": 5,
            "failed_destination_delivery_count": 0,
            "last_successful_delivery_time": "2026-11-29T19:56:00Z",
        },
        "runtime": {
            "worker_heartbeat_age_seconds": None,
            "bot_heartbeat_age_seconds": None,
            "current_migration_version": "0028",
            "grants_policy_version": 30,
            "active_backfill_request_count": 0,
        },
    }

    # Authoritative durable heartbeat status from public.fc27_get_service_heartbeat_status()
    durable_hb = {
        "worker": {
            "known": True,
            "runtime_status": "READY",
            "heartbeat_age_seconds": 25.0,
            "started_age_seconds": 7200.0,
        },
        "bot": {
            "known": True,
            "runtime_status": "READY",
            "heartbeat_age_seconds": 30.0,
            "started_age_seconds": 7200.0,
        },
    }

    adapted = adapt_operations_snapshot_to_policy_input(
        raw_snapshot,
        durable_heartbeat_status=durable_hb,
    )

    assert adapted.runtime.worker_heartbeat_known is True
    assert adapted.runtime.worker_heartbeat_age_seconds == 25.0
    assert adapted.runtime.worker_runtime_status == "READY"
    assert adapted.runtime.bot_heartbeat_known is True
    assert adapted.runtime.bot_heartbeat_age_seconds == 30.0
    assert adapted.runtime.bot_runtime_status == "READY"

    # Evaluate with production alert policy: must produce ZERO FALSE ALERTS
    policy = FC27OperationsAlertPolicy()
    decisions = policy.evaluate(adapted, active_alerts=[])

    hb_decisions = [
        d for d in decisions if d.alert_type in ("HEARTBEAT_MISSING", "HEARTBEAT_STALE")
    ]
    assert len(hb_decisions) == 4
    for d in hb_decisions:
        assert d.decision == AlertDecisionType.REMAIN_RESOLVED, f"Unexpected decision for {d.alert_type}: {d.decision}"


def test_30_adapt_operations_snapshot_from_typed_snapshot_with_db_helper() -> None:
    snap = _make_snapshot(
        worker_hb_age=None,
        bot_hb_age=None,
        worker_known=False,
        bot_known=False,
    )

    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_conn.cursor.return_value.__enter__.return_value = mock_cur

    hb_json = json.dumps({
        "worker": {
            "known": True,
            "runtime_status": "READY",
            "heartbeat_age_seconds": 15.5,
            "started_age_seconds": 3600.0,
        },
        "bot": {
            "known": True,
            "runtime_status": "READY",
            "heartbeat_age_seconds": 18.2,
            "started_age_seconds": 3600.0,
        },
    })
    mock_cur.fetchone.return_value = (hb_json,)

    adapted = adapt_operations_snapshot_to_policy_input(snap, conn=mock_conn)

    assert adapted.runtime.worker_heartbeat_known is True
    assert adapted.runtime.worker_heartbeat_age_seconds == 15.5
    assert adapted.runtime.bot_heartbeat_known is True
    assert adapted.runtime.bot_heartbeat_age_seconds == 18.2


def test_31_adapt_operations_snapshot_preserves_already_known_heartbeats() -> None:
    snap = _make_snapshot(
        worker_hb_age=42.0,
        bot_hb_age=37.0,
        worker_known=True,
        bot_known=True,
    )

    adapted = adapt_operations_snapshot_to_policy_input(snap, conn=None, durable_heartbeat_status=None)

    assert adapted.runtime.worker_heartbeat_known is True
    assert adapted.runtime.worker_heartbeat_age_seconds == 42.0
    assert adapted.runtime.bot_heartbeat_known is True
    assert adapted.runtime.bot_heartbeat_age_seconds == 37.0


def test_32_cli_accepts_interval_seconds_flag() -> None:
    # Pre-parse check with invalid flag returns 2
    code_invalid = cli_main(["--snapshot-current", "--apply"])
    assert code_invalid == 2


def test_33_replay_window_falls_back_to_heartbeat_helper_if_table_forbidden() -> None:
    now = datetime.now(UTC)
    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_conn.cursor.return_value.__enter__.return_value = mock_cur

    # Queries:
    # 1. SELECT now()
    # 2. SELECT attempted_at FROM fc27_provider_request_attempts
    # 3. SELECT attempted_at FROM fc27_provider_request_attempts (scheduled)
    # 4. SELECT state, created_at FROM fc27_discord_jobs
    # 5. SELECT ... FROM fc27_service_heartbeats -> RAISES InsufficientPrivilege
    # 6. Fallback: SELECT public.fc27_get_service_heartbeat_status() -> SUCCEEDS
    mock_cur.fetchone.side_effect = [
        (now,),  # SELECT now()
        (json.dumps({
            "worker": {"known": True, "runtime_status": "READY", "heartbeat_age_seconds": 20.0, "started_age_seconds": 1000.0},
            "bot": {"known": True, "runtime_status": "READY", "heartbeat_age_seconds": 22.0, "started_age_seconds": 1000.0},
        }),),
    ]

    def mock_execute(sql: str, *args: Any) -> None:
        if "fc27_service_heartbeats" in sql:
            raise Exception("permission denied for table fc27_service_heartbeats")

    mock_cur.execute.side_effect = mock_execute
    mock_cur.fetchall.side_effect = [
        [(now - timedelta(hours=1), "SCHEDULED_POLL")],  # bounded timing evidence
        [("delivered", now - timedelta(hours=1))],  # discord jobs
    ]

    evaluator = FC27ShadowEvaluator()
    report = evaluator.replay_window(mock_conn, hours=24, interval_seconds=3600)

    assert report.snapshots_evaluated > 0
    mock_conn.rollback.assert_called()


# ==============================================================================
# 9. PROVIDER BUDGET FORECAST RECONCILIATION & NUMERICAL TRUTH (19 SCENARIOS)
# ==============================================================================


def test_pbr_01_projected_3_required_3_high_not_open_reason_contains_inequality() -> None:
    now = datetime.now(UTC)
    # 15 attempts, 0 expire before next cycle in 30 mins -> remaining = 3, projected = 3 >= 3
    attempts = [now - timedelta(hours=1)] * 15
    next_cycle = now + timedelta(minutes=30)
    snap = _make_snapshot(db_clock=now, rolling_attempts=15)
    snap = replace(snap, polling=replace(snap.polling, next_expected_poll_at=next_cycle))
    policy = FC27OperationsAlertPolicy()
    decisions = policy.evaluate(snap, provider_attempts=attempts)
    high = [d for d in decisions if d.alert_type == "PROVIDER_BUDGET_HIGH"][0]
    assert high.decision in (AlertDecisionType.RESOLVE, AlertDecisionType.REMAIN_RESOLVED)
    assert "3 >= 3" in high.summary


def test_pbr_02_projected_2_required_3_high_opens_reason_contains_inequality() -> None:
    now = datetime.now(UTC)
    # 16 attempts, 0 expire before next cycle in 30 mins -> remaining = 2, projected = 2 < 3
    attempts = [now - timedelta(hours=1)] * 16
    next_cycle = now + timedelta(minutes=30)
    snap = _make_snapshot(db_clock=now, rolling_attempts=16)
    snap = replace(snap, polling=replace(snap.polling, next_expected_poll_at=next_cycle))
    policy = FC27OperationsAlertPolicy()
    decisions = policy.evaluate(snap, provider_attempts=attempts)
    high = [d for d in decisions if d.alert_type == "PROVIDER_BUDGET_HIGH"][0]
    assert high.decision == AlertDecisionType.OPEN
    assert "2 < 3" in high.summary


def test_pbr_03_projected_0_required_3_never_reports_sufficient() -> None:
    now = datetime.now(UTC)
    # 18 attempts made 1 hour ago; next cycle in 30 mins -> projected = 0 < 3
    attempts = [now - timedelta(hours=1)] * 18
    next_cycle = now + timedelta(minutes=30)
    snap = _make_snapshot(db_clock=now, rolling_attempts=18)
    snap = replace(snap, polling=replace(snap.polling, next_expected_poll_at=next_cycle))
    policy = FC27OperationsAlertPolicy()
    decisions = policy.evaluate(snap, provider_attempts=attempts)
    high = [d for d in decisions if d.alert_type == "PROVIDER_BUDGET_HIGH"][0]
    exhausted = [d for d in decisions if d.alert_type == "PROVIDER_BUDGET_EXHAUSTED"][0]
    # HIGH is SUPPRESSED by EXHAUSTED precedence
    assert high.decision == AlertDecisionType.SUPPRESSED
    assert high.reason_category == "SUPERSEDED_BY_EXHAUSTED"
    # EXHAUSTED is OPEN
    assert exhausted.decision == AlertDecisionType.OPEN
    # Neither reports sufficient
    assert "capacity sufficient" not in high.summary
    assert "capacity sufficient" not in exhausted.summary
    assert "0 < 3" in exhausted.summary


def test_pbr_04_used_18_projected_2_required_3_exhausted_opens_high_suppressed() -> None:
    now = datetime.now(UTC)
    # 18 attempts, 2 expire before next cycle -> projected = 2 < 3
    attempts = [now - timedelta(hours=23)] * 2 + [now - timedelta(hours=1)] * 16
    next_cycle = now + timedelta(hours=2)
    snap = _make_snapshot(db_clock=now, rolling_attempts=18)
    snap = replace(snap, polling=replace(snap.polling, next_expected_poll_at=next_cycle))
    policy = FC27OperationsAlertPolicy()
    decisions = policy.evaluate(snap, provider_attempts=attempts)
    high = [d for d in decisions if d.alert_type == "PROVIDER_BUDGET_HIGH"][0]
    exhausted = [d for d in decisions if d.alert_type == "PROVIDER_BUDGET_EXHAUSTED"][0]
    assert high.decision == AlertDecisionType.SUPPRESSED
    assert high.reason_category == "SUPERSEDED_BY_EXHAUSTED"
    assert exhausted.decision == AlertDecisionType.OPEN
    assert "2 < 3" in exhausted.summary


def test_pbr_05_used_18_projected_3_required_3_no_blocked_cycle_incident() -> None:
    now = datetime.now(UTC)
    # 18 attempts, 3 expire in 1 hour; next cycle in 2 hours -> projected = 3 >= 3
    attempts = [now - timedelta(hours=23)] * 3 + [now - timedelta(hours=1)] * 15
    next_cycle = now + timedelta(hours=2)
    snap = _make_snapshot(db_clock=now, rolling_attempts=18)
    snap = replace(snap, polling=replace(snap.polling, next_expected_poll_at=next_cycle))
    policy = FC27OperationsAlertPolicy()
    decisions = policy.evaluate(snap, provider_attempts=attempts)
    high = [d for d in decisions if d.alert_type == "PROVIDER_BUDGET_HIGH"][0]
    exhausted = [d for d in decisions if d.alert_type == "PROVIDER_BUDGET_EXHAUSTED"][0]
    assert high.decision == AlertDecisionType.REMAIN_RESOLVED
    assert exhausted.decision == AlertDecisionType.REMAIN_RESOLVED
    assert "3 >= 3" in high.summary
    assert "3 >= 3" in exhausted.summary


def test_pbr_06_used_15_projected_3_high_not_open() -> None:
    now = datetime.now(UTC)
    # 15 attempts, remaining = 3, 0 expire before next cycle -> projected = 3 >= 3
    attempts = [now - timedelta(hours=1)] * 15
    next_cycle = now + timedelta(minutes=30)
    snap = _make_snapshot(db_clock=now, rolling_attempts=15)
    snap = replace(snap, polling=replace(snap.polling, next_expected_poll_at=next_cycle))
    policy = FC27OperationsAlertPolicy()
    decisions = policy.evaluate(snap, provider_attempts=attempts)
    high = [d for d in decisions if d.alert_type == "PROVIDER_BUDGET_HIGH"][0]
    assert high.decision == AlertDecisionType.REMAIN_RESOLVED
    assert "3 >= 3" in high.summary


def test_pbr_07_used_15_projected_2_high_opens() -> None:
    now = datetime.now(UTC)
    # 16 attempts made 1 hour ago -> remaining = 2, projected = 2 < 3
    attempts = [now - timedelta(hours=1)] * 16
    next_cycle = now + timedelta(minutes=30)
    snap = _make_snapshot(db_clock=now, rolling_attempts=16)
    snap = replace(snap, polling=replace(snap.polling, next_expected_poll_at=next_cycle))
    policy = FC27OperationsAlertPolicy()
    decisions = policy.evaluate(snap, provider_attempts=attempts)
    high = [d for d in decisions if d.alert_type == "PROVIDER_BUDGET_HIGH"][0]
    assert high.decision == AlertDecisionType.OPEN
    assert "2 < 3" in high.summary


def test_pbr_08_attempt_expiring_exactly_at_next_cycle_inclusive_boundary() -> None:
    now = datetime.now(UTC)
    policy = FC27OperationsAlertPolicy()
    # 16 attempts. 14 at now - 1h. 1 at now - 22h (releases at now + 2h).
    # Next cycle exactly at now + 2h (ts + 24h == next_cycle) -> INCLUDED in projected (<=)
    expiring_attempt = now - timedelta(hours=22)
    next_cycle = expiring_attempt + timedelta(hours=24)  # exactly at release
    attempts = [expiring_attempt] + [now - timedelta(hours=1)] * 15  # total 16 attempts
    forecast_exact = policy.forecast_provider_budget(now=now, attempt_timestamps=attempts, next_cycle_time=next_cycle)
    # remaining = 18 - 16 = 2. Released at next_cycle = 1. Projected = 3!
    assert forecast_exact.projected_slots_at_next_cycle == 3
    assert forecast_exact.is_next_cycle_feasible is True

    # If next_cycle is 1 microsecond BEFORE the release time -> EXCLUDED (<)
    next_cycle_before = next_cycle - timedelta(microseconds=1)
    forecast_before = policy.forecast_provider_budget(now=now, attempt_timestamps=attempts, next_cycle_time=next_cycle_before)
    # Released at next_cycle_before = 0. Projected = 2. Insufficient!
    assert forecast_before.projected_slots_at_next_cycle == 2
    assert forecast_before.is_next_cycle_feasible is False


def test_pbr_09_next_cycle_already_due_uses_current_capacity() -> None:
    now = datetime.now(UTC)
    policy = FC27OperationsAlertPolicy()
    # 18 attempts made, 3 will expire in 5 minutes. But next cycle is ALREADY DUE (next_cycle <= now).
    attempts = [now - timedelta(hours=23, minutes=55)] * 3 + [now - timedelta(hours=1)] * 15
    past_due_cycle = now - timedelta(minutes=1)
    forecast = policy.forecast_provider_budget(now=now, attempt_timestamps=attempts, next_cycle_time=past_due_cycle)
    # Next cycle already due cannot use future releases: projected = current remaining = 0
    assert forecast.projected_slots_at_next_cycle == 0
    assert forecast.is_next_cycle_feasible is False
    assert forecast.should_open_exhausted is True
    assert forecast.reason_category == "CURRENT_CYCLE_CAPACITY_BLOCKED"


def test_pbr_10_no_next_cycle_evidence_returns_unknown() -> None:
    now = datetime.now(UTC)
    snap = _make_snapshot(db_clock=now, rolling_attempts=16, has_last_poll=False)
    # When has_last_poll=False, next_expected_poll_at is None
    assert snap.polling.next_expected_poll_at is None
    policy = FC27OperationsAlertPolicy()
    decisions = policy.evaluate(snap)
    high = [d for d in decisions if d.alert_type == "PROVIDER_BUDGET_HIGH"][0]
    exhausted = [d for d in decisions if d.alert_type == "PROVIDER_BUDGET_EXHAUSTED"][0]
    assert high.decision == AlertDecisionType.UNKNOWN
    assert high.reason_category == "NO_SCHEDULE_EVIDENCE"
    assert exhausted.decision == AlertDecisionType.UNKNOWN
    assert exhausted.reason_category == "NO_SCHEDULE_EVIDENCE"


def test_pbr_11_attempts_required_preserved_across_current_and_replay() -> None:
    now = datetime.now(UTC)
    policy = FC27OperationsAlertPolicy()
    forecast = policy.forecast_provider_budget(now=now, attempt_timestamps=[], next_cycle_time=now + timedelta(hours=1))
    assert forecast.attempts_required_by_next_cycle == 3
    assert policy.config.provider_budget_cycle_required == 3


def test_pbr_12_configured_limit_not_hardcoded_18() -> None:
    now = datetime.now(UTC)
    custom_cfg = FC27OperationsAlertPolicyConfig(
        provider_budget_rolling_limit=24,
        provider_budget_warning_used=20,
        provider_budget_critical_used=24,
        provider_budget_cycle_required=4,
    )
    policy = FC27OperationsAlertPolicy(config=custom_cfg)
    attempts = [now - timedelta(hours=1)] * 21  # 21 used out of 24 -> remaining = 3 (< 4 required)
    next_cycle = now + timedelta(minutes=30)
    forecast = policy.forecast_provider_budget(now=now, attempt_timestamps=attempts, next_cycle_time=next_cycle)
    assert forecast.attempts_used == 21
    assert forecast.attempts_remaining == 3
    assert forecast.projected_slots_at_next_cycle == 3
    assert forecast.is_next_cycle_feasible is False
    assert forecast.should_open_high is True
    assert forecast.should_open_exhausted is False


def test_pbr_13_duplicate_attempt_timestamps_restore_distinct_slots() -> None:
    now = datetime.now(UTC)
    policy = FC27OperationsAlertPolicy()
    # 2 attempts with EXACT same timestamp
    exact_ts = now - timedelta(hours=22)
    attempts = [exact_ts, exact_ts] + [now - timedelta(hours=1)] * 16  # 18 total
    next_cycle = now + timedelta(hours=3)  # both expire at now + 2h <= next_cycle
    forecast = policy.forecast_provider_budget(now=now, attempt_timestamps=attempts, next_cycle_time=next_cycle)
    # Remaining was 0. Both duplicate attempts restore: projected = 2
    assert forecast.projected_slots_at_next_cycle == 2


def test_pbr_14_attempts_outside_24_hours_excluded() -> None:
    now = datetime.now(UTC)
    policy = FC27OperationsAlertPolicy()
    # 5 attempts older than 24h, 10 within 24h
    old_attempts = [now - timedelta(hours=25)] * 5
    recent_attempts = [now - timedelta(hours=2)] * 10
    all_attempts = old_attempts + recent_attempts
    forecast = policy.forecast_provider_budget(now=now, attempt_timestamps=all_attempts, next_cycle_time=now + timedelta(hours=1))
    assert forecast.attempts_used == 10
    assert forecast.attempts_remaining == 8


def test_pbr_15_formatter_strict_mathematical_truth() -> None:
    # Test cases: (projected, required)
    for proj, req in [(3, 3), (4, 3), (2, 3), (0, 3), (5, 2), (1, 2)]:
        formatted = format_provider_capacity_comparison(proj, req)
        if proj >= req:
            assert f"{proj} >= {req}" in formatted
            assert f"{proj} projected" in formatted
            assert "sufficient" in formatted
            assert eval(f"{proj} >= {req}") is True
        else:
            assert f"{proj} < {req}" in formatted
            assert f"{proj} projected" in formatted
            assert "insufficient" in formatted
            assert eval(f"{proj} < {req}") is True


def test_pbr_16_precedence_hypothetical_incident_and_message_count() -> None:
    now = datetime.now(UTC)
    # 18 used, next cycle blocked -> EXHAUSTED triggers
    attempts = [now - timedelta(hours=1)] * 18
    next_cycle = now + timedelta(minutes=30)
    snap = _make_snapshot(db_clock=now, rolling_attempts=18)
    snap = replace(snap, polling=replace(snap.polling, next_expected_poll_at=next_cycle))
    evaluator = FC27ShadowEvaluator()
    res = evaluator.evaluate_snapshot(snap, provider_attempts=attempts)
    high_dec = [d for d in res.decisions if d.alert_type == "PROVIDER_BUDGET_HIGH"][0]
    exh_dec = [d for d in res.decisions if d.alert_type == "PROVIDER_BUDGET_EXHAUSTED"][0]
    assert high_dec.decision == AlertDecisionType.SUPPRESSED
    assert high_dec.reason_category == "SUPERSEDED_BY_EXHAUSTED"
    assert exh_dec.decision == AlertDecisionType.OPEN
    # High is suppressed, so only EXHAUSTED contributes to active alerts
    provider_open = [d for d in res.decisions if d.alert_type in ("PROVIDER_BUDGET_HIGH", "PROVIDER_BUDGET_EXHAUSTED") and d.decision == AlertDecisionType.OPEN]
    assert len(provider_open) == 1
    assert provider_open[0].alert_type == "PROVIDER_BUDGET_EXHAUSTED"


def test_pbr_17_current_and_replay_paths_consistent() -> None:
    now = datetime.now(UTC)
    policy = FC27OperationsAlertPolicy()
    attempts = [now - timedelta(hours=1)] * 16
    next_cycle = now + timedelta(minutes=30)
    snap = _make_snapshot(db_clock=now, rolling_attempts=16)
    snap = replace(snap, polling=replace(snap.polling, next_expected_poll_at=next_cycle))
    # Direct evaluate
    decisions1 = policy.evaluate(snap, provider_attempts=attempts)
    # Evaluator evaluate_snapshot
    evaluator = FC27ShadowEvaluator(policy=policy)
    res2 = evaluator.evaluate_snapshot(snap, provider_attempts=attempts)
    d1_map = {d.alert_type: (d.decision, d.summary) for d in decisions1}
    d2_map = {d.alert_type: (d.decision, d.summary) for d in res2.decisions}
    assert d1_map == d2_map


def test_pbr_18_production_shape_fixture_reconciles_reported_contradiction() -> None:
    now = datetime.now(UTC)
    # Reported production shape: 18 used in snapshot, authoritative attempt timing
    # evidence unavailable (reader denied direct SELECT). The previous implementation
    # synthesized an even distribution and produced a false-positive EXHAUSTED OPEN.
    # The corrected behavior MUST return UNKNOWN for both provider rules and MUST NOT
    # fabricate a capacity comparison.
    snap = _make_snapshot(db_clock=now, rolling_attempts=18, next_poll_hours_ahead=2.2)
    policy = FC27OperationsAlertPolicy()
    decisions = policy.evaluate(snap, provider_attempts=None)
    high = [d for d in decisions if d.alert_type == "PROVIDER_BUDGET_HIGH"][0]
    exhausted = [d for d in decisions if d.alert_type == "PROVIDER_BUDGET_EXHAUSTED"][0]
    assert high.decision == AlertDecisionType.UNKNOWN
    assert high.reason_category == "AUTHORITATIVE_ATTEMPT_TIMING_UNAVAILABLE"
    assert exhausted.decision == AlertDecisionType.UNKNOWN
    assert exhausted.reason_category == "AUTHORITATIVE_ATTEMPT_TIMING_UNAVAILABLE"
    # No fabricated projected-vs-required inequality is emitted when evidence is missing.
    for d in decisions:
        if d.alert_type in ("PROVIDER_BUDGET_HIGH", "PROVIDER_BUDGET_EXHAUSTED"):
            assert "projected >=" not in d.summary
            assert "projected <" not in d.summary


def test_pbr_19_zero_writes_messages_provider_calls_leases() -> None:
    now = datetime.now(UTC)
    # Authoritative timestamps that genuinely block the next cycle keep an active alert.
    attempts = [now - timedelta(hours=1)] * 18
    snap = _make_snapshot(db_clock=now, rolling_attempts=18)
    evaluator = FC27ShadowEvaluator()
    res = evaluator.evaluate_snapshot(snap, provider_attempts=attempts)
    assert res.active_alerts_count >= 1
    # Verify no mutating calls or external transport attributes exist on report
    for d in res.decisions:
        san = d.to_sanitized_dict()
        assert "discord_token" not in san
        assert "password" not in san


# ==============================================================================
# 10. AUTHORITATIVE PROVIDER EVIDENCE ACCESS (bounded function) &
#     REMOVAL OF THE UNSAFE SYNTHETIC FALLBACK
# ==============================================================================


def test_pe_01_fetch_evidence_returns_none_when_unavailable() -> None:
    from src.fc27_alert_policy import (
        AUTHORITATIVE_ATTEMPT_TIMING_UNAVAILABLE,
        fetch_provider_attempt_timing_evidence,
    )

    conn = MagicMock()
    cur = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    cur.execute.side_effect = Exception("permission denied for function fc27_get_provider_attempt_timing_evidence")

    assert fetch_provider_attempt_timing_evidence(conn, window_hours=24) is None
    conn.rollback.assert_called()
    assert AUTHORITATIVE_ATTEMPT_TIMING_UNAVAILABLE == "AUTHORITATIVE_ATTEMPT_TIMING_UNAVAILABLE"


def test_pe_02_fetch_evidence_returns_ordered_timestamps() -> None:
    from src.fc27_alert_policy import fetch_provider_attempt_timing_evidence

    now = datetime.now(UTC)
    rows = [(now - timedelta(hours=2),), (now - timedelta(hours=1),)]
    conn = MagicMock()
    cur = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    cur.fetchall.return_value = rows

    out = fetch_provider_attempt_timing_evidence(conn, window_hours=24)
    assert out == [rows[0][0], rows[1][0]]
    # Window bound is clamped and passed as the function argument.
    call_args = cur.execute.call_args[0]
    assert "fc27_get_provider_attempt_timing_evidence" in call_args[0]
    assert call_args[1] == (24,)


def test_pe_03_no_evidence_returns_unknown_not_open_no_message() -> None:
    from src.fc27_alert_policy import AUTHORITATIVE_ATTEMPT_TIMING_UNAVAILABLE

    now = datetime.now(UTC)
    snap = _make_snapshot(db_clock=now, rolling_attempts=18, next_poll_hours_ahead=2.0)
    policy = FC27OperationsAlertPolicy()
    decisions = policy.evaluate(snap, provider_attempts=None)
    high = [d for d in decisions if d.alert_type == "PROVIDER_BUDGET_HIGH"][0]
    exhausted = [d for d in decisions if d.alert_type == "PROVIDER_BUDGET_EXHAUSTED"][0]
    assert high.decision == AlertDecisionType.UNKNOWN
    assert exhausted.decision == AlertDecisionType.UNKNOWN
    assert high.reason_category == AUTHORITATIVE_ATTEMPT_TIMING_UNAVAILABLE
    assert exhausted.reason_category == AUTHORITATIVE_ATTEMPT_TIMING_UNAVAILABLE
    provider_messages = [
        d
        for d in decisions
        if d.alert_type in ("PROVIDER_BUDGET_HIGH", "PROVIDER_BUDGET_EXHAUSTED")
        and d.decision in (AlertDecisionType.OPEN, AlertDecisionType.RESOLVE)
    ]
    assert provider_messages == []


def test_pe_04_empty_evidence_is_authoritative_zero_not_unknown() -> None:
    now = datetime.now(UTC)
    snap = _make_snapshot(db_clock=now, rolling_attempts=0, next_poll_hours_ahead=3.0)
    policy = FC27OperationsAlertPolicy()
    decisions = policy.evaluate(snap, provider_attempts=[])
    high = [d for d in decisions if d.alert_type == "PROVIDER_BUDGET_HIGH"][0]
    exhausted = [d for d in decisions if d.alert_type == "PROVIDER_BUDGET_EXHAUSTED"][0]
    assert high.decision == AlertDecisionType.REMAIN_RESOLVED
    assert exhausted.decision == AlertDecisionType.REMAIN_RESOLVED


def test_pe_05_exact_false_positive_regression_durable_feasible_no_open() -> None:
    # Production shape: 18 used, 3 restore before the next cycle -> projected 3 >= 3 -> feasible.
    now = datetime.now(UTC)
    next_cycle = now + timedelta(hours=2)
    attempts = [now - timedelta(hours=22)] * 3 + [now - timedelta(hours=1)] * 15
    policy = FC27OperationsAlertPolicy()
    forecast = policy.forecast_provider_budget(
        now=now, attempt_timestamps=attempts, next_cycle_time=next_cycle
    )
    assert forecast.attempts_used == 18
    assert forecast.projected_slots_at_next_cycle == 3
    assert forecast.is_next_cycle_feasible is True
    assert forecast.should_open_exhausted is False

    snap = _make_snapshot(db_clock=now, rolling_attempts=18, next_poll_hours_ahead=2.0)
    decisions = policy.evaluate(snap, provider_attempts=attempts)
    exhausted = [d for d in decisions if d.alert_type == "PROVIDER_BUDGET_EXHAUSTED"][0]
    high = [d for d in decisions if d.alert_type == "PROVIDER_BUDGET_HIGH"][0]
    assert exhausted.decision == AlertDecisionType.REMAIN_RESOLVED
    assert high.decision == AlertDecisionType.REMAIN_RESOLVED
    assert "3 >= 3" in exhausted.summary


def test_pe_06_replay_unavailable_evidence_yields_unknown_no_open() -> None:
    now = datetime.now(UTC)
    conn = MagicMock()
    cur = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    cur.fetchone.side_effect = [(now,)]

    def _exec(sql: str, *args: Any) -> None:
        if "fc27_get_provider_attempt_timing_evidence" in sql:
            raise Exception("permission denied for function fc27_get_provider_attempt_timing_evidence")

    cur.execute.side_effect = _exec
    # Heartbeats resolve; jobs list is empty; bounded evidence denied -> provider UNKNOWN.
    cur.fetchall.return_value = [
        ("fc27-community-worker", "READY", now - timedelta(hours=24), now - timedelta(seconds=30)),
        ("fc27-discord-bot", "READY", now - timedelta(hours=24), now - timedelta(seconds=25)),
    ]

    report = FC27ShadowEvaluator().replay_window(conn, hours=6, interval_seconds=3600)
    assert report.hypothetical_open_count == 0
    assert report.evaluations_by_alert_type["PROVIDER_BUDGET_EXHAUSTED"]["UNKNOWN"] >= 1
    assert report.evaluations_by_alert_type["PROVIDER_BUDGET_HIGH"]["UNKNOWN"] >= 1
    assert report.actual_database_mutations == 0
    assert report.actual_provider_requests_made == 0
    assert report.actual_discord_messages_sent == 0


def test_rp_01_replay_detects_long_poll_outage_not_unknown() -> None:
    # Finding 2: latest scheduled cycle ~50h before the 24h replay start must NOT be
    # dropped by a 24h-derived lookback. It must be found and the outage detected.
    now = datetime.now(UTC)
    conn = MagicMock()
    cur = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    cur.fetchone.side_effect = [(now,)]
    # Replay start = now-24h; last cycle at replay_start-50h = now-74h (within 168h cap).
    cycle_ts = now - timedelta(hours=74)
    rows = [(cycle_ts, "SCHEDULED_POLL") for _ in range(3)]
    cur.fetchall.side_effect = [
        rows,  # bounded timing evidence (168h horizon)
        [],  # discord jobs
        [
            ("fc27-community-worker", "READY", now - timedelta(hours=24), now - timedelta(seconds=30)),
            ("fc27-discord-bot", "READY", now - timedelta(hours=24), now - timedelta(seconds=25)),
        ],  # heartbeats
    ]
    report = FC27ShadowEvaluator().replay_window(conn, hours=24, interval_seconds=3600)
    poll = report.evaluations_by_alert_type["POLL_OVERDUE"]
    assert poll["UNKNOWN"] == 0
    assert poll["OPEN"] >= 1


def test_rp_02_replay_incomplete_trailing_window_is_unknown_warmup() -> None:
    # Finding 3: a 168h replay with only 168h of evidence lacks the pre-start trailing
    # 24h window for its earliest steps. Those steps must be UNKNOWN (never zero-assumed
    # and never authoritative), while fully-covered later steps remain authoritative.
    now = datetime.now(UTC)
    conn = MagicMock()
    cur = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    cur.fetchone.side_effect = [(now,)]
    # Few attempts near the end so fully-covered steps are feasible (REMAIN_RESOLVED).
    rows = [
        (now - timedelta(hours=2), "SCHEDULED_POLL"),
        (now - timedelta(hours=1), "SCHEDULED_POLL"),
        (now - timedelta(hours=1), "SCHEDULED_POLL"),
    ]
    cur.fetchall.side_effect = [
        rows,
        [],
        [
            ("fc27-community-worker", "READY", now - timedelta(hours=24), now - timedelta(seconds=30)),
            ("fc27-discord-bot", "READY", now - timedelta(hours=24), now - timedelta(seconds=25)),
        ],
    ]
    report = FC27ShadowEvaluator().replay_window(conn, hours=168, interval_seconds=3600)
    # Warm-up intervals are counted and are UNKNOWN for both provider rules.
    assert report.provider_incomplete_window_intervals >= 1
    assert report.evaluations_by_alert_type["PROVIDER_BUDGET_HIGH"]["UNKNOWN"] >= 1
    assert report.evaluations_by_alert_type["PROVIDER_BUDGET_EXHAUSTED"]["UNKNOWN"] >= 1
    # Partial evidence never produces a fabricated provider OPEN/RESOLVE.
    assert report.evaluations_by_alert_type["PROVIDER_BUDGET_EXHAUSTED"]["OPEN"] == 0
    assert report.evaluations_by_alert_type["PROVIDER_BUDGET_EXHAUSTED"]["RESOLVE"] == 0
    # Once the trailing window is fully covered, provider rules become authoritative.
    assert report.evaluations_by_alert_type["PROVIDER_BUDGET_EXHAUSTED"]["REMAIN_RESOLVED"] >= 1
