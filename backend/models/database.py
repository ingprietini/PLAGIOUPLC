import uuid
import os
import logging
from datetime import datetime
from contextlib import asynccontextmanager
from sqlalchemy import create_engine, Column, String, Text, Float, Integer, DateTime, ForeignKey, JSON
from sqlalchemy.engine import URL, make_url
from sqlalchemy.orm import declarative_base, relationship, sessionmaker
from sqlalchemy.pool import NullPool
from sqlalchemy.types import TypeDecorator
from config import DATABASE_URL

logger = logging.getLogger("antiplagio")

# Parámetros que algunos proveedores agregan a la URL pero que libpq no reconoce
# (por ejemplo "supa" en la integración de Supabase con Vercel, o "pgbouncer" de Prisma).
_NON_LIBPQ_QUERY_PARAMS = ("supa", "pgbouncer")


def _build_database_url(raw_url: str) -> URL:
    url = make_url(raw_url)

    # Neon, Supabase, Heroku, etc. entregan "postgres://" o "postgresql://" sin driver.
    # SQLAlchemy no acepta "postgres://" y por defecto usaría psycopg2: forzamos psycopg 3.
    if url.drivername in ("postgres", "postgresql"):
        url = url.set(drivername="postgresql+psycopg")

    if url.get_backend_name() == "postgresql":
        url = url.difference_update_query(_NON_LIBPQ_QUERY_PARAMS)

    return url


def _engine_options(url: URL) -> dict:
    backend = url.get_backend_name()

    if backend == "sqlite":
        if os.getenv("VERCEL"):
            raise RuntimeError(
                "SQLite no funciona en Vercel (disco de solo lectura y sin estado compartido "
                "entre instancias). Configura DATABASE_URL con una base de datos Postgres."
            )
        db_path = url.database
        if db_path and db_path != ":memory:":
            db_dir = os.path.dirname(db_path)
            if db_dir:
                os.makedirs(db_dir, exist_ok=True)
        return {"connect_args": {"check_same_thread": False}}

    if url.drivername == "postgresql+psycopg":
        # Desactiva los prepared statements automáticos de psycopg 3: no son compatibles
        # con los poolers en modo transacción (PgBouncer de Supabase, pooler de Neon).
        return {"connect_args": {"prepare_threshold": None}}

    return {}


_database_url = _build_database_url(DATABASE_URL)

# NullPool: cada sesión abre y cierra su conexión. Es lo recomendado en entornos
# serverless y detrás de un pooler externo, y evita conexiones colgadas entre invocaciones.
engine = create_engine(
    _database_url,
    poolclass=NullPool,
    echo=False,
    **_engine_options(_database_url),
)
SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
Base = declarative_base()


class _NulSafeMixin:
    """Quita los caracteres NUL (\\x00) antes de guardar.

    Postgres rechaza NUL en columnas de texto (SQLite sí los acepta), y aparecen con
    frecuencia en texto extraído de PDFs o de páginas web.
    """

    cache_ok = True

    def process_bind_param(self, value, dialect):
        if isinstance(value, str) and "\x00" in value:
            return value.replace("\x00", "")
        return value


class SafeString(_NulSafeMixin, TypeDecorator):
    impl = String


class SafeText(_NulSafeMixin, TypeDecorator):
    impl = Text


class Analysis(Base):
    __tablename__ = "analyses"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    title = Column(SafeString, nullable=True)
    original_text = Column(SafeText, nullable=False)
    word_count = Column(Integer, default=0)
    status = Column(String, default="pending")
    progress = Column(Integer, default=0)
    error = Column(SafeText, nullable=True)
    stats = Column(JSON, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    completed_at = Column(DateTime, nullable=True)

    sources = relationship("Source", back_populates="analysis", cascade="all, delete-orphan")
    suggestions = relationship("Suggestion", back_populates="analysis", cascade="all, delete-orphan")


class Source(Base):
    __tablename__ = "sources"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    analysis_id = Column(String, ForeignKey("analyses.id"), nullable=False)
    url = Column(SafeText, nullable=False)
    title = Column(SafeString, nullable=True)
    similarity = Column(Float, default=0.0)
    matched_text = Column(SafeText, nullable=True)
    source_snippet = Column(SafeText, nullable=True)

    analysis = relationship("Analysis", back_populates="sources")


class Suggestion(Base):
    __tablename__ = "suggestions"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    analysis_id = Column(String, ForeignKey("analyses.id"), nullable=False)
    type = Column(String, nullable=False)
    severity = Column(String, default="medium")
    original_text = Column(SafeText, nullable=True)
    suggestion_text = Column(SafeText, nullable=False)
    explanation = Column(SafeText, nullable=True)
    improved_example = Column(SafeText, nullable=True)
    position_start = Column(Integer, nullable=True)
    position_end = Column(Integer, nullable=True)

    analysis = relationship("Analysis", back_populates="suggestions")


def init_db():
    logger.info(
        "Base de datos: %s (%s)",
        engine.url.get_backend_name(),
        engine.url.host or engine.url.database,
    )
    Base.metadata.create_all(bind=engine)


def dispose_engine():
    engine.dispose()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
