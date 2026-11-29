"""Validate fixture reservations against REST and probe settlement edge cases."""

import asyncio
from contextlib import closing, redirect_stdout
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app.login_back.LoginPydanticModels import User
from app.routes.PydanticModels import OrderData
from app.routes.rest import order

from benchmarks.order_execution import (
    HEAPS, MARKET_PRICE, SYMBOL, WORKLOADS, book, db_init, require, seed, trigger, verify,
)

SECOND_SYMBOL = "BINANCE:ETHUSDT"
WALLET = "benchmark-user"


async def place(kind, side, quantity, threshold, symbol=SYMBOL, username=WALLET):
    result = await order(
        OrderData(
            order=side,
            order_id=None,
            entry_price=threshold,
            order_type=kind,
            order_quantity=quantity,
            order_price=quantity * threshold,
            limit_value=threshold if kind == "limit" else 0,
            stop_value=threshold if kind == "stop-loss" else 0,
            status="active",
            symbol=symbol,
            date="",
            time="",
        ),
        User(username=username),
    )
    require(result["status"] == "ok", f"REST placement failed: {result}")


def snapshot():
    queries = (
        "SELECT username, balance_usd, locked_usd FROM users ORDER BY username",
        "SELECT user_id, symbol, amount, locked_tokens FROM portfolio ORDER BY user_id, symbol",
        """SELECT user_id, symbol, order_type, side, quantity, price, limit_value, stop_value,
        entry, status FROM orders ORDER BY order_id""",
    )
    with closing(db_init.get_db_connection()) as conn:
        return tuple([tuple(row) for row in conn.execute(query)] for query in queries)


async def check_fixture(workload, parent):
    size = 160
    with patch.object(db_init, "DB_PATH", parent / "bulk.sqlite3"):
        db_init.init_db()
        expected = seed(size, workload)
        users, portfolio, orders = snapshot()
        book.recover_active_orders()
        await trigger()
        verify(size, expected)

    for heap in HEAPS:
        heap.clear()
    with patch.object(db_init, "DB_PATH", parent / "rest.sqlite3"):
        db_init.init_db()
        open_sells = {}
        for username, _, _, side, quantity, *_ in orders:
            if side == "Sell":
                open_sells[username] = open_sells.get(username, 0) + quantity
        with closing(db_init.get_db_connection()) as conn, conn:
            conn.executemany(
                "INSERT INTO users (username, balance_usd) VALUES (?, ?)",
                [(username, balance) for username, balance, _ in users],
            )
            conn.executemany(
                "INSERT INTO portfolio (user_id, symbol, amount) VALUES (?, ?, ?)",
                [
                    (username, symbol, amount + open_sells[username])
                    for username, symbol, amount, _ in portfolio
                ],
            )
        for username, symbol, kind, side, quantity, _, _, _, threshold, _ in orders:
            await place(kind, side, quantity, threshold, symbol, username)
        require(snapshot() == (users, portfolio, orders), f"{workload} fixture differs from REST")
        await trigger()
        verify(size, expected)


async def probe(kind, side):
    db_init.init_db()
    with closing(db_init.get_db_connection()) as conn, conn:
        conn.execute("INSERT INTO users (username, balance_usd) VALUES (?, 1000)", (WALLET,))
        if side == "Sell":
            conn.executemany(
                "INSERT INTO portfolio (user_id, symbol, amount) VALUES (?, ?, 5)",
                [(WALLET, SYMBOL), (WALLET, SECOND_SYMBOL)],
            )
    quantity = 2 if side == "Buy" else 1
    await place(kind, side, quantity, MARKET_PRICE)
    if side == "Sell":
        await place(kind, side, quantity, MARKET_PRICE, SECOND_SYMBOL)
    await trigger()
    users, holdings, orders = snapshot()
    require([row[-1] for row in orders] == (
        ["completed"] if side == "Buy" else ["completed", "active"]
    ), "Probe completed the wrong orders")
    with closing(db_init.get_db_connection()) as conn:
        require(conn.execute("SELECT count(*) FROM trades").fetchone()[0] == 1,
                "Probe should create one trade")
    require(users[0][1] == (800 if side == "Buy" else 1100), "Unexpected probe balance")
    if side == "Buy":
        require(holdings == [(WALLET, SYMBOL, 2, 0)], "Unexpected buyer holdings")
        return {"expected_locked_usd": 0, "observed_locked_usd": users[0][2]}

    amounts = {symbol: (amount, locked) for _, symbol, amount, locked in holdings}
    require(amounts[SYMBOL] == (4, 0) and amounts[SECOND_SYMBOL][0] == 4,
            "Unexpected seller holdings")
    return {"expected_other_symbol_locked_tokens": 1,
            "observed_other_symbol_locked_tokens": amounts[SECOND_SYMBOL][1]}


async def main():
    results = {}
    with redirect_stdout(io.StringIO()):
        for workload in WORKLOADS:
            with TemporaryDirectory(prefix="crypsim-check-") as directory:
                await check_fixture(workload, Path(directory))
            results[workload] = {"fixture_matches_rest": True}

        for case, kind, side in (
            ("two-unit limit buy", "limit", "Buy"),
            ("two-unit stop buy", "stop-loss", "Buy"),
            ("sell with another symbol reserved", "limit", "Sell"),
        ):
            for heap in HEAPS:
                heap.clear()
            with TemporaryDirectory(prefix="crypsim-check-") as directory, patch.object(
                db_init, "DB_PATH", Path(directory) / "probe.sqlite3"
            ):
                results[case] = await probe(kind, side)
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
