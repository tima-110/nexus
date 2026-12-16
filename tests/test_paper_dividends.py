"""Tests for Nexus paper-mode cash dividend simulation and EOD position snapshots."""

from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

from nexus.broker.alpaca import AlpacaBroker
from nexus.broker.types import BrokerAccount, BrokerCashDividend
from nexus.doctor import _check_balance_consistent
from nexus.ledger import (
    estimate_qty_entering_date,
    process_paper_dividend,
    record_position_snapshots,
)
from nexus.reconciler import ReconcileResult, _sync_paper_dividends


def test_estimate_qty_entering_date_walks_back_post_ex_fills(conn, sample_broker):
    """If 265 shares were held entering ex_date and 7 were bought later, entitlement is 265."""
    conn.execute(
        "INSERT INTO strategies (name, broker_account_id, cash_balance, is_active, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        ("core_rotation", sample_broker, 62.08, 1, "2026-11-23T04:16:37+00:00"),
    )
    sid = conn.execute("SELECT id FROM strategies WHERE name='core_rotation'").fetchone()["id"]
    conn.execute(
        "INSERT INTO positions (strategy_id, symbol, qty, avg_entry_price, opened_at, updated_at) "
        "VALUES (?, 'BIL', 272, 91.67, '2026-11-25T14:35:04+00:00', '2026-12-10T14:38:31+00:00')",
        (sid,),
    )
    conn.execute(
        "INSERT INTO orders (strategy_id, symbol, side, qty, order_type, status, asset_class, "
        "filled_qty, filled_avg_price, filled_at, created_at) "
        "VALUES (?, 'BIL', 'buy', 7, 'market', 'filled', 'equity', 7, 91.48, "
        "'2026-12-10T14:38:31+00:00', '2026-12-10T14:36:39+00:00')",
        (sid,),
    )
    conn.commit()

    assert estimate_qty_entering_date(conn, sid, "BIL", "2026-12-01") == 265
    # Before strategy existed -> 0
    assert estimate_qty_entering_date(conn, sid, "BIL", "2026-11-02") == 0


def test_estimate_qty_entering_date_when_closed_after_ex_date(conn, sample_broker):
    """A position held entering ex_date and sold later on/after ex_date still gets entitlement."""
    conn.execute(
        "INSERT INTO strategies (name, broker_account_id, cash_balance, is_active, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        ("simple_follow", sample_broker, 10000.0, 1, "2026-11-01T00:00:00+00:00"),
    )
    sid = conn.execute("SELECT id FROM strategies WHERE name='simple_follow'").fetchone()["id"]
    # Current positions table has 0 rows because sold on 2026-12-01 afternoon
    conn.execute(
        "INSERT INTO orders (strategy_id, symbol, side, qty, order_type, status, asset_class, "
        "filled_qty, filled_avg_price, filled_at, created_at) "
        "VALUES (?, 'AAPL', 'sell', 50, 'market', 'filled', 'equity', 50, 220.0, "
        "'2026-12-01T15:00:00+00:00', '2026-12-01T15:00:00+00:00')",
        (sid,),
    )
    conn.commit()

    assert estimate_qty_entering_date(conn, sid, "AAPL", "2026-12-01") == 50


def test_record_position_snapshots_used_when_no_intervening_fills(conn, sample_strategy):
    """EOD snapshot strictly before target_date is used when no fills occurred before target_date."""
    conn.execute(
        "UPDATE strategies SET created_at = '2026-11-01T00:00:00+00:00' WHERE id = ?",
        (sample_strategy,),
    )
    conn.execute(
        "INSERT INTO positions (strategy_id, symbol, qty, avg_entry_price, opened_at, updated_at) "
        "VALUES (?, 'BIL', 100, 91.50, '2026-11-10T14:30:00+00:00', '2026-11-10T14:30:00+00:00')",
        (sample_strategy,),
    )
    conn.commit()

    count = record_position_snapshots(conn, "2026-11-30")
    assert count == 1
    assert estimate_qty_entering_date(conn, sample_strategy, "BIL", "2026-12-01") == 100


def test_process_paper_dividend_long_short_idempotent(conn, sample_strategy):
    """Credits long, debits short, skips duplicate corporate_action_id, keeps doctor consistent."""
    res1 = process_paper_dividend(
        conn,
        corporate_action_id="ca-bil-dec",
        strategy_id=sample_strategy,
        symbol="BIL",
        ex_date="2026-12-01",
        payable_date="2026-12-04",
        qty=265,
        rate=0.29709,
    )
    assert res1["status"] == "applied"
    assert res1["amount"] == 78.73

    # Duplicate call must be idempotent
    res_dup = process_paper_dividend(
        conn,
        corporate_action_id="ca-bil-dec",
        strategy_id=sample_strategy,
        symbol="BIL",
        ex_date="2026-12-01",
        payable_date="2026-12-04",
        qty=265,
        rate=0.29709,
    )
    assert res_dup["status"] == "already_processed"

    # Short position debits cash
    res_short = process_paper_dividend(
        conn,
        corporate_action_id="ca-aapl-short",
        strategy_id=sample_strategy,
        symbol="AAPL",
        ex_date="2026-12-05",
        payable_date="2026-12-10",
        qty=-100,
        rate=0.25,
    )
    assert res_short["status"] == "applied"
    assert res_short["amount"] == -25.0

    bal = conn.execute(
        "SELECT cash_balance FROM strategies WHERE id = ?", (sample_strategy,)
    ).fetchone()["cash_balance"]
    assert round(bal, 2) == 10053.73
    assert _check_balance_consistent(conn).passed is True


@patch("nexus.reconciler.AlpacaBroker")
def test_sync_paper_dividends_respects_paper_only_and_payable_date(
    mock_broker_cls, conn, sample_broker, tmp_path: Path
):
    """Paper accounts simulate payable dividends; live accounts and future payable dates are skipped."""
    conn.execute(
        "INSERT INTO strategies (name, broker_account_id, cash_balance, is_active, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        ("core_rotation", sample_broker, 100.0, 1, "2026-11-01T00:00:00+00:00"),
    )
    sid = conn.execute("SELECT id FROM strategies WHERE name='core_rotation'").fetchone()["id"]
    conn.execute(
        "INSERT INTO positions (strategy_id, symbol, qty, avg_entry_price, opened_at, updated_at) "
        "VALUES (?, 'BIL', 265, 91.60, '2026-11-25T14:35:00+00:00', '2026-11-25T14:35:00+00:00')",
        (sid,),
    )
    conn.commit()

    audit_path = tmp_path / "audit.jsonl"
    mock_broker = MagicMock()
    mock_broker_cls.return_value = mock_broker

    # 1. Live account -> skipped completely
    mock_broker.get_account.return_value = BrokerAccount(
        cash=Decimal("10000"),
        buying_power=Decimal("20000"),
        equity=Decimal("10000"),
        account_number="LA9999999",
    )
    res_live = ReconcileResult()
    _sync_paper_dividends(conn, res_live, dry_run=False, audit_path=audit_path)
    assert res_live.dividend_events == []
    mock_broker.list_cash_dividends.assert_not_called()

    # 2. Paper account -> payable dividend applied, future payable dividend skipped
    mock_broker.get_account.return_value = BrokerAccount(
        cash=Decimal("10000"),
        buying_power=Decimal("20000"),
        equity=Decimal("10000"),
        account_number="PA3YOMM1KE29",
    )
    mock_broker.list_cash_dividends.return_value = [
        BrokerCashDividend(
            corporate_action_id="ca-paid",
            symbol="BIL",
            ex_date="2026-12-01",
            payable_date="2026-12-04",
            record_date="2026-12-01",
            rate=Decimal("0.29709"),
        ),
        BrokerCashDividend(
            corporate_action_id="ca-future",
            symbol="BIL",
            ex_date="2099-01-02",
            payable_date="2099-01-05",
            record_date="2099-01-02",
            rate=Decimal("0.30"),
        ),
    ]

    with patch("nexus.reconciler.datetime") as mock_dt:
        from zoneinfo import ZoneInfo

        fixed_now = datetime(2026, 12, 16, 11, 30, tzinfo=ZoneInfo("America/New_York"))
        mock_dt.now.return_value = fixed_now
        res_dry = ReconcileResult()
        _sync_paper_dividends(conn, res_dry, dry_run=True, audit_path=audit_path)
        assert len(res_dry.dividend_events) == 1
        assert res_dry.dividend_events[0]["status"] == "would_apply"
        assert res_dry.dividend_events[0]["amount"] == 78.73

        res_apply = ReconcileResult()
        _sync_paper_dividends(conn, res_apply, dry_run=False, audit_path=audit_path)
        assert len(res_apply.dividend_events) == 1
        assert res_apply.dividend_events[0]["status"] == "applied"

    bal = conn.execute("SELECT cash_balance FROM strategies WHERE id = ?", (sid,)).fetchone()["cash_balance"]
    assert round(bal, 2) == 178.73


@patch("subprocess.run")
def test_alpaca_broker_list_cash_dividends_parses_and_paginates(mock_subproc):
    """AlpacaBroker.list_cash_dividends handles pagination and parses decimal rates."""
    page1 = MagicMock(
        returncode=0,
        stdout=json.dumps({
            "corporate_actions": {
                "cash_dividends": [
                    {
                        "id": "ca-1",
                        "symbol": "BIL",
                        "ex_date": "2026-11-02",
                        "payable_date": "2026-11-05",
                        "record_date": "2026-11-02",
                        "rate": 0.308493,
                        "special": False,
                    }
                ]
            },
            "next_page_token": "tok2",
        }),
        stderr="",
    )
    page2 = MagicMock(
        returncode=0,
        stdout=json.dumps({
            "corporate_actions": {
                "cash_dividends": [
                    {
                        "id": "ca-2",
                        "symbol": "BIL",
                        "ex_date": "2026-12-01",
                        "payable_date": "2026-12-04",
                        "record_date": "2026-12-01",
                        "rate": 0.29709,
                        "special": False,
                    }
                ]
            },
            "next_page_token": None,
        }),
        stderr="",
    )
    mock_subproc.side_effect = [page1, page2]
    broker = AlpacaBroker("general")
    divs = broker.list_cash_dividends(["BIL"], "2026-11-01", "2026-12-16")
    assert len(divs) == 2
    assert divs[0].corporate_action_id == "ca-1"
    assert divs[1].rate == Decimal("0.29709")
