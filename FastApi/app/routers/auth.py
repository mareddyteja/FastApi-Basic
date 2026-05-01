from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.auth import create_access_token, verify_password
from app.config import settings
from app.database import get_db
from app.models import AdminUser, User

router = APIRouter(prefix="/auth", tags=["Auth"])


# ── Response schema ────────────────────────────────────────────────────────────

class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in_minutes: int
    account_type: str   # "user" or "admin"


# ── Endpoints ──────────────────────────────────────────────────────────────────

@router.post(
    "/login",
    response_model=TokenResponse,
    summary="Obtain a JWT access token",
    description=(
        "Send **email + password** (for regular users) or "
        "**username + password** (for admin) as form data to receive a Bearer token.\n\n"
        "Use that token in the `Authorization` header on protected endpoints."
    ),
)
def login(
    form: OAuth2PasswordRequestForm = Depends(),
    db: Session = Depends(get_db),
):
    """
    Authentication lookup order:
    1. Check the `users` table — `username` field is treated as the user's **email**.
    2. If not found, check `admin_users` table — `username` matches the admin username.
    """
    # ── 1. Try regular user (email-based login) ────────────────────────────────
    user = db.query(User).filter(User.email == form.username).first()
    if user and verify_password(form.password, user.hashed_password):
        if not user.is_active:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="User account is disabled.",
            )
        token = create_access_token(
            subject=user.email,
            token_type="user",
            expires_delta=timedelta(minutes=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES),
        )
        return TokenResponse(
            access_token=token,
            expires_in_minutes=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES,
            account_type="user",
        )

    # ── 2. Try admin (username-based login) ────────────────────────────────────
    admin = db.query(AdminUser).filter(AdminUser.username == form.username).first()
    if admin and verify_password(form.password, admin.hashed_password):
        if not admin.is_active:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Admin account is disabled.",
            )
        token = create_access_token(
            subject=admin.username,
            token_type="admin",
            expires_delta=timedelta(minutes=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES),
        )
        return TokenResponse(
            access_token=token,
            expires_in_minutes=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES,
            account_type="admin",
        )

    # ── 3. Nothing matched ─────────────────────────────────────────────────────
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Incorrect email/username or password.",
        headers={"WWW-Authenticate": "Bearer"},
    )
