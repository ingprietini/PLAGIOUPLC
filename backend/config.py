import os

try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
except ImportError:
    pass

# DATABASE_URL tiene prioridad; POSTGRES_URL es el nombre que usan algunas integraciones (Neon, Supabase).
DATABASE_URL = (
    os.getenv("DATABASE_URL")
    or os.getenv("POSTGRES_URL")
    or "sqlite:///./data/antiplagio.db"
)
GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY", "")
GOOGLE_CSE_ID = os.getenv("GOOGLE_CSE_ID", "")
MAX_WORD_LIMIT = 100000
MAX_UPLOAD_SIZE = 50 * 1024 * 1024
CHUNK_SIZE = 500


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


# --- Búsqueda web ---
SEARCH_ENGINE = os.getenv("SEARCH_ENGINE", "multi")  # multi | google (API de Google CSE)
# Consultas simultáneas de un mismo análisis. El ritmo total por buscador (compartido por
# todos los análisis) se ajusta con PROVIDER_LIMITS.
SEARCH_CONCURRENCY = _int("SEARCH_CONCURRENCY", 3)
# Resultados por consulta: con Serper y Google CSE, hasta 10 cuestan lo mismo que 1.
MAX_RESULTS_PER_QUERY = _int("MAX_RESULTS_PER_QUERY", 10)
# Pasada 1: consultas repartidas uniformemente por todo el documento.
MAX_QUERIES_PASS1 = _int("MAX_QUERIES_PASS1", 40)
# Pasada 3: consultas dirigidas a oraciones que aún no tienen fuente.
MAX_QUERIES_PASS3 = _int("MAX_QUERIES_PASS3", 20)
# Buscadores web consultados uno por uno (en orden rotativo por consulta).
SEARCH_WEB_ENGINES = [b.strip() for b in os.getenv(
    "SEARCH_WEB_ENGINES", "google,yahoo,yandex,duckduckgo,bing,brave,mojeek,startpage"
).split(",") if b.strip()]
ENGINES_PER_QUERY = _int("ENGINES_PER_QUERY", 2)       # buscadores con resultados que se exigen por consulta
# Fallos seguidos de un buscador para pausarlo en todos los análisis (la pausa se duplica en cada recaída).
ENGINE_MAX_CONSECUTIVE_FAILS = _int("ENGINE_MAX_CONSECUTIVE_FAILS", 4)
# Fuentes académicas y enciclopédicas (APIs abiertas, no bloquean servidores).
ENABLE_OPENALEX = os.getenv("ENABLE_OPENALEX", "true").lower() != "false"
ENABLE_CROSSREF = os.getenv("ENABLE_CROSSREF", "true").lower() != "false"
ENABLE_WIKIPEDIA = os.getenv("ENABLE_WIKIPEDIA", "true").lower() != "false"
# Compara contra documentos analizados antes (copia entre estudiantes). Desactivado por defecto:
# si alguien vuelve a subir una versión editada de su propio trabajo, aparecería como coincidencia.
ENABLE_REPOSITORY = os.getenv("ENABLE_REPOSITORY", "false").lower() == "true"
MAX_API_QUERIES = _int("MAX_API_QUERIES", 15)
API_USER_AGENT = os.getenv("API_USER_AGENT", "AntiPlagioBot/1.0 (+https://www.mediawiki.org/wiki/API:Etiquette)")
# Brave Search API opcional (plan gratuito: https://brave.com/search/api/).
BRAVE_API_KEY = os.getenv("BRAVE_API_KEY", "")
# Clave gratuita de OpenAlex (https://openalex.org/settings/api); sin ella limita mucho a servidores compartidos.
OPENALEX_API_KEY = os.getenv("OPENALEX_API_KEY", "")
# Documentos previos que se incorporan al índice en cada limpieza periódica (solo con ENABLE_REPOSITORY).
REPOSITORY_MAX_DOCS = _int("REPOSITORY_MAX_DOCS", 300)

# APIs de búsqueda web con clave: la única forma fiable de buscar en toda la web con
# muchos usuarios (los buscadores sin clave bloquean la IP del servidor).
SERPER_API_KEY = os.getenv("SERPER_API_KEY", "")        # resultados de Google (https://serper.dev)
SEARXNG_URL = os.getenv("SEARXNG_URL", "").rstrip("/")   # instancia SearXNG propia con formato JSON activado

# Repositorios académicos de Perú y Latinoamérica (API VuFind abierta, sin clave).
ENABLE_ALICIA = os.getenv("ENABLE_ALICIA", "true").lower() != "false"              # tesis y artículos de Perú (Concytec)
ENABLE_LAREFERENCIA = os.getenv("ENABLE_LAREFERENCIA", "true").lower() != "false"  # repositorios de Latinoamérica
MAX_REPOSITORY_QUERIES = _int("MAX_REPOSITORY_QUERIES", 8)       # consultas por repositorio y análisis
MAX_REPOSITORY_FULLTEXT = _int("MAX_REPOSITORY_FULLTEXT", 8)     # tesis/artículos cuyo texto completo se descarga
# Frases exactas buscadas en Wikipedia por análisis (API oficial: rápida y sin bloqueos).
MAX_WIKI_PHRASE_QUERIES = _int("MAX_WIKI_PHRASE_QUERIES", 30)
# En páginas de repositorios y revistas, seguir la etiqueta citation_pdf_url para leer el PDF completo.
FOLLOW_PDF_LINKS = os.getenv("FOLLOW_PDF_LINKS", "true").lower() != "false"

# --- Búsqueda dirigida a sitios: tiendas, tareas, foros, sitios educativos, noticias, gobierno ---
# La búsqueda general no se limita a ningún tipo de sitio: devuelve artículos, tiendas, blogs,
# foros, noticias o cualquier otra página. Además, se busca de forma dirigida (operador site:) en
# estos sitios, porque una ficha de Mercado Libre o un trabajo subido a Studocu casi nunca sale
# entre los primeros resultados aunque contenga el texto. Vacío = sin búsqueda dirigida.
# Cada oración elegida se busca en un grupo de sitios (por turnos). Por defecto, 4 grupos de 10
# (ver SITES_PER_QUERY): tiendas en línea; sitios de tareas; blogs, foros y documentos;
# sitios educativos, noticias y gobierno.
_DEFAULT_SITE_SEARCH = (
    "mercadolibre.com.pe,aliexpress.com,amazon.com,falabella.com.pe,temu.com,shein.com,"
    "mercadolibre.com.mx,mercadolibre.com.ar,mercadolibre.com.co,ebay.com,"
    "studocu.com,scribd.com,monografias.com,buenastareas.com,slideshare.net,brainly.lat,"
    "clubensayos.com,rincondelvago.com,docsity.com,coursehero.com,"
    "blogspot.com,wordpress.com,medium.com,reddit.com,quora.com,taringa.net,"
    "issuu.com,pdfcoffee.com,linkedin.com,wikihow.com,"
    "significados.com,concepto.de,lifeder.com,todamateria.com,gestiopolis.com,"
    "economipedia.com,gob.pe,elcomercio.pe,rpp.pe,infobae.com"
)
SITE_SEARCH_DOMAINS = [d.strip().lower() for d in os.getenv("SITE_SEARCH_DOMAINS", _DEFAULT_SITE_SEARCH).split(",")
                       if d.strip()]
# Sitios por consulta con Google (Serper o CSE), que acepta "site:a OR site:b": 12 palabras de la
# oración + 10 sitios + 9 OR = 31, dentro del máximo de 32 palabras de Google. Los buscadores sin
# clave no aceptan OR: con ellos cada consulta va a un solo sitio del grupo, por turnos.
SITES_PER_QUERY = _int("SITES_PER_QUERY", 10)
MAX_SITE_QUERIES = _int("MAX_SITE_QUERIES", 20)   # consultas dirigidas de la pasada 1 (la pasada 3 hace la mitad)
# Páginas halladas en esos sitios que se descargan con cupo propio, para que los muchos
# artículos de la búsqueda general no las dejen fuera.
MAX_SITE_SOURCES = _int("MAX_SITE_SOURCES", 20)

# Lector de páginas con navegador (opcional), para páginas que llegan vacías porque se arman con
# JavaScript (AliExpress, Temu...) o que rechazan la descarga directa (403). Formato de Jina
# Reader: se pide PAGE_READER_URL + url de la fuente, p. ej. https://r.jina.ai/ o una instancia
# propia. Recibe solo la URL pública de la fuente, nunca el texto analizado.
PAGE_READER_URL = os.getenv("PAGE_READER_URL", "").strip()
PAGE_READER_KEY = os.getenv("PAGE_READER_KEY", "")

# --- Escaneo de sitios web (sin buscadores) ---
# Enlaces y DOI citados en el propio documento: se descargan y comparan siempre (copiar de una
# fuente citada sin comillas también es copia). 0 = desactivado.
MAX_CITED_LINKS = _int("MAX_CITED_LINKS", 25)
# Sitios donde ya hubo coincidencias (o que aparecen muchas veces en los resultados): se escanean
# a fondo con su buscador interno (WordPress, Blogger), su mapa del sitio y sus enlaces internos,
# buscando otras páginas sobre los mismos temas del documento. 0 = desactivado.
MAX_SCAN_SITES = _int("MAX_SCAN_SITES", 4)
MAX_SCAN_PAGES_PER_SITE = _int("MAX_SCAN_PAGES_PER_SITE", 10)
# Sitios que el usuario pide escanear al enviar el documento (campo opcional del formulario).
MAX_USER_SCAN_SITES = _int("MAX_USER_SCAN_SITES", 5)
MAX_USER_SCAN_PAGES = _int("MAX_USER_SCAN_PAGES", 15)
# Búsquedas dirigidas (site:) a los sitios que indica el usuario, en total por análisis. Hallan
# también páginas que no se pueden escanear ni leer (tiendas, sitios que piden iniciar sesión).
MAX_USER_SITE_QUERIES = _int("MAX_USER_SITE_QUERIES", 8)

# --- Uso masivo ---
# Índice local: huellas de todas las páginas que la plataforma ya descargó. Se consulta antes
# que internet, así que cuanto más se usa la plataforma, menos búsquedas externas necesita.
ENABLE_LOCAL_INDEX = os.getenv("ENABLE_LOCAL_INDEX", "true").lower() != "false"
LOCAL_INDEX_MAX_CANDIDATES = _int("LOCAL_INDEX_MAX_CANDIDATES", 25)
LOCAL_INDEX_WINDOW = _int("LOCAL_INDEX_WINDOW", 14)  # winnowing: 1 huella cada ~7 palabras
# Tope de huellas por documento: en tesis largas se espacian más (limita el tamaño de la base de datos).
LOCAL_INDEX_MAX_FINGERPRINTS = _int("LOCAL_INDEX_MAX_FINGERPRINTS", 1500)
# Análisis que se ejecutan a la vez; el resto espera en cola (evita saturar CPU, memoria y buscadores).
MAX_CONCURRENT_ANALYSES = _int("MAX_CONCURRENT_ANALYSES", 2)
# Límites por proveedor, compartidos por todos los análisis: "nombre=peticiones_por_segundo/simultáneas,..."
# Ej.: "serper=10/5,web=0.3/1". Nombres: web, serper, brave_api, google_cse, searxng, wikipedia,
# crossref, openalex, alicia, lareferencia, fetch, host.
PROVIDER_LIMITS = os.getenv("PROVIDER_LIMITS", "")
# Espera máxima por un turno con un proveedor; si se supera, la consulta se omite (por carga).
PROVIDER_MAX_WAIT = _float("PROVIDER_MAX_WAIT", 20.0)
# Cupo diario de APIs de pago, compartido entre reinicios: "serper=2000,brave_api=60" (0 o ausente = sin límite).
PROVIDER_DAILY_LIMITS = os.getenv("PROVIDER_DAILY_LIMITS", "")
# Conexiones a Postgres que mantiene abiertas el servidor.
DB_POOL_SIZE = _int("DB_POOL_SIZE", 5)
# Horas entre limpiezas de cachés vencidas (búsquedas, páginas e índice local).
CACHE_CLEANUP_HOURS = _float("CACHE_CLEANUP_HOURS", 12.0)

# --- Descarga de páginas ---
MAX_SOURCES_TO_CHECK = _int("MAX_SOURCES_TO_CHECK", 100)
FETCH_CONCURRENCY = _int("FETCH_CONCURRENCY", 6)
FETCH_TIMEOUT = _float("FETCH_TIMEOUT", 15.0)
MAX_PAGE_BYTES = _int("MAX_PAGE_BYTES", 6 * 1024 * 1024)
MAX_PAGE_CHARS = _int("MAX_PAGE_CHARS", 150000)

# --- Tiempos máximos (evitan que el análisis se quede trabado) ---
SEARCH_CALL_TIMEOUT = _float("SEARCH_CALL_TIMEOUT", 20.0)     # una búsqueda en un motor/API
FETCH_CALL_TIMEOUT = _float("FETCH_CALL_TIMEOUT", 30.0)       # descargar y extraer una página/PDF
SEARCH_ROUND_TIMEOUT = _float("SEARCH_ROUND_TIMEOUT", 180.0)  # una ronda completa de búsquedas
FETCH_ROUND_TIMEOUT = _float("FETCH_ROUND_TIMEOUT", 150.0)    # una ronda completa de verificación
ANALYSIS_TIME_BUDGET = _float("ANALYSIS_TIME_BUDGET", 540.0)  # todo el análisis de plagio
MAX_PDF_PAGES = _int("MAX_PDF_PAGES", 80)

# --- Comparación ---
SHINGLE_SIZE = _int("SHINGLE_SIZE", 5)          # palabras por huella
MIN_MATCH_WORDS = _int("MIN_MATCH_WORDS", 8)     # longitud mínima de un tramo copiado
MATCH_GAP_WORDS = _int("MATCH_GAP_WORDS", 3)     # palabras cambiadas toleradas dentro de un tramo
# Palabras con contenido distintas que debe tener un tramo copiado: frases hechas como "de la base
# de datos" o "por otro lado, es importante" coinciden con miles de textos sin ser copia.
MIN_MATCH_CONTENT_WORDS = _int("MIN_MATCH_CONTENT_WORDS", 4)
PARAPHRASE_THRESHOLD = _float("PARAPHRASE_THRESHOLD", 0.72)
# Una fuente "supera el umbral" si cubre al menos este % del documento.
SOURCE_FLAG_COVERAGE = _float("SOURCE_FLAG_COVERAGE", 1.0)
SIMILARITY_THRESHOLD = SOURCE_FLAG_COVERAGE / 100
EXCLUDE_BIBLIOGRAPHY = os.getenv("EXCLUDE_BIBLIOGRAPHY", "true").lower() != "false"
# Las coincidencias dentro de comillas se reportan como "citas" y no suman a la similitud global.
EXCLUDE_QUOTES = os.getenv("EXCLUDE_QUOTES", "true").lower() != "false"

# --- Consistencia ---
# Días que se reutilizan búsquedas y páginas descargadas. Mismo texto => mismo resultado.
CACHE_TTL_DAYS = _int("CACHE_TTL_DAYS", 30)
