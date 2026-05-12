from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.auth import create_access_token, verify_password
from app.config import settings
from app.database import get_db
from app.logger import get_logger
from app.models import AdminUser, User

logger = get_logger(__name__)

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
    responses={
        401: {"description": "Invalid credentials"},
        403: {"description": "Account disabled"},
    },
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
    logger.info(f"Login attempt  identifier={form.username!r}")

    # ── 1. Try regular user (email-based login) ────────────────────────────────
    user = db.query(User).filter(User.email == form.username).first()
    if user:
        if verify_password(form.password, user.hashed_password):
            if not user.is_active:
                logger.warning(
                    f"Login denied — user account is disabled  email={form.username!r}"
                )
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={
                        "message": "Your account has been disabled. Please contact support.",
                        "details": [{"field": "username", "message": "Account is inactive."}],
                    },
                )
            logger.info(
                f"Login successful  type=user  email={form.username!r}  id={user.id}"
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
        else:
            logger.warning(
                f"Login failed — wrong password for user  email={form.username!r}"
            )
    else:
        logger.debug(f"No user found with email={form.username!r}, checking admin table …")

    # ── 2. Try admin (username-based login) ────────────────────────────────────
    admin = db.query(AdminUser).filter(AdminUser.username == form.username).first()
    if admin:
        if verify_password(form.password, admin.hashed_password):
            if not admin.is_active:
                logger.warning(
                    f"Login denied — admin account is disabled  username={form.username!r}"
                )
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={
                        "message": "Admin account has been disabled. Please contact the system administrator.",
                        "details": [{"field": "username", "message": "Admin account is inactive."}],
                    },
                )
            logger.info(
                f"Login successful  type=admin  username={form.username!r}  id={admin.id}"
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
        else:
            logger.warning(
                f"Login failed — wrong password for admin  username={form.username!r}"
            )
    else:
        logger.debug(f"No admin found with username={form.username!r}")

    # ── 3. Nothing matched ─────────────────────────────────────────────────────
    logger.warning(
        f"Login failed — identifier not found in users or admins  identifier={form.username!r}"
    )
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={
            "message": "Incorrect email/username or password.",
            "details": [
                {
                    "field": "username",
                    "message": "No account found matching the provided credentials.",
                }
            ],
        },
        headers={"WWW-Authenticate": "Bearer"},
    )
