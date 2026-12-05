from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordRequestForm, OAuth2PasswordBearer
from datetime import timedelta
from typing import Annotated
from .LoginPydanticModels import (
    LoginRequest, PasswordResetRequest, RefreshTokenRequest, Token, User, UserCreate,
)
from .LoginFunctions import (
    ACCESS_TOKEN_EXPIRE_MINUTES,
    authenticate_google_user,
    authenticate_user,
    create_access_token,
    create_refresh_token,
    create_user,
    get_current_active_user,
    reset_password,
    verify_refresh_token,
)
from app import db_init
from pwdlib import PasswordHash
from jwt.exceptions import InvalidTokenError

Router = APIRouter()

@Router.post("/token", response_model=Token)
async def login_for_access_token(data : LoginRequest):
    if (data.sub is not None) and (data.sub != ""):
        user = authenticate_google_user(data.sub)
        print("user authenticated via google:", user)
    else:
        user = authenticate_user(data.email, data.password)
        print("user authenticated via email:", user)
    if "error" in user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=user["error"],
        )
    access_token_expires = timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = create_access_token(
        data={"sub": user.username}, expires_delta=access_token_expires
    )
    refresh_token = create_refresh_token(user.username)
    return {
        "access_token": access_token, 
        "token_type": "bearer",
        "refresh_token": refresh_token
    }


@Router.post("/register", response_model=Token)
async def register_user(user_data: UserCreate):
    user = create_user(user_data)
    if "error" in user:
        print(user)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=user["error"],
        )
    access_token_expires = timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = create_access_token(
        data={"sub": user.username}, expires_delta=access_token_expires
    )
    refresh_token = create_refresh_token(user.username)
    return {
        "access_token": access_token, 
        "token_type": "bearer",
        "refresh_token": refresh_token
    }

@Router.post("/refresh", response_model=Token)
async def refresh_token_route(data: RefreshTokenRequest):
    username = verify_refresh_token(data.refresh_token)
    if not username:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired refresh token"
        )
    
    access_token_expires = timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = create_access_token(
        data={"sub": username}, expires_delta=access_token_expires
    )
    # We can either return the same refresh token or a new one. 
    # For simplicity, returning the same one.
    return {
        "access_token": access_token, 
        "token_type": "bearer",
        "refresh_token": data.refresh_token
    }

@Router.post("/reset-password")
async def reset_password_route(data: PasswordResetRequest):
    # This assumes OTP was already verified and email is valid
    success = reset_password(data.email, data.new_password)
    if not success:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Failed to reset password"
        )
    return {"message": "Password reset successfully"}


@Router.get("/users/me/", response_model=User)
async def read_users_me(
    current_user: Annotated[User, Depends(get_current_active_user)],
):
    return current_user


@Router.get("/users/me/items/")
async def read_own_items(
    current_user: Annotated[User, Depends(get_current_active_user)],
):
    conn = db_init.get_db_connection()
    items = conn.execute('SELECT symbol, amount, locked_tokens FROM portfolio WHERE user_id = ?', 
                        (current_user.username,)).fetchall()
    
    # Also fetch active orders to show "reserved" amounts or just list them if needed
    # For now, just return portfolio holdings plus dummy "owner" field to match existing pattern if any
    
    # Existing code returned: [{"item_id": "Foo", "owner": current_user.username}]
    # We will return list of holdings
    
    result = []
    for item in items:
        result.append({
            "item_id": item['symbol'], 
            "amount": item['amount'],
            "locked_tokens": item['locked_tokens'],
            "owner": current_user.username
        })
        
    conn.close()
    return result

@Router.get("/users/me/orders")
async def read_own_orders(
    current_user: Annotated[User, Depends(get_current_active_user)],
):
    conn = db_init.get_db_connection()
    # Fetch active and pending orders
    orders = conn.execute("SELECT * FROM orders WHERE user_id = ? AND status IN ('active', 'inactive')", 
                         (current_user.username,)).fetchall()
    conn.close()
    
    result = []
    for order in orders:
        result.append(dict(order))
    return result

@Router.get("/users/me/trades")
async def read_own_trades(
    current_user: Annotated[User, Depends(get_current_active_user)],
):
    conn = db_init.get_db_connection()
    # This might need a join with orders to get user_id if trades table doesn't have it
    # Looking at db_init, trades table doesn't have user_id, but orders table does.
    # Order status 'completed' has the trade price.
    trades = conn.execute('''
        SELECT t.*, o.side, o.order_type, o.user_id 
        FROM trades t 
        JOIN orders o ON t.symbol = o.symbol AND t.timestamp = o.timestamp
        WHERE o.user_id = ?
    ''', (current_user.username,)).fetchall()
    
    # Actually, a better way is to join on a trade_id if we had one in orders, 
    # but for now let's just use completed orders as "trades" for the UI.
    completed_orders = conn.execute("SELECT * FROM orders WHERE user_id = ? AND status = 'completed'", 
                                 (current_user.username,)).fetchall()
    conn.close()
    
    result = []
    for order in completed_orders:
        result.append(dict(order))
    return result
