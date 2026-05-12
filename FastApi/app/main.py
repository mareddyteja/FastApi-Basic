from contextlib import asynccontextmanager
import uuid
from typing import List, Optional

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError, OperationalError, SQLAlchemyError
import time

from app.auth import seed_admin
from app.config import settings
from app.database import Base, SessionLocal, engine
from app.routers import upload, users
from app.routers import auth
from app.logger import logger
from app.schemas import ErrorDetail, ErrorResponse


# ── Helpers ────────────────────────────────────────────────────────────────────

def _error_response(
    request: Request,
    status_code: int,
    error: str,
    message: str,
    details: Optional[List[ErrorDetail]] = None,
) -> JSONResponse:
    """Build a consistent ErrorResponse JSON payload."""
    request_id = getattr(request.state, "request_id", None)
    body = ErrorResponse(
        status=status_code,
        error=error,
        message=message,
        details=details or [],
        request_id=request_id,
        path=request.url.path,
    )
    return JSONResponse(status_code=status_code, content=body.model_dump(exclude_none=False))


# ── Startup / shutdown ─────────────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("=" * 60)
    logger.info(f"Starting {settings.APP_NAME} v{settings.APP_VERSION}")
    logger.info("Creating database tables …")
    Base.metadata.create_all(bind=engine)
    logger.debug("Database tables created / verified OK")

    logger.info("Seeding default admin account …")
    db = SessionLocal()
    try:
        seed_admin(db)
        logger.info("Admin seed complete")
    except Exception as exc:
        logger.critical(f"Admin seed FAILED: {exc}", exc_info=True)
        raise
    finally:
        db.close()

    logger.info(f"{settings.APP_NAME} is ready  →  docs at /docs")
    logger.info("=" * 60)
    yield

    logger.info(f"{settings.APP_NAME} is shutting down")


# ── Application factory ────────────────────────────────────────────────────────
app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    description=(
        "A FastAPI application with **User Management** and "
        "**File Upload → DB** capabilities powered by SQLite."
    ),
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan,
)

# ── CORS ───────────────────────────────────────────────────────────────────────
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Logging Middleware ─────────────────────────────────────────────────────────
@app.middleware("http")
async def log_requests(request: Request, call_next):
    """
    Per-request middleware that:
    - assigns a unique request-id (X-Request-ID header) stored in request.state
    - logs method, path, query-string, client IP
    - logs response status and duration on completion
    - logs full exception details on unhandled errors
    """
    request_id = str(uuid.uuid4())[:8]
    request.state.request_id = request_id          # available in exception handlers

    client_ip = request.client.host if request.client else "unknown"
    query = f"?{request.url.query}" if request.url.query else ""

    log = logger.getChild("middleware")
    log.info(
        f"[{request_id}] ▶ {request.method} {request.url.path}{query}"
        f"  client={client_ip}"
    )

    start_time = time.perf_counter()
    try:
        response = await call_next(request)
        duration_ms = (time.perf_counter() - start_time) * 1000

        status_code = response.status_code
        if status_code >= 500:
            log_fn = log.error
        elif status_code >= 400:
            log_fn = log.warning
        else:
            log_fn = log.info

        log_fn(
            f"[{request_id}] ◀ {request.method} {request.url.path}"
            f"  status={status_code}  duration={duration_ms:.2f}ms"
        )
        response.headers["X-Request-ID"] = request_id
        return response

    except Exception as exc:
        duration_ms = (time.perf_counter() - start_time) * 1000
        log.error(
            f"[{request_id}] ✗ {request.method} {request.url.path}"
            f"  UNHANDLED EXCEPTION after {duration_ms:.2f}ms: {exc}",
            exc_info=True,
        )
        raise


# ── Global exception handlers ──────────────────────────────────────────────────

@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    """
    Override FastAPI's default HTTPException handler to return the uniform
    ErrorResponse envelope.  Preserves the original status code and detail.
    """
    request_id = getattr(request.state, "request_id", None)

    # ``detail`` may be a plain string or a structured dict from our routers.
    if isinstance(exc.detail, dict):
        message = exc.detail.get("message", str(exc.detail))
        raw_details = exc.detail.get("details", [])
        details = [
            ErrorDetail(**d) if isinstance(d, dict) else ErrorDetail(message=str(d))
            for d in raw_details
        ]
    else:
        message = str(exc.detail)
        details = []

    error_label = _status_label(exc.status_code)
    logger.warning(
        f"[{request_id}] HTTPException {exc.status_code}: {message}"
        + (f"  headers={exc.headers}" if exc.headers else "")
    )

    body = ErrorResponse(
        status=exc.status_code,
        error=error_label,
        message=message,
        details=details,
        request_id=request_id,
        path=request.url.path,
    )
    headers = dict(exc.headers) if exc.headers else {}
    return JSONResponse(
        status_code=exc.status_code,
        content=body.model_dump(exclude_none=False),
        headers=headers,
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """
    Convert Pydantic / FastAPI validation errors (422) into a structured list
    of field-level ErrorDetail items so clients know exactly which fields failed.
    """
    request_id = getattr(request.state, "request_id", None)

    details: List[ErrorDetail] = []
    for err in exc.errors():
        # loc is a tuple like ("body", "email") or ("query", "skip")
        loc = err.get("loc", ())
        field = ".".join(str(p) for p in loc if p != "body") or None
        details.append(
            ErrorDetail(
                field=field,
                message=err.get("msg", "Validation error"),
                type=err.get("type"),
            )
        )

    logger.warning(
        f"[{request_id}] Validation error on {request.method} {request.url.path}"
        f"  errors={len(details)}"
    )

    body = ErrorResponse(
        status=status.HTTP_422_UNPROCESSABLE_ENTITY,
        error="Validation Error",
        message="The request body or parameters contain invalid values. See 'details' for field-level errors.",
        details=details,
        request_id=request_id,
        path=request.url.path,
    )
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content=body.model_dump(exclude_none=False),
    )


@app.exception_handler(IntegrityError)
async def integrity_error_handler(request: Request, exc: IntegrityError) -> JSONResponse:
    """
    Handle DB unique-constraint / FK violations with a 409 Conflict instead of
    leaking a raw SQLAlchemy traceback.
    """
    request_id = getattr(request.state, "request_id", None)
    logger.error(
        f"[{request_id}] IntegrityError on {request.method} {request.url.path}: {exc.orig}",
        exc_info=True,
    )
    body = ErrorResponse(
        status=status.HTTP_409_CONFLICT,
        error="Conflict",
        message="A database integrity constraint was violated. The record may already exist.",
        details=[ErrorDetail(message=str(exc.orig))],
        request_id=request_id,
        path=request.url.path,
    )
    return JSONResponse(
        status_code=status.HTTP_409_CONFLICT,
        content=body.model_dump(exclude_none=False),
    )


@app.exception_handler(OperationalError)
async def operational_error_handler(request: Request, exc: OperationalError) -> JSONResponse:
    """Handle DB connection / operational errors (e.g. DB locked, disk full)."""
    request_id = getattr(request.state, "request_id", None)
    logger.critical(
        f"[{request_id}] DB OperationalError on {request.method} {request.url.path}: {exc.orig}",
        exc_info=True,
    )
    body = ErrorResponse(
        status=status.HTTP_503_SERVICE_UNAVAILABLE,
        error="Database Unavailable",
        message="The database is temporarily unavailable. Please try again shortly.",
        details=[],
        request_id=request_id,
        path=request.url.path,
    )
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content=body.model_dump(exclude_none=False),
    )


@app.exception_handler(SQLAlchemyError)
async def sqlalchemy_error_handler(request: Request, exc: SQLAlchemyError) -> JSONResponse:
    """Catch-all for any other SQLAlchemy errors."""
    request_id = getattr(request.state, "request_id", None)
    logger.error(
        f"[{request_id}] SQLAlchemyError on {request.method} {request.url.path}: {exc}",
        exc_info=True,
    )
    body = ErrorResponse(
        status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        error="Database Error",
        message="An unexpected database error occurred.",
        details=[],
        request_id=request_id,
        path=request.url.path,
    )
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content=body.model_dump(exclude_none=False),
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """
    Last-resort handler — prevents raw 500 stack traces from leaking to clients.
    In DEBUG mode the exception class + message is included; in production it is
    replaced with a generic message.
    """
    request_id = getattr(request.state, "request_id", None)
    logger.critical(
        f"[{request_id}] Unhandled exception on {request.method} {request.url.path}: {exc}",
        exc_info=True,
    )

    if settings.DEBUG:
        dev_detail = [ErrorDetail(message=f"{type(exc).__name__}: {exc}", type="internal_error")]
    else:
        dev_detail = []

    body = ErrorResponse(
        status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        error="Internal Server Error",
        message="An unexpected error occurred. Our team has been notified.",
        details=dev_detail,
        request_id=request_id,
        path=request.url.path,
    )
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content=body.model_dump(exclude_none=False),
    )


# ── Internal helper ────────────────────────────────────────────────────────────

def _status_label(code: int) -> str:
    """Return a short human-readable label for common HTTP status codes."""
    return {
        400: "Bad Request",
        401: "Unauthorized",
        403: "Forbidden",
        404: "Not Found",
        405: "Method Not Allowed",
        409: "Conflict",
        413: "Payload Too Large",
        422: "Unprocessable Entity",
        429: "Too Many Requests",
        500: "Internal Server Error",
        502: "Bad Gateway",
        503: "Service Unavailable",
    }.get(code, f"HTTP {code}")


# ── Routers ────────────────────────────────────────────────────────────────────
app.include_router(auth.router, prefix="/api/v1")
app.include_router(users.router, prefix="/api/v1")
app.include_router(upload.router, prefix="/api/v1")


# ── Health check ───────────────────────────────────────────────────────────────
@app.get("/health", tags=["Health"])
def health_check():
    logger.debug("Health check called")
    return JSONResponse({"status": "ok", "app": settings.APP_NAME, "version": settings.APP_VERSION})


@app.get("/", tags=["Root"])
def root():
    return {
        "message": f"Welcome to {settings.APP_NAME}",
        "docs": "/docs",
        "redoc": "/redoc",
    }
