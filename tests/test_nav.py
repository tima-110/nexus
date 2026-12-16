"""Unit tests for broker-agnostic NAV valuation and `nexus nav` CLI."""

from __future__ import annotations

import json
from decimal import Decimal
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from nexus.broker.alpaca import AlpacaBroker
from nexus.broker.types import BrokerAdapter
from nexus.cli import app
from nexus.nav import compute_nav

runner = CliRunner()


class FakeBroker:
    """In-memory broker adapter for deterministic NAV tests."""

    def __init__(self, marks: dict[str, float] | None = None, *, fail: bool = False) -> None:
        self._marks = marks or {}
        self._fail = fail
        self.calls: list[tuple[list[str], list[str] | None]] = []

    def get_position_marks(
        self,
        symbols: list[str],
        option_symbols: list[str] | None = None,
    ) -> dict[str, float]:
        self.calls.append((symbols, option_symbols))
        if self._fail:
            raise RuntimeError("broker unreachable")
        wanted = set(symbols) | set(option_symbols or [])
        return {k: v for k, v in self._marks.items() if k in wanted}


class TestAlpacaGetPositionMarks:
    def test_satisfies_broker_adapter_protocol(self):
        broker = AlpacaBroker("paper1")
        assert isinstance(broker, BrokerAdapter)

    def test_empty_symbols_returns_empty_without_cli_call(self):
        broker = AlpacaBroker("paper1")
        with patch.object(broker, "_run") as mock_run:
            assert broker.get_position_marks([], []) == {}
            mock_run.assert_not_called()

    def test_fetches_equities_and_options_from_position_list_and_falls_back_to_last_price(self):
        broker = AlpacaBroker("paper1")
        pos_list = [
            {"symbol": "AAPL", "asset_class": "us_equity", "current_price": "210.50"},
            {
                "symbol": "AAPL260116P00200000",
                "asset_class": "us_option",
                "current_price": "3.25",
            },
        ]
        with (
            patch.object(broker, "_run", return_value=pos_list),
            patch.object(broker, "get_last_price", return_value=Decimal("500.00")) as mock_last,
        ):
            marks = broker.get_position_marks(
                ["AAPL", "MSFT"],
                option_symbols=["AAPL260116P00200000", "MISSING260116C00100000"],
            )

        assert marks == {
            "AAPL": 210.50,
            "AAPL260116P00200000": 3.25,
            "MSFT": 500.00,
        }
        mock_last.assert_called_once_with("MSFT")

    def test_gracefully_returns_empty_on_errors(self):
        broker = AlpacaBroker("paper1")
        with (
            patch.object(broker, "_run", side_effect=RuntimeError("cli failed")),
            patch.object(broker, "get_last_price", side_effect=RuntimeError("no quote")),
        ):
            marks = broker.get_position_marks(["AAPL"], option_symbols=["AAPL260116P00200000"])
        assert marks == {}


class TestComputeNav:
    def test_long_and_short_equities_with_reservations(self, conn, sample_strategy):
        # Cash = 10,000; Reservation = 1,500 => free_cash = 8,500
        conn.execute(
            "INSERT INTO orders (strategy_id, symbol, side, qty, order_type, status, client_order_id) "
            "VALUES (?, 'NVDA', 'buy', 10, 'limit', 'submitted', 'cid-1')",
            (sample_strategy,),
        )
        order_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO reservations (strategy_id, order_id, amount, created_at) VALUES (?, ?, ?, '2026-01-01T00:00:00Z')",
            (sample_strategy, order_id, 1500.0),
        )
        # Long 10 AAPL @ 150 avg, mark 160 => +1600
        conn.execute(
            "INSERT INTO positions (strategy_id, symbol, qty, avg_entry_price) VALUES (?, 'AAPL', 10, 150.0)",
            (sample_strategy,),
        )
        # Short 5 TSLA @ 200 avg, mark 220 => short_mv = 1100, mv = -1100
        conn.execute(
            "INSERT INTO positions (strategy_id, symbol, qty, avg_entry_price) VALUES (?, 'TSLA', -5, 200.0)",
            (sample_strategy,),
        )
        conn.commit()

        fake = FakeBroker({"AAPL": 160.0, "TSLA": 220.0})
        nav = compute_nav(
            conn,
            valuation_source="eod_live",
            snapshot_date="2026-12-16",
            broker_factory=lambda _profile: fake,
        )

        assert nav["snapshot_date"] == "2026-12-16"
        assert nav["valuation_source"] == "eod_live"
        assert len(nav["strategies"]) == 1

        s = nav["strategies"][0]
        assert s["strategy_id"] == "test_strat"
        assert s["broker"] == "paper1"
        assert s["total_cash"] == 10000.0
        assert s["reserved_cash"] == 1500.0
        assert s["free_cash"] == 8500.0
        assert s["long_market_value"] == 1600.0
        assert s["short_market_value"] == 1100.0
        assert s["options_net_value"] == 0.0
        # NLV = 10000 + 1600 - 1100 + 0 = 10500
        assert s["net_liquidation_value"] == 10500.0

        pos_by_sym = {p["symbol"]: p for p in s["positions"]}
        assert pos_by_sym["AAPL"] == {
            "symbol": "AAPL",
            "asset_class": "equity",
            "side": "long",
            "qty": 10.0,
            "avg_entry_price": 150.0,
            "mark_price": 160.0,
            "market_value": 1600.0,
            "price_source": "broker",
        }
        assert pos_by_sym["TSLA"] == {
            "symbol": "TSLA",
            "asset_class": "equity",
            "side": "short",
            "qty": 5.0,
            "avg_entry_price": 200.0,
            "mark_price": 220.0,
            "market_value": -1100.0,
            "price_source": "broker",
        }

    def test_short_csp_and_cc_options_and_long_option(self, conn, sample_strategy):
        # Short 2 CSPs @ avg 2.50, mark 1.80 => -2 * 100 * 1.80 = -360
        conn.execute(
            "INSERT INTO option_positions "
            "(strategy_id, symbol, underlying, option_right, side, qty, avg_entry_price, strike, expiry) "
            "VALUES (?, 'AAPL260116P00200000', 'AAPL', 'put', 'short', 2, 2.50, 200.0, '2026-01-16')",
            (sample_strategy,),
        )
        # Short 1 CC @ avg 3.00, mark 4.00 => -1 * 100 * 4.00 = -400
        conn.execute(
            "INSERT INTO option_positions "
            "(strategy_id, symbol, underlying, option_right, side, qty, avg_entry_price, strike, expiry) "
            "VALUES (?, 'MSFT260116C00450000', 'MSFT', 'call', 'short', 1, 3.00, 450.0, '2026-01-16')",
            (sample_strategy,),
        )
        # Long 1 call @ avg 5.00, mark 6.50 => +1 * 100 * 6.50 = +650
        conn.execute(
            "INSERT INTO option_positions "
            "(strategy_id, symbol, underlying, option_right, side, qty, avg_entry_price, strike, expiry) "
            "VALUES (?, 'SPY260116C00600000', 'SPY', 'call', 'long', 1, 5.00, 600.0, '2026-01-16')",
            (sample_strategy,),
        )
        conn.commit()

        fake = FakeBroker(
            {
                "AAPL260116P00200000": 1.80,
                "MSFT260116C00450000": 4.00,
                "SPY260116C00600000": 6.50,
            }
        )
        nav = compute_nav(conn, broker_factory=lambda _p: fake)
        s = nav["strategies"][0]

        # options_net_value = -360 - 400 + 650 = -110
        assert s["options_net_value"] == -110.0
        assert s["net_liquidation_value"] == 9890.0

        by_sym = {p["symbol"]: p for p in s["positions"]}
        assert by_sym["AAPL260116P00200000"]["market_value"] == -360.0
        assert by_sym["AAPL260116P00200000"]["asset_class"] == "option"
        assert by_sym["AAPL260116P00200000"]["side"] == "short"
        assert by_sym["MSFT260116C00450000"]["market_value"] == -400.0
        assert by_sym["SPY260116C00600000"]["market_value"] == 650.0

    def test_fallback_to_cost_basis_when_mark_missing_or_broker_fails(self, conn, sample_strategy):
        conn.execute(
            "INSERT INTO positions (strategy_id, symbol, qty, avg_entry_price) VALUES (?, 'AAPL', 10, 150.0)",
            (sample_strategy,),
        )
        conn.execute(
            "INSERT INTO option_positions "
            "(strategy_id, symbol, underlying, option_right, side, qty, avg_entry_price, strike, expiry) "
            "VALUES (?, 'AAPL260116P00200000', 'AAPL', 'put', 'short', 1, 2.25, 200.0, '2026-01-16')",
            (sample_strategy,),
        )
        conn.commit()

        # Partial marks: equity present, option missing
        nav_partial = compute_nav(conn, broker_factory=lambda _p: FakeBroker({"AAPL": 170.0}))
        pos_map = {p["symbol"]: p for p in nav_partial["strategies"][0]["positions"]}
        assert pos_map["AAPL"]["price_source"] == "broker"
        assert pos_map["AAPL"]["mark_price"] == 170.0
        assert pos_map["AAPL260116P00200000"]["price_source"] == "cost_basis"
        assert pos_map["AAPL260116P00200000"]["mark_price"] == 2.25
        assert pos_map["AAPL260116P00200000"]["market_value"] == -225.0

        # Broker raises exception -> all fall back to cost_basis
        nav_err = compute_nav(conn, broker_factory=lambda _p: FakeBroker(fail=True))
        s_err = nav_err["strategies"][0]
        assert all(p["price_source"] == "cost_basis" for p in s_err["positions"])
        # 10000 + 1500 - 225 = 11275
        assert s_err["net_liquidation_value"] == 11275.0

    def test_aggregate_sums_multiple_active_strategies_and_skips_inactive(self, conn, sample_broker):
        conn.execute(
            "INSERT INTO broker_accounts (profile_name, margin_multiplier, cash_balance) "
            "VALUES ('paper2', 2.0, 50000.0)"
        )
        broker2_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

        conn.execute(
            "INSERT INTO strategies (name, broker_account_id, cash_balance, is_active) "
            "VALUES ('alpha', ?, 20000.0, 1)",
            (sample_broker,),
        )
        alpha_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

        conn.execute(
            "INSERT INTO strategies (name, broker_account_id, cash_balance, is_active) "
            "VALUES ('beta', ?, 15000.0, 1)",
            (broker2_id,),
        )
        beta_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

        # Inactive strategy should be excluded
        conn.execute(
            "INSERT INTO strategies (name, broker_account_id, cash_balance, is_active) "
            "VALUES ('retired', ?, 99999.0, 0)",
            (sample_broker,),
        )

        conn.execute(
            "INSERT INTO positions (strategy_id, symbol, qty, avg_entry_price) VALUES (?, 'AAPL', 10, 100.0)",
            (alpha_id,),
        )
        conn.execute(
            "INSERT INTO option_positions "
            "(strategy_id, symbol, underlying, option_right, side, qty, avg_entry_price, strike, expiry) "
            "VALUES (?, 'QQQ260116P00400000', 'QQQ', 'put', 'short', 1, 3.00, 400.0, '2026-01-16')",
            (beta_id,),
        )
        conn.commit()

        marks_map = {
            "paper1": FakeBroker({"AAPL": 120.0}),
            "paper2": FakeBroker({"QQQ260116P00400000": 2.50}),
        }
        nav = compute_nav(conn, broker_factory=lambda p: marks_map[p])

        assert [s["strategy_id"] for s in nav["strategies"]] == ["alpha", "beta"]
        agg = nav["aggregate"]
        assert agg["strategy_id"] == "__aggregate__"
        assert agg["total_cash"] == 35000.0
        assert agg["free_cash"] == 35000.0
        assert agg["reserved_cash"] == 0.0
        assert agg["long_market_value"] == 1200.0
        assert agg["short_market_value"] == 0.0
        assert agg["options_net_value"] == -250.0
        # alpha NLV = 21200, beta NLV = 14750 => aggregate = 35950
        assert agg["net_liquidation_value"] == 35950.0


class TestNavCli:
    def test_cli_nav_snapshot_json_and_date(self, conn, sample_strategy):
        conn.execute(
            "INSERT INTO positions (strategy_id, symbol, qty, avg_entry_price) VALUES (?, 'AAPL', 10, 150.0)",
            (sample_strategy,),
        )
        conn.commit()

        with (
            patch("nexus.cli.nav.get_connection", return_value=conn),
            patch("nexus.nav.AlpacaBroker", return_value=FakeBroker({"AAPL": 165.0})),
        ):
            result = runner.invoke(app, ["nav", "snapshot", "--json", "--date", "2026-12-16"])

        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["valuation_source"] == "eod_live"
        assert payload["snapshot_date"] == "2026-12-16"
        assert payload["aggregate"]["strategy_id"] == "__aggregate__"
        assert payload["aggregate"]["net_liquidation_value"] == 11650.0

    def test_cli_nav_current_json(self, conn, sample_strategy):
        with (
            patch("nexus.cli.nav.get_connection", return_value=conn),
            patch("nexus.nav.AlpacaBroker", return_value=FakeBroker()),
        ):
            result = runner.invoke(app, ["nav", "current", "--json"])

        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["valuation_source"] == "intraday_live"
        assert payload["aggregate"]["net_liquidation_value"] == 10000.0

    def test_cli_global_json_flag_also_works(self, conn, sample_strategy):
        with (
            patch("nexus.cli.nav.get_connection", return_value=conn),
            patch("nexus.nav.AlpacaBroker", return_value=FakeBroker()),
        ):
            result = runner.invoke(app, ["--json", "nav", "current"])

        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["valuation_source"] == "intraday_live"
        assert payload["aggregate"]["net_liquidation_value"] == 10000.0
