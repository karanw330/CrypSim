from contextlib import closing
import json
from app.manager import manager
from app.money import order_total_cents
from fastapi import APIRouter, Depends
from datetime import datetime, timezone
from app.audit import audit_order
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
class OrderRejected(Exception):
    pass


def persist_order(cursor, data, user_id, market, virtual_price, total_cents):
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
            raise OrderRejected("Insufficient funds")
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
            raise OrderRejected("Insufficient assets")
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
    return order_id


async def publish_order(data, order_id, user_id):
    data.order_id = order_id
    data.user_id = user_id
    if data.order_type != "market":
        publish = funcDict[data.order_type]
        try:
            await publish(data)
        except Exception as exc:
            # The committed order is authoritative. Notification failure must not
            # report a failed database transaction or invite a duplicate retry.
            audit_order("publish", "failure", user_id, order_id, type(exc).__name__)


@router.post("/order")
async def order(data: OrderData, current_user: User = Depends(get_current_user)):
    from app.db_init import get_db_connection

    user_id = current_user.username
    conn = None
    try:
        market = data.order_type == "market"
        if market:
            virtual_price = get_market_price(data.symbol)
            if virtual_price is None:
                print(f"{datetime.now(timezone.utc).isoformat()} create failed user={user_id} order_id=None reason=market_price_unavailable")
                return {"status": "error", "reason": "Market price unavailable; retry when live quotes resume"}
            data.entry_price = virtual_price
        elif data.order_type == "stop-loss":
            virtual_price = data.stop_value
        else:
            virtual_price = data.limit_value

        if not market and data.order_type not in funcDict:
            print(f"{datetime.now(timezone.utc).isoformat()} create failed user={user_id} order_id=None reason=invalid_order_type")
            return {"status": "error", "reason": "Invalid order type"}

        total_cents = order_total_cents(data.order_quantity, virtual_price)
        conn = get_db_connection()
        cursor = conn.cursor()

        # 1. Validate balance / holdings and update reservations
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
                conn.rollback()
                print(f"{datetime.now(timezone.utc).isoformat()} create failed user={user_id} order_id=None reason=insufficient_funds")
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
                conn.rollback()
                print(f"{datetime.now(timezone.utc).isoformat()} create failed user={user_id} order_id=None reason=insufficient_assets")
                return {"status": "error", "reason": "Insufficient assets"}

            if market:
                cursor.execute(
                    """UPDATE users
                    SET balance_usd = (CAST(ROUND(balance_usd * 100) AS INTEGER) + ?) / 100.0
                    WHERE username = ?""",
                    (total_cents, user_id),
                )

        # 2. Insert order into DB
        data.order_price = total_cents / 100
        cursor.execute(
            """INSERT INTO orders
            (user_id, symbol, order_type, side, quantity, price, limit_value, stop_value, status, timestamp, entry)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), ?)""",
            (user_id, data.symbol, data.order_type, data.order, data.order_quantity, data.order_price,
             data.limit_value or 0, data.stop_value or 0, "completed" if market else "active", virtual_price),
        )
        order_id = cursor.lastrowid
        conn.commit()

    except Exception as e:
        if conn is not None:
            conn.rollback()
        print(f"{datetime.now(timezone.utc).isoformat()} create failed user={user_id} order_id=None reason={type(e).__name__}")
        return {"status": "error", "detail": str(e)}
    finally:
        if conn is not None:
            conn.close()

    print(f"{datetime.now(timezone.utc).isoformat()} create success user={user_id} order_id={order_id} type={data.order_type} side={data.order} symbol={data.symbol} quantity={data.order_quantity}")

    # 3. Pass committed order to matching engine
    data.order_id = order_id
    data.user_id = user_id
    if market:
        print(f"{datetime.now(timezone.utc).isoformat()} execute success user={user_id} order_id={order_id}")
    else:
        try:
            await funcDict[data.order_type](data)
        except Exception as e:
            # The order is already committed; don't report a failed placement.
            print(f"{datetime.now(timezone.utc).isoformat()} publish failed user={user_id} order_id={order_id} reason={type(e).__name__}")

    return {"status": "ok", "order_id": order_id}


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

    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        cancelled = cancel_active_order(cursor, data.order_id, current_user.username)

        if cancelled is None:
            conn.rollback()
            print(f"{datetime.now(timezone.utc).isoformat()} cancel failed user={current_user.username} order_id={data.order_id} reason=not_found_unauthorized_or_inactive")
            return {"status": "error", "reason": "Order not found, unauthorized, or inactive"}

        conn.commit()
        print(f"{datetime.now(timezone.utc).isoformat()} cancel success user={current_user.username} order_id={data.order_id}")
        return {"status": "ok", "order_id": data.order_id}

    except Exception as e:
        if conn is not None:
            conn.rollback()
        print(f"{datetime.now(timezone.utc).isoformat()} cancel failed user={current_user.username} order_id={data.order_id} reason={type(e).__name__}")
        return {"status": "error", "detail": str(e)}

    finally:
        if conn is not None:
            conn.close()


@router.patch("/updateorder")
async def updateorder(data: OrderUpdate, current_user: User = Depends(get_current_user)):
    from app.db_init import get_db_connection
    from math import isfinite

    username = current_user.username
    try:
        with closing(get_db_connection()) as conn, conn:
            # Acquire the write lock before reading the original order.
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.cursor()
            old = cancel_active_order(cursor, data.order_id, username)
            if old is None:
                raise OrderRejected("Order not found or inactive")

            new_data = OrderData(
                symbol=old["symbol"], order=old["side"], order_type=old["order_type"],
                order_quantity=data.order_quantity, order_price=data.order_price,
                limit_value=data.limit_value, stop_value=data.stop_value,
                status="active", date="", time="", user_id=username,
                order_id=None, entry_price=old["entry"],
            )
            trigger = new_data.stop_value if new_data.order_type == "stop-loss" else new_data.limit_value
            if trigger is None or not isfinite(trigger) or trigger <= 0:
                raise OrderRejected("Invalid order trigger price")
            total_cents = order_total_cents(new_data.order_quantity, trigger)
            new_id = persist_order(cursor, new_data, username, False, trigger, total_cents)

        # The old heap entry is now inactive; enqueue the replacement only after commit.
        audit_order("modify", "success", username, data.order_id, replacement_order_id=new_id)
        await publish_order(new_data, new_id, username)
        return {"status": "ok", "order_id": new_id}
    except OrderRejected as e:
        audit_order("modify", "failure", username, data.order_id, str(e))
        return {"status": "error", "reason": str(e)}
    except Exception as e:
        audit_order("modify", "failure", username, data.order_id, type(e).__name__)
        return {"status": "error", "detail": str(e)}
