"""Proveedores de búsqueda y descarga de fuentes.

Proveedores:
- web:<motor>   Buscadores web consultados de forma explícita y separada mediante
                ddgs (google, yahoo, yandex, duckduckgo, bing, brave, mojeek...). Sin
                clave: con muchos usuarios bloquean la IP del servidor.
- serper        Resultados de Google vía API (requiere SERPER_API_KEY). Recomendado
                para uso masivo.
- brave_api     Brave Search API oficial (requiere BRAVE_API_KEY).
- google_cse    Google Custom Search API (requiere claves; Google la cierra en 2027).
- searxng       Instancia SearXNG propia (SEARXNG_URL): metabuscador desde otra IP.
- openalex      Artículos académicos con su resumen (sin clave está muy limitada).
- crossref      Metadatos y resúmenes de artículos con DOI (API abierta).
- wikipedia     Búsqueda (también de frase exacta) y texto completo (API oficial).
- alicia        Repositorio Nacional de Perú (Concytec): tesis y artículos de todas las
                universidades peruanas (API VuFind abierta).
- lareferencia  Red de repositorios de Latinoamérica (API VuFind abierta).

Cada proveedor devuelve una lista de resultados, [] si no hubo, o None si falló
(bloqueo, timeout); los fallos nunca se guardan en caché. Todas las peticiones pasan
por plagiarism.traffic (límites compartidos, interruptores y deduplicación) y pueden
lanzar traffic.Unavailable o traffic.Busy si el proveedor no se intentó.

Descarga de páginas: además del texto visible, se lee el texto que la página declara para
buscadores (meta description, datos estructurados JSON-LD de productos, noticias y foros) y,
si la página llega casi vacía porque se arma con JavaScript, el estado inicial que trae
embebido (__NEXT_DATA__, __PRELOADED_STATE__...). Con PAGE_READER_URL, las páginas que siguen
vacías o que rechazan la descarga directa se leen con un navegador remoto.

Páginas que piden iniciar sesión (Mercado Libre redirige a los programas a
/gz/account-verification): no se comparan ni se intenta saltar ese control. Se registran
(page_block_reason) y el análisis compara lo que los buscadores muestran de ellas.
"""

import asyncio
import functools
import json
import logging
import re
import threading
from html import unescape
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

import httpx

from config import (
    API_USER_AGENT,
    BRAVE_API_KEY,
    FETCH_TIMEOUT,
    FOLLOW_PDF_LINKS,
    GOOGLE_API_KEY,
    GOOGLE_CSE_ID,
    MAX_PAGE_BYTES,
    MAX_PAGE_CHARS,
    MAX_PDF_PAGES,
    OPENALEX_API_KEY,
    PAGE_READER_KEY,
    PAGE_READER_URL,
    SEARCH_WEB_ENGINES,
    SEARXNG_URL,
    SERPER_API_KEY,
)
from plagiarism import cache, netguard, traffic

logger = logging.getLogger(__name__)

_shared_client: httpx.AsyncClient | None = None
_api_client: httpx.AsyncClient | None = None

_SKIP_EXTENSIONS = (
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".mp4", ".mp3", ".zip", ".rar",
    ".ppt", ".pptx", ".xls", ".xlsx", ".exe",
)
_BLOCK_TAGS_RE = re.compile(
    r"<(script|style|noscript|svg|nav|footer|header|form|aside|iframe)\b.*?</\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_BREAK_TAGS_RE = re.compile(r"<(?:br|/p|/div|/li|/h[1-6]|/tr|/section|/article)\b[^>]*>", re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")
_WIKI_HOST_RE = re.compile(r"^([a-z\-]+)(?:\.m)?\.wikipedia\.org$")
_META_RE = re.compile(r"<meta\b[^>]*>", re.IGNORECASE)
# Caracteres de control: no son texto y rompen el informe DOCX (XML). \x0c (salto de página) -> línea.
_CONTROL_RE = re.compile("[\x00-\x08\x0b\x0e-\x1f\x7f￾￿]")
_ATTR_RE = re.compile(r"""([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
# Una página de repositorio o revista con menos texto que esto es una ficha: se busca su PDF.
_LANDING_PAGE_CHARS = 6000
# Con menos texto visible que esto, la página probablemente se arma con JavaScript (AliExpress,
# Temu, muchas tiendas y foros): se lee el estado que trae embebido y, si hay lector, se renderiza.
_SPA_PAGE_CHARS = 1500
_EMPTY_PAGE_CHARS = 400
_BLOCKED_STATUSES = (403,)  # el sitio rechaza la descarga directa (antibots, Cloudflare)
# Pantallas de inicio de sesión o de verificación de cuenta a las que un sitio redirige en vez de
# mostrar la página. No son la fuente: no se comparan ni se intenta saltarlas con el lector.
_LOGIN_PATH_RE = re.compile(
    r"/(?:gz/account-verification|account-verification|authwall|login|log-in|signin|sign-in|sign_in|"
    r"iniciar-sesion|ingresar|lgz/login|accounts/login|captcha|checkpoint)(?:/|$)",
    re.IGNORECASE,
)
_LOGIN_TEXT_RE = re.compile(
    r"para continuar,? ingresa|inicia sesi[oó]n para (?:continuar|ver)|ingresa a tu cuenta para|"
    r"debes iniciar sesi[oó]n|sign in to (?:continue|view)|log in to (?:continue|view)|"
    r"please (?:log|sign) in to",
    re.IGNORECASE,
)
_LOGIN_TEXT_MAX = 1500  # una pantalla de acceso tiene poco texto
# Lo que se guarda en la caché en lugar del texto de una página que pide iniciar sesión.
LOGIN_WALL_MARK = "[[antiplagio: la pagina pide iniciar sesion]]"
_BLOCKED_PAGES: dict[str, str] = {}  # url -> motivo ("login"), en memoria
_MAX_BLOCKED_PAGES = 5000
# Anuncios que los buscadores mezclan con los resultados (bing.com/aclick...): no son páginas.
_AD_URL_RE = re.compile(
    r"^https?://(?:[\w-]+\.)*(?:bing\.com/(?:aclick|aclk)\b|google\.[a-z.]+/aclk\b|googleadservices\.com/|"
    r"doubleclick\.net/|duckduckgo\.com/y\.js\b|r\.search\.yahoo\.com/cbclk)",
    re.IGNORECASE,
)

_SCRIPT_RE = re.compile(r"<script\b([^>]*)>(.*?)</script\s*>", re.IGNORECASE | re.DOTALL)
_TYPE_ATTR_RE = re.compile(r"""\btype\s*=\s*["']?([^"'\s>]+)""", re.IGNORECASE)
# Estado inicial de aplicaciones JavaScript: window.__PRELOADED_STATE__ = {...}, window.runParams = {...}
_STATE_ASSIGN_RE = re.compile(r"(?:\bwindow\.[A-Za-z_$][\w$]*|\b__[A-Za-z0-9_]+__)\s*=\s*(?=[{\[])")
_STATE_SCRIPT_TYPES = {"", "text/javascript", "application/javascript", "module", "application/json"}
_META_TEXT_NAMES = {"description", "og:description", "twitter:description"}
# Campos de texto de los datos estructurados (schema.org): descripción de un producto, cuerpo de
# una noticia, pregunta y respuestas de un foro, reseñas.
_LD_TEXT_KEYS = {"description", "articlebody", "text", "reviewbody", "abstract"}
_CODE_HINT_RE = re.compile(r"function\s*\(|=>|\{\s*\"|\bvar\(|\bpx;|@media|\\u00[0-9a-f]{2}", re.IGNORECASE)
_NON_WORD_RE = re.compile(r"[\W_]+")
_MAX_EXTRA_CHARS = 40000
_MAX_STATE_STRINGS = 4000

# Enlaces de lectores (markdown) y su cabecera.
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\((?:[^()\s]|\([^)]*\))*\)")
_READER_HEADER_RE = re.compile(r"^(?:Title|URL Source|Published Time|Markdown Content|Warning):.*$", re.MULTILINE)

# Motores de ddgs que no son buscadores web (Wikipedia se consulta por su API oficial).
_NOT_WEB_ENGINES = {"wikipedia", "grokipedia"}

_VUFIND_BASES = {
    "alicia": "https://alicia.concytec.gob.pe/vufind",
    "lareferencia": "https://www.lareferencia.info/vufind",
}


async def get_client() -> httpx.AsyncClient:
    """Cliente con apariencia de navegador para descargar páginas web."""
    global _shared_client
    if _shared_client is None:
        _shared_client = httpx.AsyncClient(
            timeout=httpx.Timeout(FETCH_TIMEOUT, connect=8.0),
            limits=httpx.Limits(max_connections=40, max_keepalive_connections=20),
            follow_redirects=True,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml,application/pdf;q=0.9,*/*;q=0.5",
                "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
            },
            # Enlaces del documento y sitios a escanear vienen de afuera: solo direcciones públicas,
            # también en cada redirección.
            event_hooks={"request": [netguard.guard_request]},
        )
    return _shared_client


async def get_api_client() -> httpx.AsyncClient:
    """Cliente identificado como bot para APIs públicas (Wikipedia lo exige)."""
    global _api_client
    if _api_client is None:
        _api_client = httpx.AsyncClient(
            timeout=httpx.Timeout(20.0, connect=8.0),
            limits=httpx.Limits(max_connections=40, max_keepalive_connections=20),
            follow_redirects=True,
            headers={"User-Agent": API_USER_AGENT, "Accept": "application/json"},
        )
    return _api_client


async def close_client():
    global _shared_client, _api_client
    for client in (_shared_client, _api_client):
        if client:
            await client.aclose()
    _shared_client = None
    _api_client = None


def normalize_url(url: str) -> str:
    """URL canónica para deduplicar: sin fragmento, host en minúsculas, sin "/" final."""
    try:
        parsed = urlsplit((url or "").strip())
    except Exception:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    netloc = parsed.netloc.lower()
    if netloc.endswith(".m.wikipedia.org"):
        netloc = netloc.replace(".m.wikipedia.org", ".wikipedia.org")
    path = parsed.path.rstrip("/")
    return urlunsplit(("https" if parsed.scheme.lower() == "https" else "http", netloc, path, parsed.query, ""))


def sanitize_text(text: str) -> str:
    """Quita caracteres de control (conserva saltos de línea y tabulaciones)."""
    return _CONTROL_RE.sub(" ", (text or "").replace("\x0c", "\n"))


def _clean_markup(value: str) -> str:
    return re.sub(r"\s+", " ", sanitize_text(unescape(_TAG_RE.sub(" ", value or "")))).strip()


async def _get_json(url: str, params: dict, headers: dict | None = None, retries: int = 1) -> dict:
    """GET a una API pública con un reintento ante límites de velocidad (429) o errores 5xx."""
    client = await get_api_client()
    for attempt in range(retries + 1):
        r = await client.get(url, params=params, headers=headers)
        if (r.status_code == 429 or r.status_code >= 500) and attempt < retries:
            retry_after = r.headers.get("retry-after", "")
            wait = float(retry_after) if retry_after.isdigit() else 1.5 * (attempt + 1)
            await asyncio.sleep(min(wait, 8.0))
            continue
        r.raise_for_status()
        return r.json()
    return {}


async def _post_json(url: str, payload: dict, headers: dict | None = None, retries: int = 1) -> dict:
    client = await get_api_client()
    for attempt in range(retries + 1):
        r = await client.post(url, json=payload, headers=headers)
        if (r.status_code == 429 or r.status_code >= 500) and attempt < retries:
            await asyncio.sleep(1.5 * (attempt + 1))
            continue
        r.raise_for_status()
        return r.json()
    return {}


def _web_judge(results: list[dict] | None) -> bool | None:
    """Buscadores sin clave: un "sin resultados" no se cuenta como éxito ni como fallo."""
    if results is None:
        return False
    return True if results else None


async def _cached(
    cache_key: str,
    query: str,
    fetch,
    *,
    limiter: str,
    cache_empty: bool,
    judge=None,
    quota: bool = False,
) -> list[dict] | None:
    """Caché -> deduplicación en vuelo -> cupo diario -> turno del proveedor -> petición."""
    cached = await cache.aget_search(cache_key, query)
    if cached is not None:
        return cached

    async def leader():
        if quota and not await traffic.take_quota(limiter):
            raise traffic.Unavailable(f"{limiter}: cupo diario agotado")
        results = await traffic.call(limiter, fetch, judge=judge)
        if results is not None and (results or cache_empty):
            await cache.aput_search(cache_key, query, results)
        return results

    return await traffic.single_flight(f"search|{cache_key}|{query}", leader)


# --------------------------------------------------------------------------- web

@functools.lru_cache(maxsize=1)
def web_engines() -> tuple[str, ...]:
    """Buscadores de SEARCH_WEB_ENGINES que la versión instalada de ddgs ofrece de verdad.

    ddgs desactiva los motores que dejan de funcionar (en la 9.16: google, bing y yandex) y,
    si se le pide uno desactivado, busca en silencio en otros elegidos al azar: el informe
    diría "Google" sin serlo. Esos motores se omiten con un aviso; si un ddgs futuro los
    reactiva, vuelven a usarse solos.
    """
    try:
        from ddgs.engines import ENGINES
        offered = set(ENGINES.get("text", {})) - _NOT_WEB_ENGINES
    except Exception as exc:  # otra versión de ddgs: se usa la lista tal cual
        logger.info("no se pudo leer la lista de motores de ddgs: %s", exc)
        return tuple(SEARCH_WEB_ENGINES)
    engines = tuple(e for e in SEARCH_WEB_ENGINES if e in offered)
    missing = [e for e in SEARCH_WEB_ENGINES if e not in offered]
    if missing:
        logger.warning("ddgs no ofrece %s (desactivados en la versión instalada); buscadores sin clave: %s",
                       ", ".join(missing), ", ".join(engines) or "ninguno")
    if not engines and offered:
        engines = tuple(sorted(offered))
        logger.warning("SEARCH_WEB_ENGINES no tiene motores disponibles; se usan %s", ", ".join(engines))
    return engines


def usable_url(url: str) -> bool:
    return (url or "").strip().lower().startswith(("http://", "https://"))


def is_ad_url(url: str) -> bool:
    """Enlace de un anuncio del buscador (no es una página con contenido)."""
    return bool(_AD_URL_RE.match((url or "").strip()))


def login_wall(url: str, final_url: str, visible_text: str) -> bool:
    """¿El sitio respondió con una pantalla de inicio de sesión o de verificación de cuenta?

    Señales: una redirección a una dirección de acceso (/login, /gz/account-verification...)
    que no es la pedida, o una página corta cuyo texto pide iniciar sesión para continuar.
    """
    try:
        asked = urlsplit(url).path
        got = urlsplit(final_url or url).path
    except ValueError:
        return False
    if _LOGIN_PATH_RE.search(got) and not _LOGIN_PATH_RE.search(asked):
        return True
    return looks_like_login_wall(visible_text)


def looks_like_login_wall(text: str) -> bool:
    return bool(text) and len(text) <= _LOGIN_TEXT_MAX and bool(_LOGIN_TEXT_RE.search(text))


def page_block_reason(url: str) -> str:
    """Por qué no se pudo leer la página ("login": pide iniciar sesión), o ""."""
    return _BLOCKED_PAGES.get(url, "")


def _page_result(url: str, text: str | None) -> str | None:
    """Texto que recibe el análisis: una pantalla de inicio de sesión no es la página ("")."""
    if text is not None and (text == LOGIN_WALL_MARK or looks_like_login_wall(text)):
        if len(_BLOCKED_PAGES) >= _MAX_BLOCKED_PAGES:
            _BLOCKED_PAGES.clear()
        _BLOCKED_PAGES[url] = "login"
        return ""
    return text


async def search_web_engine(query: str, engine: str, num_results: int, region: str) -> list[dict] | None:
    """Un buscador concreto vía ddgs. Las respuestas vacías no se guardan: en servidores
    compartidos un "sin resultados" suele ser un bloqueo encubierto."""

    def _sync() -> list[dict] | None:
        try:
            from ddgs import DDGS
            raw = DDGS(timeout=10).text(query, max_results=num_results, backend=engine, region=region) or []
        except Exception as exc:
            if "no results" in str(exc).lower():
                return []
            logger.info("web search failed (%s): %s", engine, exc)
            return None
        results = [
            {"url": r.get("href", ""), "title": r.get("title", ""), "snippet": r.get("body", ""), "provider": f"web:{engine}"}
            for r in raw if usable_url(r.get("href", ""))
        ]
        if raw and not results:
            # Brave entrega enlaces cifrados (/go/v1/...) que solo su propia página sabe abrir:
            # cuenta como fallo, así el motor se pausa y la consulta pasa al siguiente.
            logger.info("web search (%s): ningún resultado trae una URL utilizable", engine)
            return None
        # Los anuncios (bing.com/aclick...) se descartan; una respuesta con solo anuncios es "sin resultados".
        return [r for r in results if not is_ad_url(r["url"])][:num_results]

    async def fetch():
        # ddgs es bloqueante: corre en el grupo de hilos de red, no en el de la base de datos.
        return await traffic.run_in("net", _sync)

    return await _cached(f"web:{engine}:{region}:{num_results}", query, fetch,
                         limiter=f"web:{engine}", cache_empty=False, judge=_web_judge)


async def search_serper(query: str, num_results: int, lang: str) -> list[dict] | None:
    """Resultados de Google vía Serper (https://serper.dev). Admite frases exactas entre comillas."""
    if not SERPER_API_KEY:
        return None

    async def fetch():
        try:
            data = await _post_json(
                "https://google.serper.dev/search",
                {"q": query, "num": min(max(num_results, 1), 10), "hl": lang},
                headers={"X-API-KEY": SERPER_API_KEY},
            )
        except Exception as exc:
            logger.info("serper failed: %s", exc)
            return None
        return [
            {"url": i.get("link", ""), "title": i.get("title", ""), "snippet": i.get("snippet", ""), "provider": "serper"}
            for i in data.get("organic", [])
        ]

    return await _cached(f"serper:{lang}:{num_results}", query, fetch, limiter="serper", cache_empty=True, quota=True)


async def search_brave_api(query: str, num_results: int, lang: str) -> list[dict] | None:
    if not BRAVE_API_KEY:
        return None

    async def fetch():
        try:
            data = await _get_json(
                "https://api.search.brave.com/res/v1/web/search",
                {"q": query, "count": min(num_results, 20), "search_lang": lang},
                headers={"X-Subscription-Token": BRAVE_API_KEY},
            )
            items = data.get("web", {}).get("results", [])
        except Exception as exc:
            logger.info("brave api failed: %s", exc)
            return None
        return [
            {"url": i.get("url", ""), "title": i.get("title", ""), "snippet": _clean_markup(i.get("description", "")), "provider": "brave_api"}
            for i in items
        ]

    return await _cached(f"brave_api:{lang}:{num_results}", query, fetch, limiter="brave_api", cache_empty=True, quota=True)


async def search_google_cse(query: str, num_results: int) -> list[dict] | None:
    if not (GOOGLE_API_KEY and GOOGLE_CSE_ID):
        return None

    async def fetch():
        try:
            data = await _get_json(
                "https://www.googleapis.com/customsearch/v1",
                {"key": GOOGLE_API_KEY, "cx": GOOGLE_CSE_ID, "q": query, "num": min(num_results, 10)},
            )
            items = data.get("items", [])
        except Exception as exc:
            logger.info("google cse failed: %s", exc)
            return None
        return [
            {"url": i.get("link", ""), "title": i.get("title", ""), "snippet": i.get("snippet", ""), "provider": "google_cse"}
            for i in items
        ]

    return await _cached(f"google_cse:{num_results}", query, fetch, limiter="google_cse", cache_empty=True, quota=True)


async def search_searxng(query: str, num_results: int, lang: str) -> list[dict] | None:
    """Instancia SearXNG propia (debe tener activado el formato JSON en settings.yml)."""
    if not SEARXNG_URL:
        return None

    async def fetch():
        try:
            data = await _get_json(f"{SEARXNG_URL}/search", {"q": query, "format": "json", "language": lang, "safesearch": 0})
        except Exception as exc:
            logger.info("searxng failed: %s", exc)
            return None
        return [
            {"url": i.get("url", ""), "title": i.get("title", ""), "snippet": _clean_markup(i.get("content", "")), "provider": "searxng"}
            for i in data.get("results", [])[:num_results]
        ]

    return await _cached(f"searxng:{lang}:{num_results}", query, fetch, limiter="searxng", cache_empty=False, judge=_web_judge)


# --------------------------------------------------------------------------- académico

def _openalex_abstract(inverted: dict | None) -> str:
    if not inverted:
        return ""
    positions: list[tuple[int, str]] = []
    for word, idxs in inverted.items():
        for i in idxs:
            positions.append((i, word))
    positions.sort()
    return " ".join(w for _, w in positions)


async def search_openalex(query: str, num_results: int = 5) -> list[dict] | None:
    async def fetch():
        try:
            data = await _get_json(
                "https://api.openalex.org/works",
                {
                    "search": query,
                    "per-page": num_results,
                    "select": "id,doi,title,abstract_inverted_index,primary_location,open_access",
                    **({"api_key": OPENALEX_API_KEY} if OPENALEX_API_KEY else {}),
                },
            )
            works = data.get("results", [])
        except Exception as exc:
            logger.info("openalex failed: %s", exc)
            return None
        results = []
        for w in works:
            abstract = _openalex_abstract(w.get("abstract_inverted_index"))
            title = w.get("title") or ""
            landing = ((w.get("primary_location") or {}).get("landing_page_url")) or w.get("doi") or w.get("id") or ""
            if abstract:
                results.append({
                    "url": landing, "title": title, "snippet": abstract[:300],
                    "content": f"{title}. {abstract}", "provider": "openalex",
                })
            oa_url = (w.get("open_access") or {}).get("oa_url")
            if oa_url and oa_url != landing:
                # Versión de acceso abierto: se descarga el texto completo (a menudo PDF).
                results.append({"url": oa_url, "title": title, "snippet": abstract[:300], "provider": "openalex_oa"})
        return results

    return await _cached(f"openalex:{num_results}", query, fetch, limiter="openalex", cache_empty=True)


async def search_crossref(query: str, num_results: int = 5) -> list[dict] | None:
    async def fetch():
        try:
            data = await _get_json(
                "https://api.crossref.org/works",
                {"query.bibliographic": query, "rows": num_results, "select": "DOI,title,abstract,URL"},
            )
            items = data.get("message", {}).get("items", [])
        except Exception as exc:
            logger.info("crossref failed: %s", exc)
            return None
        results = []
        for item in items:
            abstract = _clean_markup(item.get("abstract", ""))
            if not abstract:
                continue
            title = (item.get("title") or [""])[0]
            results.append({
                "url": item.get("URL") or f"https://doi.org/{item.get('DOI', '')}",
                "title": title, "snippet": abstract[:300],
                "content": f"{title}. {abstract}", "provider": "crossref",
            })
        return results

    return await _cached(f"crossref:{num_results}", query, fetch, limiter="crossref", cache_empty=True)


async def search_vufind(name: str, query: str, num_results: int = 5) -> list[dict] | None:
    """Repositorios con VuFind (ALICIA, LA Referencia): tesis y artículos con su resumen.

    Admite frase exacta entre comillas. El resumen se compara directamente; el texto
    completo se obtiene descargando la ficha del repositorio y su PDF (citation_pdf_url).
    """
    base = _VUFIND_BASES[name]

    async def fetch():
        try:
            data = await _get_json(
                f"{base}/api/v1/search",
                {"lookfor": query, "type": "AllFields", "limit": num_results,
                 "field[]": ["id", "title", "summary", "urls"]},
            )
        except Exception as exc:
            logger.info("%s failed: %s", name, exc)
            return None
        if data.get("status") not in (None, "OK"):
            return None
        results = []
        for rec in data.get("records", []) or []:
            title = _clean_markup(rec.get("title") or "")
            summary = _clean_markup(" ".join(rec.get("summary") or []))
            links = [u.get("url") for u in (rec.get("urls") or []) if isinstance(u, dict) and u.get("url")]
            rec_id = rec.get("id")
            url = links[0] if links else (f"{base}/Record/{quote(str(rec_id), safe='')}" if rec_id else "")
            if not url:
                continue
            item = {"url": url, "title": title, "snippet": summary[:300], "provider": name}
            if summary:
                item["content"] = f"{title}. {summary}"
            results.append(item)
        return results

    return await _cached(f"{name}:{num_results}", query, fetch, limiter=name, cache_empty=True)


# --------------------------------------------------------------------------- wikipedia

async def wikipedia_article_text(lang: str, title: str) -> str | None:
    url = f"https://{lang}.wikipedia.org/wiki/{quote(title.replace(' ', '_'))}"
    cached = await cache.aget_page(url)
    if cached is not None:
        return cached

    async def request():
        try:
            data = await _get_json(
                f"https://{lang}.wikipedia.org/w/api.php",
                {"action": "query", "prop": "extracts", "explaintext": 1, "redirects": 1,
                 "titles": title, "format": "json", "formatversion": 2},
            )
            return data.get("query", {}).get("pages", [])
        except Exception as exc:
            logger.info("wikipedia extract failed: %s", exc)
            return None

    async def leader():
        pages = await traffic.call("wikipedia", request)
        if pages is None:
            return None
        text = sanitize_text((pages[0].get("extract") or "")[:MAX_PAGE_CHARS]) if pages else ""
        await cache.aput_page(url, text)
        return text

    try:
        return await traffic.single_flight(f"page|{url}", leader)
    except (traffic.Unavailable, traffic.Busy):
        return None


async def search_wikipedia(query: str, lang: str, num_results: int = 3) -> list[dict] | None:
    """Búsqueda en Wikipedia. Con la consulta entre comillas busca la frase exacta."""

    async def fetch():
        try:
            data = await _get_json(
                f"https://{lang}.wikipedia.org/w/api.php",
                {"action": "query", "list": "search", "srsearch": query, "srlimit": num_results,
                        "format": "json", "formatversion": 2},
            )
            hits = data.get("query", {}).get("search", [])
        except Exception as exc:
            logger.info("wikipedia search failed: %s", exc)
            return None
        return [
            {
                "url": f"https://{lang}.wikipedia.org/wiki/{quote(h['title'].replace(' ', '_'))}",
                "title": f"{h['title']} - Wikipedia",
                "snippet": _clean_markup(h.get("snippet", "")),
                "provider": "wikipedia",
            }
            for h in hits
        ]

    return await _cached(f"wikipedia:{lang}:{num_results}", query, fetch, limiter="wikipedia", cache_empty=True)


# --------------------------------------------------------------------------- descarga

def _visible_text(html: str) -> str:
    html = _BLOCK_TAGS_RE.sub(" ", html)
    html = re.sub(r"<!--.*?-->", " ", html, flags=re.DOTALL)
    html = _BREAK_TAGS_RE.sub("\n", html)
    text = unescape(_TAG_RE.sub(" ", html))
    lines = [re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in text.split("\n")]
    # Las líneas muy cortas suelen ser menús, botones o pies de página.
    lines = [line for line in lines if len(line) >= 25]
    return "\n".join(lines)[:MAX_PAGE_CHARS]


def _tag_attrs(tag: str) -> dict[str, str]:
    return {m.group(1).lower(): (m.group(2) if m.group(2) is not None else m.group(3) or "")
            for m in _ATTR_RE.finditer(tag)}


def _as_prose(raw: str, min_chars: int) -> str:
    """El valor como texto legible (sin etiquetas HTML), o "" si parece código, una URL o un rótulo."""
    if "<" in raw and ">" in raw:
        raw = _TAG_RE.sub(" ", _BREAK_TAGS_RE.sub("\n", raw))
    lines = (re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in sanitize_text(unescape(raw)).split("\n"))
    text = "\n".join(line for line in lines if line)
    if len(text) < min_chars or text.count(" ") < min_chars // 10:
        return ""
    if text.startswith(("http://", "https://", "data:", "/", "{", "[")) or _CODE_HINT_RE.search(text):
        return ""
    if sum(ch.isalpha() for ch in text) < 0.6 * len(text):
        return ""
    return text


def _collect_strings(value, out: list[str], keys: set[str] | None, depth: int = 0) -> None:
    """Cadenas de un JSON: las de los campos `keys` o, con keys=None, todas."""
    if depth > 40 or len(out) >= _MAX_STATE_STRINGS:
        return
    if isinstance(value, dict):
        for k, v in value.items():
            if keys is not None and isinstance(v, str):
                if str(k).lower() in keys:
                    out.append(v)
            else:
                _collect_strings(v, out, keys, depth + 1)
    elif isinstance(value, list):
        for v in value:
            _collect_strings(v, out, keys, depth + 1)
    elif keys is None and isinstance(value, str):
        out.append(value)


def _json_values(script: str):
    """Objetos JSON de un <script>: el bloque completo o las asignaciones window.X = {...}."""
    stripped = script.strip()
    if stripped[:1] in "{[":
        try:
            yield json.loads(stripped)
            return
        except ValueError:
            pass
    decoder = json.JSONDecoder()
    for m in _STATE_ASSIGN_RE.finditer(script):
        try:
            yield decoder.raw_decode(script, m.end())[0]
        except ValueError:  # objeto de JavaScript que no es JSON válido
            continue


def _declared_text(html: str, visible: str) -> str:
    """Texto que la página declara aparte del visible.

    - meta description y og:description;
    - datos estructurados JSON-LD (productos, noticias, preguntas y respuestas, reseñas);
    - si casi no hay texto visible (página armada con JavaScript), el estado inicial que la
      aplicación trae embebido: __NEXT_DATA__, __PRELOADED_STATE__, window.runParams...

    Solo se agregan frases que no están ya en el texto visible.
    """
    spa = len(visible) < _SPA_PAGE_CHARS
    found: list[tuple[str, int]] = []  # (cadena, longitud mínima para aceptarla)
    for tag in _META_RE.findall(html[:400000]):
        attrs = _tag_attrs(tag)
        name = (attrs.get("name") or attrs.get("property") or "").lower()
        if name in _META_TEXT_NAMES and attrs.get("content"):
            found.append((attrs["content"], 40))

    for attrs_raw, body in _SCRIPT_RE.findall(html):
        type_match = _TYPE_ATTR_RE.search(attrs_raw)
        script_type = type_match.group(1).lower() if type_match else ""
        if script_type == "application/ld+json":
            keys, min_chars = _LD_TEXT_KEYS, 40
        elif spa and script_type in _STATE_SCRIPT_TYPES:
            keys, min_chars = None, 80
        else:
            continue
        strings: list[str] = []
        for value in _json_values(body):
            _collect_strings(value, strings, keys)
        found.extend((s, min_chars) for s in strings)

    # Solo letras y números: "frase uno. | Frase dos" (og:description) equivale a "frase uno.\nFrase dos".
    flat_visible = _NON_WORD_RE.sub(" ", visible).lower()
    seen: set[str] = set()
    parts: list[str] = []
    size = 0
    for raw, min_chars in found:
        text = _as_prose(raw, min_chars)
        if not text:
            continue
        key = _NON_WORD_RE.sub(" ", text[:160]).lower().strip()
        if key in seen or key in flat_visible:
            continue
        seen.add(key)
        parts.append(text)
        size += len(text)
        if size >= _MAX_EXTRA_CHARS:
            break
    return "\n".join(parts)


def extract_page_text(html: str) -> tuple[str, str]:
    """(texto visible, texto declarado por la página para buscadores o embebido por su JavaScript)."""
    visible = _visible_text(html)
    return visible, _declared_text(html, visible)


def extract_text_from_html(html: str) -> str:
    visible, declared = extract_page_text(html)
    return "\n".join(t for t in (visible, declared) if t)[:MAX_PAGE_CHARS]


def citation_pdf_url(html: str, base_url: str) -> str | None:
    """Enlace al PDF completo que declaran DSpace, OJS y otros repositorios (etiqueta citation_pdf_url)."""
    for tag in _META_RE.findall(html[:400000]):
        attrs = _tag_attrs(tag)
        if (attrs.get("name") or "").lower() == "citation_pdf_url" and attrs.get("content"):
            try:
                return urljoin(base_url, unescape(attrs["content"].strip()))
            except ValueError:  # URL mal formada en la página
                return None
    return None


# PDFium no admite llamadas simultáneas desde varios hilos: se serializa (es ~20 veces
# más rápido que pdfplumber, así que la espera es mínima).
_PDFIUM_LOCK = threading.Lock()


def _extract_pdf_pdfium(content: bytes) -> str:
    import pypdfium2 as pdfium

    parts: list[str] = []
    size = 0
    with _PDFIUM_LOCK:
        doc = pdfium.PdfDocument(content)
        try:
            for i in range(min(len(doc), MAX_PDF_PAGES)):
                page = doc[i]
                textpage = page.get_textpage()
                try:
                    text = textpage.get_text_range() or ""
                finally:
                    textpage.close()
                    page.close()
                parts.append(text)
                size += len(text)
                if size >= MAX_PAGE_CHARS:
                    break
        finally:
            doc.close()
    text = "\n\n".join(parts).replace("\r\n", "\n")
    # PDFium marca con U+FFFE (o \x02) el guion de una palabra partida a fin de línea
    # ("poe￾sía"): se quita para recuperar la palabra completa ("poesía").
    return text.replace("￾", "").replace("\x02", "")[:MAX_PAGE_CHARS]


def _extract_pdf_bytes(content: bytes) -> str:
    """Texto de un PDF descargado, limitado a MAX_PDF_PAGES páginas y MAX_PAGE_CHARS caracteres."""
    try:
        text = _extract_pdf_pdfium(content)
        if text.strip():
            return text
    except Exception as exc:
        logger.info("pdfium no pudo leer el PDF, se usa pdfplumber: %s", exc)
    try:
        import io
        import pdfplumber

        parts: list[str] = []
        size = 0
        with pdfplumber.open(io.BytesIO(content)) as pdf:
            for page in pdf.pages[:MAX_PDF_PAGES]:
                text = page.extract_text() or ""
                parts.append(text)
                size += len(text)
                if size >= MAX_PAGE_CHARS:
                    break
        return "\n\n".join(parts)[:MAX_PAGE_CHARS]
    except Exception as exc:
        logger.info("pdf extraction failed: %s", exc)
        return ""


async def _download(url: str):
    """Descarga cruda. Devuelve (estado, código, content_type, cuerpo, codificación, url_final) o None si falló."""
    client = await get_client()
    try:
        async with client.stream("GET", url) as response:
            status = response.status_code
            final_url = str(response.url)
            if 400 <= status < 500 and status not in (408, 425, 429):
                # Error permanente (404, 403, 410...): no se reintenta; se usa el fragmento del buscador.
                return "gone", status, "", b"", "", final_url
            response.raise_for_status()
            content_type = response.headers.get("content-type", "").lower()
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > MAX_PAGE_BYTES:
                    break
                chunks.append(chunk)
            return "ok", status, content_type, b"".join(chunks), response.encoding or "utf-8", final_url
    except netguard.BlockedAddress as exc:
        logger.info("descarga rechazada (%s): %s", url, exc)
        return "gone", 0, "", b"", "", url
    except Exception as exc:
        logger.debug("fetch failed %s: %s", url, exc)
        return None


def _clean_reader_text(raw: str) -> str:
    """Texto devuelto por el lector (markdown): sin cabecera, imágenes ni direcciones de enlaces."""
    text = _READER_HEADER_RE.sub("", raw or "")
    text = _MD_LINK_RE.sub(r"\1", _MD_IMAGE_RE.sub(" ", text))
    lines = (re.sub(r"[ \t\r\f\v]+", " ", line).strip(" #*>|") for line in sanitize_text(text).split("\n"))
    return "\n".join(line for line in lines if len(line) >= 25)[:MAX_PAGE_CHARS]


async def read_with_browser(url: str) -> str | None:
    """Texto de la página renderizada por el lector con navegador (PAGE_READER_URL).

    None si no hay lector, está en pausa, sin turno o falló (la página se reintentará); ""
    si el lector tampoco pudo abrirla (el sitio lo bloqueó).
    """
    if not PAGE_READER_URL:
        return None

    async def request() -> str | None:
        client = await get_api_client()
        headers = {"Accept": "text/plain", "X-Return-Format": "text"}
        if PAGE_READER_KEY:
            headers["Authorization"] = f"Bearer {PAGE_READER_KEY}"
        try:
            r = await client.get(f"{PAGE_READER_URL}{url}", headers=headers,
                                 timeout=httpx.Timeout(25.0, connect=8.0))
        except Exception as exc:
            logger.info("lector con navegador falló (%s): %s", url, exc)
            return None
        if r.status_code in (402, 429) or r.status_code >= 500:
            logger.info("lector con navegador respondió %s (%s)", r.status_code, url)
            return None
        if r.status_code != 200 or "Target URL returned error" in r.text[:2000]:
            return ""  # el sitio también rechazó al navegador
        return _clean_reader_text(r.text)

    try:
        if not await traffic.take_quota("reader"):
            return None
        return await traffic.call("reader", request)
    except (traffic.Unavailable, traffic.Busy):
        return None


async def _fetch_uncached(url: str, follow_pdf: bool, use_reader: bool = True) -> str | None:
    """Descarga y extrae el texto sin usar la caché. None si no se pudo (se reintentará).

    use_reader: si la página llega bloqueada o vacía, leerla con el navegador remoto (PAGE_READER_URL).
    """
    host = urlsplit(url).netloc.lower()
    try:
        # Turno por sitio (no saturar un mismo servidor) y del total de descargas del servidor.
        fetched = await traffic.call(
            f"host:{host}",
            lambda: traffic.call("fetch", lambda: _download(url)),
            judge=lambda r: r is not None,
        )
    except (traffic.Unavailable, traffic.Busy):
        return None
    if fetched is None:
        return None
    state, status, content_type, body, encoding, final_url = fetched
    if state == "gone":
        if status == 401:
            return LOGIN_WALL_MARK  # pide credenciales: no se intenta leerla de otra forma
        if status in _BLOCKED_STATUSES and PAGE_READER_URL and use_reader:
            # El sitio rechaza la descarga directa (antibots): se intenta con un navegador.
            return await read_with_browser(url)
        return ""

    if "pdf" in content_type or body[:5] == b"%PDF-":
        return await asyncio.to_thread(_extract_pdf_bytes, body)
    if "html" in content_type or "xml" in content_type or "text/plain" in content_type or not content_type:
        try:
            decoded = body.decode(encoding, errors="replace")
        except LookupError:
            decoded = body.decode("utf-8", errors="replace")
        if "text/plain" in content_type:
            return decoded[:MAX_PAGE_CHARS]
        visible, declared = await asyncio.to_thread(extract_page_text, decoded)
        if login_wall(url, final_url, visible):
            # El sitio pide iniciar sesión (o verificar la cuenta) a los programas: no se intenta
            # saltar ese control; el análisis compara lo que los buscadores muestran de la página.
            logger.info("%s pide iniciar sesión (%s): se usan los fragmentos de los buscadores", url, final_url)
            return LOGIN_WALL_MARK
        text = "\n".join(t for t in (visible, declared) if t)[:MAX_PAGE_CHARS]
        if follow_pdf and len(visible) < _LANDING_PAGE_CHARS:
            # Ficha de tesis o artículo: el texto completo está en el PDF enlazado.
            pdf_url = citation_pdf_url(decoded, final_url)
            pdf_key = normalize_url(pdf_url or "")
            if pdf_key and pdf_key not in (normalize_url(url), normalize_url(final_url)):
                pdf_text = await traffic.single_flight(f"pdf|{pdf_url}", lambda: _fetch_uncached(pdf_url, False, False))
                if pdf_text and len(pdf_text) > len(text):
                    text = f"{text}\n\n{pdf_text}"[:MAX_PAGE_CHARS]
        if PAGE_READER_URL and use_reader and len(text) < _EMPTY_PAGE_CHARS:
            # Página armada con JavaScript (AliExpress, Temu...): llega casi vacía.
            rendered = await read_with_browser(url)
            if rendered is None:
                return None  # el lector no respondió: no se guarda la página vacía, se reintentará
            if len(rendered) > len(text):
                text = rendered
        return text
    return ""


async def fetch_page_text(url: str) -> str | None:
    """Texto de la página (con caché). None si no se pudo descargar (se reintentará)."""
    parsed = urlsplit(url)
    wiki = _WIKI_HOST_RE.match(parsed.netloc)
    if wiki and parsed.path.startswith("/wiki/"):
        # Wikipedia bloquea navegadores simulados; se usa su API oficial.
        return await wikipedia_article_text(wiki.group(1), unquote(parsed.path[len("/wiki/"):]).replace("_", " "))

    cached = await cache.aget_page(url)
    # Con lector configurado, una página guardada vacía (bloqueada o armada con JavaScript) se
    # vuelve a intentar: así activar el lector sirve también para las fuentes ya vistas.
    if cached is not None and (cached.strip() or not PAGE_READER_URL):
        # La caché puede tener textos guardados antes de limpiarlos, o la pantalla de acceso que
        # guardaron versiones anteriores en vez de la página.
        return _page_result(url, sanitize_text(cached))

    if parsed.path.lower().endswith(_SKIP_EXTENSIONS):
        return ""

    async def leader():
        text = await _fetch_uncached(url, FOLLOW_PDF_LINKS)
        if text is not None:
            text = sanitize_text(text)
            await cache.aput_page(url, text)
        return text

    return _page_result(url, await traffic.single_flight(f"page|{url}", leader))
