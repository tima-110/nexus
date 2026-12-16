"""CLI subcommands for NAV valuation (`nexus nav`)."""

from __future__ import annotations

import json as _json

import typer

from nexus.db import get_connection, init_db
from nexus.nav import compute_nav

nav_app = typer.Typer(
    name="nav",
    help="Compute strategy and aggregate Net Liquidation Value (NAV).",
    no_args_is_help=True,
)


def _emit_nav(data: dict, json_flag: bool) -> None:
    from nexus.cli import json_output

    if json_flag:
        typer.echo(_json.dumps(data, default=str))
        return
    if json_output(data):
        return

    typer.echo(
        f"NAV ({data['valuation_source']}) — date={data['snapshot_date']} as_of={data['as_of']}"
    )
    if not data["strategies"]:
        typer.echo("No active strategies.")
        return

    header = (
        f"{'Strategy':<20} {'Broker':<12} {'Total Cash':>12} {'Long MV':>12} "
        f"{'Short MV':>12} {'Opt Net':>12} {'NLV':>12}"
    )
    typer.echo(header)
    typer.echo("-" * len(header))
    for s in data["strategies"]:
        typer.echo(
            f"{s['strategy_id']:<20} {s['broker']:<12} "
            f"{s['total_cash']:>12.2f} {s['long_market_value']:>12.2f} "
            f"{s['short_market_value']:>12.2f} {s['options_net_value']:>12.2f} "
            f"{s['net_liquidation_value']:>12.2f}"
        )
    agg = data["aggregate"]
    typer.echo("-" * len(header))
    typer.echo(
        f"{agg['strategy_id']:<20} {'':<12} "
        f"{agg['total_cash']:>12.2f} {agg['long_market_value']:>12.2f} "
        f"{agg['short_market_value']:>12.2f} {agg['options_net_value']:>12.2f} "
        f"{agg['net_liquidation_value']:>12.2f}"
    )


@nav_app.command("snapshot")
def snapshot(
    json_flag: bool = typer.Option(False, "--json", help="Output as JSON"),
    date: str | None = typer.Option(None, "--date", help="Snapshot date (YYYY-MM-DD)"),
) -> None:
    """Compute EOD NAV snapshot (valuation_source='eod_live')."""
    conn = get_connection()
    init_db(conn)
    data = compute_nav(conn, valuation_source="eod_live", snapshot_date=date)
    _emit_nav(data, json_flag=json_flag)


@nav_app.command("current")
def current(
    json_flag: bool = typer.Option(False, "--json", help="Output as JSON"),
) -> None:
    """Compute current intraday NAV (valuation_source='intraday_live')."""
    conn = get_connection()
    init_db(conn)
    data = compute_nav(conn, valuation_source="intraday_live")
    _emit_nav(data, json_flag=json_flag)
