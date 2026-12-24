"""Demanda: ABC por unidades, PQR por frequência, a matriz das duas e as estatísticas por SKU (services/demand.py)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from database import get_db
from models import Branch, PickHistory
from routers.common import Page, Sort, render, to_int
from services.i18n import N_

router = APIRouter(prefix="/demand", tags=[N_("Demanda")])
PER_PAGE = 100


@router.get("")
def demand_page(request: Request, branch_id: str = "", days: str = "", q: str = "", abc: str = "", pqr: str = "",
                sort: str = "", dir: str = "", page: int = 1, db: Session = Depends(get_db)):
    from services import table_export
    from services.demand import ABC, PQR, SORTS, build, select_rows

    branches = list(db.scalars(select(Branch).order_by(Branch.code)))
    with_hist = set(db.scalars(select(PickHistory.branch_id)))
    br = next((b for b in branches if b.id == to_int(branch_id)), None)
    if br is None:  # sem filial escolhida: a primeira que tem histórico
        br = next((b for b in branches if b.id in with_hist), branches[0] if branches else None)
    d = build(db, br.id, to_int(days)) if br is not None else None
    ctx = {"branches": branches, "with_hist": with_hist, "br": br, "d": d}
    if d is None:
        return render(request, "demand/index.html", **ctx)
    abc = abc if len(abc) == 1 and abc in ABC else ""
    pqr = pqr if len(pqr) == 1 and pqr in PQR and d["by_lines"] else ""
    key = sort if sort in SORTS else "units"
    direction = dir if dir in ("asc", "desc") else ("desc" if key == "units" else "asc")
    rows = select_rows(d["rows"], q, abc, pqr, key, direction == "desc")
    per = table_export.per_page(PER_PAGE)
    pg = Page([], len(rows), 1, per)
    pg.page = min(max(1, page), pg.pages)
    pg.items = rows[(pg.page - 1) * per:pg.page * per]
    return render(request, "demand/index.html", **ctx, page=pg, q=q, abc=abc, pqr=pqr, days=days,
                  sort=Sort(key, direction))
