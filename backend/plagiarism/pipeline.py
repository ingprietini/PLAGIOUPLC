"""Análisis de plagio en varias pasadas y con varios proveedores.

Pasada 1 - Fuentes conocidas y búsqueda amplia.
           a) Sin salir a internet: fuentes recordadas de revisiones anteriores del
              mismo texto e índice local (páginas, PDFs y resúmenes que la plataforma ya
              descargó para otros análisis, y documentos previos si ENABLE_REPOSITORY).
           b) Solo las oraciones que siguen sin fuente se buscan fuera: una API con
              clave (Serper, Brave, Google CSE o SearXNG) o, si no hay, varios
              buscadores web; frases exactas en Wikipedia; palabras clave en OpenAlex,
              Crossref, Wikipedia y repositorios de tesis de Perú y Latinoamérica
              (ALICIA, LA Referencia); y búsqueda dirigida (site:) en tiendas en línea,
              sitios de tareas, foros y blogs (SITE_SEARCH_DOMAINS), que casi nunca salen
              entre los primeros resultados de una búsqueda general.
Pasada 2 - Reintento: las consultas web que fallaron se repiten si queda algún
           buscador activo.
Pasada 3 - Búsqueda dirigida: las oraciones que aún no tienen fuente se buscan como
           frase exacta en la web, en Wikipedia y en los repositorios, por palabras
           clave en las bases académicas y en otros grupos de tiendas, tareas y foros.
Pasada 4 - Verificación: reintento de descargas fallidas.

Uso masivo: cada petición pasa por plagiarism.traffic (ritmo y simultaneidad por
proveedor compartidos por todos los análisis, pausa global de los proveedores que
fallan, deduplicación de consultas idénticas en curso y cupos diarios). Cada página
descargada alimenta el índice local, así que las búsquedas externas disminuyen a
medida que la plataforma se usa.

Consistencia: caché de búsquedas y páginas, memoria de fuentes por texto y orden
determinista (nunca depende de qué respuesta de red llega primero). Las fuentes
encontradas nunca se pierden entre revisiones; el índice puede aportar fuentes nuevas.
"""

import asyncio
import hashlib
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable
from urllib.parse import urlsplit

from config import (
    ANALYSIS_TIME_BUDGET,
    BRAVE_API_KEY,
    ENABLE_ALICIA,
    ENABLE_CROSSREF,
    ENABLE_LAREFERENCIA,
    ENABLE_LOCAL_INDEX,
    ENABLE_OPENALEX,
    ENABLE_REPOSITORY,
    ENABLE_WIKIPEDIA,
    ENGINES_PER_QUERY,
    EXCLUDE_BIBLIOGRAPHY,
    FETCH_CALL_TIMEOUT,
    FETCH_CONCURRENCY,
    FETCH_ROUND_TIMEOUT,
    GOOGLE_API_KEY,
    GOOGLE_CSE_ID,
    LOCAL_INDEX_MAX_CANDIDATES,
    MAX_API_QUERIES,
    MAX_QUERIES_PASS1,
    MAX_QUERIES_PASS3,
    MAX_REPOSITORY_FULLTEXT,
    MAX_REPOSITORY_QUERIES,
    MAX_RESULTS_PER_QUERY,
    MAX_SITE_QUERIES,
    MAX_SITE_SOURCES,
    MAX_SOURCES_TO_CHECK,
    MAX_WIKI_PHRASE_QUERIES,
    PROVIDER_MAX_WAIT,
    SEARCH_CALL_TIMEOUT,
    SEARCH_CONCURRENCY,
    SEARCH_ROUND_TIMEOUT,
    SEARXNG_URL,
    SERPER_API_KEY,
    SITE_SEARCH_DOMAINS,
    SITES_PER_QUERY,
    SOURCE_FLAG_COVERAGE,
)
from plagiarism import cache, sites, source_index, traffic
from plagiarism.alignment import PreparedDocument, SourceMatch, compare, prepare_document
from plagiarism.search import (
    fetch_page_text,
    normalize_url,
    search_brave_api,
    search_crossref,
    search_google_cse,
    search_openalex,
    search_searxng,
    search_serper,
    search_vufind,
    search_web_engine,
    search_wikipedia,
    web_engines,
)
from plagiarism.text_utils import (
    STOP_WORDS,
    count_evasion_marks,
    is_content_word,
    strip_bibliography,
    text_fingerprint,
)

logger = logging.getLogger(__name__)

ProgressFn = Callable[..., Awaitable[None]]

LOCAL_PROVIDER = "indice_local"
_REPOSITORY_DOC_CANDIDATES = 10  # documentos previos comparados por análisis (ENABLE_REPOSITORY)
_ACADEMIC_PROVIDERS = {"openalex", "openalex_oa", "crossref", "alicia", "lareferencia"}
# Proveedores cuyo texto completo (tesis, artículo abierto) se descarga aunque ya haya resumen.
_FULLTEXT_PROVIDERS = {"openalex_oa", "alicia", "lareferencia"}
# Proveedores que entregan resúmenes: se guardan en el índice local para reutilizarlos.
_ABSTRACT_PROVIDERS = {"openalex", "crossref", "alicia", "lareferencia"}
_ACADEMIC_HOST_HINTS = (
    ".edu", "scielo", "redalyc", "dialnet", "researchgate", "academia.edu", "repositorio", "repository",
    "handle.net", "doi.org", "springer", "sciencedirect", "elsevier", "core.ac.uk", "arxiv", "semanticscholar",
    "revistas", "journal", "ojs", "tesis", "thesis", "alicia.concytec", "renati", "redib", "latindex",
    "lareferencia",
)
# Palabras completas de la ruta que indican una publicación (DSpace, OJS, repositorios). Se comparan
# palabras y no fragmentos: "tesis" no debe coincidir con "fotosintesis" o "hipotesis".
_ACADEMIC_PATH_WORDS = {"tesis", "thesis", "theses", "journal", "journals", "revistas", "ojs", "repositorio",
                        "repository", "bitstream", "handle"}
_WORD_SPLIT_RE = re.compile(r"[^a-z0-9]+")


def _academic_url(url: str) -> bool:
    parts = urlsplit(url.lower())
    if any(h in parts.netloc for h in _ACADEMIC_HOST_HINTS):
        return True
    return bool(set(_WORD_SPLIT_RE.split(parts.path)) & _ACADEMIC_PATH_WORDS)
SOURCE_TYPE_LABELS = {"web": "Internet", "academico": "Publicaciones académicas", "wikipedia": "Wikipedia",
                      "repositorio": "Documentos previos", **sites.SITE_TYPE_LABELS}
# Google (Serper, CSE) acepta "(site:a OR site:b ...)" en una consulta; los demás buscadores, un sitio.
_OR_SITE_PROVIDERS = {"serper", "google_cse"}
_SITE_PHRASE_WORDS = 12
_QUERY_SYNTAX_RE = re.compile(r"[\"()«»“”…]")
_NAMES = {
    "duckduckgo": "DuckDuckGo", "startpage": "Startpage", "google": "Google", "bing": "Bing", "yahoo": "Yahoo",
    "yandex": "Yandex", "brave": "Brave", "mojeek": "Mojeek",
    "serper": "Google (Serper)", "brave_api": "Brave Search API", "google_cse": "Google CSE", "searxng": "SearXNG",
    "openalex": "OpenAlex", "crossref": "Crossref", "wikipedia": "Wikipedia",
    "alicia": "ALICIA (repositorio nacional del Perú)", "lareferencia": "LA Referencia (repositorios de Latinoamérica)",
}


def _label(name: str) -> str:
    return _NAMES.get(name.split(":", 1)[-1], name)


@dataclass
class Candidate:
    url: str
    title: str = ""
    snippet: str = ""
    hits: int = 0
    providers: set[str] = field(default_factory=set)
    provided_content: str = ""  # texto entregado por una API (resumen, artículo)
    content: str | None = None  # texto descargado; None = no descargado o fallo
    fetch_failed: bool = False
    fulltext: bool = False  # descargar el texto completo aunque ya haya resumen (tesis, artículos abiertos)
    academic: bool = False  # resumen académico recuperado del índice local
    site: bool = False  # hallada por la búsqueda dirigida a tiendas, sitios de tareas y foros

    @property
    def source_type(self) -> str:
        if self.url.startswith("repositorio:"):
            return "repositorio"
        host = urlsplit(self.url).netloc
        if host.endswith("wikipedia.org") or "wikipedia" in self.providers:
            return "wikipedia"
        if self.academic or self.providers & _ACADEMIC_PROVIDERS:
            return "academico"
        # Tiendas, tareas y foros van antes que las pistas académicas de la URL: una ficha de
        # producto o un documento de Studocu puede tener "journal" o "tesis" en la dirección.
        category = sites.host_category(host)
        if category in sites.CATEGORIES_BEFORE_ACADEMIC:
            return category
        if _academic_url(self.url):
            return "academico"
        return category or "web"

    @property
    def needs_fetch(self) -> bool:
        return not self.provided_content or self.fulltext


@dataclass
class PlagiarismReport:
    sources: list[dict]
    stats: dict
    sources_checked: int
    passes: list[dict] = field(default_factory=list)


async def _noop(*_args, **_kwargs) -> None:
    return None


def _stable_rank(value: str) -> int:
    return int(hashlib.sha1(value.encode("utf-8")).hexdigest()[:8], 16)


# --------------------------------------------------------------------------- consultas

def _spread_pick(indices: list[int], k: int, score) -> list[int]:
    """Elige k elementos repartidos por todo el documento (el mejor de cada tramo)."""
    if k <= 0:
        return []
    if len(indices) <= k:
        return list(indices)
    picked = []
    total = len(indices)
    for j in range(k):
        bucket = indices[(j * total) // k:((j + 1) * total) // k]
        if bucket:
            picked.append(max(bucket, key=lambda i: (score(i), -i)))
    return picked


def _detect_language(doc: PreparedDocument) -> str:
    es = sum(1 for w in doc.tokens.words if w in ("de", "la", "que", "el", "los", "las", "del", "por", "para", "una", "con"))
    en = sum(1 for w in doc.tokens.words if w in ("the", "of", "and", "to", "is", "that", "for", "with", "are", "this"))
    return "en" if en > es else "es"


class _Analysis:
    def __init__(self, text: str, progress: ProgressFn, analysis_id: str | None):
        self.progress = progress
        self.analysis_id = analysis_id
        body, self.bibliography_excluded = strip_bibliography(text) if EXCLUDE_BIBLIOGRAPHY else (text, False)
        self.doc = prepare_document(body)
        self.text_hash = text_fingerprint(body)
        self.evasion = count_evasion_marks(body)
        self.lang = _detect_language(self.doc)
        self.region = "us-en" if self.lang == "en" else "es-es"
        self.candidates: dict[str, Candidate] = {}
        self.matches: dict[str, SourceMatch] = {}
        self.queried: set[str] = set()
        self.wiki_phrased: set[str] = set()
        self.passes: list[dict] = []
        # Límites de ESTE análisis (reparto justo entre análisis simultáneos). El límite global
        # por proveedor, compartido por todos, lo aplica plagiarism.traffic.
        self.web_sem = asyncio.Semaphore(max(1, SEARCH_CONCURRENCY))
        self.api_sem = asyncio.Semaphore(4)
        self.provider_sems = {"openalex": asyncio.Semaphore(1), "crossref": asyncio.Semaphore(2),
                              "wikipedia": asyncio.Semaphore(3), "alicia": asyncio.Semaphore(1),
                              "lareferencia": asyncio.Semaphore(1)}
        self.fetch_sem = asyncio.Semaphore(max(1, FETCH_CONCURRENCY))
        # Comparar textos usa CPU: se limita para no saturar servidores pequeños.
        self.compare_sem = asyncio.Semaphore(2)
        # APIs web con clave, en orden de preferencia: si una responde, no se usan los buscadores gratuitos.
        self.keyed = [(name, fn) for name, fn, enabled in (
            ("serper", lambda q: search_serper(q, MAX_RESULTS_PER_QUERY, self.lang), bool(SERPER_API_KEY)),
            ("brave_api", lambda q: search_brave_api(q, MAX_RESULTS_PER_QUERY, self.lang), bool(BRAVE_API_KEY)),
            ("google_cse", lambda q: search_google_cse(q, MAX_RESULTS_PER_QUERY), bool(GOOGLE_API_KEY and GOOGLE_CSE_ID)),
            ("searxng", lambda q: search_searxng(q, MAX_RESULTS_PER_QUERY, self.lang), bool(SEARXNG_URL)),
        ) if enabled]
        self.repositories = [name for name, enabled in (("alicia", ENABLE_ALICIA), ("lareferencia", ENABLE_LAREFERENCIA))
                             if enabled]
        self.engines = list(web_engines())
        self.engine_stats: dict[str, dict[str, int]] = {e: {"ok": 0, "fail": 0, "skipped": 0} for e in self.engines}
        self.keyed_stats: dict[str, dict[str, int]] = {}
        self.api_stats: dict[str, dict[str, int]] = {}
        self.web_queries_total = 0
        self.web_queries_ok = 0
        # Búsqueda dirigida a tiendas, sitios de tareas y foros: grupos de sitios, uno por consulta.
        self.site_groups = sites.chunk_groups(SITE_SEARCH_DOMAINS, SITES_PER_QUERY)
        self.site_stats = {"queries": 0, "answered": 0, "with_results": 0}
        self.site_jobs_made = 0
        self.busy = 0  # consultas omitidas porque el proveedor no tuvo turno libre a tiempo (carga)
        self.paused_announced: set[str] = set()
        self.local = {"candidates": 0, "remembered": 0, "repository": 0}
        self.searchable_count = 0
        self.pending_after_local: int | None = None
        self.fulltext_used = 0
        self.query_origin: dict[str, int] = {}
        self.current_pass = 0
        self.pct = 10
        self.deadline = time.monotonic() + ANALYSIS_TIME_BUDGET

    # ------------------------------------------------------------- utilidades
    def _sentence_ok(self, i: int) -> bool:
        s = self.doc.sentences[i]
        return s.end_token - s.start_token >= 10 and len(self.doc.sentence_stems[i]) >= 5

    def _broad_query(self, idx: int) -> str:
        s = self.doc.sentences[idx]
        end = min(s.end_token, s.start_token + 22)
        return self.doc.tokens.excerpt(self.doc.text, s.start_token, end, max_chars=220)

    def _exact_query(self, idx: int) -> str:
        s = self.doc.sentences[idx]
        length = s.end_token - s.start_token
        size = min(12, length)
        start = s.start_token + (length - size) // 2
        words = self.doc.tokens.excerpt(self.doc.text, start, start + size, max_chars=200).strip(" ,;:.")
        return f'"{words}"'

    def _site_phrase(self, idx: int) -> str:
        """Tramo central de la oración, sin comillas: deja lugar a los operadores site: (Google
        admite 32 palabras por consulta) y tolera cambios menores en el texto copiado."""
        s = self.doc.sentences[idx]
        length = s.end_token - s.start_token
        size = min(_SITE_PHRASE_WORDS, length)
        start = s.start_token + (length - size) // 2
        phrase = self.doc.tokens.excerpt(self.doc.text, start, start + size, max_chars=160)
        # Comillas y paréntesis del texto cambiarían el sentido de la consulta (frase exacta, grupos).
        return re.sub(r"\s+", " ", _QUERY_SYNTAX_RE.sub(" ", phrase)).strip(" ,;:.")

    def _site_jobs(self, indices: list[int], group_shift: int) -> list[tuple[int, tuple[str, ...], int]]:
        """Reparte los grupos de sitios entre las oraciones elegidas, por turnos (orden determinista)."""
        if not self.site_groups:
            return []
        jobs = []
        for j, idx in enumerate(indices):
            jobs.append((idx, self.site_groups[(j + group_shift) % len(self.site_groups)], self.site_jobs_made))
            self.site_jobs_made += 1
        return jobs

    def _content_words(self, idx: int) -> list[tuple[int, str]]:
        """Palabras con contenido de la oración (posición, forma original), sin repetir."""
        s = self.doc.sentences[idx]
        seen: set[str] = set()
        out: list[tuple[int, str]] = []
        for t in range(s.start_token, s.end_token):
            norm = self.doc.tokens.words[t]
            if not is_content_word(norm) or norm in seen or norm in STOP_WORDS:
                continue
            seen.add(norm)
            a, b = self.doc.tokens.spans[t]
            out.append((t, self.doc.text[a:b]))
        return out

    def _keyword_query(self, idx: int) -> str:
        """Palabras con contenido de la oración, en su forma original (para APIs académicas)."""
        return " ".join(w for _, w in self._content_words(idx)[:10])

    def _repo_query(self, idx: int) -> str:
        """Cinco palabras distintivas: los repositorios (VuFind) exigen que aparezcan todas."""
        words = [(t, w) for t, w in self._content_words(idx)
                 if len(w) >= 4 and not w.lower().endswith("mente")]
        best = sorted(words, key=lambda tw: (-len(tw[1]), tw[0]))[:5]
        return " ".join(w for _, w in sorted(best)) if len(best) >= 3 else ""

    def _sentence_coverage(self, idx: int, covered: set[int]) -> float:
        s = self.doc.sentences[idx]
        return sum(1 for p in range(s.start_token, s.end_token) if p in covered) / max(1, s.end_token - s.start_token)

    def _add_results(self, results: list[dict], site: bool = False) -> None:
        for r in results:
            url = normalize_url(r.get("url", ""))
            if not url:
                continue
            cand = self.candidates.get(url)
            if cand is None:
                cand = self.candidates[url] = Candidate(url=url)
            cand.site = cand.site or site
            cand.hits += 1
            if r.get("provider"):
                cand.providers.add(r["provider"])
            title = (r.get("title") or "")[:220]
            if title and (not cand.title or title < cand.title):
                cand.title = title
            if len(r.get("snippet") or "") > len(cand.snippet):
                cand.snippet = r["snippet"][:1500]
            if len(r.get("content") or "") > len(cand.provided_content):
                cand.provided_content = r["content"]

    # ------------------------------------------------------------- actividad en vivo
    def _register_query(self, query: str, idx: int) -> str:
        """Recuerda qué oración del documento origina cada consulta (para mostrarla en vivo)."""
        if query and query not in self.query_origin:
            self.query_origin[query] = idx
        return query

    def _position(self, query: str) -> dict | None:
        idx = self.query_origin.get(query)
        if idx is None:
            return None
        s = self.doc.sentences[idx]
        start = self.doc.tokens.spans[s.start_token][0]
        end = self.doc.tokens.spans[s.end_token - 1][1]
        return {
            "start": start,
            "end": end,
            "percent": round(start * 100 / max(1, len(self.doc.text)), 1),
            "sentence": idx + 1,
            "sentences": len(self.doc.sentences),
            "text": self.doc.tokens.excerpt(self.doc.text, s.start_token, s.end_token, max_chars=260),
        }

    async def _activity(self, message: str, **activity) -> None:
        activity.setdefault("pass", self.current_pass)
        activity["found_sources"] = sum(1 for m in self.matches.values() if m.covered_words)
        await self.progress(self.pct, message, activity)

    async def _announce_pause(self, name: str) -> None:
        """Avisa una vez por análisis que un proveedor quedó en pausa global."""
        if name in self.paused_announced or traffic.available(name):
            return
        self.paused_announced.add(name)
        label = _label(name)
        await self._activity(f"{label} no responde; se pausa para todos los análisis.", stage="search",
                             provider=name.split(":", 1)[-1], log=f"{label} no responde: se pausa y se usan los demás")

    def _remaining(self, cap: float) -> float:
        return max(1.0, min(cap, self.deadline - time.monotonic()))

    async def _gather_with_deadline(self, tasks: list[asyncio.Task], timeout: float, on_done) -> int:
        """Espera las tareas hasta `timeout` s; cancela las que no terminaron. Devuelve cuántas se cancelaron."""
        pending = set(tasks)
        end = time.monotonic() + timeout
        done_count = 0
        while pending:
            remaining = end - time.monotonic()
            if remaining <= 0:
                break
            finished, pending = await asyncio.wait(pending, timeout=min(remaining, 3.0),
                                                   return_when=asyncio.FIRST_COMPLETED)
            done_count += len(finished)
            await on_done(done_count, len(tasks))
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        return len(pending)

    # ------------------------------------------------------------- búsqueda
    async def _attempt(self, factory) -> tuple[str, list[dict] | None]:
        """Una consulta con tiempo máximo. Estado: ok, empty, fail o skipped (no se intentó)."""
        try:
            res = await asyncio.wait_for(factory(), PROVIDER_MAX_WAIT + SEARCH_CALL_TIMEOUT)
        except traffic.Busy:
            self.busy += 1
            return "skipped", None
        except traffic.Unavailable:
            return "skipped", None
        except asyncio.TimeoutError:
            return "fail", None
        except Exception as exc:  # una consulta nunca debe romper el análisis
            logger.info("consulta fallida: %s", exc)
            return "fail", None
        if res is None:
            return "fail", None
        return ("ok" if res else "empty"), res

    def _engine_order(self, query: str) -> list[str]:
        alive = [e for e in self.engines if traffic.available(f"web:{e}")]
        if not alive:
            return []
        shift = _stable_rank(query) % len(alive)
        return alive[shift:] + alive[:shift]

    def _keyed_available(self) -> list[tuple[str, Callable]]:
        return [(n, fn) for n, fn in self.keyed if traffic.available(n) and not traffic.quota_exhausted(n)]

    def _web_available(self) -> bool:
        return bool(self._keyed_available() or self._engine_order(""))

    async def _web_query(
        self,
        query: str,
        strict_empty: bool,
        need: int = ENGINES_PER_QUERY,
        max_attempts: int | None = None,
        scope: str | None = None,
    ) -> tuple[bool, list[dict]]:
        """Busca la consulta en la web.

        1) Una API con clave (pensadas para volumen): si responde, basta con ella.
        2) Si no hay o están en pausa, buscadores gratuitos hasta obtener resultados de
           `need` de ellos (ENGINES_PER_QUERY), saltando los que están en pausa global.

        scope: sitios a los que se limita la consulta (búsqueda dirigida), para mostrarlo en vivo.
        """
        position = self._position(query)
        max_attempts = max_attempts or need + 2
        where = ""
        extra: dict = {}
        if scope:
            shown = scope if scope.count(",") < 2 else ", ".join(scope.split(", ")[:2]) + "…"
            where, extra = f" solo en {shown}", {"sites": scope}
        for name, search in self._keyed_available():
            async with self.web_sem:
                await self._activity(
                    f"Buscando en {_label(name)}{where}...", stage="search", provider=name, fragment=query,
                    position=position, log=f"Buscando en {_label(name)}{where}: «{query[:70]}…»", **extra,
                )
                status, res = await self._attempt(lambda: search(query))
            stats = self.keyed_stats.setdefault(name, {"ok": 0, "fail": 0, "skipped": 0})
            if status in ("ok", "empty"):
                stats["ok"] += 1
                return True, list(res or [])
            stats["fail" if status == "fail" else "skipped"] += 1
            await self._announce_pause(name)

        collected: list[dict] = []
        engines_with_results = 0
        attempts = 0
        any_response = False
        for engine in self._engine_order(query):
            if engines_with_results >= need or attempts >= max_attempts:
                break
            name = f"web:{engine}"
            if not traffic.available(name):
                continue
            attempts += 1
            async with self.web_sem:
                await self._activity(
                    f"Buscando en {_label(engine)}{where}...", stage="search", provider=engine, fragment=query,
                    position=position, log=f"Buscando en {_label(engine)}{where}: «{query[:70]}…»", **extra,
                )
                status, res = await self._attempt(
                    lambda e=engine: search_web_engine(query, e, MAX_RESULTS_PER_QUERY, self.region))
            stats = self.engine_stats[engine]
            if status == "ok":
                stats["ok"] += 1
                engines_with_results += 1
                any_response = True
                collected.extend(res)
            elif status == "empty" and not strict_empty:
                any_response = True
            elif status == "skipped":
                stats["skipped"] += 1
            else:
                stats["fail"] += 1
                if status == "empty":
                    # Sin resultados para una frase de 20 palabras suele ser un bloqueo encubierto.
                    traffic.record(name, False, "sin resultados")
                await self._announce_pause(name)
        return any_response, collected

    async def _site_search(self, idx: int, group: tuple[str, ...], turn: int) -> tuple[bool, list[dict]]:
        """Busca un tramo de la oración solo en un grupo de sitios (tiendas, tareas, foros).

        Con Google vía Serper o CSE, el grupo entero va en una consulta (site:a OR site:b...).
        Los buscadores sin clave no aceptan OR: cada consulta va a un sitio del grupo, por turnos.
        Que no haya resultados es lo normal (el texto no está en esos sitios): no cuenta como fallo.
        """
        phrase = self._site_phrase(idx)
        keyed = self._keyed_available()
        if keyed and keyed[0][0] in _OR_SITE_PROVIDERS and len(group) > 1:
            query, scope = f"{phrase} ({' OR '.join('site:' + d for d in group)})", ", ".join(group)
        else:
            domain = group[turn % len(group)]
            query, scope = f"{phrase} site:{domain}", domain
        self._register_query(query, idx)
        return await self._web_query(query, strict_empty=False, need=1, max_attempts=2, scope=scope)

    async def _api_query(self, name: str, query: str, factory, label: str | None = None) -> list[dict]:
        stats = self.api_stats.setdefault(name, {"ok": 0, "fail": 0, "skipped": 0})
        if not traffic.available(name):
            stats["skipped"] += 1
            return []
        label = label or _label(name)
        async with self.provider_sems.get(name, self.api_sem):
            await self._activity(
                f"Consultando {label}...",
                stage="search", provider=name, fragment=query, position=self._position(query),
                log=f"Consultando {label}: {query[:70]}",
            )
            status, res = await self._attempt(factory)
        if status == "skipped":
            stats["skipped"] += 1
        elif status == "fail":
            stats["fail"] += 1
            await self._announce_pause(name)
        else:
            stats["ok"] += 1
        return res or []

    async def _search_round(
        self,
        web_queries: list[str],
        api_queries: list[str],
        lo: int,
        hi: int,
        label: str,
        strict_empty: bool,
        phrase_queries: list[str] = (),
        repo_queries: list[str] = (),
        site_jobs: list[tuple[int, tuple[str, ...], int]] = (),
    ) -> list[str]:
        """Ejecuta una ronda de búsquedas con tiempo máximo; devuelve las consultas web fallidas.

        phrase_queries: frases exactas para Wikipedia. repo_queries: consultas para los
        repositorios de tesis. site_jobs: (oración, grupo de sitios, turno) de la búsqueda
        dirigida. Los resultados se incorporan en el orden de las consultas, no en el de llegada.
        """
        jobs: list[tuple[str, str, asyncio.Task]] = []
        for q in web_queries:
            jobs.append(("web", q, asyncio.create_task(self._web_query(q, strict_empty))))
        for idx, group, turn in site_jobs:
            jobs.append(("site", "", asyncio.create_task(self._site_search(idx, group, turn))))
        for q in phrase_queries:
            self.wiki_phrased.add(q)
            jobs.append(("api", q, asyncio.create_task(self._api_query(
                "wikipedia", q, lambda q=q: search_wikipedia(q, self.lang, 2), label="Wikipedia (frase exacta)"))))
        for q in api_queries:
            if ENABLE_OPENALEX:
                jobs.append(("api", q, asyncio.create_task(self._api_query("openalex", q, lambda q=q: search_openalex(q)))))
            if ENABLE_CROSSREF:
                jobs.append(("api", q, asyncio.create_task(self._api_query("crossref", q, lambda q=q: search_crossref(q)))))
            if ENABLE_WIKIPEDIA:
                jobs.append(("api", q, asyncio.create_task(
                    self._api_query("wikipedia", q, lambda q=q: search_wikipedia(q, self.lang)))))
        for q in repo_queries:
            for name in self.repositories:
                jobs.append(("api", q, asyncio.create_task(
                    self._api_query(name, q, lambda q=q, n=name: search_vufind(n, q, 4)))))

        async def on_done(done: int, total: int) -> None:
            self.pct = lo + (hi - lo) * done // max(1, total)
            await self.progress(self.pct, f"{label}: {done}/{total} búsquedas completadas")

        cancelled = await self._gather_with_deadline([t for _, _, t in jobs], self._remaining(SEARCH_ROUND_TIMEOUT), on_done)
        if cancelled:
            await self._activity(f"{label}: {cancelled} búsquedas tardaron demasiado y se omitieron.", stage="search",
                                 log=f"{cancelled} búsquedas superaron el tiempo máximo")

        failed: list[str] = []
        for kind, q, task in jobs:
            ok_task = task.done() and not task.cancelled() and task.exception() is None
            if task.done() and not task.cancelled() and task.exception() is not None:
                logger.warning("search job failed: %r", task.exception())
            result = task.result() if ok_task else None
            if kind == "web":
                self.queried.add(q)
                self.web_queries_total += 1
                ok, items = result if result else (False, [])
                if ok:
                    self.web_queries_ok += 1
                else:
                    failed.append(q)
                self._add_results(items)
            elif kind == "site":
                # No cuentan en "consultas web respondidas": que no haya resultados es lo normal.
                ok, items = result if result else (False, [])
                self.site_stats["queries"] += 1
                self.site_stats["answered"] += int(ok)
                self.site_stats["with_results"] += int(bool(items))
                self._add_results(items, site=True)
            elif result:
                self._add_results(result)
        return failed

    # ------------------------------------------------------------- fuentes conocidas
    async def _known_sources(self) -> list[str]:
        """Fuentes que no requieren buscar en internet: memoria del texto e índice local."""
        remembered = await cache.aget_remembered_sources(self.text_hash)
        self.local["remembered"] = len(remembered)
        self._add_results(remembered)
        urls = [normalize_url(r.get("url", "")) for r in remembered]

        limits: dict[str, int] = {}
        if ENABLE_LOCAL_INDEX:
            limits["page"] = LOCAL_INDEX_MAX_CANDIDATES
            limits["abstract"] = max(1, LOCAL_INDEX_MAX_CANDIDATES // 2)
        if ENABLE_REPOSITORY:
            limits["analysis"] = _REPOSITORY_DOC_CANDIDATES
        if not limits:
            return list(dict.fromkeys(u for u in urls if u))

        await self._activity("Buscando en el índice de fuentes de la plataforma...", stage="index",
                             log="Buscando en el índice de fuentes ya verificadas")
        try:
            hits = await traffic.run_in("db", source_index.find_candidates, self.doc.text, limits,
                                        {self.analysis_id} if self.analysis_id else set())
        except Exception as exc:
            logger.warning("local index lookup failed: %s", exc)
            hits = []
        self.local["candidates"] = len(hits)

        analysis_ids: list[str] = []
        for hit in hits:
            url = normalize_url(hit["ref"]) if hit["kind"] != "analysis" else ""
            if hit["kind"] == "page" and url:
                self._add_results([{"url": url, "title": hit["title"], "provider": LOCAL_PROVIDER}])
                urls.append(url)
            elif hit["kind"] == "abstract" and url:
                text = await cache.aget_page(source_index.ABSTRACT_PREFIX + hit["ref"])
                if text:
                    self._add_results([{"url": url, "title": hit["title"], "snippet": text[:300], "content": text,
                                        "provider": LOCAL_PROVIDER}])
                    self.candidates[url].academic = True
                    urls.append(url)
            elif hit["kind"] == "analysis":
                analysis_ids.append(hit["ref"])
        if analysis_ids:
            urls += await self._load_previous_documents(analysis_ids)
        if hits:
            await self._activity(f"El índice de la plataforma sugiere {len(hits)} fuentes ya conocidas",
                                 stage="index", total=len(hits),
                                 log=f"Índice local: {len(hits)} fuentes conocidas comparten frases con el texto")
        return list(dict.fromkeys(u for u in urls if u))

    async def _load_previous_documents(self, ids: list[str]) -> list[str]:
        """Documentos analizados antes (ENABLE_REPOSITORY) que comparten frases con este."""
        try:
            docs = await traffic.run_in("db", source_index.load_analyses, ids)
        except Exception as exc:
            logger.warning("repository load failed: %s", exc)
            return []

        def same_text(text: str) -> bool:
            return text_fingerprint(strip_bibliography(text)[0]) == self.text_hash

        urls: list[str] = []
        for doc_id in ids:  # en el orden del índice (más frases en común primero)
            d = docs.get(doc_id)
            if not d or not d["text"] or await asyncio.to_thread(same_text, d["text"]):
                continue  # el mismo documento analizado antes no es plagio de sí mismo
            url = f"repositorio:{doc_id}"
            date = d["created_at"].strftime("%d/%m/%Y") if d["created_at"] else ""
            cand = self.candidates.setdefault(url, Candidate(url=url))
            cand.title = f"Documento analizado previamente: {d['title'] or 'sin título'} {date}".strip()
            cand.provided_content = d["text"]
            cand.providers.add("repositorio")
            urls.append(url)
        self.local["repository"] = len(urls)
        return urls

    # ------------------------------------------------------------- descarga y comparación
    def _schedule_index(self, cand: Candidate, text: str | None) -> None:
        """Agrega lo descargado al índice local (en segundo plano) para futuros análisis."""
        if not ENABLE_LOCAL_INDEX or LOCAL_PROVIDER in cand.providers or cand.url.startswith("repositorio:"):
            return
        if text and len(text) >= source_index.MIN_INDEX_CHARS:
            traffic.background(source_index.add_document, "page", cand.url, cand.title or "", text)
        elif (cand.provided_content and cand.providers & _ABSTRACT_PROVIDERS
              and len(cand.provided_content) >= source_index.MIN_INDEX_CHARS):
            traffic.background(source_index.index_abstract, cand.url, cand.title or "", cand.provided_content)

    async def _fetch_and_compare(self, urls: list[str], lo: int, hi: int, label: str) -> None:
        """Descarga cada fuente y la compara con el documento (en un hilo aparte para no bloquear)."""
        total = len(urls)
        counter = {"n": 0}

        async def one(url: str) -> None:
            cand = self.candidates[url]
            text: str | None = None
            if cand.needs_fetch:
                async with self.fetch_sem:
                    counter["n"] += 1
                    await self._activity(
                        f"{label}: descargando fuente {counter['n']}/{total}",
                        stage="fetch", url=url, title=cand.title or url, done=counter["n"], total=total,
                        log=f"Descargando: {cand.title or url}"[:120],
                    )
                    try:
                        text = await asyncio.wait_for(fetch_page_text(url), FETCH_CALL_TIMEOUT)
                    except (asyncio.TimeoutError, Exception):
                        text = None
            elif url.startswith("repositorio:"):
                await self._activity("Comparando con documentos previos", stage="repository", title=cand.title,
                                     log=f"Repositorio: {cand.title}"[:120])
            cand.content = text
            cand.fetch_failed = cand.needs_fetch and text is None
            source_text = self._source_text(cand)
            if not source_text:
                self.matches.pop(url, None)
                return
            async with self.compare_sem:
                match = await asyncio.to_thread(compare, self.doc, url, cand.title or url, source_text)
            self.matches[url] = match
            self._schedule_index(cand, text)
            if match.covered_words:
                share = round(len(match.covered_words) * 100 / max(1, len(self.doc.tokens)), 1)
                await self._activity(
                    f"Coincidencia encontrada en {cand.title or url}",
                    stage="match", url=url, title=cand.title or url, similarity=share,
                    log=f"Coincidencia de {share}% con: {cand.title or url}"[:140],
                )

        async def on_done(done: int, total_: int) -> None:
            self.pct = lo + (hi - lo) * done // max(1, total_)
            await self.progress(self.pct, f"{label}: {done}/{total_} fuentes verificadas")

        tasks = [asyncio.create_task(one(u)) for u in urls]
        cancelled = await self._gather_with_deadline(tasks, self._remaining(FETCH_ROUND_TIMEOUT), on_done)
        if cancelled:
            # Las fuentes que no alcanzaron a verificarse se comparan con el fragmento del buscador.
            for url, task in zip(urls, tasks):
                if task.cancelled() and url not in self.matches:
                    cand = self.candidates[url]
                    cand.fetch_failed = True
                    if cand.snippet or cand.provided_content:
                        self.matches[url] = await asyncio.to_thread(
                            compare, self.doc, url, cand.title or url, self._source_text(cand))
            await self._activity(f"{label}: {cancelled} fuentes tardaron demasiado; se usó su fragmento.",
                                 stage="fetch", log=f"{cancelled} fuentes superaron el tiempo máximo")

    def _source_text(self, cand: Candidate) -> str:
        page = cand.content or ""
        parts = [page] if len(page) >= 400 else [page, cand.provided_content or cand.snippet]
        if cand.provided_content and cand.provided_content not in parts:
            parts.append(cand.provided_content)
        return "\n".join(p for p in parts if p).strip()

    def _covered(self) -> set[int]:
        covered: set[int] = set()
        for m in self.matches.values():
            covered |= m.covered_words
        return covered

    def _to_fetch(self) -> list[str]:
        ordered = sorted(self.candidates.values(), key=lambda c: (-c.hits, c.url))
        top = ordered[:MAX_SOURCES_TO_CHECK]
        # Tesis y artículos abiertos: se descarga el texto completo (vía su PDF) de los más
        # citados por las búsquedas; del resto se compara el resumen.
        for c in top:
            if self.fulltext_used >= MAX_REPOSITORY_FULLTEXT:
                break
            if (c.url not in self.matches and c.provided_content and not c.fulltext
                    and c.providers & _FULLTEXT_PROVIDERS):
                c.fulltext = True
                self.fulltext_used += 1
        selected = [c.url for c in top]
        # Lo hallado en tiendas, sitios de tareas y foros (búsqueda dirigida) tiene cupo propio: con
        # muchos candidatos, los artículos de la búsqueda general lo dejarían fuera.
        rest = ordered[MAX_SOURCES_TO_CHECK:]
        selected += [c.url for c in rest if c.site and c.needs_fetch and c.url not in self.matches][:MAX_SITE_SOURCES]
        # Las fuentes con texto entregado por una API no cuestan descargas: entran todas.
        selected += [c.url for c in rest if not c.needs_fetch]
        return [u for u in selected if u not in self.matches]

    # ------------------------------------------------------------- pasadas
    async def run(self) -> PlagiarismReport:
        doc = self.doc
        searchable = [i for i in range(len(doc.sentences)) if self._sentence_ok(i)]
        self.searchable_count = len(searchable)
        score = lambda i: len(doc.sentence_stems[i])  # noqa: E731

        # Pasada 1a: fuentes conocidas, sin consultas externas.
        self.current_pass, self.pct = 1, 10
        await self._activity("Pasada 1/4: revisando fuentes que la plataforma ya conoce...", stage="pass",
                             log=f"Pasada 1: {len(searchable)} oraciones del documento se pueden investigar")
        known = await self._known_sources()
        if known:
            await self._fetch_and_compare(known, 10, 14, "Fuentes conocidas")
        covered = self._covered()
        pending = [i for i in searchable if self._sentence_coverage(i, covered) < 0.3]
        self.pending_after_local = len(pending)

        # Pasada 1b: solo lo que sigue sin fuente se busca fuera.
        self.pct = 14
        web_q: list[str] = []
        api_q: list[str] = []
        phrase_q: list[str] = []
        repo_q: list[str] = []
        site_q: list[tuple[int, tuple[str, ...], int]] = []
        failed: list[str] = []
        if pending:
            if len(pending) < len(searchable):
                await self._activity(
                    f"{len(searchable) - len(pending)} oraciones ya tienen fuente; se buscan las otras {len(pending)}",
                    stage="pass", log=f"Fuentes conocidas cubren {len(searchable) - len(pending)} oraciones")
            await self._activity("Pasada 1/4: búsqueda en internet, bases académicas y repositorios...", stage="pass",
                                 log=f"Pasada 1: búsqueda externa de {len(pending)} oraciones")
            web_q = list(dict.fromkeys(
                self._register_query(self._broad_query(i), i) for i in _spread_pick(pending, MAX_QUERIES_PASS1, score)))
            api_q = list(dict.fromkeys(q for q in (self._register_query(self._keyword_query(i), i)
                                                   for i in _spread_pick(pending, MAX_API_QUERIES, score)) if q))
            if ENABLE_WIKIPEDIA:
                phrase_q = list(dict.fromkeys(self._register_query(self._exact_query(i), i)
                                              for i in _spread_pick(pending, MAX_WIKI_PHRASE_QUERIES, score)))
            if self.repositories:
                repo_q = list(dict.fromkeys(q for q in (self._register_query(self._repo_query(i), i)
                                                        for i in _spread_pick(pending, MAX_REPOSITORY_QUERIES, score)) if q))
            site_q = self._site_jobs(_spread_pick(pending, MAX_SITE_QUERIES, score), group_shift=0)
            failed = await self._search_round(web_q, api_q, 14, 28, "Pasada 1/4", strict_empty=True,
                                              phrase_queries=phrase_q, repo_queries=repo_q, site_jobs=site_q)
        else:
            await self._activity("Todo el texto coincide con fuentes ya conocidas: no hace falta buscar en internet.",
                                 stage="pass", log="Pasada 1: todo el texto tiene fuente conocida")
        self.passes.append({"pass": 1, "known_sources": len(known), "web_queries": len(web_q), "api_queries": len(api_q),
                            "wikipedia_phrases": len(phrase_q), "repository_queries": len(repo_q),
                            "site_queries": len(site_q), "failed": len(failed)})

        # Pasada 2
        self.current_pass, self.pct = 2, 28
        retried = len(failed)
        for attempt in range(1, 3):
            if not failed or self.deadline - time.monotonic() < 30:
                break
            if not self._web_available():
                await self._activity("Los buscadores están en pausa por bloqueos; se omiten los reintentos.",
                                     stage="pass", log="Pasada 2: buscadores en pausa, sin reintentos")
                break
            await self._activity(f"Pasada 2/4: reintentando {len(failed)} búsquedas (intento {attempt})...",
                                 stage="pass", log=f"Pasada 2: reintento {attempt} de {len(failed)} búsquedas")
            await asyncio.sleep(2.0 * attempt)
            self.web_queries_total -= len(failed)  # el reintento reemplaza al intento original en las métricas
            failed = await self._search_round(failed, [], 28, 33, "Pasada 2/4", strict_empty=False)
        self.passes.append({"pass": 2, "retried": retried, "still_failed": len(failed)})

        to_fetch = self._to_fetch()
        self.pct = 33
        await self._activity(f"Verificando {len(to_fetch)} fuentes candidatas...", stage="pass",
                             log=f"Verificando {len(to_fetch)} fuentes candidatas")
        await self._fetch_and_compare(to_fetch, 33, 50, "Verificando fuentes")

        # Pasada 3: oraciones aún sin fuente.
        self.current_pass, self.pct = 3, 50
        web_q, api_q3, phrase_q3, repo_q3, site_q3 = [], [], [], [], []
        before = len(self.candidates)
        if self.deadline - time.monotonic() > 30:
            covered = self._covered()
            uncovered = [i for i in searchable if self._sentence_coverage(i, covered) < 0.3]
            picks = _spread_pick(uncovered, MAX_QUERIES_PASS3, score)
            exact = [self._register_query(self._exact_query(i), i) for i in picks]
            web_q = [q for q in dict.fromkeys(exact) if q not in self.queried]
            api_q3 = [q for q in dict.fromkeys(self._register_query(self._keyword_query(i), i)
                                               for i in picks[: max(0, MAX_API_QUERIES // 2)]) if q and q not in api_q]
            if ENABLE_WIKIPEDIA:
                phrase_q3 = [q for q in dict.fromkeys(exact) if q not in self.wiki_phrased][: MAX_WIKI_PHRASE_QUERIES // 2]
            if self.repositories:
                repo_q3 = list(dict.fromkeys(exact))[: max(0, MAX_REPOSITORY_QUERIES // 2)]
            # Otro grupo de sitios que el de la pasada 1 para las oraciones de cada tramo.
            site_q3 = self._site_jobs(_spread_pick(uncovered, MAX_SITE_QUERIES // 2, score), group_shift=1)
            if web_q or api_q3 or phrase_q3 or repo_q3 or site_q3:
                await self._activity("Pasada 3/4: búsqueda dirigida de frases exactas...", stage="pass",
                                     log=f"Pasada 3: {len(uncovered)} oraciones aún sin fuente")
                await self._search_round(web_q, api_q3, 50, 58, "Pasada 3/4", strict_empty=False,
                                         phrase_queries=phrase_q3, repo_queries=repo_q3, site_jobs=site_q3)
                await self._fetch_and_compare(self._to_fetch(), 58, 64, "Verificando nuevas fuentes")
        else:
            await self._activity("Tiempo máximo alcanzado: se omite la pasada 3.", stage="pass",
                                 log="Pasada 3 omitida por tiempo")
        self.passes.append({"pass": 3, "web_queries": len(web_q), "api_queries": len(api_q3),
                            "wikipedia_phrases": len(phrase_q3), "repository_queries": len(repo_q3),
                            "site_queries": len(site_q3), "new_sources": len(self.candidates) - before})

        # Pasada 4: verificación.
        self.current_pass, self.pct = 4, 64
        await self._activity("Pasada 4/4: verificación final de fuentes...", stage="pass", log="Pasada 4: verificación final")
        retry = sorted(u for u, c in self.candidates.items() if c.fetch_failed)
        if retry and self.deadline - time.monotonic() > 20:
            await asyncio.sleep(1.0)
            await self._fetch_and_compare(retry, 64, 68, "Pasada 4/4")
        self.passes.append({"pass": 4, "refetched": len(retry), "remembered_sources": self.local["remembered"],
                            "local_index_sources": self.local["candidates"], "repository_docs": self.local["repository"]})
        self.pct = 70
        await self._activity("Calculando similitud global...", stage="scoring", log="Calculando similitud global")
        report = self._report()
        await cache.aremember_sources(
            self.text_hash,
            [{"url": s["url"], "title": s["title"], "snippet": s["snippet"]}
             for s in report.sources if not s["url"].startswith("repositorio:")],
        )
        return report

    # ------------------------------------------------------------- resultado
    def _reliability(self) -> tuple[str, str]:
        api_ok = sum(s["ok"] for s in self.api_stats.values())
        busy_note = " Hay mucha demanda en este momento: algunas búsquedas se omitieron." if self.busy else ""
        if self.web_queries_total == 0 and self.searchable_count and self.pending_after_local == 0:
            return "alta", ("Todo el texto coincide con fuentes que la plataforma ya había verificado; "
                            "no hizo falta buscar en internet.")
        ratio = self.web_queries_ok / self.web_queries_total if self.web_queries_total else 0.0
        if ratio >= 0.7:
            return "alta", "Los buscadores respondieron a la mayoría de las consultas."
        if ratio >= 0.35:
            return "media", "Algunos buscadores no respondieron; podrían faltar fuentes." + busy_note
        if self.web_queries_total and not self.web_queries_ok and api_ok:
            return "baja", ("No se pudo buscar en internet: ningún buscador web respondió. El texto solo se comparó "
                            "con Wikipedia, bases académicas, repositorios y fuentes ya conocidas, así que el "
                            "porcentaje puede estar muy por debajo del real." + busy_note)
        if api_ok:
            return "baja", ("Los buscadores web no respondieron; solo se revisaron bases académicas, repositorios, "
                            "Wikipedia y fuentes ya conocidas. El porcentaje puede estar subestimado." + busy_note)
        return "baja", "No se pudo consultar ninguna fuente externa. El porcentaje no es confiable." + busy_note

    def _report(self) -> PlagiarismReport:
        total = max(1, len(self.doc.tokens))
        pct = lambda n: round(n * 100 / total, 2)  # noqa: E731
        ranked = sorted(
            (m for m in self.matches.values() if m.covered_words or m.quoted_words),
            key=lambda m: (-len(m.covered_words), -m.longest_run, -len(m.quoted_words), m.url),
        )

        # Atribución principal: cada palabra se asigna a la fuente mejor clasificada que la cubre,
        # así el desglose por tipo de fuente suma exactamente la similitud global.
        attributed: set[int] = set()
        by_type: dict[str, int] = {}
        sources: list[dict] = []
        exact_all: set[int] = set()
        para_all: set[int] = set()
        quoted_all: set[int] = set()
        for m in ranked:
            cand = self.candidates.get(m.url)
            stype = cand.source_type if cand else "web"
            own = m.covered_words - attributed
            attributed |= m.covered_words
            by_type[stype] = by_type.get(stype, 0) + len(own)
            exact_all |= m.exact_words
            para_all |= m.paraphrase_words
            quoted_all |= m.quoted_words
            sources.append({
                "url": m.url,
                "title": m.title,
                "similarity": pct(len(m.covered_words)),
                "snippet": cand.snippet if cand else "",
                "matching_segments": m.segments,
                "exact_similarity": pct(len(m.exact_words)),
                "paraphrase_similarity": pct(len(m.paraphrase_words)),
                "quoted_similarity": pct(len(m.quoted_words)),
                "exclusive_similarity": pct(len(own)),
                "matched_words": len(m.covered_words),
                "longest_match_words": m.longest_run,
                "source_word_count": m.source_word_count,
                "source_type": stype,
                "providers": sorted(cand.providers) if cand else [],
                "verified_full_text": bool(cand and (len(cand.content or "") >= 400 or len(cand.provided_content) >= 400)),
            })

        para_all -= exact_all
        quoted_all -= exact_all | para_all
        flagged = [s for s in sources if s["similarity"] >= SOURCE_FLAG_COVERAGE]
        overall = pct(len(exact_all | para_all))
        reliability, reliability_note = self._reliability()
        web_search_failed = bool(self.web_queries_total and not self.web_queries_ok)
        if web_search_failed:
            logger.warning("análisis sin búsqueda web: 0 de %d consultas respondidas. Sin una API con clave "
                           "(SERPER_API_KEY) los buscadores gratuitos suelen bloquear la IP del servidor.",
                           self.web_queries_total)
        stats = {
            "overall_similarity": overall,
            "originality": round(100 - overall, 2),
            "exact_similarity": pct(len(exact_all)),
            "paraphrase_similarity": pct(len(para_all)),
            "quoted_similarity": pct(len(quoted_all)),
            "similarity_by_type": {
                t: {"label": SOURCE_TYPE_LABELS[t], "similarity": pct(n)}
                for t, n in sorted(by_type.items(), key=lambda kv: (-kv[1], kv[0])) if n
            },
            "max_similarity": sources[0]["similarity"] if sources else 0,
            "avg_similarity": round(sum(s["similarity"] for s in flagged) / len(flagged), 2) if flagged else 0,
            "total_sources": len([s for s in sources if s["matched_words"]]),
            "sources_above_threshold": len(flagged),
            "unique_sources": len(sources),
            "words_compared": len(self.doc.tokens),
            "bibliography_excluded": self.bibliography_excluded,
            "evasion": self.evasion,
            "reliability": reliability,
            "reliability_note": reliability_note,
            "web_search_failed": web_search_failed,
            "search_health": {
                "web_queries": self.web_queries_total,
                "web_queries_ok": self.web_queries_ok,
                "engines": {e: {"ok": s["ok"], "fail": s["fail"]} for e, s in self.engine_stats.items()},
                "keyed": self.keyed_stats,
                "apis": self.api_stats,
                "site_queries": self.site_stats,
                "candidates": len(self.candidates),
                "local_index": self.local["candidates"],
                "remembered": self.local["remembered"],
                "busy_skipped": self.busy,
            },
            "search_passes": self.passes,
            "text_hash": self.text_hash,
        }
        return PlagiarismReport(sources=sources, stats=stats, sources_checked=len(self.matches), passes=self.passes)


async def run_plagiarism_check(
    text: str,
    progress: ProgressFn | None = None,
    analysis_id: str | None = None,
) -> PlagiarismReport:
    # Preparar el documento (tokenizar, dividir en oraciones) usa CPU: en un hilo aparte.
    analysis = await asyncio.to_thread(_Analysis, text, progress or _noop, analysis_id)
    return await analysis.run()
