"""Raio-X da filial: dados, estatísticas e insights do estado atual (services/branch_insights.py)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from database import get_db
from models import Branch, StorageLocation, Warehouse
from routers.common import Page, redirect, render, to_int
from services.i18n import N_, _

router = APIRouter(prefix="/insights", tags=[N_("Raio-X da filial")])


PER_PAGE = 100  # casos por página


def _scope(db: Session, branch_id: str, warehouse_id: str) -> tuple:
    """(filiais, armazéns da filial, filial, armazém) da tela."""
    branches = list(db.scalars(select(Branch).order_by(Branch.code)))
    bid = to_int(branch_id)
    if bid is None and branches:  # sem filial escolhida: a primeira que tem endereços
        bid = db.scalar(select(StorageLocation.branch_id).order_by(StorageLocation.branch_id).limit(1)) or branches[0].id
    wid = to_int(warehouse_id)
    br = db.get(Branch, bid) if bid else None
    warehouses = list(br.warehouses) if br is not None else []
    if wid and wid not in {w.id for w in warehouses}:
        wid = None
    return branches, warehouses, br, wid


@router.get("")
def branch_insights(request: Request, branch_id: str = "", warehouse_id: str = "", db: Session = Depends(get_db)):
    from services.branch_insights import build, unit_label
    from services.insight_cases import PREVIEW

    branches, warehouses, br, wid = _scope(db, branch_id, warehouse_id)
    data = build(db, br.id, wid) if br is not None else {}
    return render(request, "insights/branch.html", branches=branches, warehouses=warehouses,
                  bid=br.id if br is not None else None, wid=wid, d=data, preview=PREVIEW,
                  unit_label=unit_label, all_warehouses=list(db.scalars(select(Warehouse))))


@router.get("/cases")
def insight_cases(request: Request, kind: str = "", branch_id: str = "", warehouse_id: str = "", q: str = "",
                  page: int = 1, db: Session = Depends(get_db)):
    """Todos os casos de um insight (com busca e exportação)."""
    from services import table_export
    from services.branch_insights import build
    from services.insight_cases import search

    _branches, _warehouses, br, wid = _scope(db, branch_id, warehouse_id)
    if br is None:
        return redirect("/insights")
    back = f"/insights?branch_id={br.id}" + (f"&warehouse_id={wid}" if wid else "")
    d = build(db, br.id, wid)
    insight = next((i for i in d["insights"] if i["case"] == kind), None) if kind else None
    if insight is None:  # tipo desconhecido, ou o caso já foi resolvido
        return redirect(back, _("Nenhum caso deste tipo no momento."), "info")
    case = d["cases"][kind]
    rows = search(case["rows"], q)
    per = table_export.per_page(PER_PAGE)
    pg = Page([], len(rows), 1, per)
    pg.page = min(max(1, page), pg.pages)
    pg.items = rows[(pg.page - 1) * per:pg.page * per]
    return render(request, "insights/cases.html", d=d, insight=insight, cols=case["cols"], page=pg, kind=kind, q=q,
                  bid=br.id, wid=wid, back=back)
