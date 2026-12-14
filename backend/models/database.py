import uuid
import os
import logging
from datetime import datetime
from contextlib import asynccontextmanager
from sqlalchemy import (
    BigInteger, Column, DateTime, Float, ForeignKey, Index, Integer, JSON, String, Text, create_engine, event,
)
from sqlalchemy.engine import make_url
from sqlalchemy.orm import declarative_base, relationship, sessionmaker
from sqlalchemy.pool import NullPool
from sqlalchemy.types import TypeDecorator
from config import DATABASE_URL, DB_POOL_SIZE

logger = logging.getLogger("antiplagio")

# Parámetros que algunos proveedores agregan a la URL pero que libpq no reconoce
# (por ejemplo "supa" en la integración de Supabase con Vercel, o "pgbouncer" de Prisma).
_NON_LIBPQ_QUERY_PARAMS = ("supa", "pgbouncer")

_db_url = make_url(DATABASE_URL)
if _db_url.drivername in ("postgres", "postgresql"):
    # Render/Heroku entregan "postgres://". Además, SQLAlchemy 2.1 usa por defecto el
    # driver psycopg (v3) para "postgresql://"; el proyecto instala psycopg2-binary.
    _db_url = _db_url.set(drivername="postgresql+psycopg2")
_is_sqlite = _db_url.get_backend_name() == "sqlite"

if _is_sqlite:
    if os.getenv("RENDER") or os.getenv("VERCEL"):
        logger.warning(
            "Usando SQLite en un servidor con disco efímero: los análisis y la caché se "
            "pierden en cada reinicio o despliegue. Configura DATABASE_URL con Postgres."
        )
    db_path = _db_url.database
    if db_path and db_path != ":memory:":
        db_dir = os.path.dirname(db_path)
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
else:
    _db_url = _db_url.difference_update_query(_NON_LIBPQ_QUERY_PARAMS)

if _is_sqlite:
    # timeout: espera un bloqueo de escritura en vez de fallar (hay hilos escribiendo caché e índice).
    engine = create_engine(
        _db_url,
        connect_args={"check_same_thread": False, "timeout": 30},
        poolclass=NullPool,
        echo=False,
    )

    @event.listens_for(engine, "connect")
    def _sqlite_wal(dbapi_conn, _record):
        # WAL permite leer mientras otro hilo escribe.
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()
else:
    # El backend es un proceso de larga duración: se reutilizan conexiones en vez de abrir una
    # conexión TLS nueva por consulta (con Neon eso costaba varios viajes de red cada vez).
    # pre_ping detecta conexiones cerradas por el servidor (Neon suspende la base sin uso).
    engine = create_engine(
        _db_url,
        pool_size=max(1, DB_POOL_SIZE),
        max_overflow=max(1, DB_POOL_SIZE),
        pool_pre_ping=True,
        pool_recycle=300,
        echo=False,
    )
SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
Base = declarative_base()


class _NulSafeMixin:
    """Quita los caracteres NUL (\\x00) antes de guardar.

    Postgres rechaza NUL en columnas de texto (SQLite sí los acepta), y aparecen con
    frecuencia en texto extraído de PDFs o de páginas web.
    """

    def process_bind_param(self, value, dialect):
        if isinstance(value, str) and "\x00" in value:
            return value.replace("\x00", "")
        return value


class SafeString(_NulSafeMixin, TypeDecorator):
    impl = String
    cache_ok = True  # SQLAlchemy lo exige en la propia clase


class SafeText(_NulSafeMixin, TypeDecorator):
    impl = Text
    cache_ok = True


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


class SearchCache(Base):
    """Resultados de búsqueda web por consulta: mismo texto => mismas consultas => mismas fuentes."""

    __tablename__ = "search_cache"

    key = Column(String(64), primary_key=True)  # sha256(motor + consulta normalizada)
    query = Column(SafeText, nullable=False)
    results = Column(JSON, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class PageCache(Base):
    """Texto extraído de cada página/PDF descargado."""

    __tablename__ = "page_cache"

    key = Column(String(64), primary_key=True)  # sha256(url)
    url = Column(SafeText, nullable=False)
    content = Column(SafeText, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class TextSourceMemory(Base):
    """Fuentes ya encontradas para un mismo texto; se vuelven a verificar en revisiones futuras."""

    __tablename__ = "text_source_memory"

    text_hash = Column(String(64), primary_key=True)
    urls = Column(JSON, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class IndexDoc(Base):
    """Documento del índice local: una página/PDF ya descargado o un análisis previo."""

    __tablename__ = "index_docs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    key = Column(String(64), unique=True, nullable=False)  # sha256(tipo + referencia)
    kind = Column(String(16), nullable=False)               # "page" | "abstract" | "analysis"
    ref = Column(SafeText, nullable=False)                  # URL o id del análisis
    title = Column(SafeString, nullable=True)
    content_hash = Column(String(64), nullable=False)
    fingerprints = Column(Integer, default=0, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class IndexFingerprint(Base):
    """Huella (hash de 5 palabras) -> documento. La clave primaria empieza por el hash: búsqueda directa."""

    __tablename__ = "index_fingerprints"

    hash = Column(BigInteger, primary_key=True, autoincrement=False)
    doc_id = Column(Integer, primary_key=True, autoincrement=False)

    __table_args__ = (Index("ix_index_fingerprints_doc", "doc_id"),)


class ProviderUsage(Base):
    """Consultas hechas por día a cada API de pago (cupo diario compartido entre reinicios)."""

    __tablename__ = "provider_usage"

    provider = Column(String(32), primary_key=True)
    day = Column(String(10), primary_key=True)  # AAAA-MM-DD (UTC)
    count = Column(Integer, default=0, nullable=False)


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
