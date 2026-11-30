import asyncio
from contextlib import closing, redirect_stdout
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from app import db_init, order_book
from app.login_back.LoginPydanticModels import User
from app.routes.PydanticModels import OrderData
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
                "INSERT INTO users (username, balance_usd) VALUES (?, ?)", (USERNAME, balance),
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
            "SELECT balance_usd, locked_usd FROM users WHERE username = ?",
            "SELECT symbol, amount, locked_tokens FROM portfolio WHERE user_id = ? ORDER BY symbol",
            "SELECT order_id, status, quantity, price FROM orders WHERE user_id = ? ORDER BY order_id",
        )
        with closing(db_init.get_db_connection()) as conn:
            wallet, holdings, orders = (
                [tuple(row) for row in conn.execute(query, (USERNAME,))] for query in queries
            )
            trades = [tuple(row) for row in conn.execute(
                "SELECT symbol, price, quantity, entry FROM trades ORDER BY trade_id"
            )]
        return wallet[0], holdings, orders, trades

    async def tick(self, symbol, price):
        await order_book.price_tick(symbol, price)
        await asyncio.sleep(0)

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
