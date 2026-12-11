"""Conformidade de armazenagem: endereços sem faixa (fora das cercas de condição da planta) e itens do estoque fora
da faixa que o produto exige (services/climate.py)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from database import get_db
from models import Branch, StorageLocation
from routers.common import render
from services.i18n import N_, fmt_num

router = APIRouter(prefix="/conformity", tags=[N_("Conformidade de armazenagem")])

MAX_ROWS = 500  # linhas por tabela na tela


@router.get("")
def conformity_page(request: Request, branch_id: str = "", warehouse_id: str = "", db: Session = Depends(get_db)):
    from routers.layout import _plan_qs, _plan_scope
    from services.climate import conformity, state_label

    branches = list(db.scalars(select(Branch).order_by(Branch.code)))
    if not branch_id and branches:
        branch_id = str(db.scalar(select(StorageLocation.branch_id).order_by(StorageLocation.branch_id).limit(1))
                        or branches[0].id)
    br, wid, wlabel = _plan_scope(db, branch_id, warehouse_id)
    d = conformity(db, br.id, wid) if br is not None else None
    return render(request, "conformity/index.html", branches=branches, branch=br, wid=wid, wlabel=wlabel,
                  warehouses=list(br.warehouses) if br is not None else [], d=d, qs=_plan_qs(br, wid) if br else "",
                  max_rows=MAX_ROWS, state_label=state_label, fmt_num=fmt_num)
