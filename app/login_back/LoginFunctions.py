from app.db_init import get_db_connection
import os
import jwt
import random
import secrets
from datetime import datetime, timedelta, timezone
from typing import Annotated
from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from jwt.exceptions import InvalidTokenError
from pwdlib import PasswordHash
from dotenv import load_dotenv
from .LoginPydanticModels import TokenData, User, UserCreate, UserInDB

load_dotenv()

SECRET_KEY = os.getenv("SECRET_KEY")
if not SECRET_KEY or not SECRET_KEY.strip():
    raise RuntimeError("SECRET_KEY environment variable must be set")
ALGORITHM = os.getenv("HASHING_ALGO")
ACCESS_TOKEN_EXPIRE_MINUTES = 30

password_hash = PasswordHash.recommended()
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="token")


def verify_password(plain_password, hashed_password):
    return password_hash.verify(plain_password, hashed_password)


def get_password_hash(password):
    return password_hash.hash(password)


def get_user(username: str | None = None, email: str | None = None, sub: str | None = None):
    conn = get_db_connection()
    user_row = conn.execute('SELECT * FROM users WHERE username = ? OR email = ? OR sub = ?', (username,email,sub)).fetchone()
    conn.close()
    
    if user_row:
        user = dict(user_row)
        user["balance_usd"] = user.pop("balance_cents") / 100
        user["locked_usd"] = user.pop("locked_cents") / 100
        return UserInDB(**user)
    return None


def create_user(user_data: UserCreate):
    conn = get_db_connection()
    try:
        # Check if username or email already exists
        existing_user = conn.execute(
            'SELECT * FROM users WHERE username = ? OR email = ? OR sub = ?',
            (user_data.username, user_data.email, user_data.sub)
        ).fetchone()
        
        if existing_user:
            return {"error": {"type":"user", "content":"User with given username or email already exists"}}
        hashed_pwd = ""
        if "password" in user_data.model_fields_set:
            hashed_pwd = get_password_hash(user_data.password)
        conn.execute(
            'INSERT INTO users (username, email, sub, hashed_password, disabled, balance_cents) VALUES (?, ?, ?, ?, ?, ?)',
            (user_data.username, user_data.email, user_data.sub, hashed_pwd, 0, 10000000)
        )
        conn.commit()
        
        # Return the created user (as UserInDB)
        return get_user(user_data.username, user_data.email, user_data.sub)
    except Exception as e:
        print(f"Error creating user: {e}")
        return {"error": {"type":"password", "content":"Failed to create user"+str(e)}}
    finally:
        conn.close()


def authenticate_user(username: str, password: str):
    user = get_user(username= username)
    if not user:
        return {"error": {"type":"user", "content":"User not found"}}
    if not verify_password(password, user.hashed_password):
        return {"error": {"type":"password", "content":"Incorrect password"}}
    return user

def authenticate_google_user(sub: str):
    user = get_user(sub=sub)
    if not user:
        return {"error": {"type":"user", "content":"User not found"}}
    return user

def create_access_token(data: dict, expires_delta: timedelta | None = None):
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.now(timezone.utc) + expires_delta
    else:
        expire = datetime.now(timezone.utc) + timedelta(minutes=15)
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt


async def get_current_user(token: Annotated[str, Depends(oauth2_scheme)]):
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        username = payload.get("sub")
        if username is None:
            raise credentials_exception
        token_data = TokenData(username=username)
    except InvalidTokenError:
        raise credentials_exception
    user = get_user(username=token_data.username)
    if user is None:
        raise credentials_exception
    return user


async def get_current_active_user(
    current_user: Annotated[User, Depends(get_current_user)],
):
    if current_user.disabled:
        raise HTTPException(status_code=400, detail="Inactive user")
    return current_user

def create_refresh_token(user_id: str):
    token = secrets.token_urlsafe(32)
    expires_at = datetime.now(timezone.utc) + timedelta(days=7)
    
    conn = get_db_connection()
    conn.execute(
        'INSERT INTO refresh_tokens (user_id, token, expires_at) VALUES (?, ?, ?)',
        (user_id, token, expires_at.isoformat())
    )
    conn.commit()
    conn.close()
    return token

def verify_refresh_token(token: str):
    conn = get_db_connection()
    row = conn.execute(
        'SELECT user_id, expires_at FROM refresh_tokens WHERE token = ?',
        (token,)
    ).fetchone()
    conn.close()
    
    if row:
        expires_at = datetime.fromisoformat(row['expires_at'])
        if datetime.now(timezone.utc) < expires_at:
            return row['user_id']
    return None

def reset_password(email: str, new_password: str):
    hashed_pwd = get_password_hash(new_password)
    conn = get_db_connection()
    conn.execute(
        'UPDATE users SET hashed_password = ? WHERE email = ?',
        (hashed_pwd, email)
    )
    conn.commit()
    conn.close()
    return True
