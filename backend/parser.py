import io
import re
from pathlib import Path

SUPPORTED_EXTENSIONS = {
    ".txt": "text/plain",
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".doc": "application/msword",
    ".odt": "application/vnd.oasis.opendocument.text",
}

MAX_FILE_SIZE = 50 * 1024 * 1024


def extract_text_from_bytes(content: bytes, filename: str) -> str:
    ext = Path(filename).suffix.lower()

    if ext == ".txt":
        return content.decode("utf-8", errors="replace")

    if ext == ".pdf":
        return _extract_pdf(content)

    if ext in (".docx", ".doc"):
        return _extract_docx(content)

    if ext == ".odt":
        return _extract_odt(content)

    raise ValueError(f"Formato no soportado: {ext}")


def extract_text_from_file(filepath: str) -> str:
    with open(filepath, "rb") as f:
        content = f.read()
    return extract_text_from_bytes(content, filepath)


def _extract_pdf(content: bytes) -> str:
    import pdfplumber

    text_parts = []
    with pdfplumber.open(io.BytesIO(content)) as pdf:
        for page in pdf.pages:
            page_text = page.extract_text()
            if page_text:
                text_parts.append(page_text)
    return "\n\n".join(text_parts)


def _table_rows(table) -> list[str]:
    """Filas de una tabla como "celda | celda". Una celda combinada aparece repetida en cada
    columna que abarca: se escribe una sola vez (si no, su texto parecería repetido)."""
    rows: list[str] = []
    for row in table.rows:
        cells: list[str] = []
        for cell in row.cells:
            text = " ".join(cell.text.split())
            if text and (not cells or cells[-1] != text):
                cells.append(text)
        if cells:
            rows.append(" | ".join(cells))
    return rows


def _extract_docx(content: bytes) -> str:
    """Párrafos y tablas en el orden del documento, separados por una línea en blanco.

    Antes las tablas iban todas al final y los párrafos se separaban con un solo salto de
    línea: los títulos se unían a la oración siguiente y el texto de las tablas quedaba lejos
    de su contexto.
    """
    from docx import Document
    from docx.oxml.ns import qn
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    doc = Document(io.BytesIO(content))
    parts: list[str] = []
    for child in doc.element.body.iterchildren():
        if child.tag == qn("w:p"):
            text = Paragraph(child, doc).text.strip()
            if text:
                parts.append(text)
        elif child.tag == qn("w:tbl"):
            parts.extend(_table_rows(Table(child, doc)))
        elif child.tag == qn("w:sdt"):
            # Controles de contenido (portadas, cuadros): sus párrafos van dentro.
            for p in child.iter(qn("w:p")):
                text = Paragraph(p, doc).text.strip()
                if text:
                    parts.append(text)
    return "\n\n".join(parts)


def _extract_odt(content: bytes) -> str:
    import zipfile
    import xml.etree.ElementTree as ET

    with zipfile.ZipFile(io.BytesIO(content)) as z:
        if "content.xml" not in z.namelist():
            raise ValueError("ODT inválido: no se encontró content.xml")

        xml_content = z.read("content.xml")
        root = ET.fromstring(xml_content)

        ns = {
            "text": "urn:oasis:names:tc:opendocument:xmlns:text:1.0",
            "office": "urn:oasis:names:tc:opendocument:xmlns:office:1.0",
        }

        # Títulos (text:h) y párrafos (text:p) en el orden del documento.
        blocks = {"{urn:oasis:names:tc:opendocument:xmlns:text:1.0}p",
                  "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}h"}
        text_parts = []
        for el in root.iter():
            if el.tag in blocks:
                text = "".join(el.itertext()).strip()
                if text:
                    text_parts.append(text)

        return "\n\n".join(text_parts)


def get_word_count(text: str) -> int:
    return len(text.split())


def truncate_text(text: str, max_words: int = 100000) -> str:
    words = text.split()
    if len(words) <= max_words:
        return text
    return " ".join(words[:max_words])
