"""Tests for --time-in-force on order buy and order sell commands."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from unittest.mock import MagicMock, call, patch

import pytest
from typer.testing import CliRunner

from nexus.cli import app
from nexus.db import init_db

runner = CliRunner()


def _broker_order_response(
    broker_id: str = "broker-123",
    client_order_id: str = "nx-test-AAPL-00000000",
    symbol: str = "AAPL",
    side: str = "sell",
    qty: int = 10,
) -> dict:
    return {
        "id": broker_id,
        "client_order_id": client_order_id,
        "status": "submitted",
        "symbol": symbol,
        "side": side,
        "qty": str(qty),
        "filled_qty": "0",
        "filled_avg_price": None,
        "submitted_at": "2026-01-01T10:00:00Z",
        "filled_at": None,
    }


def _setup_conn_with_position(symbol: str = "AAPL", qty: int = 10) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    init_db(conn)
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO broker_accounts (profile_name, margin_multiplier, cash_balance) VALUES (?, ?, ?)",
        ("paper1", 2.0, 100000.0),
    )
    conn.execute(
        "INSERT INTO strategies (name, broker_account_id, cash_balance, is_active, created_at) VALUES (?, ?, ?, ?, ?)",
        ("test_strat", 1, 10000.0, 1, now),
    )
    conn.execute(
        "INSERT INTO positions (strategy_id, symbol, qty, reserved_qty, avg_entry_price, opened_at, updated_at)"
        " VALUES (?, ?, ?, 0, ?, ?, ?)",
        (1, symbol, qty, 150.0, now, now),
    )
    conn.commit()
    return conn


class TestBrokerSubmitOrderTif:
    @patch("subprocess.run")
    def test_submit_order_passes_time_in_force(self, mock_subprocess):
        """submit_order passes --time-in-force to alpaca CLI when provided."""
        from nexus.broker.alpaca import AlpacaBroker

        mock_subprocess.return_value = MagicMock(
            returncode=0,
            stdout=json.dumps(_broker_order_response()),
            stderr="",
        )
        broker = AlpacaBroker("paper1")
        broker.submit_order("AAPL", 10, "sell", "stop", stop_price=140.0, time_in_force="gtc")

        args_used = mock_subprocess.call_args[0][0]
        assert "--time-in-force" in args_used
        assert "gtc" in args_used

    @patch("subprocess.run")
    def test_submit_order_omits_time_in_force_when_none(self, mock_subprocess):
        """submit_order does not pass --time-in-force when not provided."""
        from nexus.broker.alpaca import AlpacaBroker

        mock_subprocess.return_value = MagicMock(
            returncode=0,
            stdout=json.dumps(_broker_order_response()),
            stderr="",
        )
        broker = AlpacaBroker("paper1")
        broker.submit_order("AAPL", 10, "sell", "stop", stop_price=140.0)

        args_used = mock_subprocess.call_args[0][0]
        assert "--time-in-force" not in args_used


class TestOrderSellTif:
    @patch("nexus.cli.order.sync_outstanding_orders")
    @patch("nexus.cli.order.get_connection")
    @patch("subprocess.run")
    def test_sell_with_gtc_persists_time_in_force(self, mock_subprocess, mock_conn, mock_sync):
        """--time-in-force gtc is stored in DB and passed to broker."""
        conn = _setup_conn_with_position()
        mock_conn.return_value = conn
        mock_sync.return_value = None
        mock_subprocess.return_value = MagicMock(
            returncode=0,
            stdout=json.dumps(_broker_order_response(side="sell")),
            stderr="",
        )

        result = runner.invoke(app, [
            "--json", "order", "sell", "AAPL", "10",
            "--strategy", "test_strat",
            "--type", "stop",
            "--stop-price", "140.00",
            "--time-in-force", "gtc",
        ])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "ok"

        # Verify persisted in DB
        order = conn.execute("SELECT time_in_force FROM orders WHERE id = ?", (data["order_id"],)).fetchone()
        assert order["time_in_force"] == "gtc"

        # Verify passed to broker subprocess
        args_used = mock_subprocess.call_args[0][0]
        assert "--time-in-force" in args_used
        assert "gtc" in args_used

    @patch("nexus.cli.order.sync_outstanding_orders")
    @patch("nexus.cli.order.get_connection")
    @patch("subprocess.run")
    def test_sell_without_tif_stores_null(self, mock_subprocess, mock_conn, mock_sync):
        """Omitting --time-in-force stores NULL in DB."""
        conn = _setup_conn_with_position()
        mock_conn.return_value = conn
        mock_sync.return_value = None
        mock_subprocess.return_value = MagicMock(
            returncode=0,
            stdout=json.dumps(_broker_order_response(side="sell")),
            stderr="",
        )

        result = runner.invoke(app, [
            "--json", "order", "sell", "AAPL", "10",
            "--strategy", "test_strat",
            "--type", "stop",
            "--stop-price", "140.00",
        ])

        assert result.exit_code == 0
        data = json.loads(result.output)
        order = conn.execute("SELECT time_in_force FROM orders WHERE id = ?", (data["order_id"],)).fetchone()
        assert order["time_in_force"] is None


class TestOrderListTif:
    @patch("nexus.cli.order.get_connection")
    def test_order_list_includes_time_in_force(self, mock_conn):
        """order list JSON includes time_in_force field."""
        conn = _setup_conn_with_position()
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO orders (strategy_id, symbol, side, qty, order_type, time_in_force, status,"
            " client_order_id, filled_qty, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (1, "AAPL", "sell", 10, "stop", "gtc", "submitted",
             "nx-test-AAPL-tif", 0, now, now),
        )
        conn.commit()
        mock_conn.return_value = conn

        result = runner.invoke(app, ["--json", "order", "list", "--strategy", "test_strat"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["items"][0]["time_in_force"] == "gtc"


class TestOptionCloseAndIdempotency:
    @patch("nexus.cli.order.sync_outstanding_orders")
    @patch("nexus.cli.order.get_connection")
    @patch("subprocess.run")
    def test_option_buy_close_blocks_when_no_short_position(
        self, mock_subprocess, mock_conn, mock_sync
    ):
        """option-buy --close must reject if no open short option exists (never open long)."""
        conn = _setup_conn_with_position()
        mock_conn.return_value = conn
        mock_sync.return_value = None

        result = runner.invoke(
            app,
            [
                "--json",
                "order",
                "option-buy",
                "CMCSA261204P00024000",
                "1",
                "--strategy",
                "test_strat",
                "--limit-price",
                "0.15",
                "--close",
            ],
        )
        assert result.exit_code == 1
        data = json.loads(result.output.splitlines()[0])
        assert "no short position" in data["error"]
        mock_subprocess.assert_not_called()

    @patch("nexus.cli.order.sync_outstanding_orders")
    @patch("nexus.cli.order.get_connection")
    @patch("subprocess.run")
    def test_custom_client_order_id_rejects_duplicate(
        self, mock_subprocess, mock_conn, mock_sync
    ):
        """Passing the same --client-order-id twice must reject the second submission."""
        conn = _setup_conn_with_position()
        mock_conn.return_value = conn
        mock_sync.return_value = None
        mock_subprocess.return_value = MagicMock(
            returncode=0,
            stdout=json.dumps(
                _broker_order_response(
                    side="sell", client_order_id="custom-idemp-key-1"
                )
            ),
            stderr="",
        )

        first = runner.invoke(
            app,
            [
                "--json",
                "order",
                "sell",
                "AAPL",
                "5",
                "--strategy",
                "test_strat",
                "--type",
                "limit",
                "--limit-price",
                "160.0",
                "--client-order-id",
                "custom-idemp-key-1",
            ],
        )
        assert first.exit_code == 0
        first_data = json.loads(first.output)
        assert first_data["client_order_id"] == "custom-idemp-key-1"

        # Mark first order filled so the duplicate-idempotency check (not in-flight check) triggers
        conn.execute(
            "UPDATE orders SET status = 'filled' WHERE id = ?",
            (first_data["order_id"],),
        )
        conn.commit()

        second = runner.invoke(
            app,
            [
                "--json",
                "order",
                "sell",
                "AAPL",
                "5",
                "--strategy",
                "test_strat",
                "--type",
                "limit",
                "--limit-price",
                "160.0",
                "--client-order-id",
                "custom-idemp-key-1",
            ],
        )
        assert second.exit_code == 1
        second_data = json.loads(second.output.splitlines()[0])
        assert "Duplicate client_order_id" in second_data["error"]
        assert mock_subprocess.call_count == 1


class TestOrderBuyAllowAdd:
    @patch("nexus.cli.order.sync_outstanding_orders")
    @patch("nexus.cli.order.get_connection")
    @patch("subprocess.run")
    def test_buy_without_allow_add_still_blocks_existing_position(
        self, mock_subprocess, mock_conn, mock_sync
    ):
        conn = _setup_conn_with_position(symbol="BIL", qty=6)
        mock_conn.return_value = conn
        mock_sync.return_value = None
        mock_subprocess.return_value = MagicMock(
            returncode=0,
            stdout=json.dumps({"price": "91.64"}),
            stderr="",
        )

        result = runner.invoke(
            app,
            ["--json", "order", "buy", "BIL", "10", "--strategy", "test_strat"],
        )
        assert result.exit_code == 1
        data = json.loads(result.output.splitlines()[0])
        assert "already holding position in BIL" in data["error"]

    @patch("nexus.cli.order.sync_outstanding_orders")
    @patch("nexus.cli.order.get_connection")
    @patch("subprocess.run")
    def test_buy_with_allow_add_succeeds_when_no_open_broker_orders(
        self, mock_subprocess, mock_conn, mock_sync
    ):
        conn = _setup_conn_with_position(symbol="BIL", qty=6)
        mock_conn.return_value = conn
        mock_sync.return_value = None
        mock_subprocess.side_effect = [
            # 1. broker.get_last_price("BIL")
            MagicMock(returncode=0, stdout=json.dumps({"price": "91.64"}), stderr=""),
            # 2. broker.list_orders("open")
            MagicMock(returncode=0, stdout=json.dumps([]), stderr=""),
            # 3. broker.submit_order(...)
            MagicMock(
                returncode=0,
                stdout=json.dumps(_broker_order_response(symbol="BIL", side="buy", qty=10)),
                stderr="",
            ),
        ]

        result = runner.invoke(
            app,
            [
                "--json",
                "order",
                "buy",
                "BIL",
                "10",
                "--strategy",
                "test_strat",
                "--allow-add",
            ],
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["status"] == "ok"

    @patch("nexus.cli.order.sync_outstanding_orders")
    @patch("nexus.cli.order.get_connection")
    @patch("subprocess.run")
    def test_buy_with_allow_add_blocks_open_broker_order_on_symbol(
        self, mock_subprocess, mock_conn, mock_sync
    ):
        conn = _setup_conn_with_position(symbol="BIL", qty=6)
        mock_conn.return_value = conn
        mock_sync.return_value = None
        mock_subprocess.side_effect = [
            MagicMock(returncode=0, stdout=json.dumps({"price": "91.64"}), stderr=""),
            MagicMock(
                returncode=0,
                stdout=json.dumps([_broker_order_response(symbol="BIL", side="buy", qty=10)]),
                stderr="",
            ),
        ]

        result = runner.invoke(
            app,
            [
                "--json",
                "order",
                "buy",
                "BIL",
                "10",
                "--strategy",
                "test_strat",
                "--allow-add",
            ],
        )
        assert result.exit_code == 1
        data = json.loads(result.output.splitlines()[0])
        assert "open broker buy order" in data["error"]

    @patch("nexus.cli.order.sync_outstanding_orders")
    @patch("nexus.cli.order.get_connection")
    @patch("subprocess.run")
    def test_buy_with_allow_add_blocks_when_broker_open_check_fails(
        self, mock_subprocess, mock_conn, mock_sync
    ):
        conn = _setup_conn_with_position(symbol="BIL", qty=6)
        mock_conn.return_value = conn
        mock_sync.return_value = None
        mock_subprocess.side_effect = [
            MagicMock(returncode=0, stdout=json.dumps({"price": "91.64"}), stderr=""),
            MagicMock(returncode=1, stdout="", stderr="broker timeout"),
        ]

        result = runner.invoke(
            app,
            [
                "--json",
                "order",
                "buy",
                "BIL",
                "10",
                "--strategy",
                "test_strat",
                "--allow-add",
            ],
        )
        assert result.exit_code == 1
        data = json.loads(result.output.splitlines()[0])
        assert "cannot verify open broker orders" in data["error"]

    @patch("nexus.cli.order.sync_outstanding_orders")
    @patch("nexus.cli.order.get_connection")
    def test_buy_with_allow_add_and_short_is_rejected(self, mock_conn, mock_sync):
        conn = _setup_conn_with_position(symbol="BIL", qty=-6)
        mock_conn.return_value = conn
        mock_sync.return_value = None

        result = runner.invoke(
            app,
            [
                "--json",
                "order",
                "buy",
                "BIL",
                "6",
                "--strategy",
                "test_strat",
                "--short",
                "--allow-add",
            ],
        )
        assert result.exit_code == 1
        data = json.loads(result.output.splitlines()[0])
        assert "--allow-add" in data["error"]
