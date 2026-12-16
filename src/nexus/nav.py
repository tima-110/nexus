"""Broker-agnostic EOD and intraday Net Liquidation Value (NAV) valuation."""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime

from nexus.broker.alpaca import AlpacaBroker
from nexus.broker.types import BrokerAdapter


def compute_nav(
    conn: sqlite3.Connection,
    *,
    valuation_source: str = "intraday_live",
    snapshot_date: str | None = None,
    broker_factory: Callable[[str], BrokerAdapter] | None = None,
) -> dict:
    """Compute Standard Net Liquidation Value (NLV) per active strategy and aggregate.

    Args:
        conn: SQLite connection to the Nexus ledger database.
        valuation_source: ``"eod_live"`` or ``"intraday_live"``.
        snapshot_date: Optional ``YYYY-MM-DD`` date string. Defaults to today (UTC).
        broker_factory: Optional callable ``(profile_name) -> BrokerAdapter``.
            Defaults to :class:`AlpacaBroker`.

    Returns:
        Dictionary conforming to the Nexus NAV JSON contract.
    """
    now = datetime.now(UTC)
    as_of = now.isoformat()
    resolved_date = snapshot_date or now.strftime("%Y-%m-%d")
    factory: Callable[[str], BrokerAdapter] = broker_factory or AlpacaBroker

    strategy_rows = conn.execute(
        """
        SELECT s.id, s.name, s.cash_balance, b.profile_name AS broker
        FROM strategies s
        JOIN broker_accounts b ON s.broker_account_id = b.id
        WHERE s.is_active = 1
        ORDER BY s.name ASC
        """
    ).fetchall()

    reserved_by_strategy: dict[int, float] = {
        int(row["strategy_id"]): float(row["reserved"] or 0.0)
        for row in conn.execute(
            "SELECT strategy_id, COALESCE(SUM(amount), 0.0) AS reserved "
            "FROM reservations GROUP BY strategy_id"
        ).fetchall()
    }

    eq_by_strategy: dict[int, list[sqlite3.Row]] = defaultdict(list)
    for row in conn.execute(
        "SELECT strategy_id, symbol, qty, avg_entry_price "
        "FROM positions WHERE qty != 0 ORDER BY symbol ASC"
    ).fetchall():
        eq_by_strategy[int(row["strategy_id"])].append(row)

    opt_by_strategy: dict[int, list[sqlite3.Row]] = defaultdict(list)
    for row in conn.execute(
        "SELECT strategy_id, symbol, side, qty, avg_entry_price "
        "FROM option_positions WHERE qty != 0 ORDER BY symbol ASC"
    ).fetchall():
        opt_by_strategy[int(row["strategy_id"])].append(row)

    # Group held symbols by broker profile to fetch marks once per profile.
    eq_symbols_by_broker: dict[str, set[str]] = defaultdict(set)
    opt_symbols_by_broker: dict[str, set[str]] = defaultdict(set)
    for s_row in strategy_rows:
        sid = int(s_row["id"])
        broker_name = str(s_row["broker"])
        for pos in eq_by_strategy.get(sid, []):
            eq_symbols_by_broker[broker_name].add(str(pos["symbol"]))
        for opos in opt_by_strategy.get(sid, []):
            opt_symbols_by_broker[broker_name].add(str(opos["symbol"]))

    marks_by_broker: dict[str, dict[str, float]] = {}
    all_brokers = set(eq_symbols_by_broker.keys()) | set(opt_symbols_by_broker.keys())
    for broker_name in sorted(all_brokers):
        eq_syms = sorted(eq_symbols_by_broker.get(broker_name, set()))
        opt_syms = sorted(opt_symbols_by_broker.get(broker_name, set()))
        if not eq_syms and not opt_syms:
            marks_by_broker[broker_name] = {}
            continue
        try:
            adapter = factory(broker_name)
            marks_by_broker[broker_name] = adapter.get_position_marks(
                eq_syms,
                option_symbols=opt_syms,
            ) or {}
        except Exception:
            marks_by_broker[broker_name] = {}

    strategies_out: list[dict] = []
    agg_free_cash = 0.0
    agg_reserved_cash = 0.0
    agg_total_cash = 0.0
    agg_long_mv = 0.0
    agg_short_mv = 0.0
    agg_options_net = 0.0
    agg_nlv = 0.0

    for s_row in strategy_rows:
        sid = int(s_row["id"])
        strategy_name = str(s_row["name"])
        broker_name = str(s_row["broker"])
        marks = marks_by_broker.get(broker_name, {})

        total_cash = float(s_row["cash_balance"] or 0.0)
        reserved_cash = float(reserved_by_strategy.get(sid, 0.0))
        free_cash = total_cash - reserved_cash

        long_market_value = 0.0
        short_market_value = 0.0
        options_net_value = 0.0
        positions_out: list[dict] = []

        for pos in eq_by_strategy.get(sid, []):
            sym = str(pos["symbol"])
            raw_qty = float(pos["qty"])
            abs_qty = abs(raw_qty)
            side = "long" if raw_qty > 0 else "short"
            avg_entry = float(pos["avg_entry_price"] or 0.0)

            if sym in marks:
                mark_price = float(marks[sym])
                price_source = "broker"
            else:
                mark_price = avg_entry
                price_source = "cost_basis"

            if raw_qty > 0:
                mv = abs_qty * mark_price
                long_market_value += mv
            else:
                mv = -(abs_qty * mark_price)
                short_market_value += abs_qty * mark_price

            positions_out.append(
                {
                    "symbol": sym,
                    "asset_class": "equity",
                    "side": side,
                    "qty": abs_qty,
                    "avg_entry_price": avg_entry,
                    "mark_price": mark_price,
                    "market_value": round(mv, 2),
                    "price_source": price_source,
                }
            )

        for opos in opt_by_strategy.get(sid, []):
            sym = str(opos["symbol"])
            side = str(opos["side"] or "long").lower()
            abs_qty = float(abs(opos["qty"]))
            avg_entry = float(opos["avg_entry_price"] or 0.0)

            if sym in marks:
                mark_price = float(marks[sym])
                price_source = "broker"
            else:
                mark_price = avg_entry
                price_source = "cost_basis"

            contract_val = abs_qty * 100.0 * mark_price
            if side == "long":
                mv = contract_val
                options_net_value += contract_val
            else:
                mv = -contract_val
                options_net_value -= contract_val

            positions_out.append(
                {
                    "symbol": sym,
                    "asset_class": "option",
                    "side": side,
                    "qty": abs_qty,
                    "avg_entry_price": avg_entry,
                    "mark_price": mark_price,
                    "market_value": round(mv, 2),
                    "price_source": price_source,
                }
            )

        nlv = total_cash + long_market_value - short_market_value + options_net_value

        strategies_out.append(
            {
                "strategy_id": strategy_name,
                "broker": broker_name,
                "free_cash": round(free_cash, 2),
                "reserved_cash": round(reserved_cash, 2),
                "total_cash": round(total_cash, 2),
                "long_market_value": round(long_market_value, 2),
                "short_market_value": round(short_market_value, 2),
                "options_net_value": round(options_net_value, 2),
                "net_liquidation_value": round(nlv, 2),
                "positions": positions_out,
            }
        )

        agg_free_cash += free_cash
        agg_reserved_cash += reserved_cash
        agg_total_cash += total_cash
        agg_long_mv += long_market_value
        agg_short_mv += short_market_value
        agg_options_net += options_net_value
        agg_nlv += nlv

    return {
        "as_of": as_of,
        "snapshot_date": resolved_date,
        "valuation_source": valuation_source,
        "strategies": strategies_out,
        "aggregate": {
            "strategy_id": "__aggregate__",
            "free_cash": round(agg_free_cash, 2),
            "reserved_cash": round(agg_reserved_cash, 2),
            "total_cash": round(agg_total_cash, 2),
            "long_market_value": round(agg_long_mv, 2),
            "short_market_value": round(agg_short_mv, 2),
            "options_net_value": round(agg_options_net, 2),
            "net_liquidation_value": round(agg_nlv, 2),
        },
    }
