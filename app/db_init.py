"""Create CrypSim's current SQLite schema on a fresh database.

Keep the existing dollar columns and normalize legacy cash reservations once.
"""

import sqlite3
from pathlib import Path

if __package__:
    from .money import order_total_cents
else:
    from money import order_total_cents

DB_NAME = "cryptosim.db"
DB_PATH = Path(__file__).resolve().parent.parent / DB_NAME


def get_db_connection():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db_connection()
    try:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                username TEXT PRIMARY KEY,
                email TEXT,
                sub TEXT,
                hashed_password TEXT,
                disabled INTEGER DEFAULT 0,
                balance_usd REAL DEFAULT 100000.0,
                locked_usd REAL DEFAULT 0.0
            );

            CREATE TABLE IF NOT EXISTS portfolio (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT,
                symbol TEXT,
                amount REAL DEFAULT 0.0,
                locked_tokens REAL DEFAULT 0.0,
                FOREIGN KEY(user_id) REFERENCES users(username),
                UNIQUE(user_id, symbol)
            );

            CREATE TABLE IF NOT EXISTS orders (
                order_id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT,
                symbol TEXT,
                order_type TEXT,
                side TEXT,
                quantity REAL,
                price REAL,
                limit_value REAL,
                stop_value REAL,
                status TEXT,
                timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                entry REAL,
                FOREIGN KEY(user_id) REFERENCES users(username)
            );

            CREATE TABLE IF NOT EXISTS trades (
                trade_id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT,
                price REAL,
                quantity REAL,
                timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                entry REAL
            );

            CREATE TABLE IF NOT EXISTS refresh_tokens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT,
                token TEXT UNIQUE,
                expires_at DATETIME,
                FOREIGN KEY(user_id) REFERENCES users(username)
            );
        """)
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("PRAGMA user_version").fetchone()[0] == 0:
            conn.create_function("order_total_cents", 2, order_total_cents, deterministic=True)
            # Pre-cent wallets stored the sum of unrounded reservations.
            conn.execute(
                """WITH reservations AS (
                    SELECT user_id, SUM(order_total_cents(
                        quantity, CASE WHEN order_type = 'stop-loss' THEN stop_value ELSE limit_value END
                    )) AS cents
                    FROM orders WHERE status = 'active' AND side = 'Buy' GROUP BY user_id
                )
                UPDATE users SET
                    balance_usd = ROUND(balance_usd * 100) / 100.0,
                    locked_usd = COALESCE((SELECT cents FROM reservations WHERE user_id = username), 0) / 100.0"""
            )
            conn.execute("PRAGMA user_version = 1")
        conn.commit()
    finally:
        conn.close()
    print("CrypSim database ready.")


if __name__ == "__main__":
    init_db()
