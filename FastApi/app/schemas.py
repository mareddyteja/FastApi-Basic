import re
from datetime import datetime
from typing import Any, Dict, Generic, List, Optional, TypeVar

from fastapi import Query
from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator

# ── Reusable regex patterns ────────────────────────────────────────────────────
_NAME_RE = re.compile(r"^[A-Za-z\s\-'\.]+$")
_PHONE_RE = re.compile(r"^\+?[\d\s\-().]{7,20}$")
_ALLOWED_UPLOAD_EXTS = {".csv", ".xlsx", ".xls"}


# ──────────────────────────────────────────────────────────────────────────────
# Standard error response envelope
# ──────────────────────────────────────────────────────────────────────────────

class ErrorDetail(BaseModel):
    """A single validation / field-level error item."""
    field: Optional[str] = Field(None, description="The field that caused the error, if applicable.")
    message: str = Field(..., description="Human-readable error description.")
    type: Optional[str] = Field(None, description="Error type code (e.g. 'value_error', 'missing').")


class ErrorResponse(BaseModel):
    """Uniform error envelope returned for every non-2xx response."""
    status: int
    error: str
    message: str
    details: List[ErrorDetail] = Field(default_factory=list)
    request_id: Optional[str] = None
    path: Optional[str] = None


# ──────────────────────────────────────────────────────────────────────────────
# Pagination & filter dependencies  (class-based so FastAPI maps query params)
# ──────────────────────────────────────────────────────────────────────────────

class PaginationParams:
    """
    Dependency that provides page-based pagination.

    Query params:  ``?page=1&page_size=50``
    Exposes:  ``.skip``, ``.limit`` for SQLAlchemy offset/limit queries.
    """
    def __init__(
        self,
        page: int = Query(1, ge=1, description="Page number (1-indexed)."),
        page_size: int = Query(50, ge=1, le=200, description="Items per page (1–200)."),
    ):
        self.page = page
        self.page_size = page_size
        self.skip = (page - 1) * page_size
        self.limit = page_size


class UserFilterParams:
    """
    Query-parameter filter set for ``GET /api/v1/users/``.

    All text filters are **partial, case-insensitive** (SQL ``ILIKE``).
    """
    def __init__(
        self,
        name: Optional[str] = Query(
            None, description="Filter by name (partial, case-insensitive)."
        ),
        email: Optional[str] = Query(
            None, description="Filter by email (partial, case-insensitive)."
        ),
        is_active: Optional[bool] = Query(
            None, description="Filter by account status (true = active, false = disabled)."
        ),
        created_after: Optional[datetime] = Query(
            None, description="Return users created **after** this ISO-8601 datetime."
        ),
        created_before: Optional[datetime] = Query(
            None, description="Return users created **before** this ISO-8601 datetime."
        ),
        sort_by: str = Query(
            "id",
            description="Field to sort by.",
            pattern="^(id|name|email|is_active|created_at)$",
        ),
        sort_order: str = Query(
            "asc",
            description="Sort direction.",
            pattern="^(asc|desc)$",
        ),
    ):
        self.name = name
        self.email = email
        self.is_active = is_active
        self.created_after = created_after
        self.created_before = created_before
        self.sort_by = sort_by
        self.sort_order = sort_order


class RecordFilterParams:
    """
    Query-parameter filter set for ``GET /api/v1/upload/records``.

    All text filters are **partial, case-insensitive** (SQL ``ILIKE``).
    ``hire_date_from`` / ``hire_date_to`` accept ``YYYY-MM-DD`` strings; because
    the column stores ISO dates as text, lexicographic comparison is correct.
    """
    def __init__(
        self,
        source_file: Optional[str] = Query(
            None, description="Exact source filename to filter by."
        ),
        name: Optional[str] = Query(
            None, description="Filter by name (partial, case-insensitive)."
        ),
        email: Optional[str] = Query(
            None, description="Filter by email (partial, case-insensitive)."
        ),
        department: Optional[str] = Query(
            None, description="Filter by department (partial, case-insensitive)."
        ),
        hire_date_from: Optional[str] = Query(
            None, description="Return records with hire_date ≥ this date (YYYY-MM-DD)."
        ),
        hire_date_to: Optional[str] = Query(
            None, description="Return records with hire_date ≤ this date (YYYY-MM-DD)."
        ),
        sort_by: str = Query(
            "id",
            description="Field to sort by.",
            pattern="^(id|name|email|department|hire_date|created_at)$",
        ),
        sort_order: str = Query(
            "asc",
            description="Sort direction.",
            pattern="^(asc|desc)$",
        ),
    ):
        self.source_file = source_file
        self.name = name
        self.email = email
        self.department = department
        self.hire_date_from = hire_date_from
        self.hire_date_to = hire_date_to
        self.sort_by = sort_by
        self.sort_order = sort_order


# ──────────────────────────────────────────────────────────────────────────────
# Paginated response envelope
# ──────────────────────────────────────────────────────────────────────────────

T = TypeVar("T")


class PageMeta(BaseModel):
    """Pagination metadata returned alongside every paginated list."""
    total: int = Field(..., description="Total number of records matching the current filters.")
    page: int = Field(..., description="Current page number (1-indexed).")
    page_size: int = Field(..., description="Maximum items per page.")
    pages: int = Field(..., description="Total number of pages.")
    has_next: bool = Field(..., description="Whether a next page exists.")
    has_prev: bool = Field(..., description="Whether a previous page exists.")


class PaginatedResponse(BaseModel, Generic[T]):
    """Generic paginated response wrapper."""
    meta: PageMeta
    items: List[T]


# Concrete aliases used as FastAPI response_model (avoids Generic subscription issues)
class PaginatedUsersResponse(PaginatedResponse["UserResponse"]):  # type: ignore[misc]
    pass


class PaginatedRecordsResponse(PaginatedResponse["UploadedRecordResponse"]):  # type: ignore[misc]
    pass


def make_page_meta(total: int, pagination: PaginationParams) -> PageMeta:
    """Build a PageMeta object from a total count and pagination params."""
    pages = max(1, (total + pagination.page_size - 1) // pagination.page_size)
    return PageMeta(
        total=total,
        page=pagination.page,
        page_size=pagination.page_size,
        pages=pages,
        has_next=pagination.page < pages,
        has_prev=pagination.page > 1,
    )


# ──────────────────────────────────────────────────────────────────────────────
# User schemas
# ──────────────────────────────────────────────────────────────────────────────

class UserCreate(BaseModel):
    """Payload to create a new user. All fields are validated before hitting the DB."""

    name: str = Field(
        ...,
        min_length=2,
        max_length=100,
        examples=["Alice Smith"],
        description="Full name — letters, spaces, hyphens, apostrophes and dots only.",
    )
    email: EmailStr = Field(
        ...,
        examples=["alice@example.com"],
        description="A valid, unique e-mail address.",
    )
    password: str = Field(
        ...,
        min_length=8,
        max_length=128,
        examples=["Secret@123"],
        description=(
            "Password (min 8 chars, at least 1 uppercase letter and 1 digit). "
            "Stored as a bcrypt hash — never returned in responses."
        ),
    )
    phone: Optional[str] = Field(
        None,
        examples=["+1-555-0100"],
        description="Optional phone number in E.164 or local format (7–20 digits).",
    )
    is_active: bool = Field(True, description="Whether the account is active.")

    @field_validator("name")
    @classmethod
    def name_must_be_letters(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Name must not be blank.")
        if not _NAME_RE.match(v):
            raise ValueError(
                "Name may only contain letters, spaces, hyphens, apostrophes and dots."
            )
        return " ".join(word.capitalize() for word in v.split())

    @field_validator("email")
    @classmethod
    def email_to_lowercase(cls, v: str) -> str:
        return v.strip().lower()

    @field_validator("password")
    @classmethod
    def password_strength(cls, v: str) -> str:
        if not any(c.isupper() for c in v):
            raise ValueError("Password must contain at least one uppercase letter.")
        if not any(c.isdigit() for c in v):
            raise ValueError("Password must contain at least one digit.")
        return v

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        v = v.strip()
        if not _PHONE_RE.match(v):
            raise ValueError(
                "Phone must be 7–20 characters and contain only digits, "
                "spaces, +, -, ( and )."
            )
        return v


class UserUpdate(BaseModel):
    """Partial update — all fields are optional; same rules apply when provided."""

    name: Optional[str] = Field(None, min_length=2, max_length=100)
    email: Optional[EmailStr] = None
    phone: Optional[str] = None
    is_active: Optional[bool] = None

    @model_validator(mode="after")
    def at_least_one_field(self) -> "UserUpdate":
        if all(v is None for v in (self.name, self.email, self.phone, self.is_active)):
            raise ValueError("At least one field must be provided for an update.")
        return self

    @field_validator("name")
    @classmethod
    def name_must_be_letters(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        v = v.strip()
        if not _NAME_RE.match(v):
            raise ValueError(
                "Name may only contain letters, spaces, hyphens, apostrophes and dots."
            )
        return " ".join(word.capitalize() for word in v.split())

    @field_validator("email")
    @classmethod
    def email_to_lowercase(cls, v: Optional[str]) -> Optional[str]:
        return v.strip().lower() if v else v

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        v = v.strip()
        if not _PHONE_RE.match(v):
            raise ValueError(
                "Phone must be 7–20 characters and contain only digits, "
                "spaces, +, -, ( and )."
            )
        return v


class UserResponse(BaseModel):
    id: int
    name: str
    email: str
    phone: Optional[str]
    is_active: bool
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


# ──────────────────────────────────────────────────────────────────────────────
# Upload / Bulk-record schemas
# ──────────────────────────────────────────────────────────────────────────────

class UploadRowSchema(BaseModel):
    """Row-level validation for each record in the uploaded CSV/Excel."""
    name: str = Field(..., min_length=2, max_length=200)
    email: EmailStr
    department: str = Field(..., min_length=1, max_length=200)
    salary: float = Field(..., gt=0, description="Must be a positive number.")
    hire_date: str = Field(..., description="Expected format: YYYY-MM-DD.")

    @field_validator("name")
    @classmethod
    def name_letters_only(cls, v: str) -> str:
        import re as _re
        v = v.strip()
        if not _re.match(r"^[A-Za-z\s\-'\.]+$", v):
            raise ValueError("Name may only contain letters, spaces, hyphens, apostrophes and dots.")
        return v

    @field_validator("email")
    @classmethod
    def email_lowercase(cls, v: str) -> str:
        return v.strip().lower()

    @field_validator("department")
    @classmethod
    def department_not_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Department must not be blank.")
        return v

    @field_validator("hire_date")
    @classmethod
    def validate_hire_date(cls, v: str) -> str:
        from datetime import date as _date
        v = str(v).strip()
        try:
            _date.fromisoformat(v)
        except ValueError:
            raise ValueError(f"hire_date '{v}' is not a valid date. Expected YYYY-MM-DD.")
        return v

    @field_validator("salary", mode="before")
    @classmethod
    def salary_must_be_numeric(cls, v) -> float:
        try:
            val = float(v)
        except (TypeError, ValueError):
            raise ValueError(f"salary '{v}' is not a valid number.")
        return val


class RowValidationError(BaseModel):
    """Details about a row that failed validation."""
    row_number: int
    errors: List[str]


class UploadedRecordResponse(BaseModel):
    id: int
    source_file: str
    name: Optional[str]
    email: Optional[str]
    department: Optional[str]
    salary: Optional[str]
    hire_date: Optional[str]
    created_at: datetime

    model_config = {"from_attributes": True}


class FileUploadResponse(BaseModel):
    filename: str
    total_rows: int = Field(..., ge=0)
    imported_rows: int = Field(..., ge=0)
    skipped_rows: int = Field(..., ge=0)
    message: str
    validation_errors: List[RowValidationError] = Field(default_factory=list)
    records: List[UploadedRecordResponse]

    @field_validator("filename")
    @classmethod
    def validate_filename_extension(cls, v: str) -> str:
        import pathlib
        ext = pathlib.Path(v).suffix.lower()
        allowed = {".csv", ".xlsx", ".xls"}
        if ext not in allowed:
            raise ValueError(
                f"Uploaded filename has unsupported extension '{ext}'. "
                f"Allowed: {', '.join(sorted(allowed))}"
            )
        return v
