"""Ejecución de análisis en segundo plano con estado en vivo.

El análisis ya no vive dentro del WebSocket: si la conexión se corta (Render
cierra conexiones, el usuario cambia de pestaña, la red falla) el análisis
continúa, y el navegador puede reconectarse o consultar el progreso por HTTP.

LIVE[analysis_id] guarda en memoria el estado actual (porcentaje, etapa, el
fragmento del documento que se está buscando, la fuente que se está
verificando y un registro de las últimas actividades).

Uso masivo: como máximo MAX_CONCURRENT_ANALYSES análisis se ejecutan a la vez; el
resto espera en una cola por orden de llegada y ve su posición en vivo. Así cada
análisis en curso tiene CPU, memoria y turnos de búsqueda suficientes, en vez de
que todos avancen lento y terminen por tiempo máximo con fuentes sin revisar.
"""

import asyncio
import json
import logging
import time
from collections import deque
from datetime import datetime

from config import ENABLE_REPOSITORY, MAX_CONCURRENT_ANALYSES
from models.database import Analysis, SessionLocal, Source, Suggestion
from plagiarism import traffic

logger = logging.getLogger(__name__)

LIVE: dict[str, dict] = {}
TASKS: dict[str, asyncio.Task] = {}
_LOG_SIZE = 12
_STEP_HEARTBEAT_S = 5  # cada cuánto avisa un paso largo que sigue en marcha

_WAITING: list[str] = []   # análisis en cola, por orden de llegada
_RUNNING: set[str] = set()  # análisis con turno de ejecución
_SLOTS: asyncio.Semaphore | None = None


def _slots() -> asyncio.Semaphore:
    global _SLOTS
    if _SLOTS is None:
        _SLOTS = asyncio.Semaphore(max(1, MAX_CONCURRENT_ANALYSES))
    return _SLOTS


def queue_info() -> dict:
    return {"running": len(_RUNNING), "waiting": len(_WAITING), "max_concurrent": max(1, MAX_CONCURRENT_ANALYSES)}


# --------------------------------------------------------------------------- estimación de espera
# Duración real de los últimos análisis (palabras, segundos de ejecución) para estimar tiempos.
_DURATIONS: deque = deque(maxlen=30)
_AUX_TASKS: set = set()
_BASE_SECONDS = 30.0             # costo fijo aproximado de un análisis
_DEFAULT_SECONDS_PER_WORD = 0.025  # medido en el plan gratuito de Render (~7 min para 17 000 palabras)


def _seconds_per_word() -> float:
    rates = sorted(max(0.0, secs - _BASE_SECONDS) / max(words, 1) for words, secs in _DURATIONS if words > 0)
    if not rates:
        return _DEFAULT_SECONDS_PER_WORD
    # Mediana: un análisis atípico no distorsiona la estimación. Con un piso razonable para que
    # análisis cortos (que casi solo usan el índice local) no hagan prometer tiempos irreales.
    return max(0.005, rates[len(rates) // 2])


def _expected_seconds(word_count: int) -> float:
    return _BASE_SECONDS + _seconds_per_word() * max(word_count, 0)


def _remaining_seconds(state: dict) -> float:
    expected = _expected_seconds(state.get("word_count") or 0)
    elapsed = time.time() - (state.get("run_started") or time.time())
    progress = state.get("progress") or 0
    if progress >= 15:
        # Con avance suficiente, el ritmo real de este análisis es mejor estimador.
        by_progress = elapsed * (100 - progress) / progress
        return max(10.0, (by_progress + max(expected - elapsed, 0)) / 2)
    return max(10.0, expected - elapsed)


def queue_details(mine: str | None = None) -> dict:
    """Estado de la cola sin datos privados (sin títulos ni textos): solo tamaño y avance."""
    max_concurrent = max(1, MAX_CONCURRENT_ANALYSES)
    items = []
    slot_free_at: list[float] = []
    for aid in sorted(_RUNNING, key=lambda a: (LIVE.get(a) or {}).get("run_started") or 0):
        state = LIVE.get(aid) or {}
        remaining = _remaining_seconds(state)
        slot_free_at.append(remaining)
        items.append({
            "status": "running",
            "word_count": state.get("word_count") or 0,
            "progress": state.get("progress") or 0,
            "elapsed_seconds": int(time.time() - (state.get("run_started") or time.time())),
            "remaining_seconds": int(remaining),
            "mine": aid == mine,
        })
    slot_free_at += [0.0] * max(0, max_concurrent - len(slot_free_at))
    for position, aid in enumerate(list(_WAITING), start=1):
        state = LIVE.get(aid) or {}
        slot_free_at.sort()
        starts_in = slot_free_at[0]
        duration = _expected_seconds(state.get("word_count") or 0)
        slot_free_at[0] = starts_in + duration
        items.append({
            "status": "waiting",
            "position": position,
            "word_count": state.get("word_count") or 0,
            "starts_in_seconds": int(starts_in),
            "remaining_seconds": int(starts_in + duration),
            "mine": aid == mine,
        })
    slot_free_at.sort()
    return {
        "running": len(_RUNNING),
        "waiting": len(_WAITING),
        "max_concurrent": max_concurrent,
        "estimated_wait_seconds": int(slot_free_at[0]) if slot_free_at else 0,
        "seconds_per_1000_words": round(_seconds_per_word() * 1000, 1),
        "items": items,
    }


def _word_count_of(analysis_id: str) -> int:
    with SessionLocal() as db:
        analysis = db.get(Analysis, analysis_id)
        return (analysis.word_count or 0) if analysis else 0


async def _fill_word_count(analysis_id: str, state: dict) -> None:
    try:
        state["word_count"] = await traffic.run_in("db", _word_count_of, analysis_id)
    except Exception:
        pass


def _state(analysis_id: str) -> dict:
    state = LIVE.get(analysis_id)
    if state is None:
        state = LIVE[analysis_id] = {
            "status": "processing",
            "progress": 0,
            "message": "Iniciando análisis...",
            "stage": "start",
            "activity": None,
            "log": deque(maxlen=_LOG_SIZE),
            "found_sources": 0,
            "started_at": time.time(),
            "updated_at": time.time(),
            "version": 0,
            "error": None,
            "stats": None,
        }
    return state


def snapshot(analysis_id: str) -> dict | None:
    state = LIVE.get(analysis_id)
    if state is None:
        return None
    now = time.time()
    return {
        "status": state["status"],
        "progress": state["progress"],
        "message": state["message"],
        "stage": state["stage"],
        "activity": state["activity"],
        "log": list(state["log"]),
        "found_sources": state["found_sources"],
        "elapsed_seconds": int(now - state["started_at"]),
        "seconds_since_update": int(now - state["updated_at"]),
        "version": state["version"],
        "error": state["error"],
    }


async def emit(analysis_id: str, progress: int, message: str, activity: dict | None = None) -> None:
    """Actualiza el estado en vivo. Nunca bloquea ni falla."""
    state = _state(analysis_id)
    state["progress"] = max(state["progress"], int(progress))
    state["message"] = message
    if activity:
        state["activity"] = activity
        state["stage"] = activity.get("stage", state["stage"])
        if activity.get("found_sources") is not None:
            state["found_sources"] = activity["found_sources"]
        label = activity.get("log")
        if label:
            state["log"].append({"t": int(time.time() - state["started_at"]), "text": label})
    state["updated_at"] = time.time()
    state["version"] += 1


def is_running(analysis_id: str) -> bool:
    task = TASKS.get(analysis_id)
    return task is not None and not task.done()


def ensure_started(analysis_id: str) -> None:
    """Lanza el análisis si no está corriendo (idempotente)."""
    if is_running(analysis_id):
        return
    state = LIVE.get(analysis_id)
    if state and state["status"] in ("completed", "failed"):
        return
    _state(analysis_id)
    TASKS[analysis_id] = asyncio.create_task(_run(analysis_id))


# --------------------------------------------------------------------------- base de datos
# Se ejecuta en el grupo de hilos de base de datos: con Postgres en red, hacerlo dentro del
# bucle de eventos frenaba a todos los análisis y conexiones a la vez.

def _set_db_status(analysis_id: str, **fields) -> None:
    try:
        with SessionLocal() as db:
            analysis = db.get(Analysis, analysis_id)
            if analysis:
                for k, v in fields.items():
                    setattr(analysis, k, v)
                db.commit()
    except Exception as exc:
        logger.warning("could not update analysis status: %s", exc)


def _load_for_run(analysis_id: str) -> tuple[str, int, str, list[str]]:
    with SessionLocal() as db:
        analysis = db.get(Analysis, analysis_id)
        if not analysis:
            raise ValueError("Análisis no encontrado")
        text = analysis.original_text
        word_count = analysis.word_count
        title = analysis.title or ""
        # Opciones elegidas al enviar el documento (se guardan en stats hasta que hay resultados).
        options = analysis.stats if isinstance(analysis.stats, dict) else {}
        scan_sites = [s for s in options.get("scan_sites") or [] if isinstance(s, str)]
        # Reanudación tras un reinicio: se borran resultados parciales anteriores.
        db.query(Source).filter(Source.analysis_id == analysis_id).delete()
        db.query(Suggestion).filter(Suggestion.analysis_id == analysis_id).delete()
        analysis.status = "processing"
        analysis.progress = 0
        analysis.error = None
        db.commit()
    return text, word_count, title, scan_sites


def _save_results(analysis_id: str, sources: list[dict], suggestions: list[dict], stats: dict) -> None:
    with SessionLocal() as db:
        analysis = db.get(Analysis, analysis_id)
        if analysis is None:
            raise ValueError("Análisis no encontrado")
        for src in sources:
            payload = {
                "segments": src.get("matching_segments", []),
                "metrics": {k: src.get(k) for k in (
                    "exact_similarity", "paraphrase_similarity", "matched_words", "longest_match_words",
                    "source_word_count", "verified_full_text", "quoted_similarity", "exclusive_similarity",
                    "source_type", "providers", "login_required",
                )},
            }
            db.add(Source(
                analysis_id=analysis_id,
                url=src["url"],
                title=src["title"],
                similarity=src["similarity"],
                matched_text=json.dumps(payload),
                source_snippet=(src.get("snippet") or "")[:500],
            ))
        for sug in suggestions:
            db.add(Suggestion(
                analysis_id=analysis_id,
                type=sug["type"],
                severity=sug["severity"],
                suggestion_text=sug["suggestion"],
                explanation=sug.get("explanation", ""),
                improved_example=sug.get("improved_example"),
            ))
        analysis.stats = stats
        analysis.status = "completed"
        analysis.progress = 100
        analysis.completed_at = datetime.utcnow()
        db.commit()


def _index_analysis(analysis_id: str, title: str, text: str) -> None:
    """Agrega el documento al índice para detectar copias entre estudiantes (ENABLE_REPOSITORY)."""
    from plagiarism import source_index
    from plagiarism.text_utils import strip_bibliography

    source_index.add_document("analysis", analysis_id, title, strip_bibliography(text)[0])


# --------------------------------------------------------------------------- cola

async def _wait_turn(analysis_id: str) -> None:
    """Espera un turno de ejecución por orden de llegada, mostrando la posición en la cola."""
    slots = _slots()
    if not slots.locked():
        await slots.acquire()
        return
    _WAITING.append(analysis_id)
    acquire = asyncio.ensure_future(slots.acquire())
    try:
        shown = None
        while not acquire.done():
            ahead = _WAITING.index(analysis_id)
            if ahead != shown:
                shown = ahead
                message = (f"En cola: hay {ahead} análisis antes que el tuyo" if ahead
                           else "En cola: el tuyo es el siguiente")
                await emit(analysis_id, 1, message, {
                    "stage": "queue", "queue_position": ahead + 1, "running": len(_RUNNING), "log": message,
                })
            await asyncio.wait({acquire}, timeout=2.0)
        acquire.result()
    except BaseException:
        if acquire.done() and not acquire.cancelled() and acquire.exception() is None:
            slots.release()
        else:
            acquire.cancel()
        raise
    finally:
        _WAITING.remove(analysis_id)


async def _run(analysis_id: str) -> None:
    state = _state(analysis_id)
    if not state.get("word_count"):
        # En paralelo: esperar esta consulta antes de entrar a la cola alteraría el orden de llegada.
        task = asyncio.ensure_future(_fill_word_count(analysis_id, state))
        _AUX_TASKS.add(task)  # referencia fuerte: asyncio no garantiza conservar tareas sueltas
        task.add_done_callback(_AUX_TASKS.discard)
    try:
        await _wait_turn(analysis_id)
    except BaseException:
        TASKS.pop(analysis_id, None)
        raise
    _RUNNING.add(analysis_id)
    state["run_started"] = time.time()
    try:
        await _execute(analysis_id, state)
        if state.get("status") == "completed":
            _DURATIONS.append((state.get("word_count") or 0, time.time() - state["run_started"]))
    finally:
        _RUNNING.discard(analysis_id)
        _slots().release()
        TASKS.pop(analysis_id, None)
        # Limpieza diferida del estado en vivo para no acumular memoria.
        asyncio.get_running_loop().call_later(900, LIVE.pop, analysis_id, None)


def load_modules():
    """Importes diferidos (evitan ciclos). scikit-learn tarda ~2 s en cargarse: se importa en
    un hilo (y al arrancar el servidor) para no congelar a los demás usuarios."""
    from ai_detector.detector import detect_ai_text
    from nlp.readability import analyze_readability
    from nlp.suggestions import get_improvement_suggestions
    from plagiarism.pipeline import run_plagiarism_check
    from plagiarism.scoring import build_stats

    return detect_ai_text, analyze_readability, get_improvement_suggestions, run_plagiarism_check, build_stats


async def _execute(analysis_id: str, state: dict) -> None:
    (detect_ai_text, analyze_readability, get_improvement_suggestions,
     run_plagiarism_check, build_stats) = await asyncio.to_thread(load_modules)

    async def progress(pct: int, message: str, activity: dict | None = None) -> None:
        await emit(analysis_id, pct, message, activity)

    async def step(pct: int, message: str, fn, *args):
        """Ejecuta un paso pesado en un hilo y avisa cada pocos segundos que sigue en marcha,
        para que la pantalla no parezca detenida en el servidor gratuito (CPU lenta)."""
        task = asyncio.ensure_future(asyncio.to_thread(fn, *args))
        started = time.monotonic()
        while True:
            done, _ = await asyncio.wait({task}, timeout=_STEP_HEARTBEAT_S)
            if done:
                return task.result()
            await progress(pct, f"{message} (lleva {int(time.monotonic() - started)} s)")

    try:
        text, word_count, title, scan_sites = await traffic.run_in("db", _load_for_run, analysis_id)

        await progress(3, "Analizando legibilidad del texto...", {"stage": "readability", "log": "Legibilidad del texto"})
        readability = await step(3, "Analizando legibilidad del texto...", analyze_readability, text)

        await progress(6, "Detectando texto generado por IA...", {"stage": "ai", "log": "Detección de IA"})
        ai_detection = await step(6, "Detectando texto generado por IA...", detect_ai_text, text)

        report = await run_plagiarism_check(text, progress=progress, analysis_id=analysis_id, scan_sites=scan_sites)

        await progress(75, "Generando sugerencias de mejora...", {"stage": "suggestions", "log": "Sugerencias de mejora"})
        suggestions = await step(75, "Generando sugerencias de mejora...", get_improvement_suggestions, text)

        await progress(88, "Guardando resultados...", {"stage": "saving", "log": "Guardando resultados"})
        stats = build_stats(
            plagiarism_stats=report.stats,
            readability=readability,
            ai_detection=ai_detection,
            word_count=word_count,
            sources_checked=report.sources_checked,
        )
        await traffic.run_in("db", _save_results, analysis_id, report.sources, suggestions, stats)

        if ENABLE_REPOSITORY:
            traffic.background(_index_analysis, analysis_id, title, text)
        state["stats"] = stats
        state["status"] = "completed"
        await progress(100, "Análisis completado", {"stage": "done", "log": "Análisis completado"})
    except Exception as exc:
        logger.exception("analysis %s failed", analysis_id)
        state["status"] = "failed"
        state["error"] = str(exc) or "Error durante el análisis"
        await traffic.run_in("db", _set_db_status, analysis_id, status="failed", error=state["error"])
        await progress(state["progress"], "El análisis falló", {"stage": "error", "log": f"Error: {state['error']}"})
