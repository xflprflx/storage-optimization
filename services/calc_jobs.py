"""Cálculos do motor exato em segundo plano (Por endereço e Pool): o usuário pode sair da tela, fechar o navegador e abrir
em outro aparelho com o mesmo login. Um cálculo por vez para cada usuário em cada empresa.

`start` roda `compute(db)` numa thread com sessão própria e o controle do motor (services/solve_control). O resultado
fica na memória do servidor: reiniciá-lo perde o cálculo."""
from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import threading
import time
import uuid
from typing import Callable, Optional

from services.i18n import _
from services.solve_control import Cancelled, Control, use

TTL = 24 * 3600  # um resultado pronto espera até um dia para ser aberto
MAX_DONE = 12  # resultados guardados no servidor (todos os usuários)
INLINE_WAIT = 1.5  # segundos que a tela espera antes de mostrar o andamento (cálculo rápido abre direto o resultado)
_JOBS: dict[str, "Job"] = {}
_LOCK = threading.Lock()


class Job:
    def __init__(self, owner: tuple, key: str, url: str, title: str):
        self.token, self.owner, self.key, self.url, self.title = uuid.uuid4().hex, owner, key, url, title
        self.control = Control()
        self.t0, self.t1 = time.time(), None
        self.value, self.error = None, ""
        self.cancelled = self.seen = False
        self.over = threading.Event()

    @property
    def running(self) -> bool:
        return not self.over.is_set()

    @property
    def ready(self) -> bool:
        return not self.running and not self.cancelled

    @property
    def elapsed(self) -> float:
        return (self.t1 or time.time()) - self.t0


def owner() -> tuple:
    """Dono do cálculo: o usuário na empresa da sessão."""
    from services import tenancy
    from services.auth import current_user

    return tenancy.current(), (current_user() or {}).get("id")


def key_of(kind: str, params: list[tuple]) -> str:
    """O pedido da tela, sem o que só muda a exibição."""
    from services.run_history import IGNORED_PARAMS

    keep = sorted((k, v) for k, v in params if k not in IGNORED_PARAMS)
    return hashlib.sha256(json.dumps([kind, keep]).encode()).hexdigest()


def _clean() -> None:
    now = time.time()
    done = sorted((j for j in _JOBS.values() if not j.running), key=lambda j: j.t1 or 0)
    for i, j in enumerate(done):
        if now - (j.t1 or now) > TTL or i < len(done) - MAX_DONE:
            _JOBS.pop(j.token, None)


def start(key: str, url: str, title: str, compute: Callable) -> tuple[Job, bool]:
    """(cálculo, é o pedido?): o novo; o mesmo pedido que já está rodando; ou (outro em andamento, False)."""
    me = owner()
    with _LOCK:
        busy = running_of(me)
        if busy is not None:
            return busy, busy.key == key and not busy.control.cancel
        _clean()
        for t in [t for t, j in _JOBS.items() if j.owner == me and (j.seen or j.cancelled or j.key == key)]:
            _JOBS.pop(t, None)
        job = Job(me, key, url, title)
        _JOBS[job.token] = job

    def work() -> None:
        from database import SessionLocal

        try:
            with use(job.control), SessionLocal() as db:
                job.value = compute(db)
                db.commit()
            job.cancelled = job.control.cancel
        except Cancelled:
            job.cancelled = True
        except ValueError as exc:
            job.error = str(exc)
        except Exception as exc:  # noqa: BLE001  (o erro volta para a tela)
            logging.getLogger("slotta").exception("cálculo em segundo plano")
            job.error = _("Não foi possível concluir o cálculo: {exc}", exc=exc)
        finally:
            if job.cancelled:
                job.value = None
            job.t1 = time.time()
            job.over.set()

    threading.Thread(target=contextvars.copy_context().run, args=(work,), daemon=True).start()
    return job, True


def running_of(me: tuple) -> Optional[Job]:
    return next((j for j in _JOBS.values() if j.owner == me and j.running), None)


def get(token: Optional[str]) -> Optional[Job]:
    """O cálculo do token, só para o dono."""
    j = _JOBS.get(token or "")
    return j if j is not None and j.owner == owner() else None


def badge() -> Optional[dict]:
    """O indicador do topo: o cálculo em andamento ou o resultado que o usuário ainda não abriu."""
    from database import _ENGINE

    if _ENGINE.get() is not None:  # telas da filial fictícia
        return None
    me = owner()
    job = running_of(me) or next((j for j in sorted(_JOBS.values(), key=lambda j: -(j.t1 or 0))
                                  if j.owner == me and j.ready and not j.seen), None)
    if job is None:
        return None
    return {"token": job.token, "running": job.running, "title": job.title, "error": bool(job.error)}
