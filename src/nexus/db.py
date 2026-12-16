"""SQLite database layer for Nexus."""

from __future__ import annotations

import sqlite3
from pathlib import Path


def get_connection(path: Path | None = None) -> sqlite3.Connection:
    """Return a sqlite3 connection with WAL mode and foreign key enforcement.

    If *path* is None, the database path from the loaded configuration is used.
    """
    if path is None:
        from nexus.config import get_db_path
        path = get_db_path()

    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    """Create all tables if they do not already exist."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS broker_accounts (
            id                  INTEGER PRIMARY KEY,
            profile_name        TEXT    UNIQUE NOT NULL,
            margin_multiplier   REAL    DEFAULT 2.0,
            cash_balance        REAL    DEFAULT 0.0,
            last_synced_at      TEXT
        );

        CREATE TABLE IF NOT EXISTS strategies (
            id                  INTEGER PRIMARY KEY,
            name                TEXT    UNIQUE NOT NULL,
            broker_account_id   INTEGER NOT NULL REFERENCES broker_accounts(id),
            cash_balance        REAL    DEFAULT 0.0,
            is_active           INTEGER DEFAULT 1,
            created_at          TEXT
        );

        CREATE TABLE IF NOT EXISTS orders (
            id                  INTEGER PRIMARY KEY,
            strategy_id         INTEGER NOT NULL REFERENCES strategies(id),
            symbol              TEXT    NOT NULL,
            side                TEXT    NOT NULL,
            qty                 INTEGER NOT NULL,
            order_type          TEXT    NOT NULL,
            limit_price         REAL,
            stop_price          REAL,
            trail_percent       REAL,
            time_in_force       TEXT,
            asset_class         TEXT    DEFAULT 'equity',
            order_class         TEXT    DEFAULT 'simple',
            take_profit_price   REAL,
            stop_loss_price     REAL,
            parent_order_id     INTEGER REFERENCES orders(id),
            status              TEXT    NOT NULL,
            client_order_id     TEXT    UNIQUE,
            broker_order_id     TEXT,
            reserved_amount     REAL,
            filled_qty          INTEGER DEFAULT 0,
            filled_avg_price    REAL,
            filled_at           TEXT,
            actor               TEXT,
            created_at          TEXT,
            updated_at          TEXT
        );

        CREATE TABLE IF NOT EXISTS positions (
            id                  INTEGER PRIMARY KEY,
            strategy_id         INTEGER NOT NULL REFERENCES strategies(id),
            symbol              TEXT    NOT NULL,
            qty                 INTEGER NOT NULL,
            reserved_qty        INTEGER DEFAULT 0,
            avg_entry_price     REAL,
            opened_at           TEXT,
            updated_at          TEXT,
            UNIQUE (strategy_id, symbol)
        );

        CREATE TABLE IF NOT EXISTS transactions (
            id                  INTEGER PRIMARY KEY,
            strategy_id         INTEGER NOT NULL REFERENCES strategies(id),
            order_id            INTEGER REFERENCES orders(id),
            type                TEXT    NOT NULL,
            amount              REAL    NOT NULL,
            actor               TEXT,
            note                TEXT,
            created_at          TEXT
        );

        CREATE TABLE IF NOT EXISTS reservations (
            id                  INTEGER PRIMARY KEY,
            strategy_id         INTEGER NOT NULL REFERENCES strategies(id),
            order_id            INTEGER NOT NULL REFERENCES orders(id),
            amount              REAL    NOT NULL,
            created_at          TEXT
        );

        CREATE TABLE IF NOT EXISTS option_positions (
            id                  INTEGER PRIMARY KEY,
            strategy_id         INTEGER NOT NULL REFERENCES strategies(id),
            symbol              TEXT    NOT NULL,
            underlying          TEXT    NOT NULL,
            option_right        TEXT    NOT NULL,
            side                TEXT    NOT NULL,
            qty                 INTEGER NOT NULL,
            avg_entry_price     REAL,
            strike              REAL    NOT NULL,
            expiry              TEXT    NOT NULL,
            origin_order_id     INTEGER REFERENCES orders(id),
            opened_at           TEXT,
            updated_at          TEXT,
            UNIQUE (strategy_id, symbol)
        );

        CREATE TABLE IF NOT EXISTS option_lifecycle_events (
            activity_id         TEXT    PRIMARY KEY,
            strategy_id         INTEGER NOT NULL REFERENCES strategies(id),
            activity_type       TEXT    NOT NULL,
            symbol              TEXT    NOT NULL,
            qty                 INTEGER NOT NULL,
            processed_at        TEXT
        );

        CREATE TABLE IF NOT EXISTS position_archive (
            id                   INTEGER PRIMARY KEY,
            original_position_id INTEGER,
            strategy_id          INTEGER NOT NULL,
            strategy_name        TEXT,
            asset_class          TEXT    NOT NULL DEFAULT 'equity',
            symbol               TEXT    NOT NULL,
            underlying           TEXT,
            option_right         TEXT,
            side                 TEXT    NOT NULL,
            qty                  INTEGER NOT NULL,
            avg_entry_price      REAL,
            strike               REAL,
            expiry               TEXT,
            origin_order_id      INTEGER,
            opened_at            TEXT,
            closed_at            TEXT,
            archive_reason       TEXT    NOT NULL,
            actor                TEXT,
            archived_at          TEXT    NOT NULL
        );

        CREATE TABLE IF NOT EXISTS position_snapshots (
            id             INTEGER PRIMARY KEY,
            snapshot_date  TEXT    NOT NULL,
            strategy_id    INTEGER NOT NULL REFERENCES strategies(id),
            symbol         TEXT    NOT NULL,
            qty            INTEGER NOT NULL,
            created_at     TEXT    NOT NULL,
            UNIQUE (snapshot_date, strategy_id, symbol)
        );

        CREATE TABLE IF NOT EXISTS dividend_events (
            corporate_action_id TEXT    NOT NULL,
            strategy_id         INTEGER NOT NULL REFERENCES strategies(id),
            symbol              TEXT    NOT NULL,
            ex_date             TEXT    NOT NULL,
            payable_date        TEXT    NOT NULL,
            qty                 INTEGER NOT NULL,
            rate                REAL    NOT NULL,
            amount              REAL    NOT NULL,
            processed_at        TEXT    NOT NULL,
            PRIMARY KEY (corporate_action_id, strategy_id)
        );
        """
    )
    conn.commit()

    # Migration: add time_in_force to existing orders tables
    try:
        conn.execute("ALTER TABLE orders ADD COLUMN time_in_force TEXT")
        conn.commit()
    except Exception:
        pass  # column already exists

    # Migration: add cancel_attempts to existing orders tables
    try:
        conn.execute("ALTER TABLE orders ADD COLUMN cancel_attempts INTEGER DEFAULT 0")
        conn.commit()
    except Exception:
        pass  # column already exists

    # Migration: add asset_class to existing orders tables
    try:
        conn.execute("ALTER TABLE orders ADD COLUMN asset_class TEXT DEFAULT 'equity'")
        conn.commit()
    except Exception:
        pass  # column already exists

    # Migration: add origin_order_id to existing option_positions tables
    try:
        conn.execute("ALTER TABLE option_positions ADD COLUMN origin_order_id INTEGER REFERENCES orders(id)")
        conn.commit()
    except Exception:
        pass  # column already exists

    # Migration: add order_class to existing orders tables
    try:
        conn.execute("ALTER TABLE orders ADD COLUMN order_class TEXT DEFAULT 'simple'")
        conn.commit()
    except Exception:
        pass

    # Migration: add take_profit_price to existing orders tables
    try:
        conn.execute("ALTER TABLE orders ADD COLUMN take_profit_price REAL")
        conn.commit()
    except Exception:
        pass

    # Migration: add stop_loss_price to existing orders tables
    try:
        conn.execute("ALTER TABLE orders ADD COLUMN stop_loss_price REAL")
        conn.commit()
    except Exception:
        pass

    # Migration: add parent_order_id to existing orders tables
    try:
        conn.execute("ALTER TABLE orders ADD COLUMN parent_order_id INTEGER REFERENCES orders(id)")
        conn.commit()
    except Exception:
        pass
