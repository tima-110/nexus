"""Background reconciler — periodic sweep to sync balances, orders, and detect drift."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from nexus.audit import log_event
from nexus.broker import AlpacaBroker
from nexus.config import NexusConfig, get_audit_path
from nexus.ledger import (
    archive_position,
    estimate_qty_entering_date,
    process_cancel,
    process_cancel_failed,
    process_cancel_option,
    process_cancel_pending,
    process_fill,
    process_option_lifecycle_event,
    process_paper_dividend,
    record_position_snapshots,
)
from nexus.models import OrderStatus
from nexus.occ import is_occ_symbol
from nexus.sync import sync_outstanding_orders

ET = ZoneInfo("America/New_York")

CANCEL_RETRY_LIMIT = 3
CANCELLED_TERMINAL_STATES = {"cancelled", "canceled", "expired"}
OPTION_ACTIVITY_LOOKBACK_DAYS = 14


@dataclass
class ReconcileResult:
    orders_synced: int = 0
    orders_skipped: int = 0
    bypass_orders: list[str] = field(default_factory=list)
    balance_drift: dict[str, float] = field(default_factory=dict)
    orphans_cleaned: int = 0
    positions_synced: int = 0
    ghosts_detected: list[dict] = field(default_factory=list)
    ghosts_resolved: int = 0
    cancel_failed_count: int = 0
    option_events: list[dict] = field(default_factory=list)
    dividend_events: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _is_market_hours() -> bool:
    """Check if current time is Mon-Fri 9:30-16:00 ET."""
    now = datetime.now(ET)
    # Monday=0 ... Friday=4
    if now.weekday() > 4:
        return False
    market_open = now.replace(hour=9, minute=30, second=0, microsecond=0)
    market_close = now.replace(hour=16, minute=0, second=0, microsecond=0)
    return market_open <= now < market_close


def _sync_balances(conn: sqlite3.Connection, result: ReconcileResult, dry_run: bool) -> None:
    """Step 1: Sync cash balances from broker accounts."""
    rows = conn.execute("SELECT id, profile_name, cash_balance FROM broker_accounts").fetchall()
    for row in rows:
        profile_name = row["profile_name"]
        try:
            broker = AlpacaBroker(profile_name)
            account = broker.get_account()
            broker_cash = float(account.cash)
            local_cash = float(row["cash_balance"]) if row["cash_balance"] is not None else 0.0
            drift = abs(broker_cash - local_cash)
            result.balance_drift[profile_name] = drift

            if not dry_run:
                now_iso = datetime.now(timezone.utc).isoformat()
                conn.execute(
                    "UPDATE broker_accounts SET cash_balance = ?, last_synced_at = ? WHERE id = ?",
                    (broker_cash, now_iso, row["id"]),
                )
                conn.commit()
        except RuntimeError as e:
            result.errors.append(f"balance_sync({profile_name}): {e}")


def _sync_orders(conn: sqlite3.Connection, result: ReconcileResult, strategy_name: str | None = None) -> None:
    """Step 2: Sync outstanding orders for each active strategy."""
    if strategy_name is not None:
        rows = conn.execute(
            """
            SELECT s.id AS strategy_id, ba.profile_name
            FROM strategies s
            JOIN broker_accounts ba ON s.broker_account_id = ba.id
            WHERE s.is_active = 1 AND s.name = ?
            """,
            (strategy_name,),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT s.id AS strategy_id, ba.profile_name
            FROM strategies s
            JOIN broker_accounts ba ON s.broker_account_id = ba.id
            WHERE s.is_active = 1
            """
        ).fetchall()

    for row in rows:
        strategy_id = row["strategy_id"]
        profile_name = row["profile_name"]
        try:
            broker = AlpacaBroker(profile_name)

            before_count = conn.execute(
                "SELECT COUNT(*) AS cnt FROM orders WHERE strategy_id = ? AND status IN ('submitted', 'partially_filled')",
                (strategy_id,),
            ).fetchone()["cnt"]

            sync_outstanding_orders(conn, strategy_id, broker)

            after_count = conn.execute(
                "SELECT COUNT(*) AS cnt FROM orders WHERE strategy_id = ? AND status IN ('submitted', 'partially_filled')",
                (strategy_id,),
            ).fetchone()["cnt"]

            result.orders_synced += before_count - after_count
        except RuntimeError:
            result.orders_skipped += 1


def _detect_bypass_orders(conn: sqlite3.Connection, result: ReconcileResult) -> None:
    """Step 3: Detect orders placed outside Nexus (no nx- prefix)."""
    rows = conn.execute("SELECT id, profile_name FROM broker_accounts").fetchall()
    for row in rows:
        profile_name = row["profile_name"]
        try:
            broker = AlpacaBroker(profile_name)
            open_orders = broker.list_orders("open")
            for order in open_orders:
                if order.client_order_id is None or not order.client_order_id.startswith("nx-"):
                    result.bypass_orders.append(order.broker_order_id)
        except RuntimeError as e:
            result.errors.append(f"bypass_detection({profile_name}): {e}")


def _sync_position_prices(
    conn: sqlite3.Connection, result: ReconcileResult, dry_run: bool
) -> None:
    """Step 3b: Sync avg_entry_price from broker for positions where it is NULL."""
    rows = conn.execute(
        "SELECT s.id AS strategy_id, ba.profile_name"
        " FROM strategies s JOIN broker_accounts ba ON s.broker_account_id = ba.id"
        " WHERE s.is_active = 1"
    ).fetchall()
    now_iso = datetime.now(timezone.utc).isoformat()
    for row in rows:
        try:
            broker = AlpacaBroker(row["profile_name"])
            positions = broker.get_positions()
            for pos in positions:
                if not dry_run:
                    cur = conn.execute(
                        "UPDATE positions SET avg_entry_price = ?, updated_at = ?"
                        " WHERE strategy_id = ? AND symbol = ? AND avg_entry_price IS NULL",
                        (float(pos.avg_entry_price), now_iso, row["strategy_id"], pos.symbol),
                    )
                    result.positions_synced += cur.rowcount
            if not dry_run:
                conn.commit()
        except RuntimeError as e:
            result.errors.append(f"position_price_sync({row['profile_name']}): {e}")


def _sync_unrecorded_broker_fills(
    conn: sqlite3.Connection,
    result: ReconcileResult,
    dry_run: bool,
    strategy_name: str | None = None,
) -> None:
    """Step 3c-1: Detect and ingest fills and closed legs executed on the broker that are missing from orders."""
    if strategy_name is not None:
        rows = conn.execute(
            "SELECT s.id AS strategy_id, s.name AS strategy_name, ba.id AS broker_account_id, ba.profile_name "
            "FROM strategies s JOIN broker_accounts ba ON s.broker_account_id = ba.id "
            "WHERE s.is_active = 1 AND s.name = ?",
            (strategy_name,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT s.id AS strategy_id, s.name AS strategy_name, ba.id AS broker_account_id, ba.profile_name "
            "FROM strategies s JOIN broker_accounts ba ON s.broker_account_id = ba.id "
            "WHERE s.is_active = 1"
        ).fetchall()

    processed_profiles: set[str] = set()
    for row in rows:
        profile_name = row["profile_name"]
        if profile_name in processed_profiles:
            continue
        processed_profiles.add(profile_name)

        try:
            broker = AlpacaBroker(profile_name)
            closed_orders = broker.list_orders(status="closed")
            for bo in closed_orders:
                existing = None
                if bo.broker_order_id:
                    existing = conn.execute(
                        "SELECT id, status, filled_qty FROM orders WHERE broker_order_id = ?",
                        (bo.broker_order_id,),
                    ).fetchone()
                if existing is None and bo.client_order_id:
                    existing = conn.execute(
                        "SELECT id, status, filled_qty FROM orders WHERE client_order_id = ?",
                        (bo.client_order_id,),
                    ).fetchone()

                if existing is not None:
                    # If exists in DB with an unrecorded full or partial fill, book the fill
                    has_txn = (
                        conn.execute(
                            "SELECT 1 FROM transactions WHERE order_id = ?",
                            (existing["id"],),
                        ).fetchone()
                        is not None
                    )
                    is_terminal_with_fill = (
                        bo.status == OrderStatus.filled
                        or bo.status in CANCELLED_TERMINAL_STATES
                    ) and bool(bo.filled_qty)
                    if (
                        is_terminal_with_fill
                        and not has_txn
                        and (
                            existing["status"] != OrderStatus.filled
                            or not existing["filled_qty"]
                        )
                    ):
                        if dry_run:
                            result.orders_synced += 1
                        else:
                            filled_at = bo.filled_at or datetime.now(timezone.utc).isoformat()
                            filled_avg = float(bo.filled_avg_price or 0.0)
                            final_status = (
                                OrderStatus.filled
                                if bo.status == OrderStatus.filled
                                else (
                                    OrderStatus.expired
                                    if bo.status == OrderStatus.expired
                                    else OrderStatus.cancelled
                                )
                            )
                            if is_occ_symbol(bo.symbol):
                                process_option_fill(
                                    conn,
                                    existing["id"],
                                    bo.filled_qty,
                                    filled_avg,
                                    filled_at,
                                    filled_side=bo.side,
                                    final_status=final_status,
                                )
                            else:
                                process_fill(
                                    conn,
                                    existing["id"],
                                    bo.filled_qty,
                                    filled_avg,
                                    filled_at,
                                    final_status=final_status,
                                )
                            result.orders_synced += 1
                    continue

                if bo.status != OrderStatus.filled and bo.status not in CANCELLED_TERMINAL_STATES:
                    continue

                # Determine strategy_id
                strat_id: int | None = None
                cid = bo.client_order_id or ""
                if cid.startswith("ww-"):
                    s_row = conn.execute("SELECT id FROM strategies WHERE name = 'whale_walk'").fetchone()
                    if s_row:
                        strat_id = s_row["id"]
                elif cid.startswith("nx-"):
                    parts = cid.split("-")
                    if len(parts) >= 2:
                        prefix = parts[1]
                        s_row = conn.execute("SELECT id FROM strategies WHERE name LIKE ?", (f"{prefix}%",)).fetchone()
                        if s_row:
                            strat_id = s_row["id"]

                parent_order_id: int | None = None
                if strat_id is None:
                    cand = conn.execute(
                        "SELECT id, strategy_id FROM orders WHERE symbol = ? AND strategy_id IN ("
                        "SELECT id FROM strategies WHERE broker_account_id = (SELECT id FROM broker_accounts WHERE profile_name = ?)"
                        ") ORDER BY id DESC LIMIT 1",
                        (bo.symbol, profile_name),
                    ).fetchone()
                    if cand:
                        strat_id = cand["strategy_id"]
                        parent_order_id = cand["id"]
                else:
                    cand = conn.execute(
                        "SELECT id FROM orders WHERE symbol = ? AND strategy_id = ? AND side != ? ORDER BY id DESC LIMIT 1",
                        (bo.symbol, strat_id, bo.side),
                    ).fetchone()
                    if cand:
                        parent_order_id = cand["id"]

                if strat_id is None:
                    continue

                if dry_run:
                    result.orders_synced += 1
                    continue

                now_iso = datetime.now(timezone.utc).isoformat()
                submitted_at = bo.submitted_at or now_iso

                if (bo.status == OrderStatus.filled or bo.status in CANCELLED_TERMINAL_STATES) and bo.filled_qty:
                    filled_at = bo.filled_at or now_iso
                    filled_avg = float(bo.filled_avg_price or 0.0)
                    final_status = (
                        OrderStatus.filled
                        if bo.status == OrderStatus.filled
                        else (
                            OrderStatus.expired
                            if bo.status == OrderStatus.expired
                            else OrderStatus.cancelled
                        )
                    )
                    cur = conn.execute(
                        "INSERT INTO orders ("
                        "  strategy_id, symbol, side, qty, order_type, status, client_order_id,"
                        "  broker_order_id, parent_order_id, time_in_force, order_class,"
                        "  asset_class, filled_qty, filled_avg_price, filled_at, actor, created_at, updated_at"
                        ") VALUES (?, ?, ?, ?, 'limit', 'submitted', ?, ?, ?, 'gtc', 'bracket', 'equity', 0, 0, NULL, 'system:reconciler', ?, ?)",
                        (strat_id, bo.symbol, bo.side, bo.qty, bo.client_order_id, bo.broker_order_id, parent_order_id, submitted_at, now_iso),
                    )
                    new_order_id = cur.lastrowid
                    conn.commit()
                    process_fill(
                        conn,
                        new_order_id,
                        bo.filled_qty,
                        filled_avg,
                        filled_at,
                        final_status=final_status,
                    )
                    result.orders_synced += 1

                elif bo.status in CANCELLED_TERMINAL_STATES and parent_order_id is not None:
                    # Ingest canceled leg for complete blotter audit
                    conn.execute(
                        "INSERT INTO orders ("
                        "  strategy_id, symbol, side, qty, order_type, status, client_order_id,"
                        "  broker_order_id, parent_order_id, time_in_force, order_class,"
                        "  asset_class, filled_qty, filled_avg_price, filled_at, actor, created_at, updated_at"
                        ") VALUES (?, ?, ?, ?, 'limit', 'cancelled', ?, ?, ?, 'gtc', 'bracket', 'equity', 0, NULL, NULL, 'system:reconciler', ?, ?)",
                        (strat_id, bo.symbol, bo.side, bo.qty, bo.client_order_id, bo.broker_order_id, parent_order_id, submitted_at, now_iso),
                    )
                    conn.commit()

        except RuntimeError as e:
            result.errors.append(f"unrecorded_fills_sync({profile_name}): {e}")


def _sync_broker_positions(
    conn: sqlite3.Connection,
    result: ReconcileResult,
    dry_run: bool,
    audit_path=None,
    strategy_name: str | None = None,
) -> None:
    """Step 3c: Reconcile local positions against broker ground truth.

    If a position exists in Nexus but the broker reports 0 shares / no position,
    archive it into `position_archive` (never hard-delete) and log an audit event.
    Verifies `get_account()` succeeds per profile before trusting `get_positions()`.
    """
    if strategy_name is not None:
        rows = conn.execute(
            "SELECT s.id AS strategy_id, s.name AS strategy_name, ba.profile_name "
            "FROM strategies s JOIN broker_accounts ba ON s.broker_account_id = ba.id "
            "WHERE s.is_active = 1 AND s.name = ?",
            (strategy_name,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT s.id AS strategy_id, s.name AS strategy_name, ba.profile_name "
            "FROM strategies s JOIN broker_accounts ba ON s.broker_account_id = ba.id "
            "WHERE s.is_active = 1"
        ).fetchall()

    profile_cache: dict[str, dict] = {}
    profile_errors: set[str] = set()

    for row in rows:
        strategy_id = row["strategy_id"]
        strat_name = row["strategy_name"]
        profile_name = row["profile_name"]
        if profile_name in profile_errors:
            continue

        if profile_name not in profile_cache:
            try:
                broker = AlpacaBroker(profile_name)
                # Confirm broker account is genuinely reachable before trusting an empty list.
                broker.get_account()
                profile_cache[profile_name] = {p.symbol: p for p in broker.get_positions()}
            except RuntimeError as e:
                profile_errors.add(profile_name)
                result.errors.append(f"broker_position_sync({profile_name}): {e}")
                continue

        broker_positions = profile_cache[profile_name]
        local_positions = conn.execute(
            "SELECT id, symbol, qty, avg_entry_price FROM positions WHERE strategy_id = ?",
            (strategy_id,),
        ).fetchall()
        for lp in local_positions:
            sym = lp["symbol"]
            bp = broker_positions.get(sym)
            if bp is None or float(bp.qty) == 0.0:
                if not dry_run:
                    archive_position(
                        conn,
                        lp["id"],
                        "reconcile_broker_flat",
                        actor="system:reconciler",
                    )
                    conn.execute(
                        "DELETE FROM reservations WHERE order_id IN ("
                        "SELECT id FROM orders WHERE strategy_id = ? AND symbol = ?)",
                        (strategy_id, sym),
                    )
                    conn.commit()
                    if audit_path is not None:
                        log_event(audit_path, {
                            "event": "position_archived",
                            "strategy": strat_name,
                            "strategy_id": strategy_id,
                            "symbol": sym,
                            "qty": lp["qty"],
                            "avg_entry_price": lp["avg_entry_price"],
                            "reason": "reconcile_broker_flat",
                            "actor": "system:reconciler",
                        })
                    result.positions_synced += 1


def _sync_option_lifecycle_events(
    conn: sqlite3.Connection,
    result: ReconcileResult,
    dry_run: bool,
    audit_path,
    strategy_name: str | None = None,
) -> None:
    """Step 3d: Apply broker option expiry / assignment / exercise events.

    These arrive in the account activity feed (OPEXP / OPASN / OPEXC), never as
    orders, so order-based sync cannot see them. Each event is matched to the
    open `option_positions` row for that contract on the same broker profile and
    applied through `process_option_lifecycle_event` (idempotent per activity).
    """
    query = (
        "SELECT s.id AS strategy_id, ba.profile_name FROM strategies s "
        "JOIN broker_accounts ba ON s.broker_account_id = ba.id WHERE s.is_active = 1"
    )
    params: tuple = ()
    if strategy_name is not None:
        query += " AND s.name = ?"
        params = (strategy_name,)
    rows = conn.execute(query, params).fetchall()

    after = (datetime.now(timezone.utc) - timedelta(days=OPTION_ACTIVITY_LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    processed_profiles: set[str] = set()
    for row in rows:
        profile_name = row["profile_name"]
        if profile_name in processed_profiles:
            continue
        processed_profiles.add(profile_name)
        profile_strategy_ids = [r["strategy_id"] for r in rows if r["profile_name"] == profile_name]

        try:
            activities = AlpacaBroker(profile_name).list_option_activities(after)
        except RuntimeError as e:
            result.errors.append(f"option_lifecycle_sync({profile_name}): {e}")
            continue

        for act in activities:
            if conn.execute(
                "SELECT 1 FROM option_lifecycle_events WHERE activity_id = ?",
                (act.activity_id,),
            ).fetchone():
                continue

            placeholders = ",".join("?" * len(profile_strategy_ids))
            candidates = conn.execute(
                "SELECT id, strategy_id, symbol, qty, opened_at FROM option_positions "
                f"WHERE symbol = ? AND qty > 0 AND strategy_id IN ({placeholders})",
                (act.symbol, *profile_strategy_ids),
            ).fetchall()
            # A position opened after the event is a different holding of a
            # (re-used) contract; the event does not apply to it.
            candidates = [
                c for c in candidates
                if not c["opened_at"] or _parse_ts(c["opened_at"]) <= _parse_ts(act.created_at)
            ]
            if not candidates:
                continue  # not tracked by Nexus (already closed or other owner)
            if len(candidates) > 1:
                result.errors.append(
                    f"option_lifecycle_sync: {act.activity_type} {act.symbol} matches "
                    f"{len(candidates)} strategies; resolve manually"
                )
                continue

            cand = candidates[0]
            if dry_run:
                result.option_events.append({
                    "activity_id": act.activity_id,
                    "activity_type": act.activity_type,
                    "symbol": act.symbol,
                    "qty": act.qty,
                    "status": "would_apply",
                })
                continue

            try:
                summary = process_option_lifecycle_event(
                    conn, act.activity_id, act.activity_type, cand["id"], act.qty
                )
            except ValueError as e:
                conn.rollback()
                result.errors.append(
                    f"option_lifecycle_sync: {act.activity_type} {act.symbol}: {e}"
                )
                continue
            result.option_events.append(summary)
            log_event(audit_path, {"event": "option_lifecycle_applied", **summary})


def _parse_ts(value: str) -> datetime:
    """Parse an ISO timestamp (naive values are treated as UTC)."""
    ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _sync_paper_dividends(
    conn: sqlite3.Connection,
    result: ReconcileResult,
    dry_run: bool,
    audit_path,
    strategy_name: str | None = None,
    simulate_paper_dividends: bool = True,
    lookback_days: int = 30,
) -> None:
    """Step 3e: Record EOD equity snapshots and simulate cash dividends on paper accounts."""
    now_et = datetime.now(ET)
    today_et = now_et.date().isoformat()

    if not dry_run and now_et.weekday() <= 4 and now_et.hour >= 16:
        record_position_snapshots(conn, today_et, strategy_name=strategy_name)

    if not simulate_paper_dividends:
        return

    query = (
        "SELECT s.id AS strategy_id, s.name AS strategy_name, ba.profile_name "
        "FROM strategies s "
        "JOIN broker_accounts ba ON s.broker_account_id = ba.id "
        "WHERE s.is_active = 1"
    )
    params: tuple = ()
    if strategy_name is not None:
        query += " AND s.name = ?"
        params = (strategy_name,)
    rows = conn.execute(query, params).fetchall()
    if not rows:
        return

    start_et = (now_et.date() - timedelta(days=max(1, lookback_days))).isoformat()
    by_profile: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        by_profile.setdefault(row["profile_name"], []).append(row)

    for profile_name, strat_rows in by_profile.items():
        broker = AlpacaBroker(profile_name)
        try:
            acct = broker.get_account()
        except RuntimeError as e:
            result.errors.append(f"paper_dividend_sync({profile_name}): {e}")
            continue

        if not acct.is_paper:
            continue

        strat_map = {r["strategy_id"]: r["strategy_name"] for r in strat_rows}
        sids = list(strat_map.keys())
        placeholders = ",".join("?" * len(sids))
        sym_rows = conn.execute(
            f"""
            SELECT DISTINCT strategy_id, symbol FROM (
                SELECT strategy_id, symbol FROM positions
                WHERE strategy_id IN ({placeholders}) AND qty != 0
                UNION
                SELECT strategy_id, symbol FROM position_snapshots
                WHERE strategy_id IN ({placeholders}) AND snapshot_date >= ?
                UNION
                SELECT strategy_id, symbol FROM orders
                WHERE strategy_id IN ({placeholders})
                  AND status = 'filled'
                  AND COALESCE(asset_class, 'equity') = 'equity'
                UNION
                SELECT strategy_id, symbol FROM position_archive
                WHERE strategy_id IN ({placeholders})
                  AND asset_class = 'equity'
            )
            """,
            (*sids, *sids, start_et, *sids, *sids),
        ).fetchall()

        if not sym_rows:
            continue

        symbols_by_strat: dict[int, set[str]] = {}
        all_symbols: set[str] = set()
        for sr in sym_rows:
            sym = str(sr["symbol"]).strip().upper()
            if not sym:
                continue
            symbols_by_strat.setdefault(sr["strategy_id"], set()).add(sym)
            all_symbols.add(sym)

        if not all_symbols:
            continue

        try:
            dividends = broker.list_cash_dividends(sorted(all_symbols), start_et, today_et)
        except RuntimeError as e:
            result.errors.append(f"paper_dividend_sync({profile_name}): {e}")
            continue

        for div in dividends:
            if div.payable_date > today_et:
                continue
            for sid, syms in symbols_by_strat.items():
                if div.symbol not in syms:
                    continue
                if conn.execute(
                    "SELECT 1 FROM dividend_events WHERE corporate_action_id = ? AND strategy_id = ?",
                    (div.corporate_action_id, sid),
                ).fetchone():
                    continue

                qty = estimate_qty_entering_date(conn, sid, div.symbol, div.ex_date)
                if qty == 0:
                    continue

                rate_f = float(div.rate)
                amount = round(qty * rate_f, 2)
                if abs(amount) < 0.01:
                    continue

                sname = strat_map[sid]
                if dry_run:
                    result.dividend_events.append({
                        "corporate_action_id": div.corporate_action_id,
                        "strategy": sname,
                        "strategy_id": sid,
                        "symbol": div.symbol,
                        "ex_date": div.ex_date,
                        "payable_date": div.payable_date,
                        "qty": qty,
                        "rate": rate_f,
                        "amount": amount,
                        "status": "would_apply",
                    })
                    continue

                summary = process_paper_dividend(
                    conn,
                    corporate_action_id=div.corporate_action_id,
                    strategy_id=sid,
                    symbol=div.symbol,
                    ex_date=div.ex_date,
                    payable_date=div.payable_date,
                    qty=qty,
                    rate=rate_f,
                )
                if summary.get("status") == "applied":
                    summary["strategy"] = sname
                    result.dividend_events.append(summary)
                    log_event(audit_path, {"event": "paper_dividend_applied", **summary})


def _cleanup_orphan_reservations(
    conn: sqlite3.Connection, result: ReconcileResult, dry_run: bool
) -> None:
    """Step 4: Remove reservations tied to terminal-state orders."""
    orphans = conn.execute(
        """
        SELECT r.id, r.order_id
        FROM reservations r
        JOIN orders o ON r.order_id = o.id
        WHERE o.status IN ('filled', 'cancelled', 'cancel_failed', 'expired')
          AND r.order_id NOT IN (
            SELECT origin_order_id FROM option_positions
            WHERE origin_order_id IS NOT NULL AND qty > 0
          )
        """
    ).fetchall()

    count = len(orphans)
    if count > 0 and not dry_run:
        orphan_ids = [r["id"] for r in orphans]
        placeholders = ",".join("?" * len(orphan_ids))
        conn.execute(f"DELETE FROM reservations WHERE id IN ({placeholders})", orphan_ids)
        conn.commit()

    result.orphans_cleaned = count


def _sync_cancellation_state(
    conn: sqlite3.Connection,
    result: ReconcileResult,
    dry_run: bool,
    audit_path,
) -> None:
    """Step 5: Reconcile cancellation state against the broker.

    Cross-checks Nexus orders in cancellation-related states against the
    broker's open orders:

    - `cancelled` (Nexus) + still open on broker → ghost. Re-issue cancel.
      On broker failure, bump `cancel_attempts`; promote to `cancel_failed`
      after CANCEL_RETRY_LIMIT attempts.
    - `cancel_pending` (Nexus) + cancelled/expired on broker → finalize via
      `process_cancel`.
    - `cancel_pending` (Nexus) + still open on broker → re-issue cancel,
      bump `cancel_attempts`; promote to `cancel_failed` after the limit.
    - `cancel_failed` (Nexus) → skip (manual intervention required). Logged
      via audit.

    One `list_orders(status='open')` call per broker profile (deduplicated
    across strategies).
    """
    # Collect candidate orders grouped by broker profile.
    rows = conn.execute(
        """
        SELECT o.id, o.broker_order_id, o.status, o.symbol, o.strategy_id,
               o.cancel_attempts, s.name AS strategy_name,
               ba.profile_name AS profile_name
        FROM orders o
        JOIN strategies s ON o.strategy_id = s.id
        JOIN broker_accounts ba ON s.broker_account_id = ba.id
        WHERE o.status IN ('cancelled', 'cancel_pending', 'cancel_failed')
          AND o.broker_order_id IS NOT NULL
        """
    ).fetchall()

    if not rows:
        return

    # Group by profile to issue one list_orders call per profile.
    by_profile: dict[str, list] = {}
    for row in rows:
        by_profile.setdefault(row["profile_name"], []).append(row)

    for profile_name, profile_rows in by_profile.items():
        try:
            broker = AlpacaBroker(profile_name)
            open_orders = broker.list_orders("open")
        except RuntimeError as exc:
            result.errors.append(f"cancellation_sync({profile_name}): {exc}")
            continue

        open_ids = {o.broker_order_id for o in open_orders if o.broker_order_id}

        for row in profile_rows:
            order_id = row["id"]
            broker_order_id = row["broker_order_id"]
            status = row["status"]
            attempts = row["cancel_attempts"] or 0
            ghost_record = {
                "order_id": order_id,
                "broker_order_id": broker_order_id,
                "symbol": row["symbol"],
                "strategy": row["strategy_name"],
                "profile": profile_name,
                "local_status": status,
                "broker_open": broker_order_id in open_ids,
            }

            if status == "cancel_failed":
                # Already exhausted retries — skip.
                result.ghosts_detected.append({**ghost_record, "action": "skipped"})
                continue

            if not ghost_record["broker_open"]:
                # Broker says it's not open. Verify it's actually terminal,
                # otherwise we might race with a fill that just happened.
                # If we can't determine, leave it alone.
                if status == "cancel_pending":
                    # Re-check broker state via direct get to be sure.
                    try:
                        state = broker.get_order(broker_order_id)
                        if state.status in CANCELLED_TERMINAL_STATES:
                            if not dry_run:
                                has_txn = (
                                    conn.execute(
                                        "SELECT 1 FROM transactions WHERE order_id = ?",
                                        (order_id,),
                                    ).fetchone()
                                    is not None
                                )
                                if state.filled_qty and state.filled_qty > 0 and not has_txn:
                                    filled_at = state.filled_at or datetime.now(timezone.utc).isoformat()
                                    filled_avg = float(state.filled_avg_price or 0.0)
                                    final_status = (
                                        OrderStatus.expired
                                        if state.status == OrderStatus.expired
                                        else OrderStatus.cancelled
                                    )
                                    if is_occ_symbol(row["symbol"]):
                                        process_option_fill(
                                            conn,
                                            order_id,
                                            state.filled_qty,
                                            filled_avg,
                                            filled_at,
                                            filled_side=state.side,
                                            final_status=final_status,
                                        )
                                    else:
                                        process_fill(
                                            conn,
                                            order_id,
                                            state.filled_qty,
                                            filled_avg,
                                            filled_at,
                                            final_status=final_status,
                                        )
                                elif is_occ_symbol(row["symbol"]):
                                    process_cancel_option(conn, order_id)
                                else:
                                    process_cancel(conn, order_id)
                                log_event(audit_path, {
                                    "event": "ghost_order_resolved",
                                    "order_id": order_id,
                                    "broker_order_id": broker_order_id,
                                    "symbol": row["symbol"],
                                    "strategy": row["strategy_name"],
                                    "action": "confirmed_cancelled",
                                })
                            result.ghosts_detected.append({**ghost_record, "action": "confirmed_cancelled"})
                            result.ghosts_resolved += 1
                        # else: it's filled or otherwise terminal locally
                        # — process_fill/process_cancel already handles that
                        # in the eager-sync path.
                    except RuntimeError as exc:
                        result.errors.append(
                            f"cancellation_sync.get_order({broker_order_id}): {exc}"
                        )
                # For `cancelled` + not-open: nothing to do, DB is correct.
                # For `cancel_failed` + not-open: should not happen (broker
                # caught up), but nothing to do either.
                continue

            # Ghost detected: Nexus says cancelled/pending, broker still open.
            result.ghosts_detected.append({**ghost_record, "action": "re_cancel_attempted"})

            if dry_run:
                continue

            re_cancel_error: str | None = None
            try:
                broker.cancel_order(broker_order_id)
            except RuntimeError as exc:
                re_cancel_error = str(exc)

            if re_cancel_error is not None:
                # Broker rejected the re-cancel. Bump counter via process_cancel_pending
                # (which increments cancel_attempts), then promote to cancel_failed
                # if we've hit the retry limit.
                process_cancel_pending(conn, order_id)
                new_attempts = attempts + 1
                if new_attempts >= CANCEL_RETRY_LIMIT:
                    process_cancel_failed(conn, order_id)
                    log_event(audit_path, {
                        "event": "cancel_failed",
                        "order_id": order_id,
                        "broker_order_id": broker_order_id,
                        "symbol": row["symbol"],
                        "strategy": row["strategy_name"],
                        "cancel_attempts": new_attempts,
                        "reason": f"re_cancel_failed: {re_cancel_error}",
                    })
                    result.cancel_failed_count += 1
                    result.ghosts_detected.append({
                        **ghost_record,
                        "action": "promoted_to_cancel_failed",
                    })
                else:
                    log_event(audit_path, {
                        "event": "ghost_order_detected",
                        "order_id": order_id,
                        "broker_order_id": broker_order_id,
                        "symbol": row["symbol"],
                        "strategy": row["strategy_name"],
                        "cancel_attempts": new_attempts,
                        "action": "re_cancel_failed",
                        "error": re_cancel_error,
                    })
                continue

            # Re-cancel sent. Mark this sweep as resolved; if the broker
            # confirms on the next sweep, eager-sync/process_cancel will
            # finalize the DB state. We don't flip status to 'cancelled'
            # here — we only flip when we *see* the broker confirm.
            log_event(audit_path, {
                "event": "ghost_order_detected",
                "order_id": order_id,
                "broker_order_id": broker_order_id,
                "symbol": row["symbol"],
                "strategy": row["strategy_name"],
                "cancel_attempts": attempts,
                "action": "re_cancelled",
            })
            result.ghosts_resolved += 1


def run_reconcile(
    conn: sqlite3.Connection,
    config: NexusConfig,
    dry_run: bool = False,
    strategy_name: str | None = None,
) -> ReconcileResult:
    """Run a full reconciliation sweep.

    Args:
        conn: SQLite connection with Row row_factory.
        config: Nexus configuration (includes reconciler settings).
        dry_run: If True, report what would change without modifying data.
        strategy_name: If provided, only reconcile orders for this strategy.

    Returns:
        ReconcileResult summarizing actions taken.
    """
    result = ReconcileResult()
    market_hours_only = config.reconciler.market_hours_only
    outside_market = market_hours_only and not _is_market_hours()
    audit_path = get_audit_path(config)

    # Step 1: Balance sync (skip outside market hours if configured)
    if not outside_market:
        _sync_balances(conn, result, dry_run)

    # Step 2: Order sync (always runs)
    _sync_orders(conn, result, strategy_name=strategy_name)

    # Step 3: Bypass detection (skip outside market hours if configured)
    if not outside_market:
        _detect_bypass_orders(conn, result)

    # Step 3b: Sync NULL avg_entry_price from broker (always runs)
    _sync_position_prices(conn, result, dry_run)

    # Step 3c-1: Ingest unrecorded broker fills / child legs (always runs)
    _sync_unrecorded_broker_fills(conn, result, dry_run, strategy_name=strategy_name)

    # Step 3c: Reconcile closed positions against broker ground truth (always runs)
    _sync_broker_positions(
        conn, result, dry_run, audit_path=audit_path, strategy_name=strategy_name
    )

    # Step 3d: Option expiry / assignment / exercise from the activity feed
    _sync_option_lifecycle_events(conn, result, dry_run, audit_path, strategy_name=strategy_name)

    # Step 3e: Paper-mode cash dividend simulation + EOD position snapshots
    _sync_paper_dividends(
        conn,
        result,
        dry_run,
        audit_path,
        strategy_name=strategy_name,
        simulate_paper_dividends=config.reconciler.simulate_paper_dividends,
        lookback_days=config.reconciler.dividend_lookback_days,
    )

    # Step 4: Orphan cleanup (skip outside market hours if configured)
    if not outside_market:
        _cleanup_orphan_reservations(conn, result, dry_run)

    # Step 5: Cancellation-state sync (always runs — safety net for ghost
    # orders. Critical correctness; should never be gated by market hours.)
    _sync_cancellation_state(conn, result, dry_run, audit_path)

    return result


@dataclass
class PositionDiscrepancyReport:
    equity: list[dict] = field(default_factory=list)
    options: list[dict] = field(default_factory=list)
    unreachable: list[str] = field(default_factory=list)


def find_position_discrepancies(
    conn: sqlite3.Connection,
    profile_filter: str | None = None,
    include_options: bool = True,
) -> PositionDiscrepancyReport:
    """Compare live Alpaca positions against Nexus open positions per broker profile."""
    report = PositionDiscrepancyReport()
    query = "SELECT id, profile_name FROM broker_accounts"
    params: tuple = ()
    if profile_filter is not None:
        query += " WHERE profile_name = ?"
        params = (profile_filter,)
    query += " ORDER BY id"

    accounts = conn.execute(query, params).fetchall()
    for acct in accounts:
        acct_id = acct["id"]
        profile = acct["profile_name"]
        try:
            broker = AlpacaBroker(profile)
            broker_eq_list = broker.get_positions()
            broker_opt_list = broker.list_option_positions() if include_options else []
        except RuntimeError:
            report.unreachable.append(profile)
            continue

        broker_eq: dict[str, dict] = {}
        for p in broker_eq_list:
            q = int(p.qty)
            if q == 0:
                continue
            if p.symbol not in broker_eq:
                broker_eq[p.symbol] = {
                    "qty": q,
                    "avg_entry_price": float(p.avg_entry_price),
                    "current_price": float(p.current_price),
                }
            else:
                broker_eq[p.symbol]["qty"] += q

        nexus_eq_rows = conn.execute(
            "SELECT p.symbol, COALESCE(SUM(p.qty), 0) AS qty "
            "FROM positions p "
            "JOIN strategies s ON p.strategy_id = s.id "
            "WHERE s.broker_account_id = ? AND s.is_active = 1 AND p.qty != 0 "
            "GROUP BY p.symbol",
            (acct_id,),
        ).fetchall()
        nexus_eq = {r["symbol"]: int(r["qty"]) for r in nexus_eq_rows}

        for sym in sorted(set(broker_eq) | set(nexus_eq)):
            b_info = broker_eq.get(sym)
            b_qty = b_info["qty"] if b_info else 0
            n_qty = nexus_eq.get(sym, 0)
            if b_qty != n_qty:
                report.equity.append({
                    "profile": profile,
                    "broker_account_id": acct_id,
                    "symbol": sym,
                    "broker_qty": b_qty,
                    "nexus_qty": n_qty,
                    "delta": b_qty - n_qty,
                    "avg_entry_price": b_info["avg_entry_price"] if b_info else None,
                    "current_price": b_info["current_price"] if b_info else None,
                })

        if include_options:
            broker_opt: dict[tuple[str, str], dict] = {}
            for op in broker_opt_list:
                q = abs(int(op.qty))
                if q == 0:
                    continue
                key = (op.symbol, op.side.lower())
                if key not in broker_opt:
                    broker_opt[key] = {
                        "qty": q,
                        "underlying": op.underlying,
                        "option_right": op.option_right,
                        "strike": float(op.strike),
                        "expiry": op.expiry,
                        "avg_entry_price": float(op.avg_entry_price),
                    }
                else:
                    broker_opt[key]["qty"] += q

            nexus_opt_rows = conn.execute(
                "SELECT op.symbol, LOWER(op.side) AS side, COALESCE(SUM(op.qty), 0) AS qty, "
                "MAX(op.underlying) AS underlying, MAX(op.option_right) AS option_right, "
                "MAX(op.strike) AS strike, MAX(op.expiry) AS expiry "
                "FROM option_positions op "
                "JOIN strategies s ON op.strategy_id = s.id "
                "WHERE s.broker_account_id = ? AND s.is_active = 1 AND op.qty > 0 "
                "GROUP BY op.symbol, LOWER(op.side)",
                (acct_id,),
            ).fetchall()
            nexus_opt = {(r["symbol"], r["side"]): r for r in nexus_opt_rows}

            for key in sorted(set(broker_opt) | set(nexus_opt)):
                sym, side = key
                b_info = broker_opt.get(key)
                n_row = nexus_opt.get(key)
                b_qty = b_info["qty"] if b_info else 0
                n_qty = int(n_row["qty"]) if n_row else 0
                if b_qty != n_qty:
                    report.options.append({
                        "profile": profile,
                        "broker_account_id": acct_id,
                        "symbol": sym,
                        "side": side,
                        "underlying": (b_info or n_row)["underlying"],
                        "option_right": (b_info or n_row)["option_right"],
                        "strike": float((b_info or n_row)["strike"]),
                        "expiry": (b_info or n_row)["expiry"],
                        "broker_qty": b_qty,
                        "nexus_qty": n_qty,
                        "delta": b_qty - n_qty,
                        "avg_entry_price": b_info["avg_entry_price"] if b_info else None,
                    })

    return report


def infer_position_owner(
    conn: sqlite3.Connection,
    broker_account_id: int,
    symbol: str,
    asset_class: str = "equity",
) -> tuple[int | None, str | None, str | None, str]:
    """Infer unambiguous owning active strategy for a missing broker position.

    Returns (strategy_id, strategy_name, opened_at, source_or_reason).
    If unambiguous, strategy_id is non-None. Otherwise strategy_id is None and
    source_or_reason explains why (no history or ambiguous multiple strategies).
    """
    # 1. Check position_archive for active strategies on this broker account
    arch_rows = conn.execute(
        "SELECT DISTINCT pa.strategy_id, s.name AS strategy_name, "
        "MAX(pa.opened_at) AS opened_at "
        "FROM position_archive pa "
        "JOIN strategies s ON pa.strategy_id = s.id "
        "WHERE s.broker_account_id = ? AND s.is_active = 1 "
        "  AND pa.symbol = ? AND pa.asset_class = ? "
        "GROUP BY pa.strategy_id, s.name",
        (broker_account_id, symbol, asset_class),
    ).fetchall()
    if len(arch_rows) == 1:
        r = arch_rows[0]
        return r["strategy_id"], r["strategy_name"], r["opened_at"], "position_archive"
    if len(arch_rows) > 1:
        names = ", ".join(sorted(r["strategy_name"] for r in arch_rows))
        return None, None, None, f"ambiguous archive history ({names})"

    # 2. Check filled orders for this exact symbol on this broker account
    ord_rows = conn.execute(
        "SELECT o.strategy_id, s.name AS strategy_name, MAX(o.filled_at) AS filled_at "
        "FROM orders o "
        "JOIN strategies s ON o.strategy_id = s.id "
        "WHERE s.broker_account_id = ? AND s.is_active = 1 "
        "  AND o.symbol = ? AND o.status = 'filled' "
        "GROUP BY o.strategy_id, s.name",
        (broker_account_id, symbol),
    ).fetchall()

    # 3. For equities, also check option lifecycle assignment/exercise notes or events
    tx_rows = []
    if asset_class == "equity":
        tx_rows = conn.execute(
            "SELECT t.strategy_id, s.name AS strategy_name, MAX(t.created_at) AS created_at "
            "FROM transactions t "
            "JOIN strategies s ON t.strategy_id = s.id "
            "WHERE s.broker_account_id = ? AND s.is_active = 1 "
            "  AND t.type IN ('assign_buy_shares', 'exercise_buy_shares', 'assign_sell_shares', 'exercise_sell_shares') "
            "  AND t.note LIKE ? "
            "GROUP BY t.strategy_id, s.name",
            (broker_account_id, f"% {symbol} %"),
        ).fetchall()

    candidates: dict[int, tuple[str, str | None, str]] = {}
    for r in ord_rows:
        candidates[r["strategy_id"]] = (r["strategy_name"], r["filled_at"], "filled_orders")
    for r in tx_rows:
        if r["strategy_id"] not in candidates:
            candidates[r["strategy_id"]] = (r["strategy_name"], r["created_at"], "option_assignment")

    if len(candidates) == 1:
        sid, (sname, opened, src) = next(iter(candidates.items()))
        return sid, sname, opened, src
    if len(candidates) > 1:
        names = ", ".join(sorted(v[0] for v in candidates.values()))
        return None, None, None, f"ambiguous history ({names})"

    return None, None, None, "no matching order/archive history"
