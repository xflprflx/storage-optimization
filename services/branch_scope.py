"""Permissão por filial: o usuário com filiais definidas (UserCompany.branch_ids) só vê e grava dados delas.

Funciona como o filtro por empresa (services/tenancy): as filiais permitidas ficam num ContextVar (definido pelo
AuthMiddleware) e toda consulta ORM ganha a restrição, sem cada tela precisar lembrar:

- `branches`: só as permitidas;
- tabelas com `branch_id` (endereços, níveis, estruturas, políticas de estoque, rodadas...): só as dessas filiais;
- tabelas com `location_id` (saldos, bins, conteúdo das bins): só as de endereços dessas filiais;
- `warehouses`: só os ligados a uma filial permitida.

O cadastro de produtos e o que é da empresa (tipos de bin, modelos de embalagem...) continua visível. Coleções
muitos-para-muitos carregadas sem as filiais ocultas não as apagam ao salvar: o SQLAlchemy só mexe no que carregou.
Gravar (inserir ou alterar) algo de uma filial não permitida é recusado (BranchDenied). Sem filiais definidas
(None) = todas, como antes; administradores da empresa veem sempre todas.
"""
from __future__ import annotations

from contextvars import ContextVar
from typing import Optional

_ALLOWED: ContextVar[Optional[frozenset]] = ContextVar("nk_branches", default=None)


class BranchDenied(PermissionError):
    """Gravação em filial que o usuário não acessa."""


def allowed() -> Optional[frozenset]:
    """Filiais permitidas (None = todas)."""
    return _ALLOWED.get()


def restricted() -> bool:
    return _ALLOWED.get() is not None


def can(branch_id) -> bool:
    a = _ALLOWED.get()
    return a is None or (branch_id is not None and int(branch_id) in a)


def set_allowed(ids) -> object:
    return _ALLOWED.set(None if ids is None else frozenset(int(i) for i in ids))


def reset(token) -> None:
    _ALLOWED.reset(token)


def clean(ids) -> Optional[list[int]]:
    """Valor guardado em UserCompany.branch_ids: None (todas) ou a lista de ids."""
    if ids is None:
        return None
    return sorted({int(i) for i in ids if str(i).isdigit()})


def _tables():
    from models.entities import Base

    md = Base.metadata.tables
    branches, locs, wh, bw = md["branches"], md["storage_locations"], md["warehouses"], md["branch_warehouse"]
    by_branch = {t: t.c.branch_id for t in md.values() if "branch_id" in t.c and t is not bw
                 and t.name != "packaging_branches"}
    by_loc = {t: t.c.location_id for t in md.values() if "location_id" in t.c and t is not locs}
    return branches, locs, wh, bw, by_branch, by_loc


def scope_statement(stmt, ids: frozenset, cache: dict):
    """Cópia de `stmt` com a restrição de filiais em cada SELECT (inclusive subconsultas) e no UPDATE/DELETE."""
    from sqlalchemy import and_, select
    from sqlalchemy.sql import Select, visitors
    from sqlalchemy.sql.selectable import Alias, Join

    branches, locs, wh, bw, by_branch, by_loc = cache.get("t") or cache.setdefault("t", _tables())
    ids = sorted(ids)

    def crit_for(f):
        el = f.element if isinstance(f, Alias) else f
        el = getattr(el, "_deannotate", lambda: el)()
        col = (lambda name: f.c[name])
        if el is branches:
            return col("id").in_(ids)
        if el in by_branch:
            return col("branch_id").in_(ids)
        if el in by_loc:
            return col("location_id").in_(select(locs.c.id).where(locs.c.branch_id.in_(ids)))
        if el is wh:
            return col("id").in_(select(bw.c.warehouse_id).where(bw.c.branch_id.in_(ids)))
        return None

    def leftmost(f):
        while isinstance(f, Join):
            f = f.left
        return f

    def visit_join(j):
        # tabela unida por join: a restrição vai no ON (num LEFT JOIN, no WHERE viraria inner join)
        c = crit_for(leftmost(j.right))
        if c is not None:
            j.onclause = and_(j.onclause, c) if j.onclause is not None else c

    def visit_select(sel):
        if not isinstance(sel, Select):
            return
        crit = [c for c in (crit_for(leftmost(f)) for f in sel.get_final_froms()) if c is not None]
        if crit:
            sel._where_criteria = sel._where_criteria + tuple(crit)

    stop = set(getattr(stmt, "_with_options", ()))
    out = visitors.cloned_traverse(stmt, {"stop_on": stop}, {"select": visit_select, "join": visit_join})
    table = getattr(out, "table", None)
    if table is not None and not isinstance(out, Select):
        c = crit_for(getattr(table, "_deannotate", lambda: table)())
        if c is not None:
            out = out.where(c)
    return out


def install(session_cls) -> None:
    """Liga o filtro por filial nas sessões (depois do filtro por empresa) e a checagem nas gravações."""
    from sqlalchemy import event

    cache: dict = {}

    @event.listens_for(session_cls, "do_orm_execute")
    def _scope(state):  # noqa: ANN001
        ids = _ALLOWED.get()
        if ids is None or state.is_column_load:
            return
        if not (state.is_select or state.is_update or state.is_delete):
            return
        from services import tenancy

        if tenancy.is_system():
            return
        stmt = state.statement
        if stmt.get_execution_options().get("nk_branches") == ids:
            return
        state.statement = scope_statement(stmt, ids, cache).execution_options(nk_branches=ids)

    @event.listens_for(session_cls, "before_flush")
    def _check(session, _ctx, _instances):  # noqa: ANN001
        ids = _ALLOWED.get()
        if ids is None:
            return
        from models import Branch, StorageLocation

        for obj in list(session.new) + list(session.dirty):
            if isinstance(obj, Branch):
                if obj in session.new:
                    raise BranchDenied("Usuário com filiais definidas não cria filiais.")
                if obj.id not in ids:
                    raise BranchDenied("Filial não permitida.")
                continue
            bid = getattr(obj, "branch_id", None) if hasattr(type(obj), "branch_id") else None
            if bid is not None and bid not in ids:
                raise BranchDenied("Filial não permitida.")
            lid = getattr(obj, "location_id", None) if hasattr(type(obj), "location_id") else None
            if lid is not None:
                with session.no_autoflush:
                    if session.get(StorageLocation, lid) is None:
                        raise BranchDenied("Endereço de filial não permitida.")



def used_elsewhere(db, product_ids) -> set:
    """Produtos (dos ids dados) com saldo (em endereço ou sem endereço) ou política de estoque em filiais que o usuário NÃO acessa: o usuário com
    filiais definidas não pode excluí-los (a exclusão levaria junto dados que ele nem vê)."""
    ids = _ALLOWED.get()
    product_ids = [int(i) for i in product_ids]
    if ids is None or not product_ids:
        return set()
    from sqlalchemy import select

    from models import StockItem, StockPolicy, StorageLocation, UnaddressedStock
    from services import tenancy

    out: set = set()
    with tenancy.system():  # sem filtro: os ids de produto já são da empresa ativa
        for k in range(0, len(product_ids), 900):
            ch = product_ids[k:k + 900]
            out |= set(db.scalars(select(StockItem.product_id).join(StorageLocation, StorageLocation.id == StockItem.location_id)
                                  .where(StockItem.product_id.in_(ch), StorageLocation.branch_id.not_in(ids))))
            out |= set(db.scalars(select(StockPolicy.product_id).where(StockPolicy.product_id.in_(ch),
                                                                       StockPolicy.branch_id.not_in(ids))))
            out |= set(db.scalars(select(UnaddressedStock.product_id).where(UnaddressedStock.product_id.in_(ch),
                                                                            UnaddressedStock.branch_id.not_in(ids))))
    return out
