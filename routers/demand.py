"""Demanda: ABC por unidades, PQR por frequência, a matriz das duas e as estatísticas por SKU (services/demand.py)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from database import get_db
from models import Branch, PickHistory
from routers.common import Page, Sort, redirect, render, to_int
from services.i18n import N_, _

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


@router.get("/item")
def item_page(request: Request, branch_id: str = "", sku: str = "", days: str = "", avg: str = "", recent: str = "",
              peak: str = "", db: Session = Depends(get_db)):
    """O comportamento de um SKU na filial. `avg`, `recent` e `peak` são os do Plano de ocupação, quando a tela é aberta
    por ele, para os números serem os mesmos; sem eles, valem os salvos na filial."""
    from services.demand_item import MARGIN_MID, TREND_WEEKS, WEEKDAY_ERRORS, WEEKDAYS, YEARS_ALIKE, build, num, pct
    from services.occupancy_plan import TRUST
    from services.plan_params import mean_args, saved, saved_days

    br = db.scalar(select(Branch).where(Branch.id == (to_int(branch_id) or 0)))
    if br is None:
        return redirect("/demand", _("Escolha a filial."), "danger")

    given = {k: request.query_params[k] for k in ("avg", "recent", "peak") if k in request.query_params}
    mean = mean_args({**saved(br), **given})
    adjusted, half_life, times = mean["adjusted"], mean["half_life"], mean["peak_times"]
    d = build(db, br.id, sku, to_int(days) or saved_days(br), **mean)
    if d is None:
        return redirect(f"/demand?branch_id={br.id}", _("O SKU {sku} não tem saída no histórico desta filial.", sku=sku), "warning")
    return render(request, "demand/item.html", br=br, d=d, adjusted=adjusted, half_life=half_life, peak_times=times,
                  trust=TRUST, num=num, pct=pct, weekdays=WEEKDAYS, trend_weeks=TREND_WEEKS, margin_mid=MARGIN_MID,
                  weekday_errors=WEEKDAY_ERRORS, years_alike=YEARS_ALIKE)
