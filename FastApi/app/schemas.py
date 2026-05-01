import re
from datetime import datetime
from typing import List, Optional

from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator

# ── Reusable regex patterns ────────────────────────────────────────────────────
_NAME_RE = re.compile(r"^[A-Za-z\s\-'\.]+$")
# E.164-ish: optional +, digits, spaces, dashes, dots, parens (7–20 digits total)
_PHONE_RE = re.compile(r"^\+?[\d\s\-().]{7,20}$")
_ALLOWED_UPLOAD_EXTS = {".csv", ".xlsx", ".xls"}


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

    # ── Field validators ───────────────────────────────────────────────────────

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
# Pagination query params schema  (used as a Depends)
# ──────────────────────────────────────────────────────────────────────────────

class PaginationParams(BaseModel):
    """Reusable pagination schema — validated query parameters."""

    skip: int = Field(0, ge=0, description="Number of records to skip (offset).")
    limit: int = Field(
        50, ge=1, le=200, description="Maximum number of records to return (1–200)."
    )


# ──────────────────────────────────────────────────────────────────────────────
# Upload / Bulk-record schemas
# ──────────────────────────────────────────────────────────────────────────────

class UploadRowSchema(BaseModel):
    """
    Row-level validation for each record in the uploaded CSV/Excel.
    Applied before the row is written to the DB.
    """
    name: str = Field(..., min_length=2, max_length=200)
    email: EmailStr
    department: str = Field(..., min_length=1, max_length=200)
    salary: float = Field(..., gt=0, description="Must be a positive number.")
    hire_date: str = Field(..., description="Expected format: YYYY-MM-DD.")

    @field_validator("name")
    @classmethod
    def name_letters_only(cls, v: str) -> str:
        import re
        v = v.strip()
        if not re.match(r"^[A-Za-z\s\-'\.]+$", v):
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
    validation_errors: List[RowValidationError] = Field(
        default_factory=list,
        description="Per-row validation failures for skipped rows.",
    )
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
