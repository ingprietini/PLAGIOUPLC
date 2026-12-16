"""Protección de las descargas: el servidor solo pide direcciones públicas de internet.

Los enlaces citados en un documento y los sitios que el usuario pide escanear son direcciones
que llegan desde afuera. Sin este control, alguien podría hacer que el servidor pida
direcciones internas: localhost, la red privada del proveedor de hosting o el servicio de
metadatos de la nube (169.254.169.254). El cliente de descargas revisa cada petición, también
las redirecciones, con guard_request.
"""

import asyncio
import ipaddress
import socket
import time

import httpx

_BLOCKED_SUFFIXES = (".local", ".localhost", ".internal", ".lan", ".home", ".corp", ".intranet", ".private")
_ALLOWED_PORTS = (None, 80, 443)
_CACHE: dict[str, tuple[bool, float]] = {}
_TTL = 3600.0
_MAX_CACHE = 5000


class BlockedAddress(httpx.RequestError):
    """La dirección no es pública: no se descarga."""


def _ip_is_public(value: str) -> bool:
    try:
        ip = ipaddress.ip_address(value.split("%", 1)[0])
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global


def _literal_verdict(host: str) -> bool | None:
    """Veredicto sin consultar el DNS (None: hay que resolver el nombre)."""
    host = (host or "").strip().strip("[]").rstrip(".").lower()
    if not host or host == "localhost" or host.endswith(_BLOCKED_SUFFIXES):
        return False
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
        return _ip_is_public(host)
    except ValueError:
        pass
    if "." not in host:
        return False  # nombres sin dominio: servicios de la red privada
    hit = _CACHE.get(host)
    if hit and time.monotonic() - hit[1] < _TTL:
        return hit[0]
    return None


def host_is_public(host: str) -> bool:
    """¿El nombre resuelve solo a direcciones públicas? (bloqueante: resuelve el DNS)."""
    verdict = _literal_verdict(host)
    if verdict is not None:
        return verdict
    key = host.strip().rstrip(".").lower()
    try:
        infos = socket.getaddrinfo(key, None, proto=socket.IPPROTO_TCP)
    except OSError:
        return True  # no resuelve: la descarga fallará sola; no se guarda en caché
    public = bool(infos) and all(_ip_is_public(info[4][0]) for info in infos)
    if len(_CACHE) >= _MAX_CACHE:
        _CACHE.clear()
    _CACHE[key] = (public, time.monotonic())
    return public


async def is_public_host(host: str) -> bool:
    verdict = _literal_verdict(host)
    if verdict is not None:
        return verdict
    return await asyncio.to_thread(host_is_public, host)


async def is_public_url(url: str) -> bool:
    """URL http(s) a un sitio público, en el puerto estándar."""
    try:
        parts = httpx.URL(url)
    except Exception:
        return False
    if parts.scheme not in ("http", "https") or parts.port not in _ALLOWED_PORTS:
        return False
    return await is_public_host(parts.host)


async def guard_request(request: httpx.Request) -> None:
    """Gancho del cliente de descargas: rechaza toda petición (o redirección) a una dirección
    que no es pública."""
    if not await is_public_host(request.url.host):
        raise BlockedAddress(f"dirección no pública: {request.url.host}", request=request)
