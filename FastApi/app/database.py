from sqlalchemy import create_engine
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.logger import get_logger

logger = get_logger(__name__)

# SQLite engine — connects_args needed only for SQLite
engine = create_engine(
    settings.DATABASE_URL,
    connect_args={"check_same_thread": False},
)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()


def get_db():
    """
    Dependency that yields a DB session, rolls back on error, and always closes.
    SQLAlchemy errors are re-raised so the global exception handler in main.py
    can format them into a consistent ErrorResponse.
    """
    db = SessionLocal()
    try:
        yield db
    except Exception:
        logger.error("DB session error — rolling back transaction", exc_info=True)
        db.rollback()
        raise
    finally:
        db.close()
