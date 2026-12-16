"""Utilidades de texto deterministas compartidas por todo el motor de plagio.

Todo el motor trabaja sobre tokens normalizados (minúsculas, sin tildes) pero
conserva la posición de cada token en el texto original para poder mostrar
fragmentos exactos al usuario.
"""

import hashlib
import re
import unicodedata
from dataclasses import dataclass

# Una palabra puede contener caracteres invisibles o cortarse con guion al final de línea
# ("pala-" + salto + "bra"); ambos se unen al normalizar. Son trucos habituales para evadir detectores.
_INVISIBLE = "\u200b\u200c\u200d\u2060\ufeff\u00ad"
_TOKEN_RE = re.compile(r"[^\W_]+(?:(?:[" + _INVISIBLE + r"]+|-[ \t]*\r?\n[ \t]*)[^\W_]+)*", re.UNICODE)
_INVISIBLE_RE = re.compile(r"[" + _INVISIBLE + r"]|-[ \t]*\r?\n[ \t]*")
# Letras cirílicas/griegas que se ven idénticas a las latinas.
_HOMOGLYPHS = str.maketrans({
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x", "і": "i", "ј": "j", "ѕ": "s",
    "ԁ": "d", "һ": "h", "ӏ": "l", "ɡ": "g", "ν": "v", "ο": "o", "α": "a", "ε": "e", "ι": "i", "κ": "k",
    "ρ": "p", "τ": "t", "υ": "u", "χ": "x",
    "А": "a", "В": "b", "Е": "e", "К": "k", "М": "m", "Н": "h", "О": "o", "Р": "p", "С": "c", "Т": "t",
    "Х": "x", "І": "i", "Ј": "j", "Ѕ": "s",
})
_LATIN_RE = re.compile(r"[a-zA-Z]")
_QUOTE_RE = re.compile(r"[\"“«„]([^\"”»“«]{40,1500}?)[\"”»]", re.DOTALL)
# Fin de oración: puntuación final, línea en blanco o separador de celdas de tabla (" | ", ver parser).
_SENTENCE_END_RE = re.compile(r"(?<=[.!?…])\s+|\n\s*\n+|[ \t]+\|[ \t]+")
# Inicio de un elemento de lista: viñeta, "1." / "1)" o "a)".
_LIST_MARKER_RE = re.compile(r"^(?:[•●○◦▪▫■□➢➤►✓✔\-–—*·]\s*|\d{1,2}[.)](?!\d)\s*|[a-zA-Z]\)\s+)")
_NUMBERING = r"(?:(?:cap[ií]tulo|secci[oó]n)[ \t]+)?(?:(?:\d{1,2}(?:\.\d{1,2})*|[ivxlc]{1,6})[.)\-–:]?[ \t]+)?"
_BIBLIO_HEADING_RE = re.compile(
    r"^[ \t]*" + _NUMBERING +
    r"(?:referencias(?:[ \t]+(?:bibliogr[aá]ficas|consultadas|citadas|documentales|electr[oó]nicas))?"
    r"(?:[ \t]+y[ \t]+(?:bibliograf[ií]a|webgraf[ií]a|fuentes(?:[ \t]+electr[oó]nicas)?))?"
    r"|bibliograf[ií]a(?:[ \t]+(?:consultada|citada|b[aá]sica|complementaria))?"
    r"(?:[ \t]+y[ \t]+(?:webgraf[ií]a|cibergraf[ií]a|referencias))?"
    r"|webgraf[ií]a|cibergraf[ií]a|lista[ \t]+de[ \t]+referencias"
    r"|fuentes[ \t]+(?:consultadas|citadas|bibliogr[aá]ficas|documentales|de[ \t]+informaci[oó]n)"
    r"|obras[ \t]+citadas|literatura[ \t]+citada|references(?:[ \t]+cited)?|reference[ \t]+list"
    r"|bibliography|works[ \t]+cited|refer[eê]ncias(?:[ \t]+bibliogr[aá]ficas)?)[ \t]*:?[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)
# Entrada de una lista de referencias. APA: "Apellido, A. B. (2003). Título..." u "Organización. (2023)."
# (punto antes del año entre paréntesis y punto después; en el texto corrido se escribe "Pérez (2020)").
_REF_APA_RE = re.compile(
    r"\.\s*\((?:1[89]|20)\d{2}[a-z]?(?:,\s*[^()\n]{1,40})?\)\.|\.\s*\((?:s\.\s?f|n\.\s?d)\.\)\.", re.IGNORECASE)
_REF_AUTHOR_RE = re.compile(
    r"^\s*(?:\[\d{1,3}\]\s*|\d{1,3}\.\s+)?[A-ZÁÉÍÓÚÑÜ][^\s,()]{1,30}(?:[ \-][A-ZÁÉÍÓÚÑÜ][^\s,()]{1,30}){0,2},"
    r"\s+(?:[A-ZÁÉÍÓÚÑÜ]\.\s?-?){1,3}")
_REF_IEEE_RE = re.compile(r"^\s*\[\d{1,3}\]\s+\S")
_REF_MARKER_RE = re.compile(
    r"https?://|\bdoi\b|recuperado\s+(?:de|el)|retrieved\s+from|disponible\s+en|\bpp?\.\s*\d|\bvol\.\s*\d"
    r"|\b\d+\s*\(\d+\)\s*[,:]\s*\d|\bisbn\b|\bissn\b|\beditorial\b|\(eds?\.\)|\bet\s+al\.",
    re.IGNORECASE)
# Enlaces y DOI citados en el documento.
_URL_RE = re.compile(r"https?://(?:[^\s<>\"'«»“”()\[\]{}|]|\([^\s()<>]*\))+", re.IGNORECASE)
_DOI_RE = re.compile(r"\b(10\.\d{4,9}/[^\s<>\"'«»“”]+)")

STOP_WORDS = frozenset([
    "a", "about", "above", "after", "again", "against", "al", "algo", "algunas", "algunos",
    "all", "am", "an", "and", "ante", "antes", "any", "are", "as", "at", "be", "because",
    "been", "before", "being", "below", "between", "both", "but", "by", "como", "con",
    "contra", "could", "cual", "cuando", "de", "del", "desde", "did", "do", "does",
    "doing", "donde", "down", "durante", "during", "e", "each", "el", "ella", "ellas",
    "ellos", "en", "entre", "era", "erais", "eran", "eras", "eres", "es", "esa", "esas",
    "ese", "eso", "esos", "esta", "estaba", "estabais", "estaban", "estabas", "estad",
    "estada", "estadas", "estado", "estados", "estamos", "estando", "estar", "estara",
    "estaran", "estaras", "estare", "estareis", "estaremos", "estaria", "estariais",
    "estariamos", "estarian", "estarias", "estas", "este", "estemos", "esto", "estos",
    "estoy", "estuve", "estuviera", "estuvierais", "estuvieramos", "estuvieran",
    "estuvieras", "estuvieron", "estuviese", "estuvieseis", "estuviesemos", "estuviesen",
    "estuvieses", "estuvimos", "estuviste", "estuvisteis", "few", "for", "from", "further",
    "ha", "habeis", "habia", "habiais", "habiamos", "habian", "habias", "habida",
    "habidas", "habido", "habidos", "habiendo", "habra", "habran", "habras", "habre",
    "habreis", "habremos", "habria", "habriais", "habriamos", "habrian", "habrias", "had",
    "han", "has", "hasta", "have", "having", "hay", "haya", "hayais", "hayamos", "hayan",
    "hayas", "he", "hemos", "her", "here", "hers", "herself", "him", "himself", "his",
    "how", "hube", "hubiera", "hubierais", "hubieramos", "hubieran", "hubieras",
    "hubieron", "hubiese", "hubieseis", "hubiesemos", "hubiesen", "hubieses", "hubimos",
    "hubiste", "hubisteis", "i", "if", "in", "into", "is", "it", "its", "itself", "just",
    "la", "las", "le", "les", "lo", "los", "mas", "me", "mi", "mis", "more", "most",
    "mucho", "muchos", "muy", "my", "myself", "ni", "no", "nor", "nos", "nosotras",
    "nosotros", "not", "now", "nuestra", "nuestras", "nuestro", "nuestros", "o", "of",
    "on", "once", "only", "or", "os", "other", "otra", "otras", "otro", "otros", "our",
    "ours", "ourselves", "out", "over", "own", "para", "per", "pero", "por", "porque",
    "que", "quien", "quienes", "same", "se", "sea", "seais", "seamos", "sean", "seas",
    "ser", "sera", "seran", "seras", "sere", "sereis", "seremos", "seria", "seriais",
    "seriamos", "serian", "serias", "she", "should", "si", "sido", "siendo", "sin", "so",
    "sobre", "sois", "some", "somos", "son", "soy", "su", "such", "sus", "suya", "suyas",
    "suyo", "suyos", "tal", "tambien", "tan", "tanto", "te", "teneis", "tenemos", "tenga",
    "tengais", "tengamos", "tengan", "tengas", "tengo", "tenia", "teniais", "teniamos",
    "tenian", "tenias", "tenida", "tenidas", "tenido", "tenidos", "teniendo", "than",
    "that", "the", "their", "theirs", "them", "themselves", "then", "there", "these",
    "they", "this", "those", "through", "ti", "tiene", "tienen", "tienes", "to", "todo",
    "todos", "too", "tu", "tus", "tuve", "tuviera", "tuvierais", "tuvieramos", "tuvieran",
    "tuvieras", "tuvieron", "tuviese", "tuvieseis", "tuviesemos", "tuviesen", "tuvieses",
    "tuvimos", "tuviste", "tuvisteis", "tuya", "tuyas", "tuyo", "tuyos", "un", "una",
    "unas", "under", "unos", "until", "up", "usted", "ustedes", "very", "vosotras",
    "vosotros", "vuestra", "vuestras", "vuestro", "vuestros", "was", "we", "were", "what",
    "when", "where", "which", "while", "who", "whom", "why", "will", "with", "would", "y",
    "ya", "yo", "you", "your", "yours", "yourself", "yourselves"
])


def strip_accents(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value)
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def normalize_token(token: str) -> str:
    token = _INVISIBLE_RE.sub("", token)
    if _LATIN_RE.search(token):
        # Solo se traducen homoglifos en palabras mixtas: un texto realmente en ruso o griego no se altera.
        token = token.translate(_HOMOGLYPHS)
    return strip_accents(unicodedata.normalize("NFKC", token).lower())


def count_evasion_marks(text: str) -> dict:
    """Cuenta caracteres invisibles y homoglifos incrustados en palabras latinas."""
    invisible = sum(text.count(ch) for ch in _INVISIBLE if ch != "­")
    homoglyph_words = 0
    for m in _TOKEN_RE.finditer(text or ""):
        word = m.group()
        if _LATIN_RE.search(word) and word != word.translate(_HOMOGLYPHS):
            homoglyph_words += 1
    return {"invisible_chars": invisible, "homoglyph_words": homoglyph_words}


def quoted_token_ranges(text: str, tokens: "Tokens") -> list[tuple[int, int]]:
    """Rangos de tokens [inicio, fin) que están entre comillas (citas textuales)."""
    ranges: list[tuple[int, int]] = []
    starts = [s for s, _ in tokens.spans]
    import bisect
    for m in _QUOTE_RE.finditer(text or ""):
        a = bisect.bisect_left(starts, m.start(1))
        b = bisect.bisect_left(starts, m.end(1))
        if b - a >= 6:
            ranges.append((a, b))
    return ranges


@dataclass(frozen=True)
class Tokens:
    """Tokens normalizados y sus posiciones (inicio, fin) en el texto original."""

    words: list[str]
    spans: list[tuple[int, int]]

    def __len__(self) -> int:
        return len(self.words)

    def excerpt(self, text: str, start: int, end: int, context: int = 0, max_chars: int = 320) -> str:
        """Texto original entre los tokens [start, end) con `context` tokens de margen."""
        if not self.words:
            return ""
        a = max(0, start - context)
        b = min(len(self.words), end + context) - 1
        if b < a:
            return ""
        snippet = re.sub(r"\s+", " ", text[self.spans[a][0]:self.spans[b][1]]).strip()
        if len(snippet) > max_chars:
            snippet = snippet[: max_chars - 1].rstrip() + "…"
        return snippet

    def excerpt_marked(self, text: str, start: int, end: int, context: int = 8,
                       max_chars: int = 360) -> tuple[str, int, int]:
        """Fragmento con los tokens [start, end) y `context` tokens de margen, más la posición
        (inicio, fin) del tramo coincidente dentro del fragmento, para resaltarlo."""
        n = len(self.words)
        if not n or end <= start:
            return "", 0, 0
        start = max(0, min(start, n - 1))
        end = max(start + 1, min(end, n))
        a = max(0, start - context)
        b = min(n, end + context)
        flat = lambda s: re.sub(r"\s+", " ", s)  # noqa: E731
        before = flat(text[self.spans[a][0]:self.spans[start][0]]).lstrip()
        match = flat(text[self.spans[start][0]:self.spans[end - 1][1]])
        after = flat(text[self.spans[end - 1][1]:self.spans[b - 1][1]]).rstrip()
        if len(match) >= max_chars:
            match = match[: max_chars - 1].rstrip() + "…"
            return match, 0, len(match)
        room = max_chars - len(match)
        keep_after = min(len(after), room // 2)
        keep_before = min(len(before), room - keep_after)
        keep_after = min(len(after), room - keep_before)
        if keep_before < len(before):
            cut = before[len(before) - keep_before + 1:]
            space = cut.find(" ")
            before = "…" + (cut[space + 1:] if 0 <= space < len(cut) - 1 else cut)
        if keep_after < len(after):
            cut = after[: max(0, keep_after - 1)]
            space = cut.rfind(" ")
            after = (cut[:space] if space > 0 else cut) + "…"
        return before + match + after, len(before), len(before) + len(match)


def tokenize(text: str) -> Tokens:
    words: list[str] = []
    spans: list[tuple[int, int]] = []
    for m in _TOKEN_RE.finditer(text or ""):
        words.append(normalize_token(m.group()))
        spans.append(m.span())
    return Tokens(words, spans)


def is_content_word(word: str) -> bool:
    return len(word) > 2 and word not in STOP_WORDS and not word.isdigit()


def content_stem(word: str) -> str:
    """Raíz aproximada (prefijo) para comparar formas flexionadas: 'educativos' ~ 'educativa'."""
    return word[:6]


@dataclass(frozen=True)
class Sentence:
    start_token: int
    end_token: int  # exclusivo


def _line_breaks(text: str) -> list[int]:
    """Saltos de línea simples que separan unidades distintas: títulos, elementos de lista y
    líneas que terminan en ":" o ";". En un PDF, los saltos dentro de un párrafo (líneas largas
    sin puntuación final) no cortan la oración.

    Devuelve la posición donde empieza la línea siguiente.
    """
    lines = text.split("\n")
    if len(lines) < 2:
        return []
    lengths = sorted(len(s) for s in (line.strip() for line in lines) if len(s) >= 20)
    typical = lengths[(len(lengths) * 3) // 4] if lengths else 80
    out: list[int] = []
    offset = 0
    for line, following in zip(lines, lines[1:]):
        offset += len(line) + 1
        cur, nxt = line.strip(), following.strip()
        if not cur or not nxt or cur[-1] in ".!?…":
            continue  # línea en blanco o puntuación final: ya los separa _SENTENCE_END_RE
        if cur[-1] in ":;" or _LIST_MARKER_RE.match(nxt):
            out.append(offset)
            continue
        if cur[-1] in "-,(":
            continue  # palabra partida o enumeración que sigue en la línea siguiente
        words = len(cur.split())
        letters = [c for c in cur if c.isalpha()]
        heading = words <= 12 and len(cur) <= 0.6 * typical and not nxt[0].islower()
        shouting = bool(letters) and words <= 20 and all(c.isupper() for c in letters)
        if heading or shouting:
            out.append(offset)
    return out


def split_sentences(text: str, tokens: Tokens) -> list[Sentence]:
    """Divide en oraciones usando la puntuación del texto original, en rangos de tokens.

    También separan: líneas en blanco, celdas de tabla y saltos de línea tras títulos,
    elementos de lista o líneas en mayúsculas (así un título no se une a la oración siguiente).
    """
    if not tokens.words:
        return []
    boundaries = sorted(set([m.end() for m in _SENTENCE_END_RE.finditer(text)] + _line_breaks(text)))
    sentences: list[Sentence] = []
    start = 0
    b_idx = 0
    for i, (tok_start, _) in enumerate(tokens.spans):
        while b_idx < len(boundaries) and boundaries[b_idx] <= tok_start:
            if i > start:
                sentences.append(Sentence(start, i))
                start = i
            b_idx += 1
    if start < len(tokens.words):
        sentences.append(Sentence(start, len(tokens.words)))

    # Oraciones demasiado largas (p. ej. texto sin puntuación) se parten en bloques de 40 palabras.
    result: list[Sentence] = []
    for s in sentences:
        length = s.end_token - s.start_token
        if length <= 60:
            result.append(s)
            continue
        for a in range(s.start_token, s.end_token, 40):
            result.append(Sentence(a, min(a + 40, s.end_token)))
    return result


def reference_score(line: str) -> int:
    """Cuánto se parece una línea a una entrada de una lista de referencias (3 o más: lo es)."""
    score = 0
    if _REF_APA_RE.search(line[:250]):
        score += 3
    if _REF_AUTHOR_RE.match(line) or _REF_IEEE_RE.match(line):
        score += 2
    return score + min(2, len(_REF_MARKER_RE.findall(line)))


def _looks_like_references(chunk: str) -> bool:
    lines = [line.strip() for line in chunk.split("\n") if line.strip()][:25]
    if not lines:
        return False
    hits = sum(1 for line in lines if reference_score(line) >= 3)
    return hits >= max(2, len(lines) * 0.3)


def bibliography_start(text: str) -> int | None:
    """Posición del título de la lista de referencias (Referencias, Bibliografía, Webgrafía...).

    Se acepta el último título de ese tipo si está en el último 45% del texto, o después del
    primer 30% cuando lo que le sigue tiene forma de referencias (así un índice al inicio, que
    también dice "Referencias", no recorta el documento).
    """
    if not text:
        return None
    for m in reversed(list(_BIBLIO_HEADING_RE.finditer(text))):
        if m.start() < len(text) * 0.3:
            break
        if m.start() >= len(text) * 0.55 or _looks_like_references(text[m.end():m.end() + 6000]):
            return m.start()
    return None


def strip_bibliography(text: str) -> tuple[str, bool]:
    """Quita la sección de referencias (y lo que le sigue) del final del documento.

    Las listas de referencias coinciden casi siempre con la web (son citas) y
    no constituyen plagio, así que inflaban el porcentaje.
    """
    start = bibliography_start(text or "")
    if start is None:
        return text, False
    return text[:start].rstrip(), True


def reference_spans(text: str) -> list[tuple[int, int]]:
    """Rangos de caracteres de las líneas que son entradas bibliográficas, estén donde estén
    (listas de referencias sin título reconocible, referencias al pie de una figura...).

    Una entrada partida en varias líneas (PDF) incluye hasta dos líneas siguientes mientras la
    anterior no termine en punto.
    """
    spans: list[tuple[int, int]] = []
    pos = 0
    continuation = 0
    open_entry = False
    for line in (text or "").split("\n"):
        start, end = pos, pos + len(line)
        pos = end + 1
        stripped = line.strip()
        if not stripped or len(stripped) > 1200:  # una entrada no pasa de ~80 palabras
            open_entry = False
            continue
        if reference_score(stripped) >= 3 and len(stripped.split()) <= 80:
            spans.append((start, end))
            open_entry, continuation = not stripped.endswith("."), 0
        elif (open_entry and continuation < 2 and len(stripped.split()) <= 40
              and not _REF_AUTHOR_RE.match(stripped)):
            spans.append((start, end))
            continuation += 1
            open_entry = not stripped.endswith(".")
        else:
            open_entry = False
    return spans


def tokens_in_spans(tokens: Tokens, spans: list[tuple[int, int]]) -> set[int]:
    """Índices de los tokens que empiezan dentro de alguno de los rangos de caracteres."""
    import bisect
    starts = [s for s, _ in tokens.spans]
    out: set[int] = set()
    for a, b in spans:
        out.update(range(bisect.bisect_left(starts, a), bisect.bisect_left(starts, b)))
    return out


def extract_cited_links(text: str, limit: int = 30) -> list[str]:
    """Enlaces y DOI que el documento cita (en el texto o en la lista de referencias), sin repetir."""
    found: list[str] = []
    seen: set[str] = set()

    def add(url: str) -> None:
        key = url.lower().rstrip("/")
        if key not in seen:
            seen.add(key)
            found.append(url)

    for m in _URL_RE.finditer(text or ""):
        url = m.group(0).rstrip(".,;:!?'\"”»")
        if url.count("(") < url.count(")"):
            url = url.rstrip(")")
        if len(url) > 12:
            add(url)
    for m in _DOI_RE.finditer(text or ""):
        doi = m.group(1).rstrip(".,;:)]}")
        if not any(doi.lower() in u.lower() for u in found):
            add(f"https://doi.org/{doi}")
    return found[:limit]


def text_fingerprint(text: str) -> str:
    """Hash estable del contenido: ignora mayúsculas, tildes, puntuación y espacios."""
    joined = " ".join(tokenize(text).words)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()
