"""Sitios no académicos: tiendas en línea, sitios de tareas y documentos compartidos, foros y blogs.

Para una oración de un trabajo, los buscadores devuelven sobre todo artículos y páginas
informativas. Una ficha de Mercado Libre, un trabajo subido a Studocu o una respuesta de
Brainly casi nunca quedan entre los primeros resultados aunque contengan el mismo texto. Por
eso el análisis también busca de forma dirigida en estos sitios (operador site:) y el informe
los muestra como un tipo de fuente aparte.

- SITE_CATEGORIES clasifica una URL por su dominio (incluye subdominios:
  articulo.mercadolibre.com.pe es "mercadolibre.com.pe").
- La lista de sitios donde se busca de forma dirigida está en config.SITE_SEARCH_DOMAINS y se
  puede cambiar sin tocar el código.
"""

from urllib.parse import urlsplit

SITE_TYPE_LABELS = {
    "tienda": "Tiendas en línea",
    "tareas": "Sitios de tareas y documentos",
    "foro": "Foros, blogs y redes sociales",
}

_MERCADOLIBRE = tuple(
    f"mercadolibre.{tld}" for tld in (
        "com", "com.pe", "com.mx", "com.ar", "com.co", "cl", "com.ec", "com.uy", "com.ve", "com.bo",
        "com.py", "co.cr", "com.do", "com.gt", "com.hn", "com.ni", "com.pa", "com.sv",
    )
) + ("mercadolivre.com.br",)

# Amazon se limita a "www.": aws.amazon.com o developer.amazon.com no son la tienda.
_AMAZON = tuple(f"www.amazon.{tld}" for tld in ("com", "es", "com.mx", "com.br", "ca", "co.uk", "de", "fr", "it"))

SITE_CATEGORIES: dict[str, tuple[str, ...]] = {
    "tienda": _MERCADOLIBRE + _AMAZON + (
        "aliexpress.com", "aliexpress.us", "aliexpress.ru", "alibaba.com", "temu.com", "shein.com", "ebay.com",
        "ebay.es", "walmart.com", "walmart.com.mx", "bestbuy.com", "etsy.com", "wish.com", "shopee.com.br",
        "linio.com.pe", "linio.com.mx", "linio.com.co",
        # Perú
        "falabella.com.pe", "falabella.com", "ripley.com.pe", "oechsle.pe", "plazavea.com.pe", "promart.pe",
        "sodimac.com.pe", "tottus.com.pe", "wong.pe", "metro.pe", "hiraoka.com.pe", "coolbox.pe", "efe.com.pe",
        "lacuracao.pe", "juntoz.com", "inkafarma.pe", "mifarma.com.pe", "real-plaza.com",
        # Latinoamérica
        "falabella.com.co", "falabella.cl", "paris.cl", "ripley.cl", "liverpool.com.mx", "coppel.com",
        "elektra.com.mx", "exito.com", "alkosto.com", "olx.com.pe", "olx.com.ar", "olx.com.br",
    ),
    "tareas": (
        "studocu.com", "scribd.com", "slideshare.net", "monografias.com", "buenastareas.com", "clubensayos.com",
        "rincondelvago.com", "docsity.com", "coursehero.com", "issuu.com", "calameo.com", "prezi.com",
        "brainly.lat", "brainly.com", "brainly.com.br", "pdfcoffee.com", "studylib.es", "studylib.net",
        "dokumen.pub", "dokumen.tips", "idoc.pub", "doku.pub", "fdocuments.es", "vdocuments.mx", "vdocuments.es",
        "documents.pub", "edoc.pub", "kupdf.net", "pdfslide.net", "pdfslide.tips",
        "trabajosfinales.com", "ensayostube.com", "cosasdeeducacion.es", "unprofesor.com",
    ),
    "foro": (
        "reddit.com", "quora.com", "taringa.net", "medium.com", "blogspot.com", "wordpress.com", "wixsite.com",
        "weebly.com", "webnode.es", "webnode.page", "tumblr.com", "substack.com", "linkedin.com", "facebook.com",
        "instagram.com", "x.com", "twitter.com", "tiktok.com", "youtube.com", "wattpad.com", "forosperu.net",
        "forocoches.com", "stackexchange.com", "stackoverflow.com", "answers.microsoft.com",
    ),
}

_BY_DOMAIN: dict[str, str] = {d: cat for cat, domains in SITE_CATEGORIES.items() for d in domains}


def host_category(host: str) -> str | None:
    """Categoría del sitio (tienda, tareas, foro) o None. Revisa el dominio y sus dominios superiores."""
    host = (host or "").lower().split(":", 1)[0].rstrip(".")
    if not host:
        return None
    if host in _BY_DOMAIN:
        return _BY_DOMAIN[host]
    labels = host.split(".")
    for i in range(1, len(labels) - 1):
        cat = _BY_DOMAIN.get(".".join(labels[i:]))
        if cat:
            return cat
    return None


def url_category(url: str) -> str | None:
    try:
        return host_category(urlsplit(url).netloc)
    except ValueError:
        return None


def chunk_groups(domains: list[str], size: int) -> list[tuple[str, ...]]:
    """Reparte la lista de sitios en grupos de `size` (una consulta dirigida por grupo)."""
    size = max(1, size)
    return [tuple(domains[i:i + size]) for i in range(0, len(domains), size)]
