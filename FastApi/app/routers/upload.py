import io
import re
from pathlib import Path
from typing import List, Optional

import pandas as pd
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, status
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import UploadedRecord
from app.schemas import (
    FileUploadResponse,
    PaginationParams,
    RowValidationError,
    UploadedRecordResponse,
    UploadRowSchema,
)

router = APIRouter(prefix="/upload", tags=["File Upload"])

ALLOWED_EXTENSIONS = {".csv", ".xlsx", ".xls"}
MAX_FILE_SIZE_MB = 10
# Columns the file MUST contain (case-insensitive match attempted below).
REQUIRED_COLUMNS = {"name", "email", "department", "salary", "hire_date"}
# Unsafe filename characters
_UNSAFE_FILENAME_RE = re.compile(r"[^\w\s.\-]")


# ── Helpers ────────────────────────────────────────────────────────────────────

def _ensure_upload_dir() -> Path:
    path = Path(settings.UPLOAD_DIR)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _read_file(filename: str, content: bytes) -> pd.DataFrame:
    """Parse CSV or Excel bytes into a DataFrame."""
    ext = Path(filename).suffix.lower()
    if ext == ".csv":
        return pd.read_csv(io.BytesIO(content))
    elif ext in {".xlsx", ".xls"}:
        return pd.read_excel(io.BytesIO(content))
    raise ValueError(f"Unsupported file type: {ext}")


def _validate_filename(filename: str) -> None:
    """Reject filenames with path separators or dangerous characters."""
    if not filename:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Filename must not be empty.")
    if "/" in filename or "\\" in filename:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Filename must not contain path separators.")
    if _UNSAFE_FILENAME_RE.search(Path(filename).stem):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Filename contains invalid characters. Use only letters, digits, underscores, hyphens and dots.",
        )
    if len(filename) > 255:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Filename is too long (max 255 characters).")


def _check_required_columns(df: pd.DataFrame) -> None:
    """Raise 422 if any required column is missing from the DataFrame."""
    # Normalise to lowercase for comparison
    present = {c.strip().lower() for c in df.columns}
    missing = REQUIRED_COLUMNS - present
    if missing:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"File is missing required column(s): {', '.join(sorted(missing))}. "
            f"Expected: {', '.join(sorted(REQUIRED_COLUMNS))}.",
        )
    # Rename columns to lowercase so the rest of the code works uniformly
    df.rename(columns={c: c.strip().lower() for c in df.columns}, inplace=True)


# Columns persisted — must match UploadedRecord model and UploadRowSchema.
RECORD_COLUMNS = ["name", "email", "department", "salary", "hire_date"]


def _validate_row(row: pd.Series, row_number: int) -> tuple[Optional[dict], Optional[RowValidationError]]:
    """
    Validate a single DataFrame row with Pydantic.
    Returns (record_dict, None) on success or (None, RowValidationError) on failure.
    """
    raw = {col: (row[col] if col in row.index and pd.notna(row[col]) else None)
           for col in RECORD_COLUMNS}
    try:
        validated = UploadRowSchema(**raw)
        return {
            "source_file": None,           # filled in by caller
            "name": validated.name,
            "email": validated.email,
            "department": validated.department,
            "salary": str(validated.salary),
            "hire_date": validated.hire_date,
        }, None
    except ValidationError as exc:
        messages = [f"{e['loc'][-1]}: {e['msg'].replace('Value error, ', '')}"
                    for e in exc.errors()]
        return None, RowValidationError(row_number=row_number, errors=messages)


# ── Endpoints ──────────────────────────────────────────────────────────────────

@router.post(
    "/",
    response_model=FileUploadResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Upload a CSV or Excel file and persist rows to the DB",
)
async def upload_file(
    file: UploadFile = File(..., description="CSV or Excel file (max 10 MB)"),
    db: Session = Depends(get_db),
):
    """
    Upload a **CSV** or **Excel** file.

    ### Validation layers
    1. **Filename** — no path separators or special characters, max 255 chars.
    2. **Extension** — only `.csv`, `.xlsx`, `.xls`.
    3. **File size** — max 10 MB.
    4. **Required columns** — `name`, `email`, `department`, `salary`, `hire_date` must be present.
    5. **Row-level** — each row is validated with Pydantic (email format, positive salary, valid date, etc.).
    6. **Duplicate emails** — duplicate `email` values within the file are skipped.

    Invalid rows are counted as `skipped_rows`; details appear in `validation_errors`.
    """
    # ── 1. Filename ────────────────────────────────────────────────────────────
    _validate_filename(file.filename)

    # ── 2. Extension ───────────────────────────────────────────────────────────
    ext = Path(file.filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"Unsupported file type '{ext}'. Allowed: {', '.join(sorted(ALLOWED_EXTENSIONS))}",
        )

    # ── 3. Size ────────────────────────────────────────────────────────────────
    content = await file.read()
    if not content:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Uploaded file is empty.")
    size_mb = len(content) / (1024 * 1024)
    if size_mb > MAX_FILE_SIZE_MB:
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            f"File size {size_mb:.2f} MB exceeds the {MAX_FILE_SIZE_MB} MB limit.",
        )

    # ── Save raw file to disk ──────────────────────────────────────────────────
    saved_path = _ensure_upload_dir() / file.filename
    saved_path.write_bytes(content)

    # ── Parse into DataFrame ───────────────────────────────────────────────────
    try:
        df = _read_file(file.filename, content)
    except Exception as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"Could not parse file: {exc}")

    if df.empty:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The uploaded file contains no data rows.")

    # ── 4. Required columns ────────────────────────────────────────────────────
    _check_required_columns(df)          # also lowercases column names in-place

    # ── 5 & 6. Row-level validation + duplicate email guard ───────────────────
    total_rows = len(df)
    imported, skipped = 0, 0
    records: List[UploadedRecord] = []
    validation_errors: List[RowValidationError] = []
    seen_emails: set = set()

    for i, (_, row) in enumerate(df.iterrows(), start=1):
        rec_dict, row_error = _validate_row(row, row_number=i)

        if row_error:
            validation_errors.append(row_error)
            skipped += 1
            continue

        # Duplicate-email check (within this upload batch)
        if rec_dict["email"] in seen_emails:
            validation_errors.append(RowValidationError(
                row_number=i,
                errors=[f"email: duplicate value '{rec_dict['email']}' already seen in this file."],
            ))
            skipped += 1
            continue

        seen_emails.add(rec_dict["email"])
        rec_dict["source_file"] = file.filename
        record = UploadedRecord(**rec_dict)
        db.add(record)
        records.append(record)
        imported += 1

    if imported == 0:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "No valid rows found. All rows failed validation. Check 'validation_errors' for details.",
        )

    db.commit()
    for r in records:
        db.refresh(r)

    return FileUploadResponse(
        filename=file.filename,
        total_rows=total_rows,
        imported_rows=imported,
        skipped_rows=skipped,
        message=f"Imported {imported} of {total_rows} rows. {skipped} row(s) skipped.",
        validation_errors=validation_errors,
        records=[UploadedRecordResponse.model_validate(r) for r in records],
    )


@router.get(
    "/records",
    response_model=List[UploadedRecordResponse],
    summary="List all uploaded records",
)
def list_uploaded_records(
    pagination: PaginationParams = Depends(),
    source_file: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """Return imported records, optionally filtered by the source filename."""
    query = db.query(UploadedRecord)
    if source_file:
        query = query.filter(UploadedRecord.source_file == source_file)
    return query.offset(pagination.skip).limit(pagination.limit).all()


@router.delete(
    "/records/{record_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete an uploaded record",
)
def delete_record(record_id: int, db: Session = Depends(get_db)):
    record = db.query(UploadedRecord).filter(UploadedRecord.id == record_id).first()
    if not record:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            f"Record id={record_id} not found.",
        )
    db.delete(record)
    db.commit()
