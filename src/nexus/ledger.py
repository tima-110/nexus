"""Ledger: reservations, transactions, and balance mutations."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from nexus.models import (
    OrderSide,
    OrderStatus,
    TransactionType,
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def create_reservation(
    conn: sqlite3.Connection, strategy_id: int, order_id: int, amount: float
) -> int:
    """Insert a cash reservation for a buy order. Returns reservation ID."""
    cur = conn.execute(
        "INSERT INTO reservations (strategy_id, order_id, amount, created_at) VALUES (?, ?, ?, ?)",
        (strategy_id, order_id, amount, _now()),
    )
    return cur.lastrowid


def release_reservation(conn: sqlite3.Connection, order_id: int) -> None:
    """Delete the reservation associated with an order (called on fill or cancel)."""
    conn.execute("DELETE FROM reservations WHERE order_id = ?", (order_id,))


def reserve_shares(
    conn: sqlite3.Connection, strategy_id: int, symbol: str, qty: int
) -> None:
    """Increment reserved_qty on a position for a sell order."""
    conn.execute(
        "UPDATE positions SET reserved_qty = reserved_qty + ?, updated_at = ? "
        "WHERE strategy_id = ? AND symbol = ?",
        (qty, _now(), strategy_id, symbol),
    )


def release_shares(
    conn: sqlite3.Connection, strategy_id: int, symbol: str, qty: int
) -> None:
    """Decrement reserved_qty on a position (called on close fill or cancel)."""
    conn.execute(
        "UPDATE positions SET reserved_qty = MAX(0, reserved_qty - ?), updated_at = ? "
        "WHERE strategy_id = ? AND symbol = ?",
        (qty, _now(), strategy_id, symbol),
    )


def record_transaction(
    conn: sqlite3.Connection,
    strategy_id: int,
    order_id: int | None,
    txn_type: str,
    amount: float,
    actor: str,
    note: str | None = None,
) -> int:
    """Insert a transaction record AND update strategy.cash_balance. Returns transaction ID.

    amount is positive for credits (sell proceeds, deposits), negative for debits (buy cost,
    withdrawals).
    """
    cur = conn.execute(
        "INSERT INTO transactions (strategy_id, order_id, type, amount, actor, note, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (strategy_id, order_id, txn_type, amount, actor, note, _now()),
    )
    conn.execute(
        "UPDATE strategies SET cash_balance = cash_balance + ? WHERE id = ?",
        (amount, strategy_id),
    )
    return cur.lastrowid


def archive_position(
    conn: sqlite3.Connection,
    position_id: int,
    reason: str,
    actor: str = "system",
    closed_at: str | None = None,
) -> int | None:
    """Snapshot an equity position into position_archive and remove the active row."""
    row = conn.execute(
        "SELECT p.*, s.name AS strategy_name FROM positions p "
        "LEFT JOIN strategies s ON p.strategy_id = s.id WHERE p.id = ?",
        (position_id,),
    ).fetchone()
    if row is None:
        return None
    now = _now()
    side = "short" if (row["qty"] or 0) < 0 else "long"
    cur = conn.execute(
        "INSERT INTO position_archive ("
        "  original_position_id, strategy_id, strategy_name, asset_class, symbol,"
        "  side, qty, avg_entry_price, opened_at, closed_at, archive_reason, actor, archived_at"
        ") VALUES (?, ?, ?, 'equity', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            row["id"],
            row["strategy_id"],
            row["strategy_name"],
            row["symbol"],
            side,
            row["qty"],
            row["avg_entry_price"],
            row["opened_at"],
            closed_at or now,
            reason,
            actor,
            now,
        ),
    )
    conn.execute("DELETE FROM positions WHERE id = ?", (position_id,))
    return cur.lastrowid


def archive_option_position(
    conn: sqlite3.Connection,
    option_position_id: int,
    reason: str,
    actor: str = "system",
    closed_at: str | None = None,
) -> int | None:
    """Snapshot an option position into position_archive and remove the active row."""
    row = conn.execute(
        "SELECT op.*, s.name AS strategy_name FROM option_positions op "
        "LEFT JOIN strategies s ON op.strategy_id = s.id WHERE op.id = ?",
        (option_position_id,),
    ).fetchone()
    if row is None:
        return None
    now = _now()
    cur = conn.execute(
        "INSERT INTO position_archive ("
        "  original_position_id, strategy_id, strategy_name, asset_class, symbol,"
        "  underlying, option_right, side, qty, avg_entry_price, strike, expiry,"
        "  origin_order_id, opened_at, closed_at, archive_reason, actor, archived_at"
        ") VALUES (?, ?, ?, 'option', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            row["id"],
            row["strategy_id"],
            row["strategy_name"],
            row["symbol"],
            row["underlying"],
            row["option_right"],
            row["side"],
            row["qty"],
            row["avg_entry_price"],
            row["strike"],
            row["expiry"],
            row["origin_order_id"],
            row["opened_at"],
            closed_at or now,
            reason,
            actor,
            now,
        ),
    )
    conn.execute("DELETE FROM option_positions WHERE id = ?", (option_position_id,))
    return cur.lastrowid


def update_position_on_fill(
    conn: sqlite3.Connection,
    strategy_id: int,
    symbol: str,
    side: str,
    qty: int,
    price: float,
    actor: str = "system",
    close_reason: str = "fill_close",
) -> None:
    """Create or update position record after a fill.

    Handles four transitions:
    1. Buy when flat or long (qty >= 0): open/increase long position, update avg_entry_price.
    2. Buy when short (qty < 0): buy-to-cover; increase qty toward 0 (archive row if >= 0).
    3. Sell when long (qty > 0): close/reduce long position; decrease qty toward 0 (archive row if <= 0).
    4. Sell when flat or short (qty <= 0): open/increase short position (negative qty), update avg_entry_price.
    """
    now = _now()
    if side == OrderSide.buy:
        row = conn.execute(
            "SELECT id, qty, avg_entry_price FROM positions WHERE strategy_id = ? AND symbol = ?",
            (strategy_id, symbol),
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO positions (strategy_id, symbol, qty, reserved_qty, avg_entry_price, "
                "opened_at, updated_at) VALUES (?, ?, ?, 0, ?, ?, ?)",
                (strategy_id, symbol, qty, price, now, now),
            )
        elif row["qty"] < 0:
            # Buy-to-cover an existing short position
            new_qty = row["qty"] + qty
            if new_qty >= 0:
                archive_position(conn, row["id"], close_reason, actor=actor, closed_at=now)
                if new_qty > 0:
                    conn.execute(
                        "INSERT INTO positions (strategy_id, symbol, qty, reserved_qty, avg_entry_price, "
                        "opened_at, updated_at) VALUES (?, ?, ?, 0, ?, ?, ?)",
                        (strategy_id, symbol, new_qty, price, now, now),
                    )
            else:
                conn.execute(
                    "UPDATE positions SET qty = ?, updated_at = ? "
                    "WHERE strategy_id = ? AND symbol = ?",
                    (new_qty, now, strategy_id, symbol),
                )
        else:
            old_qty = row["qty"]
            old_avg = row["avg_entry_price"] or 0.0
            new_qty = old_qty + qty
            new_avg = ((old_qty * old_avg) + (qty * price)) / new_qty if new_qty > 0 else price
            conn.execute(
                "UPDATE positions SET qty = ?, avg_entry_price = ?, updated_at = ? "
                "WHERE strategy_id = ? AND symbol = ?",
                (new_qty, new_avg, now, strategy_id, symbol),
            )
    else:
        # sell side
        row = conn.execute(
            "SELECT id, qty, avg_entry_price FROM positions WHERE strategy_id = ? AND symbol = ?",
            (strategy_id, symbol),
        ).fetchone()
        if row is None:
            # Open new short position (negative qty)
            conn.execute(
                "INSERT INTO positions (strategy_id, symbol, qty, reserved_qty, avg_entry_price, "
                "opened_at, updated_at) VALUES (?, ?, ?, 0, ?, ?, ?)",
                (strategy_id, symbol, -qty, price, now, now),
            )
        elif row["qty"] <= 0:
            # Increase existing short position
            old_abs = abs(row["qty"])
            old_avg = row["avg_entry_price"] or 0.0
            new_abs = old_abs + qty
            new_avg = ((old_abs * old_avg) + (qty * price)) / new_abs if new_abs > 0 else price
            conn.execute(
                "UPDATE positions SET qty = ?, avg_entry_price = ?, updated_at = ? "
                "WHERE strategy_id = ? AND symbol = ?",
                (-new_abs, new_avg, now, strategy_id, symbol),
            )
        else:
            # Close/reduce existing long position
            new_qty = row["qty"] - qty
            if new_qty <= 0:
                archive_position(conn, row["id"], close_reason, actor=actor, closed_at=now)
                if new_qty < 0:
                    conn.execute(
                        "INSERT INTO positions (strategy_id, symbol, qty, reserved_qty, avg_entry_price, "
                        "opened_at, updated_at) VALUES (?, ?, ?, 0, ?, ?, ?)",
                        (strategy_id, symbol, new_qty, price, now, now),
                    )
            else:
                conn.execute(
                    "UPDATE positions SET qty = ?, updated_at = ? "
                    "WHERE strategy_id = ? AND symbol = ?",
                    (new_qty, now, strategy_id, symbol),
                )


def process_fill(
    conn: sqlite3.Connection,
    order_id: int,
    filled_qty: int,
    filled_avg_price: float,
    filled_at: str,
    final_status: OrderStatus | str = OrderStatus.filled,
) -> None:
    """Atomic processing of an order fill (full fill, or partial fill before cancel/expire).

    Steps:
    1. Fetch the order row
    2. Update order: status=final_status, filled_qty, filled_avg_price, filled_at, updated_at
    3. Release reservation (cash reservation for opening orders; share reservation for closing orders)
    4. Record transaction (buy: negative amount; sell: positive)
    5. Update position (long or short)
    6. Commit
    """
    order = conn.execute(
        "SELECT strategy_id, symbol, side, qty, actor FROM orders WHERE id = ?",
        (order_id,),
    ).fetchone()
    if order is None:
        raise ValueError(f"order {order_id} not found")

    strategy_id = order["strategy_id"]
    symbol = order["symbol"]
    side = order["side"]
    order_qty = order["qty"]
    actor = order["actor"] or "system"

    # Step 2: update order status
    conn.execute(
        "UPDATE orders SET status = ?, filled_qty = ?, filled_avg_price = ?, "
        "filled_at = ?, updated_at = ? WHERE id = ?",
        (final_status, filled_qty, filled_avg_price, filled_at, _now(), order_id),
    )

    # Step 3: release reservation (cash reservation if present, otherwise share reservation)
    has_cash_res = (
        conn.execute("SELECT 1 FROM reservations WHERE order_id = ?", (order_id,)).fetchone()
        is not None
    )
    if has_cash_res:
        release_reservation(conn, order_id)
    else:
        release_shares(conn, strategy_id, symbol, order_qty)

    # Step 4: record transaction
    fill_value = filled_qty * filled_avg_price
    if side == OrderSide.buy:
        amount = -fill_value
        txn_type = TransactionType.fill_buy
    else:
        amount = fill_value
        txn_type = TransactionType.fill_sell

    record_transaction(conn, strategy_id, order_id, txn_type, amount, actor)

    # Step 5: update position
    update_position_on_fill(
        conn, strategy_id, symbol, side, filled_qty, filled_avg_price, actor=actor
    )

    # Step 6: commit
    conn.commit()


def process_cancel(conn: sqlite3.Connection, order_id: int) -> None:
    """Process order cancellation.

    Steps:
    1. Fetch order row
    2. Update order: status='cancelled', cancel_attempts=0, updated_at
    3. Release reservation (cash reservation if present, otherwise share reservation)
    4. Commit
    """
    order = conn.execute(
        "SELECT strategy_id, symbol, side, qty FROM orders WHERE id = ?",
        (order_id,),
    ).fetchone()
    if order is None:
        raise ValueError(f"order {order_id} not found")

    strategy_id = order["strategy_id"]
    symbol = order["symbol"]
    qty = order["qty"]

    # Step 2: update order status
    conn.execute(
        "UPDATE orders SET status = ?, cancel_attempts = 0, updated_at = ? WHERE id = ?",
        (OrderStatus.cancelled, _now(), order_id),
    )

    # Step 3: release reservation (cash reservation if present, otherwise share reservation)
    has_cash_res = (
        conn.execute("SELECT 1 FROM reservations WHERE order_id = ?", (order_id,)).fetchone()
        is not None
    )
    if has_cash_res:
        release_reservation(conn, order_id)
    else:
        release_shares(conn, strategy_id, symbol, qty)

    # Step 4: commit
    conn.commit()


def process_cancel_option(conn: sqlite3.Connection, order_id: int) -> None:
    """Process option order cancellation.

    For option sells (short opens), releases the assignment reservation
    (strike * 100 * qty). For option buys, releases the cash reservation.
    """
    order = conn.execute(
        "SELECT strategy_id, symbol, side, qty FROM orders WHERE id = ?",
        (order_id,),
    ).fetchone()
    if order is None:
        raise ValueError(f"order {order_id} not found")

    strategy_id = order["strategy_id"]
    symbol = order["symbol"]
    side = order["side"]
    qty = order["qty"]

    # Step 2: update order status
    conn.execute(
        "UPDATE orders SET status = ?, cancel_attempts = 0, updated_at = ? WHERE id = ?",
        (OrderStatus.cancelled, _now(), order_id),
    )

    # Step 3: release reservation
    if side == OrderSide.buy:
        release_reservation(conn, order_id)
    else:
        # Option sell cancelled — release assignment reservation
        release_reservation(conn, order_id)

    # Step 4: commit
    conn.commit()


_CONTRACT_MULTIPLIER = 100


def _option_fill_value(qty: int, price: float) -> float:
    """Compute notional value of an option fill: qty * price * 100."""
    return float(qty * price * _CONTRACT_MULTIPLIER)


def process_option_fill(
    conn: sqlite3.Connection,
    order_id: int,
    filled_qty: int,
    filled_avg_price: float,
    filled_at: str,
    filled_side: str | None = None,
    final_status: OrderStatus | str = OrderStatus.filled,
) -> None:
    """Atomic processing of an option order fill.

    Handles four cases:
    1. Sell fill → short opened (credit premium, create option_position)
    2. Buy fill  → short closed (debit premium, reduce/remove option_position)
    3. Buy fill  → long opened (debit premium, create option_position)
    4. Sell fill → long closed (credit premium, reduce/remove option_position)

    For short positions (case 1): reserves the assignment obligation
    (strike * 100 * qty) and does NOT release it on fill — it's held until
    the position is closed via case 2.

    Args:
        filled_side: Override the order's side (used when the broker reports
            a different side than what we stored, e.g. buy-to-close).
    """
    order = conn.execute(
        "SELECT strategy_id, symbol, side, qty, actor FROM orders WHERE id = ?",
        (order_id,),
    ).fetchone()
    if order is None:
        raise ValueError(f"order {order_id} not found")

    strategy_id = order["strategy_id"]
    symbol = order["symbol"]
    side = filled_side or order["side"]
    actor = order["actor"] or "system"

    # Parse OCC to get option details
    from nexus.occ import parse_occ_symbol
    parsed = parse_occ_symbol(symbol)
    right = parsed["right"]
    strike = parsed["strike"]
    expiry = parsed["expiry"]
    underlying = parsed["root"]

    now = _now()
    premium_value = _option_fill_value(filled_qty, filled_avg_price)

    # Update order status
    conn.execute(
        "UPDATE orders SET status = ?, filled_qty = ?, filled_avg_price = ?, "
        "filled_at = ?, updated_at = ? WHERE id = ?",
        (final_status, filled_qty, filled_avg_price, filled_at, now, order_id),
    )

    if side == OrderSide.sell:
        # Selling an option: we open a short (collect premium)
        # OR close a long (pay back premium)
        existing_long = conn.execute(
            "SELECT id, qty, avg_entry_price FROM option_positions"
            " WHERE strategy_id = ? AND symbol = ? AND side = 'long' AND qty > 0",
            (strategy_id, symbol),
        ).fetchone()

        if existing_long:
            # Closing a long position
            old_qty = existing_long["qty"]
            new_qty = old_qty - filled_qty
            if new_qty <= 0:
                archive_option_position(
                    conn, existing_long["id"], "option_close", actor=actor, closed_at=now
                )
            else:
                conn.execute(
                    "UPDATE option_positions SET qty = ?, updated_at = ? WHERE id = ?",
                    (new_qty, now, existing_long["id"]),
                )
            # Credit: premium received on close
            amount = premium_value
            txn_type = f"close_{right}"
        else:
            # Opening a short position
            conn.execute(
                """INSERT INTO option_positions
                   (strategy_id, symbol, underlying, option_right, side, qty,
                    avg_entry_price, strike, expiry, origin_order_id, opened_at, updated_at)
                   VALUES (?, ?, ?, ?, 'short', ?, ?, ?, ?, ?, ?, ?)""",
                (strategy_id, symbol, underlying, right, filled_qty,
                 filled_avg_price, strike, expiry, order_id, now, now),
            )
            if filled_qty < (order["qty"] or 0):
                conn.execute(
                    "UPDATE reservations SET amount = ? WHERE order_id = ?",
                    (float(strike * _CONTRACT_MULTIPLIER * filled_qty), order_id),
                )
            amount = premium_value
            txn_type = f"open_short_{right}"

    else:
        # Buying an option: we close a short (pay premium)
        # OR open a long (pay premium)
        existing_short = conn.execute(
            "SELECT id, qty, avg_entry_price, origin_order_id FROM option_positions"
            " WHERE strategy_id = ? AND symbol = ? AND side = 'short' AND qty > 0",
            (strategy_id, symbol),
        ).fetchone()

        if existing_short:
            # Closing a short position — release the assignment reservation
            # that was created under the original sell order
            origin_order_id = existing_short["origin_order_id"]
            old_qty = existing_short["qty"]
            new_qty = old_qty - filled_qty
            if new_qty <= 0:
                archive_option_position(
                    conn, existing_short["id"], "option_close", actor=actor, closed_at=now
                )
            else:
                conn.execute(
                    "UPDATE option_positions SET qty = ?, updated_at = ? WHERE id = ?",
                    (new_qty, now, existing_short["id"]),
                )
            # Release the assignment reservation keyed to the original sell order
            if origin_order_id is not None:
                conn.execute(
                    "DELETE FROM reservations WHERE order_id = ?",
                    (origin_order_id,),
                )
            # Debit: premium paid to close
            amount = -premium_value
            txn_type = f"close_short_{right}"
        else:
            # Opening a long position
            conn.execute(
                """INSERT INTO option_positions
                   (strategy_id, symbol, underlying, option_right, side, qty,
                    avg_entry_price, strike, expiry, opened_at, updated_at)
                   VALUES (?, ?, ?, ?, 'long', ?, ?, ?, ?, ?, ?)""",
                (strategy_id, symbol, underlying, right, filled_qty,
                 filled_avg_price, strike, expiry, now, now),
            )
            amount = -premium_value
            txn_type = f"open_long_{right}"

    # Record transaction
    record_transaction(conn, strategy_id, order_id, txn_type, amount, actor)

    # Release the buy order's own cash reservation (premium cost)
    if side == OrderSide.buy:
        conn.execute("DELETE FROM reservations WHERE order_id = ?", (order_id,))

    conn.commit()


# (option side, right) -> side of the resulting equity trade at the strike
_LIFECYCLE_EQUITY_SIDE = {
    ("short", "put"): OrderSide.buy,    # assigned: must buy shares
    ("short", "call"): OrderSide.sell,  # assigned: must deliver shares
    ("long", "put"): OrderSide.sell,    # exercised: sell shares
    ("long", "call"): OrderSide.buy,    # exercised: buy shares
}


def process_option_lifecycle_event(
    conn: sqlite3.Connection,
    activity_id: str,
    activity_type: str,
    option_position_id: int,
    qty: int,
    actor: str = "system:reconciler",
) -> dict:
    """Apply a broker option expiry / assignment / exercise to the ledger.

    activity_type:
        OPEXP - contract expired worthless (short or long); no equity leg.
        OPASN - short leg assigned; equity leg at the strike.
        OPEXC - long leg exercised; equity leg at the strike.

    Premium was already booked when the option was opened, so the option
    transaction itself is zero-amount (audit trail only). Any equity leg is
    booked as a debit/credit of strike * 100 * qty and updates `positions`.
    Short-leg collateral (the reservation keyed to the opening order) is
    released. Idempotent on `activity_id`. Commits on success; raises
    ValueError (nothing committed by this function) on inconsistent state.

    Returns a summary dict describing what was applied.
    """
    if activity_type not in ("OPEXP", "OPASN", "OPEXC"):
        raise ValueError(f"unsupported option activity type {activity_type!r}")

    if conn.execute(
        "SELECT 1 FROM option_lifecycle_events WHERE activity_id = ?", (activity_id,)
    ).fetchone():
        return {"activity_id": activity_id, "status": "already_processed"}

    pos = conn.execute(
        "SELECT id, strategy_id, symbol, underlying, option_right, side, qty, strike, "
        "origin_order_id FROM option_positions WHERE id = ?",
        (option_position_id,),
    ).fetchone()
    if pos is None:
        raise ValueError(f"option position {option_position_id} not found")

    side = pos["side"]
    right = pos["option_right"]
    if activity_type == "OPASN" and side != "short":
        raise ValueError(f"assignment reported for non-short position {pos['symbol']}")
    if activity_type == "OPEXC" and side != "long":
        raise ValueError(f"exercise reported for non-long position {pos['symbol']}")

    strategy_id = pos["strategy_id"]
    old_qty = pos["qty"]
    applied_qty = min(qty, old_qty)
    if applied_qty <= 0:
        raise ValueError(f"nothing to apply for {pos['symbol']} (qty={qty})")
    new_qty = old_qty - applied_qty
    now = _now()

    # Equity leg first so a failure leaves nothing partially applied.
    shares = applied_qty * _CONTRACT_MULTIPLIER
    strike = float(pos["strike"])
    equity_side = None
    if activity_type != "OPEXP":
        equity_side = _LIFECYCLE_EQUITY_SIDE[(side, right)]
        if equity_side == OrderSide.sell:
            held = conn.execute(
                "SELECT qty FROM positions WHERE strategy_id = ? AND symbol = ?",
                (strategy_id, pos["underlying"]),
            ).fetchone()
            if held is None or held["qty"] < shares:
                raise ValueError(
                    f"cannot deliver {shares} {pos['underlying']} for {pos['symbol']}: "
                    f"ledger holds {held['qty'] if held else 0}"
                )
            if side == "short":
                release_shares(conn, strategy_id, pos["underlying"], shares)

    label = {"OPEXP": "expire", "OPASN": "assign", "OPEXC": "exercise"}[activity_type]

    # Option position + collateral
    if new_qty <= 0:
        archive_option_position(
            conn, pos["id"], f"option_{label}", actor=actor, closed_at=now
        )
    else:
        conn.execute(
            "UPDATE option_positions SET qty = ?, updated_at = ? WHERE id = ?",
            (new_qty, now, pos["id"]),
        )
    if side == "short" and pos["origin_order_id"] is not None:
        if new_qty <= 0:
            conn.execute(
                "DELETE FROM reservations WHERE order_id = ?", (pos["origin_order_id"],)
            )
        else:
            conn.execute(
                "UPDATE reservations SET amount = amount * ? / ? WHERE order_id = ?",
                (new_qty, old_qty, pos["origin_order_id"]),
            )

    record_transaction(
        conn, strategy_id, pos["origin_order_id"], f"{label}_{side}_{right}", 0.0, actor,
        note=f"{activity_type} {pos['symbol']} x{applied_qty} (activity {activity_id})",
    )

    equity_amount = 0.0
    if equity_side is not None:
        update_position_on_fill(
            conn,
            strategy_id,
            pos["underlying"],
            equity_side,
            shares,
            strike,
            actor=actor,
            close_reason=f"option_{label}",
        )
        equity_amount = shares * strike if equity_side == OrderSide.sell else -shares * strike
        record_transaction(
            conn, strategy_id, pos["origin_order_id"],
            f"{label}_{equity_side.value}_shares", equity_amount, actor,
            note=f"{equity_side.value} {shares} {pos['underlying']} @ {strike:.2f} "
                 f"via {pos['symbol']} (activity {activity_id})",
        )

    conn.execute(
        "INSERT INTO option_lifecycle_events "
        "(activity_id, strategy_id, activity_type, symbol, qty, processed_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (activity_id, strategy_id, activity_type, pos["symbol"], applied_qty, now),
    )
    conn.commit()
    return {
        "activity_id": activity_id,
        "status": "applied",
        "activity_type": activity_type,
        "strategy_id": strategy_id,
        "symbol": pos["symbol"],
        "underlying": pos["underlying"],
        "qty": applied_qty,
        "equity_side": equity_side.value if equity_side else None,
        "shares": shares if equity_side else 0,
        "strike": strike,
        "cash_effect": equity_amount,
    }


def process_cancel_pending(conn: sqlite3.Connection, order_id: int) -> None:
    """Mark an order as cancel_pending and bump cancel_attempts.

    Unlike process_cancel, this does NOT release the reservation — the
    broker order is still open and the shares/cash remain committed there.
    The reconciler (or a subsequent user-initiated retry) will call
    process_cancel once the broker confirms cancellation.
    """
    order = conn.execute(
        "SELECT id FROM orders WHERE id = ?", (order_id,)
    ).fetchone()
    if order is None:
        raise ValueError(f"order {order_id} not found")

    conn.execute(
        "UPDATE orders SET status = ?, cancel_attempts = COALESCE(cancel_attempts, 0) + 1, "
        "updated_at = ? WHERE id = ?",
        (OrderStatus.cancel_pending, _now(), order_id),
    )
    conn.commit()


def process_cancel_failed(conn: sqlite3.Connection, order_id: int) -> None:
    """Move a cancel_pending order to cancel_failed after exhausting retries.

    Does NOT release the reservation — the broker order is still open and
    consuming shares/cash. Manual intervention required.
    """
    order = conn.execute(
        "SELECT id FROM orders WHERE id = ?", (order_id,)
    ).fetchone()
    if order is None:
        raise ValueError(f"order {order_id} not found")

    conn.execute(
        "UPDATE orders SET status = ?, updated_at = ? WHERE id = ?",
        (OrderStatus.cancel_failed, _now(), order_id),
    )
    conn.commit()


def restore_equity_position(
    conn: sqlite3.Connection,
    strategy_id: int,
    symbol: str,
    qty: int,
    avg_entry_price: float,
    opened_at: str | None = None,
    adjust_cash: bool = False,
    actor: str = "cli:position_reconcile",
    note: str | None = None,
) -> dict:
    """Restore or top up an equity position from broker ground truth.

    Adds *qty* shares (positive for long, negative for short) to the strategy's
    `positions` row for *symbol* (inserting if missing). When *adjust_cash* is
    False (the default, when cash was already debited on original fill/assign),
    records a $0.00 audit adjustment transaction so `balance_consistent` holds.
    """
    if qty == 0:
        raise ValueError("restore quantity must be non-zero")

    now = _now()
    existing = conn.execute(
        "SELECT id, qty, avg_entry_price, opened_at FROM positions "
        "WHERE strategy_id = ? AND symbol = ?",
        (strategy_id, symbol),
    ).fetchone()

    if existing is None:
        eff_opened = opened_at or now
        conn.execute(
            "INSERT INTO positions (strategy_id, symbol, qty, reserved_qty, avg_entry_price, "
            "opened_at, updated_at) VALUES (?, ?, ?, 0, ?, ?, ?)",
            (strategy_id, symbol, qty, avg_entry_price, eff_opened, now),
        )
        new_qty = qty
        action = "inserted"
    else:
        old_qty = existing["qty"] or 0
        new_qty = old_qty + qty
        if new_qty == 0:
            archive_position(
                conn, existing["id"], "reconcile_restore_flat", actor=actor, closed_at=now
            )
            action = "archived_flat"
        else:
            old_avg = existing["avg_entry_price"]
            if old_qty != 0 and old_avg is not None and (old_qty > 0) == (qty > 0):
                new_avg = (
                    (abs(old_qty) * float(old_avg)) + (abs(qty) * avg_entry_price)
                ) / abs(new_qty)
            else:
                new_avg = avg_entry_price
            conn.execute(
                "UPDATE positions SET qty = ?, avg_entry_price = ?, updated_at = ? "
                "WHERE id = ?",
                (new_qty, new_avg, now, existing["id"]),
            )
            action = "updated"

    cash_delta = -(qty * avg_entry_price) if adjust_cash else 0.0
    tx_note = note or (
        f"Restore {qty:+d} {symbol} @ ${avg_entry_price:.4f}"
        + (" (cash adjusted)" if adjust_cash else " (ledger cash unchanged)")
    )
    record_transaction(
        conn,
        strategy_id,
        None,
        TransactionType.adjustment.value,
        cash_delta,
        actor,
        note=tx_note,
    )
    conn.commit()
    return {
        "asset_class": "equity",
        "strategy_id": strategy_id,
        "symbol": symbol,
        "restored_qty": qty,
        "new_qty": new_qty,
        "avg_entry_price": avg_entry_price,
        "cash_delta": cash_delta,
        "action": action,
    }


def restore_option_position(
    conn: sqlite3.Connection,
    strategy_id: int,
    symbol: str,
    underlying: str,
    option_right: str,
    side: str,
    qty: int,
    avg_entry_price: float,
    strike: float,
    expiry: str,
    opened_at: str | None = None,
    adjust_cash: bool = False,
    actor: str = "cli:position_reconcile",
    note: str | None = None,
) -> dict:
    """Restore or top up an option position from broker ground truth."""
    if qty <= 0:
        raise ValueError("option restore quantity must be positive")
    if side not in ("short", "long"):
        raise ValueError(f"invalid option side {side!r}")

    now = _now()
    existing = conn.execute(
        "SELECT id, qty, avg_entry_price, side FROM option_positions "
        "WHERE strategy_id = ? AND symbol = ?",
        (strategy_id, symbol),
    ).fetchone()

    if existing is None:
        eff_opened = opened_at or now
        conn.execute(
            "INSERT INTO option_positions "
            "(strategy_id, symbol, underlying, option_right, side, qty, "
            "avg_entry_price, strike, expiry, opened_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                strategy_id,
                symbol,
                underlying,
                option_right,
                side,
                qty,
                avg_entry_price,
                strike,
                expiry,
                eff_opened,
                now,
            ),
        )
        new_qty = qty
        action = "inserted"
    else:
        old_qty = existing["qty"] or 0
        old_avg = float(existing["avg_entry_price"] or 0.0)
        new_qty = old_qty + qty
        new_avg = ((old_qty * old_avg) + (qty * avg_entry_price)) / new_qty if new_qty > 0 else avg_entry_price
        conn.execute(
            "UPDATE option_positions SET qty = ?, avg_entry_price = ?, updated_at = ? "
            "WHERE id = ?",
            (new_qty, new_avg, now, existing["id"]),
        )
        action = "updated"

    premium_value = _option_fill_value(qty, avg_entry_price)
    if adjust_cash:
        cash_delta = premium_value if side == "short" else -premium_value
    else:
        cash_delta = 0.0

    tx_note = note or (
        f"Restore {side} {qty}x {symbol} @ ${avg_entry_price:.4f}"
        + (" (cash adjusted)" if adjust_cash else " (ledger cash unchanged)")
    )
    record_transaction(
        conn,
        strategy_id,
        None,
        TransactionType.adjustment.value,
        cash_delta,
        actor,
        note=tx_note,
    )
    conn.commit()
    return {
        "asset_class": "option",
        "strategy_id": strategy_id,
        "symbol": symbol,
        "side": side,
        "restored_qty": qty,
        "new_qty": new_qty,
        "avg_entry_price": avg_entry_price,
        "cash_delta": cash_delta,
        "action": action,
    }


_ET_ZONE = ZoneInfo("America/New_York")


def _parse_iso_utc(value: str) -> datetime:
    ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return ts.astimezone(UTC) if ts.tzinfo else ts.replace(tzinfo=UTC)


def record_position_snapshots(
    conn: sqlite3.Connection,
    snapshot_date: str,
    strategy_name: str | None = None,
) -> int:
    """Persist end-of-day equity position snapshots for active strategies."""
    now = _now()
    if strategy_name is not None:
        rows = conn.execute(
            "SELECT p.strategy_id, p.symbol, p.qty "
            "FROM positions p "
            "JOIN strategies s ON p.strategy_id = s.id "
            "WHERE s.is_active = 1 AND s.name = ? AND p.qty != 0",
            (strategy_name,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT p.strategy_id, p.symbol, p.qty "
            "FROM positions p "
            "JOIN strategies s ON p.strategy_id = s.id "
            "WHERE s.is_active = 1 AND p.qty != 0"
        ).fetchall()

    for row in rows:
        conn.execute(
            "INSERT INTO position_snapshots (snapshot_date, strategy_id, symbol, qty, created_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(snapshot_date, strategy_id, symbol) DO UPDATE SET "
            "qty = excluded.qty, created_at = excluded.created_at",
            (snapshot_date, row["strategy_id"], row["symbol"], int(row["qty"]), now),
        )
    conn.commit()
    return len(rows)


def estimate_qty_entering_date(
    conn: sqlite3.Connection,
    strategy_id: int,
    symbol: str,
    target_date: str,
) -> int:
    """Return share quantity held by *strategy_id* in *symbol* entering *target_date* (00:00 ET).

    Uses EOD `position_snapshots` strictly prior to *target_date* when no fills occurred
    between the snapshot and *target_date*, otherwise walks backward from current
    `positions.qty` across fills and option assignment/exercise equity transfers.
    """
    strat = conn.execute(
        "SELECT created_at FROM strategies WHERE id = ?", (strategy_id,)
    ).fetchone()
    if strat and strat["created_at"]:
        created_et = _parse_iso_utc(strat["created_at"]).astimezone(_ET_ZONE).date()
        if created_et.isoformat() >= target_date:
            return 0

    target_d = datetime.strptime(target_date, "%Y-%m-%d").date()
    cutoff_utc = datetime(
        target_d.year, target_d.month, target_d.day, 0, 0, 0, tzinfo=_ET_ZONE
    ).astimezone(UTC)

    ord_rows = conn.execute(
        "SELECT side, filled_qty, filled_at FROM orders "
        "WHERE strategy_id = ? AND symbol = ? AND status = 'filled' "
        "  AND COALESCE(asset_class, 'equity') = 'equity' "
        "  AND COALESCE(filled_qty, 0) > 0 AND filled_at IS NOT NULL",
        (strategy_id, symbol),
    ).fetchall()

    assign_rows = conn.execute(
        "SELECT type, note, created_at FROM transactions "
        "WHERE strategy_id = ? "
        "  AND type IN ('assign_buy_shares', 'exercise_buy_shares', 'assign_sell_shares', 'exercise_sell_shares') "
        "  AND note LIKE ?",
        (strategy_id, f"% {symbol} %"),
    ).fetchall()

    # Check if an EOD snapshot prior to target_date has no subsequent activity before target_date
    snap = conn.execute(
        "SELECT snapshot_date, qty FROM position_snapshots "
        "WHERE strategy_id = ? AND symbol = ? AND snapshot_date < ? "
        "ORDER BY snapshot_date DESC LIMIT 1",
        (strategy_id, symbol, target_date),
    ).fetchone()
    if snap is not None:
        snap_d = datetime.strptime(snap["snapshot_date"], "%Y-%m-%d").date()
        snap_eod_utc = datetime(
            snap_d.year, snap_d.month, snap_d.day, 16, 0, 0, tzinfo=_ET_ZONE
        ).astimezone(UTC)
        has_between_fills = any(
            snap_eod_utc <= _parse_iso_utc(r["filled_at"]) < cutoff_utc
            for r in ord_rows
        ) or any(
            snap_eod_utc <= _parse_iso_utc(r["created_at"]) < cutoff_utc
            for r in assign_rows
            if r["created_at"]
        )
        if not has_between_fills:
            return int(snap["qty"])

    pos_row = conn.execute(
        "SELECT qty FROM positions WHERE strategy_id = ? AND symbol = ?",
        (strategy_id, symbol),
    ).fetchone()
    qty = int(pos_row["qty"]) if pos_row else 0

    for row in ord_rows:
        if _parse_iso_utc(row["filled_at"]) >= cutoff_utc:
            delta = int(row["filled_qty"])
            if str(row["side"]).lower() == "buy":
                qty -= delta
            else:
                qty += delta

    for row in assign_rows:
        if not row["created_at"] or _parse_iso_utc(row["created_at"]) < cutoff_utc:
            continue
        parts = str(row["note"] or "").split()
        # Format: "<buy|sell> <shares> <symbol> @ <strike> via ..."
        if len(parts) >= 3 and parts[2] == symbol:
            try:
                shares = int(parts[1])
            except ValueError:
                continue
            if parts[0].lower() == "buy":
                qty -= shares
            elif parts[0].lower() == "sell":
                qty += shares

    return qty


def process_paper_dividend(
    conn: sqlite3.Connection,
    corporate_action_id: str,
    strategy_id: int,
    symbol: str,
    ex_date: str,
    payable_date: str,
    qty: int,
    rate: float,
    actor: str = "system:reconciler",
) -> dict:
    """Credit (long) or debit (short) a simulated paper cash dividend. Idempotent per (corporate_action_id, strategy_id)."""
    if conn.execute(
        "SELECT 1 FROM dividend_events WHERE corporate_action_id = ? AND strategy_id = ?",
        (corporate_action_id, strategy_id),
    ).fetchone():
        return {
            "corporate_action_id": corporate_action_id,
            "strategy_id": strategy_id,
            "status": "already_processed",
        }

    amount = round(float(qty) * float(rate), 2)
    if abs(amount) < 0.01:
        return {
            "corporate_action_id": corporate_action_id,
            "strategy_id": strategy_id,
            "symbol": symbol,
            "status": "skipped_negligible",
        }

    now = _now()
    note = (
        f"Paper dividend {symbol}: {qty} sh @ ${rate:.6f} "
        f"(ex={ex_date}, pay={payable_date}, ca={corporate_action_id})"
    )
    record_transaction(
        conn,
        strategy_id,
        None,
        TransactionType.dividend.value,
        amount,
        actor,
        note=note,
    )
    conn.execute(
        "INSERT INTO dividend_events "
        "(corporate_action_id, strategy_id, symbol, ex_date, payable_date, qty, rate, amount, processed_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            corporate_action_id,
            strategy_id,
            symbol,
            ex_date,
            payable_date,
            int(qty),
            float(rate),
            amount,
            now,
        ),
    )
    conn.commit()
    return {
        "corporate_action_id": corporate_action_id,
        "strategy_id": strategy_id,
        "symbol": symbol,
        "ex_date": ex_date,
        "payable_date": payable_date,
        "qty": int(qty),
        "rate": float(rate),
        "amount": amount,
        "status": "applied",
    }
