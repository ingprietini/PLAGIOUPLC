"""Índice local de fuentes: lo que la plataforma ya descargó, consultable sin salir a internet.

Cada página, PDF o artículo descargado para un análisis queda indexado por huellas
(hashes de SHINGLE_SIZE palabras normalizadas, elegidas con winnowing). Al empezar un
análisis nuevo se buscan primero sus huellas aquí: si un estudiante copia de la misma
página que usó otro, la fuente aparece al instante y sin consultar ningún buscador.

Con uso masivo es el método que mejor escala: cuanto más se usa la plataforma, más
fuentes conoce y menos consultas externas necesita (que son las que provocan bloqueos).
En el mismo índice se guardan los documentos analizados si ENABLE_REPOSITORY=true
(detección de copia entre estudiantes sin compararlos uno por uno).

Tipos de documento: "page" (texto descargado; se relee de la caché de páginas),
"abstract" (resumen entregado por OpenAlex, Crossref o un repositorio; se guarda en la
caché de páginas con el prefijo "abstract:") y "analysis" (documento previo).

Tamaño: ~1 huella cada 7 palabras (LOCAL_INDEX_WINDOW=14) y como máximo
LOCAL_INDEX_MAX_FINGERPRINTS por documento, unos 60 bytes por huella en Postgres. Las
páginas y resúmenes vencidos (CACHE_TTL_DAYS) se borran en la limpieza periódica.
"""

import hashlib
import logging
from collections import deque
from datetime import datetime

from sqlalchemy import delete, func, insert, select
from sqlalchemy.exc import IntegrityError

from config import LOCAL_INDEX_MAX_FINGERPRINTS, LOCAL_INDEX_WINDOW, SHINGLE_SIZE
from models.database import Analysis, IndexDoc, IndexFingerprint, SessionLocal, engine
from plagiarism.text_utils import is_content_word, strip_bibliography, tokenize

logger = logging.getLogger(__name__)

MIN_INDEX_CHARS = 400   # textos más cortos (menús, avisos, errores) no aportan
MIN_SHARED = 2          # huellas en común para considerar candidato a un documento
ABSTRACT_PREFIX = "abstract:"  # clave de los resúmenes en la caché de páginas
_EXTERNAL_KINDS = ("page", "abstract")


def _query_batch() -> int:
    # SQLite antiguo admite 999 parámetros por consulta; Postgres, muchos más.
    return 900 if engine.dialect.name == "sqlite" else 4000


def _hash64(words: list[str]) -> int:
    digest = hashlib.blake2b(" ".join(words).encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)  # cabe en BIGINT


def shingle_hashes(text: str, k: int = SHINGLE_SIZE) -> list[int]:
    """Hash de cada secuencia de k palabras con al menos 2 palabras con contenido."""
    words = tokenize(text).words
    out: list[int] = []
    for i in range(len(words) - k + 1):
        gram = words[i:i + k]
        if sum(1 for w in gram if is_content_word(w)) >= 2:
            out.append(_hash64(gram))
    return out


def winnow(hashes: list[int], window: int = LOCAL_INDEX_WINDOW) -> set[int]:
    """Huellas representativas: el mínimo de cada ventana de `window` hashes.

    Garantiza que cualquier tramo común de al menos window + k - 1 palabras comparte
    al menos una huella con el documento, guardando solo ~2/(window+1) de los hashes.
    """
    if len(hashes) <= window:
        return set(hashes)
    selected: set[int] = set()
    dq: deque[int] = deque()
    for i, h in enumerate(hashes):
        while dq and hashes[dq[-1]] >= h:
            dq.pop()
        dq.append(i)
        if dq[0] <= i - window:
            dq.popleft()
        if i >= window - 1:
            selected.add(hashes[dq[0]])
    return selected


def document_fingerprints(text: str) -> set[int]:
    """Huellas de un documento, espaciadas en los muy largos para no pasar del tope."""
    hashes = shingle_hashes(text)
    cap = max(1, LOCAL_INDEX_MAX_FINGERPRINTS)
    window = max(LOCAL_INDEX_WINDOW, (2 * len(hashes)) // cap)
    fps = winnow(hashes, window)
    if len(fps) > cap:
        fps = set(sorted(fps)[:cap])  # selección determinista (los hashes menores)
    return fps


def _key(kind: str, ref: str) -> str:
    return hashlib.sha256(f"{kind}:{ref}".encode("utf-8")).hexdigest()


def add_document(kind: str, ref: str, title: str, text: str) -> bool:
    """Indexa un documento (o lo reindexa si su contenido cambió). Se ejecuta en un hilo de fondo.

    Devuelve True si escribió en el índice.
    """
    if not text or len(text) < MIN_INDEX_CHARS:
        return False
    fps = document_fingerprints(text)
    if not fps:
        return False
    key = _key(kind, ref)
    content_hash = hashlib.sha256(text.encode("utf-8", "ignore")).hexdigest()
    try:
        with SessionLocal() as db:
            doc = db.execute(select(IndexDoc).where(IndexDoc.key == key)).scalar_one_or_none()
            if doc is not None and doc.content_hash == content_hash:
                return False
            now = datetime.utcnow()
            if doc is None:
                doc = IndexDoc(key=key, kind=kind, ref=ref, title=(title or "")[:300], content_hash=content_hash,
                               fingerprints=len(fps), created_at=now)
                db.add(doc)
                db.flush()
            else:
                db.execute(delete(IndexFingerprint).where(IndexFingerprint.doc_id == doc.id))
                doc.title = (title or doc.title or "")[:300]
                doc.content_hash = content_hash
                doc.fingerprints = len(fps)
                doc.created_at = now
            db.execute(insert(IndexFingerprint), [{"hash": h, "doc_id": doc.id} for h in sorted(fps)])
            db.commit()
        return True
    except IntegrityError:
        return False  # otro proceso lo indexó a la vez


def index_abstract(url: str, title: str, text: str) -> bool:
    """Guarda un resumen académico para encontrarlo después sin volver a consultar la API."""
    from plagiarism import cache

    if not add_document("abstract", url, title, text):
        return False
    cache.put_page(ABSTRACT_PREFIX + url, text)
    return True


def find_candidates(text: str, limits: dict[str, int], exclude_refs: set[str] | None = None) -> list[dict]:
    """Documentos indexados que comparten más huellas con `text`, de mayor a menor.

    limits: máximo de documentos por tipo, p. ej. {"page": 25, "abstract": 12}.
    """
    limits = {kind: n for kind, n in limits.items() if n > 0}
    hashes = sorted(set(shingle_hashes(text)))
    if not hashes or not limits:
        return []
    exclude = exclude_refs or set()
    batch = _query_batch()
    counts: dict[int, int] = {}
    with SessionLocal() as db:
        for i in range(0, len(hashes), batch):
            chunk = hashes[i:i + batch]
            rows = db.execute(
                select(IndexFingerprint.doc_id, func.count())
                .where(IndexFingerprint.hash.in_(chunk))
                .group_by(IndexFingerprint.doc_id)
            ).all()
            for doc_id, n in rows:
                counts[doc_id] = counts.get(doc_id, 0) + int(n)
        # Orden determinista: más huellas en común primero; a igualdad, el documento más antiguo.
        ranked = sorted(((d, n) for d, n in counts.items() if n >= MIN_SHARED), key=lambda kv: (-kv[1], kv[0]))
        if not ranked:
            return []
        ids = [d for d, _ in ranked[: sum(limits.values()) * 4]]
        docs: dict[int, IndexDoc] = {}
        for i in range(0, len(ids), batch):
            for d in db.execute(
                select(IndexDoc).where(IndexDoc.id.in_(ids[i:i + batch]), IndexDoc.kind.in_(list(limits)))
            ).scalars():
                docs[d.id] = d
        taken = dict.fromkeys(limits, 0)
        out: list[dict] = []
        for doc_id, shared in ranked:
            doc = docs.get(doc_id)
            if doc is None or doc.ref in exclude or taken[doc.kind] >= limits[doc.kind]:
                continue
            taken[doc.kind] += 1
            out.append({"kind": doc.kind, "ref": doc.ref, "title": doc.title or "", "shared": shared})
    return out


def load_analyses(ids: list[str]) -> dict[str, dict]:
    """Texto de análisis previos (repositorio) para compararlos."""
    if not ids:
        return {}
    with SessionLocal() as db:
        rows = (
            db.query(Analysis.id, Analysis.title, Analysis.original_text, Analysis.created_at)
            .filter(Analysis.id.in_(ids), Analysis.status == "completed")
            .all()
        )
    return {r.id: {"title": r.title, "text": r.original_text or "", "created_at": r.created_at} for r in rows}


def backfill_analyses(max_docs: int) -> int:
    """Indexa los análisis completados recientes que aún no están en el índice."""
    with SessionLocal() as db:
        indexed = {ref for (ref,) in db.query(IndexDoc.ref).filter(IndexDoc.kind == "analysis")}
        rows = (
            db.query(Analysis.id, Analysis.title, Analysis.original_text)
            .filter(Analysis.status == "completed")
            .order_by(Analysis.created_at.desc())
            .limit(max_docs)
            .all()
        )
    added = 0
    for row in rows:
        if row.id not in indexed and add_document("analysis", row.id, row.title or "",
                                                  strip_bibliography(row.original_text or "")[0]):
            added += 1
    return added


def purge_pages_older_than(cutoff: datetime) -> int:
    """Quita del índice las páginas y resúmenes cuya caché venció (se reindexan si vuelven a aparecer)."""
    with SessionLocal() as db:
        ids = [i for (i,) in db.execute(
            select(IndexDoc.id).where(IndexDoc.kind.in_(_EXTERNAL_KINDS), IndexDoc.created_at < cutoff))]
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            db.execute(delete(IndexFingerprint).where(IndexFingerprint.doc_id.in_(chunk)))
            db.execute(delete(IndexDoc).where(IndexDoc.id.in_(chunk)))
        db.commit()
    return len(ids)


def stats() -> dict:
    with SessionLocal() as db:
        rows = db.execute(
            select(IndexDoc.kind, func.count(), func.coalesce(func.sum(IndexDoc.fingerprints), 0)).group_by(IndexDoc.kind)
        ).all()
    return {kind: {"documents": int(n), "fingerprints": int(fp)} for kind, n, fp in rows}
