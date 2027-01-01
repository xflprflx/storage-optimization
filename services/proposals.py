"""Propostas de rearranjo (planta) e de recomposição (estruturas) de uma filial existente:
  - carimbo do momento em que a proposta foi gerada (planta e última recomposição), para avisar quando a proposta
    ficou desatualizada porque a outra foi aplicada (ou desfeita) depois;
  - proposta combinada: para cada variação da planta (rearranjo), a recomposição calculada NESSA planta (as laterais
    compartilhadas seguem as estantes vizinhas dela), com um único "aplicar", que cria a lista de passos das duas (services/plan_steps.py).
"""
from __future__ import annotations

from typing import Callable, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from services.i18n import _


def stamp(db: Session, branch_id: int, wid: Optional[int]) -> dict:
    """Estado da planta e das estruturas da filial: muda quando um rearranjo ou uma recomposição é aplicado ou
    desfeito (ou a planta é editada)."""
    from models import RecompositionLog
    from services.branch_layout import get_layout

    lay = get_layout(db, branch_id, wid)
    log = db.scalar(select(RecompositionLog).where(RecompositionLog.branch_id == branch_id,
                                                   RecompositionLog.warehouse_id.is_(None) if wid is None
                                                   else RecompositionLog.warehouse_id == wid)
                    .order_by(RecompositionLog.id.desc()))
    import hashlib
    import json

    body = json.dumps(lay.data or {}, sort_keys=True, default=str) if lay is not None else ""
    return {"layout": hashlib.sha1(body.encode()).hexdigest() if body else "",
            "recomp": f"{log.id}:{int(bool(log.undone))}:{log.updated_at}" if log is not None else ""}


def stale_reason(db: Session, branch_id: int, wid: Optional[int], old: Optional[dict], kind: str,
                 recomps: tuple = ()) -> str:
    """Por que a proposta (`kind` = "recompose", "rearrange" ou "combined") ficou desatualizada; "" = em dia.
    `recomps`: as recomposições da proposta, para avisar das estantes travadas depois (o Aplicar as recusa)."""
    if not old:
        return ""
    now = stamp(db, branch_id, wid)
    why = []
    if kind in ("recompose", "combined") and now["layout"] != old.get("layout"):
        why.append(_("a planta da filial mudou (rearranjo aplicado ou desfeito, ou planta editada)"))
    if kind in ("rearrange", "combined") and now["recomp"] != old.get("recomp"):
        why.append(_("uma recomposição das estruturas foi aplicada ou desfeita"))
    if recomps:
        from services.recompose import locked_since

        bays = sorted({b for r in recomps for b in locked_since(db, r)})
        if bays:
            why.append(_("estante(s) marcada(s) como não recompor: {list}",
                         list=", ".join(bays[:12]) + ("…" if len(bays) > 12 else "")))
    return "; ".join(why)


def propose_combined(db: Session, branch_id: int, wid: Optional[int], assign: Optional[dict] = None,
                     pieces: str = "existing", min_gain: int = 1, progress: Optional[Callable] = None,
                     cancelled: Optional[Callable] = None, allow_loss: bool = False) -> dict:
    """Variações da planta (rearranjo) e, em cada uma, a recomposição das estruturas calculada nela."""
    from services.branch_layout import build, geometry, scope_bays
    from services.rearrange import propose_branch
    from services.recompose import propose

    prog = progress or (lambda *_a: None)
    stop = cancelled or (lambda: False)
    st0 = stamp(db, branch_id, wid)
    rr = propose_branch(db, branch_id, wid, assign=assign,
                        progress=lambda i, n, msg="": prog(i, n * 2, msg), cancelled=stop, allow_loss=allow_loss)
    if rr.get("error"):
        return rr
    try:
        g_now = geometry(db, branch_id, wid)
    except Exception:  # noqa: BLE001
        g_now = None
    bays = scope_bays(db, branch_id, wid)
    good = [v for v in rr["variants"] if v.get("data") and not v.get("error")]
    options = []
    for k, v in enumerate(good):
        if stop():
            break
        prog(len(good) + k, len(good) * 2, _("Recomposição na variação: {label}", label=v["label"]))
        g_new = g_now if v.get("current") else build(v["data"], bays)
        rc = propose(db, branch_id, wid, pieces=pieces, min_gain=min_gain, time_s=8.0, cancelled=stop,
                     geo=g_new, geo_have=g_now)
        bought = [p for p in rc.get("pieces") or [] if p["bought"] > 1e-9]
        options.append({"variant": v, "recomp": rc, "gain": rc.get("gain", 0), "bought": bought,
                        "feasible": rc.get("status") != "infeasible"})
    best_walk = min((o for o in options if o["variant"].get("opt_avg") is not None and o["feasible"]),
                    key=lambda o: o["variant"]["opt_avg"], default=None)
    best_gain = max((o for o in options if o["feasible"]), key=lambda o: o["gain"], default=None)
    for o in options:
        o["best_walk"], o["best_gain"] = o is best_walk, o is best_gain and o["gain"] > 0
    prog(1, 1, _("Pronto"))
    return {"options": options, "orders": rr.get("orders"), "basis": rr.get("basis"), "pieces_mode": pieces,
            "min_gain": min_gain, "allow_loss": allow_loss, "branch_id": branch_id, "warehouse_id": wid, "stamp": st0, "partial": bool(stop()),
            "skipped": [v for v in rr["variants"] if v.get("error")]}


def start_combined(db: Session, res: dict, idx: int) -> tuple:
    """Cria a execução da opção `idx`: as estantes que mudam de lugar na planta da variação e a recomposição calculada
    nela. Retorna (execução ou None, mensagem, nível do aviso)."""
    from services.branch_layout import clean, get_layout
    from services.plan_steps import start_shelves
    from services.recompose import LockedBays, check_locks

    try:
        opt = res["options"][idx]
    except (IndexError, KeyError, TypeError):
        return None, _("A proposta expirou: gere de novo."), "warning"
    bid, wid = res["branch_id"], res["warehouse_id"]
    if not opt["feasible"]:
        return None, _("Esta opção não cabe nas peças existentes: gere a proposta com peças ilimitadas."), "warning"
    rc, v = opt["recomp"], opt["variant"]
    if rc.get("changes"):  # antes de criar: ou vale a proposta inteira, ou nada
        try:
            check_locks(db, rc)
        except LockedBays as exc:
            return None, str(exc), "warning"
    data = None
    if not v.get("current"):
        if get_layout(db, bid, wid) is None:
            return None, _("A filial não tem planta desenhada."), "warning"
        from services.bay_locks import moved_fixed

        data = clean(v["data"])
        moved = moved_fixed(db, bid, wid, data)
        if moved:
            return (None, _("Estante(s) com posição fixa mudariam de lugar ({list}): gere a proposta de novo.",
                            list=", ".join(moved[:12])), "warning")
    ex = start_shelves(db, "combined" if data is not None else "recompose", bid, wid, rc.get("changes") or [], data,
                       rc.get("pieces"), str(v.get("label") or ""))
    if ex is None:
        return None, _("Nada a aplicar nesta opção (a planta atual, sem recomposição)."), "info"
    return ex, _("Lista de passos criada: {label}. Nada mudou ainda: o cadastro e a planta mudam a cada passo feito.",
                 label=v.get("label") or ""), "success"
