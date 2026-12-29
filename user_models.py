"""
User and session management — now uses database.py for persistence.
PostgreSQL on Render, SQLite fallback for local dev.
"""
from fastapi import APIRouter, HTTPException, Depends, Request, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel
from jose import JWTError, jwt
from datetime import datetime, timedelta
from typing import Optional
import logging
import os

from pwdlib import PasswordHash
from pwdlib.hashers.bcrypt import BcryptHasher
from database import get_user, user_exists, create_user, is_admin as db_is_admin
import database as db
from rate_limit import (
    login_limiter, register_limiter, forgot_password_limiter,
    reset_password_limiter, change_password_limiter,
)

logger = logging.getLogger("Auth")
pwd_context = PasswordHash([BcryptHasher()])
SECRET_KEY  = os.getenv("SECRET_KEY", "REPLACE_WITH_A_SECURE_RANDOM_KEY")
ALGORITHM   = "HS256"
# Sessions slide: any successful request with a token older than
# TOKEN_RENEW_AFTER gets a fresh one back in the X-Refreshed-Token header (see
# main._renew_session), so people who open the app at least once a month are
# never signed out. A token left unused for 30 days expires.
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24 * 30  # 30 days
TOKEN_RENEW_AFTER = timedelta(hours=12)

# Sent with every 401 caused by a bad or expired token (never with a wrong
# password), so the app knows to sign the user out instead of showing an error.
SESSION_INVALID_HEADERS = {"WWW-Authenticate": "Bearer", "X-Session-Invalid": "1"}

security = HTTPBearer()
router   = APIRouter()

# Keep DB_PATH for legacy references in main.py
DB_PATH = os.getenv("DATABASE_URL", "/tmp/users.db")


# ── Models ─────────────────────────────────────────────────────────────────────
class User(BaseModel):
    username:        str
    hashed_password: str

class UserIn(BaseModel):
    username: str
    password: str

class Token(BaseModel):
    access_token: str
    token_type:   str

class FirebaseAuthRequest(BaseModel):
    firebase_token: str
    is_admin:     bool = False

class ForgotPasswordRequest(BaseModel):
    username: str

class ResetPasswordRequest(BaseModel):
    username:     str
    code:         str
    new_password: str

class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password:      str


# ── Password ───────────────────────────────────────────────────────────────────
def verify_password(plain: str, hashed: str) -> bool:
    return pwd_context.verify(plain, hashed)

def get_password_hash(password: str) -> str:
    return pwd_context.hash(password)


# ── JWT ────────────────────────────────────────────────────────────────────────
def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    to_encode = data.copy()
    expire    = datetime.utcnow() + (
        expires_delta or timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    to_encode.update({"exp": expire, "iat": datetime.utcnow()})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def renewed_token(token: str) -> Optional[str]:
    """A fresh token for `token` if it's valid but older than
    TOKEN_RENEW_AFTER, else None. Tokens from before `iat` was added count as
    old."""
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except JWTError:
        return None
    username = payload.get("sub")
    if not username:
        return None
    iat = payload.get("iat")
    if iat is not None and datetime.utcnow() - datetime.utcfromtimestamp(iat) < TOKEN_RENEW_AFTER:
        return None
    return create_access_token(data={"sub": username})


# ── DB wrappers ────────────────────────────────────────────────────────────────
def get_user_from_db(username: str) -> Optional[User]:
    row = get_user(username)
    if row:
        return User(username=row["username"], hashed_password=row["hashed_password"])
    return None

def create_user_in_db(username: str, hashed_password: str):
    create_user(username, hashed_password)

def user_exists_in_db(username: str) -> bool:
    return user_exists(username)


# ── Auth dependency ────────────────────────────────────────────────────────────
def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security),
) -> User:
    exc = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers=SESSION_INVALID_HEADERS,
    )
    try:
        payload  = jwt.decode(credentials.credentials, SECRET_KEY, algorithms=[ALGORITHM])
        username = payload.get("sub")
        if not username:
            raise exc
    except JWTError as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid token: {e}",
            headers=SESSION_INVALID_HEADERS,
        )
    user = get_user_from_db(username)
    if not user:
        raise exc
    return user


# ── Routes ─────────────────────────────────────────────────────────────────────
@router.post("/register", response_model=Token)
def register(user_in: UserIn, request: Request):
    register_limiter.check(request.client.host if request.client else "unknown")
    if len(user_in.password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters.")
    try:
        if user_exists_in_db(user_in.username):
            raise HTTPException(status_code=400, detail="Username already registered")
        hashed = get_password_hash(user_in.password)
        create_user_in_db(user_in.username, hashed)
        token = create_access_token(data={"sub": user_in.username})
        return {"access_token": token, "token_type": "bearer", "is_admin": False}
    except HTTPException:
        raise
    except Exception:
        logger.exception(f"Register error for {user_in.username}")
        raise HTTPException(status_code=500, detail="Registration failed. Please try again.")


@router.post("/login", response_model=Token)
def login(user_in: UserIn):
    login_limiter.check(user_in.username.lower())
    try:
        user = get_user_from_db(user_in.username)
        if not user or not verify_password(user_in.password, user.hashed_password):
            raise HTTPException(status_code=401, detail="Incorrect username or password")
        login_limiter.reset(user_in.username.lower())
        token    = create_access_token(data={"sub": user.username})
        is_admin = db_is_admin(user.username)
        return {"access_token": token, "token_type": "bearer", "is_admin": is_admin}
    except HTTPException:
        raise
    except Exception:
        logger.exception(f"Login error for {user_in.username}")
        raise HTTPException(status_code=500, detail="Login failed. Please try again.")


@router.post("/auth/forgot-password")
def forgot_password(req: ForgotPasswordRequest):
    """
    Always returns the same generic response regardless of whether the
    account exists — a distinguishable response here would let anyone probe
    which emails are registered (user enumeration).
    """
    import secrets
    import hashlib
    from datetime import datetime, timedelta

    forgot_password_limiter.check(req.username.lower())

    if user_exists_in_db(req.username):
        code = f"{secrets.randbelow(1_000_000):06d}"
        code_hash = hashlib.sha256(code.encode()).hexdigest()
        expires_at = datetime.utcnow() + timedelta(minutes=15)
        db.create_password_reset(req.username, code_hash, expires_at)
        try:
            from email_service import send_password_reset_email
            send_password_reset_email(req.username, code, expiry_minutes=15)
        except Exception:
            # The code is already stored — a delivery failure shouldn't
            # surface as an enumeration signal, and the user can retry.
            logger.exception(f"Password reset email failed for {req.username}")

    return {"ok": True}


@router.post("/auth/reset-password")
def reset_password(req: ResetPasswordRequest):
    import hashlib
    from datetime import datetime

    reset_password_limiter.check(req.username.lower())

    if len(req.new_password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters.")

    code_hash = hashlib.sha256(req.code.encode()).hexdigest()
    row = db.get_valid_password_reset(req.username, code_hash, datetime.utcnow())
    if not row:
        raise HTTPException(status_code=400, detail="Invalid or expired code.")

    # The app signs in with Firebase, so the new password has to be set
    # there first. If that fails, change nothing and let them retry with
    # the same code.
    _sync_firebase_password(req.username, req.new_password, email_verified=True)
    db.set_password(req.username, get_password_hash(req.new_password))
    db.mark_password_reset_used(row["id"])
    reset_password_limiter.reset(req.username.lower())
    return {"ok": True}


@router.post("/auth/change-password")
def change_password(req: ChangePasswordRequest, user: User = Depends(get_current_user)):
    """
    For a logged-in user who knows their current password — distinct from
    /auth/reset-password, which is for a logged-out user proving identity
    via an emailed code instead.
    """
    change_password_limiter.check(user.username.lower())

    if len(req.new_password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters.")
    # Accounts made by Firebase sign-in (/auth/firebase) store a random hash
    # here, and the password people actually know is their Firebase one, so
    # check that too before refusing.
    if not (verify_password(req.current_password, user.hashed_password)
            or firebase_password_ok(user.username, req.current_password)):
        raise HTTPException(status_code=401, detail="Current password is incorrect.")

    _sync_firebase_password(user.username, req.new_password)
    db.set_password(user.username, get_password_hash(req.new_password))
    change_password_limiter.reset(user.username.lower())
    return {"ok": True}


# Firebase web app "Velau Web" (project velau-87edd). Public by design: it
# identifies the project, and access is controlled by Firebase Auth.
FIREBASE_WEB_API_KEY = os.getenv("FIREBASE_WEB_API_KEY", "AIzaSyBfKoms2ZKTmlDEnjZTVaqw6xsUz_VzMo8")


def firebase_password_ok(email: str, password: str) -> bool:
    """True if this is the account's Firebase password (what the app signs in
    with). False for a wrong password, a Google-only account with no
    password, or if Firebase can't be reached."""
    import requests
    try:
        r = requests.post(
            "https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword",
            params={"key": FIREBASE_WEB_API_KEY},
            json={"email": email, "password": password, "returnSecureToken": False},
            timeout=10,
        )
        body = r.json()
    except Exception as e:
        logger.warning(f"Firebase password check failed for {email}: {e}")
        return False
    return r.ok and str(body.get("email", "")).lower() == email.lower()


def set_firebase_password(email: str, password: str, email_verified: bool = False):
    """Set the Firebase password the app signs in with, creating the Firebase
    account if this user never had one. Raises on failure."""
    from firebase_admin import auth as fb_auth
    _get_firebase_app()
    try:
        fb_user = fb_auth.get_user_by_email(email)
        fb_auth.update_user(fb_user.uid, password=password)
    except fb_auth.UserNotFoundError:
        fb_auth.create_user(email=email, password=password, email_verified=email_verified)


def _sync_firebase_password(email: str, password: str, email_verified: bool = False):
    """Password reset and change used to update only our database while the
    app signs in with Firebase, so the new password never worked. Now both
    change together, Firebase first."""
    try:
        set_firebase_password(email, password, email_verified)
    except Exception as e:
        logger.error(f"Firebase password update failed for {email}: {e}")
        raise HTTPException(status_code=503, detail="We couldn't update your password right now. "
                                                    "Please try again in a moment.")


def _get_firebase_app():
    """Lazily initialise Firebase Admin SDK (once per process)."""
    import firebase_admin
    from firebase_admin import credentials as fb_creds
    if not firebase_admin._apps:
        sa_json = os.getenv("FIREBASE_SERVICE_ACCOUNT_JSON", "")
        if sa_json:
            import json as _json
            cred = fb_creds.Certificate(_json.loads(sa_json))
        else:
            cred = fb_creds.ApplicationDefault()
        firebase_admin.initialize_app(cred)
    return firebase_admin.get_app()


# A sign-in older than this doesn't count as "just confirmed it's you".
RECENT_SIGNIN_SECONDS = 5 * 60


def verify_recent_signin(firebase_token: str, username: str) -> None:
    """Step-up check for sensitive actions (account deletion): the user must
    have signed in to Firebase again within the last few minutes, as the
    same account. Raises 403 otherwise. 403, not 401, so the app doesn't
    treat it as an expired session."""
    import time
    from firebase_admin import auth as fb_auth
    denied = HTTPException(
        status_code=403,
        detail="Please confirm it's you by signing in again.",
        headers={"X-Reauth-Required": "1"},
    )
    if not firebase_token:
        raise denied
    try:
        _get_firebase_app()
        decoded = fb_auth.verify_id_token(firebase_token)
    except Exception:
        raise denied
    email = (decoded.get("email") or "").strip().lower()
    if email != username.strip().lower():
        raise denied
    auth_time = int(decoded.get("auth_time") or 0)
    if time.time() - auth_time > RECENT_SIGNIN_SECONDS:
        raise denied


@router.post("/auth/firebase", response_model=Token)
def auth_firebase(req: FirebaseAuthRequest):
    """
    Verify a Firebase ID token and return a backend JWT.
    Creates the backend user on first login — no password sync needed.
    """
    import secrets
    from firebase_admin import auth as fb_auth
    try:
        _get_firebase_app()
        decoded = fb_auth.verify_id_token(req.firebase_token)
        email = decoded.get("email", "")
        if not email:
            raise HTTPException(status_code=400, detail="No email on Firebase account")

        # Create backend user on first login (random password — never used for login)
        if not user_exists_in_db(email):
            create_user_in_db(email, get_password_hash(secrets.token_hex(32)))

        token    = create_access_token(data={"sub": email})
        is_admin = db_is_admin(email)
        return {"access_token": token, "token_type": "bearer", "is_admin": is_admin}
    except HTTPException:
        raise
    except Exception:
        logger.exception("Firebase auth error")
        raise HTTPException(status_code=500, detail="Sign-in failed. Please try again.")