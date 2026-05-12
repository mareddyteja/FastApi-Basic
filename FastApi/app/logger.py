"""
Centralised logging configuration for the FastAPI application.

Usage — import the pre-built instance for the main app logger:
    from app.logger import logger

Or get a child logger for a specific module (recommended for routers/helpers):
    from app.logger import get_logger
    logger = get_logger(__name__)

Log files are written to the ``logs/`` directory (created automatically) and
rotated daily, keeping the last 30 days.
"""

import logging
import sys
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

# ── ANSI colour codes for the console handler ──────────────────────────────────
_RESET = "\033[0m"
_LEVEL_COLOURS = {
    "DEBUG":    "\033[36m",   # cyan
    "INFO":     "\033[32m",   # green
    "WARNING":  "\033[33m",   # yellow
    "ERROR":    "\033[31m",   # red
    "CRITICAL": "\033[41m",   # red background
}


class _ColourFormatter(logging.Formatter):
    """Formatter that prepends a colour code to the level-name in console output."""

    FMT = "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"
    DATE_FMT = "%Y-%m-%d %H:%M:%S"

    def format(self, record: logging.LogRecord) -> str:
        colour = _LEVEL_COLOURS.get(record.levelname, "")
        record.levelname = f"{colour}{record.levelname}{_RESET}"
        formatter = logging.Formatter(self.FMT, datefmt=self.DATE_FMT)
        return formatter.format(record)


class _PlainFormatter(logging.Formatter):
    """Plain formatter without colour codes — used for file output."""

    FMT = "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"
    DATE_FMT = "%Y-%m-%d %H:%M:%S"

    def format(self, record: logging.LogRecord) -> str:
        formatter = logging.Formatter(self.FMT, datefmt=self.DATE_FMT)
        return formatter.format(record)


# ── Directory for rotating log files ──────────────────────────────────────────
_LOG_DIR = Path("logs")
_LOG_DIR.mkdir(exist_ok=True)


def _build_root_logger() -> logging.Logger:
    """Configure and return the application root logger (runs once)."""
    root = logging.getLogger("app")
    if root.handlers:          # already configured — avoid duplicate handlers
        return root

    root.setLevel(logging.DEBUG)

    # ── Console handler (INFO and above, coloured) ─────────────────────────────
    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.INFO)
    console.setFormatter(_ColourFormatter())

    # ── Rotating file handler (DEBUG and above, plain text) ────────────────────
    file_handler = TimedRotatingFileHandler(
        filename=_LOG_DIR / "app.log",
        when="midnight",        # rotate at midnight
        backupCount=30,         # keep 30 days of logs
        encoding="utf-8",
        utc=False,
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(_PlainFormatter())
    file_handler.suffix = "%Y-%m-%d"

    root.addHandler(console)
    root.addHandler(file_handler)
    return root


# ── Public API ─────────────────────────────────────────────────────────────────

def get_logger(name: str) -> logging.Logger:
    """
    Return a child logger under the ``app`` namespace.

    Example::

        logger = get_logger(__name__)   # → "app.routers.upload"
    """
    _build_root_logger()          # ensure root is configured
    # Prefix with "app." only when the caller didn't already pass a dotted path
    # rooted at "app" (e.g. __name__ = "app.routers.auth").
    if name.startswith("app"):
        return logging.getLogger(name)
    return logging.getLogger(f"app.{name}")


# Pre-built instance used by main.py and as a fallback
logger: logging.Logger = _build_root_logger()
