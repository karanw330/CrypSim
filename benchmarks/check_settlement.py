"""Validate benchmark fixtures and settlement accounting against disposable SQLite."""

import asyncio
from contextlib import closing, redirect_stdout
from dataclasses import dataclass
import io
import json
import sys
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


@dataclass(frozen=True)
class Phase:
    label: str
    expected: dict
    tick: tuple[str, int] | None = None


@dataclass(frozen=True)
class Case:
    name: str
    balance: int
    holdings: tuple
    orders: tuple
    phases: tuple[Phase, ...]


def state(balance, locked_usd, holdings, orders, trades=()):
    return {
        "balance_usd": balance,
        "locked_usd": locked_usd,
        "holdings": holdings,
        "orders": orders,
        "trades": trades,
    }


def active(order_id, symbol, kind, side, quantity, threshold):
    return (order_id, symbol, kind, side, "active", quantity, quantity * threshold)


def complete(row, price):
    order_id, symbol, kind, side, _, quantity, _ = row
    return (order_id, symbol, kind, side, "completed", quantity, quantity * price)


def trade(trade_id, symbol, quantity, price):
    return (trade_id, symbol, quantity * price, quantity, price, True)


def buy_case(name, kind, quantity, threshold, fill):
    row = active(1, SYMBOL, kind, "Buy", quantity, threshold)
    return Case(name, 1000, (), ((kind, "Buy", quantity, threshold, SYMBOL),), (
        Phase("placed", state(1000, quantity * threshold, (), (row,))),
        Phase("filled", state(
            1000 - quantity * fill, 0, ((SYMBOL, quantity, 0),),
            (complete(row, fill),), (trade(1, SYMBOL, quantity, fill),),
        ), (SYMBOL, fill)),
    ))


def cases():
    yield buy_case("multi-unit limit buy", "limit", 2, 100, 100)
    yield buy_case("multi-unit stop buy above trigger with sufficient cash", "stop-loss", 3, 100, 120)
    yield buy_case("limit buy below reserved price", "limit", 2, 120, 90)
    yield buy_case("single-unit limit buy", "limit", 1, 100, 100)

    btc = active(1, SYMBOL, "limit", "Sell", 2, 100)
    eth = active(2, SECOND_SYMBOL, "stop-loss", "Sell", 3, 40)
    holdings = ((SYMBOL, 5, 0), (SECOND_SYMBOL, 7, 0))
    yield Case("sell with reservations on two symbols", 1000, holdings, (
        ("limit", "Sell", 2, 100, SYMBOL), ("stop-loss", "Sell", 3, 40, SECOND_SYMBOL),
    ), (
        Phase("placed", state(1000, 0, ((SYMBOL, 3, 2), (SECOND_SYMBOL, 4, 3)), (btc, eth))),
        Phase("BTC filled, ETH pending", state(
            1220, 0, ((SYMBOL, 3, 0), (SECOND_SYMBOL, 4, 3)),
            (complete(btc, 110), eth), (trade(1, SYMBOL, 2, 110),),
        ), (SYMBOL, 110)),
        Phase("both filled", state(
            1340, 0, ((SYMBOL, 3, 0), (SECOND_SYMBOL, 4, 0)),
            (complete(btc, 110), complete(eth, 40)),
            (trade(1, SYMBOL, 2, 110), trade(2, SECOND_SYMBOL, 3, 40)),
        ), (SECOND_SYMBOL, 40)),
    ))

    limit = active(1, SYMBOL, "limit", "Buy", 2, 100)
    stop = active(2, SYMBOL, "stop-loss", "Buy", 3, 120)
    yield Case("same user, multiple pending buys", 1000, ((SYMBOL, 1, 0),), (
        ("limit", "Buy", 2, 100, SYMBOL), ("stop-loss", "Buy", 3, 120, SYMBOL),
    ), (
        Phase("placed", state(1000, 560, ((SYMBOL, 1, 0),), (limit, stop))),
        Phase("limit filled, stop pending", state(
            820, 360, ((SYMBOL, 3, 0),), (complete(limit, 90), stop),
            (trade(1, SYMBOL, 2, 90),),
        ), (SYMBOL, 90)),
        Phase("both filled", state(
            460, 0, ((SYMBOL, 6, 0),), (complete(limit, 90), complete(stop, 120)),
            (trade(1, SYMBOL, 2, 90), trade(2, SYMBOL, 3, 120)),
        ), (SYMBOL, 120)),
    ))

    sell = active(1, SYMBOL, "limit", "Sell", 1, 100)
    yield Case("single-unit limit sell", 1000, ((SYMBOL, 5, 0),), (
        ("limit", "Sell", 1, 100, SYMBOL),
    ), (
        Phase("placed", state(1000, 0, ((SYMBOL, 4, 1),), (sell,))),
        Phase("filled", state(
            1100, 0, ((SYMBOL, 4, 0),), (complete(sell, 100),),
            (trade(1, SYMBOL, 1, 100),),
        ), (SYMBOL, 100)),
    ))


def financial_snapshot():
    with closing(db_init.get_db_connection()) as conn:
        balance, locked_usd = conn.execute(
            "SELECT balance_usd, locked_usd FROM users WHERE username = ?", (WALLET,),
        ).fetchone()
        holdings = tuple(map(tuple, conn.execute(
            "SELECT symbol, amount, locked_tokens FROM portfolio ORDER BY symbol",
        )))
        orders = tuple(map(tuple, conn.execute(
            """SELECT order_id, symbol, order_type, side, status, quantity, price
            FROM orders ORDER BY order_id""",
        )))
        trades = tuple(
            (*fields, bool(timestamp))
            for *fields, timestamp in conn.execute(
                "SELECT trade_id, symbol, price, quantity, entry, timestamp FROM trades ORDER BY trade_id",
            )
        )
    return state(balance, locked_usd, holdings, orders, trades)


def initialize_wallet(balance, holdings=()):
    db_init.init_db()
    with closing(db_init.get_db_connection()) as conn, conn:
        conn.execute("INSERT INTO users (username, balance_usd) VALUES (?, ?)", (WALLET, balance))
        conn.executemany(
            "INSERT INTO portfolio (user_id, symbol, amount, locked_tokens) VALUES (?, ?, ?, ?)",
            [(WALLET, *holding) for holding in holdings],
        )


def compare(label, expected, actual):
    return {"phase": label, "passed": expected == actual, "expected": expected, "actual": actual}


async def run_case(case):
    initialize_wallet(case.balance, case.holdings)
    for order_args in case.orders:
        await place(*order_args)
    results = []
    for phase in case.phases:
        if phase.tick:
            await book.price_tick(*phase.tick)
            await asyncio.sleep(0)
        results.append(compare(phase.label, phase.expected, financial_snapshot()))
    await book.price_tick(*case.phases[-1].tick)
    await asyncio.sleep(0)
    results.append(compare("final tick replay", case.phases[-1].expected, financial_snapshot()))
    return results


async def probe_unfunded_stop_gap():
    """Observe a stop fill above available cash without prescribing the rejection policy."""
    initialize_wallet(200)
    await place("stop-loss", "Buy", 2, 100)
    placed = financial_snapshot()
    await book.price_tick(SYMBOL, 125)
    await asyncio.sleep(0)
    actual = financial_snapshot()
    return {
        "phase": "stop gap beyond available cash",
        "passed": actual["balance_usd"] >= 0,
        "expected": {"minimum_balance_usd": 0},
        "placed": placed,
        "actual": actual,
    }


async def isolated(check, *args):
    for heap in HEAPS:
        heap.clear()
    with TemporaryDirectory(prefix="crypsim-check-") as directory, patch.object(
        db_init, "DB_PATH", Path(directory) / "regression.sqlite3",
    ):
        return await check(*args)


async def main():
    fixture_results = {}
    regressions = {}
    with redirect_stdout(io.StringIO()):
        for workload in WORKLOADS:
            for heap in HEAPS:
                heap.clear()
            with TemporaryDirectory(prefix="crypsim-check-") as directory:
                await check_fixture(workload, Path(directory))
            fixture_results[workload] = True
        for case in cases():
            regressions[case.name] = await isolated(run_case, case)
        stop_gap = await isolated(probe_unfunded_stop_gap)
    print(json.dumps({
        "fixture_matches_rest": fixture_results,
        "regressions": regressions,
        "additional_correctness_checks": [stop_gap],
    }, indent=2))
    passed = all(check["passed"] for checks in regressions.values() for check in checks)
    return 0 if passed and stop_gap["passed"] else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
