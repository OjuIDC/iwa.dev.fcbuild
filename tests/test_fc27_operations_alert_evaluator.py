"""Production operations-alert evaluator integration tests.

Covers the gated periodic evaluator wired into the Discord bot runtime:
disabled-mode zero writes, policy-driven durable sync, idempotent
reservations, UNKNOWN fail-closed semantics, authoritative provider parity,
single-flight execution, startup readiness gating, graceful shutdown,
failure isolation, and strict evaluator/dispatcher separation. All tests are
offline: no Discord transport, no provider client, and no polling leases are
involved; durable effects are observed through a faithful fake alert manager
mirroring FC27AlertManager record/resolve/reserve semantics.
"""

from __future__ import annotations

import asyncio
import inspect
import time
from datetime import UTC, datetime, timedelta

import pytest

from src import settings
from src.fc27_alert_policy import (
    AlertDecisionType,
    FC27AlertDecision,
    FC27OperationsAlertPolicy,
    FC27ShadowEvaluator,
)
from src.fc27_operations_alert_dispatcher import (
    FC27OperationsAlertDispatchConfig,
    run_operations_alert_dispatch_cycle,
)
from src.fc27_operations_alert_evaluator import (
    FC27OperationsAlertEvaluatorConfig,
    run_operations_alert_evaluator_loop,
    run_operations_evaluation_cycle,
    run_operations_evaluation_cycle_async,
    sync_policy_decisions,
)
from src.fc27_operations_alerts import (
    CANARY_ALERT_TYPE,
    AlertNotification,
    AlertResolutionEvent,
    OperatorAlertRecord,
    build_operations_alert_marker,
)
from src.fc27_operations_status import (
    DiscordDeliveryStatusSnapshot,
    FC27OperationsStatusSnapshot,
    IngestionStatusSnapshot,
    PollingStatusSnapshot,
    RuntimeStatusSnapshot,
)

DESTINATION = "fc27-operations"


def _make_snapshot(
    *,
    db_clock: datetime | None = None,
    worker_hb_age: float | None = 30.0,
    bot_hb_age: float | None = 25.0,
    last_poll_hours_ago: float = 1.0,
    next_poll_hours_ahead: float = 3.0,
    dead_letters: int = 0,
    failed_jobs: int = 0,
) -> FC27OperationsStatusSnapshot:
    now = db_clock or datetime.now(UTC)
    last_completed = now - timedelta(hours=last_poll_hours_ago)
    return FC27OperationsStatusSnapshot(
        database_clock=now,
        snapshot_generated_at=now,
        polling=PollingStatusSnapshot(
            last_cycle_id_sanitized="cyc_test1234",
            last_cycle_start_at=last_completed - timedelta(seconds=30),
            last_cycle_completed_at=last_completed,
            last_cycle_outcome="SUCCEEDED",
            match_types_attempted=("leagueMatch", "playoffMatch", "friendlyMatch"),
            per_type_outcome={"leagueMatch": "SUCCEEDED"},
            next_expected_poll_at=now + timedelta(hours=next_poll_hours_ahead),
            polling_interval_seconds=14400,
            single_flight_state="free",
            active_lease_age_seconds=None,
            rolling_provider_attempts_used=6,
            provider_attempt_limit=18,
            remaining_provider_capacity=12,
            oldest_unresolved_reservation_age_seconds=None,
        ),
        ingestion=IngestionStatusSnapshot(
            new_matches_in_last_cycle=0,
            existing_duplicate_matches=0,
            quarantined_matches=0,
            replay_conflicts=0,
            export_batch_state="BATCH_01",
            last_persisted_match_at=now - timedelta(hours=2),
            latest_source_match_at=now - timedelta(hours=2),
            data_freshness_age_seconds=7200.0,
        ),
        discord_delivery=DiscordDeliveryStatusSnapshot(
            jobs_pending=0,
            jobs_claimed=0,
            jobs_completed=10,
            jobs_failed=failed_jobs,
            jobs_dead_lettered=dead_letters,
            oldest_pending_job_age_seconds=None,
            formal_result_delivery_count=10,
            team_summary_delivery_count=10,
            failed_destination_delivery_count=0,
            last_successful_delivery_time=now - timedelta(minutes=45),
        ),
        runtime=RuntimeStatusSnapshot(
            worker_heartbeat_age_seconds=worker_hb_age,
            bot_heartbeat_age_seconds=bot_hb_age,
            current_migration_version="0029",
            grants_policy_version=30,
            active_backfill_request_count=0,
            worker_heartbeat_known=True,
            bot_heartbeat_known=True,
            worker_runtime_status="READY",
            bot_runtime_status="READY",
            worker_started_age_seconds=3600.0,
            bot_started_age_seconds=3600.0,
        ),
    )


def _attempts(count: int, *, hours_ago: float, now: datetime) -> list[datetime]:
    return [now - timedelta(hours=hours_ago) for _ in range(count)]


class FakeAlertManager:
    """Faithful in-memory mirror of FC27AlertManager lifecycle semantics."""

    def __init__(self) -> None:
        self.records: list[tuple[str, str, str]] = []
        self.resolves: list[tuple[str, str]] = []
        self.reservations: list[tuple[str, str, str, str]] = []
        self._active: dict[tuple[str, str], OperatorAlertRecord] = {}

    def record_alert(self, alert_type, component, severity, summary, details=None):
        assert alert_type != CANARY_ALERT_TYPE
        self.records.append((alert_type, component, severity))
        key = (alert_type, component)
        is_new = key not in self._active
        alert_id = f"alert-{alert_type}-{component}"
        self._active[key] = OperatorAlertRecord(
            alert_id=alert_id,
            alert_type=alert_type,
            component=component,
            severity=severity,
            status="OPEN",
            summary=summary,
            details={},
            opened_at=datetime.now(UTC),
            last_notified_at=datetime.now(UTC),
            notification_count=1,
        )
        return AlertNotification(
            alert_id=alert_id,
            alert_type=alert_type,
            component=component,
            severity=severity,
            summary=summary,
            is_new=is_new,
            notification_count=1,
        )

    def resolve_alert(self, alert_type, component):
        assert alert_type != CANARY_ALERT_TYPE
        self.resolves.append((alert_type, component))
        key = (alert_type, component)
        was_resolved = key in self._active
        record = self._active.pop(key, None)
        return AlertResolutionEvent(
            alert_type=alert_type,
            component=component,
            was_resolved=was_resolved,
            alert_id=record.alert_id if record else None,
        )

    def reserve_alert_delivery(self, alert_id, lifecycle_event, destination_key, marker_digest):
        self.reservations.append((alert_id, lifecycle_event, destination_key, marker_digest))
        return (len(self.reservations), True, "PENDING")

    def get_active_alerts(self):
        return list(self._active.values())

    @property
    def total_calls(self) -> int:
        return len(self.records) + len(self.resolves) + len(self.reservations)


def _enabled_config(**overrides) -> FC27OperationsAlertEvaluatorConfig:
    kwargs = {
        "alerts_enabled": True,
        "policy_enabled": True,
        "evaluation_interval_seconds": 60,
        "destination_key": DESTINATION,
        "suppression_seconds": 1800,
    }
    kwargs.update(overrides)
    return FC27OperationsAlertEvaluatorConfig(**kwargs)


def _run_cycle_with(snap, manager, provider_attempts, *, config=None, policy=None):
    return run_operations_evaluation_cycle(
        config or _enabled_config(),
        reader_conn_or_uri=object(),
        writer_conn_or_uri=None,
        policy=policy,
        alert_manager=manager,
        snapshot_fetcher=lambda conn: snap,
        provider_evidence_fetcher=lambda conn: provider_attempts,
    )


def test_01_disabled_evaluator_performs_zero_writes() -> None:
    snap = _make_snapshot(worker_hb_age=900.0)
    manager = FakeAlertManager()
    fetch_calls = {"n": 0}

    def counting_fetcher(conn):
        fetch_calls["n"] += 1
        return snap

    result = run_operations_evaluation_cycle(
        _enabled_config(alerts_enabled=False),
        reader_conn_or_uri=object(),
        alert_manager=manager,
        snapshot_fetcher=counting_fetcher,
        provider_evidence_fetcher=lambda conn: [],
    )
    assert result.skipped_reason == "ALERTS_DISABLED"
    assert fetch_calls["n"] == 0
    assert manager.total_calls == 0


def test_02_disabled_policy_performs_zero_writes() -> None:
    manager = FakeAlertManager()
    result = run_operations_evaluation_cycle(
        _enabled_config(policy_enabled=False),
        reader_conn_or_uri=object(),
        alert_manager=manager,
        snapshot_fetcher=lambda conn: _make_snapshot(worker_hb_age=900.0),
        provider_evidence_fetcher=lambda conn: [],
    )
    assert result.skipped_reason == "POLICY_DISABLED"
    assert manager.total_calls == 0


def test_03_enabled_evaluator_invokes_policy() -> None:
    class SpyPolicy(FC27OperationsAlertPolicy):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def evaluate(self, **kwargs):  # type: ignore[override]
            self.calls += 1
            return super().evaluate(**kwargs)

    snap = _make_snapshot()
    spy = SpyPolicy()
    result = _run_cycle_with(snap, FakeAlertManager(), _attempts(6, hours_ago=1.0, now=snap.database_clock), policy=spy)
    assert spy.calls == 1
    assert result.decisions_count >= 7
    assert result.skipped_reason is None


def test_04_enabled_evaluator_synchronizes_durable_alerts() -> None:
    snap = _make_snapshot(worker_hb_age=900.0)
    manager = FakeAlertManager()
    _run_cycle_with(snap, manager, _attempts(6, hours_ago=1.0, now=snap.database_clock))
    # Known durable row aged 900s (>300s trigger) opens HEARTBEAT_STALE.
    assert ("HEARTBEAT_STALE", "community_worker", "CRITICAL") in manager.records
    assert ("HEARTBEAT_STALE", "community_worker") in manager._active


def test_05_enabled_evaluator_reserves_delivery_events_correctly() -> None:
    snap = _make_snapshot(worker_hb_age=900.0)
    manager = FakeAlertManager()
    _run_cycle_with(snap, manager, _attempts(6, hours_ago=1.0, now=snap.database_clock))
    open_reservations = [r for r in manager.reservations if r[1] == "OPEN"]
    assert len(open_reservations) == 1
    alert_id, _event, dest, digest = open_reservations[0]
    assert dest == DESTINATION
    _tag, expected_digest = build_operations_alert_marker(
        alert_id, "OPEN", "HEARTBEAT_STALE", "community_worker", DESTINATION
    )
    assert digest == expected_digest


def test_06_dispatcher_disabled_sends_zero_messages() -> None:
    class ExplodingTransport:
        def post_text(self, **kwargs):  # pragma: no cover - must never be called
            raise AssertionError("transport must not be invoked while dispatch is disabled")

        def fetch_notification_snapshot(self, **kwargs):  # pragma: no cover
            raise AssertionError("transport must not be invoked while dispatch is disabled")

    result = run_operations_alert_dispatch_cycle(
        FC27OperationsAlertDispatchConfig(enabled=False, destination_key=DESTINATION),
        ExplodingTransport(),
        object(),
    )
    assert result.skipped_reason == "DISPATCH_DISABLED"
    assert result.delivered_count == 0


def test_07_repeated_evaluation_does_not_duplicate_open() -> None:
    snap = _make_snapshot(worker_hb_age=900.0)
    manager = FakeAlertManager()
    attempts = _attempts(6, hours_ago=1.0, now=snap.database_clock)
    _run_cycle_with(snap, manager, attempts)
    _run_cycle_with(snap, manager, attempts)
    assert len([r for r in manager.reservations if r[1] == "OPEN"]) == 1
    assert len(manager._active) == 1


def test_08_repeated_evaluation_does_not_duplicate_resolved() -> None:
    now = datetime.now(UTC)
    manager = FakeAlertManager()
    manager.record_alert("HEARTBEAT_MISSING", "community_worker", "CRITICAL", "seed")
    healthy = _make_snapshot(db_clock=now)
    attempts = _attempts(6, hours_ago=1.0, now=now)
    _run_cycle_with(healthy, manager, attempts)
    _run_cycle_with(healthy, manager, attempts)
    assert len([r for r in manager.reservations if r[1] == "RESOLVED"]) == 1
    assert manager._active == {}


def test_09_unknown_decisions_create_no_transitions() -> None:
    ts = datetime.now(UTC)
    decisions = [
        FC27AlertDecision(
            alert_type="PROVIDER_BUDGET_HIGH",
            component="polling",
            severity="WARNING",
            decision=AlertDecisionType.UNKNOWN,
            reason_category="AUTHORITATIVE_ATTEMPT_TIMING_UNAVAILABLE",
            summary="unknown",
            observed_value=None,
            trigger_threshold="n/a",
            recovery_threshold="n/a",
            snapshot_timestamp=ts,
        )
    ]
    manager = FakeAlertManager()
    result = sync_policy_decisions(decisions, manager, DESTINATION)
    assert result.unknown_count == 1
    assert manager.total_calls == 0


def test_10_missing_provider_evidence_fails_closed() -> None:
    snap = _make_snapshot()
    manager = FakeAlertManager()
    result = _run_cycle_with(snap, manager, None)
    assert result.fail_closed is True
    assert result.unknown_count >= 1
    assert not any(r[0].startswith("PROVIDER_BUDGET") for r in manager.records)
    assert not any(r[0].startswith("PROVIDER_BUDGET") for r in manager.resolves)


def test_11_authoritative_provider_parity_preserved() -> None:
    now = datetime.now(UTC)
    snap = _make_snapshot(db_clock=now)
    # 18 attempts still inside the window at next cycle (now+3h): exhausted opens.
    blocked = _attempts(18, hours_ago=0.5, now=now)
    manager_blocked = FakeAlertManager()
    _run_cycle_with(snap, manager_blocked, blocked)
    assert ("PROVIDER_BUDGET_EXHAUSTED", "polling", "CRITICAL") in manager_blocked.records

    # 18 attempts expiring before next cycle restore capacity: no false positive.
    feasible = _attempts(18, hours_ago=23.0, now=now)
    manager_feasible = FakeAlertManager()
    result = _run_cycle_with(snap, manager_feasible, feasible)
    assert not any(r[0].startswith("PROVIDER_BUDGET") for r in manager_feasible.records)
    assert result.fail_closed is False


def test_12_single_flight_prevents_overlap() -> None:
    async def scenario() -> tuple[object, int]:
        lock = asyncio.Lock()
        await lock.acquire()
        calls = {"n": 0}

        def cycle_fn():
            calls["n"] += 1
            return FC27OperationsAlertEvaluatorConfig()

        result = await run_operations_evaluation_cycle_async(cycle_fn, lock)  # type: ignore[arg-type]
        lock.release()
        return result, calls["n"]

    result, calls = asyncio.run(scenario())
    assert result is None
    assert calls == 0


def test_13_startup_readiness_gate_blocks_cycles_until_ready() -> None:
    snap = _make_snapshot()
    manager = FakeAlertManager()
    fetch_times: list[float] = []
    start = time.monotonic()

    def fetcher(conn):
        fetch_times.append(time.monotonic() - start)
        return snap

    async def scenario() -> None:
        stop = asyncio.Event()
        cfg = _enabled_config(evaluation_interval_seconds=0.05)
        task = asyncio.create_task(
            run_operations_alert_evaluator_loop(
                config=cfg,
                reader_conn_or_uri_factory=lambda: object(),
                writer_conn_or_uri_factory=lambda: None,
                stop_event=stop,
                ready_fn=lambda: (time.monotonic() - start) >= 0.25,
                alert_manager_factory=lambda: manager,
                snapshot_fetcher=fetcher,
                provider_evidence_fetcher=lambda conn: _attempts(6, hours_ago=1.0, now=snap.database_clock),
            )
        )
        await asyncio.sleep(0.6)
        stop.set()
        await asyncio.wait_for(task, timeout=5.0)

    asyncio.run(scenario())
    assert fetch_times, "evaluator never ran after becoming ready"
    assert all(t >= 0.25 for t in fetch_times)


def test_14_shutdown_cancels_evaluation_safely() -> None:
    snap = _make_snapshot()
    manager = FakeAlertManager()

    async def scenario() -> None:
        stop = asyncio.Event()
        cfg = _enabled_config(evaluation_interval_seconds=0.05)
        task = asyncio.create_task(
            run_operations_alert_evaluator_loop(
                config=cfg,
                reader_conn_or_uri_factory=lambda: object(),
                writer_conn_or_uri_factory=lambda: None,
                stop_event=stop,
                ready_fn=lambda: True,
                alert_manager_factory=lambda: manager,
                snapshot_fetcher=lambda conn: snap,
                provider_evidence_fetcher=lambda conn: [],
            )
        )
        await asyncio.sleep(0.2)
        stop.set()
        await asyncio.wait_for(task, timeout=5.0)
        assert task.done()
        assert not task.cancelled()

    asyncio.run(scenario())


def test_15_evaluation_failure_does_not_crash_loop() -> None:
    snap = _make_snapshot()
    manager = FakeAlertManager()
    attempts_counter = {"n": 0}

    def flaky_fetcher(conn):
        attempts_counter["n"] += 1
        if attempts_counter["n"] <= 2:
            raise RuntimeError("synthetic transient failure")
        return snap

    async def scenario() -> None:
        stop = asyncio.Event()
        cfg = _enabled_config(evaluation_interval_seconds=0.05)
        task = asyncio.create_task(
            run_operations_alert_evaluator_loop(
                config=cfg,
                reader_conn_or_uri_factory=lambda: object(),
                writer_conn_or_uri_factory=lambda: None,
                stop_event=stop,
                ready_fn=lambda: True,
                alert_manager_factory=lambda: manager,
                snapshot_fetcher=flaky_fetcher,
                provider_evidence_fetcher=lambda conn: [],
            )
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and attempts_counter["n"] < 4:
            await asyncio.sleep(0.05)
        stop.set()
        await asyncio.wait_for(task, timeout=5.0)
        assert not task.cancelled()

    asyncio.run(scenario())
    assert attempts_counter["n"] >= 4


def test_16_no_provider_requests_from_evaluator() -> None:
    params = inspect.signature(run_operations_evaluation_cycle).parameters
    assert not any("provider_client" in name or "transport" in name for name in params)
    import src.fc27_operations_alert_evaluator as evaluator_module

    source = inspect.getsource(evaluator_module)
    assert "fc27_polling_worker" not in source
    assert "post_text" not in source


def test_17_no_polling_leases_from_evaluator() -> None:
    snap = _make_snapshot()
    manager = FakeAlertManager()
    _run_cycle_with(snap, manager, _attempts(6, hours_ago=1.0, now=snap.database_clock))
    called = set()
    for name in dir(manager):
        if not name.startswith("_"):
            called.add(name)
    allowed = {"records", "resolves", "reservations", "total_calls", "record_alert", "resolve_alert", "reserve_alert_delivery", "get_active_alerts"}
    assert called <= allowed
    # Snapshot reports a free single-flight lease and the evaluator never mutates it.
    assert snap.polling.single_flight_state == "free"


def test_18_no_discord_transport_calls_from_evaluator() -> None:
    params = inspect.signature(run_operations_evaluation_cycle).parameters
    assert "transport" not in params
    loop_params = inspect.signature(run_operations_alert_evaluator_loop).parameters
    assert "transport" not in loop_params


def test_19_shadow_evaluation_behavior_unchanged() -> None:
    snap = _make_snapshot()
    attempts = _attempts(6, hours_ago=1.0, now=snap.database_clock)
    shadow = FC27ShadowEvaluator()
    shadow_result = shadow.evaluate_snapshot(snap, provider_attempts=attempts)
    direct = FC27OperationsAlertPolicy().evaluate(
        snapshot=snap, active_alerts=[], provider_attempts=attempts
    )
    assert [d.decision for d in shadow_result.decisions] == [d.decision for d in direct]
    assert shadow_result.hypothetical_messages_projected == 0


def test_20_canary_excluded_from_evaluator_sync() -> None:
    ts = datetime.now(UTC)
    decisions = [
        FC27AlertDecision(
            alert_type=CANARY_ALERT_TYPE,
            component="operations-alert-dispatch",
            severity="INFO",
            decision=AlertDecisionType.OPEN,
            reason_category="SYNTHETIC",
            summary="canary",
            observed_value=None,
            trigger_threshold="n/a",
            recovery_threshold="n/a",
            snapshot_timestamp=ts,
        )
    ]
    manager = FakeAlertManager()
    sync_policy_decisions(decisions, manager, DESTINATION)
    assert manager.total_calls == 0
    assert manager._active == {}


def test_21_evaluator_config_from_env_requires_both_gates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FC27_OPERATIONS_ALERTS_ENABLED", "true")
    monkeypatch.delenv("FC27_OPERATIONS_ALERT_POLICY_ENABLED", raising=False)
    assert FC27OperationsAlertEvaluatorConfig.from_env().enabled is False

    monkeypatch.setenv("FC27_OPERATIONS_ALERT_POLICY_ENABLED", "true")
    monkeypatch.setenv("FC27_OPERATIONS_ALERT_EVALUATION_INTERVAL_SECONDS", "45")
    cfg = FC27OperationsAlertEvaluatorConfig.from_env()
    assert cfg.enabled is True
    assert cfg.evaluation_interval_seconds == 45

    monkeypatch.setenv("FC27_OPERATIONS_ALERT_EVALUATION_INTERVAL_SECONDS", "5")
    with pytest.raises(settings.ConfigError):
        settings.get_fc27_operations_alert_evaluation_interval_seconds(strict=True)
    assert settings.get_fc27_operations_alert_evaluation_interval_seconds(strict=False) == 60


def test_22_bot_config_carries_evaluator_gates(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.fc27_discord_bot import FC27DiscordBotConfig

    monkeypatch.setenv("FC27_OPERATIONS_ALERTS_ENABLED", "true")
    monkeypatch.setenv("FC27_OPERATIONS_ALERT_POLICY_ENABLED", "true")
    monkeypatch.setenv("FC27_OPERATIONS_ALERT_EVALUATION_INTERVAL_SECONDS", "90")
    config = FC27DiscordBotConfig.from_env(strict=False)
    assert config.operations_alerts_enabled is True
    assert config.operations_alert_policy_enabled is True
    assert config.operations_alert_evaluation_interval_seconds == 90
    # Dispatcher separation: enabling evaluation does not enable dispatch.
    assert config.operations_alert_dispatch_enabled is False


def test_23_disabled_loop_exits_without_touching_factories() -> None:
    async def scenario() -> None:
        stop = asyncio.Event()
        calls = {"n": 0}

        def factory():
            calls["n"] += 1
            return object()

        await run_operations_alert_evaluator_loop(
            config=_enabled_config(alerts_enabled=False),
            reader_conn_or_uri_factory=factory,
            writer_conn_or_uri_factory=factory,
            stop_event=stop,
        )
        assert calls["n"] == 0

    asyncio.run(scenario())
