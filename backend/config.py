import os
from pathlib import Path

from dotenv import load_dotenv

# En desarrollo lee backend/.env. No pisa variables ya definidas, así que en Vercel
# mandan las del panel del proyecto.
load_dotenv(Path(__file__).resolve().parent / ".env")

# Las integraciones de Postgres de Vercel (Neon, Supabase) exponen DATABASE_URL o POSTGRES_URL.
DATABASE_URL = (
    os.getenv("DATABASE_URL")
    or os.getenv("POSTGRES_URL")
    or "sqlite:///./data/antiplagio.db"
)
GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY", "")
GOOGLE_CSE_ID = os.getenv("GOOGLE_CSE_ID", "")
MAX_WORD_LIMIT = 100000
CHUNK_SIZE = 500
CHUNK_OVERLAP = 50
WINNOWING_K = 30
WINNOWING_W = 75
SIMILARITY_THRESHOLD = 0.15
SEARCH_DELAY = 0.5
SEARCH_ENGINE = os.getenv("SEARCH_ENGINE", "duckduckgo")
MAX_UPLOAD_SIZE = 50 * 1024 * 1024
MAX_SOURCES_TO_CHECK = int(os.getenv("MAX_SOURCES_TO_CHECK", "500"))
MAX_CHUNKS_TO_SEARCH = int(os.getenv("MAX_CHUNKS_TO_SEARCH", "50"))
MAX_KEY_PHRASES_PER_CHUNK = int(os.getenv("MAX_KEY_PHRASES_PER_CHUNK", "4"))
MAX_RESULTS_PER_QUERY = int(os.getenv("MAX_RESULTS_PER_QUERY", "5"))
