"""Create CrypSim's current SQLite schema on a fresh database.

Historical schema migrations were consolidated because this simulator has no
persistent production data. Existing tables are intentionally left untouched.
"""

import sqlite3
from pathlib import Path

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
        conn.commit()
    finally:
        conn.close()
    print("CrypSim database ready.")


if __name__ == "__main__":
    init_db()
