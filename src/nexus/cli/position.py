"""Position management commands."""
from __future__ import annotations

import typer

from nexus.audit import log_event
from nexus.broker import AlpacaBroker
from nexus.cli import json_output
from nexus.config import get_audit_path, load_config
from nexus.db import get_connection, init_db
from nexus.ledger import restore_equity_position, restore_option_position
from nexus.occ import is_occ_symbol, parse_occ_symbol
from nexus.reconciler import find_position_discrepancies, infer_position_owner

position_app = typer.Typer(name="position", no_args_is_help=True)


@position_app.command("list")
def position_list(
    strategy: str | None = typer.Option(None, "--strategy", help="Filter by strategy"),
) -> None:
    """List open positions across all strategies (or a single strategy).

    Shows both equity and option positions. Options are identified by
    their OCC symbol format and include right, strike, and expiry.
    """
    conn = get_connection()
    init_db(conn)

    # Fetch equity positions
    eq_query = (
        "SELECT p.*, s.name AS strategy_name"
        " FROM positions p"
        " JOIN strategies s ON p.strategy_id = s.id"
        " WHERE p.qty != 0"
    )
    eq_params: list = []
    if strategy is not None:
        eq_query += " AND s.name = ?"
        eq_params.append(strategy)
    eq_query += " ORDER BY s.name, p.symbol"

    eq_rows = conn.execute(eq_query, eq_params).fetchall()

    # Fetch option positions
    opt_query = (
        "SELECT op.*, s.name AS strategy_name"
        " FROM option_positions op"
        " JOIN strategies s ON op.strategy_id = s.id"
        " WHERE op.qty > 0"
    )
    opt_params: list = []
    if strategy is not None:
        opt_query += " AND s.name = ?"
        opt_params.append(strategy)
    opt_query += " ORDER BY s.name, op.expiry"

    opt_rows = conn.execute(opt_query, opt_params).fetchall()

    # Build combined items
    items: list[dict] = []

    for r in eq_rows:
        qty_val = r["qty"] or 0
        res_val = r["reserved_qty"] or 0
        items.append({
            "strategy": r["strategy_name"],
            "symbol": r["symbol"],
            "asset_class": "equity",
            "side": "short" if qty_val < 0 else "long",
            "qty": qty_val,
            "reserved_qty": res_val,
            "available": abs(qty_val) - res_val,
            "avg_entry_price": r["avg_entry_price"],
        })

    for r in opt_rows:
        items.append({
            "strategy": r["strategy_name"],
            "symbol": r["symbol"],
            "asset_class": "option",
            "underlying": r["underlying"],
            "right": r["option_right"],
            "side": r["side"],
            "qty": r["qty"] or 0,
            "strike": r["strike"],
            "expiry": r["expiry"],
            "avg_entry_price": r["avg_entry_price"],
        })

    # Sort by strategy name, then underlying for options
    items.sort(key=lambda x: (x["strategy"], x.get("underlying", x["symbol"]), x.get("expiry", "")))

    if json_output({"items": items}):
        return

    if not items:
        typer.echo("No open positions.")
        return

    # Print header
    typer.echo(f"{'STRATEGY':<16} {'SYMBOL/UNDERLYING':<24} {'RIGHT':<6} {'SD':<5} {'QTY':>5} {'STRIKE':>8} {'EXPIRY':<12} {'AVG_PREM':>10} {'VALUE':>12} {'TYPE':<7}")
    typer.echo("-" * 105)

    for item in items:
        if item["asset_class"] == "equity":
            qty = item["qty"]
            reserved = item["reserved_qty"]
            available = item["available"]
            avg_entry = item["avg_entry_price"] or 0.0
            value = qty * avg_entry
            typer.echo(
                f"{item['strategy']:<16} {item['symbol']:<24} {'':6} {'':5}"
                f" {qty:>5} {'':>8} {'':<12} {avg_entry:>10.4f} {value:>12.2f} equity"
            )
        else:
            qty = item["qty"]
            avg_prem = item["avg_entry_price"] or 0.0
            strike = item["strike"]
            expiry = item["expiry"]
            right = item["right"]
            side = item["side"][0]  # "S" or "L"
            display_symbol = f"{item['underlying']} {expiry} {right.upper()}"
            value = qty * avg_prem * 100
            typer.echo(
                f"{item['strategy']:<16} {display_symbol:<24} {right:<6} {side:<5}"
                f" {qty:>5} ${strike:>6.1f} {expiry:<12} ${avg_prem:>7.2f} ${value:>9.2f} option"
            )


@position_app.command("show")
def position_show(
    strategy: str = typer.Argument(..., help="Strategy name"),
    symbol: str = typer.Argument(..., help="Ticker symbol (equity or OCC option symbol)"),
) -> None:
    """Show details for a single position including live price if available.

    Accepts both equity symbols and OCC option symbols. For options,
    shows right, strike, expiry, premium, and current price.
    """
    conn = get_connection()
    init_db(conn)

    strat = conn.execute(
        "SELECT s.*, b.profile_name AS broker"
        " FROM strategies s"
        " JOIN broker_accounts b ON s.broker_account_id = b.id"
        " WHERE s.name = ?",
        (strategy,),
    ).fetchone()
    if strat is None:
        json_output({"error": f"strategy '{strategy}' not found"})
        typer.echo(f"Error: strategy '{strategy}' not found.", err=True)
        raise typer.Exit(1)

    strategy_id: int = strat["id"]
    broker_profile: str = strat["broker"]

    # Check if this is an option symbol
    if is_occ_symbol(symbol):
        _show_option_position(conn, strategy_id, strategy, broker_profile, symbol)
        return

    # Equity position
    position = conn.execute(
        "SELECT * FROM positions WHERE strategy_id = ? AND symbol = ?",
        (strategy_id, symbol),
    ).fetchone()
    if position is None or (position["qty"] or 0) == 0:
        json_output({"error": f"No position in {symbol} for strategy '{strategy}'"})
        typer.echo(f"Error: No position in {symbol} for strategy '{strategy}'.", err=True)
        raise typer.Exit(1)

    qty = position["qty"] or 0
    reserved = position["reserved_qty"] or 0
    available = abs(qty) - reserved
    avg_entry = position["avg_entry_price"]
    cost_basis = qty * (avg_entry or 0.0)

    live_price = None
    broker = AlpacaBroker(broker_profile)
    try:
        current_price = broker.get_last_price(symbol)
        live_price = float(current_price)
    except RuntimeError:
        pass

    open_orders = conn.execute(
        "SELECT id, side, qty, order_type, status FROM orders"
        " WHERE strategy_id = ? AND symbol = ? AND status IN ('submitted', 'partially_filled')",
        (strategy_id, symbol),
    ).fetchall()

    if json_output({
        "strategy": strategy, "symbol": symbol, "asset_class": "equity",
        "qty": qty, "reserved_qty": reserved, "available": available,
        "avg_entry_price": avg_entry, "live_price": live_price,
        "open_orders": [
            {"id": o["id"], "side": o["side"], "qty": o["qty"], "order_type": o["order_type"], "status": o["status"]}
            for o in open_orders
        ],
    }):
        return

    typer.echo(f"Strategy:    {strategy}")
    typer.echo(f"Symbol:      {symbol}")
    typer.echo("Asset class: equity")
    typer.echo(f"Quantity:    {qty}")
    typer.echo(f"Reserved:    {reserved}")
    typer.echo(f"Available:   {available}")
    typer.echo(f"Avg entry:   ${(avg_entry or 0.0):.4f}")
    typer.echo(f"Cost basis:  ${cost_basis:.2f}")

    if live_price is not None:
        market_value = qty * live_price
        unrealized_pnl = market_value - cost_basis
        typer.echo(f"Current px:  ${live_price:.4f}")
        typer.echo(f"Mkt value:   ${market_value:.2f}")
        typer.echo(f"Unreal P&L:  ${unrealized_pnl:.2f}")
    else:
        typer.echo("Current px:  (Live price unavailable)")

    if open_orders:
        typer.echo("")
        ord_header = f"{'ID':<8} {'SIDE':<6} {'QTY':>8} {'TYPE':<14} {'STATUS'}"
        typer.echo(ord_header)
        typer.echo("-" * len(ord_header))
        for o in open_orders:
            typer.echo(
                f"{o['id']:<8} {o['side']:<6} {o['qty']:>8}"
                f" {o['order_type']:<14} {o['status']}"
            )


@position_app.command("history")
def position_history(
    strategy: str | None = typer.Option(None, "--strategy", "-s", help="Filter by strategy"),
    symbol: str | None = typer.Option(None, "--symbol", help="Filter by symbol"),
    limit: int = typer.Option(50, "--limit", "-n", help="Maximum rows to display"),
) -> None:
    """Show archived (closed/reconciled) equity and option positions."""
    conn = get_connection()
    init_db(conn)

    query = "SELECT * FROM position_archive WHERE 1=1"
    params: list = []
    if strategy is not None:
        query += " AND strategy_name = ?"
        params.append(strategy)
    if symbol is not None:
        query += " AND symbol = ?"
        params.append(symbol)
    query += " ORDER BY archived_at DESC, id DESC LIMIT ?"
    params.append(limit)

    rows = conn.execute(query, params).fetchall()
    items = [dict(r) for r in rows]

    if json_output({"items": items}):
        return

    if not items:
        typer.echo("No archived positions.")
        return

    header = (
        f"{'ARCHIVED_AT':<26} {'STRATEGY':<16} {'CLASS':<7} {'SYMBOL':<22}"
        f" {'SIDE':<6} {'QTY':>6} {'AVG_PX':>10} {'REASON'}"
    )
    typer.echo(header)
    typer.echo("-" * len(header))
    for item in items:
        strat_label = item["strategy_name"] or str(item["strategy_id"])
        avg_px = f"${item['avg_entry_price']:.4f}" if item["avg_entry_price"] is not None else "-"
        typer.echo(
            f"{(item['archived_at'] or '')[:26]:<26} {strat_label:<16} "
            f"{item['asset_class']:<7} {item['symbol']:<22} {item['side']:<6} "
            f"{item['qty']:>6} {avg_px:>10} {item['archive_reason']}"
        )


@position_app.command("reconcile")
def position_reconcile(
    strategy: str | None = typer.Option(None, "--strategy", "-s", help="Strategy to attribute restored positions to"),
    broker: str | None = typer.Option(None, "--broker", "-b", help="Filter by Alpaca broker profile"),
    symbol: str | None = typer.Option(None, "--symbol", help="Filter to a single equity or OCC symbol"),
    qty: int | None = typer.Option(None, "--qty", help="Explicit quantity delta to restore (requires --strategy and --symbol)"),
    avg_price: float | None = typer.Option(None, "--avg-price", help="Override average entry price (defaults to broker avg_entry_price)"),
    infer: bool = typer.Option(False, "--infer", help="Infer owning strategy from order/archive/lifecycle history when unambiguous"),
    include_options: bool = typer.Option(False, "--include-options", help="Also reconcile option position discrepancies"),
    adjust_cash: bool = typer.Option(False, "--adjust-cash/--no-adjust-cash", help="Adjust strategy cash_balance (default: off to avoid double-debiting recorded fills)"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Report discrepancies and planned actions without modifying the database"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt"),
    force: bool = typer.Option(False, "--force", help="Allow restoring even when requested qty exceeds broker delta"),
) -> None:
    """Detect and restore missing Nexus positions using Alpaca as source of truth."""
    conn = get_connection()
    init_db(conn)

    if qty is not None and (strategy is None or symbol is None):
        msg = "--qty requires both --strategy and --symbol"
        json_output({"error": msg})
        typer.echo(f"Error: {msg}.", err=True)
        raise typer.Exit(1)

    target_strat = None
    profile_filter = broker
    if strategy is not None:
        target_strat = conn.execute(
            "SELECT s.id, s.name, s.is_active, s.broker_account_id, ba.profile_name "
            "FROM strategies s JOIN broker_accounts ba ON s.broker_account_id = ba.id "
            "WHERE s.name = ?",
            (strategy,),
        ).fetchone()
        if target_strat is None:
            msg = f"strategy '{strategy}' not found"
            json_output({"error": msg})
            typer.echo(f"Error: {msg}.", err=True)
            raise typer.Exit(1)
        if not target_strat["is_active"]:
            msg = f"strategy '{strategy}' is inactive"
            json_output({"error": msg})
            typer.echo(f"Error: {msg}.", err=True)
            raise typer.Exit(1)
        if broker is not None and broker != target_strat["profile_name"]:
            msg = f"strategy '{strategy}' belongs to broker '{target_strat['profile_name']}', not '{broker}'"
            json_output({"error": msg})
            typer.echo(f"Error: {msg}.", err=True)
            raise typer.Exit(1)
        profile_filter = target_strat["profile_name"]

    check_options = include_options or (symbol is not None and is_occ_symbol(symbol))
    report = find_position_discrepancies(
        conn, profile_filter=profile_filter, include_options=check_options
    )

    if report.unreachable:
        err_msg = f"unreachable broker profile(s): {', '.join(report.unreachable)}"
        if not report.equity and not report.options:
            json_output({"error": err_msg})
            typer.echo(f"Error: {err_msg}.", err=True)
            raise typer.Exit(1)

    candidates: list[dict] = []
    for eq in report.equity:
        if symbol is not None and eq["symbol"] != symbol:
            continue
        candidates.append({"asset_class": "equity", **eq})
    for op in report.options:
        if symbol is not None and op["symbol"] != symbol:
            continue
        candidates.append({"asset_class": "option", **op})

    if not candidates:
        if json_output({
            "discrepancies": [],
            "restored": [],
            "skipped": [],
            "unreachable": report.unreachable,
            "dry_run": dry_run,
        }):
            return
        typer.echo("No position discrepancies found.")
        return

    planned: list[dict] = []
    skipped: list[dict] = []

    for item in candidates:
        sym = item["symbol"]
        delta = item["delta"]
        asset_class = item["asset_class"]

        if target_strat is not None:
            strat_id = target_strat["id"]
            strat_name = target_strat["name"]
            opened_at = None
            source = "explicit:--strategy"
        elif infer:
            strat_id, strat_name, opened_at, source = infer_position_owner(
                conn, item["broker_account_id"], sym, asset_class=asset_class
            )
            if strat_id is None:
                skipped.append({**item, "reason": source})
                continue
        else:
            skipped.append({**item, "reason": "no --strategy or --infer specified"})
            continue

        restore_qty = qty if qty is not None else delta
        if restore_qty <= 0 and not force:
            skipped.append({
                **item,
                "strategy": strat_name,
                "reason": f"delta={delta} (Nexus holds >= broker; use `nexus reconcile` or --force)",
            })
            continue
        if delta > 0 and restore_qty > delta and not force:
            skipped.append({
                **item,
                "strategy": strat_name,
                "reason": f"requested qty {restore_qty} exceeds broker delta {delta} (pass --force to override)",
            })
            continue

        px = avg_price if avg_price is not None else item.get("avg_entry_price")
        if px is None:
            skipped.append({
                **item,
                "strategy": strat_name,
                "reason": "broker avg_entry_price unavailable (pass --avg-price)",
            })
            continue

        planned.append({
            **item,
            "strategy_id": strat_id,
            "strategy": strat_name,
            "restore_qty": restore_qty,
            "restore_avg_price": float(px),
            "opened_at": opened_at,
            "attribution_source": source,
            "adjust_cash": adjust_cash,
        })

    if dry_run or (not planned):
        if json_output({
            "discrepancies": candidates,
            "planned": planned,
            "restored": [],
            "skipped": skipped,
            "unreachable": report.unreachable,
            "dry_run": dry_run,
        }):
            if not dry_run and skipped and not planned and (strategy is not None or infer):
                raise typer.Exit(1)
            return

        if dry_run:
            typer.echo("[DRY RUN]")
        _print_reconcile_table(planned, skipped)
        if not dry_run and not planned:
            if strategy is None and not infer:
                typer.echo("\nPass --strategy <name> or --infer to restore missing positions.")
            raise typer.Exit(1)
        return

    if not yes:
        _print_reconcile_table(planned, skipped)
        if not typer.confirm(f"\nRestore {len(planned)} position(s) into Nexus?"):
            raise typer.Exit(0)

    config = load_config()
    audit_path = get_audit_path(config)
    restored: list[dict] = []

    for p in planned:
        if p["asset_class"] == "equity":
            res = restore_equity_position(
                conn,
                p["strategy_id"],
                p["symbol"],
                p["restore_qty"],
                p["restore_avg_price"],
                opened_at=p["opened_at"],
                adjust_cash=adjust_cash,
                actor="cli:position_reconcile",
            )
        else:
            res = restore_option_position(
                conn,
                p["strategy_id"],
                p["symbol"],
                p["underlying"],
                p["option_right"],
                p["side"],
                p["restore_qty"],
                p["restore_avg_price"],
                p["strike"],
                p["expiry"],
                opened_at=p["opened_at"],
                adjust_cash=adjust_cash,
                actor="cli:position_reconcile",
            )
        summary = {**res, "strategy": p["strategy"], "profile": p["profile"], "source": p["attribution_source"]}
        restored.append(summary)
        log_event(audit_path, {"event": "position_restored", **summary})

    if json_output({
        "discrepancies": candidates,
        "restored": restored,
        "skipped": skipped,
        "unreachable": report.unreachable,
        "dry_run": False,
    }):
        return

    typer.echo(f"Restored {len(restored)} position(s):")
    for r in restored:
        typer.echo(
            f"  {r['profile']} -> {r['strategy']}: {r['symbol']} "
            f"qty={r['restored_qty']} @ ${r['avg_entry_price']:.4f} "
            f"({r['action']}, cash_delta=${r['cash_delta']:+.2f})"
        )
    if skipped:
        typer.echo(f"\nSkipped ({len(skipped)}):")
        for s in skipped:
            typer.echo(f"  {s['profile']}:{s['symbol']} — {s['reason']}")


def _print_reconcile_table(planned: list[dict], skipped: list[dict]) -> None:
    """Print planned restorations and skipped discrepancies."""
    if planned:
        typer.echo(
            f"{'PROFILE':<12} {'STRATEGY':<16} {'CLASS':<7} {'SYMBOL':<20} "
            f"{'BROKER':>7} {'NEXUS':>7} {'RESTORE':>8} {'AVG_PX':>10} {'SOURCE'}"
        )
        typer.echo("-" * 108)
        for p in planned:
            typer.echo(
                f"{p['profile']:<12} {p['strategy']:<16} {p['asset_class']:<7} "
                f"{p['symbol']:<20} {p['broker_qty']:>7} {p['nexus_qty']:>7} "
                f"{p['restore_qty']:>+8} ${p['restore_avg_price']:>9.4f} {p['attribution_source']}"
            )
    if skipped:
        if planned:
            typer.echo("")
        typer.echo(f"Unattributed / skipped discrepancies ({len(skipped)}):")
        for s in skipped:
            typer.echo(
                f"  {s['profile']} {s['asset_class']} {s['symbol']}: "
                f"broker={s['broker_qty']} nexus={s['nexus_qty']} delta={s['delta']:+d} "
                f"({s['reason']})"
            )


def _show_option_position(
    conn, strategy_id: int, strategy_name: str, broker_profile: str, symbol: str,
) -> None:
    """Show detail for an option position."""
    parsed = parse_occ_symbol(symbol)
    opt_pos = conn.execute(
        "SELECT * FROM option_positions WHERE strategy_id = ? AND symbol = ? AND qty > 0",
        (strategy_id, symbol),
    ).fetchone()

    if opt_pos is None or (opt_pos["qty"] or 0) <= 0:
        json_output({"error": f"No option position in {symbol} for strategy '{strategy_name}'"})
        typer.echo(f"Error: No option position in {symbol} for strategy '{strategy_name}'.", err=True)
        raise typer.Exit(1)

    qty = opt_pos["qty"] or 0
    side = opt_pos["side"]
    right = opt_pos["option_right"]
    strike = opt_pos["strike"]
    expiry = opt_pos["expiry"]
    underlying = opt_pos["underlying"]
    avg_entry = opt_pos["avg_entry_price"] or 0.0

    premium_collected = avg_entry * qty * 100 if side == "short" else -avg_entry * qty * 100

    # Try to get live price from broker
    live_premium = None
    broker = AlpacaBroker(broker_profile)
    try:
        opt_positions = broker.list_option_positions()
        for p in opt_positions:
            if p.symbol == symbol:
                live_premium = float(p.current_price)
                break
    except RuntimeError:
        pass

    open_orders = conn.execute(
        "SELECT id, side, qty, order_type, status FROM orders"
        " WHERE strategy_id = ? AND symbol = ? AND status IN ('submitted', 'partially_filled')",
        (strategy_id, symbol),
    ).fetchall()

    # Unrealized P&L
    if live_premium is not None:
        if side == "short":
            unrealized_pl = (avg_entry - live_premium) * qty * 100
        else:
            unrealized_pl = (live_premium - avg_entry) * qty * 100
    else:
        unrealized_pl = None

    if json_output({
        "strategy": strategy_name, "symbol": symbol, "asset_class": "option",
        "underlying": underlying, "right": right, "side": side,
        "qty": qty, "strike": strike, "expiry": expiry,
        "avg_entry_price": avg_entry,
        "premium_collected_or_paid": premium_collected,
        "live_premium": live_premium,
        "unrealized_pl": unrealized_pl,
        "open_orders": [
            {"id": o["id"], "side": o["side"], "qty": o["qty"], "order_type": o["order_type"], "status": o["status"]}
            for o in open_orders
        ],
    }):
        return

    typer.echo(f"Strategy:    {strategy_name}")
    typer.echo(f"Symbol:      {symbol}")
    typer.echo("Asset class: option")
    typer.echo(f"Underlying:  {underlying}")
    typer.echo(f"Right:       {right.upper()}")
    typer.echo(f"Side:        {side}")
    typer.echo(f"Contracts:   {qty}")
    typer.echo(f"Strike:      ${strike:.2f}")
    typer.echo(f"Expiry:      {expiry}")
    typer.echo(f"Avg premium: ${avg_entry:.4f}")
    typer.echo(f"Net premium: ${premium_collected:.2f} ({'collected' if side == 'short' else 'paid'})")

    if live_premium is not None:
        typer.echo(f"Live prem:   ${live_premium:.4f}")
        if unrealized_pl is not None:
            typer.echo(f"Unreal P&L:  ${unrealized_pl:.2f}")
    else:
        typer.echo("Live prem:   (unavailable)")

    if open_orders:
        typer.echo("")
        ord_header = f"{'ID':<8} {'SIDE':<6} {'QTY':>8} {'TYPE':<14} {'STATUS'}"
        typer.echo(ord_header)
        typer.echo("-" * len(ord_header))
        for o in open_orders:
            typer.echo(
                f"{o['id']:<8} {o['side']:<6} {o['qty']:>8}"
                f" {o['order_type']:<14} {o['status']}"
            )


@position_app.command("history")
def position_history(
    strategy: str | None = typer.Option(None, "--strategy", "-s", help="Filter by strategy"),
    symbol: str | None = typer.Option(None, "--symbol", help="Filter by symbol"),
    limit: int = typer.Option(50, "--limit", "-n", help="Maximum rows to display"),
) -> None:
    """Show archived (closed/reconciled) equity and option positions."""
    conn = get_connection()
    init_db(conn)

    query = "SELECT * FROM position_archive WHERE 1=1"
    params: list = []
    if strategy is not None:
        query += " AND strategy_name = ?"
        params.append(strategy)
    if symbol is not None:
        query += " AND symbol = ?"
        params.append(symbol)
    query += " ORDER BY archived_at DESC, id DESC LIMIT ?"
    params.append(limit)

    rows = conn.execute(query, params).fetchall()
    items = [dict(r) for r in rows]

    if json_output({"items": items}):
        return

    if not items:
        typer.echo("No archived positions.")
        return

    header = (
        f"{'ARCHIVED_AT':<26} {'STRATEGY':<16} {'CLASS':<7} {'SYMBOL':<22}"
        f" {'SIDE':<6} {'QTY':>6} {'AVG_PX':>10} {'REASON'}"
    )
    typer.echo(header)
    typer.echo("-" * len(header))
    for item in items:
        strat_label = item["strategy_name"] or str(item["strategy_id"])
        avg_px = f"${item['avg_entry_price']:.4f}" if item["avg_entry_price"] is not None else "-"
        typer.echo(
            f"{(item['archived_at'] or '')[:26]:<26} {strat_label:<16} "
            f"{item['asset_class']:<7} {item['symbol']:<22} {item['side']:<6} "
            f"{item['qty']:>6} {avg_px:>10} {item['archive_reason']}"
        )


@position_app.command("reconcile")
def position_reconcile(
    strategy: str | None = typer.Option(None, "--strategy", "-s", help="Strategy to attribute restored positions to"),
    broker: str | None = typer.Option(None, "--broker", "-b", help="Filter by Alpaca broker profile"),
    symbol: str | None = typer.Option(None, "--symbol", help="Filter to a single equity or OCC symbol"),
    qty: int | None = typer.Option(None, "--qty", help="Explicit quantity delta to restore (requires --strategy and --symbol)"),
    avg_price: float | None = typer.Option(None, "--avg-price", help="Override average entry price (defaults to broker avg_entry_price)"),
    infer: bool = typer.Option(False, "--infer", help="Infer owning strategy from order/archive/lifecycle history when unambiguous"),
    include_options: bool = typer.Option(False, "--include-options", help="Also reconcile option position discrepancies"),
    adjust_cash: bool = typer.Option(False, "--adjust-cash/--no-adjust-cash", help="Adjust strategy cash_balance (default: off to avoid double-debiting recorded fills)"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Report discrepancies and planned actions without modifying the database"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt"),
    force: bool = typer.Option(False, "--force", help="Allow restoring even when requested qty exceeds broker delta"),
) -> None:
    """Detect and restore missing Nexus positions using Alpaca as source of truth."""
    conn = get_connection()
    init_db(conn)

    if qty is not None and (strategy is None or symbol is None):
        msg = "--qty requires both --strategy and --symbol"
        json_output({"error": msg})
        typer.echo(f"Error: {msg}.", err=True)
        raise typer.Exit(1)

    target_strat = None
    profile_filter = broker
    if strategy is not None:
        target_strat = conn.execute(
            "SELECT s.id, s.name, s.is_active, s.broker_account_id, ba.profile_name "
            "FROM strategies s JOIN broker_accounts ba ON s.broker_account_id = ba.id "
            "WHERE s.name = ?",
            (strategy,),
        ).fetchone()
        if target_strat is None:
            msg = f"strategy '{strategy}' not found"
            json_output({"error": msg})
            typer.echo(f"Error: {msg}.", err=True)
            raise typer.Exit(1)
        if not target_strat["is_active"]:
            msg = f"strategy '{strategy}' is inactive"
            json_output({"error": msg})
            typer.echo(f"Error: {msg}.", err=True)
            raise typer.Exit(1)
        if broker is not None and broker != target_strat["profile_name"]:
            msg = f"strategy '{strategy}' belongs to broker '{target_strat['profile_name']}', not '{broker}'"
            json_output({"error": msg})
            typer.echo(f"Error: {msg}.", err=True)
            raise typer.Exit(1)
        profile_filter = target_strat["profile_name"]

    check_options = include_options or (symbol is not None and is_occ_symbol(symbol))
    report = find_position_discrepancies(
        conn, profile_filter=profile_filter, include_options=check_options
    )

    if report.unreachable:
        err_msg = f"unreachable broker profile(s): {', '.join(report.unreachable)}"
        if not report.equity and not report.options:
            json_output({"error": err_msg})
            typer.echo(f"Error: {err_msg}.", err=True)
            raise typer.Exit(1)

    candidates: list[dict] = []
    for eq in report.equity:
        if symbol is not None and eq["symbol"] != symbol:
            continue
        candidates.append({"asset_class": "equity", **eq})
    for op in report.options:
        if symbol is not None and op["symbol"] != symbol:
            continue
        candidates.append({"asset_class": "option", **op})

    if not candidates:
        if json_output({
            "discrepancies": [],
            "restored": [],
            "skipped": [],
            "unreachable": report.unreachable,
            "dry_run": dry_run,
        }):
            return
        typer.echo("No position discrepancies found.")
        return

    planned: list[dict] = []
    skipped: list[dict] = []

    for item in candidates:
        sym = item["symbol"]
        delta = item["delta"]
        asset_class = item["asset_class"]

        if target_strat is not None:
            strat_id = target_strat["id"]
            strat_name = target_strat["name"]
            opened_at = None
            source = "explicit:--strategy"
        elif infer:
            strat_id, strat_name, opened_at, source = infer_position_owner(
                conn, item["broker_account_id"], sym, asset_class=asset_class
            )
            if strat_id is None:
                skipped.append({**item, "reason": source})
                continue
        else:
            skipped.append({**item, "reason": "no --strategy or --infer specified"})
            continue

        restore_qty = qty if qty is not None else delta
        if restore_qty <= 0 and not force:
            skipped.append({
                **item,
                "strategy": strat_name,
                "reason": f"delta={delta} (Nexus holds >= broker; use `nexus reconcile` or --force)",
            })
            continue
        if delta > 0 and restore_qty > delta and not force:
            skipped.append({
                **item,
                "strategy": strat_name,
                "reason": f"requested qty {restore_qty} exceeds broker delta {delta} (pass --force to override)",
            })
            continue

        px = avg_price if avg_price is not None else item.get("avg_entry_price")
        if px is None:
            skipped.append({
                **item,
                "strategy": strat_name,
                "reason": "broker avg_entry_price unavailable (pass --avg-price)",
            })
            continue

        planned.append({
            **item,
            "strategy_id": strat_id,
            "strategy": strat_name,
            "restore_qty": restore_qty,
            "restore_avg_price": float(px),
            "opened_at": opened_at,
            "attribution_source": source,
            "adjust_cash": adjust_cash,
        })

    if dry_run or (not planned):
        if json_output({
            "discrepancies": candidates,
            "planned": planned,
            "restored": [],
            "skipped": skipped,
            "unreachable": report.unreachable,
            "dry_run": dry_run,
        }):
            if not dry_run and skipped and not planned and (strategy is not None or infer):
                raise typer.Exit(1)
            return

        if dry_run:
            typer.echo("[DRY RUN]")
        _print_reconcile_table(planned, skipped)
        if not dry_run and not planned:
            if strategy is None and not infer:
                typer.echo("\nPass --strategy <name> or --infer to restore missing positions.")
            raise typer.Exit(1)
        return

    if not yes:
        _print_reconcile_table(planned, skipped)
        if not typer.confirm(f"\nRestore {len(planned)} position(s) into Nexus?"):
            raise typer.Exit(0)

    config = load_config()
    audit_path = get_audit_path(config)
    restored: list[dict] = []

    for p in planned:
        if p["asset_class"] == "equity":
            res = restore_equity_position(
                conn,
                p["strategy_id"],
                p["symbol"],
                p["restore_qty"],
                p["restore_avg_price"],
                opened_at=p["opened_at"],
                adjust_cash=adjust_cash,
                actor="cli:position_reconcile",
            )
        else:
            res = restore_option_position(
                conn,
                p["strategy_id"],
                p["symbol"],
                p["underlying"],
                p["option_right"],
                p["side"],
                p["restore_qty"],
                p["restore_avg_price"],
                p["strike"],
                p["expiry"],
                opened_at=p["opened_at"],
                adjust_cash=adjust_cash,
                actor="cli:position_reconcile",
            )
        summary = {**res, "strategy": p["strategy"], "profile": p["profile"], "source": p["attribution_source"]}
        restored.append(summary)
        log_event(audit_path, {"event": "position_restored", **summary})

    if json_output({
        "discrepancies": candidates,
        "restored": restored,
        "skipped": skipped,
        "unreachable": report.unreachable,
        "dry_run": False,
    }):
        return

    typer.echo(f"Restored {len(restored)} position(s):")
    for r in restored:
        typer.echo(
            f"  {r['profile']} -> {r['strategy']}: {r['symbol']} "
            f"qty={r['restored_qty']} @ ${r['avg_entry_price']:.4f} "
            f"({r['action']}, cash_delta=${r['cash_delta']:+.2f})"
        )
    if skipped:
        typer.echo(f"\nSkipped ({len(skipped)}):")
        for s in skipped:
            typer.echo(f"  {s['profile']}:{s['symbol']} — {s['reason']}")


def _print_reconcile_table(planned: list[dict], skipped: list[dict]) -> None:
    """Print planned restorations and skipped discrepancies."""
    if planned:
        typer.echo(
            f"{'PROFILE':<12} {'STRATEGY':<16} {'CLASS':<7} {'SYMBOL':<20} "
            f"{'BROKER':>7} {'NEXUS':>7} {'RESTORE':>8} {'AVG_PX':>10} {'SOURCE'}"
        )
        typer.echo("-" * 108)
        for p in planned:
            typer.echo(
                f"{p['profile']:<12} {p['strategy']:<16} {p['asset_class']:<7} "
                f"{p['symbol']:<20} {p['broker_qty']:>7} {p['nexus_qty']:>7} "
                f"{p['restore_qty']:>+8} ${p['restore_avg_price']:>9.4f} {p['attribution_source']}"
            )
    if skipped:
        if planned:
            typer.echo("")
        typer.echo(f"Unattributed / skipped discrepancies ({len(skipped)}):")
        for s in skipped:
            typer.echo(
                f"  {s['profile']} {s['asset_class']} {s['symbol']}: "
                f"broker={s['broker_qty']} nexus={s['nexus_qty']} delta={s['delta']:+d} "
                f"({s['reason']})"
            )
