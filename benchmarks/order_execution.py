"""Exercise CrypSim price ticks against a fresh on-disk SQLite database per trial."""

import argparse
import asyncio
from collections import Counter, defaultdict
from contextlib import ExitStack, closing, redirect_stdout
from functools import wraps
from importlib.metadata import version
import io
import json
import os
from pathlib import Path
import platform
import sqlite3
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from unittest.mock import patch

from fastapi import WebSocket

from app import db_init, order_book as book

SYMBOL = "BINANCE:BTCUSDT"
MARKET_PRICE = 100
ORDERS_PER_USER_POOL = 16
HEAPS = (
    book.limit_buy_heaps,
    book.limit_sell_heaps,
    book.stop_buy_heaps,
    book.stop_sell_heaps,
)
WORKLOADS = {
    "limit": ("limit",),
    "stop": ("stop-loss",),
    "mixed": ("limit", "stop-loss"),
}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def seed(size, workload):
    """Build the post-placement state produced by rest.order for these fixtures."""
    groups = [(kind, side) for kind in WORKLOADS[workload] for side in ("Buy", "Sell")]
    orders = []
    accounts = defaultdict(lambda: [0, 0])
    for index in range(size):
        kind, side = groups[index % len(groups)]
        user_index = index // len(groups)
        username = f"{kind}:{side}:{user_index % ORDERS_PER_USER_POOL}"
        offset = (user_index // ORDERS_PER_USER_POOL) % 20
        above_market = (kind == "limit") == (side == "Buy")
        threshold = MARKET_PRICE + (offset if above_market else -offset)
        limit = threshold if kind == "limit" else 0
        stop = threshold if kind == "stop-loss" else 0
        orders.append((username, SYMBOL, kind, side, 1, threshold, limit, stop, threshold))
        account = accounts[username]
        account[0] += 1
        account[1] += threshold if side == "Buy" else 0

    users = []
    portfolios = []
    expected = {}
    for username, (count, locked_usd) in accounts.items():
        buying = locked_usd > 0
        balance = (MARKET_PRICE * 2 * count) if buying else MARKET_PRICE
        users.append((username, balance, locked_usd))
        if not buying:
            portfolios.append((username, SYMBOL, 2, count))
        expected[username] = (
            balance + (-1 if buying else 1) * count * MARKET_PRICE,
            0,
            count if buying else 2,
            0,
        )

    with closing(db_init.get_db_connection()) as conn, conn:
        conn.executemany("INSERT INTO users (username, balance_usd, locked_usd) VALUES (?, ?, ?)", users)
        conn.executemany(
            "INSERT INTO portfolio (user_id, symbol, amount, locked_tokens) VALUES (?, ?, ?, ?)",
            portfolios,
        )
        conn.executemany(
            """INSERT INTO orders
            (user_id, symbol, order_type, side, quantity, price, limit_value, stop_value, entry, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active')""",
            orders,
        )
    return expected


def verify(size, expected):
    with closing(db_init.get_db_connection()) as conn:
        orders = [
            tuple(row) for row in conn.execute(
                "SELECT order_id, status, symbol, price, quantity FROM orders ORDER BY order_id"
            )
        ]
        require(len(orders) == size and all(
            row == (order_id, "completed", SYMBOL, MARKET_PRICE, 1)
            for order_id, row in enumerate(orders, start=1)
        ), "Unexpected order IDs, statuses, or fill values")

        trades = [
            tuple(row) for row in conn.execute(
                "SELECT trade_id, symbol, price, quantity, entry, timestamp FROM trades ORDER BY trade_id"
            )
        ]
        require(len(trades) == size and all(
            trade_id == index and (symbol, price, quantity, entry) == (
                SYMBOL, MARKET_PRICE, 1, MARKET_PRICE
            ) and timestamp
            for index, (trade_id, symbol, price, quantity, entry, timestamp) in enumerate(trades, start=1)
        ), "Unexpected trade count, values, timestamp, or IDs")

        wallets = {
            username: (balance, locked_usd, amount, locked_tokens)
            for username, balance, locked_usd, amount, locked_tokens in conn.execute(
                """SELECT u.username, u.balance_usd, u.locked_usd, p.amount, p.locked_tokens
                FROM users u LEFT JOIN portfolio p ON p.user_id = u.username AND p.symbol = ?""",
                (SYMBOL,),
            )
        }
        require(wallets == expected, "Incorrect cash, holdings, or reservation settlement")
        require(conn.execute("SELECT count(*) FROM portfolio").fetchone()[0] == len(expected),
                "Unexpected portfolio rows")
    return trades


class Timings:
    def __init__(self):
        self.nanoseconds = Counter()
        self.calls = Counter()

    def record(self, name, started):
        elapsed = perf_counter_ns() - started
        self.nanoseconds[name] += elapsed
        self.calls[name] += 1

    def sync(self, name, function):
        @wraps(function)
        def measured(*args, **kwargs):
            started = perf_counter_ns()
            try:
                return function(*args, **kwargs)
            finally:
                self.record(name, started)
        return measured

    def asynchronous(self, name, function):
        @wraps(function)
        async def measured(*args, **kwargs):
            started = perf_counter_ns()
            try:
                return await function(*args, **kwargs)
            finally:
                self.record(name, started)
        return measured

    def result(self):
        return {
            name: {"calls": count, "ns": self.nanoseconds[name]}
            for name, count in self.calls.items()
        }


def instrument(stack, timings):
    real_connect = sqlite3.connect

    class TimedConnection(sqlite3.Connection):
        def commit(self):
            started = perf_counter_ns()
            try:
                return super().commit()
            finally:
                timings.record("sqlite_commit", started)

    def connect(database):
        require(database == db_init.DB_PATH, "Unexpected SQLite path")
        return real_connect(database, factory=TimedConnection)

    stack.enter_context(patch.object(db_init.sqlite3, "connect", connect))
    for name in ("heappop", "get_db_connection"):
        stack.enter_context(patch.object(book, name, timings.sync(name, getattr(book, name))))
    for name in ("is_order_active", "execute_trade_db"):
        stack.enter_context(patch.object(book, name, timings.asynchronous(name, getattr(book, name))))
    stack.enter_context(patch.object(
        book.manager, "send_to_user",
        timings.asynchronous("ws_send_to_user", book.manager.send_to_user),
    ))


async def add_asgi_sinks(expected):
    """Use the real WebSocket object and count messages at the ASGI send boundary."""
    sent = Counter()

    async def receive():
        return {"type": "websocket.connect"}

    async def send(message):
        sent[message["type"]] += 1

    for username in expected:
        socket = WebSocket({"type": "websocket"}, receive=receive, send=send)
        await socket.accept()
        book.manager.user_connections[username] = [socket]
    return sent


async def trigger():
    started = perf_counter_ns()
    await book.price_tick(SYMBOL, MARKET_PRICE)
    settled = perf_counter_ns()
    # Balance-update tasks are queued by settlement. Both supported managers
    # finish their sends without suspending, so one loop turn drains this queue.
    await asyncio.sleep(0)
    drained = perf_counter_ns()
    return settled - started, drained - settled


async def trial(size, workload, db_parent, *, profile=False, asgi_sinks=False):
    timings = Timings()
    for heap in HEAPS:
        heap.clear()
    require(not book.manager.user_connections, "Benchmark requires an isolated process")

    with TemporaryDirectory(prefix="crypsim-bench-", dir=db_parent) as directory:
        db_path = Path(directory).resolve() / "benchmark.sqlite3"
        with patch.object(db_init, "DB_PATH", db_path), redirect_stdout(io.StringIO()):
            require(not db_path.exists(), "Database must be new")
            db_init.init_db()
            expected = seed(size, workload)
            with closing(db_init.get_db_connection()) as conn:
                pragmas = {
                    name: conn.execute(f"PRAGMA {name}").fetchone()[0]
                    for name in ("journal_mode", "synchronous", "page_size", "foreign_keys")
                }

            if profile:
                with patch.object(book, "heappush", timings.sync("heappush", book.heappush)):
                    book.recover_active_orders()
            else:
                book.recover_active_orders()
            stale_entries = [heap[SYMBOL].copy() for heap in HEAPS]
            require(sum(map(len, stale_entries)) == size, "Incorrect recovered heap size")

            sent = await add_asgi_sinks(expected) if asgi_sinks else None
            try:
                with ExitStack() as stack:
                    if profile:
                        instrument(stack, timings)
                    execution_ns, drain_ns = await trigger()
                require(all(not heap[SYMBOL] for heap in HEAPS), "Triggered orders remain in heap")
                trades = verify(size, expected)
                if profile:
                    expected_calls = dict.fromkeys(
                        ("heappush", "heappop", "is_order_active", "execute_trade_db", "sqlite_commit"), size
                    )
                    expected_calls.update(get_db_connection=2 * size, ws_send_to_user=2 * size)
                    require(timings.calls == expected_calls, f"Unexpected profile counts: {timings.calls}")
                if sent is not None:
                    require(sent["websocket.send"] == 2 * size, "Missing WebSocket messages")

                # Replay a tick with the original heap entries. The real active
                # check must prevent a second settlement even for stale entries.
                for heap, entries in zip(HEAPS, stale_entries, strict=True):
                    heap[SYMBOL] = entries
                await trigger()
                require(all(not heap[SYMBOL] for heap in HEAPS), "Replay did not consume stale entries")
                require(verify(size, expected) == trades, "Replay changed trade records")
                if sent is not None:
                    require(sent["websocket.send"] == 2 * size, "Replay emitted duplicate messages")
            finally:
                book.manager.user_connections.clear()

    return {
        "completed": size,
        "execution_ns": execution_ns,
        "notification_drain_ns": drain_ns,
        "orders_per_second": size * 1_000_000_000 / execution_ns,
        "sqlite_pragmas": pragmas,
        "components": timings.result(),
    }


async def run(args):
    environment = {
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "fastapi": version("fastapi"),
        "starlette": version("starlette"),
        "pydantic": version("pydantic"),
        "os": platform.platform(),
        "visible_logical_cpus": os.cpu_count(),
        "db_parent": str(Path(args.db_dir).resolve()),
    }
    scenarios = []
    for size in args.sizes:
        for workload in args.workloads:
            for mode in ("no-clients", "asgi-sink"):
                if mode == "asgi-sink" and (workload != "mixed" or size not in args.asgi_sizes):
                    continue
                print(f"{workload} / {mode} / {size:,} orders", flush=True)
                asgi_sinks = mode == "asgi-sink"
                trials = [
                    await trial(size, workload, args.db_dir, asgi_sinks=asgi_sinks)
                    for _ in range(args.repeats)
                ]
                rate = median(item["orders_per_second"] for item in trials)
                print(f"  {rate:,.1f} completed orders/s (median of {args.repeats})", flush=True)
                profiles = [
                    await trial(size, workload, args.db_dir, profile=True, asgi_sinks=asgi_sinks)
                    for _ in range(args.profile_repeats)
                ]
                scenarios.append({
                    "workload": workload,
                    "notification_mode": mode,
                    "size": size,
                    "median_orders_per_second": rate,
                    "trials": trials,
                    "profiles": profiles,
                })
    return {"environment": environment, "scenarios": scenarios}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", nargs="+", type=int, default=[100, 1_000, 10_000, 50_000])
    parser.add_argument("--workloads", nargs="+", choices=WORKLOADS, default=list(WORKLOADS))
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--profile-repeats", type=int, default=1)
    parser.add_argument("--asgi-sizes", nargs="*", type=int, default=[1_000, 10_000])
    parser.add_argument("--db-dir", type=Path, default=Path.cwd(), help="Parent of new temporary directories")
    parser.add_argument("--output", type=Path, help="Write JSON results to a new file")
    args = parser.parse_args()
    if min(args.sizes) < 1 or args.repeats < 1 or args.profile_repeats < 0:
        parser.error("sizes and repeats must be positive, and profile repeats must be nonnegative")
    if args.output and args.output.exists():
        parser.error("--output must be a new file")

    result = asyncio.run(run(args))
    if args.output:
        with args.output.open("x") as output:
            json.dump(result, output, indent=2)
            output.write("\n")


if __name__ == "__main__":
    main()
