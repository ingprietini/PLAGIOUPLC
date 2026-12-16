import json
import asyncio
import logging
import io
import re
import importlib
import html
import time
from datetime import datetime, timedelta
from contextlib import asynccontextmanager, suppress
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Form, UploadFile, File, HTTPException, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.orm import Session
from docx import Document

from urllib.parse import urlsplit, urlunsplit

from config import (
    CACHE_CLEANUP_HOURS, CACHE_TTL_DAYS, ENABLE_REPOSITORY, MAX_UPLOAD_SIZE, MAX_USER_SCAN_SITES, MAX_WORD_LIMIT,
    REPOSITORY_MAX_DOCS,
)
import analysis_runner
from models.database import init_db, dispose_engine, engine, get_db, Analysis, SessionLocal, Source, Suggestion
from parser import extract_text_from_bytes, get_word_count, truncate_text, SUPPORTED_EXTENSIONS
from plagiarism import cache, source_index, traffic
from plagiarism.search import close_client
from apa.formatter import format_apa, format_mla, format_chicago, CITATION_STYLES

logger = logging.getLogger("antiplagio")


def _parse_source_payload(matched_text: str | None) -> tuple[list, dict]:
    if not matched_text:
        return [], {}
    try:
        data = json.loads(matched_text)
    except Exception:
        return [], {}

    if isinstance(data, list):
        return data, {}
    if isinstance(data, dict):
        return data.get("segments", []), data.get("metrics", {})
    return [], {}


def _safe_filename(value: str) -> str:
    compact = re.sub(r"\s+", "_", (value or "informe").strip())
    compact = re.sub(r"[^a-zA-Z0-9_\-]", "", compact)
    return compact[:80] or "informe"


_XML_UNSAFE_RE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")


def _xml_safe(value: str | None) -> str:
    """Quita caracteres que Word (XML) no admite: uno solo bastaba para que el informe DOCX fallara."""
    return _XML_UNSAFE_RE.sub(" ", value or "")


def _search_warning(stats: dict) -> str | None:
    """Advertencia para el informe si el análisis no pudo buscar en internet."""
    failed = stats.get("web_search_failed")
    if failed is None:  # análisis anteriores: se deduce de las consultas web respondidas
        health = stats.get("search_health") or {}
        failed = bool(health.get("web_queries")) and not health.get("web_queries_ok")
    if not failed:
        return None
    return ("Advertencia: este análisis no pudo buscar en internet (ningún buscador web respondió). "
            "El texto solo se comparó con Wikipedia, bases académicas, repositorios y fuentes ya conocidas: "
            "la similitud puede estar muy por debajo de la real.")


_TYPE_NAMES = {"web": "páginas web", "academico": "publicaciones académicas", "wikipedia": "Wikipedia",
               "repositorio": "documentos previos", "tienda": "tiendas en línea", "tareas": "sitios de tareas",
               "foro": "foros, blogs y redes", "educativo": "sitios educativos", "noticias": "noticias",
               "gobierno": "sitios de gobierno"}


_SCAN_REASONS = {"usuario": "indicado por el usuario", "coincidencias": "tenía coincidencias",
                 "frecuente": "aparece a menudo en los resultados"}


def _reliability_line(stats: dict) -> list[str]:
    reliability = stats.get("reliability")
    lines = [f"Confiabilidad de la búsqueda: {reliability}"] if reliability else []
    by_type = stats.get("checked_by_type") or {}
    if by_type:
        lines.append("Fuentes comparadas por tipo: " + ", ".join(
            f"{n} {_TYPE_NAMES.get(t, t)}" for t, n in by_type.items()))
    scan = stats.get("web_scan") or {}
    if scan.get("cited_links"):
        lines.append(f"Enlaces citados en el documento: {scan['cited_links']} "
                     f"({scan.get('cited_checked', 0)} comparados, {scan.get('cited_matched', 0)} con coincidencias)")
    if scan.get("login_sites"):
        lines.append("Sitios que piden iniciar sesión o una verificación (se comparó lo que muestran los buscadores de sus páginas): "
                     + ", ".join(scan["login_sites"]))
    for site in scan.get("sites") or []:
        origin = _SCAN_REASONS.get(site.get("reason") or ("usuario" if site.get("by_user") else "coincidencias"),
                                   "escaneo automático")
        if site.get("pages_found"):
            result = (f"{site.get('pages_checked', 0)} páginas relacionadas comparadas, "
                      f"{site.get('pages_matched', 0)} con coincidencias")
        else:
            result = site.get("note") or "sin páginas relacionadas"
        lines.append(f"Sitio escaneado ({origin}): {site.get('site')}: {result}")
    return lines


def _segment_excerpt(segment) -> str:
    if isinstance(segment, str):
        return _xml_safe(segment.strip())
    if isinstance(segment, dict):
        source_excerpt = (segment.get("source_excerpt") or "").strip()
        text_excerpt = (segment.get("text_excerpt") or "").strip()
        phrase = (segment.get("matched_phrase") or "").strip()
        parts = []
        if phrase:
            parts.append(f"Frase: {phrase}")
        if source_excerpt:
            parts.append(f"Web: {source_excerpt}")
        if text_excerpt:
            parts.append(f"Documento: {text_excerpt}")
        return _xml_safe(" | ".join(parts))
    return ""


def _iter_text_blocks(text: str, max_chars: int = 1400) -> list[str]:
    value = _xml_safe((text or "").replace("\r\n", "\n").replace("\x0c", "\n"))
    blocks: list[str] = []
    for line in value.split("\n"):
        clean = line.strip()
        if not clean:
            continue
        while len(clean) > max_chars:
            blocks.append(clean[:max_chars])
            clean = clean[max_chars:]
        blocks.append(clean)
    return blocks or [""]


def _collect_plagiarism_notes(sources: list) -> list[dict]:
    notes: list[dict] = []
    seen_phrases: set[str] = set()
    note_id = 1

    for source in sources:
        segments, _ = _parse_source_payload(source.matched_text)
        for segment in segments:
            if not isinstance(segment, dict):
                continue

            phrase = (segment.get("matched_phrase") or "").strip()
            text_excerpt = (segment.get("text_excerpt") or "").strip()
            source_excerpt = (segment.get("source_excerpt") or "").strip()
            candidate = phrase or text_excerpt

            if not candidate:
                continue

            normalized = " ".join(candidate.lower().split())
            if normalized in seen_phrases:
                continue
            seen_phrases.add(normalized)

            token = f"__PLG_{note_id}__"
            notes.append(
                {
                    "id": note_id,
                    "token": token,
                    "phrase": candidate,
                    "text_excerpt": text_excerpt,
                    "source_excerpt": source_excerpt,
                    "source_title": source.title or "Sin título",
                    "source_url": source.url,
                    "similarity": source.similarity,
                    "hits": 0,
                }
            )
            note_id += 1

    return notes


def _annotate_text_block(block: str, notes: list[dict]) -> str:
    annotated = block

    # Replace longer phrases first to avoid partial replacements on shorter phrases.
    ordered_notes = sorted(notes, key=lambda n: len(n["phrase"]), reverse=True)

    for note in ordered_notes:
        phrase = note["phrase"]
        if len(phrase.split()) < 4:
            continue

        pattern = re.compile(re.escape(phrase), re.IGNORECASE)
        annotated, count = pattern.subn(note["token"], annotated)
        if count > 0:
            note["hits"] += count

    escaped = html.escape(annotated)
    for note in ordered_notes:
        token = note["token"]
        if token not in escaped:
            continue

        phrase_markup = html.escape(note["phrase"])
        replacement = (
            f'<font backColor="#FFE08A" color="#8A1C1C"><b>{phrase_markup}</b></font>'
            f'<super><font color="#8A1C1C">[{note["id"]}]</font></super>'
        )
        escaped = escaped.replace(token, replacement)

    return escaped


async def _maintenance_loop() -> None:
    """Limpieza periódica: cachés vencidas, páginas vencidas del índice local y cupos antiguos.

    Sin ella, la base de datos crecería sin límite con el uso (Neon y Supabase gratuitos
    tienen 0.5 GB). Con ENABLE_REPOSITORY también indexa documentos previos.
    """
    await asyncio.sleep(60)  # deja que el servidor termine de arrancar
    while True:
        try:
            removed = await traffic.run_in("db", cache.purge_expired)
            cutoff = datetime.utcnow() - timedelta(days=CACHE_TTL_DAYS)
            pages = await traffic.run_in("db", source_index.purge_pages_older_than, cutoff)
            await traffic.run_in("db", traffic.purge_usage)
            added = 0
            if ENABLE_REPOSITORY:
                added = await traffic.run_in("index", source_index.backfill_analyses, REPOSITORY_MAX_DOCS)
            logger.info("Limpieza: %s; índice local: %d páginas vencidas, %d documentos previos indexados",
                        removed, pages, added)
        except Exception as exc:
            logger.warning("la limpieza periódica falló: %s", exc)
        await asyncio.sleep(max(0.1, CACHE_CLEANUP_HOURS) * 3600)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    init_db()
    maintenance = asyncio.create_task(_maintenance_loop())
    # Precarga en segundo plano los módulos pesados del análisis (scikit-learn).
    warm_up = asyncio.create_task(asyncio.to_thread(analysis_runner.load_modules))
    yield
    warm_up.cancel()
    maintenance.cancel()
    with suppress(asyncio.CancelledError):
        await maintenance
    dispose_engine()
    await close_client()


app = FastAPI(title="AntiPlagio API", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    # El frontend descarga los informes con fetch y necesita leer el nombre del archivo.
    expose_headers=["Content-Disposition"],
)


@app.exception_handler(HTTPException)
async def http_exception_handler(request, exc: HTTPException):
    return JSONResponse(
        status_code=exc.status_code,
        content={"status": "error", "detail": exc.detail},
    )


@app.exception_handler(Exception)
async def general_exception_handler(request, exc: Exception):
    return JSONResponse(
        status_code=500,
        content={"status": "error", "detail": "Error interno del servidor"},
    )


@app.get("/api/health")
async def health():
    # "database" permite comprobar desde fuera que el servidor usa Postgres y no SQLite.
    return {"status": "ok", "timestamp": datetime.utcnow().isoformat(), "database": engine.dialect.name}


@app.get("/api/queue")
async def queue_status(analysis_id: str | None = None):
    """Cola de análisis con tiempos estimados. Sale de memoria (sin consultar la base de
    datos) y no incluye títulos ni textos. Con analysis_id se marca cuál es el del usuario."""
    return analysis_runner.queue_details(analysis_id)


_DIAG_TTL = 60.0
_diag_cache: dict = {"at": 0.0, "report": None}
_diag_lock = asyncio.Lock()


async def _probe_providers() -> dict:
    """Prueba cada proveedor directamente (sin caché ni pausas), para diagnosticar bloqueos."""
    from ddgs import DDGS
    from config import (BRAVE_API_KEY, GOOGLE_API_KEY, GOOGLE_CSE_ID, OPENALEX_API_KEY, PAGE_READER_URL,
                        SEARCH_WEB_ENGINES, SEARXNG_URL, SERPER_API_KEY)
    from plagiarism import search as search_mod

    query = "En un lugar de la Mancha de cuyo nombre no quiero acordarme no ha mucho tiempo que vivía un hidalgo"

    def run_engine(engine_name: str) -> dict:
        start = time.time()
        try:
            results = DDGS(timeout=10).text(query, max_results=5, backend=engine_name, region="es-es") or []
            # Un motor que solo devuelve enlaces cifrados (Brave: /go/v1/...) no sirve aunque responda.
            usable = sum(1 for r in results if search_mod.usable_url(r.get("href", "")))
            return {"ok": usable > 0, "results": len(results), "usable_urls": usable,
                    "seconds": round(time.time() - start, 1)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:160], "seconds": round(time.time() - start, 1)}

    active = search_mod.web_engines()
    engines = await asyncio.gather(*(traffic.run_in("net", run_engine, e) for e in active))
    report = {"web": dict(zip(active, engines)),
              "web_unavailable_in_ddgs": [e for e in SEARCH_WEB_ENGINES if e not in active],
              "page_reader": bool(PAGE_READER_URL)}

    client = await search_mod.get_api_client()
    checks = {
        "openalex": ("https://api.openalex.org/works", {"search": "hidalgo lanza astillero", "per-page": 1,
                                                         **({"api_key": OPENALEX_API_KEY} if OPENALEX_API_KEY else {})}),
        "crossref": ("https://api.crossref.org/works", {"query": "hidalgo lanza astillero", "rows": 1}),
        "wikipedia": ("https://es.wikipedia.org/w/api.php",
                      {"action": "query", "list": "search", "srsearch": "hidalgo lanza astillero", "format": "json"}),
        "alicia": ("https://alicia.concytec.gob.pe/vufind/api/v1/search", {"lookfor": "calidad de servicio", "limit": 1}),
        "lareferencia": ("https://www.lareferencia.info/vufind/api/v1/search", {"lookfor": "calidad de servicio", "limit": 1}),
    }
    if SEARXNG_URL:
        checks["searxng"] = (f"{SEARXNG_URL}/search", {"q": "hidalgo lanza astillero", "format": "json"})

    async def check(url: str, params: dict) -> dict:
        start = time.time()
        try:
            r = await client.get(url, params=params)
            return {"ok": r.status_code == 200, "status": r.status_code, "seconds": round(time.time() - start, 1)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:160], "seconds": round(time.time() - start, 1)}

    names = list(checks)
    results = await asyncio.gather(*(check(*checks[n]) for n in names))
    apis = dict(zip(names, results))
    if SERPER_API_KEY:
        start = time.time()
        try:
            r = await client.post("https://google.serper.dev/search", json={"q": "hidalgo lanza astillero", "num": 1},
                                  headers={"X-API-KEY": SERPER_API_KEY})
            apis["serper"] = {"ok": r.status_code == 200, "status": r.status_code, "seconds": round(time.time() - start, 1)}
        except Exception as exc:
            apis["serper"] = {"ok": False, "error": str(exc)[:160]}
    report["apis"] = apis

    # Qué falta configurar, en palabras: sin búsqueda web los análisis dan porcentajes muy bajos.
    advice = []
    keyed = bool(SERPER_API_KEY or BRAVE_API_KEY or (GOOGLE_API_KEY and GOOGLE_CSE_ID) or SEARXNG_URL)
    if not keyed and not any(e.get("ok") for e in report["web"].values()):
        advice.append("Ningún buscador web responde desde este servidor y no hay una API de búsqueda con clave: "
                      "los análisis no se comparan con páginas web y dan porcentajes muy bajos (a menudo 0%). "
                      "Configura SERPER_API_KEY (https://serper.dev).")
    if SERPER_API_KEY and not apis.get("serper", {}).get("ok"):
        advice.append("SERPER_API_KEY no funciona: revisa la clave o los créditos en https://serper.dev.")
    if apis.get("openalex", {}).get("status") == 429 and not OPENALEX_API_KEY:
        advice.append("OpenAlex limita a los servidores sin clave: configura OPENALEX_API_KEY "
                      "(gratuita en https://openalex.org/settings/api).")
    report["advice"] = advice
    return report


@app.get("/api/diagnostics/search")
async def diagnostics_search():
    """Estado de la búsqueda: prueba directa de cada proveedor (se repite como máximo cada
    60 s, para que la propia página de diagnóstico no cause bloqueos), pausas globales,
    cupos, cola de análisis e índice local."""
    async with _diag_lock:
        if _diag_cache["report"] is None or time.monotonic() - _diag_cache["at"] > _DIAG_TTL:
            _diag_cache["report"] = await _probe_providers()
            _diag_cache["at"] = time.monotonic()
        report = dict(_diag_cache["report"])
    report["probe_age_seconds"] = int(time.monotonic() - _diag_cache["at"])
    report["database"] = engine.dialect.name
    report["traffic"] = traffic.health()
    report["queue"] = analysis_runner.queue_info()
    try:
        report["local_index"] = await traffic.run_in("db", source_index.stats)
        report["usage_today"] = await traffic.run_in("db", traffic.usage_today)
    except Exception as exc:
        report["local_index"] = {"error": str(exc)[:160]}
    return report


@app.get("/")
async def root():
    return {
        "status": "ok",
        "service": "AntiPlagio API",
        "docs": "/docs",
        "health": "/api/health",
    }


ALLOWED_EXTENSIONS = {".txt", ".pdf", ".docx", ".doc", ".odt"}
_HOST_RE = re.compile(r"^(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}$")


def _parse_scan_sites(raw: str | None) -> list[str]:
    """Sitios que el usuario pide escanear: dominios o URLs separados por comas, espacios o saltos
    de línea. Solo nombres de dominio públicos (no direcciones IP ni nombres internos)."""
    sites: list[str] = []
    for item in re.split(r"[\s,;]+", (raw or "").strip()):
        item = item.strip().strip("/")
        if not item:
            continue
        invalid = HTTPException(status_code=400, detail=f"No es un sitio web válido para escanear: {item[:80]}")
        try:
            parts = urlsplit(item if re.match(r"^https?://", item, re.IGNORECASE) else f"https://{item}")
            host = (parts.hostname or "").lower().encode("idna").decode("ascii")
            port_ok = parts.port in (None, 80, 443)
        except (ValueError, UnicodeError):
            raise invalid from None
        if parts.scheme.lower() not in ("http", "https") or not _HOST_RE.match(host) or not port_ok:
            raise invalid
        site = urlunsplit((parts.scheme.lower(), host, parts.path.rstrip("/"), parts.query, ""))
        if site not in sites:
            sites.append(site)
    if len(sites) > MAX_USER_SCAN_SITES:
        raise HTTPException(status_code=400, detail=f"Puedes indicar hasta {MAX_USER_SCAN_SITES} sitios para escanear")
    return sites


def _initial_stats(scan_sites: list[str]) -> dict | None:
    """Opciones del análisis que necesita el proceso en segundo plano (se reemplazan al terminar)."""
    return {"scan_sites": scan_sites} if scan_sites else None


# Los endpoints que usan la base de datos son funciones normales (def): FastAPI los ejecuta
# en su grupo de hilos y no bloquean el bucle de eventos que atiende a los demás usuarios.
@app.post("/api/analyze")
def create_analysis(text: str = Form(...), title: str = Form(None), scan_sites: str = Form(None),
                    db: Session = Depends(get_db)):
    word_count = len(text.split())
    if word_count > MAX_WORD_LIMIT:
        raise HTTPException(status_code=400, detail=f"El texto excede el límite de {MAX_WORD_LIMIT} palabras")
    if word_count < 50:
        raise HTTPException(status_code=400, detail="El texto debe tener al menos 50 palabras")
    sites = _parse_scan_sites(scan_sites)

    analysis = Analysis(
        title=title or f"Análisis {datetime.now().strftime('%Y-%m-%d %H:%M')}",
        original_text=text,
        word_count=word_count,
        status="pending",
        stats=_initial_stats(sites),
    )
    db.add(analysis)
    db.commit()

    return {"status": "ok", "id": analysis.id, "word_count": word_count}


def _insert_analysis(title: str, text: str, word_count: int, stats: dict | None = None) -> str:
    with SessionLocal() as db:
        analysis = Analysis(title=title, original_text=text, word_count=word_count, status="pending", stats=stats)
        db.add(analysis)
        db.commit()
        return analysis.id


@app.post("/api/upload")
async def upload_analysis(file: UploadFile = File(...), scan_sites: str = Form(None)):
    sites = _parse_scan_sites(scan_sites)
    ext = "." + file.filename.rsplit(".", 1)[-1].lower() if "." in file.filename else ""
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Formato no soportado: {ext}. Permitidos: {', '.join(sorted(ALLOWED_EXTENSIONS))}",
        )

    content = await file.read()
    if len(content) > MAX_UPLOAD_SIZE:
        raise HTTPException(status_code=400, detail="El archivo excede el tamaño máximo de 50 MB")

    try:
        # Extraer texto de un PDF o DOCX usa CPU: se hace en un hilo aparte.
        text = await asyncio.to_thread(extract_text_from_bytes, content, file.filename)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Error al leer el archivo: {str(e)}")

    if not text.strip():
        raise HTTPException(status_code=400, detail="No se pudo extraer texto del archivo")

    word_count = get_word_count(text)
    if word_count > MAX_WORD_LIMIT:
        text = truncate_text(text, MAX_WORD_LIMIT)
        word_count = MAX_WORD_LIMIT

    title = file.filename.rsplit(".", 1)[0].replace("_", " ").replace("-", " ").title()
    analysis_id = await traffic.run_in("db", _insert_analysis, title, text, word_count, _initial_stats(sites))

    return {"status": "ok", "id": analysis_id, "word_count": word_count, "filename": file.filename}


@app.get("/api/analyze/{analysis_id}")
def get_analysis(analysis_id: str, db: Session = Depends(get_db)):
    analysis = db.query(Analysis).filter(Analysis.id == analysis_id).first()
    if not analysis:
        raise HTTPException(status_code=404, detail="Análisis no encontrado")

    sources = sorted(
        db.query(Source).filter(Source.analysis_id == analysis_id).all(),
        key=lambda src: (-(src.similarity or 0), src.url),
    )
    suggestions = db.query(Suggestion).filter(Suggestion.analysis_id == analysis_id).all()

    source_items = []
    for s in sources:
        segments, metrics = _parse_source_payload(s.matched_text)
        source_items.append(
            {
                "id": s.id,
                "url": s.url,
                "title": s.title,
                "similarity": s.similarity,
                "matched_text": segments,
                "source_snippet": s.source_snippet,
                "exact_similarity": metrics.get("exact_similarity"),
                "paraphrase_similarity": metrics.get("paraphrase_similarity"),
                "matched_words": metrics.get("matched_words"),
                "longest_match_words": metrics.get("longest_match_words"),
                "source_word_count": metrics.get("source_word_count"),
                "verified_full_text": metrics.get("verified_full_text"),
                "login_required": metrics.get("login_required"),
                "quoted_similarity": metrics.get("quoted_similarity"),
                "exclusive_similarity": metrics.get("exclusive_similarity"),
                "source_type": metrics.get("source_type"),
                "providers": metrics.get("providers"),
            }
        )

    return {
        "id": analysis.id,
        "title": analysis.title,
        "word_count": analysis.word_count,
        "status": analysis.status,
        "progress": analysis.progress,
        "error": analysis.error,
        "stats": analysis.stats,
        "sources": source_items,
        "suggestions": [
            {
                "id": sg.id,
                "type": sg.type,
                "severity": sg.severity,
                "suggestion": sg.suggestion_text,
                "explanation": sg.explanation,
                "improved_example": sg.improved_example,
                "original_text": sg.original_text,
                "position_start": sg.position_start,
                "position_end": sg.position_end,
            }
            for sg in suggestions
        ],
        "created_at": analysis.created_at.isoformat() if analysis.created_at else None,
        "completed_at": analysis.completed_at.isoformat() if analysis.completed_at else None,
    }


@app.get("/api/analyze/{analysis_id}/report/docx")
def download_analysis_report_docx(analysis_id: str, db: Session = Depends(get_db)):
    analysis = db.query(Analysis).filter(Analysis.id == analysis_id).first()
    if not analysis:
        raise HTTPException(status_code=404, detail="Análisis no encontrado")

    sources = db.query(Source).filter(Source.analysis_id == analysis_id).order_by(Source.similarity.desc(), Source.url).all()
    suggestions = db.query(Suggestion).filter(Suggestion.analysis_id == analysis_id).all()
    stats = analysis.stats or {}

    doc = Document()

    # Primera hoja: resumen consolidado del análisis.
    doc.add_heading("Informe de Detección de Plagio", level=0)
    doc.add_paragraph(f"Análisis: {_xml_safe(analysis.title)}")
    doc.add_paragraph(f"ID: {analysis.id}")
    doc.add_paragraph(f"Fecha: {analysis.completed_at.isoformat() if analysis.completed_at else datetime.utcnow().isoformat()}")

    doc.add_heading("Estadísticas principales", level=1)
    warning = _search_warning(stats)
    if warning:
        doc.add_paragraph().add_run(warning).bold = True
    stats_lines = [
        f"Palabras analizadas: {analysis.word_count}",
        f"Fuentes consultadas: {stats.get('sources_checked', 0)}",
        f"Fuentes detectadas: {len(sources)}",
        f"Similitud global: {stats.get('overall_similarity', 0)}%",
        f"Similitud máxima: {stats.get('max_similarity', 0)}%",
        f"Similitud promedio (sobre umbral): {stats.get('avg_similarity', 0)}%",
        f"Fuentes sobre umbral: {stats.get('sources_above_threshold', 0)}",
        *_reliability_line(stats),
    ]
    for line in stats_lines:
        doc.add_paragraph(line, style="List Bullet")

    doc.add_heading("Fuentes encontradas", level=1)
    if not sources:
        doc.add_paragraph("No se encontraron fuentes con coincidencias.")
    else:
        for idx, source in enumerate(sources, start=1):
            doc.add_paragraph(f"{idx}. {_xml_safe(source.title) or 'Sin título'} ({source.similarity}%)", style="List Number")
            doc.add_paragraph(f"URL: {source.url}")

    doc.add_heading("Hallazgos y sugerencias", level=1)
    if not suggestions:
        doc.add_paragraph("No se registraron sugerencias.")
    else:
        for idx, suggestion in enumerate(suggestions, start=1):
            doc.add_paragraph(
                f"{idx}. [{suggestion.severity}] {suggestion.type}: {suggestion.suggestion_text}",
                style="List Number",
            )
            if suggestion.explanation:
                doc.add_paragraph(f"Detalle: {suggestion.explanation}")

    doc.add_page_break()

    # Páginas siguientes: detalle de coincidencias por fuente.
    doc.add_heading("Detalle de coincidencias por fuente", level=1)
    if not sources:
        doc.add_paragraph("Sin detalle de fuentes.")
    else:
        for idx, source in enumerate(sources, start=1):
            doc.add_heading(f"Fuente {idx}: {_xml_safe(source.title) or 'Sin título'}", level=2)
            doc.add_paragraph(f"URL: {source.url}")
            doc.add_paragraph(f"Similitud: {source.similarity}%")

            segments, metrics = _parse_source_payload(source.matched_text)
            if metrics:
                doc.add_paragraph(
                    "Métricas: "
                    f"copia literal={metrics.get('exact_similarity', 0)}%, "
                    f"paráfrasis={metrics.get('paraphrase_similarity', 0)}%, "
                    f"palabras coincidentes={metrics.get('matched_words', 0)}"
                )

            if not segments:
                doc.add_paragraph("Sin cita textual verificable en esta fuente.")
            else:
                for seg in segments[:15]:
                    excerpt = _segment_excerpt(seg)
                    if excerpt:
                        doc.add_paragraph(excerpt, style="List Bullet")

    doc.add_page_break()
    doc.add_heading("Texto original cargado", level=1)
    for block in _iter_text_blocks(analysis.original_text, max_chars=1200):
        doc.add_paragraph(block)

    buffer = io.BytesIO()
    doc.save(buffer)
    buffer.seek(0)

    filename = _safe_filename(analysis.title)
    return StreamingResponse(
        buffer,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f'attachment; filename="{filename}_reporte.docx"'},
    )


@app.get("/api/analyze/{analysis_id}/report/pdf")
def download_analysis_report_pdf(analysis_id: str, db: Session = Depends(get_db)):
    analysis = db.query(Analysis).filter(Analysis.id == analysis_id).first()
    if not analysis:
        raise HTTPException(status_code=404, detail="Análisis no encontrado")

    try:
        pagesizes = importlib.import_module("reportlab.lib.pagesizes")
        styles_mod = importlib.import_module("reportlab.lib.styles")
        units = importlib.import_module("reportlab.lib.units")
        platypus = importlib.import_module("reportlab.platypus")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"No se pudo generar PDF: {e}")

    A4 = pagesizes.A4
    ParagraphStyle = styles_mod.ParagraphStyle
    getSampleStyleSheet = styles_mod.getSampleStyleSheet
    cm = units.cm
    PageBreak = platypus.PageBreak
    Paragraph = platypus.Paragraph
    SimpleDocTemplate = platypus.SimpleDocTemplate
    Spacer = platypus.Spacer

    sources = db.query(Source).filter(Source.analysis_id == analysis_id).order_by(Source.similarity.desc(), Source.url).all()
    suggestions = db.query(Suggestion).filter(Suggestion.analysis_id == analysis_id).all()
    stats = analysis.stats or {}

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=1.8 * cm,
        rightMargin=1.8 * cm,
        topMargin=1.8 * cm,
        bottomMargin=1.8 * cm,
        title=f"Informe de Plagio - {analysis.title}",
    )

    styles = getSampleStyleSheet()
    body = ParagraphStyle(
        "BodySmall",
        parent=styles["BodyText"],
        fontSize=9,
        leading=12,
        spaceAfter=4,
    )
    comment_style = ParagraphStyle(
        "CommentBox",
        parent=body,
        backColor="#FFF8E1",
        borderColor="#D19A00",
        borderWidth=0.6,
        borderPadding=5,
        spaceAfter=7,
    )
    story = []

    notes = _collect_plagiarism_notes(sources)

    # Primera hoja: resumen completo.
    story.append(Paragraph("Informe de Detección de Plagio", styles["Title"]))
    story.append(Paragraph(f"Análisis: {analysis.title}", body))
    story.append(Paragraph(f"ID: {analysis.id}", body))
    story.append(Paragraph(
        f"Fecha: {analysis.completed_at.isoformat() if analysis.completed_at else datetime.utcnow().isoformat()}",
        body,
    ))
    story.append(Spacer(1, 8))

    story.append(Paragraph("Estadísticas principales", styles["Heading2"]))
    warning = _search_warning(stats)
    if warning:
        story.append(Paragraph(f"<b>{warning}</b>", body))
        story.append(Spacer(1, 4))
    stats_lines = [
        f"Palabras analizadas: {analysis.word_count}",
        f"Fuentes consultadas: {stats.get('sources_checked', 0)}",
        f"Fuentes detectadas: {len(sources)}",
        f"Similitud global: {stats.get('overall_similarity', 0)}%",
        f"Similitud máxima: {stats.get('max_similarity', 0)}%",
        f"Similitud promedio (sobre umbral): {stats.get('avg_similarity', 0)}%",
        f"Fuentes sobre umbral: {stats.get('sources_above_threshold', 0)}",
        *_reliability_line(stats),
    ]
    for line in stats_lines:
        story.append(Paragraph(f"- {line}", body))

    story.append(Spacer(1, 8))
    story.append(Paragraph("Fuentes encontradas", styles["Heading2"]))
    if not sources:
        story.append(Paragraph("No se encontraron fuentes con coincidencias.", body))
    else:
        for idx, source in enumerate(sources, start=1):
            story.append(Paragraph(f"{idx}. {source.title or 'Sin título'} ({source.similarity}%)", body))
            story.append(Paragraph(f"URL: {source.url}", body))

    story.append(Spacer(1, 8))
    story.append(Paragraph("Hallazgos y sugerencias", styles["Heading2"]))
    if not suggestions:
        story.append(Paragraph("No se registraron sugerencias.", body))
    else:
        for idx, suggestion in enumerate(suggestions, start=1):
            story.append(Paragraph(
                f"{idx}. [{suggestion.severity}] {suggestion.type}: {suggestion.suggestion_text}",
                body,
            ))
            if suggestion.explanation:
                story.append(Paragraph(f"Detalle: {suggestion.explanation}", body))

    story.append(PageBreak())
    story.append(Paragraph("Detalle de coincidencias por fuente", styles["Heading1"]))
    if not sources:
        story.append(Paragraph("Sin detalle de fuentes.", body))
    else:
        for idx, source in enumerate(sources, start=1):
            story.append(Paragraph(f"Fuente {idx}: {source.title or 'Sin título'}", styles["Heading3"]))
            story.append(Paragraph(f"URL: {source.url}", body))
            story.append(Paragraph(f"Similitud: {source.similarity}%", body))

            segments, metrics = _parse_source_payload(source.matched_text)
            if metrics:
                story.append(Paragraph(
                    "Métricas: "
                    f"copia literal={metrics.get('exact_similarity', 0)}%, "
                    f"paráfrasis={metrics.get('paraphrase_similarity', 0)}%, "
                    f"palabras coincidentes={metrics.get('matched_words', 0)}",
                    body,
                ))

            if not segments:
                story.append(Paragraph("Sin cita textual verificable en esta fuente.", body))
            else:
                for seg in segments[:15]:
                    excerpt = _segment_excerpt(seg)
                    if excerpt:
                        story.append(Paragraph(f"- {excerpt}", body))
            story.append(Spacer(1, 6))

    story.append(PageBreak())
    story.append(Paragraph("Comentarios de Plagio (Notas)", styles["Heading1"]))
    active_notes = [n for n in notes if n["hits"] > 0]
    if not active_notes:
        story.append(Paragraph("No se generaron anotaciones de plagio con coincidencia literal suficiente.", body))
    else:
        for note in active_notes[:120]:
            note_text = (
                f"<b>Nota [{note['id']}]</b> - Similitud fuente: {note['similarity']}%<br/>"
                f"<b>Fuente:</b> {html.escape(note['source_title'])}<br/>"
                f"<b>URL:</b> {html.escape(note['source_url'] or '')}<br/>"
                f"<b>Texto detectado:</b> {html.escape(note['phrase'])}<br/>"
                f"<b>Sección:</b> Texto original resaltado (final del informe)."
            )
            story.append(Paragraph(note_text, comment_style))

    story.append(PageBreak())
    story.append(Paragraph("Texto original cargado", styles["Heading1"]))
    for block in _iter_text_blocks(analysis.original_text, max_chars=1800):
        annotated_block = _annotate_text_block(block, notes)
        story.append(Paragraph(annotated_block, body))

    doc.build(story)
    buffer.seek(0)

    filename = _safe_filename(analysis.title)
    return StreamingResponse(
        buffer,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}_reporte.pdf"'},
    )


def _db_progress(analysis_id: str) -> dict | None:
    with SessionLocal() as db:
        analysis = db.get(Analysis, analysis_id)
        if not analysis:
            return None
        return {"status": analysis.status, "progress": analysis.progress or 0, "error": analysis.error,
                "stats": analysis.stats}


@app.get("/api/analyze/{analysis_id}/progress")
async def analysis_progress(analysis_id: str):
    """Progreso en vivo por HTTP (respaldo cuando el WebSocket se corta)."""
    snap = analysis_runner.snapshot(analysis_id)
    if snap is not None and snap["status"] == "processing" and analysis_runner.is_running(analysis_id):
        return snap  # en curso: el estado está en memoria, sin consultar la base de datos
    db_state = await traffic.run_in("db", _db_progress, analysis_id)
    if db_state is None:
        raise HTTPException(status_code=404, detail="Análisis no encontrado")
    if db_state["status"] in ("pending", "processing") and not analysis_runner.is_running(analysis_id):
        analysis_runner.ensure_started(analysis_id)  # reanuda tras un reinicio del servidor
    snap = analysis_runner.snapshot(analysis_id)
    if snap is None or db_state["status"] == "completed":
        return {"status": db_state["status"], "progress": 100 if db_state["status"] == "completed" else db_state["progress"],
                "message": "Análisis completado" if db_state["status"] == "completed" else "En cola...",
                "error": db_state["error"], "activity": None, "log": []}
    return snap


@app.websocket("/ws/analyze/{analysis_id}")
async def websocket_analyze(websocket: WebSocket, analysis_id: str):
    """Transmite el estado en vivo. Cerrar la conexión NO detiene el análisis."""
    await websocket.accept()
    try:
        db_state = await traffic.run_in("db", _db_progress, analysis_id)
        if db_state is None:
            await websocket.send_json({"type": "error", "message": "Análisis no encontrado"})
            return
        if db_state["status"] == "completed":
            await websocket.send_json({"type": "complete", "stats": db_state["stats"]})
            return

        analysis_runner.ensure_started(analysis_id)
        last_version = -1
        last_sent = 0.0
        while True:
            snap = analysis_runner.snapshot(analysis_id)
            now = time.monotonic()
            if snap and (snap["version"] != last_version or now - last_sent >= 4):
                # Además de los cambios, se envía un latido cada 4 s para mantener viva la conexión.
                await websocket.send_json({"type": "progress", **snap})
                last_version = snap["version"]
                last_sent = now
            if snap and snap["status"] == "completed":
                state = analysis_runner.LIVE.get(analysis_id) or {}
                await websocket.send_json({"type": "complete", "stats": state.get("stats")})
                return
            if snap and snap["status"] == "failed":
                await websocket.send_json({"type": "error", "message": snap.get("error") or "Error durante el análisis"})
                return
            if not snap and not analysis_runner.is_running(analysis_id):
                analysis_runner.ensure_started(analysis_id)
            await asyncio.sleep(0.5)
    except WebSocketDisconnect:
        pass  # el análisis continúa en segundo plano
    except Exception as exc:
        logger.info("websocket closed: %s", exc)
    finally:
        try:
            await websocket.close()
        except Exception:
            pass


@app.get("/api/styles")
async def get_styles():
    return {"status": "ok", "styles": CITATION_STYLES}


@app.post("/api/format/citation")
async def format_citation(
    style: str = Form(...),
    source_type: str = Form(...),
    author: str = Form(""),
    title: str = Form(""),
    year: str = Form(""),
    url: str = Form(""),
    publisher: str = Form(""),
    journal: str = Form(""),
    volume: str = Form(""),
    issue: str = Form(""),
    pages: str = Form(""),
    doi: str = Form(""),
    site_name: str = Form(""),
):
    formatters = {"apa": format_apa, "mla": format_mla, "chicago": format_chicago}
    formatter = formatters.get(style)
    if not formatter:
        raise HTTPException(status_code=400, detail=f"Estilo no soportado: {style}")

    data = {
        "author": author, "title": title, "year": year,
        "url": url, "publisher": publisher, "journal": journal,
        "volume": volume, "issue": issue, "pages": pages,
        "doi": doi, "site_name": site_name,
    }

    try:
        citation = formatter(source_type, data)
        return {"status": "ok", "citation": citation, "style": style}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
