"""Escaneo de sitios web: otras páginas de un sitio sobre los mismos temas del documento,
halladas sin usar buscadores.

Un buscador general devuelve pocas páginas por consulta y, sin una API con clave, puede
bloquear al servidor. Cuando una página coincide con el documento, es habitual que el mismo
sitio (un blog, un portal educativo, una página institucional) tenga más páginas de las que
se copió. Para cada sitio se descubren páginas candidatas con:

1. Su buscador interno: la API pública de WordPress (/wp-json/wp/v2/search) y la búsqueda
   del feed de Blogger (/feeds/posts/summary?q=), que cubren gran parte de los blogs.
2. Su mapa del sitio (sitemap.xml o el que declare robots.txt): direcciones cuyas palabras
   coinciden con las palabras clave del documento.
3. Los enlaces internos de la página donde ya hubo coincidencia (o de la portada).

Se respetan robots.txt y el ritmo por sitio de plagiarism.traffic, y solo se escanean sitios
públicos (plagiarism.netguard). Las páginas halladas se descargan y comparan como cualquier
otra fuente.
"""

import asyncio
import json
import logging
import re
import zlib
from dataclasses import dataclass, field
from html import unescape
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

from plagiarism import netguard, traffic
from plagiarism.search import get_client, normalize_url
from plagiarism.text_utils import content_stem, is_content_word, normalize_token

logger = logging.getLogger(__name__)

_LOC_RE = re.compile(r"<loc>\s*(?:<!\[CDATA\[)?\s*([^<\s\]]+)\s*(?:\]\]>)?\s*</loc>", re.IGNORECASE)
_ANCHOR_RE = re.compile(r"<a\b[^>]*?\bhref\s*=\s*([\"'])(.*?)\1[^>]*>(.*?)</a\s*>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)
# Direcciones que no son un artículo: listados, autores, paginación, búsqueda, cuentas y archivos.
_SKIP_PATH_RE = re.compile(
    r"/(?:tag|tags|etiqueta|etiquetas|category|categoria|categorias|author|autor|page|feed|wp-content|"
    r"wp-admin|wp-json|wp-login\.php|cdn-cgi|search|buscar|busqueda|login|cart|carrito|cuenta|account|"
    r"comments)(?:/|$)|\.(?:jpe?g|png|gif|webp|svg|css|js|zip|rar|mp3|mp4|xml|json|ico|woff2?)$",
    re.IGNORECASE)
_SKIP_QUERY_RE = re.compile(r"(?:^|&)(?:replytocom|share|print|amp|output|format|lang)=", re.IGNORECASE)
_MAX_SITEMAP_FILES = 4
_MAX_SITEMAP_URLS = 30000
_MAX_SITEMAP_BYTES = 5 * 1024 * 1024  # un sitemap estándar de 50 000 direcciones pesa ~5 MB
_MAX_PAGE_BYTES = 3 * 1024 * 1024
_SEARCH_METHODS = ("wordpress", "blogger")
_ROBOTS: dict[str, RobotFileParser | None] = {}


@dataclass
class ScanResult:
    site: str  # nombre del sitio (host)
    pages: list[dict] = field(default_factory=list)  # {"url", "title", "method", "score"}
    methods: list[str] = field(default_factory=list)  # métodos que aportaron páginas
    note: str = ""  # por qué no hubo páginas, si no las hubo


def site_parts(site: str) -> tuple[str, str, str]:
    """(host, base "https://host", url completa) de un sitio escrito como dominio o como URL."""
    raw = (site or "").strip()
    parts = urlsplit(raw if "://" in raw else f"https://{raw}")
    host = (parts.hostname or "").lower()
    scheme = parts.scheme.lower() if parts.scheme.lower() in ("http", "https") else "https"
    base = f"{scheme}://{parts.netloc.lower()}" if host else ""
    full = urlunsplit((scheme, parts.netloc.lower(), parts.path, parts.query, "")) if host else ""
    return host, base, full


def _same_site(host: str, other: str) -> bool:
    strip = lambda h: h[4:] if h.startswith("www.") else h  # noqa: E731
    return strip(host) == strip(other)


async def _get(url: str, max_bytes: int, accept: str | None = None):
    """(código, content_type, cuerpo, url_final), o None si no hubo respuesta.

    Usa el turno por sitio de las descargas: el escaneo nunca satura un sitio.
    """
    host = urlsplit(url).netloc.lower()

    async def request():
        client = await get_client()
        headers = {"Accept": accept} if accept else None
        async with client.stream("GET", url, headers=headers) as response:
            chunks: list[bytes] = []
            size = 0
            if response.status_code == 200:
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > max_bytes:
                        break
                    chunks.append(chunk)
            return (response.status_code, response.headers.get("content-type", "").lower(),
                    b"".join(chunks), str(response.url))

    try:
        return await traffic.call(f"host:{host}", lambda: traffic.call("fetch", request),
                                  judge=lambda res: res is not None)
    except (traffic.Unavailable, traffic.Busy):
        return None


async def _robots(base: str) -> RobotFileParser | None:
    """Reglas de robots.txt del sitio (None si no tiene)."""
    if base in _ROBOTS:
        return _ROBOTS[base]
    res = await _get(f"{base}/robots.txt", 512 * 1024, accept="text/plain")
    parser: RobotFileParser | None = None
    if res and res[0] == 200 and "html" not in res[1]:
        parser = RobotFileParser()
        parser.parse(res[2].decode("utf-8", errors="replace").splitlines())
    elif res and res[0] in (401, 403):
        parser = RobotFileParser()
        parser.disallow_all = True
    if len(_ROBOTS) > 2000:
        _ROBOTS.clear()
    _ROBOTS[base] = parser
    return parser


def _allowed(robots: RobotFileParser | None, url: str) -> bool:
    if robots is None:
        return True
    try:
        return robots.can_fetch("*", url)
    except Exception:
        return True


def _page_url(url: str, host: str) -> str:
    """URL de una página del mismo sitio que puede ser un artículo, normalizada ("" si no)."""
    try:
        parts = urlsplit(unescape(url or "").strip())
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https") or not _same_site(host, (parts.hostname or "").lower()):
        return ""
    if len(parts.path) <= 1 or _SKIP_PATH_RE.search(parts.path) or _SKIP_QUERY_RE.search(parts.query):
        return ""
    return normalize_url(urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, "")))


def terms(text: str) -> set[str]:
    """Raíces de las palabras con contenido de un texto, una URL o un título."""
    return {content_stem(w) for w in (normalize_token(m.group()) for m in _WORD_RE.finditer(text or ""))
            if is_content_word(w)}


def _url_terms(url: str) -> set[str]:
    parts = urlsplit(url)
    return terms(unquote(f"{parts.path} {parts.query}"))


async def _site_search(base: str, host: str, queries: list[str]) -> tuple[list[dict], str]:
    """Buscador interno del sitio: WordPress y, si no lo es, Blogger. Devuelve (páginas, método)."""
    pages: list[dict] = []
    for q in queries:
        res = await _get(f"{base}/wp-json/wp/v2/search?search={quote(q)}&per_page=10&_fields=url,title",
                         1024 * 1024, accept="application/json")
        if not res or res[0] != 200 or "json" not in res[1]:
            break  # no es WordPress o tiene la API cerrada
        try:
            data = json.loads(res[2])
        except ValueError:
            break
        if not isinstance(data, list):
            break
        for item in data:
            if isinstance(item, dict) and isinstance(item.get("url"), str):
                url = _page_url(item["url"], host)
                if url:
                    pages.append({"url": url, "title": unescape(str(item.get("title") or ""))[:220],
                                  "method": "wordpress"})
    else:
        return pages, "wordpress"
    if pages:
        return pages, "wordpress"

    for q in queries:
        res = await _get(f"{base}/feeds/posts/summary?alt=json&max-results=10&q={quote(q)}",
                         2 * 1024 * 1024, accept="application/json")
        if not res or res[0] != 200 or "json" not in res[1]:
            break  # no es un blog de Blogger
        try:
            feed = json.loads(res[2]).get("feed") or {}
        except (ValueError, AttributeError):
            break
        for entry in feed.get("entry") or []:
            link = next((link.get("href") for link in entry.get("link") or []
                         if isinstance(link, dict) and link.get("rel") == "alternate"), "")
            url = _page_url(link or "", host)
            if url:
                title = entry.get("title", {}).get("$t", "") if isinstance(entry.get("title"), dict) else ""
                pages.append({"url": url, "title": unescape(title)[:220], "method": "blogger"})
    return pages, "blogger" if pages else ""


def _decode(body: bytes) -> str:
    if body[:2] == b"\x1f\x8b":  # sitemap.xml.gz
        try:
            body = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(body, _MAX_SITEMAP_BYTES)
        except zlib.error:
            return ""
    return body.decode("utf-8", errors="replace")


def _sitemap_priority(url: str) -> tuple:
    """Primero los mapas de artículos y páginas; al final imágenes, etiquetas o productos."""
    u = url.lower()
    good = any(k in u for k in ("post", "page", "article", "articulo", "blog", "entrada", "noticia", "news"))
    bad = any(k in u for k in ("image", "video", "tag", "categor", "author", "product", "attachment"))
    return bad, not good, u


async def _sitemap_urls(base: str, robots: RobotFileParser | None) -> list[str]:
    declared = list(dict.fromkeys(robots.site_maps() or [])) if robots else []
    queue = declared or [f"{base}/sitemap.xml", f"{base}/sitemap_index.xml", f"{base}/wp-sitemap.xml"]
    seen: set[str] = set()
    urls: list[str] = []
    files = 0
    while queue and files < _MAX_SITEMAP_FILES and len(urls) < _MAX_SITEMAP_URLS:
        sitemap = queue.pop(0)
        if sitemap in seen:
            continue
        seen.add(sitemap)
        files += 1
        res = await _get(sitemap, _MAX_SITEMAP_BYTES, accept="application/xml,text/xml;q=0.9,*/*;q=0.5")
        if not res or res[0] != 200:
            continue
        text = await asyncio.to_thread(_decode, res[2])
        locs = [unescape(u) for u in _LOC_RE.findall(text)]
        if "<sitemapindex" in text[:4000].lower():
            queue = sorted(locs, key=_sitemap_priority)[:8] + queue
        else:
            urls.extend(locs)
    return urls[:_MAX_SITEMAP_URLS]


async def _links(page_url: str, host: str) -> list[dict]:
    """Enlaces internos de una página, con el texto del enlace como título."""
    res = await _get(page_url, _MAX_PAGE_BYTES, accept="text/html")
    if not res or res[0] != 200 or "html" not in res[1]:
        return []
    html = res[2].decode("utf-8", errors="replace")
    out: list[dict] = []
    for m in _ANCHOR_RE.finditer(html):
        url = _page_url(urljoin(res[3], unescape(m.group(2))), host)
        if url:
            text = " ".join(unescape(_TAG_RE.sub(" ", m.group(3))).split())[:200]
            out.append({"url": url, "title": text, "method": "enlaces"})
    return out


def _rank(found: list[dict], keywords: set[str], exclude: set[str], robots, limit: int) -> list[dict]:
    """Páginas más relacionadas con el documento: palabras clave en su dirección o su título.

    Lo que devolvió el buscador interno del sitio ya contiene las palabras buscadas: suma 2.
    """
    best: dict[str, dict] = {}
    for page in found:
        url = page["url"]
        if url in exclude:
            continue
        score = len((_url_terms(url) | terms(page.get("title", ""))) & keywords)
        if page["method"] in _SEARCH_METHODS:
            score += 2
        if url not in best or score > best[url]["score"]:
            best[url] = {**page, "score": score}
    ranked = sorted((p for p in best.values() if p["score"] >= 2), key=lambda p: (-p["score"], p["url"]))
    return [p for p in ranked if _allowed(robots, p["url"])][:limit]


async def discover(site: str, keywords: set[str], queries: list[str], limit: int,
                   seed_url: str = "", exclude: set[str] | frozenset = frozenset()) -> ScanResult:
    """Páginas de `site` (dominio o URL) relacionadas con el documento, sin buscadores.

    keywords: raíces de las palabras clave del documento (ver terms). queries: búsquedas
    cortas para el buscador interno del sitio. seed_url: página del sitio donde ya hubo
    coincidencia (se leen sus enlaces). exclude: direcciones ya comparadas.
    """
    host, base, _ = site_parts(site)
    result = ScanResult(site=host)
    if not host or not await netguard.is_public_host(host):
        result.note = "no es una dirección pública de internet"
        return result
    robots = await _robots(base)
    if robots is not None and robots.disallow_all:
        result.note = "el sitio no permite que se lo rastree (robots.txt)"
        return result

    searched, links, sitemap = await asyncio.gather(
        _site_search(base, host, queries[:3]), _links(seed_url or f"{base}/", host), _sitemap_urls(base, robots),
        return_exceptions=True)
    for name, value in (("buscador interno", searched), ("enlaces", links), ("mapa del sitio", sitemap)):
        if isinstance(value, BaseException):
            logger.info("escaneo de %s (%s) falló: %r", host, name, value)
    searched = [] if isinstance(searched, BaseException) else searched[0]
    links = [] if isinstance(links, BaseException) else links
    sitemap = [] if isinstance(sitemap, BaseException) else sitemap

    def rank() -> list[dict]:
        # En un hilo: un mapa del sitio puede tener decenas de miles de direcciones.
        found = searched + links + [{"url": u, "title": "", "method": "sitemap"}
                                    for u in (_page_url(x, host) for x in sitemap) if u]
        return _rank(found, keywords, set(exclude), robots, limit)

    found = len(searched) + len(links) + len(sitemap)
    result.pages = await asyncio.to_thread(rank)
    result.methods = sorted({p["method"] for p in result.pages})
    if not result.pages:
        result.note = ("no tiene páginas sobre los temas del documento" if found
                       else "no se pudo leer su buscador, su mapa del sitio ni sus enlaces")
    logger.info("escaneo de %s: %d páginas (%s) de %d candidatas", host, len(result.pages),
                ", ".join(result.methods) or "-", found)
    return result
