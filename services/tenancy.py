"""Multiempresa: a empresa ativa de cada requisição e o filtro automático por empresa.

- Todas as tabelas de dados têm `company_id` (TenantMixin em models). A empresa ativa fica num ContextVar,
  definido pelo AuthMiddleware a partir da sessão de login (e copiado para as threads dos jobs).
- Toda consulta ORM (SELECT, UPDATE, DELETE) que envolve um modelo de empresa ganha `company_id = <ativa>` em
  cada SELECT (inclusive subconsultas) e na tabela do UPDATE/DELETE. Inserções recebem a empresa ativa (default da
  coluna). Ninguém precisa lembrar de filtrar.
- Sem empresa ativa, consultar ou gravar um modelo de empresa é erro (falha fechada: nunca mostra tudo).
- `system()`: modo sem filtro, só para manutenção (inicialização, migrações, telas do superadmin).
- SQL textual (text()) não é filtrado: use só para contagens técnicas (impressão digital dos dados).
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator, Optional

ALL = -1  # modo sistema: sem filtro
_COMPANY: ContextVar[Optional[int]] = ContextVar("nk_company", default=None)


class NoCompanyError(RuntimeError):
    """Consulta ou gravação de dados de empresa sem empresa ativa."""


def current() -> Optional[int]:
    """Empresa ativa (None sem empresa ou no modo sistema)."""
    v = _COMPANY.get()
    return None if v in (None, ALL) else v


def is_system() -> bool:
    return _COMPANY.get() == ALL


def set_company(company_id: Optional[int]):
    return _COMPANY.set(company_id)


def reset(token) -> None:
    _COMPANY.reset(token)


@contextmanager
def use(company_id: int) -> Iterator[None]:
    """Executa o bloco como a empresa `company_id`."""
    t = _COMPANY.set(company_id)
    try:
        yield
    finally:
        _COMPANY.reset(t)


@contextmanager
def system() -> Iterator[None]:
    """Executa o bloco sem filtro por empresa (manutenção). Inserções precisam informar company_id."""
    t = _COMPANY.set(ALL)
    try:
        yield
    finally:
        _COMPANY.reset(t)


def for_insert() -> int:
    """Default de company_id nas inserções: a empresa ativa."""
    v = _COMPANY.get()
    if v is None or v == ALL:
        raise NoCompanyError("Gravação sem empresa ativa: informe company_id ou use tenancy.use(empresa).")
    return v


def _tenant_tables(tenant_base) -> dict:
    """Tabelas dos modelos de empresa: {Table: True}."""
    out = {}
    stack = list(tenant_base.__subclasses__())
    while stack:
        c = stack.pop()
        stack.extend(c.__subclasses__())
        t = getattr(c, "__table__", None)
        if t is not None:
            out[t] = True
    return out


def scope_statement(stmt, cid: int, tables: dict):
    """Cópia de `stmt` em que todo SELECT (inclusive subconsultas, EXISTS e contagens com select_from) ganha
    `company_id = cid` para cada tabela de empresa da base do FROM (o lado esquerdo dos joins). As tabelas unidas
    por join entram pela chave estrangeira de uma linha já filtrada (ids nunca cruzam empresas)."""
    from sqlalchemy.sql import Select, visitors
    from sqlalchemy.sql.selectable import Alias, Join

    def base(f):
        while isinstance(f, Join):
            f = f.left
        el = f.element if isinstance(f, Alias) else f
        el = getattr(el, "_deannotate", lambda: el)()
        return f if el in tables else None

    def visit_select(sel):
        if not isinstance(sel, Select):
            return
        crit = []
        for f in sel.get_final_froms():
            b = base(f)
            if b is not None:
                crit.append(b.c.company_id == cid)
        if crit:
            sel._where_criteria = sel._where_criteria + tuple(crit)

    stop = set(getattr(stmt, "_with_options", ()))  # opções do ORM (joinedload...) não são cláusulas SQL
    out = visitors.cloned_traverse(stmt, {"stop_on": stop}, {"select": visit_select})
    table = getattr(out, "table", None)  # UPDATE / DELETE: a própria tabela
    if table is not None and not isinstance(out, Select):
        el = getattr(table, "_deannotate", lambda: table)()
        if el in tables:
            out = out.where(el.c.company_id == cid)
    return out


def install(session_cls, tenant_base) -> None:
    """Liga o filtro automático nas sessões de `session_cls` para os modelos que herdam de `tenant_base`."""
    from sqlalchemy import event

    cache: dict = {}

    @event.listens_for(session_cls, "do_orm_execute")
    def _scope(state):  # noqa: ANN001
        if state.is_column_load or state.is_relationship_load:
            return  # carregam a partir de linhas que já passaram pelo filtro (chave primária / estrangeira)
        if not (state.is_select or state.is_update or state.is_delete):
            return
        v = _COMPANY.get()
        if v == ALL:
            return
        tables = cache.get("t") or cache.setdefault("t", _tenant_tables(tenant_base))
        stmt = state.statement
        if v is None:
            from sqlalchemy.sql import visitors

            if any(getattr(el, "_deannotate", lambda: el)() in tables for el in visitors.iterate(stmt)):
                raise NoCompanyError("Consulta de dados de empresa sem empresa ativa.")
            return
        cid = v
        if stmt.get_execution_options().get("nk_tenant") == cid:
            return  # já filtrada (o ORM pode executar de novo a mesma consulta, ex.: delete com sincronização)
        state.statement = scope_statement(stmt, cid, tables).execution_options(nk_tenant=cid)
