"""Control de tráfico compartido por todos los análisis del servidor.

Con muchos usuarios a la vez, un análisis no puede decidir por su cuenta cuántas
peticiones hace ni a qué proveedor: N análisis simultáneos multiplicarían por N la
carga sobre cada buscador y la IP del servidor terminaría bloqueada.

- Limitador por proveedor: ritmo sostenido (token bucket) y peticiones simultáneas,
  compartidos por todo el proceso. Si no hay turno en PROVIDER_MAX_WAIT segundos, la
  consulta se omite (Busy) en vez de acumular una cola sin fin.
- Interruptor (circuit breaker): tras varios fallos seguidos, el proveedor se deja de
  usar para TODOS los análisis durante un tiempo que se duplica en cada recaída (hasta
  30 min). Después se prueba con una sola consulta y, si responde, vuelve a usarse.
  Antes, cada análisis descubría por su cuenta que un buscador estaba caído y perdía
  varias consultas (con sus tiempos de espera) en él.
- Deduplicación en vuelo: si dos análisis piden a la vez la misma consulta o la misma
  página, se hace una sola petición y ambos reciben el resultado.
- Cupo diario para APIs de pago, guardado en la base de datos.
- Ejecutores separados para red bloqueante, base de datos e indexación: una búsqueda
  lenta no puede dejar sin hilos a las consultas de la base de datos.
"""

import asyncio
import functools
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from config import ENGINE_MAX_CONSECUTIVE_FAILS, PROVIDER_DAILY_LIMITS, PROVIDER_LIMITS, PROVIDER_MAX_WAIT

logger = logging.getLogger(__name__)


class Unavailable(Exception):
    """El proveedor no se intenta: está en pausa por fallos o agotó su cupo diario."""


class Busy(Exception):
    """No hubo turno libre a tiempo: la consulta se omite por carga."""


@dataclass(frozen=True)
class Policy:
    rate: float              # peticiones por segundo sostenidas (0 = sin límite de ritmo)
    concurrency: int         # peticiones simultáneas
    burst: int = 2           # ráfaga permitida
    fail_threshold: int = 3  # fallos seguidos para pausar el proveedor
    cooldown: float = 60.0   # primera pausa (s); se duplica en cada recaída
    max_cooldown: float = 1800.0


_DEFAULT_POLICIES: dict[str, Policy] = {
    # Buscadores web sin clave (ddgs): poco volumen por motor para no ser bloqueados.
    "web": Policy(rate=0.5, concurrency=2, burst=2, fail_threshold=max(1, ENGINE_MAX_CONSECUTIVE_FAILS), cooldown=120.0),
    # APIs con clave: pensadas para volumen.
    "serper": Policy(rate=5.0, concurrency=4, burst=5),
    "brave_api": Policy(rate=1.0, concurrency=1, burst=1),
    "google_cse": Policy(rate=1.0, concurrency=2, burst=2),
    "searxng": Policy(rate=2.0, concurrency=3, burst=4),
    # APIs abiertas: se respetan sus normas de uso.
    "wikipedia": Policy(rate=5.0, concurrency=4, burst=10),
    "crossref": Policy(rate=3.0, concurrency=1, burst=3),
    "openalex": Policy(rate=5.0, concurrency=2, burst=5),
    "alicia": Policy(rate=2.0, concurrency=2, burst=2),
    "lareferencia": Policy(rate=2.0, concurrency=2, burst=2),
    # Descargas: total del servidor y por sitio web (nunca se pausa el total).
    "fetch": Policy(rate=10.0, concurrency=12, burst=20, fail_threshold=10**9),
    "host": Policy(rate=1.0, concurrency=2, burst=3, fail_threshold=4, cooldown=60.0, max_cooldown=600.0),
    # Lector con navegador (PAGE_READER_URL): cada página tarda varios segundos en renderizarse.
    # 0.3/s = 18 páginas por minuto; con una clave o una instancia propia se sube con PROVIDER_LIMITS.
    "reader": Policy(rate=0.3, concurrency=2, burst=2, fail_threshold=4, cooldown=120.0),
}


def _parse_limits(spec: str) -> dict[str, tuple[float, int]]:
    out: dict[str, tuple[float, int]] = {}
    for part in (spec or "").split(","):
        if not part.strip():
            continue
        name, _, value = part.partition("=")
        rate, _, conc = value.partition("/")
        try:
            out[name.strip()] = (float(rate), max(1, int(conc or 1)))
        except ValueError:
            logger.warning("PROVIDER_LIMITS: valor inválido %r", part)
    return out


def _parse_daily(spec: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for part in (spec or "").split(","):
        name, _, value = part.partition("=")
        if name.strip():
            try:
                out[name.strip()] = max(0, int(value))
            except ValueError:
                logger.warning("PROVIDER_DAILY_LIMITS: valor inválido %r", part)
    return out


_OVERRIDES = _parse_limits(PROVIDER_LIMITS)
_DAILY = _parse_daily(PROVIDER_DAILY_LIMITS)


def _family(name: str) -> str:
    return name.split(":", 1)[0]


def policy_for(name: str) -> Policy:
    family = _family(name)
    base = _DEFAULT_POLICIES.get(family, Policy(rate=2.0, concurrency=2))
    override = _OVERRIDES.get(name) or _OVERRIDES.get(family)
    if override:
        base = replace(base, rate=override[0], concurrency=override[1], burst=max(base.burst, override[1]))
    return base


class _Provider:
    def __init__(self, name: str, policy: Policy):
        self.name = name
        self.policy = policy
        self._sem = asyncio.Semaphore(policy.concurrency)
        self._lock = asyncio.Lock()
        self._tokens = float(policy.burst)
        self._stamp = time.monotonic()
        self.consecutive_fails = 0
        self.open_until = 0.0
        self.opens = 0
        self.probing = False
        self.ok = 0
        self.fail = 0
        self.busy = 0
        self.last_error = ""

    # ------------------------------------------------------------ interruptor
    def state(self) -> str:
        if self.consecutive_fails < self.policy.fail_threshold:
            return "closed"
        return "open" if time.monotonic() < self.open_until else "half_open"

    def try_enter(self) -> bool:
        """¿Se puede intentar ahora? En semiapertura solo pasa una consulta de prueba."""
        state = self.state()
        if state == "closed":
            return True
        if state == "half_open" and not self.probing:
            self.probing = True
            return True
        return False

    def record(self, ok: bool, error: str = "") -> None:
        now = time.monotonic()
        if ok:
            if self.consecutive_fails >= self.policy.fail_threshold:
                logger.info("%s vuelve a responder", self.name)
            self.ok += 1
            self.consecutive_fails = 0
            self.opens = 0
        else:
            self.fail += 1
            if error:
                self.last_error = error[:160]
            self.consecutive_fails += 1
            # Los fallos que llegan mientras ya está en pausa no alargan la pausa.
            if self.consecutive_fails >= self.policy.fail_threshold and now >= self.open_until:
                pause = min(self.policy.max_cooldown, self.policy.cooldown * (2 ** self.opens))
                self.opens += 1
                self.open_until = now + pause
                logger.warning("%s: %d fallos seguidos; se pausa %ds para todos los análisis",
                               self.name, self.consecutive_fails, pause)
        self.probing = False

    # ------------------------------------------------------------ turnos
    async def _take_token(self) -> None:
        if self.policy.rate <= 0:
            return
        while True:
            async with self._lock:
                now = time.monotonic()
                self._tokens = min(float(self.policy.burst), self._tokens + (now - self._stamp) * self.policy.rate)
                self._stamp = now
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return
                wait = (1.0 - self._tokens) / self.policy.rate
            await asyncio.sleep(wait)

    async def acquire(self) -> None:
        await self._sem.acquire()
        try:
            await self._take_token()
        except BaseException:
            self._sem.release()
            raise

    def release(self) -> None:
        self._sem.release()

    def snapshot(self) -> dict:
        return {
            "state": self.state(),
            "ok": self.ok,
            "fail": self.fail,
            "busy": self.busy,
            "paused_seconds": max(0, int(self.open_until - time.monotonic())) if self.state() == "open" else 0,
            "last_error": self.last_error,
        }


_PROVIDERS: dict[str, _Provider] = {}


def provider(name: str) -> _Provider:
    p = _PROVIDERS.get(name)
    if p is None:
        p = _PROVIDERS[name] = _Provider(name, policy_for(name))
    return p


def available(name: str) -> bool:
    """True si el proveedor no está en pausa (no reserva la consulta de prueba)."""
    p = _PROVIDERS.get(name)
    if p is None:
        return True
    state = p.state()
    return state == "closed" or (state == "half_open" and not p.probing)


def record(name: str, ok: bool, error: str = "") -> None:
    provider(name).record(ok, error)


async def call(name: str, factory, judge=None, max_wait: float | None = None):
    """Ejecuta `await factory()` con turno del proveedor e interruptor.

    judge(resultado) -> True (éxito), False (fallo) o None (neutro, no cuenta).
    Por defecto: None como resultado = fallo. Devuelve None si la petición lanzó una
    excepción. Lanza Unavailable si el proveedor está en pausa y Busy si no hubo turno.
    """
    p = provider(name)
    if not p.try_enter():
        raise Unavailable(name)
    is_probe = p.probing
    try:
        await asyncio.wait_for(p.acquire(), timeout=PROVIDER_MAX_WAIT if max_wait is None else max_wait)
    except asyncio.TimeoutError:
        p.busy += 1
        if is_probe:
            p.probing = False
        raise Busy(name) from None
    if not is_probe and p.state() != "closed":
        # Mientras esperaba turno, otras consultas comprobaron que el proveedor está caído.
        p.release()
        raise Unavailable(name)

    verdict: bool | None = None
    error = ""
    try:
        result = await factory()
        verdict = judge(result) if judge else result is not None
        return result
    except (Unavailable, Busy):
        raise
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        verdict = False
        error = f"{type(exc).__name__}: {exc}"
        logger.info("%s falló: %s", name, error[:200])
        return None
    finally:
        p.release()
        if verdict is not None:
            p.record(verdict, error)
        elif is_probe:
            p.probing = False  # la prueba terminó sin veredicto (cancelada o neutra): se libera


# --------------------------------------------------------------------------- en vuelo

_INFLIGHT: dict[str, asyncio.Task] = {}


async def single_flight(key: str, factory):
    """Si ya hay una petición idéntica en curso, espera su resultado en vez de repetirla.

    La petición corre en su propia tarea: si quien la inició se cancela (por su tiempo
    máximo), sigue disponible para los demás y su resultado igual se guarda en caché.
    """
    task = _INFLIGHT.get(key)
    if task is None:
        task = asyncio.ensure_future(factory())
        _INFLIGHT[key] = task

        def _done(t: asyncio.Task, key: str = key) -> None:
            if _INFLIGHT.get(key) is t:
                _INFLIGHT.pop(key, None)
            if not t.cancelled():
                t.exception()  # evita el aviso "exception was never retrieved"

        task.add_done_callback(_done)
    return await asyncio.shield(task)


# --------------------------------------------------------------------------- hilos

_EXECUTOR_SIZES = {"net": 12, "db": 4, "index": 1}
_EXECUTORS: dict[str, ThreadPoolExecutor] = {}
_executor_lock = threading.Lock()


def _executor(kind: str) -> ThreadPoolExecutor:
    with _executor_lock:
        ex = _EXECUTORS.get(kind)
        if ex is None:
            ex = _EXECUTORS[kind] = ThreadPoolExecutor(max_workers=_EXECUTOR_SIZES[kind], thread_name_prefix=kind)
        return ex


async def run_in(kind: str, fn, *args, **kwargs):
    """Ejecuta una función bloqueante en el grupo de hilos indicado: net, db o index."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_executor(kind), functools.partial(fn, *args, **kwargs))


_background_lock = threading.Lock()
_background_pending = 0
BACKGROUND_LIMIT = 300


def background(fn, *args) -> bool:
    """Encola trabajo de fondo (indexación) en un hilo dedicado, sin esperar el resultado.

    Si hay demasiado trabajo pendiente se descarta: se rehará la próxima vez.
    """
    global _background_pending
    with _background_lock:
        if _background_pending >= BACKGROUND_LIMIT:
            return False
        _background_pending += 1

    def _run():
        global _background_pending
        try:
            fn(*args)
        except Exception:
            logger.exception("tarea de fondo falló")
        finally:
            with _background_lock:
                _background_pending -= 1

    _executor("index").submit(_run)
    return True


def background_pending() -> int:
    return _background_pending


# --------------------------------------------------------------------------- cupo diario

_EXHAUSTED: dict[str, str] = {}  # proveedor -> día (UTC) en que agotó su cupo


def daily_limit(name: str) -> int:
    return _DAILY.get(name, 0)


def _today() -> str:
    return datetime.utcnow().strftime("%Y-%m-%d")


def quota_exhausted(name: str) -> bool:
    """True si el proveedor ya agotó hoy su cupo diario (sin consultar la base de datos)."""
    return _EXHAUSTED.get(name) == _today()


def _take_quota_sync(name: str, limit: int) -> bool:
    from sqlalchemy import update
    from sqlalchemy.exc import IntegrityError

    from models.database import ProviderUsage, SessionLocal

    day = _today()
    for _ in range(2):
        with SessionLocal() as db:
            res = db.execute(
                update(ProviderUsage)
                .where(ProviderUsage.provider == name, ProviderUsage.day == day, ProviderUsage.count < limit)
                .values(count=ProviderUsage.count + 1)
            )
            if res.rowcount:
                db.commit()
                return True
            if db.get(ProviderUsage, (name, day)) is not None:
                return False  # cupo del día agotado
            db.add(ProviderUsage(provider=name, day=day, count=1))
            try:
                db.commit()
                return True
            except IntegrityError:
                db.rollback()  # otra petición creó la fila del día: se reintenta con UPDATE
    return False


async def take_quota(name: str) -> bool:
    """Descuenta una consulta del cupo diario. Sin límite configurado, siempre True."""
    limit = daily_limit(name)
    if limit <= 0:
        return True
    if quota_exhausted(name):
        return False
    try:
        ok = await run_in("db", _take_quota_sync, name, limit)
    except Exception as exc:
        logger.warning("no se pudo leer el cupo de %s: %s", name, exc)
        return True  # si la base de datos falla, no se bloquea la búsqueda
    if not ok:
        if _EXHAUSTED.get(name) != _today():
            logger.warning("%s agotó su cupo diario (%d consultas)", name, limit)
        _EXHAUSTED[name] = _today()
    return ok


def usage_today() -> dict[str, int]:
    from models.database import ProviderUsage, SessionLocal

    with SessionLocal() as db:
        return {row.provider: row.count for row in db.query(ProviderUsage).filter(ProviderUsage.day == _today())}


def purge_usage(days: int = 60) -> int:
    from models.database import ProviderUsage, SessionLocal

    cutoff = (datetime.utcnow() - timedelta(days=days)).strftime("%Y-%m-%d")
    with SessionLocal() as db:
        n = db.query(ProviderUsage).filter(ProviderUsage.day < cutoff).delete(synchronize_session=False)
        db.commit()
        return n


# --------------------------------------------------------------------------- estado

def health() -> dict:
    providers = {n: p.snapshot() for n, p in sorted(_PROVIDERS.items()) if not n.startswith("host:")}
    hosts_paused = sorted(n[5:] for n, p in _PROVIDERS.items() if n.startswith("host:") and p.state() == "open")
    return {
        "providers": providers,
        "hosts_paused": hosts_paused[:50],
        "in_flight": len(_INFLIGHT),
        "background_pending": _background_pending,
        "daily_limits": dict(_DAILY),
        "quota_exhausted": sorted(n for n in _DAILY if quota_exhausted(n)),
    }


def reset() -> None:
    """Solo para pruebas: olvida el estado de los proveedores."""
    _PROVIDERS.clear()
    _INFLIGHT.clear()
    _EXHAUSTED.clear()
