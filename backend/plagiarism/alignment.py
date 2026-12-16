"""Comparación documento ↔ fuente.

Reemplaza al Winnowing con Jaccard y al TF-IDF global anteriores, que daban
porcentajes cercanos a 0 aunque hubiera párrafos copiados (Jaccard divide por el
tamaño de ambos textos) y cambiaban según qué otras fuentes aparecieran.

Ahora, para cada fuente se calcula qué palabras del documento proceden de ella:

1. Coincidencia literal: las huellas de N palabras normalizadas (sin tildes ni
   mayúsculas) que comparten documento y fuente sirven de semilla, y cada semilla se
   extiende palabra por palabra mientras ambos textos sigan iguales. Se ignoran las
   huellas formadas solo por palabras vacías.
2. Tramos con retoques: tramos exactos que aparecen en el MISMO orden y a la misma
   distancia en el documento y en la fuente, separados por pocas palabras cambiadas
   (MATCH_GAP_WORDS), se unen. Antes se unían huellas halladas en cualquier parte de la
   fuente, y una frase hecha repetida ("de la base de datos" en dos celdas de una tabla)
   parecía una copia de 13 palabras. Un tramo vale si mide al menos MIN_MATCH_WORDS
   palabras y tiene MIN_MATCH_CONTENT_WORDS palabras con contenido distintas.
3. No son copia: entradas bibliográficas (en el documento o en la lista de referencias
   de la fuente) ni títulos de obras citados (tramos cortos en Mayúsculas Iniciales).
4. Paráfrasis: oraciones no copiadas literalmente se comparan con las de la
   fuente mediante TF-IDF de n-gramas de caracteres (insensible al orden de las
   palabras), ajustado SOLO con ese par documento-fuente. Se acepta si:
   a) la similitud supera PARAPHRASE_THRESHOLD y comparten la mitad de las
      palabras con contenido, o
   b) la similitud es algo menor pero comparten ≥60% de raíces (Jaccard) y al
      menos 6: oraciones reordenadas con algún sinónimo.
5. Citas: tramos literales que están entre comillas se reportan como "cita" y
   no suman a la similitud global (EXCLUDE_QUOTES).

Cada coincidencia literal guarda el fragmento del documento y el de la fuente que
coinciden de verdad, con la posición del tramo para resaltarlo.

El resultado es determinista: mismo documento + misma fuente => mismo valor.
"""

from dataclasses import dataclass, field

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

from config import (
    EXCLUDE_QUOTES,
    MATCH_GAP_WORDS,
    MIN_MATCH_CONTENT_WORDS,
    MIN_MATCH_WORDS,
    PARAPHRASE_THRESHOLD,
    SHINGLE_SIZE,
)
from plagiarism.text_utils import (
    Sentence,
    Tokens,
    bibliography_start,
    content_stem,
    is_content_word,
    quoted_token_ranges,
    reference_spans,
    split_sentences,
    tokenize,
    tokens_in_spans,
)

# Una huella repetida más veces que esto (en la fuente o en el documento) no sirve de semilla:
# son encabezados, tablas o fórmulas que no indican de qué parte se copió.
_MAX_GRAM_REPEATS = 25
# Tramos de hasta este largo escritos casi todo en Mayúsculas Iniciales: títulos de obras citadas.
_TITLE_MAX_WORDS = 20


@dataclass
class PreparedDocument:
    text: str
    tokens: Tokens
    sentences: list[Sentence]
    shingle_positions: dict[tuple[str, ...], list[int]]
    sentence_texts: list[str]
    sentence_stems: list[frozenset[str]]
    quoted: frozenset[int] = frozenset()
    # Tokens de entradas bibliográficas: no se buscan ni cuentan como copia.
    references: frozenset[int] = frozenset()


@dataclass
class SourceMatch:
    url: str
    title: str
    exact_words: set[int] = field(default_factory=set)
    paraphrase_words: set[int] = field(default_factory=set)
    quoted_words: set[int] = field(default_factory=set)
    segments: list[dict] = field(default_factory=list)
    source_word_count: int = 0
    longest_run: int = 0

    @property
    def covered_words(self) -> set[int]:
        return self.exact_words | self.paraphrase_words


@dataclass(frozen=True)
class _Run:
    """Tramo copiado: [doc_a, doc_b) del documento equivale a [src_a, src_b) de la fuente."""

    doc_a: int
    doc_b: int
    src_a: int
    src_b: int
    matched: int  # palabras idénticas (sin las cambiadas entre tramos exactos)


def _informative(gram: tuple[str, ...]) -> bool:
    return sum(1 for w in gram if is_content_word(w)) >= 2


def _shingles(words: list[str], n: int):
    for i in range(len(words) - n + 1):
        gram = tuple(words[i:i + n])
        if _informative(gram):
            yield i, gram


def prepare_document(text: str) -> PreparedDocument:
    tokens = tokenize(text)
    sentences = split_sentences(text, tokens)
    positions: dict[tuple[str, ...], list[int]] = {}
    for i, gram in _shingles(tokens.words, SHINGLE_SIZE):
        positions.setdefault(gram, []).append(i)
    sentence_texts = [" ".join(tokens.words[s.start_token:s.end_token]) for s in sentences]
    sentence_stems = [
        frozenset(content_stem(w) for w in tokens.words[s.start_token:s.end_token] if is_content_word(w))
        for s in sentences
    ]
    quoted: set[int] = set()
    if EXCLUDE_QUOTES:
        for a, b in quoted_token_ranges(text, tokens):
            quoted.update(range(a, b))
    references = frozenset(tokens_in_spans(tokens, reference_spans(text)))
    return PreparedDocument(text, tokens, sentences, positions, sentence_texts, sentence_stems,
                            frozenset(quoted), references)


# --------------------------------------------------------------------------- copia literal

def _exact_pieces(doc: PreparedDocument, src_tokens: Tokens) -> list[tuple[int, int, int]]:
    """Tramos exactos máximos (inicio_doc, inicio_fuente, largo) que contienen una huella común."""
    n = SHINGLE_SIZE
    src_index: dict[tuple[str, ...], list[int]] = {}
    for i, gram in _shingles(src_tokens.words, n):
        positions = src_index.setdefault(gram, [])
        if len(positions) <= _MAX_GRAM_REPEATS:
            positions.append(i)

    seeds: list[tuple[int, int]] = []
    for gram, doc_positions in doc.shingle_positions.items():
        src_positions = src_index.get(gram)
        if not src_positions or len(src_positions) > _MAX_GRAM_REPEATS or len(doc_positions) > _MAX_GRAM_REPEATS:
            continue
        seeds.extend((p, s) for p in doc_positions for s in src_positions)
    seeds.sort()

    doc_words, src_words = doc.tokens.words, src_tokens.words
    diagonal_end: dict[int, int] = {}  # desplazamiento fuente-documento -> fin del último tramo
    pieces: list[tuple[int, int, int]] = []
    for p, s in seeds:
        diagonal = s - p
        if diagonal_end.get(diagonal, -1) > p:
            continue  # la semilla está dentro de un tramo ya extendido
        a, b = p, s
        while a > 0 and b > 0 and doc_words[a - 1] == src_words[b - 1]:
            a -= 1
            b -= 1
        e, f = p + n, s + n
        while e < len(doc_words) and f < len(src_words) and doc_words[e] == src_words[f]:
            e += 1
            f += 1
        diagonal_end[diagonal] = e
        pieces.append((a, b, e - a))
    return pieces


def _chain(pieces: list[tuple[int, int, int]], gap: int) -> list[_Run]:
    """Une tramos exactos consecutivos en ambos textos (copia con algunas palabras cambiadas).

    Programación dinámica: cada tramo puede seguir a otro que termina como mucho `gap`
    palabras antes en el documento Y en la fuente. Se extraen primero las cadenas más largas.
    """
    if not pieces:
        return []
    pieces = sorted(pieces)
    best = [length for _, _, length in pieces]
    prev = [-1] * len(pieces)
    by_end: dict[int, list[int]] = {}
    for i, (p, s, length) in enumerate(pieces):
        for doc_gap in range(gap + 1):
            for j in by_end.get(p - doc_gap, ()):
                pj, sj, lj = pieces[j]
                if 0 <= s - (sj + lj) <= gap and best[j] + length > best[i]:
                    best[i], prev[i] = best[j] + length, j
        by_end.setdefault(p + length, []).append(i)

    used = [False] * len(pieces)
    runs: list[_Run] = []
    for i in sorted(range(len(pieces)), key=lambda k: (-best[k], pieces[k])):
        if used[i]:
            continue
        chain: list[int] = []
        j = i
        while j != -1 and not used[j]:
            chain.append(j)
            used[j] = True
            j = prev[j]
        chain.reverse()
        first, last = pieces[chain[0]], pieces[chain[-1]]
        runs.append(_Run(first[0], last[0] + last[2], first[1], last[1] + last[2],
                         sum(pieces[k][2] for k in chain)))
    return runs


def _exact_runs(doc: PreparedDocument, src_tokens: Tokens) -> list[_Run]:
    """Tramos copiados válidos, sin solaparse en el documento, en orden de aparición."""
    words = doc.tokens.words
    valid = [
        r for r in _chain(_exact_pieces(doc, src_tokens), MATCH_GAP_WORDS)
        if r.doc_b - r.doc_a >= MIN_MATCH_WORDS
        and len({w for w in words[r.doc_a:r.doc_b] if is_content_word(w)}) >= MIN_MATCH_CONTENT_WORDS
    ]
    taken: set[int] = set()
    accepted: list[_Run] = []
    # Un mismo pasaje del documento puede coincidir con dos lugares de la fuente: vale el más largo.
    for r in sorted(valid, key=lambda r: (-r.matched, r.doc_a, r.src_a)):
        span = range(r.doc_a, r.doc_b)
        if sum(1 for t in span if t in taken) > 0.5 * len(span):
            continue
        taken.update(span)
        accepted.append(r)
    return sorted(accepted, key=lambda r: (r.doc_a, r.src_a))


def _title_like(doc: PreparedDocument, a: int, b: int) -> bool:
    """Tramo corto escrito casi todo en Mayúsculas Iniciales: el título de una obra citada."""
    if b - a > _TITLE_MAX_WORDS:
        return False
    content = capitalized = 0
    for t in range(a, b):
        if not is_content_word(doc.tokens.words[t]):
            continue
        content += 1
        if doc.text[doc.tokens.spans[t][0]].isupper():
            capitalized += 1
    return content >= 3 and capitalized >= 0.8 * content


def _source_references(src_text: str, src_tokens: Tokens) -> set[int]:
    """Tokens de la fuente que pertenecen a su lista de referencias o a entradas bibliográficas."""
    spans = reference_spans(src_text)
    start = bibliography_start(src_text)
    if start is not None:
        spans.append((start, len(src_text)))
    return tokens_in_spans(src_tokens, spans)


# --------------------------------------------------------------------------- paráfrasis

def _mostly_names(doc: PreparedDocument, a: int, b: int) -> bool:
    """La mitad o más de las palabras con contenido empiezan con mayúscula: nombres propios y
    títulos de obras (una oración que cita un artículo por su título no es una paráfrasis)."""
    content = capitalized = 0
    for t in range(a, b):
        if is_content_word(doc.tokens.words[t]):
            content += 1
            capitalized += doc.text[doc.tokens.spans[t][0]].isupper()
    return content > 0 and capitalized >= 0.5 * content


def _paraphrase_matches(
    doc: PreparedDocument,
    src_text: str,
    src_tokens: Tokens,
    skip_words: set[int],
    src_references,
) -> list[tuple[int, int, int, float]]:
    """(oración_doc, inicio_tok_fuente, fin_tok_fuente, similitud) para oraciones parafraseadas.

    skip_words: palabras ya explicadas (copia literal, cita o referencia bibliográfica).
    src_references(): tokens de la lista de referencias de la fuente (no se comparan).
    """
    candidates: list[int] = []
    for idx, s in enumerate(doc.sentences):
        length = s.end_token - s.start_token
        if length < 8 or len(doc.sentence_stems[idx]) < 4:
            continue
        already = sum(1 for p in range(s.start_token, s.end_token) if p in skip_words)
        if already / length >= 0.5 or _mostly_names(doc, s.start_token, s.end_token):
            continue
        candidates.append(idx)
    if not candidates:
        return []

    refs = src_references()
    src_sentences = [
        s for s in split_sentences(src_text, src_tokens)
        if s.end_token - s.start_token >= 6
        and sum(1 for t in range(s.start_token, s.end_token) if t in refs) < 0.5 * (s.end_token - s.start_token)
    ]
    if not src_sentences:
        return []

    # Prefiltro barato: la fuente debe compartir palabras con contenido con la oración.
    src_vocab = frozenset(content_stem(w) for w in src_tokens.words if is_content_word(w))
    candidates = [i for i in candidates if len(doc.sentence_stems[i] & src_vocab) / len(doc.sentence_stems[i]) >= 0.6]
    if not candidates:
        return []

    src_texts = [" ".join(src_tokens.words[s.start_token:s.end_token]) for s in src_sentences]
    src_stems = [
        frozenset(content_stem(w) for w in src_tokens.words[s.start_token:s.end_token] if is_content_word(w))
        for s in src_sentences
    ]
    doc_texts = [doc.sentence_texts[i] for i in candidates]

    vectorizer = TfidfVectorizer(analyzer="char_wb", ngram_range=(3, 5), sublinear_tf=True, dtype=np.float64)
    try:
        matrix = vectorizer.fit_transform(doc_texts + src_texts)
    except ValueError:
        return []
    sims = cosine_similarity(matrix[: len(doc_texts)], matrix[len(doc_texts):])

    found = []
    relaxed = PARAPHRASE_THRESHOLD - 0.12
    for row, doc_idx in enumerate(candidates):
        doc_stems = doc.sentence_stems[doc_idx]
        top = sims[row].argsort()[::-1][:5]
        for best in top:
            best = int(best)
            score = float(sims[row, best])
            if score < relaxed:
                break
            shared = len(doc_stems & src_stems[best])
            overlap = shared / max(1, len(doc_stems))
            jaccard = shared / max(1, len(doc_stems | src_stems[best]))
            if (score >= PARAPHRASE_THRESHOLD and overlap >= 0.5) or (jaccard >= 0.6 and shared >= 6):
                s = src_sentences[best]
                found.append((doc_idx, s.start_token, s.end_token, round(score, 4)))
                break
    return found


# --------------------------------------------------------------------------- comparación

def compare(doc: PreparedDocument, url: str, title: str, src_text: str, max_segments: int = 8) -> SourceMatch:
    src_tokens = tokenize(src_text)
    match = SourceMatch(url=url, title=title, source_word_count=len(src_tokens))
    if len(src_tokens) < SHINGLE_SIZE or not doc.tokens.words:
        return match

    segments: list[tuple[float, dict]] = []
    cached_refs: list[set[int]] = []

    def src_references() -> set[int]:
        if not cached_refs:
            cached_refs.append(_source_references(src_text, src_tokens))
        return cached_refs[0]

    for run in _exact_runs(doc, src_tokens):
        run_words = set(range(run.doc_a, run.doc_b))
        if len(run_words & doc.references) >= 0.5 * len(run_words) or _title_like(doc, run.doc_a, run.doc_b):
            continue  # referencia bibliográfica o título de una obra: es citar, no copiar
        src_refs = src_references()
        if src_refs and sum(1 for t in range(run.src_a, run.src_b) if t in src_refs) >= 0.5 * (run.src_b - run.src_a):
            continue  # coincide con la lista de referencias de la fuente: ambos citan la misma obra
        is_quote = bool(doc.quoted) and len(run_words & doc.quoted) >= 0.8 * len(run_words)
        if is_quote:
            match.quoted_words.update(run_words)
        else:
            match.exact_words.update(run_words)
            match.longest_run = max(match.longest_run, run.doc_b - run.doc_a)
        text_excerpt, text_a, text_b = doc.tokens.excerpt_marked(doc.text, run.doc_a, run.doc_b)
        source_excerpt, src_a, src_b = src_tokens.excerpt_marked(src_text, run.src_a, run.src_b)
        segments.append(((run.doc_b - run.doc_a) * (0.3 if is_quote else 1.0), {
            "match_type": "quote" if is_quote else "exact",
            "matched_words": run.doc_b - run.doc_a,
            "matched_phrase": doc.tokens.excerpt(doc.text, run.doc_a, min(run.doc_b, run.doc_a + 14), max_chars=160),
            "text_excerpt": text_excerpt,
            "text_mark": [text_a, text_b],
            "source_excerpt": source_excerpt,
            "source_mark": [src_a, src_b],
            "text_pos_start": doc.tokens.spans[run.doc_a][0],
            "text_pos_end": doc.tokens.spans[run.doc_b - 1][1],
        }))

    skip = match.exact_words | match.quoted_words | doc.references
    for doc_idx, s_start, s_end, score in _paraphrase_matches(doc, src_text, src_tokens, skip, src_references):
        s = doc.sentences[doc_idx]
        words = set(range(s.start_token, s.end_token)) - match.exact_words - match.quoted_words - doc.references
        if len(words) < 4:
            continue
        match.paraphrase_words.update(words)
        segments.append((len(words) * 0.8, {
            "match_type": "paraphrase",
            "matched_words": len(words),
            "similarity": round(score * 100, 1),
            "matched_phrase": "",
            "text_excerpt": doc.tokens.excerpt(doc.text, s.start_token, s.end_token),
            "source_excerpt": src_tokens.excerpt(src_text, s_start, s_end),
            "text_pos_start": doc.tokens.spans[s.start_token][0],
            "text_pos_end": doc.tokens.spans[s.end_token - 1][1],
        }))

    # Segmentos más largos primero; desempate por posición en el texto (determinista).
    segments.sort(key=lambda item: (-item[0], item[1]["text_pos_start"]))
    match.segments = [seg for _, seg in segments[:max_segments]]
    return match
