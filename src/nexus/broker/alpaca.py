from __future__ import annotations

import json
import os
import shutil
import subprocess
from decimal import Decimal
from pathlib import Path

from nexus.broker.types import (
    BrokerAccount,
    BrokerCashDividend,
    BrokerOptionActivity,
    BrokerOptionPosition,
    BrokerOrder,
    BrokerPosition,
)
from nexus.occ import parse_occ_symbol

# Env vars that cause the alpaca CLI to ignore `--profile <name>`.
_OVERRIDDEN_ALPACA_ENV_VARS = (
    "APCA_API_KEY_ID",
    "APCA_API_SECRET_KEY",
    "APCA_API_BASE_URL",
    "ALPACA_API_KEY",
    "ALPACA_SECRET_KEY",
)


class AlpacaBroker:
    def __init__(self, profile_name: str) -> None:
        self.profile_name = profile_name

    def _run(self, *args: str) -> dict | list:
        env = os.environ.copy()
        for key in _OVERRIDDEN_ALPACA_ENV_VARS:
            env.pop(key, None)
        # Cron and non-login shells omit user-local bin dirs from PATH.
        path_parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
        for extra_dir in (str(Path.home() / ".local" / "bin"), "/usr/local/bin"):
            if extra_dir not in path_parts:
                path_parts.insert(0, extra_dir)
        env["PATH"] = os.pathsep.join(path_parts)
        alpaca_bin = shutil.which("alpaca", path=env["PATH"]) or "alpaca"
        try:
            result = subprocess.run(
                [alpaca_bin, *args, "--profile", self.profile_name],
                capture_output=True,
                text=True,
                env=env,
            )
        except OSError as e:
            raise RuntimeError(f"Alpaca CLI not found or not executable: {e}") from e
        if result.returncode != 0:
            raise RuntimeError(f"Alpaca CLI error: {result.stderr}")
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as e:
            raise RuntimeError(f"Failed to parse Alpaca response: {e}") from e

    def _order_from_dict(self, data: dict) -> BrokerOrder:
        filled_avg = data.get("filled_avg_price")
        return BrokerOrder(
            broker_order_id=data["id"],
            client_order_id=data["client_order_id"],
            status=data["status"],
            symbol=data["symbol"],
            side=data["side"],
            qty=int(data["qty"]),
            filled_qty=int(data.get("filled_qty", 0)),
            filled_avg_price=Decimal(str(filled_avg)) if filled_avg is not None else None,
            submitted_at=data["submitted_at"],
            filled_at=data.get("filled_at"),
            order_class=data.get("order_class"),
            legs=data.get("legs"),
        )

    def submit_order(
        self,
        symbol: str,
        qty: int,
        side: str,
        order_type: str,
        **params,
    ) -> BrokerOrder:
        order_class = params.get("order_class")
        if order_class == "oco":
            body: dict = {
                "symbol": symbol,
                "qty": str(qty),
                "side": side,
                "type": order_type,
                "time_in_force": params.get("time_in_force") or "gtc",
                "order_class": "oco",
            }
            if "client_order_id" in params and params["client_order_id"]:
                body["client_order_id"] = params["client_order_id"]
            if params.get("take_profit") is not None:
                body["take_profit"] = {"limit_price": str(params["take_profit"])}
            if params.get("stop_loss") is not None:
                body["stop_loss"] = {"stop_price": str(params["stop_loss"])}
            data = self._run("api", "POST", "/v2/orders", "--body", json.dumps(body))
            return self._order_from_dict(data)

        args = [
            "order", "submit",
            "--symbol", symbol,
            "--qty", str(qty),
            "--side", side,
            "--type", order_type,
        ]
        if "client_order_id" in params and params["client_order_id"]:
            args += ["--client-order-id", params["client_order_id"]]
        if params.get("limit_price") is not None:
            args += ["--limit-price", str(params["limit_price"])]
        if params.get("stop_price") is not None:
            args += ["--stop-price", str(params["stop_price"])]
        if params.get("trail_percent") is not None:
            args += ["--trail-percent", str(params["trail_percent"])]
        if params.get("time_in_force") is not None:
            args += ["--time-in-force", params["time_in_force"]]
        if order_class is not None and order_class != "simple":
            args += ["--order-class", order_class]
        if params.get("take_profit") is not None:
            args += ["--take-profit", str(params["take_profit"])]
        if params.get("stop_loss") is not None:
            args += ["--stop-loss", str(params["stop_loss"])]
        data = self._run(*args)
        return self._order_from_dict(data)

    def get_order(self, broker_order_id: str) -> BrokerOrder:
        data = self._run("order", "get", "--order-id", broker_order_id)
        return self._order_from_dict(data)

    def get_order_by_client_id(self, client_order_id: str) -> BrokerOrder:
        data = self._run("order", "get-by-client-id", "--client-order-id", client_order_id)
        return self._order_from_dict(data)

    def list_orders(self, status: str = "open") -> list[BrokerOrder]:
        data = self._run("order", "list", "--status", status)
        return [self._order_from_dict(item) for item in data]

    def cancel_order(self, broker_order_id: str) -> None:
        self._run("order", "cancel", "--order-id", broker_order_id)

    def replace_order(
        self,
        broker_order_id: str,
        qty: int | None = None,
        limit_price: float | None = None,
        stop_price: float | None = None,
        trail: float | None = None,
        time_in_force: str | None = None,
    ) -> BrokerOrder:
        args = ["order", "replace", "--order-id", broker_order_id]
        if qty is not None:
            args += ["--qty", str(qty)]
        if limit_price is not None:
            args += ["--limit-price", str(limit_price)]
        if stop_price is not None:
            args += ["--stop-price", str(stop_price)]
        if trail is not None:
            args += ["--trail", str(trail)]
        if time_in_force is not None:
            args += ["--time-in-force", time_in_force]
        data = self._run(*args)
        return self._order_from_dict(data)

    def get_account(self) -> BrokerAccount:
        data = self._run("account", "get")
        return BrokerAccount(
            cash=Decimal(str(data["cash"])),
            buying_power=Decimal(str(data["buying_power"])),
            equity=Decimal(str(data["equity"])),
            account_number=str(data.get("account_number") or ""),
        )

    def get_positions(self) -> list[BrokerPosition]:
        data = self._run("position", "list")
        return [
            BrokerPosition(
                symbol=item["symbol"],
                qty=int(item["qty"]),
                avg_entry_price=Decimal(str(item["avg_entry_price"])),
                current_price=Decimal(str(item["current_price"])),
                unrealized_pl=Decimal(str(item["unrealized_pl"])),
            )
            for item in data
            if item.get("asset_class") != "us_option"
        ]

    def list_option_positions(self) -> list[BrokerOptionPosition]:
        """Get all option positions from the broker."""
        data = self._run("position", "list")
        options = []
        for item in data:
            if item.get("asset_class") != "us_option":
                continue
            occ = item["symbol"]
            try:
                parsed = parse_occ_symbol(occ)
            except ValueError:
                # Fallback if OCC parsing fails
                parsed = {
                    "root": item.get("underlying_symbol", ""),
                    "strike": 0.0,
                    "expiry": "",
                    "right": "put",
                }

            options.append(
                BrokerOptionPosition(
                    symbol=occ,
                    underlying=item.get("underlying_symbol", parsed["root"]),
                    side=item.get("side", "short"),  # Alpaca returns "short" or "long"
                    qty=int(item["qty"]),
                    avg_entry_price=Decimal(str(item["avg_entry_price"])),
                    current_price=Decimal(str(item["current_price"])),
                    unrealized_pl=Decimal(str(item["unrealized_pl"])),
                    strike=Decimal(str(item.get("strike_price", parsed["strike"]))),
                    expiry=item.get("expiration_date", parsed["expiry"]),
                    option_right=parsed["right"],
                )
            )
        return options

    def list_option_activities(self, after: str) -> list[BrokerOptionActivity]:
        """Option expiry / assignment / exercise events since `after` (YYYY-MM-DD).

        These are account activities, not orders, so they never appear in
        order lists. Oldest first.
        """
        data = self._run(
            "account", "activity", "list",
            "--activity-types", "OPEXP,OPASN,OPEXC",
            "--after", after,
            "--direction", "asc",
            "--page-size", "100",
        )
        activities = []
        for item in data:
            symbol = item.get("symbol") or ""
            if not symbol or not item.get("id"):
                continue
            activities.append(
                BrokerOptionActivity(
                    activity_id=item["id"],
                    activity_type=item["activity_type"],
                    symbol=symbol,
                    qty=abs(int(float(item.get("qty") or 0))),
                    date=item.get("date") or "",
                    created_at=item.get("created_at") or item.get("date") or "",
                )
            )
        return activities

    def list_cash_dividends(
        self,
        symbols: list[str],
        start: str,
        end: str,
    ) -> list[BrokerCashDividend]:
        """Fetch cash dividend corporate actions for *symbols* in [start, end] (YYYY-MM-DD)."""
        clean_syms = sorted({s.strip().upper() for s in symbols if s and s.strip()})
        if not clean_syms:
            return []

        dividends: list[BrokerCashDividend] = []
        page_token: str | None = None
        while True:
            args = [
                "data",
                "corporate-actions",
                "--symbols",
                ",".join(clean_syms),
                "--types",
                "cash_dividend",
                "--start",
                start,
                "--end",
                end,
                "--limit",
                "1000",
            ]
            if page_token:
                args += ["--page-token", page_token]
            data = self._run(*args)
            if not isinstance(data, dict):
                break
            ca = data.get("corporate_actions") or {}
            items = ca.get("cash_dividends") or []
            for item in items:
                ca_id = str(item.get("id") or "").strip()
                sym = str(item.get("symbol") or "").strip().upper()
                ex_date = str(item.get("ex_date") or "").strip()
                payable_date = str(item.get("payable_date") or ex_date).strip()
                record_date = str(item.get("record_date") or ex_date).strip()
                raw_rate = item.get("rate")
                if not ca_id or not sym or not ex_date or raw_rate is None:
                    continue
                rate = Decimal(str(raw_rate))
                if rate <= 0:
                    continue
                dividends.append(
                    BrokerCashDividend(
                        corporate_action_id=ca_id,
                        symbol=sym,
                        ex_date=ex_date,
                        payable_date=payable_date,
                        record_date=record_date,
                        rate=rate,
                        special=bool(item.get("special", False)),
                    )
                )
            page_token = data.get("next_page_token")
            if not page_token:
                break
        return dividends

    def get_last_price(self, symbol: str) -> Decimal:
        data = self._run("data", "latest-trade", "--symbol", symbol)
        # Response is a dict with trade data including a "price" or "p" field
        if isinstance(data, dict):
            trade = data.get("trade", data)
            price = trade.get("p") or trade.get("price")
        else:
            raise RuntimeError(f"Failed to parse Alpaca response: unexpected format {type(data)}")
        if price is None:
            raise RuntimeError(f"Failed to parse Alpaca response: no price field in {data}")
        return Decimal(str(price))

    def get_position_marks(
        self,
        symbols: list[str],
        option_symbols: list[str] | None = None,
    ) -> dict[str, float]:
        """Fetch current/EOD mark prices for equity and option symbols.

        Uses a single `position list` call first (which includes `current_price`
        for both equities and `us_option` contracts), then falls back to
        `get_last_price` for any remaining equity symbols. Gracefully returns a
        partial dict or `{}` if live quotes are unavailable.
        """
        eq_symbols = list(dict.fromkeys(symbols))
        opt_symbols = list(dict.fromkeys(option_symbols or []))
        wanted = set(eq_symbols) | set(opt_symbols)
        if not wanted:
            return {}

        marks: dict[str, float] = {}
        try:
            data = self._run("position", "list")
            if isinstance(data, list):
                for item in data:
                    sym = item.get("symbol")
                    if sym not in wanted:
                        continue
                    raw_price = item.get("current_price")
                    if raw_price is not None and str(raw_price).strip() != "":
                        try:
                            marks[sym] = float(raw_price)
                        except (TypeError, ValueError):
                            pass
        except Exception:
            pass

        for sym in eq_symbols:
            if sym in marks:
                continue
            try:
                marks[sym] = float(self.get_last_price(sym))
            except Exception:
                continue

        return marks
