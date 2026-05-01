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
from app.models import AdminUser, User

# ── Password hashing ───────────────────────────────────────────────────────────
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

# ── OAuth2 scheme — tells Swagger to show the lock icon ──────────────────────
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/login")


# ──────────────────────────────────────────────────────────────────────────────
# Password helpers
# ──────────────────────────────────────────────────────────────────────────────

def hash_password(plain: str) -> str:
    return pwd_context.hash(plain)


def verify_password(plain: str, hashed: str) -> bool:
    return pwd_context.verify(plain, hashed)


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
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def _decode_token(token: str) -> dict:
    """Decode and return the JWT payload, raising 401 on any failure."""
    try:
        return jwt.decode(
            token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM]
        )
    except JWTError:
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
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token is not a user token.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    email: str = payload.get("sub")
    user = db.query(User).filter(User.email == email).first()
    if user is None or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found or inactive.",
            headers={"WWW-Authenticate": "Bearer"},
        )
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
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token is not an admin token.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    username: str = payload.get("sub")
    admin = db.query(AdminUser).filter(AdminUser.username == username).first()
    if admin is None or not admin.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Admin not found or inactive.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return admin


# ──────────────────────────────────────────────────────────────────────────────
# Seed: create the default admin on first startup if not present
# ──────────────────────────────────────────────────────────────────────────────

def seed_admin(db: Session) -> None:
    """Insert the default admin account if the table is empty."""
    if db.query(AdminUser).count() == 0:
        admin = AdminUser(
            username=settings.ADMIN_USERNAME,
            email=settings.ADMIN_EMAIL,
            hashed_password=hash_password(settings.ADMIN_PASSWORD),
        )
        db.add(admin)
        db.commit()
