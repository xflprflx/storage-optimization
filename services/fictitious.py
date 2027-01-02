"""Filial fictícia: o plano de uma otimização aplicado numa cópia da filial que só existe na memória do servidor.

A cópia é um banco SQLite em memória com os dados da filial (e os cadastros da empresa que ela usa). O próprio Aplicar
(optimization_service.apply / pool_service.apply_pool) grava nela, então o que se vê é o que o Aplicar de verdade faria;
o banco do app não é tocado. As telas (mapa, 3D, saldos…) leem a cópia por database.use_engine.

Cada cópia tem um token, vale só para o usuário e a empresa que a criaram e some quando a tela é fechada; se o aviso de
fechamento não chegar, some depois de TTL segundos sem uso. O servidor guarda no máximo MAX (sai a parada há mais tempo).
"""
from __future__ import annotations

import asyncio
import copy
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from sqlalchemy import create_engine, event, insert, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import QueuePool

from database import Base, SessionLocal, _sqlite_pragmas, use_engine

TTL = 1800
MAX = 6
CHUNK = 2000
# não fazem parte da filial: usuários, históricos de rodadas, aplicações e execuções, projetos de filial nova
SKIP = {"users", "user_sessions", "user_companies", "optimization_runs", "optimization_applies", "recomposition_logs",
        "plan_executions", "plan_steps", "site_projects"}


@dataclass
class Fictitious:
    token: str
    engine: Any
    anchor: Any  # conexão aberta: sem nenhuma, o SQLite descarta o banco em memória
    company_id: Optional[int]
    user_id: Optional[int]
    branch_id: int
    info: dict = field(default_factory=dict)
    heat: dict = field(default_factory=dict)  # onde cada SKU estava antes do plano (heat_map.places): a escala do mapa de calor
    used: float = 0.0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)  # uma requisição de cada vez na cópia

    def dispose(self) -> None:
        self.anchor.close()
        self.engine.dispose()


_STORE: dict[str, Fictitious] = {}
_LOCK = threading.Lock()
_timer: Optional[threading.Timer] = None  # a próxima limpeza (uma só)


def _memory_engine(token: str):
    eng = create_engine(f"sqlite:///file:slotta-{token}?mode=memory&cache=shared&uri=true", poolclass=QueuePool,
                        connect_args={"check_same_thread": False})

    @event.listens_for(eng, "connect")
    def _setup(conn, record) -> None:
        _sqlite_pragmas(conn, record)
        conn.execute("PRAGMA read_uncommitted=ON")  # cache compartilhado: ler não espera quem está gravando

    return eng


def _rows_of(table, company_id: int, branch_id: int):
    """SELECT das linhas da tabela que vão para a cópia."""
    t = Base.metadata.tables
    locs = select(t["storage_locations"].c.id).where(t["storage_locations"].c.branch_id == branch_id)
    levels = select(t["shelf_levels"].c.id).where(t["shelf_levels"].c.branch_id == branch_id)
    products = select(t["products"].c.id).where(t["products"].c.company_id == company_id)
    q = select(table)
    if table.name == "companies":
        return q.where(table.c.id == company_id)
    if table.name == "branches":
        return q.where(table.c.id == branch_id)
    if table.name == "level_capacities":
        return q.where(table.c.shelf_level_id.in_(levels))
    if "branch_id" in table.c:
        return q.where(table.c.branch_id == branch_id)
    if "location_id" in table.c:
        return q.where(table.c.location_id.in_(locs))
    if "company_id" in table.c:
        return q.where(table.c.company_id == company_id)
    if table.name == "product_packaging_skips":
        return q.where(table.c.product_id.in_(products))
    raise RuntimeError(f"Tabela sem regra de cópia na filial fictícia: {table.name}")


def _copy(db: Session, conn, company_id: int, branch_id: int, run_id: Optional[int]) -> None:
    """Copia a filial de `db` para `conn`. Usa o Core (sem os filtros do ORM): a empresa e a filial estão em _rows_of."""
    src = db.connection()
    conn.exec_driver_sql("PRAGMA foreign_keys=OFF")  # referências a outras filiais ficam sem par
    Base.metadata.create_all(conn)
    for table in Base.metadata.sorted_tables:
        if table.name == "optimization_runs" and run_id:  # os indicadores previstos, para o antes e depois
            q = select(table).where(table.c.id == run_id, table.c.company_id == company_id)
        elif table.name in SKIP:
            continue
        else:
            q = _rows_of(table, company_id, branch_id)
        for part in src.execute(q).mappings().partitions(CHUNK):
            conn.execute(insert(table), [dict(r) for r in part])
    conn.commit()
    conn.exec_driver_sql("PRAGMA foreign_keys=ON")
    conn.commit()


def create(db: Session, branch_id: int, apply: Callable[[Session, Any], dict], results, run_id: Optional[int] = None) -> Fictitious:
    """Copia a filial, aplica o plano na cópia com `apply(sessão da cópia, resultados)` e guarda. O que `apply` devolve
    fica em `info`. Os resultados são copiados: o Aplicar mexe neles, e a rodada da tela continua valendo."""
    from models import Branch
    from services import tenancy
    from services.auth import current_user
    from services.heat_map import places
    from services.i18n import _

    if db.get(Branch, branch_id) is None:  # passa pelo filtro de empresa e de filiais permitidas
        raise ValueError(_("Filial não encontrada."))
    token = secrets.token_hex(16)
    eng = _memory_engine(token)
    fic = Fictitious(token=token, engine=eng, anchor=eng.connect(), company_id=tenancy.current(),
                     user_id=(current_user() or {}).get("id"), branch_id=branch_id)
    try:
        _copy(db, fic.anchor, fic.company_id, branch_id, run_id)
        with use_engine(eng), SessionLocal() as mem:
            br = mem.get(Branch, branch_id)
            br.name = _("{name} (fictícia)", name=br.name)
            mem.commit()
            fic.heat = places(mem, branch_id)
            fic.info = apply(mem, copy.deepcopy(results))
    except BaseException:
        fic.dispose()
        raise
    with _LOCK:
        gone = _expired()
        while len(_STORE) >= MAX:
            gone.append(_STORE.pop(min(_STORE, key=lambda k: _STORE[k].used)))
        fic.used = time.monotonic()
        _STORE[token] = fic
    for f in gone:
        f.dispose()
    _schedule()
    return fic


def _expired() -> list[Fictitious]:
    now = time.monotonic()
    return [_STORE.pop(k) for k in [k for k, v in _STORE.items() if now - v.used > TTL]]


def purge() -> None:
    """Descarta as paradas há mais de TTL e, se sobrar alguma, agenda a próxima limpeza."""
    global _timer
    with _LOCK:
        gone, left, _timer = _expired(), bool(_STORE), None
    for f in gone:
        f.dispose()
    if left:
        _schedule()


def _schedule() -> None:
    global _timer
    with _LOCK:
        if _timer is not None:
            return
        _timer = threading.Timer(TTL + 1, purge)
        _timer.daemon = True
        _timer.start()


def get(token: str) -> Optional[Fictitious]:
    """A filial fictícia do token, se existe e é deste usuário nesta empresa (renova o prazo)."""
    from services import tenancy
    from services.auth import current_user

    with _LOCK:
        f = _STORE.get(token or "")
        if f is None or time.monotonic() - f.used > TTL:
            return None
        if f.company_id != tenancy.current() or f.user_id != (current_user() or {}).get("id"):
            return None
        f.used = time.monotonic()
        return f


def close(token: str) -> None:
    if get(token) is None:
        return
    with _LOCK:
        f = _STORE.pop(token, None)
    if f is not None:
        f.dispose()
