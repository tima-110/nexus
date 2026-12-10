"""Health-check module for Nexus trading system."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from nexus.broker import AlpacaBroker
from nexus.config import NexusConfig, get_audit_path
from nexus.reconciler import find_position_discrepancies
from nexus.schedule.cron import get_schedule_status


@dataclass
class DoctorCheck:
    name: str
    passed: bool
    detail: str


def run_doctor(conn: sqlite3.Connection, config: NexusConfig) -> list[DoctorCheck]:
    """Run all health checks and return results."""
    checks = []
    checks.append(_check_db_valid(conn))
    checks.append(_check_alpaca_reachable(conn))
    checks.append(_check_no_orphaned_reservations(conn))
    checks.append(_check_no_stale_orders(conn))
    checks.append(_check_balance_consistent(conn))
    checks.append(_check_positions_consistent(conn))
    checks.append(_check_timestamps_iso(conn))
    checks.append(_check_audit_writable(config))
    checks.append(_check_cron_installed())
    return checks


def _check_db_valid(conn: sqlite3.Connection) -> DoctorCheck:
    """Verify expected tables exist in the database."""
    name = "db_valid"
    try:
        cursor = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
        existing = {row["name"] for row in cursor.fetchall()}
        required = {
            "broker_accounts",
            "strategies",
            "orders",
            "positions",
            "position_archive",
            "transactions",
            "reservations",
        }
        missing = required - existing
        if missing:
            return DoctorCheck(
                name=name,
                passed=False,
                detail=f"missing tables: {', '.join(sorted(missing))}",
            )
        return DoctorCheck(name=name, passed=True, detail="all tables present")
    except Exception as e:
        return DoctorCheck(name=name, passed=False, detail=str(e))


def _check_alpaca_reachable(conn: sqlite3.Connection) -> DoctorCheck:
    """Try each broker profile and verify at least one is reachable."""
    name = "alpaca_reachable"
    try:
        cursor = conn.execute("SELECT profile_name FROM broker_accounts")
        profiles = [row["profile_name"] for row in cursor.fetchall()]
        if not profiles:
            return DoctorCheck(
                name=name,
                passed=False,
                detail="no broker accounts registered",
            )
        reachable = 0
        for profile in profiles:
            try:
                AlpacaBroker(profile).get_account()
                reachable += 1
            except Exception:
                pass
        total = len(profiles)
        if reachable == 0:
            return DoctorCheck(
                name=name,
                passed=False,
                detail=f"0/{total} profiles reachable",
            )
        return DoctorCheck(
            name=name,
            passed=True,
            detail=f"{reachable}/{total} profiles reachable",
        )
    except Exception as e:
        return DoctorCheck(name=name, passed=False, detail=str(e))


def _check_no_orphaned_reservations(conn: sqlite3.Connection) -> DoctorCheck:
    """Check for reservations tied to terminal orders.

    Excludes reservations backed by an open option position
    (origin_order_id in option_positions with qty > 0).
    Matches the reconciler's cleanup logic.
    """
    name = "no_orphaned_reservations"
    try:
        cursor = conn.execute(
            "SELECT COUNT(*) as cnt FROM reservations r "
            "JOIN orders o ON r.order_id = o.id "
            "WHERE o.status IN ('filled','cancelled','expired') "
            "  AND r.order_id NOT IN ("
            "    SELECT origin_order_id FROM option_positions "
            "    WHERE origin_order_id IS NOT NULL AND qty > 0"
            "  )"
        )
        count = cursor.fetchone()["cnt"]
        if count > 0:
            return DoctorCheck(
                name=name,
                passed=False,
                detail=f"{count} orphaned reservations found",
            )
        return DoctorCheck(name=name, passed=True, detail="no orphaned reservations")
    except Exception as e:
        return DoctorCheck(name=name, passed=False, detail=str(e))


def _check_no_stale_orders(conn: sqlite3.Connection) -> DoctorCheck:
    """Check for orders stuck in submitted status for over 24 hours."""
    name = "no_stale_orders"
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        cursor = conn.execute(
            "SELECT COUNT(*) as cnt FROM orders "
            "WHERE status = 'submitted' AND created_at < ? "
            "  AND NOT (LOWER(COALESCE(time_in_force, '')) = 'gtc' AND order_type IN ('stop', 'trailing_stop', 'limit'))",
            (cutoff,),
        )
        count = cursor.fetchone()["cnt"]
        if count > 0:
            return DoctorCheck(
                name=name,
                passed=False,
                detail=f"{count} stale orders (>24h)",
            )
        return DoctorCheck(name=name, passed=True, detail="no stale orders")
    except Exception as e:
        return DoctorCheck(name=name, passed=False, detail=str(e))


def _check_balance_consistent(conn: sqlite3.Connection) -> DoctorCheck:
    """Compare strategy cash balances against transaction sums.

    The cash_balance should equal sum(transactions) including initial funding deposits.
    """
    name = "balance_consistent"
    try:
        cursor = conn.execute("SELECT id, name, cash_balance FROM strategies")
        strategies = cursor.fetchall()
        inconsistent = []
        for strat in strategies:
            tx_cursor = conn.execute(
                "SELECT COALESCE(SUM(amount), 0) as total FROM transactions "
                "WHERE strategy_id = ?",
                (strat["id"],),
            )
            expected_balance = tx_cursor.fetchone()["total"]
            drift = abs(strat["cash_balance"] - expected_balance)
            if drift > 0.01:
                inconsistent.append(f"{strat['name']} (drift=${drift:.2f})")
        if inconsistent:
            return DoctorCheck(
                name=name,
                passed=False,
                detail=f"inconsistent: {', '.join(inconsistent)}",
            )
        return DoctorCheck(name=name, passed=True, detail="all balances consistent")
    except Exception as e:
        return DoctorCheck(name=name, passed=False, detail=str(e))


def _check_positions_consistent(conn: sqlite3.Connection) -> DoctorCheck:
    """Compare aggregated Nexus positions against live broker positions per profile."""
    name = "positions_consistent"
    try:
        acct_count = conn.execute("SELECT COUNT(*) FROM broker_accounts").fetchone()[0]
        if acct_count == 0:
            return DoctorCheck(
                name=name,
                passed=True,
                detail="no broker accounts registered",
            )
        report = find_position_discrepancies(conn, include_options=True)
        parts: list[str] = []
        for eq in report.equity:
            parts.append(
                f"{eq['profile']}:{eq['symbol']} (broker={eq['broker_qty']}, nexus={eq['nexus_qty']})"
            )
        for op in report.options:
            parts.append(
                f"{op['profile']}:{op['symbol']}[{op['side']}] (broker={op['broker_qty']}, nexus={op['nexus_qty']})"
            )
        if report.unreachable:
            parts.append(f"unreachable={','.join(report.unreachable)}")

        if parts:
            return DoctorCheck(
                name=name,
                passed=False,
                detail="; ".join(parts),
            )
        return DoctorCheck(
            name=name,
            passed=True,
            detail="all equity and option positions match broker",
        )
    except Exception as e:
        return DoctorCheck(name=name, passed=False, detail=str(e))


def _check_timestamps_iso(conn: sqlite3.Connection) -> DoctorCheck:
    """Verify all timestamp columns across all tables use tz-aware ISO 8601 formatting."""
    name = "timestamps_iso"
    try:
        cursor = conn.execute(
            "SELECT m.name AS tbl, p.name AS col "
            "FROM sqlite_master m "
            "JOIN pragma_table_info(m.name) p "
            "WHERE m.type = 'table' "
            "  AND (p.name LIKE '%_at' OR p.name IN ('timestamp', 'created_at', 'updated_at', 'filled_at', 'opened_at', 'last_synced_at')) "
            "ORDER BY m.name, p.name"
        )
        failures = []
        for row in cursor.fetchall():
            tbl, col = row[0], row[1]
            cnt_cur = conn.execute(
                f'SELECT COUNT(*) AS cnt FROM "{tbl}" '
                f'WHERE "{col}" IS NOT NULL '
                f'  AND ("{col}" NOT LIKE \'%T%+00:00\' AND "{col}" NOT LIKE \'%T%Z\')'
            )
            cnt = cnt_cur.fetchone()[0]
            if cnt > 0:
                failures.append(f"{tbl}.{col} ({cnt})")
        if failures:
            return DoctorCheck(
                name=name,
                passed=False,
                detail=f"non-ISO timestamps found: {', '.join(failures)}",
            )
        return DoctorCheck(name=name, passed=True, detail="all timestamps tz-aware ISO")
    except Exception as e:
        return DoctorCheck(name=name, passed=False, detail=str(e))


def _check_audit_writable(config: NexusConfig) -> DoctorCheck:
    """Verify the audit log file can be opened for writing."""
    name = "audit_writable"
    try:
        path = get_audit_path(config)
        with open(path, "a"):
            pass
        return DoctorCheck(name=name, passed=True, detail=f"writable: {path}")
    except Exception as e:
        return DoctorCheck(name=name, passed=False, detail=str(e))


def _check_cron_installed() -> DoctorCheck:
    """Verify the reconciler cron job is installed."""
    name = "cron_installed"
    try:
        status = get_schedule_status()
        if status["installed"]:
            return DoctorCheck(
                name=name,
                passed=True,
                detail=f"installed: {status['schedule']}",
            )
        return DoctorCheck(
            name=name,
            passed=False,
            detail="reconciler cron not installed",
        )
    except Exception as e:
        return DoctorCheck(name=name, passed=False, detail=str(e))
