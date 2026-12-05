import asyncio
from collections import defaultdict
from typing import Dict, List, Tuple, Any
from contextlib import closing
from heapq import heappush, heappop
import json
import sqlite3
from math import isfinite
from time import monotonic
from app.manager import manager
from app.audit import audit_order
from app.money import order_total_cents
from app.db_init import get_db_connection
from app.routes.PydanticModels import OrderData

# =========================
#   DB HELPERS
# =========================

async def execute_trade_db(order_id, symbol, price, quantity, side, user_id, entry, locked_sub):
    try:
        status = await _execute_trade_db(order_id, symbol, price, quantity, side, user_id, entry, locked_sub)
    except Exception as exc:
        audit_order("execute", "failure", user_id, order_id, type(exc).__name__)
        raise
    if status == "completed":
        audit_order("execute", "success", user_id, order_id)
    elif status == "cancelled":
        audit_order("execute", "failure", user_id, order_id, "insufficient_funds_at_execution")
    else:
        audit_order("execute", "failure", user_id, order_id, "inactive_order")
    return status


async def _execute_trade_db(order_id, symbol, price, quantity, side, user_id, entry, locked_sub):
    fill_cents = order_total_cents(quantity, entry)
    price = fill_cents / 100
    with closing(get_db_connection()) as conn:
        c = conn.cursor()
        c.execute(
            "UPDATE orders SET status = 'completed' WHERE order_id = ? AND status = 'active'",
            (order_id,),
        )
        if c.rowcount == 0:
            return None

        if side == "Buy":
            reserved = order_total_cents(quantity, locked_sub)
            # The order update holds the write lock through the funds check and settlement.
            c.execute(
                """UPDATE users
                SET balance_usd = (CAST(ROUND(balance_usd * 100) AS INTEGER) - ?) / 100.0,
                    locked_usd = (CAST(ROUND(locked_usd * 100) AS INTEGER) - ?) / 100.0
                WHERE username = ? AND CAST(ROUND(balance_usd * 100) AS INTEGER)
                    - CAST(ROUND(locked_usd * 100) AS INTEGER) + ? >= ?""",
                (fill_cents, reserved, user_id, reserved, fill_cents),
            )
            if c.rowcount == 0:
                c.execute("UPDATE orders SET status = 'cancelled' WHERE order_id = ?", (order_id,))
                c.execute(
                    """UPDATE users SET locked_usd = (CAST(ROUND(locked_usd * 100) AS INTEGER) - ?) / 100.0
                    WHERE username = ?""",
                    (reserved, user_id),
                )
                conn.commit()
                return "cancelled"

            portfolio = c.execute(
                "SELECT amount FROM portfolio WHERE user_id = ? AND symbol = ?",
                (user_id, symbol),
            ).fetchone()
            if portfolio:
                c.execute(
                    "UPDATE portfolio SET amount = amount + ? WHERE user_id = ? AND symbol = ?",
                    (quantity, user_id, symbol),
                )
            else:
                c.execute(
                    "INSERT INTO portfolio (user_id, symbol, amount) VALUES (?, ?, ?)",
                    (user_id, symbol, quantity),
                )
        elif side == "Sell":
            # The available tokens were deducted at placement.
            c.execute(
                """UPDATE users SET balance_usd = (CAST(ROUND(balance_usd * 100) AS INTEGER) + ?) / 100.0
                WHERE username = ?""",
                (fill_cents, user_id),
            )
            c.execute(
                "UPDATE portfolio SET locked_tokens = locked_tokens - ? WHERE user_id = ? AND symbol = ?",
                (quantity, user_id, symbol),
            )

        c.execute("UPDATE orders SET price = ? WHERE order_id = ?", (price, order_id))
        c.execute(
            """INSERT INTO trades (symbol, price, quantity, timestamp, entry)
            VALUES (?, ?, ?, datetime('now'), ?)""",
            (symbol, price, quantity, entry),
        )
        user_row = c.execute("SELECT balance_usd FROM users WHERE username = ?", (user_id,)).fetchone()
        conn.commit()

    if user_row:
        asyncio.create_task(manager.send_to_user(user_id, json.dumps({
            "data_type": "balance_update",
            "balance_usd": user_row["balance_usd"],
        })))
    return "completed"

# =========================
#   HEAPS (In-Memory)
#   We keep heaps for matching speed, but data is also in DB.
#   In a real system, we'd load these from DB on startup.
# =========================

# Heaps for different order types and directions
# Buy Limit: Max-Heap (stores negative price to get highest first)
# Sell Limit: Min-Heap (stores positive price to get lowest first)
# Stop-Loss: Directional Min/Max Heaps based on trigger conditions

limit_buy_heaps: Dict[str, List[Tuple[float, int, Any]]] = defaultdict(list)
limit_sell_heaps: Dict[str, List[Tuple[float, int, Any]]] = defaultdict(list)
stop_buy_heaps: Dict[str, List[Tuple[float, int, Any]]] = defaultdict(list)
stop_sell_heaps: Dict[str, List[Tuple[float, int, Any]]] = defaultdict(list)


# =========================
#   ADD ORDER HELPERS
# =========================

def recover_active_orders():
    """Load active orders from DB into heaps on startup"""
    conn = get_db_connection()
    c = conn.cursor()
    rows = c.execute("SELECT * FROM orders WHERE status = 'active'").fetchall()
    conn.close()

    count = 0
    for row in rows:
        quantity = row["quantity"]
        if quantity is None or not isfinite(quantity) or quantity <= 0:
            # Legacy invalid orders need manual account reconciliation, not execution.
            audit_order("recover", "failure", row["user_id"], row["order_id"], "invalid_legacy_quantity")
            continue
        order = OrderData(
            order=row['side'] or "Buy",
            order_id=row['order_id'],
            entry_price=row['entry'],
            order_type=row['order_type'],
            order_quantity=row['quantity'],
            order_price=row['price'],
            limit_value=row['limit_value'],
            stop_value=row['stop_value'],
            status=row['status'],
            symbol=row['symbol'],
            date=row['timestamp'].split()[0] if row['timestamp'] else "",
            time=row['timestamp'].split()[1] if row['timestamp'] else "",
            user_id=row['user_id']
        )
        
        symbol = order.symbol
        if order.order_type in ["limit", "stop-limit"]:
            if order.order == "Buy":
                heappush(limit_buy_heaps[symbol], (-order.limit_value, order.order_id, order))
            else:
                heappush(limit_sell_heaps[symbol], (order.limit_value, order.order_id, order))
        elif order.order_type == "stop-loss":
            if order.order == "Buy":
                heappush(stop_buy_heaps[symbol], (order.stop_value, order.order_id, order))
            else:
                heappush(stop_sell_heaps[symbol], (-order.stop_value, order.order_id, order))
        count += 1
    print(f"Recovered {count} active orders into matching engine.")


async def add_limit_order(order):
    symbol = order.symbol
    limit_price = order.limit_value
    order_id = order.order_id
    
    if order.order == "Buy":
        # Max-heap for buy limits: highest bid first
        heappush(limit_buy_heaps[symbol], (-limit_price, order_id, order))
    else:
        # Min-heap for sell limits: lowest ask first
        heappush(limit_sell_heaps[symbol], (limit_price, order_id, order))
    
    order_dict = order.dict()
    order_dict["status"] = "active"
    await manager.send_to_user(order.user_id, json.dumps({"data_type": "new_order", "data": order_dict}))


async def add_stop_loss_order(order):
    symbol = order.symbol
    stop_price = order.stop_value
    order_id = order.order_id
    
    if order.order == "Buy":
        # Trigger when price >= stop: Min-heap
        heappush(stop_buy_heaps[symbol], (stop_price, order_id, order))
    else:
        # Trigger when price <= stop: Max-heap
        heappush(stop_sell_heaps[symbol], (-stop_price, order_id, order))
    
    order_dict = order.dict()
    order_dict["status"] = "active"
    await manager.send_to_user(order.user_id, json.dumps({"data_type": "new_order", "data": order_dict}))


async def stop_limit(order):
    await add_limit_order(order)


async def settle_heap_order(heap, symbol, tick_price, side, reservation_price):
    item = heappop(heap)
    _, order_id, order = item
    try:
        if await is_order_active(order_id):
            return await execute_trade_db(
                order_id, symbol, order.order_quantity * tick_price, order.order_quantity,
                side, order.user_id, tick_price, reservation_price,
            )
    except sqlite3.Error:
        heappush(heap, item)
        raise


async def match_limit(buy_heap, sell_heap, security: str, last_price: float):
    # Match Buy Limits: Execute if Market Price <= Limit Price
    while buy_heap:
        neg_limit_price, order_id, order = buy_heap[0]
        limit_price = -neg_limit_price
        if last_price <= limit_price:
            status = await settle_heap_order(buy_heap, security, last_price, "Buy", limit_price)
            if status is None:
                continue
            await manager.send_to_user(order.user_id, json.dumps({
                "data_type": "limit_triggered", "side": "Buy", "security": security,
                "order_id": order_id, "limit_price": float(limit_price), "last_price": float(last_price),
                "status": status
            }))
        else:
            break

    # Match Sell Limits: Execute if Market Price >= Limit Price
    while sell_heap:
        limit_price, order_id, order = sell_heap[0]
        if last_price >= limit_price:
            status = await settle_heap_order(sell_heap, security, last_price, "Sell", 0)
            if status is None:
                continue
            await manager.send_to_user(order.user_id, json.dumps({
                "data_type": "limit_triggered", "side": "Sell", "security": security,
                "order_id": order_id, "limit_price": float(limit_price), "last_price": float(last_price),
                "status": status
            }))
        else:
            break

async def match_stop(buy_heap, sell_heap, security: str, last_price: float):
    # Match Buy Stop (Stop-Loss or Stop-Buy): Execute if Market Price >= Stop Price
    while buy_heap:
        stop_price, order_id, order = buy_heap[0]
        if last_price >= stop_price:
            status = await settle_heap_order(buy_heap, security, last_price, "Buy", stop_price)
            if status is None:
                continue
            await manager.send_to_user(order.user_id, json.dumps({
                "data_type": "stop_loss_triggered", "side": "Buy", "security": security,
                "order_id": order_id, "stop_price": float(stop_price), "last_price": float(last_price),
                "status": status
            }))
        else:
            break

    # Match Sell Stop (Stop-Loss): Execute if Market Price <= Stop Price
    while sell_heap:
        neg_stop_price, order_id, order = sell_heap[0]
        stop_price = -neg_stop_price
        if last_price <= stop_price:
            status = await settle_heap_order(sell_heap, security, last_price, "Sell", 0)
            if status is None:
                continue
            await manager.send_to_user(order.user_id, json.dumps({
                "data_type": "stop_loss_triggered", "side": "Sell", "security": security,
                "order_id": order_id, "stop_price": float(stop_price), "last_price": float(last_price),
                "status": status
            }))
        else:
            break

async def is_order_active(order_id):
    """Secondary check to ensure order hasn't been cancelled recently"""
    conn = get_db_connection()
    status = conn.execute("SELECT status FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    conn.close()
    return status and status['status'] == 'active'

# Latest trusted quote per symbol; never fall back to a client-supplied price.
MARKET_QUOTE_MAX_AGE_SECONDS = 30
market_quotes = {}


def get_market_price(symbol):
    quote = market_quotes.get(symbol)
    if quote is None or monotonic() - quote[1] > MARKET_QUOTE_MAX_AGE_SECONDS:
        return None
    return quote[0]


async def price_tick(security: str, last_price: float):
    if not isfinite(last_price) or last_price <= 0:
        return
    market_quotes[security] = (last_price, monotonic())
    await match_limit(limit_buy_heaps[security], limit_sell_heaps[security], security, last_price)
    await match_stop(stop_buy_heaps[security], stop_sell_heaps[security], security, last_price)

