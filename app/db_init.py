"""Initialize the SQLite schema and migrate legacy dollar balances to cents."""

import sqlite3
from pathlib import Path

if __package__:
    from .money import order_total_cents
else:
    from money import order_total_cents

DB_NAME = "cryptosim.db"
DB_PATH = Path(__file__).resolve().parent.parent / DB_NAME


def get_db_connection():
    """Open a SQLite connection with named row access."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    """Create missing tables and migrate legacy dollar storage once."""
    conn = get_db_connection()
    try:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                username TEXT PRIMARY KEY,
                email TEXT,
                sub TEXT,
                hashed_password TEXT,
                disabled INTEGER DEFAULT 0,
                balance_cents INTEGER DEFAULT 10000000,
                locked_cents INTEGER DEFAULT 0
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
                total_cents INTEGER,
                limit_value REAL,
                stop_value REAL,
                status TEXT,
                timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                entry REAL,
                FOREIGN KEY(user_id) REFERENCES users(username)
            );

            CREATE INDEX IF NOT EXISTS idx_orders_user_id ON orders(user_id);
            -- Consider (user_id, status) if the orders table grows substantially.

            CREATE TABLE IF NOT EXISTS trades (
                trade_id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT,
                total_cents INTEGER,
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
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(users)")}
        if "balance_usd" in columns:
            # Convert existing wallets and totals once; keep unit prices unchanged.
            conn.create_function("order_total_cents", 2, order_total_cents, deterministic=True)
            conn.execute("ALTER TABLE users ADD COLUMN balance_cents INTEGER DEFAULT 10000000")
            conn.execute("ALTER TABLE users ADD COLUMN locked_cents INTEGER DEFAULT 0")
            conn.execute(
                """UPDATE users SET balance_cents = CASE WHEN balance_usd IS NOT NULL
                    THEN order_total_cents(1, balance_usd) END,
                    locked_cents = CASE WHEN locked_usd IS NOT NULL
                    THEN order_total_cents(1, locked_usd) END"""
            )
            if version == 0:
                # Original reservations were not rounded separately for each order.
                conn.execute(
                    """WITH reservations AS (
                        SELECT user_id, SUM(order_total_cents(
                            quantity, CASE WHEN order_type = 'stop-loss' THEN stop_value ELSE limit_value END
                        )) AS cents
                        FROM orders WHERE status = 'active' AND side = 'Buy' GROUP BY user_id
                    )
                    UPDATE users SET locked_cents = COALESCE(
                        (SELECT cents FROM reservations WHERE user_id = username), 0)"""
                )
            for table in ("orders", "trades"):
                conn.execute(f"ALTER TABLE {table} ADD COLUMN total_cents INTEGER")
                conn.execute(f"""UPDATE {table} SET total_cents =
                    CASE WHEN price IS NOT NULL THEN order_total_cents(1, price) END""")
                conn.execute(f"ALTER TABLE {table} DROP COLUMN price")
            conn.execute("ALTER TABLE users DROP COLUMN balance_usd")
            conn.execute("ALTER TABLE users DROP COLUMN locked_usd")
        if version < 2:
            conn.execute("PRAGMA user_version = 2")
        conn.commit()
    finally:
        conn.close()
    print("CrypSim database ready.")


if __name__ == "__main__":
    init_db()
