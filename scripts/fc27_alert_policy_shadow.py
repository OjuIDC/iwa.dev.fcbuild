"""Read-only CLI for FC27 production alert policy shadow evaluation and historical replay.

Runs shadow evaluations against operations snapshots or replays historical durable
data over 24-hour, 48-hour, or 7-day (168-hour) windows.

Strictly read-only:
- Rejects any mutating arguments (--apply, --send, --open, --resolve, etc.)
- Rejects Discord target IDs (--destination-id, --channel-id, --guild-id)
- Performs zero database mutations, zero Discord deliveries, and zero provider requests.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

# Add repo root to sys.path
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.fc27_alert_policy import (
    FC27OperationsAlertPolicy,
    FC27ShadowEvaluator,
    adapt_operations_snapshot_to_policy_input,
)
from src.fc27_operations_status import fetch_operations_status_snapshot

FORBIDDEN_MUTATING_ARGS = (
    "--apply",
    "--send",
    "--open",
    "--resolve",
    "--destination-id",
    "--channel-id",
    "--guild-id",
)


def _validate_safe_output_path(output_path_str: str) -> Path:
    """Validate that output path is a local, safe file path within workspace or local-data."""
    p = Path(output_path_str).resolve()
    # Reject root or system directory targets
    try:
        p.relative_to(REPO_ROOT)
    except ValueError:
        # Check if under .local-data in user profile or workspace
        if ".local-data" not in str(p):
            raise ValueError(
                f"Output path must be within repository workspace or local-data directory: {p}"
            )
    return p


def _resolve_connection_uri() -> str:
    from src import settings

    uri = os.environ.get("POSTGRES_URI") or os.environ.get("FC27_SHADOW_URI")
    if uri:
        return uri
    uri = settings.read_fc27_discord_reader_uri(required=False)
    if not uri:
        uri = settings.read_secret("POSTGRES_URI", required=False)
    if not uri:
        uri = os.environ.get("FC27_READER_URI")
    if not uri:
        raise ValueError("No database connection URI configured (FC27_DISCORD_READER_URI or POSTGRES_URI)")
    return uri


def main(argv: list[str] | None = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)

    # Pre-parse check for strictly forbidden mutating flags
    for forbidden in FORBIDDEN_MUTATING_ARGS:
        for arg in raw_args:
            if arg == forbidden or arg.startswith(f"{forbidden}="):
                print(
                    f"ERROR: Mutating or targeting flag '{forbidden}' is strictly forbidden in shadow evaluation mode.",
                    file=sys.stderr,
                )
                return 2

    parser = argparse.ArgumentParser(
        description="FC27 Production Alert Policy Shadow Evaluator and Historical Replay CLI",
        add_help=True,
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--snapshot-current",
        action="store_true",
        help="Evaluate current operational status snapshot in shadow mode",
    )
    group.add_argument(
        "--replay-hours",
        type=int,
        choices=[24, 48, 168],
        help="Replay durable historical operations data over a 24, 48, or 168-hour window",
    )

    parser.add_argument(
        "--interval-seconds",
        type=int,
        default=60,
        help="Step duration in seconds for historical replay (default: 60)",
    )
    parser.add_argument(
        "--output",
        type=str,
        default=None,
        help="Local path to write sanitized JSON shadow evaluation report",
    )

    args = parser.parse_args(raw_args)

    policy = FC27OperationsAlertPolicy()
    evaluator = FC27ShadowEvaluator(policy)

    if args.snapshot_current:
        # Load snapshot from database using reader URI or mock connection
        import psycopg

        reader_uri = _resolve_connection_uri()

        with psycopg.connect(reader_uri) as conn:
            snap = fetch_operations_status_snapshot(conn)
            snap = adapt_operations_snapshot_to_policy_input(snap, conn=conn)

            # Query durable provider attempts in rolling 24h window if permitted
            prov_attempts = None
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT attempted_at
                          FROM public.fc27_provider_request_attempts
                         WHERE attempted_at >= now() - interval '24 hours'
                         ORDER BY attempted_at ASC;
                        """
                    )
                    prov_attempts = [r[0] for r in cur.fetchall()]
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
                prov_attempts = None

            # Query active alerts
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM public.fc27_get_active_operator_alerts();")
                active_rows = cur.fetchall()

        result = evaluator.evaluate_snapshot(
            snapshot=snap,
            active_alerts=active_rows,
            provider_attempts=prov_attempts,
            conn=None,
        )

        report_dict = {
            "snapshot_timestamp": result.snapshot_timestamp.isoformat(),
            "active_alerts_count": result.active_alerts_count,
            "hypothetical_messages_projected": result.hypothetical_messages_projected,
            "decisions": [d.to_sanitized_dict() for d in result.decisions],
        }

        # Print human-readable summary
        print("=== FC27 Alert Policy Shadow Evaluation ===")
        print(f"Timestamp: {result.snapshot_timestamp.isoformat()}")
        print(f"Active Alerts: {result.active_alerts_count} | Projected Messages: {result.hypothetical_messages_projected}")
        for d in result.decisions:
            print(f"• [{d.decision.value}] {d.alert_type} ({d.component}, {d.severity}): {d.summary}")

        if args.output:
            out_path = _validate_safe_output_path(args.output)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(report_dict, indent=2), encoding="utf-8")
            print(f"\nReport written to: {out_path}")

        return 0

    elif args.replay_hours:
        import psycopg

        reader_uri = _resolve_connection_uri()

        with psycopg.connect(reader_uri) as conn:
            report = evaluator.replay_window(
                conn=conn,
                hours=args.replay_hours,
                interval_seconds=args.interval_seconds,
            )

        # Print human-readable report under 2000 chars
        print(report.format_text())

        if args.output:
            out_path = _validate_safe_output_path(args.output)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(report.to_dict(), indent=2), encoding="utf-8")
            print(f"\nReport written to: {out_path}")

        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
