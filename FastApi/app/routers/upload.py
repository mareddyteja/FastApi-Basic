"""
upload.py — file upload router with large-file optimisations.

Key design decisions
────────────────────
1. File is **streamed to disk in 1 MB chunks** so the request body never fully
   occupies RAM.  The size limit is enforced mid-stream; the partial file is
   deleted if the limit is exceeded.

2. CSV rows are read with ``pd.read_csv(chunksize=BATCH_SIZE)`` so only
   BATCH_SIZE rows are in RAM at a time.

3. Excel (.xlsx) is iterated row-by-row via ``openpyxl`` in ``read_only`` mode
   which avoids loading the whole workbook.  (.xls via xlrd has no streaming
   API — it is still loaded fully but a warning is emitted.)

4. Valid records are flushed to the DB with ``bulk_insert_mappings`` and
   committed every BATCH_SIZE rows so the DB session never accumulates a
   huge pending state.

5. Validation-error reporting is capped at MAX_VALIDATION_ERRORS_REPORTED to
   avoid building a huge list in RAM for very bad files.
"""

import re
from itertools import islice
from pathlib import Path
from typing import Dict, Generator, Iterator, List, Optional, Tuple

import pandas as pd
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, status
from pydantic import ValidationError
from sqlalchemy import asc, desc
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.logger import get_logger
from app.models import UploadedRecord
from app.schemas import (
    FileUploadResponse,
    PaginationParams,
    PaginatedRecordsResponse,
    RecordFilterParams,
    RowValidationError,
    UploadedRecordResponse,
    UploadRowSchema,
    make_page_meta,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/upload", tags=["File Upload"])

# ── Tuneable constants ─────────────────────────────────────────────────────────
ALLOWED_EXTENSIONS = {".csv", ".xlsx", ".xls"}
MAX_FILE_SIZE_MB = 10
MAX_FILE_SIZE_BYTES = MAX_FILE_SIZE_MB * 1024 * 1024
STREAM_CHUNK_BYTES = 1 * 1024 * 1024          # 1 MB read chunks while streaming to disk
BATCH_SIZE = 500                               # rows per DB bulk-insert + commit
MAX_VALIDATION_ERRORS_REPORTED = 100          # cap in-memory error list

REQUIRED_COLUMNS = {"name", "email", "department", "salary", "hire_date"}
RECORD_COLUMNS = ["name", "email", "department", "salary", "hire_date"]

_UNSAFE_FILENAME_RE = re.compile(r"[^\w\s.\-]")


# ── Filename / extension guard ─────────────────────────────────────────────────

def _ensure_upload_dir() -> Path:
    path = Path(settings.UPLOAD_DIR)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _validate_filename(filename: str) -> None:
    """Reject filenames with path separators or dangerous characters."""
    logger.debug(f"Validating filename: {filename!r}")
    if not filename:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "message": "Filename must not be empty.",
                "details": [{"field": "file", "message": "A non-empty filename is required."}],
            },
        )
    if "/" in filename or "\\" in filename:
        logger.warning(f"Filename rejected — contains path separator: {filename!r}")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "message": "Filename contains invalid path separators.",
                "details": [
                    {
                        "field": "file",
                        "message": (
                            f"Filename '{filename}' must not contain '/' or '\\'. "
                            "Please upload the file directly without directory paths."
                        ),
                    }
                ],
            },
        )
    if _UNSAFE_FILENAME_RE.search(Path(filename).stem):
        logger.warning(f"Filename rejected — invalid characters: {filename!r}")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "message": "Filename contains invalid characters.",
                "details": [
                    {
                        "field": "file",
                        "message": (
                            f"Filename '{filename}' contains special characters. "
                            "Use only letters, digits, underscores, hyphens and dots."
                        ),
                    }
                ],
            },
        )
    if len(filename) > 255:
        logger.warning(f"Filename rejected — too long ({len(filename)} chars): {filename!r}")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "message": "Filename is too long.",
                "details": [
                    {
                        "field": "file",
                        "message": f"Filename must be 255 characters or fewer (got {len(filename)}).",
                    }
                ],
            },
        )


def _check_required_columns(columns: List[str], filename: str) -> List[str]:
    """
    Validate that all required columns are present (case-insensitive).
    Returns the normalised (lowercased) column list.
    Raises HTTPException 422 if any required column is missing.
    """
    present = {c.strip().lower() for c in columns}
    missing = REQUIRED_COLUMNS - present
    if missing:
        logger.warning(
            f"Missing required columns: {sorted(missing)}  present={sorted(present)}"
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "message": f"The uploaded file is missing {len(missing)} required column(s).",
                "details": [
                    {
                        "field": col,
                        "message": (
                            f"Column '{col}' is required but was not found in '{filename}'. "
                            f"Present columns: {', '.join(sorted(present))}."
                        ),
                    }
                    for col in sorted(missing)
                ],
            },
        )
    logger.debug(f"Column validation passed  columns={sorted(present)}")
    return [c.strip().lower() for c in columns]


# ── Streaming file save ────────────────────────────────────────────────────────

async def _stream_to_disk(file: UploadFile, dest: Path) -> int:
    """
    Stream the upload to *dest* in STREAM_CHUNK_BYTES chunks.
    Returns the total number of bytes written.
    Raises HTTPException 413 / 400 if the size limit is exceeded or the file
    is empty.  The partial file is removed on any error.
    """
    logger.debug(f"Streaming upload to disk  dest={dest}")
    total_bytes = 0
    try:
        with dest.open("wb") as fh:
            while True:
                chunk = await file.read(STREAM_CHUNK_BYTES)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > MAX_FILE_SIZE_BYTES:
                    fh.close()
                    dest.unlink(missing_ok=True)
                    size_so_far_mb = total_bytes / (1024 * 1024)
                    logger.warning(
                        f"Upload aborted mid-stream — size exceeded  "
                        f"limit={MAX_FILE_SIZE_MB} MB  received≥{size_so_far_mb:.2f} MB"
                    )
                    raise HTTPException(
                        status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        detail={
                            "message": f"File '{file.filename}' is too large.",
                            "details": [
                                {
                                    "field": "file",
                                    "message": (
                                        f"Upload exceeds the {MAX_FILE_SIZE_MB} MB limit "
                                        f"(received at least {size_so_far_mb:.2f} MB). "
                                        "Please reduce the file size and retry."
                                    ),
                                }
                            ],
                        },
                    )
                fh.write(chunk)
    except HTTPException:
        raise
    except Exception as exc:
        dest.unlink(missing_ok=True)
        logger.error(f"Error writing upload to disk: {exc}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "message": "Failed to save uploaded file to disk.",
                "details": [{"field": "file", "message": str(exc)}],
            },
        )

    if total_bytes == 0:
        dest.unlink(missing_ok=True)
        logger.warning(f"Rejected file — empty upload  filename={file.filename!r}")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "message": "The uploaded file is empty.",
                "details": [{"field": "file", "message": "Please upload a non-empty file."}],
            },
        )

    logger.debug(f"Upload streamed to disk  bytes={total_bytes}  path={dest}")
    return total_bytes


# ── Chunked row iterators ──────────────────────────────────────────────────────

def _iter_csv_chunks(filepath: Path) -> Iterator[pd.DataFrame]:
    """
    Yield successive BATCH_SIZE-row DataFrames from a CSV file.
    Only BATCH_SIZE rows are loaded into RAM at a time.
    """
    yield from pd.read_csv(filepath, chunksize=BATCH_SIZE, dtype=str, keep_default_na=False)


def _iter_xlsx_chunks(filepath: Path) -> Iterator[pd.DataFrame]:
    """
    Iterate an .xlsx workbook in openpyxl ``read_only`` mode, yielding
    BATCH_SIZE-row DataFrames.  Never loads the full workbook into RAM.
    """
    try:
        import openpyxl
    except ImportError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "message": "Server is missing the 'openpyxl' library required for .xlsx files.",
                "details": [],
            },
        )

    wb = openpyxl.load_workbook(filepath, read_only=True, data_only=True)
    try:
        ws = wb.active
        row_iter = ws.iter_rows(values_only=True)

        # First row is the header
        headers = [str(h).strip() if h is not None else "" for h in next(row_iter, [])]
        if not headers:
            return

        batch: List[Dict] = []
        for row_values in row_iter:
            # Pad / trim row to match header length
            padded = list(row_values) + [None] * max(0, len(headers) - len(row_values))
            batch.append({headers[i]: (str(v) if v is not None else "") for i, v in enumerate(padded[:len(headers)])})
            if len(batch) >= BATCH_SIZE:
                yield pd.DataFrame(batch)
                batch = []
        if batch:
            yield pd.DataFrame(batch)
    finally:
        wb.close()


def _iter_xls_chunks(filepath: Path) -> Iterator[pd.DataFrame]:
    """
    .xls (legacy Excel) via xlrd has no streaming API — load fully and yield
    in BATCH_SIZE slices.  A warning is logged since RAM usage is proportional
    to file size.
    """
    logger.warning(
        f"Loading .xls file fully into memory (xlrd has no streaming API): {filepath.name}"
    )
    df = pd.read_excel(filepath, engine="xlrd", dtype=str)
    for start in range(0, max(len(df), 1), BATCH_SIZE):
        yield df.iloc[start: start + BATCH_SIZE]


def _get_chunk_iterator(filepath: Path, ext: str) -> Iterator[pd.DataFrame]:
    """Return the appropriate chunked iterator for the given file extension."""
    if ext == ".csv":
        return _iter_csv_chunks(filepath)
    elif ext == ".xlsx":
        return _iter_xlsx_chunks(filepath)
    elif ext == ".xls":
        return _iter_xls_chunks(filepath)
    raise ValueError(f"Unsupported file extension: {ext}")


# ── Row-level validation ───────────────────────────────────────────────────────

def _validate_row(
    row: pd.Series,
    row_number: int,
    source_file: str,
) -> Tuple[Optional[Dict], Optional[RowValidationError]]:
    """
    Validate a single row with Pydantic.
    Returns (record_dict, None) on success or (None, RowValidationError) on failure.
    """
    raw = {col: (row[col] if col in row.index and row[col] != "" else None)
           for col in RECORD_COLUMNS}
    try:
        validated = UploadRowSchema(**raw)
        return {
            "source_file": source_file,
            "name": validated.name,
            "email": validated.email,
            "department": validated.department,
            "salary": str(validated.salary),
            "hire_date": validated.hire_date,
        }, None
    except ValidationError as exc:
        messages = [
            f"{e['loc'][-1]}: {e['msg'].replace('Value error, ', '')}"
            for e in exc.errors()
        ]
        logger.debug(f"Row {row_number} validation failed: {messages}")
        return None, RowValidationError(row_number=row_number, errors=messages)


# ── Batch DB flush ─────────────────────────────────────────────────────────────

def _flush_batch(db: Session, batch: List[Dict]) -> None:
    """Bulk-insert *batch* and commit.  ORM overhead is bypassed."""
    if not batch:
        return
    db.bulk_insert_mappings(UploadedRecord, batch)
    db.commit()
    logger.debug(f"Flushed batch of {len(batch)} records to DB")


# ── Endpoints ──────────────────────────────────────────────────────────────────

@router.post(
    "/",
    response_model=FileUploadResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Upload a CSV or Excel file and persist rows to the DB",
    responses={
        400: {"description": "Bad file (empty, wrong type, bad filename)"},
        413: {"description": "File exceeds the size limit"},
        422: {"description": "Missing required columns or all rows failed validation"},
    },
)
async def upload_file(
    file: UploadFile = File(..., description="CSV or Excel file (max 10 MB)"),
    db: Session = Depends(get_db),
):
    """
    Upload a **CSV** or **Excel** file.

    ### Optimised for large files
    - The request body is **streamed to disk** in 1 MB chunks (RAM never holds
      the full file).
    - Rows are processed **BATCH_SIZE at a time**; valid records are
      bulk-inserted and committed every batch.
    - Validation-error details are capped at 100 entries in the response.

    ### Validation layers
    1. **Filename** — no path separators or special characters, max 255 chars.
    2. **Extension** — only `.csv`, `.xlsx`, `.xls`.
    3. **File size** — enforced mid-stream (default 10 MB).
    4. **Required columns** — `name`, `email`, `department`, `salary`, `hire_date`.
    5. **Row-level** — each row is validated with Pydantic.
    6. **Duplicate emails** — duplicates within the file are skipped.
    """
    logger.info(
        f"File upload started  filename={file.filename!r}  content_type={file.content_type}"
    )

    # ── 1. Filename ────────────────────────────────────────────────────────────
    _validate_filename(file.filename)

    # ── 2. Extension ───────────────────────────────────────────────────────────
    ext = Path(file.filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        logger.warning(
            f"Rejected file — unsupported extension  ext={ext!r}  filename={file.filename!r}"
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "message": f"File type '{ext}' is not supported.",
                "details": [
                    {
                        "field": "file",
                        "message": (
                            f"'{file.filename}' has extension '{ext}' which is not allowed. "
                            f"Accepted formats: {', '.join(sorted(ALLOWED_EXTENSIONS))}."
                        ),
                    }
                ],
            },
        )

    # ── 3. Stream to disk (enforces size limit mid-transfer) ───────────────────
    saved_path = _ensure_upload_dir() / file.filename
    total_bytes = await _stream_to_disk(file, saved_path)
    size_mb = total_bytes / (1024 * 1024)
    logger.info(
        f"File saved to disk  filename={file.filename!r}  size={size_mb:.3f} MB  path={saved_path}"
    )

    # ── 4. Open first chunk to validate columns ────────────────────────────────
    try:
        chunk_iter = _get_chunk_iterator(saved_path, ext)
        first_chunk = next(chunk_iter, None)
    except StopIteration:
        first_chunk = None
    except Exception as exc:
        saved_path.unlink(missing_ok=True)
        logger.error(f"Failed to open file for parsing  filename={file.filename!r}: {exc}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "message": f"Could not parse '{file.filename}'.",
                "details": [
                    {
                        "field": "file",
                        "message": f"Parser error ({ext.upper()}): {exc}",
                    }
                ],
            },
        )

    if first_chunk is None or first_chunk.empty:
        saved_path.unlink(missing_ok=True)
        logger.warning(f"Rejected file — no data rows  filename={file.filename!r}")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "message": "The uploaded file contains no data rows.",
                "details": [
                    {
                        "field": "file",
                        "message": (
                            f"'{file.filename}' was parsed successfully but contains zero data rows. "
                            "Ensure at least one data row exists below the header."
                        ),
                    }
                ],
            },
        )

    # Validate + normalise column names from the first chunk
    normalised_cols = _check_required_columns(list(first_chunk.columns), file.filename)
    first_chunk.columns = normalised_cols
    logger.info(
        f"Column validation passed  filename={file.filename!r}  columns={normalised_cols}"
    )

    # ── 5 & 6. Stream + validate rows, bulk-insert in batches ─────────────────
    total_rows = 0
    imported = 0
    skipped = 0
    validation_errors: List[RowValidationError] = []
    seen_emails: set = set()

    pending_batch: List[Dict] = []   # records staged for next bulk-insert

    def _process_chunk(chunk_df: pd.DataFrame, row_offset: int) -> None:
        """Process one DataFrame chunk, updating outer counters via nonlocal."""
        nonlocal total_rows, imported, skipped, pending_batch

        # Normalise columns for every chunk (CSV iterator preserves names; XLSX
        # iterator may not — guard here for safety)
        chunk_df.columns = [c.strip().lower() for c in chunk_df.columns]

        for local_i, (_, row) in enumerate(chunk_df.iterrows(), start=1):
            row_number = row_offset + local_i
            total_rows += 1

            rec_dict, row_error = _validate_row(row, row_number, file.filename)

            if row_error:
                skipped += 1
                if len(validation_errors) < MAX_VALIDATION_ERRORS_REPORTED:
                    validation_errors.append(row_error)
                continue

            if rec_dict["email"] in seen_emails:
                skipped += 1
                logger.debug(
                    f"Row {row_number} skipped — duplicate email: {rec_dict['email']!r}"
                )
                if len(validation_errors) < MAX_VALIDATION_ERRORS_REPORTED:
                    validation_errors.append(
                        RowValidationError(
                            row_number=row_number,
                            errors=[
                                f"email: duplicate value '{rec_dict['email']}' already seen in this file."
                            ],
                        )
                    )
                continue

            seen_emails.add(rec_dict["email"])
            pending_batch.append(rec_dict)
            imported += 1

            # Flush batch when it reaches BATCH_SIZE
            if len(pending_batch) >= BATCH_SIZE:
                _flush_batch(db, pending_batch)
                pending_batch.clear()

    # Process first chunk (already fetched for column validation)
    _process_chunk(first_chunk, row_offset=0)

    # Process remaining chunks
    rows_so_far = len(first_chunk)
    for chunk_df in chunk_iter:
        _process_chunk(chunk_df, row_offset=rows_so_far)
        rows_so_far += len(chunk_df)

    # Flush any remaining records in the last partial batch
    _flush_batch(db, pending_batch)
    pending_batch.clear()

    logger.info(
        f"Row processing complete  filename={file.filename!r}"
        f"  total={total_rows}  imported={imported}  skipped={skipped}"
    )

    if imported == 0:
        logger.warning(
            f"Upload aborted — no valid rows  filename={file.filename!r}"
            f"  validation_errors={len(validation_errors)}"
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "message": (
                    f"No rows could be imported from '{file.filename}'. "
                    f"All {total_rows} row(s) failed validation."
                ),
                "details": [
                    {
                        "field": f"row_{err.row_number}",
                        "message": "; ".join(err.errors),
                    }
                    for err in validation_errors[:20]
                ],
            },
        )

    logger.info(
        f"Upload complete  filename={file.filename!r}"
        f"  imported={imported}  skipped={skipped}"
    )

    return FileUploadResponse(
        filename=file.filename,
        total_rows=total_rows,
        imported_rows=imported,
        skipped_rows=skipped,
        message=(
            f"Imported {imported} of {total_rows} rows. {skipped} row(s) skipped."
            + (
                f" (Validation error report capped at {MAX_VALIDATION_ERRORS_REPORTED} entries.)"
                if skipped > MAX_VALIDATION_ERRORS_REPORTED
                else ""
            )
        ),
        validation_errors=validation_errors,
        records=[],   # omit full record list for large uploads — use GET /records instead
    )


# ── Sort-column map ────────────────────────────────────────────────────────────

_RECORD_SORT_COLUMNS = {
    "id":         UploadedRecord.id,
    "name":       UploadedRecord.name,
    "email":      UploadedRecord.email,
    "department": UploadedRecord.department,
    "hire_date":  UploadedRecord.hire_date,
    "created_at": UploadedRecord.created_at,
}


def _apply_record_filters(query, filters: RecordFilterParams):
    """Apply all active RecordFilterParams to a SQLAlchemy query and return it."""
    if filters.source_file:
        query = query.filter(UploadedRecord.source_file == filters.source_file)
    if filters.name:
        query = query.filter(UploadedRecord.name.ilike(f"%{filters.name}%"))
    if filters.email:
        query = query.filter(UploadedRecord.email.ilike(f"%{filters.email}%"))
    if filters.department:
        query = query.filter(UploadedRecord.department.ilike(f"%{filters.department}%"))
    if filters.hire_date_from:
        # hire_date stored as YYYY-MM-DD string — lexicographic comparison is correct
        query = query.filter(UploadedRecord.hire_date >= filters.hire_date_from)
    if filters.hire_date_to:
        query = query.filter(UploadedRecord.hire_date <= filters.hire_date_to)

    col = _RECORD_SORT_COLUMNS.get(filters.sort_by, UploadedRecord.id)
    query = query.order_by(desc(col) if filters.sort_order == "desc" else asc(col))
    return query


# ── List & delete endpoints ────────────────────────────────────────────────────

@router.get(
    "/records",
    response_model=PaginatedRecordsResponse,
    summary="List uploaded records with filters & pagination",
    description=(
        "Returns a paginated, filterable list of uploaded records.\n\n"
        "**Filter params:** `source_file`, `name`, `email`, `department`,"
        " `hire_date_from`, `hire_date_to`\n\n"
        "**Sort params:** `sort_by` (id|name|email|department|hire_date|created_at),"
        " `sort_order` (asc|desc)\n\n"
        "**Pagination:** `page` (default 1), `page_size` (default 50, max 200)"
    ),
)
def list_uploaded_records(
    pagination: PaginationParams = Depends(),
    filters: RecordFilterParams = Depends(),
    db: Session = Depends(get_db),
):
    """
    Return a paginated, filtered list of uploaded records.
    Use the filter params to narrow down by file, person, department, or date range.
    """
    logger.debug(
        f"List records  page={pagination.page}  page_size={pagination.page_size}"
        f"  filters=(source_file={filters.source_file!r}, name={filters.name!r},"
        f" email={filters.email!r}, dept={filters.department!r},"
        f" hire=[{filters.hire_date_from} → {filters.hire_date_to}],"
        f" sort={filters.sort_by}:{filters.sort_order})"
    )

    base_query = _apply_record_filters(db.query(UploadedRecord), filters)

    # Count total matching records (without pagination)
    total = base_query.count()

    # Fetch the current page
    results = base_query.offset(pagination.skip).limit(pagination.limit).all()

    logger.info(
        f"List records  total={total}  returned={len(results)}"
        f"  page={pagination.page}/{max(1,(total+pagination.page_size-1)//pagination.page_size)}"
    )

    return PaginatedRecordsResponse(
        meta=make_page_meta(total, pagination),
        items=results,
    )


@router.delete(
    "/records/{record_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete an uploaded record",
    responses={
        404: {"description": "Record not found"},
    },
)
def delete_record(record_id: int, db: Session = Depends(get_db)):
    logger.info(f"Delete record  id={record_id}")
    record = db.query(UploadedRecord).filter(UploadedRecord.id == record_id).first()
    if not record:
        logger.warning(f"Delete record failed — not found  id={record_id}")
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "message": f"Record with id={record_id} was not found.",
                "details": [
                    {
                        "field": "record_id",
                        "message": f"No uploaded record exists with id={record_id}.",
                    }
                ],
            },
        )
    db.delete(record)
    db.commit()
    logger.info(f"Record deleted  id={record_id}  email={record.email!r}")
