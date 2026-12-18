"""Aplicações da otimização (Por endereço e Pool): lista, antes e depois medido, Desfazer e plano de movimentação de
volta (tela, Excel e PDF). Regras em services/apply_log."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from database import get_db
from models import Branch, OptimizationApply
from routers.common import paginate, redirect, render, to_int
from services.i18n import N_, _

router = APIRouter(prefix="/optimization/applies", tags=[N_("Aplicações da otimização")])


@router.get("")
def list_applies(request: Request, branch_id: str = "", page: int = 1, db: Session = Depends(get_db)):
    from services.apply_log import KEEP, KINDS

    stmt = select(OptimizationApply).options(joinedload(OptimizationApply.branch))
    if to_int(branch_id):
        stmt = stmt.where(OptimizationApply.branch_id == to_int(branch_id))
    pg = paginate(db, stmt.order_by(OptimizationApply.id.desc()), page)
    return render(request, "applies/list.html", page=pg, kinds=KINDS, branch_id=branch_id, keep=KEEP,
                  branches=list(db.scalars(select(Branch).order_by(Branch.code))))


def _get(db: Session, apply_id: int):
    return db.get(OptimizationApply, apply_id)


@router.get("/{apply_id}")
def apply_detail(apply_id: int, request: Request, db: Session = Depends(get_db)):
    from services.apply_log import KEEP, KINDS, blocker, changed_rows, conflicts, kpi_rows

    log = _get(db, apply_id)
    if log is None:
        return redirect("/optimization/applies", _("Aplicação não encontrada."), "danger")
    why = blocker(db, log)
    bad = conflicts(db, log) if not why else []
    return render(request, "applies/detail.html", log=log, kinds=KINDS, rows=kpi_rows(log), keep=KEEP,
                  changed=changed_rows(db, log), why=why, conflicts=bad)


@router.post("/{apply_id}/undo")
def apply_undo(apply_id: int, db: Session = Depends(get_db)):
    from services.apply_log import undo

    log = _get(db, apply_id)
    if log is None:
        return redirect("/optimization/applies", _("Aplicação não encontrada."), "danger")
    back = f"/optimization/applies/{apply_id}"
    try:
        st = undo(db, log)
    except ValueError as exc:
        db.rollback()
        return redirect(back, str(exc), "warning")
    return redirect(back, _("Aplicação desfeita: {n} endereço(s) voltaram às bins, saldos e conteúdo de antes. Use o "
                            "plano de movimentação de volta para fazer o mesmo no depósito.", n=st["locations"]),
                    "secondary")


def _rollback(request: Request, db: Session, apply_id: int, fmt: str):
    from services.apply_log import rollback_plan
    from services.plan_export import to_pdf, to_xlsx

    log = _get(db, apply_id)
    if log is None:
        return redirect("/optimization/applies", _("Aplicação não encontrada."), "danger")
    staging = (str(request.query_params.get("staging") or "").strip() or _("ÁREA DE ESPERA"))[:60]
    plan = rollback_plan(db, log, staging)
    name = f"plano_volta_aplicacao_{log.id}"
    if fmt == "xlsx":
        return Response(to_xlsx(plan), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f'attachment; filename="{name}.xlsx"'})
    if fmt == "pdf":
        return Response(to_pdf(plan), media_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="{name}.pdf"'})
    return render(request, "optimization/plan.html", plan=plan, mode="rollback", qs=str(request.query_params),
                  back=f"/optimization/applies/{log.id}", filters={}, params={})


@router.get("/{apply_id}/rollback")
def rollback_page(apply_id: int, request: Request, db: Session = Depends(get_db)):
    return _rollback(request, db, apply_id, "html")


@router.get("/{apply_id}/rollback.xlsx")
def rollback_xlsx(apply_id: int, request: Request, db: Session = Depends(get_db)):
    return _rollback(request, db, apply_id, "xlsx")


@router.get("/{apply_id}/rollback.pdf")
def rollback_pdf(apply_id: int, request: Request, db: Session = Depends(get_db)):
    return _rollback(request, db, apply_id, "pdf")
