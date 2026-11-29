# FC27 Production Operational Alert Policy and Read-Only Shadow Evaluation

## 1. Executive Summary and Architecture

This document defines the authoritative production operational alert policy and read-only shadow evaluation architecture for the FC27 East Coasters platform.

The system enforces:
- **Policy as Code**: Deterministic, test-validated operational alert policies for 7 canonical real alert types.
- **Strict Read-Only Shadow Evaluation**: Accurate evaluation of current snapshot state and bounded historical windows (24h, 48h, 7d) with a hard guarantee of **zero** database writes, **zero** Discord messages, **zero** provider requests, and **zero** lease acquisitions.
- **Hysteresis and Flapping Prevention**: Asymmetric trigger and recovery thresholds to prevent alert bouncing.
- **Deployment & Startup Grace**: Controlled suppression during service restarts and scheduled deployments without masking high-severity data loss or budget exhaustion.
- **Provider Capacity Forecasting**: Lookahead forecasting against the next scheduled cycle to differentiate safe bursts from genuine cycle starvation.
- **Strict Synthetic Isolation**: The synthetic `OPERATIONS_CANARY` alert type is strictly excluded from automatic evaluation and may only be triggered via bounded administrative procedures.

---

## 2. Canonical Alert Policy Matrix

The production policy monitors exactly 7 real operational alert types across 3 core components.

| Alert Type | Component | Severity | Trigger Condition | Recovery Condition |
| :--- | :--- | :--- | :--- | :--- |
| `HEARTBEAT_MISSING` | `service_heartbeat` | `CRITICAL` | No durable heartbeat row exists after startup grace (`> 180s`). | Durable heartbeat row present and fresh (`<= 120s`, `READY`). |
| `HEARTBEAT_STALE` | `service_heartbeat` | `CRITICAL` | Last heartbeat age `> 300s` and not suppressed by deployment grace. | Last heartbeat age `<= 120s` and status `READY`. (Hysteresis between 121s and 300s preserves prior state). |
| `POLL_OVERDUE` | `polling` | `CRITICAL` | Last completed scheduled all-types poll cycle `> 9 hours` (`> 32400s`) ago. | Successful completion of a full scheduled cycle (`SUCCEEDED`). |
| `PROVIDER_BUDGET_HIGH` | `polling` | `WARNING` | `>= 15` provider attempts in 24h rolling window **AND** projected capacity at next scheduled poll cycle `< 3` attempts. | Attempts used `< 15` **OR** rolling attempts expire before next cycle to restore `>= 3` attempts. |
| `PROVIDER_BUDGET_EXHAUSTED` | `polling` | `CRITICAL` | `18` of `18` provider attempts used in 24h rolling window **AND** next scheduled cycle blocked before `>= 1` slot restored. | Rolling attempts expire before next cycle to restore required capacity **OR** capacity `>= 1` restored. |
| `DELIVERY_FAILURES` | `discord_delivery` | `WARNING` / `CRITICAL` | `1` or `2` failed jobs in retry queue (`WARNING`). Escalates to `CRITICAL` if `>= 3` failed jobs **OR** oldest pending job age `> 1800s` (30 min). | Failed delivery jobs count equals `0` (`RESOLVED`). |
| `DELIVERY_DEAD_LETTER` | `discord_delivery` | `CRITICAL` | `>= 1` dead-letter job in `fc27_discord_jobs`. | Dead-letter jobs count equals `0` (requires operator intervention; does **NOT** resolve by age). |

### Synthetic Alert Exclusion
- `OPERATIONS_CANARY`: Dedicated synthetic canary contract. Evaluated **exclusively** via `public.fc27_open_operations_alert_canary` and `public.fc27_resolve_operations_alert_canary`. The automatic policy engine explicitly rejects and ignores `OPERATIONS_CANARY`.

---

## 3. Policy Mechanics: Hysteresis, Grace, and Forecasting

### 3.1. Hysteresis (Flapping Prevention)
To prevent rapid flapping when metrics fluctuate around alert thresholds:
- **`HEARTBEAT_STALE`**:
  - Trigger threshold: `> 300 seconds`
  - Recovery threshold: `<= 120 seconds` with status `READY`
  - In the intermediate band (`121` to `300` seconds):
    - If previously `OPEN`, the decision remains `KEEP_OPEN`.
    - If previously `RESOLVED`, the decision remains `REMAIN_RESOLVED`.

### 3.2. Grace Periods and Suppression
- **Startup Grace (`180 seconds`)**:
  - Applies to `HEARTBEAT_MISSING` upon initial system provisioning or cold boot.
  - Prevents alert storms while containers initialize and establish database pools.
- **Deployment Grace (`300 seconds`)**:
  - Configurable via `FC27_OPERATIONS_ALERT_DEPLOYMENT_GRACE_SECONDS` (default: 300s).
  - Suppresses `HEARTBEAT_STALE` and `POLL_OVERDUE` during reviewed maintenance windows or rollouts.
  - **Safety Invariant**: Deployment grace does **NOT** suppress `PROVIDER_BUDGET_EXHAUSTED` or `DELIVERY_DEAD_LETTER`.
- **Scheduled vs Manual Diagnostic Cycles**:
  - Only scheduled cycles (`invocation_source = 'SCHEDULED_POLL'`) satisfy poll cycle requirements.
  - Manual diagnostics (`MANUAL_DIAGNOSTIC`) do not open or resolve `POLL_OVERDUE`.
- **Normal Leases and Quiet Cycles**:
  - An active poll execution within normal single-flight lease limits (`< 900s`) suppresses `POLL_OVERDUE`.
  - A poll cycle that detects `0` new matches is normal, expected, and remains fully healthy.

### 3.3. Provider Budget Forecasting Model
The EA Clubs provider enforcement applies a hard ceiling of 18 attempts per rolling 24-hour window. A complete all-types scheduled poll consumes 3 attempts (leagueMatch, playoffMatch, friendlyMatch).
- **Slot Release Calculation**: Each attempt timestamp $T$ restores one available request slot at exactly $T + 24\text{ hours}$.
- **Lookahead Projection & Boundary Semantics**: Given the next scheduled poll timestamp $T_{\text{next}}$, the engine calculates:
  $$S_{\text{projected}} = S_{\text{immediate}} + \sum_{i} \mathbf{1}_{\{T_i + 24\text{h} \le T_{\text{next}}\}}$$
  The boundary is strictly inclusive ($\le T_{\text{next}}$); an attempt expiring exactly at the scheduled next cycle timestamp restores capacity for that cycle.
- **Decision Matrix & Precedence Rule**:
  - **Exhaustion Precedence**: `PROVIDER_BUDGET_EXHAUSTED` (`CRITICAL`) strictly supersedes `PROVIDER_BUDGET_HIGH` (`WARNING`). When `PROVIDER_BUDGET_EXHAUSTED` triggers or is already active, `PROVIDER_BUDGET_HIGH` is marked `SUPPRESSED` (`decision=SUPPRESSED`, `reason_category="SUPERSEDED_BY_EXHAUSTED"`), ensuring hypothetical alert and message counts are not duplicated or contradictory.
  - If used $\ge 15$, but $S_{\text{projected}} \ge 3$: Budget status is **NORMAL** (no warning).
  - If used $\ge 15$, and $S_{\text{projected}} < 3$: Triggers `PROVIDER_BUDGET_HIGH` (`WARNING`), unless superseded by `PROVIDER_BUDGET_EXHAUSTED`.
  - If used $= 18$, and next cycle is due before required capacity restores: Triggers `PROVIDER_BUDGET_EXHAUSTED` (`CRITICAL`).
- **Formatting Truth and Strict Inequality Derivation**:
  - Comparison strings in evaluation summaries are dynamically derived via `format_provider_capacity_comparison`:
    - When projected $\ge$ required: `capacity sufficient ({projected} projected >= {required})`
    - When projected $<$ required: `capacity insufficient ({projected} projected < {required})`
  - Eliminates hardcoded `>=` templates and guarantees that every displayed mathematical comparison evaluates to true.
- **Absence of Schedule Evidence**:
  - When no next scheduled cycle timestamp is recorded in durable evidence ($T_{\text{next}}$ is `None`), the evaluator returns `UNKNOWN` with `reason_category="NO_SCHEDULE_EVIDENCE"` rather than falsely assuming either capacity sufficiency or block.

---

## 4. Read-Only Shadow Evaluation Architecture

The shadow evaluator (`FC27ShadowEvaluator`) allows operators and automated verification suites to observe hypothetical alert states without any risk to production.

### 4.1. Safety Guarantees
- **Zero Database Mutations**: Read-only SQL queries (`SELECT`) with strict schema qualification.
- **Zero Discord Messages**: No Discord webhook, Gateway, or REST client invocations.
- **Zero Provider Requests**: No network calls to EA Sports endpoints.
- **Zero Lease Modifications**: Does not acquire or release advisory locks or worker single-flight leases.
- **Safe Output Redaction**: Sanitized reporting under 2000 characters suitable for Discord webhooks or local JSON analysis.

### 4.2. Historical Replay Capabilities
Historical replay simulates alert evaluations across time-series steps over durable PostgreSQL records:

| Alert Type | Replay Capability | Durable Data Source | Notes |
| :--- | :--- | :--- | :--- |
| `PROVIDER_BUDGET_HIGH` | `FULLY_REPLAYABLE` | `fc27_provider_request_attempts` | Full immutable timestamp history. |
| `PROVIDER_BUDGET_EXHAUSTED` | `FULLY_REPLAYABLE` | `fc27_provider_request_attempts` | Full immutable timestamp history. |
| `POLL_OVERDUE` | `FULLY_REPLAYABLE` | `fc27_provider_request_attempts` | Reconstructed from scheduled poll timestamps. |
| `DELIVERY_FAILURES` | `FULLY_REPLAYABLE` | `fc27_discord_jobs` | Reconstructed from job states and timestamps. |
| `DELIVERY_DEAD_LETTER` | `FULLY_REPLAYABLE` | `fc27_discord_jobs` | Reconstructed from dead-letter records. |
| `HEARTBEAT_MISSING` | `PARTIALLY_REPLAYABLE` | `fc27_service_heartbeats` | Derived from container `started_at` vs startup grace. |
| `HEARTBEAT_STALE` | `CURRENT_SNAPSHOT_ONLY` | `fc27_service_heartbeats` | Table updates in place; full history not logged. |

---

## 5. CLI Surface and Operation

The shadow evaluation CLI is accessible via `scripts/fc27_alert_policy_shadow.py` or the module alias `python -m src.fc27_operations_alerts shadow-evaluate`.

### 5.1. Command Usage
```bash
# Evaluate current operational snapshot
python scripts/fc27_alert_policy_shadow.py --snapshot-current

# Replay 24 hours of durable historical operations (default 60s step)
python scripts/fc27_alert_policy_shadow.py --replay-hours 24 --interval-seconds 60

# Replay 7 days (168 hours) and write sanitized report to local JSON file
python scripts/fc27_alert_policy_shadow.py --replay-hours 168 --output ops/shadow_7d_report.json
```

### 5.2. Safety Guardrails
The CLI strictly rejects any mutating arguments or destination targeting:
- Forbidden arguments: `--apply`, `--send`, `--resolve-live`, `--enable-dispatcher`, `--channel-id`, `--destination`.
- Discord snowflake IDs: Explicitly rejected in argument inputs to prevent unauthorized dispatch targeting.
- Safe output path: Validates local path write permissions and directory structure.

---

## 6. Operational Runbooks

### 6.1. `HEARTBEAT_MISSING` or `HEARTBEAT_STALE`
- **Component**: `service_heartbeat`
- **Diagnostic Query**:
  ```sql
  SELECT service_key, runtime_status, started_at, last_seen_at,
         EXTRACT(EPOCH FROM (now() - last_seen_at)) AS age_seconds
    FROM public.fc27_service_heartbeats;
  ```
- **Remediation**:
  1. Inspect container health: `docker compose ps` and `docker logs fc27-community-worker` (or `fc27-discord-bot`).
  2. Verify database connectivity and role permissions for `fc27_app`.
  3. If container crashed, restart service: `docker compose restart fc27-community-worker`.

### 6.2. `POLL_OVERDUE`
- **Component**: `polling`
- **Diagnostic Query**:
  ```sql
  SELECT attempted_at, invocation_source, matches_discovered
    FROM public.fc27_provider_request_attempts
   WHERE invocation_source = 'SCHEDULED_POLL'
   ORDER BY attempted_at DESC LIMIT 5;
  ```
- **Remediation**:
  1. Check worker scheduler logs for unhandled exceptions or loop lockup.
  2. Check if an orphaned single-flight lease exists:
     ```sql
     SELECT * FROM public.fc27_get_operations_status_snapshot();
     ```
  3. If single flight is wedged, restart worker container to clear advisory lease.

### 6.3. `PROVIDER_BUDGET_HIGH` / `PROVIDER_BUDGET_EXHAUSTED`
- **Component**: `polling`
- **Diagnostic Query**:
  ```sql
  SELECT attempted_at, invocation_source,
         attempted_at + interval '24 hours' AS slot_restores_at
    FROM public.fc27_provider_request_attempts
   WHERE attempted_at >= now() - interval '24 hours'
   ORDER BY attempted_at ASC;
  ```
- **Remediation**:
  1. Identify any unexpected `MANUAL_DIAGNOSTIC` attempts consuming quota.
  2. Do **not** trigger manual polls while budget is constrained.
  3. Allow rolling window to expire oldest attempts; verify slot restoration timeline.

### 6.4. `DELIVERY_FAILURES` / `DELIVERY_DEAD_LETTER`
- **Component**: `discord_delivery`
- **Diagnostic Query**:
  ```sql
  SELECT id, state, attempts, error_message, created_at, updated_at
    FROM public.fc27_discord_jobs
   WHERE state IN ('failed', 'dead_letter')
   ORDER BY created_at DESC;
  ```
- **Remediation**:
  1. Review Discord API errors in `error_message` (rate limit, permission denied, channel not found).
  2. Verify bot channel permissions (`View Channel`, `Send Messages`, `Embed Links`, `Read Message History`).
  3. For dead-letters, resolve underlying channel or payload issues before administrative requeue.

---

## 7. Emergency Procedures & Configuration

### 7.1. Emergency Disable
To immediately disable all operational alert evaluation and Discord dispatching without restarting the platform:
```bash
# In .local-data/discord.env
FC27_OPERATIONS_ALERTS_ENABLED=false
FC27_OPERATIONS_ALERT_DISPATCH_ENABLED=false
```
Reload or recreate the worker and bot containers:
```bash
docker compose up -d fc27-community-worker fc27-discord-bot
```

### 7.2. Safe Containment Verification
Verify that production remains safely contained:
```bash
docker exec -i iwa-dev-fcbuild-postgres-1 psql -U fc27 -d fc27 -c "
  SELECT alert_type, lifecycle_state, current_severity, destination_key
    FROM public.fc27_operator_alerts;
"
```
Ensure no unauthorized active lifecycles exist and synthetic canary records remain `RESOLVED`.
