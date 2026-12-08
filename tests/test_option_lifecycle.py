"""Tests for option expiry / assignment / exercise ingestion."""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from nexus.broker.types import BrokerOptionActivity
from nexus.ledger import process_option_fill, process_option_lifecycle_event
from nexus.reconciler import ReconcileResult, _sync_option_lifecycle_events


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _open_option(conn, strategy_id, symbol, side, qty=1, price=1.0, reserve=0.0):
    """Open an option via the real fill path. Returns the opening order id."""
    order_side = "sell" if side == "short" else "buy"
    cur = conn.execute(
        "INSERT INTO orders (strategy_id, symbol, side, qty, order_type, limit_price,"
        " time_in_force, status, client_order_id, reserved_amount, filled_qty, actor,"
        " created_at, updated_at) VALUES (?, ?, ?, ?, 'limit', ?, 'day', 'submitted', ?,"
        " 0, 0, 'test', ?, ?)",
        (strategy_id, symbol, order_side, qty, price, f"cid-{symbol}-{side}", _now(), _now()),
    )
    order_id = cur.lastrowid
    if reserve:
        conn.execute(
            "INSERT INTO reservations (strategy_id, order_id, amount, created_at) VALUES (?, ?, ?, ?)",
            (strategy_id, order_id, reserve, _now()),
        )
    conn.commit()
    process_option_fill(conn, order_id, qty, price, _now())
    return order_id


def _opt_pos(conn, symbol):
    return conn.execute("SELECT * FROM option_positions WHERE symbol = ?", (symbol,)).fetchone()


def _cash(conn, strategy_id):
    return conn.execute("SELECT cash_balance FROM strategies WHERE id = ?", (strategy_id,)).fetchone()[0]


def _txn_sum(conn, strategy_id):
    return conn.execute(
        "SELECT COALESCE(SUM(amount), 0) FROM transactions WHERE strategy_id = ?", (strategy_id,)
    ).fetchone()[0]


class TestLifecycleLedger:
    def test_short_put_assignment_buys_shares(self, conn, sample_strategy):
        sid = sample_strategy
        sym = "WFC261204P00086000"
        order_id = _open_option(conn, sid, sym, "short", price=4.05, reserve=8600.0)
        cash_after_open = _cash(conn, sid)
        pos_id = _opt_pos(conn, sym)["id"]

        out = process_option_lifecycle_event(conn, "act-1", "OPASN", pos_id, 1)

        assert out["status"] == "applied"
        assert _opt_pos(conn, sym) is None
        assert conn.execute("SELECT COUNT(*) FROM reservations WHERE order_id = ?", (order_id,)).fetchone()[0] == 0
        stock = conn.execute("SELECT qty, avg_entry_price FROM positions WHERE symbol = 'WFC'").fetchone()
        assert stock["qty"] == 100
        assert stock["avg_entry_price"] == 86.0
        assert _cash(conn, sid) == pytest.approx(cash_after_open - 8600.0)
        assert _cash(conn, sid) == pytest.approx(10000.0 + _txn_sum(conn, sid) - 10000.0)
        types = [r[0] for r in conn.execute("SELECT type FROM transactions WHERE strategy_id = ? ORDER BY id", (sid,))]
        assert types[-2:] == ["assign_short_put", "assign_buy_shares"]

    def test_expiry_short_put_releases_collateral_only(self, conn, sample_strategy):
        sid = sample_strategy
        sym = "CMCSA261218P00025000"
        order_id = _open_option(conn, sid, sym, "short", price=0.61, reserve=2500.0)
        cash_before = _cash(conn, sid)

        process_option_lifecycle_event(conn, "act-2", "OPEXP", _opt_pos(conn, sym)["id"], 1)

        assert _opt_pos(conn, sym) is None
        assert _cash(conn, sid) == cash_before
        assert conn.execute("SELECT COUNT(*) FROM reservations WHERE order_id = ?", (order_id,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0] == 0

    def test_expiry_long_put_removes_position_no_cash(self, conn, sample_strategy):
        sid = sample_strategy
        sym = "CMCSA261204P00024000"
        _open_option(conn, sid, sym, "long", price=0.15)
        cash_before = _cash(conn, sid)

        process_option_lifecycle_event(conn, "act-3", "OPEXP", _opt_pos(conn, sym)["id"], 1)

        assert _opt_pos(conn, sym) is None
        assert _cash(conn, sid) == cash_before

    def test_idempotent_on_activity_id(self, conn, sample_strategy):
        sid = sample_strategy
        sym = "WFC261204P00086000"
        _open_option(conn, sid, sym, "short", price=4.05, reserve=8600.0)
        pos_id = _opt_pos(conn, sym)["id"]
        process_option_lifecycle_event(conn, "act-4", "OPASN", pos_id, 1)
        cash = _cash(conn, sid)

        again = process_option_lifecycle_event(conn, "act-4", "OPASN", pos_id, 1)

        assert again["status"] == "already_processed"
        assert _cash(conn, sid) == cash
        assert conn.execute("SELECT qty FROM positions WHERE symbol = 'WFC'").fetchone()["qty"] == 100

    def test_short_call_assignment_delivers_shares(self, conn, sample_strategy):
        sid = sample_strategy
        conn.execute(
            "INSERT INTO positions (strategy_id, symbol, qty, reserved_qty, avg_entry_price, opened_at, updated_at)"
            " VALUES (?, 'WFC', 100, 100, 82.0, ?, ?)", (sid, _now(), _now()),
        )
        conn.commit()
        sym = "WFC261218C00085000"
        _open_option(conn, sid, sym, "short", price=1.0)
        cash_before = _cash(conn, sid)

        process_option_lifecycle_event(conn, "act-5", "OPASN", _opt_pos(conn, sym)["id"], 1)

        assert conn.execute("SELECT COUNT(*) FROM positions WHERE symbol = 'WFC'").fetchone()[0] == 0
        assert _cash(conn, sid) == pytest.approx(cash_before + 8500.0)

    def test_short_call_assignment_without_shares_fails_atomically(self, conn, sample_strategy):
        sid = sample_strategy
        sym = "WFC261218C00085000"
        _open_option(conn, sid, sym, "short", price=1.0)
        cash_before = _cash(conn, sid)

        with pytest.raises(ValueError):
            process_option_lifecycle_event(conn, "act-6", "OPASN", _opt_pos(conn, sym)["id"], 1)
        conn.rollback()

        assert _opt_pos(conn, sym) is not None
        assert _cash(conn, sid) == cash_before
        assert conn.execute("SELECT COUNT(*) FROM option_lifecycle_events").fetchone()[0] == 0

    def test_assignment_on_long_position_rejected(self, conn, sample_strategy):
        sym = "WFC261204P00086000"
        _open_option(conn, sample_strategy, sym, "long", price=1.0)
        with pytest.raises(ValueError):
            process_option_lifecycle_event(conn, "act-7", "OPASN", _opt_pos(conn, sym)["id"], 1)

    def test_long_put_exercise_sells_shares(self, conn, sample_strategy):
        sid = sample_strategy
        conn.execute(
            "INSERT INTO positions (strategy_id, symbol, qty, reserved_qty, avg_entry_price, opened_at, updated_at)"
            " VALUES (?, 'WFC', 100, 0, 90.0, ?, ?)", (sid, _now(), _now()),
        )
        conn.commit()
        sym = "WFC261204P00086000"
        _open_option(conn, sid, sym, "long", price=1.0)
        cash_before = _cash(conn, sid)

        process_option_lifecycle_event(conn, "act-8", "OPEXC", _opt_pos(conn, sym)["id"], 1)

        assert conn.execute("SELECT COUNT(*) FROM positions WHERE symbol = 'WFC'").fetchone()[0] == 0
        assert _cash(conn, sid) == pytest.approx(cash_before + 8600.0)


def _activity(act_id, typ, symbol, qty=1, created="2099-01-01T00:00:00Z"):
    return BrokerOptionActivity(
        activity_id=act_id, activity_type=typ, symbol=symbol, qty=qty,
        date=created[:10], created_at=created,
    )


class TestReconcilerStep:
    def _run(self, conn, activities, dry_run=False, audit_path=None, strategy_name=None):
        result = ReconcileResult()
        with patch("nexus.reconciler.AlpacaBroker") as broker_cls:
            broker_cls.return_value.list_option_activities.return_value = activities
            _sync_option_lifecycle_events(
                conn, result, dry_run, audit_path or "/dev/null", strategy_name=strategy_name
            )
        return result

    def test_applies_assignment_and_is_idempotent_across_runs(self, conn, sample_strategy, tmp_path):
        sid = sample_strategy
        sym = "WFC261204P00086000"
        _open_option(conn, sid, sym, "short", price=4.05, reserve=8600.0)
        acts = [_activity("a1", "OPASN", sym)]
        audit = tmp_path / "audit.jsonl"

        r1 = self._run(conn, acts, audit_path=audit)
        r2 = self._run(conn, acts, audit_path=audit)

        assert len(r1.option_events) == 1 and not r1.errors
        assert r2.option_events == []
        assert conn.execute("SELECT qty FROM positions WHERE symbol = 'WFC'").fetchone()["qty"] == 100
        assert "option_lifecycle_applied" in audit.read_text()

    def test_dry_run_changes_nothing(self, conn, sample_strategy):
        sid = sample_strategy
        sym = "WFC261204P00086000"
        _open_option(conn, sid, sym, "short", price=4.05, reserve=8600.0)

        r = self._run(conn, [_activity("a1", "OPASN", sym)], dry_run=True)

        assert r.option_events[0]["status"] == "would_apply"
        assert _opt_pos(conn, sym) is not None
        assert conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0] == 0

    def test_untracked_contract_is_ignored(self, conn, sample_strategy):
        r = self._run(conn, [_activity("a1", "OPEXP", "ZZZ261204P00010000")])
        assert r.option_events == [] and r.errors == []
        assert conn.execute("SELECT COUNT(*) FROM option_lifecycle_events").fetchone()[0] == 0

    def test_event_older_than_position_is_ignored(self, conn, sample_strategy):
        sid = sample_strategy
        sym = "WFC261204P00086000"
        _open_option(conn, sid, sym, "short", price=4.05, reserve=8600.0)
        old = _activity("a1", "OPEXP", sym, created="2001-01-01T00:00:00Z")

        r = self._run(conn, [old])

        assert r.option_events == []
        assert _opt_pos(conn, sym) is not None

    def test_failure_is_reported_and_rolled_back(self, conn, sample_strategy):
        sid = sample_strategy
        sym = "WFC261218C00085000"  # short call, no shares held
        _open_option(conn, sid, sym, "short", price=1.0)

        r = self._run(conn, [_activity("a1", "OPASN", sym)])

        assert r.option_events == []
        assert len(r.errors) == 1
        assert _opt_pos(conn, sym) is not None

    def test_broker_error_is_collected(self, conn, sample_strategy):
        result = ReconcileResult()
        with patch("nexus.reconciler.AlpacaBroker") as broker_cls:
            broker_cls.return_value.list_option_activities.side_effect = RuntimeError("boom")
            _sync_option_lifecycle_events(conn, result, False, "/dev/null")
        assert result.errors and "boom" in result.errors[0]
