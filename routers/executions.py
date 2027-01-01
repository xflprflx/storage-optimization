"""Execução do plano, passo a passo (services/plan_exec): lista, a tela de execução (um passo por vez, no celular) e os
apontamentos dela. Toda resposta dos apontamentos traz a situação e o próximo passo do aparelho."""
from __future__ import annotations

from typing import Callable, Optional

from fastapi import APIRouter, Body, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from database import get_db
from models import Branch, PlanExecution, PlanStep
from routers.common import paginate, redirect, render, to_int
from services import plan_exec as pe
from services.i18n import N_, _

router = APIRouter(prefix="/optimization/executions", tags=[N_("Execução do plano")])


@router.get("")
def list_executions(request: Request, branch_id: str = "", page: int = 1, db: Session = Depends(get_db)):
    stmt = select(PlanExecution).options(joinedload(PlanExecution.branch))
    if to_int(branch_id):
        stmt = stmt.where(PlanExecution.branch_id == to_int(branch_id))
    pg = paginate(db, stmt.order_by(PlanExecution.id.desc()), page)
    ids = [e.id for e in pg.items]
    made: dict[int, list] = {i: [0, 0] for i in ids}  # [feitos, total]
    for i, st, n in db.execute(select(PlanStep.execution_id, PlanStep.status, func.count(PlanStep.id))
                               .where(PlanStep.execution_id.in_(ids)).group_by(PlanStep.execution_id, PlanStep.status)):
        made[i][0] += n if st in pe.MADE else 0
        made[i][1] += n
    return render(request, "executions/list.html", page=pg, kinds=pe.KINDS, statuses=pe.STATUS, made=made, branch_id=branch_id,
                  branches=list(db.scalars(select(Branch).order_by(Branch.code))))


@router.get("/{ex_id}")
def execution_page(ex_id: int, request: Request, db: Session = Depends(get_db)):
    ex = db.get(PlanExecution, ex_id)
    if ex is None:
        return redirect("/optimization/executions", _("Execução não encontrada."), "danger")
    src = (ex.data or {}).get("source") or {}
    why = pe.back_blocker(db, ex) if ex.status != "open" else ""
    return render(request, "executions/page.html", ex=ex, kinds=pe.KINDS, statuses=pe.STATUS, state=pe.overview(db, ex),
                  reasons=pe.REASONS, claim_min=pe.CLAIM_MIN, back_why=why, source=src.get("execution"), replaced=(ex.data or {}).get("replaced"),
                  recomp=(ex.data or {}).get("recomp_log"), layout=bool((ex.data or {}).get("layout")))


# --------------------------------------------------------------------------- #
# Apontamentos (JSON)
# --------------------------------------------------------------------------- #
def _reply(db: Session, ex: PlanExecution, key: str, n: Optional[int] = None, walk: bool = True, note: str = ""):
    """A situação e o passo a mostrar: o `n` pedido ou, com `walk`, o próximo livre (fica reservado para o aparelho)."""
    if ex.status != "open":
        return JSONResponse({"state": pe.overview(db, ex, key, steps=False), "step": None, "note": note})
    if n is None and walk:
        n = pe.next_step(db, ex, key)
    st = pe.get_step(db, ex, n) if n is not None else None
    return JSONResponse({"state": pe.overview(db, ex, key, steps=False), "note": note,
                         "step": pe.step_view(db, ex, st, key) if st is not None else None})


def _act(db: Session, ex_id: int, body: dict, fn: Callable, need_step: bool = True):
    """Um apontamento: trava a execução, confere a reserva e roda `fn(execução, passo, aparelho)`. Se algo impedir, nada é
    gravado e a resposta diz o motivo."""
    key = str(body.get("key") or "")[:40]
    if not key:
        return JSONResponse({"error": _("Atualize a página e tente de novo.")}, status_code=422)
    ex = pe.lock(db, ex_id)
    if ex is None:
        db.rollback()
        return JSONResponse({"error": _("Execução não encontrada.")}, status_code=404)
    st = None
    if need_step:
        st = pe.get_step(db, ex, to_int(body.get("n")) or 0)
        if st is None:
            db.rollback()
            return JSONResponse({"error": _("Passo não encontrado.")}, status_code=404)
        if pe.taken(st, key):
            name = st.claim_name or _("outra pessoa")
            db.rollback()
            return JSONResponse({"error": _("O passo {n} está com {who}.", n=st.n, who=name), "taken": True}, status_code=409)
    try:
        return fn(ex, st, key)
    except ValueError as exc:
        db.rollback()
        return JSONResponse({"error": str(exc)}, status_code=409)


@router.post("/{ex_id}/next")
def next_(ex_id: int, body: dict = Body(default={}), db: Session = Depends(get_db)):
    return _act(db, ex_id, body, lambda ex, _st, key: _reply(db, ex, key), need_step=False)


@router.post("/{ex_id}/open")
def open_(ex_id: int, body: dict = Body(default={}), db: Session = Depends(get_db)):
    """Abre um passo escolhido na lista (e o reserva, se ainda está a fazer); também renova a reserva da tela aberta."""
    def go(ex, st, key):
        if ex.status == "open" and st.status not in pe.MADE and not pe.claim(db, ex, st.n, key):
            raise ValueError(_("O passo {n} está com {who}.", n=st.n, who=_("outra pessoa")))
        return _reply(db, ex, key, st.n)
    return _act(db, ex_id, body, go)


@router.post("/{ex_id}/done")
def done(ex_id: int, body: dict = Body(default={}), db: Session = Depends(get_db)):
    def go(ex, st, key):
        if st.status in pe.MADE and st.done_key == key:
            return _reply(db, ex, key)  # o mesmo apontamento de novo (a resposta anterior se perdeu): já está gravado
        raw = body.get("qty")
        try:
            qty = None if raw in (None, "") else float(raw)
        except (TypeError, ValueError):
            raise ValueError(_("Informe a quantidade em números.")) from None
        return _reply(db, ex, key, note=pe.do(db, ex, st, key, qty))
    return _act(db, ex_id, body, go)


@router.post("/{ex_id}/problem")
def problem(ex_id: int, body: dict = Body(default={}), db: Session = Depends(get_db)):
    def go(ex, st, key):
        reason = str(body.get("reason") or "")
        if reason not in pe.REASONS:
            raise ValueError(_("Escolha o motivo."))
        pe.set_aside(db, ex, st, "problem", reason, str(body.get("note") or ""))
        return _reply(db, ex, key)
    return _act(db, ex_id, body, go)


@router.post("/{ex_id}/skip")
def skip(ex_id: int, body: dict = Body(default={}), db: Session = Depends(get_db)):
    def go(ex, st, key):
        pe.set_aside(db, ex, st, "skipped")
        return _reply(db, ex, key)
    return _act(db, ex_id, body, go)


@router.post("/{ex_id}/undo")
def undo(ex_id: int, body: dict = Body(default={}), db: Session = Depends(get_db)):
    def go(ex, st, key):
        pe.undo_step(db, ex, st)
        pe.claim(db, ex, st.n, key)
        return _reply(db, ex, key, st.n)
    return _act(db, ex_id, body, go)


@router.post("/{ex_id}/release")
def release(ex_id: int, body: dict = Body(default={}), db: Session = Depends(get_db)):
    def go(ex, _st, key):
        pe.release(db, ex, key)
        return _reply(db, ex, key, walk=False)
    return _act(db, ex_id, body, go, need_step=False)


@router.post("/{ex_id}/retry")
def retry(ex_id: int, body: dict = Body(default={}), db: Session = Depends(get_db)):
    def go(ex, _st, key):
        pe.retry(db, ex)
        return _reply(db, ex, key)
    return _act(db, ex_id, body, go, need_step=False)


@router.post("/{ex_id}/batch")
def batch(ex_id: int, body: dict = Body(default={}), db: Session = Depends(get_db)):
    """Aponta os próximos passos como feitos, em partes: a tela chama até acabar ou parar."""
    def go(ex, _st, key):
        if ex.status != "open":
            raise ValueError(_("Esta execução já foi encerrada."))
        made, why = pe.run_batch(db, ex)
        ex = pe.lock(db, ex_id)
        return JSONResponse({"state": pe.overview(db, ex, key, steps=False), "step": None, "made": made, "why": why})
    return _act(db, ex_id, body, go, need_step=False)


@router.post("/{ex_id}/close")
def close(ex_id: int, db: Session = Depends(get_db)):
    ex = pe.lock(db, ex_id)
    if ex is None:
        return redirect("/optimization/executions", _("Execução não encontrada."), "danger")
    try:
        pe.close(db, ex)
    except ValueError as exc:
        db.rollback()
        return redirect(f"/optimization/executions/{ex_id}", str(exc), "warning")
    msg = (_("Execução cancelada: nenhum passo tinha sido feito.") if ex.status == "cancelled" else
           _("Execução encerrada: os passos feitos valem e os outros não serão mais executados."))
    return redirect(f"/optimization/executions/{ex_id}", msg, "secondary")


@router.post("/{ex_id}/back")
def start_back(ex_id: int, db: Session = Depends(get_db)):
    """Cria a execução que desfaz esta, na ordem contrária."""
    ex = pe.lock(db, ex_id)
    if ex is None:
        return redirect("/optimization/executions", _("Execução não encontrada."), "danger")
    try:
        new = pe.start_back(db, ex)
    except ValueError as exc:
        db.rollback()
        return redirect(f"/optimization/executions/{ex_id}", str(exc), "warning")
    return redirect(f"/optimization/executions/{new.id}", _("Volta criada: cada passo feito devolve o cadastro ao que era."))
