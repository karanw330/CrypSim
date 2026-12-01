from contextlib import closing
import json
from app.manager import manager
from app.money import order_total_cents
from fastapi import APIRouter, Depends
from app.routes.PydanticModels import *
from app.login_back.LoginFunctions import get_current_user
from app.login_back.LoginPydanticModels import User
from app.order_book import *

router = APIRouter()

funcDict = {
    "limit": add_limit_order,
    "stop-loss": add_stop_loss_order,
    "stop-limit": stop_limit,
}
@router.post("/order")
async def order(data: OrderData, current_user: User = Depends(get_current_user)):
    from app.db_init import get_db_connection
    user_id = current_user.username
    market = data.order_type == "market"
    if market:
        virtual_price = get_market_price(data.symbol)
        if virtual_price is None:
            return {"status": "error", "reason": "Market price unavailable; retry when live quotes resume"}
        data.entry_price = virtual_price
    elif data.order_type == "stop-loss":
        virtual_price = data.stop_value
    else:
        virtual_price = data.limit_value

    try:
        total_cents = order_total_cents(data.order_quantity, virtual_price)
        with closing(get_db_connection()) as conn, conn:
            cursor = conn.cursor()
            if data.order == "Buy":
                if market:
                    cursor.execute(
                        """UPDATE users
                        SET balance_usd = (CAST(ROUND(balance_usd * 100) AS INTEGER) - ?) / 100.0
                        WHERE username = ? AND CAST(ROUND(balance_usd * 100) AS INTEGER)
                            - CAST(ROUND(locked_usd * 100) AS INTEGER) >= ?""",
                        (total_cents, user_id, total_cents),
                    )
                else:
                    cursor.execute(
                        """UPDATE users
                        SET locked_usd = (CAST(ROUND(locked_usd * 100) AS INTEGER) + ?) / 100.0
                        WHERE username = ? AND CAST(ROUND(balance_usd * 100) AS INTEGER)
                            - CAST(ROUND(locked_usd * 100) AS INTEGER) >= ?""",
                        (total_cents, user_id, total_cents),
                    )
                if cursor.rowcount == 0:
                    return {"status": "error", "reason": "Insufficient funds"}
                if market:
                    cursor.execute(
                        """INSERT INTO portfolio (user_id, symbol, amount) VALUES (?, ?, ?)
                        ON CONFLICT(user_id, symbol) DO UPDATE SET amount = portfolio.amount + excluded.amount""",
                        (user_id, data.symbol, data.order_quantity),
                    )
            elif data.order == "Sell":
                cursor.execute(
                    """UPDATE portfolio SET amount = amount - ?, locked_tokens = locked_tokens + ?
                    WHERE user_id = ? AND symbol = ? AND amount >= ?""",
                    (data.order_quantity, 0 if market else data.order_quantity,
                     user_id, data.symbol, data.order_quantity),
                )
                if cursor.rowcount == 0:
                    return {"status": "error", "reason": "Insufficient assets"}
                if market:
                    cursor.execute(
                        """UPDATE users
                        SET balance_usd = (CAST(ROUND(balance_usd * 100) AS INTEGER) + ?) / 100.0
                        WHERE username = ?""",
                        (total_cents, user_id),
                    )

            data.order_price = total_cents / 100
            cursor.execute(
                """INSERT INTO orders
                (user_id, symbol, order_type, side, quantity, price, limit_value, stop_value, status, timestamp, entry)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), ?)""",
                (user_id, data.symbol, data.order_type, data.order, data.order_quantity, data.order_price,
                 data.limit_value or 0, data.stop_value or 0, "completed" if market else "active", virtual_price),
            )
            order_id = cursor.lastrowid

        # 3. Pass to Matching Engine (Optimistic)
        # We attach the real DB ID to the object so matching engine uses it
        data.order_id = order_id
        data.user_id = user_id

        print(f"Order {order_id} placed: {data}")
        
        if data.order_type == "market":
            pass
        else:
            func = funcDict[data.order_type]
            await func(data)
        return {"status": "ok", "order_id": order_id}
    except Exception as e:
        print("Error:", e)
        return {"status":"error", "detail": str(e)}

def cancel_active_order(cursor, order_id, username):
    order = cursor.execute(
        "SELECT * FROM orders WHERE order_id = ? AND user_id = ?", (order_id, username),
    ).fetchone()
    if not order or order["status"] != "active":
        return None

    cursor.execute(
        "UPDATE orders SET status = 'cancelled' WHERE order_id = ? AND user_id = ? AND status = 'active'",
        (order_id, username),
    )
    if cursor.rowcount == 0:
        return None

    if order["side"] == "Buy":
        trigger = order["stop_value"] if order["order_type"] == "stop-loss" else order["limit_value"]
        reserved = order_total_cents(order["quantity"], trigger)
        cursor.execute(
            """UPDATE users SET locked_usd = (CAST(ROUND(locked_usd * 100) AS INTEGER) - ?) / 100.0
            WHERE username = ?""",
            (reserved, username),
        )
    else:
        cursor.execute(
            """UPDATE portfolio SET amount = amount + ?, locked_tokens = locked_tokens - ?
            WHERE user_id = ? AND symbol = ?""",
            (order["quantity"], order["quantity"], username, order["symbol"]),
        )
    return order


@router.delete("/delorder")
async def delorder(data: Del, current_user: User = Depends(get_current_user)):
    from app.db_init import get_db_connection

    try:
        with closing(get_db_connection()) as conn, conn:
            cancelled = cancel_active_order(conn.cursor(), data.order_id, current_user.username)
        if cancelled is None:
            return {"status": "error", "reason": "Order not found, unauthorized, or inactive"}
        return {"status": "ok", "order_id": data.order_id}
    except Exception as e:
        print("Error:", e)
        return {"status": "error", "detail": str(e)}


@router.patch("/updateorder")
async def updateorder(data: OrderUpdate, current_user: User = Depends(get_current_user)):
    from app.db_init import get_db_connection

    try:
        with closing(get_db_connection()) as conn, conn:
            old = cancel_active_order(conn.cursor(), data.order_id, current_user.username)
        if old is None:
            return {"status": "error", "reason": "Order not found or inactive"}

        new_data = OrderData(
            symbol=old["symbol"],
            order=old["side"],
            order_type=old["order_type"],
            order_quantity=data.order_quantity,
            order_price=data.order_price,
            limit_value=data.limit_value,
            stop_value=data.stop_value,
            status="active",
            date="", time="",
            user_id=current_user.username,
            order_id=None,
            entry_price=old["price"],
        )
        return await order(new_data, current_user)
    except Exception as e:
        print("Update Error:", e)
        return {"status": "error", "detail": str(e)}
