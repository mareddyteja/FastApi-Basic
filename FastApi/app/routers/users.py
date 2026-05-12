from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import asc, desc
from sqlalchemy.orm import Session

from app.auth import get_current_user, hash_password
from app.database import get_db
from app.logger import get_logger
from app.models import User
from app.schemas import (
    PaginationParams,
    UserCreate,
    UserFilterParams,
    UserResponse,
    UserUpdate,
    PaginatedUsersResponse,
    make_page_meta,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/users", tags=["Users"])


# ──────────────────────────────────────────────────────────────────────────────
# Helper
# ──────────────────────────────────────────────────────────────────────────────

def _get_user_or_404(user_id: int, db: Session) -> User:
    logger.debug(f"Fetching user  id={user_id}")
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        logger.warning(f"User not found  id={user_id}")
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "message": f"User with id={user_id} was not found.",
                "details": [
                    {"field": "user_id", "message": f"No user exists with id={user_id}."}
                ],
            },
        )
    return user


# Map sort_by field name → User column
_USER_SORT_COLUMNS = {
    "id":         User.id,
    "name":       User.name,
    "email":      User.email,
    "is_active":  User.is_active,
    "created_at": User.created_at,
}


def _apply_user_filters(query, filters: UserFilterParams):
    """Apply all active UserFilterParams to a SQLAlchemy query and return it."""
    if filters.name:
        query = query.filter(User.name.ilike(f"%{filters.name}%"))
    if filters.email:
        query = query.filter(User.email.ilike(f"%{filters.email}%"))
    if filters.is_active is not None:
        query = query.filter(User.is_active == filters.is_active)
    if filters.created_after:
        query = query.filter(User.created_at >= filters.created_after)
    if filters.created_before:
        query = query.filter(User.created_at <= filters.created_before)

    col = _USER_SORT_COLUMNS.get(filters.sort_by, User.id)
    query = query.order_by(desc(col) if filters.sort_order == "desc" else asc(col))
    return query


# ──────────────────────────────────────────────────────────────────────────────
# Endpoints
# ──────────────────────────────────────────────────────────────────────────────

@router.post(
    "/",
    response_model=UserResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new user",
    responses={
        409: {"description": "Email already registered"},
        422: {"description": "Validation error in request body"},
    },
)
def create_user(
    payload: UserCreate,
    db: Session = Depends(get_db),
):
    """Register a new user. The password is bcrypt-hashed before storage."""
    logger.info(f"Create user request  email={payload.email!r}")

    existing = db.query(User).filter(User.email == payload.email).first()
    if existing:
        logger.warning(f"Create user failed — email already exists  email={payload.email!r}")
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": f"An account with email '{payload.email}' already exists.",
                "details": [
                    {
                        "field": "email",
                        "message": (
                            f"'{payload.email}' is already registered. "
                            "Please use a different email address or log in."
                        ),
                    }
                ],
            },
        )

    data = payload.model_dump(exclude={"password"})
    user = User(**data, hashed_password=hash_password(payload.password))
    db.add(user)
    db.commit()
    db.refresh(user)

    logger.info(f"User created  id={user.id}  email={user.email!r}")
    return user


@router.get(
    "/",
    response_model=PaginatedUsersResponse,
    summary="List users  🔒 requires JWT (user token)",
    description=(
        "Returns a paginated, filterable list of users.\n\n"
        "**Filter params:** `name`, `email`, `is_active`, `created_after`, `created_before`\n\n"
        "**Sort params:** `sort_by` (id|name|email|is_active|created_at), `sort_order` (asc|desc)\n\n"
        "**Pagination:** `page` (default 1), `page_size` (default 50, max 200)"
    ),
    responses={
        401: {"description": "Missing or invalid bearer token"},
    },
)
def list_users(
    pagination: PaginationParams = Depends(),
    filters: UserFilterParams = Depends(),
    db: Session = Depends(get_db),
    _user: User = Depends(get_current_user),
):
    """
    Return a paginated, filtered list of users.
    **Requires a valid user Bearer token.**
    """
    logger.debug(
        f"List users  page={pagination.page}  page_size={pagination.page_size}"
        f"  filters=(name={filters.name!r}, email={filters.email!r},"
        f" is_active={filters.is_active}, sort={filters.sort_by}:{filters.sort_order})"
        f"  requested_by={_user.email!r}"
    )

    base_query = _apply_user_filters(db.query(User), filters)

    # Count total matching records (without pagination)
    total = base_query.count()

    # Fetch the current page
    users = base_query.offset(pagination.skip).limit(pagination.limit).all()

    logger.info(
        f"List users  total={total}  returned={len(users)}"
        f"  page={pagination.page}/{max(1,(total+pagination.page_size-1)//pagination.page_size)}"
    )

    return PaginatedUsersResponse(
        meta=make_page_meta(total, pagination),
        items=users,
    )


@router.get(
    "/{user_id}",
    response_model=UserResponse,
    summary="Get a user by ID",
    responses={
        404: {"description": "User not found"},
    },
)
def get_user(user_id: int, db: Session = Depends(get_db)):
    """Fetch a single user by their primary key."""
    logger.info(f"Get user  id={user_id}")
    user = _get_user_or_404(user_id, db)
    logger.debug(f"Found user  id={user.id}  email={user.email!r}")
    return user


@router.put(
    "/{user_id}",
    response_model=UserResponse,
    summary="Update a user",
    responses={
        404: {"description": "User not found"},
        422: {"description": "Validation error in request body"},
    },
)
def update_user(
    user_id: int,
    payload: UserUpdate,
    db: Session = Depends(get_db),
):
    """Update one or more fields of an existing user."""
    logger.info(f"Update user  id={user_id}")
    user = _get_user_or_404(user_id, db)
    updates = payload.model_dump(exclude_unset=True)
    logger.debug(f"Applying updates to user id={user_id}: fields={list(updates.keys())}")
    for field, value in updates.items():
        setattr(user, field, value)
    db.commit()
    db.refresh(user)
    logger.info(f"User updated  id={user.id}  email={user.email!r}")
    return user


@router.delete(
    "/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a user",
    responses={
        404: {"description": "User not found"},
    },
)
def delete_user(user_id: int, db: Session = Depends(get_db)):
    """Permanently remove a user from the database."""
    logger.info(f"Delete user  id={user_id}")
    user = _get_user_or_404(user_id, db)
    email = user.email
    db.delete(user)
    db.commit()
    logger.info(f"User deleted  id={user_id}  email={email!r}")
