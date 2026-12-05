import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
import io
import json
import sqlite3
from threading import Barrier
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from pydantic import ValidationError

from app import db_init, order_book
from app.money import order_total_cents
from app.login_back.LoginFunctions import get_user
from app.login_back.login import read_own_orders, read_own_trades
from app.login_back.LoginPydanticModels import User
from app.routes.PydanticModels import Del, OrderData, OrderUpdate
from app.routes.rest import delorder, updateorder
from app.routes.rest import order as place_order


BTC = "BINANCE:BTCUSDT"
ETH = "BINANCE:ETHUSDT"
USERNAME = "settlement-test"


class OrderSettlementTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(TemporaryDirectory(prefix="crypsim-test-"))
        self.enterContext(patch.object(db_init, "DB_PATH", Path(directory) / "test.sqlite3"))
        self.enterContext(redirect_stdout(io.StringIO()))
        for heap_name in ("limit_buy_heaps", "limit_sell_heaps", "stop_buy_heaps", "stop_sell_heaps"):
            heap = getattr(order_book, heap_name)
            heap.clear()
            self.addCleanup(heap.clear)
        self.enterContext(patch.object(order_book, "market_quotes", {}))
        db_init.init_db()

        self.notifications = []

        async def capture(username, message):
            self.assertEqual(username, USERNAME)
            payload = json.loads(message)
            if payload["data_type"] in ("limit_triggered", "stop_loss_triggered"):
                # This uses another connection, so the notification only sees committed state.
                self.notifications.append((payload["order_id"], payload["status"], self.snapshot()))

        self.enterContext(patch.object(order_book.manager, "send_to_user", capture))

    def seed(self, balance, holdings=()):
        with closing(db_init.get_db_connection()) as conn, conn:
            conn.execute(
                "INSERT INTO users (username, balance_cents) VALUES (?, ?)", (USERNAME, order_total_cents(1, balance)),
            )
            conn.executemany(
                "INSERT INTO portfolio (user_id, symbol, amount) VALUES (?, ?, ?)",
                [(USERNAME, symbol, amount) for symbol, amount in holdings],
            )

    async def place(self, kind, side, quantity, threshold, symbol=BTC):
        result = await place_order(
            OrderData(
                order=side,
                order_type=kind,
                order_id=None,
                order_quantity=quantity,
                order_price=quantity * threshold,
                entry_price=threshold,
                limit_value=threshold if kind == "limit" else 0,
                stop_value=threshold if kind == "stop-loss" else 0,
                status="active",
                symbol=symbol,
                date="",
                time="",
            ),
            User(username=USERNAME),
        )
        self.assertEqual(result["status"], "ok", result)
        return result["order_id"]

    def snapshot(self):
        queries = (
            "SELECT balance_cents / 100.0, locked_cents / 100.0 FROM users WHERE username = ?",
            "SELECT symbol, amount, locked_tokens FROM portfolio WHERE user_id = ? ORDER BY symbol",
            "SELECT order_id, status, quantity, total_cents / 100.0 FROM orders WHERE user_id = ? ORDER BY order_id",
        )
        with closing(db_init.get_db_connection()) as conn:
            wallet, holdings, orders = (
                [tuple(row) for row in conn.execute(query, (USERNAME,))] for query in queries
            )
            trades = [tuple(row) for row in conn.execute(
                "SELECT symbol, total_cents / 100.0, quantity, entry FROM trades ORDER BY trade_id"
            )]
        return wallet[0], holdings, orders, trades

    async def tick(self, symbol, price):
        await order_book.price_tick(symbol, price)
        await asyncio.sleep(0)

    # Essential tests

    async def test_limit_buy_releases_full_reservation_after_price_improvement(self):
        self.seed(500)
        order_id = await self.place("limit", "Buy", 2, 120)
        self.assertEqual(self.snapshot(), ((500, 240), [], [(order_id, "active", 2, 240)], []))

        await self.tick(BTC, 90)
        expected = (
            (320, 0), [(BTC, 2, 0)], [(order_id, "completed", 2, 180)], [(BTC, 180, 2, 90)],
        )
        self.assertEqual(self.snapshot(), expected)
        self.assertEqual(self.notifications, [(order_id, "completed", expected)])

    async def test_limit_and_stop_sells_release_only_the_filled_symbols(self):
        self.seed(100, ((BTC, 3), (ETH, 5)))
        btc = await self.place("limit", "Sell", 1, 100)
        eth = await self.place("stop-loss", "Sell", 2, 40, ETH)
        self.assertEqual(self.snapshot(), (
            (100, 0), [(BTC, 2, 1), (ETH, 3, 2)],
            [(btc, "active", 1, 100), (eth, "active", 2, 80)], [],
        ))

        await self.tick(BTC, 110)
        first = (
            (210, 0), [(BTC, 2, 0), (ETH, 3, 2)],
            [(btc, "completed", 1, 110), (eth, "active", 2, 80)], [(BTC, 110, 1, 110)],
        )
        self.assertEqual(self.snapshot(), first)

        await self.tick(ETH, 35)
        final = (
            (280, 0), [(BTC, 2, 0), (ETH, 3, 0)],
            [(btc, "completed", 1, 110), (eth, "completed", 2, 70)],
            [(BTC, 110, 1, 110), (ETH, 70, 2, 35)],
        )
        self.assertEqual(self.snapshot(), final)
        self.assertEqual(self.notifications, [(btc, "completed", first), (eth, "completed", final)])

    async def test_stop_buy_fills_at_exact_available_cash_with_another_reservation(self):
        self.seed(300, ((BTC, 1),))
        stop = await self.place("stop-loss", "Buy", 2, 100)
        other = await self.place("limit", "Buy", 1, 60, ETH)

        await self.tick(BTC, 120)
        expected = (
            (60, 60), [(BTC, 3, 0)], [(stop, "completed", 2, 240), (other, "active", 1, 60)],
            [(BTC, 240, 2, 120)],
        )
        self.assertEqual(self.snapshot(), expected)
        self.assertEqual(self.notifications, [(stop, "completed", expected)])

    async def test_stop_buy_cancels_when_gap_exceeds_wallet_balance(self):
        self.seed(200)
        stop = await self.place("stop-loss", "Buy", 2, 100)

        await self.tick(BTC, 125)
        await self.tick(BTC, 125)
        expected = ((200, 0), [], [(stop, "cancelled", 2, 200)], [])
        self.assertEqual(self.snapshot(), expected)
        self.assertEqual(self.notifications, [(stop, "cancelled", expected)])

    async def test_stop_buy_cancels_without_spending_another_orders_reservation(self):
        self.seed(300)
        stop = await self.place("stop-loss", "Buy", 2, 100)
        limit = await self.place("limit", "Buy", 1, 60, ETH)

        await self.tick(BTC, 125)
        cancelled = (
            (300, 60), [], [(stop, "cancelled", 2, 200), (limit, "active", 1, 60)], [],
        )
        self.assertEqual(self.snapshot(), cancelled)

        await self.tick(ETH, 60)
        final = (
            (240, 0), [(ETH, 1, 0)], [(stop, "cancelled", 2, 200), (limit, "completed", 1, 60)],
            [(ETH, 60, 1, 60)],
        )
        self.assertEqual(self.snapshot(), final)
        self.assertEqual(self.notifications, [(stop, "cancelled", cancelled), (limit, "completed", final)])

    async def test_trigger_boundaries_and_fractional_fills_for_all_order_paths(self):
        fixtures = (
            ("limit", "Buy", "BINANCE:LIMITBUY", 101, 112.5),
            ("limit", "Sell", "BINANCE:LIMITSELL", 99, 125),
            ("stop-loss", "Buy", "BINANCE:STOPBUY", 99, 112.5),
            ("stop-loss", "Sell", "BINANCE:STOPSELL", 101, 125),
        )
        self.seed(125, [(symbol, 0.125) for _, side, symbol, _, _ in fixtures if side == "Sell"])
        for kind, side, symbol, outside, end_cash in fixtures:
            with self.subTest(kind=kind, side=side):
                order_id = await self.place(kind, side, 0.125, 100, symbol)
                before = self.snapshot()
                await self.tick(symbol, outside)
                self.assertEqual(self.snapshot(), before)
                await self.tick(symbol, 100)
                wallet, holdings, orders, trades = self.snapshot()
                self.assertEqual(wallet, (end_cash, 0))
                self.assertIn((symbol, 0 if side == "Sell" else 0.125, 0), holdings)
                self.assertIn((order_id, "completed", 0.125, 12.5), orders)
                self.assertEqual(trades[-1], (symbol, 12.5, 0.125, 100))
                completed = self.snapshot()
                await self.tick(symbol, 100)
                self.assertEqual(self.snapshot(), completed)

    async def test_equal_price_orders_fill_in_order_id_order(self):
        self.seed(200)
        first = await self.place("limit", "Buy", 1, 100)
        second = await self.place("limit", "Buy", 1, 100)
        await self.tick(BTC, 100)
        self.assertEqual(
            [(order_id, status) for order_id, status, _ in self.notifications],
            [(first, "completed"), (second, "completed")],
        )
        self.assertEqual(self.snapshot(), (
            (0, 0), [(BTC, 2, 0)], [(first, "completed", 1, 100), (second, "completed", 1, 100)],
            [(BTC, 100, 1, 100), (BTC, 100, 1, 100)],
        ))

    async def test_cancelling_a_filled_order_preserves_settlement(self):
        self.seed(200, ((BTC, 1),))
        order_id = await self.place("stop-loss", "Sell", 1, 100)
        await self.tick(BTC, 100)
        filled = self.snapshot()
        result = await delorder(Del(order_id=order_id), User(username=USERNAME))
        self.assertEqual(result["status"], "error")
        self.assertEqual(self.snapshot(), filled)

    async def test_same_symbol_sells_keep_tokens_reserved_for_later_orders(self):
        self.seed(0, ((BTC, 3),))
        limit = await self.place("limit", "Sell", 1, 120)
        stop = await self.place("stop-loss", "Sell", 2, 80)
        await self.tick(BTC, 120)
        self.assertEqual(self.snapshot(), (
            (120, 0), [(BTC, 0, 2)],
            [(limit, "completed", 1, 120), (stop, "active", 2, 160)],
            [(BTC, 120, 1, 120)],
        ))
        await self.tick(BTC, 80)
        self.assertEqual(self.snapshot(), (
            (280, 0), [(BTC, 0, 0)],
            [(limit, "completed", 1, 120), (stop, "completed", 2, 160)],
            [(BTC, 120, 1, 120), (BTC, 160, 2, 80)],
        ))

    async def test_decimal_cash_can_fully_fund_two_pending_orders(self):
        self.seed(0.3)
        first = await self.place("limit", "Buy", 1, 0.1)
        second = await self.place("stop-loss", "Buy", 1, 0.2, ETH)
        await self.tick(BTC, 0.1)
        await self.tick(ETH, 0.2)
        wallet, holdings, orders, trades = self.snapshot()
        for amount in wallet:
            self.assertAlmostEqual(amount, 0)
        self.assertEqual(holdings, [(BTC, 1, 0), (ETH, 1, 0)])
        self.assertEqual(orders, [(first, "completed", 1, 0.1), (second, "completed", 1, 0.2)])
        self.assertEqual(trades, [(BTC, 0.1, 1, 0.1), (ETH, 0.2, 1, 0.2)])

    async def test_market_buy_uses_cents_and_preserves_pending_cash(self):
        self.seed(0.30)
        pending = await self.place("limit", "Buy", 1, 0.10, ETH)
        await self.tick(BTC, 0.20)
        market = await self.place("market", "Buy", 1, 0.01)
        self.assertEqual(self.snapshot()[:3], (
            (0.10, 0.10), [(BTC, 1, 0)],
            [(pending, "active", 1, 0.10), (market, "completed", 1, 0.20)],
        ))
        await self.tick(ETH, 0.10)
        self.assertEqual(self.snapshot()[0], (0, 0))

    async def test_market_order_without_fresh_quote_is_rejected(self):
        self.seed(100)
        data = OrderData(order="Buy", order_id=None, entry_price=1,
                         order_type="market", order_quantity=1, order_price=1,
                         limit_value=0, stop_value=0, status="active",
                         symbol=BTC, date="", time="")
        before = self.snapshot()
        result = await place_order(data, User(username=USERNAME))
        self.assertEqual(result["status"], "error")
        self.assertEqual(self.snapshot(), before)
        await self.tick(BTC, 10)
        with patch.object(order_book, "monotonic", return_value=order_book.monotonic() + 31):
            result = await place_order(data, User(username=USERNAME))
        self.assertEqual(result["status"], "error")
        self.assertEqual(self.snapshot(), before)

    async def test_order_quantity_must_be_positive_and_finite(self):
        self.seed(100, ((BTC, 3),))
        before = self.snapshot()
        for quantity in (0, -1, float("inf"), float("-inf"), float("nan")):
            with self.subTest(quantity=quantity):
                with self.assertRaises(ValidationError):
                    OrderData(order="Sell", order_id=None, entry_price=10,
                              order_type="market", order_quantity=quantity, order_price=10,
                              limit_value=0, stop_value=0, status="active",
                              symbol=BTC, date="", time="")
                with self.assertRaises(ValidationError):
                    OrderUpdate(order_id=1, order_type="limit", order_quantity=quantity,
                                order_price=10, limit_value=10, stop_value=0)
        self.assertEqual(self.snapshot(), before)

    async def test_failed_modification_preserves_original_order_and_reservation(self):
        self.seed(100)
        old = await self.place("limit", "Buy", 1, 60)
        before = self.snapshot()
        result = await updateorder(OrderUpdate(order_id=old, order_type="limit",
                                   order_quantity=2, order_price=120, limit_value=60,
                                   stop_value=0), User(username=USERNAME))
        self.assertEqual(result["status"], "error")
        self.assertEqual(self.snapshot(), before)
        await self.tick(BTC, 60)
        self.assertEqual(self.snapshot()[0], (40, 0))

    async def test_successful_modification_replaces_order_and_reservation(self):
        self.seed(100)
        old = await self.place("limit", "Buy", 1, 60)
        result = await updateorder(OrderUpdate(order_id=old, order_type="limit",
                                   order_quantity=2, order_price=80, limit_value=40,
                                   stop_value=0), User(username=USERNAME))
        self.assertEqual(result["status"], "ok", result)
        new = result["order_id"]
        self.assertEqual(self.snapshot()[:3], ((100, 80), [],
                         [(old, "cancelled", 1, 60), (new, "active", 2, 80)]))
        await self.tick(BTC, 40)
        self.assertEqual(self.snapshot()[0], (20, 0))

    async def test_print_logs_capture_cancellation_success_and_failure(self):
        self.seed(100)
        order_id = await self.place("limit", "Buy", 1, 50)
        output = io.StringIO()
        with redirect_stdout(output):
            await delorder(Del(order_id=order_id), User(username=USERNAME))
            await delorder(Del(order_id=order_id), User(username=USERNAME))
        lines = output.getvalue().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("cancel success", lines[0])
        self.assertIn("cancel failed", lines[1])
        for line in lines:
            self.assertIn(f"user={USERNAME}", line)
            self.assertIn(f"order_id={order_id}", line)
        self.assertIn("reason=", lines[1])

    async def test_recovery_skips_legacy_invalid_quantity(self):
        self.seed(100)
        order_id = await self.place("limit", "Buy", 1, 50)
        order_book.limit_buy_heaps.clear()
        with closing(db_init.get_db_connection()) as conn, conn:
            conn.execute("UPDATE orders SET quantity = -1 WHERE order_id = ?", (order_id,))
        order_book.recover_active_orders()
        self.assertFalse(order_book.limit_buy_heaps[BTC])

    # Additional tests

    async def test_trade_write_failure_rolls_back_and_recovery_settles_once(self):
        self.seed(200)
        order_id = await self.place("limit", "Buy", 2, 100)
        before = self.snapshot()
        with closing(db_init.get_db_connection()) as conn, conn:
            conn.execute(
                """CREATE TRIGGER fail_trade BEFORE INSERT ON trades
                BEGIN SELECT RAISE(ABORT, 'forced test failure'); END"""
            )
        with self.assertRaisesRegex(sqlite3.IntegrityError, "forced test failure"):
            await self.tick(BTC, 100)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.notifications, [])

        with closing(db_init.get_db_connection()) as conn, conn:
            conn.execute("DROP TRIGGER fail_trade")
        order_book.limit_buy_heaps.clear()
        order_book.recover_active_orders()
        await self.tick(BTC, 100)
        self.assertEqual(self.snapshot(), ((0, 0), [(BTC, 2, 0)], [
            (order_id, "completed", 2, 200),
        ], [(BTC, 200, 2, 100)]))

    async def test_restart_recovers_only_active_orders(self):
        self.seed(200, ((BTC, 1),))
        cancelled = await self.place("limit", "Buy", 1, 100)
        await delorder(Del(order_id=cancelled), User(username=USERNAME))
        active = await self.place("stop-loss", "Sell", 1, 100)
        order_book.limit_buy_heaps.clear()
        order_book.stop_sell_heaps.clear()
        order_book.recover_active_orders()
        await self.tick(BTC, 100)
        self.assertEqual(self.snapshot(), (
            (300, 0), [(BTC, 0, 0)],
            [(cancelled, "cancelled", 1, 100), (active, "completed", 1, 100)],
            [(BTC, 100, 1, 100)],
        ))

    async def test_next_tick_retries_after_a_transient_settlement_failure(self):
        self.seed(200)
        order_id = await self.place("limit", "Buy", 2, 100)
        with closing(db_init.get_db_connection()) as conn, conn:
            conn.execute(
                """CREATE TRIGGER fail_trade BEFORE INSERT ON trades
                BEGIN SELECT RAISE(ABORT, 'forced test failure'); END"""
            )
        with self.assertRaises(sqlite3.IntegrityError):
            await self.tick(BTC, 100)
        with closing(db_init.get_db_connection()) as conn, conn:
            conn.execute("DROP TRIGGER fail_trade")

        await self.tick(BTC, 100)
        self.assertEqual(self.snapshot(), (
            (0, 0), [(BTC, 2, 0)], [(order_id, "completed", 2, 200)], [(BTC, 200, 2, 100)],
        ))

    async def test_cancel_recomputes_legacy_price_from_the_order_reservation(self):
        self.seed(1)
        pending = await self.place("stop-loss", "Buy", 1, 0.145)
        other = await self.place("limit", "Buy", 1, 0.20, ETH)
        self.assertEqual(self.snapshot()[0], (1, 0.35))
        with closing(db_init.get_db_connection()) as conn, conn:
            conn.execute("UPDATE orders SET total_cents = 14 WHERE order_id = ?", (pending,))

        result = await delorder(Del(order_id=pending), User(username=USERNAME))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(self.snapshot(), (
            (1, 0.20), [], [(pending, "cancelled", 1, 0.14), (other, "active", 1, 0.20)], [],
        ))

    async def test_startup_normalizes_legacy_reservations_per_pending_order(self):
        self.seed(1)
        first = await self.place("limit", "Buy", 1, 0.145)
        second = await self.place("limit", "Buy", 1, 0.145, ETH)
        with closing(db_init.get_db_connection()) as conn, conn:
            # Recreate legacy dollar columns and mark the schema as pre-normalization.
            conn.execute("ALTER TABLE users ADD COLUMN balance_usd REAL DEFAULT 100000.0")
            conn.execute("ALTER TABLE users ADD COLUMN locked_usd REAL DEFAULT 0.0")
            conn.execute("UPDATE users SET balance_usd = balance_cents / 100.0, locked_usd = 0.29")
            conn.execute("ALTER TABLE users DROP COLUMN balance_cents")
            conn.execute("ALTER TABLE users DROP COLUMN locked_cents")
            for table in ("orders", "trades"):
                conn.execute(f"ALTER TABLE {table} ADD COLUMN price REAL")
                conn.execute(f"UPDATE {table} SET price = total_cents / 100.0")
                conn.execute(f"ALTER TABLE {table} DROP COLUMN total_cents")
            conn.execute("PRAGMA user_version = 0")
        db_init.init_db()
        db_init.init_db()
        self.assertEqual(self.snapshot()[0], (1, 0.30))

        for order_id in (first, second):
            result = await delorder(Del(order_id=order_id), User(username=USERNAME))
            self.assertEqual(result["status"], "ok")
        self.assertEqual(self.snapshot()[0], (1, 0))

    # Advanced AI-assisted tests

    async def test_cancel_before_atomic_settlement_prevents_a_trade(self):
        self.seed(200)
        pending = await self.place("stop-loss", "Buy", 2, 100)
        original_settle = order_book.execute_trade_db

        async def cancel_before_settlement(order_id, *args):
            result = await delorder(Del(order_id=order_id), User(username=USERNAME))
            self.assertEqual(result["status"], "ok")
            return await original_settle(order_id, *args)

        with patch.object(order_book, "execute_trade_db", cancel_before_settlement):
            await self.tick(BTC, 100)
        self.assertEqual(self.snapshot(), ((200, 0), [], [(pending, "cancelled", 2, 200)], []))
        self.assertEqual(self.notifications, [])

    async def test_concurrent_settlement_of_same_order_debits_once(self):
        self.seed(200)
        order_id = await self.place("stop-loss", "Buy", 2, 100)
        barrier = Barrier(2, timeout=5)

        def worker():
            async def settle():
                barrier.wait()
                status = await order_book.execute_trade_db(order_id, BTC, 2, "Buy", USERNAME, 100, 100)
                await asyncio.sleep(0)
                return status

            return asyncio.run(settle())

        with ThreadPoolExecutor(max_workers=2) as pool:
            loop = asyncio.get_running_loop()
            results = await asyncio.gather(*(loop.run_in_executor(pool, worker) for _ in range(2)))
        self.assertCountEqual(results, ["completed", None])
        self.assertEqual(self.snapshot(), ((0, 0), [(BTC, 2, 0)], [
            (order_id, "completed", 2, 200),
        ], [(BTC, 200, 2, 100)]))

    async def test_cancel_with_stale_status_after_fill_preserves_settlement(self):
        self.seed(200)
        order_id = await self.place("limit", "Buy", 2, 100)
        test = self

        with ThreadPoolExecutor(max_workers=1) as pool:
            def fill():
                async def settle():
                    result = await order_book.execute_trade_db(
                        order_id, BTC, 2, "Buy", USERNAME, 100, 100,
                    )
                    await asyncio.sleep(0)
                    return result

                return asyncio.run(settle())

            class CancellationCursor(sqlite3.Cursor):
                def fetchone(self):
                    row = super().fetchone()
                    if row is not None and "status" in row.keys() and row["status"] == "active":
                        # The cancellation has read the active row but has yet to write.
                        test.assertEqual(pool.submit(fill).result(timeout=5), "completed")
                    return row

            class CancellationConnection(sqlite3.Connection):
                def cursor(self):
                    return super().cursor(factory=CancellationCursor)

            def cancellation_connection():
                conn = sqlite3.connect(db_init.DB_PATH, factory=CancellationConnection)
                conn.row_factory = sqlite3.Row
                return conn

            with patch.object(db_init, "get_db_connection", cancellation_connection):
                result = await delorder(Del(order_id=order_id), User(username=USERNAME))

        self.assertEqual(self.snapshot(), (
            (0, 0), [(BTC, 2, 0)], [(order_id, "completed", 2, 200)], [(BTC, 200, 2, 100)],
        ))
        self.assertEqual(result["status"], "error")

    async def test_cents_storage_and_dollar_api_responses(self):
        self.seed(1.23)
        order_id = await self.place("limit", "Buy", 1, 0.145)
        with closing(db_init.get_db_connection()) as conn:
            wallet = conn.execute(
                "SELECT balance_cents, locked_cents, typeof(balance_cents), typeof(locked_cents) FROM users"
            ).fetchone()
            self.assertEqual(tuple(wallet), (123, 15, "integer", "integer"))
            total = conn.execute(
                "SELECT total_cents, typeof(total_cents) FROM orders WHERE order_id = ?", (order_id,)
            ).fetchone()
            self.assertEqual(tuple(total), (15, "integer"))
        user = get_user(username=USERNAME)
        self.assertEqual((user.balance_usd, user.locked_usd), (1.23, 0.15))
        pending = await read_own_orders(user)
        self.assertEqual(pending[0]["price"], 0.15)
        self.assertNotIn("total_cents", pending[0])
        await self.tick(BTC, 0.12)
        trades = await read_own_trades(user)
        self.assertEqual(trades[0]["price"], 0.12)
        self.assertNotIn("total_cents", trades[0])
        with closing(db_init.get_db_connection()) as conn:
            self.assertEqual(tuple(conn.execute(
                "SELECT total_cents, typeof(total_cents) FROM trades"
            ).fetchone()), (12, "integer"))
