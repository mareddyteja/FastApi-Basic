"""
JWT utilities and FastAPI security dependencies.

Flow (regular user):
  1. User registers via POST /api/v1/users/  (email + password)
  2. User POSTs email + password to POST /api/v1/auth/login → receives access token.
  3. Client sends  Authorization: Bearer <token>  on protected endpoints.

Flow (admin):
  Admin credentials are seeded from config/.env on first startup.
  Admin logs in the same way using their username + password.
"""

from datetime import datetime, timedelta
from typing import Optional, Union

from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from passlib.context import CryptContext
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.logger import get_logger
from app.models import AdminUser, User

logger = get_logger(__name__)

# ── Password hashing ───────────────────────────────────────────────────────────
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

# ── OAuth2 scheme — tells Swagger to show the lock icon ──────────────────────
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/login")


# ──────────────────────────────────────────────────────────────────────────────
# Password helpers
# ──────────────────────────────────────────────────────────────────────────────

def hash_password(plain: str) -> str:
    logger.debug("Hashing a new password")
    return pwd_context.hash(plain)


def verify_password(plain: str, hashed: str) -> bool:
    result = pwd_context.verify(plain, hashed)
    logger.debug(f"Password verification result: {'match' if result else 'mismatch'}")
    return result


# ──────────────────────────────────────────────────────────────────────────────
# Token helpers
# ──────────────────────────────────────────────────────────────────────────────

def create_access_token(
    subject: str,
    token_type: str = "user",          # "user" | "admin"
    expires_delta: Optional[timedelta] = None,
) -> str:
    """
    Encode a JWT.
    - ``sub``  — email (users) or username (admins)
    - ``type`` — distinguishes user tokens from admin tokens
    """
    expire = datetime.utcnow() + (
        expires_delta or timedelta(minutes=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    payload = {"sub": subject, "type": token_type, "exp": expire}
    token = jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)
    logger.info(
        f"Access token created  subject={subject!r}  type={token_type}"
        f"  expires_at={expire.strftime('%Y-%m-%d %H:%M:%S UTC')}"
    )
    return token


def _decode_token(token: str) -> dict:
    """Decode and return the JWT payload, raising 401 on any failure."""
    try:
        payload = jwt.decode(
            token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM]
        )
        logger.debug(
            f"Token decoded OK  sub={payload.get('sub')!r}  type={payload.get('type')}"
        )
        return payload
    except JWTError as exc:
        logger.warning(f"JWT decode failed: {exc}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials.",
            headers={"WWW-Authenticate": "Bearer"},
        )


# ──────────────────────────────────────────────────────────────────────────────
# Dependency: resolve a regular-user token → User row
# ──────────────────────────────────────────────────────────────────────────────

def get_current_user(
    token: str = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
) -> User:
    """FastAPI dependency: verifies a user Bearer token and returns the User."""
    payload = _decode_token(token)
    if payload.get("type") != "user":
        logger.warning(
            f"Token rejected: expected type='user', got type={payload.get('type')!r}"
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token is not a user token.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    email: str = payload.get("sub")
    user = db.query(User).filter(User.email == email).first()
    if user is None:
        logger.warning(f"User not found for token subject: {email!r}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found or inactive.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not user.is_active:
        logger.warning(f"Inactive user attempted access: {email!r}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found or inactive.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    logger.debug(f"Authenticated user: {email!r}  id={user.id}")
    return user


# ──────────────────────────────────────────────────────────────────────────────
# Dependency: resolve an admin token → AdminUser row
# ──────────────────────────────────────────────────────────────────────────────

def get_current_admin(
    token: str = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
) -> AdminUser:
    """FastAPI dependency: verifies an admin Bearer token and returns the AdminUser."""
    payload = _decode_token(token)
    if payload.get("type") != "admin":
        logger.warning(
            f"Token rejected: expected type='admin', got type={payload.get('type')!r}"
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token is not an admin token.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    username: str = payload.get("sub")
    admin = db.query(AdminUser).filter(AdminUser.username == username).first()
    if admin is None:
        logger.warning(f"Admin not found for token subject: {username!r}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Admin not found or inactive.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not admin.is_active:
        logger.warning(f"Inactive admin attempted access: {username!r}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Admin not found or inactive.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    logger.debug(f"Authenticated admin: {username!r}  id={admin.id}")
    return admin


# ──────────────────────────────────────────────────────────────────────────────
# Seed: create the default admin on first startup if not present
# ──────────────────────────────────────────────────────────────────────────────

def seed_admin(db: Session) -> None:
    """Insert the default admin account if the table is empty."""
    count = db.query(AdminUser).count()
    if count == 0:
        logger.info(
            f"No admin found — seeding default admin: username={settings.ADMIN_USERNAME!r}"
        )
        admin = AdminUser(
            username=settings.ADMIN_USERNAME,
            email=settings.ADMIN_EMAIL,
            hashed_password=hash_password(settings.ADMIN_PASSWORD),
        )
        db.add(admin)
        db.commit()
        logger.info("Default admin seeded successfully")
    else:
        logger.debug(f"Admin seed skipped — {count} admin(s) already exist")
