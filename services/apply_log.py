"""
Aplicações da otimização (Por endereço e Pool), tabela optimization_applies: o antes e depois medido no cadastro e o
estado anterior, para desfazer.

Como funciona:
  - `capture(db, filial)` lê o estado da filial que um Aplicar pode mudar: bins de cada endereço (LocationBin),
    conteúdo de cada bin (BinContent), saldos (StockItem), o endereço padrão dos produtos (StockPolicy) e o vão dos
    níveis (ShelfLevel; o Aplicar sobe o vão quando a bin é mais alta).
  - O Aplicar captura antes e depois de gravar; `record` guarda só o que mudou (o antes e o gravado de cada endereço,
    produto e nível alterado), os indicadores medidos no escopo (`measure`) e os previstos pela rodada.
  - `undo` volta o que mudou ao estado anterior. Só desfaz se o que a aplicação gravou continua igual: se alguém mudou
    esses endereços depois (importação de saldo, edição, outra aplicação), mostra quais e não altera nada. Numa filial,
    as aplicações se desfazem da mais recente para a mais antiga.
  - `rollback_plan` monta o plano de movimentação de volta (o que fazer no depósito para voltar ao estado anterior),
    no mesmo formato do plano de ação (tela, Excel e PDF).
  - Ficam guardadas para desfazer as últimas KEEP aplicações de cada filial; das mais antigas fica só o antes e depois.
"""
from __future__ import annotations

import time
from datetime import datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import delete, insert, select, update
from sqlalchemy.orm import Session

from models import (BinContent, BinType, LocationBin, OptimizationApply, Product, ShelfLevel, StockItem, StockPolicy,
                    StorageLocation)
from services.i18n import N_, _

KEEP = 20  # aplicações por filial com o estado anterior guardado (as mais antigas ficam só com os indicadores)
KINDS = {"address": N_("Por endereço"), "pool": N_("Pool de bins"), "rollback": N_("Volta passo a passo")}


# --------------------------------------------------------------------------- #
# Estado da filial
# --------------------------------------------------------------------------- #
def _q(v) -> str:
    """Quantidade como texto exato (Decimal normalizado: 3, 3.5), para comparar e guardar em JSON sem perder casas."""
    d = Decimal(str(v or 0)).normalize()
    return format(d, "f")


def capture(db: Session, branch_id: int, only: Optional[tuple] = None) -> dict:
    """Estado da filial que o Aplicar pode mudar, em listas ordenadas (comparáveis com ==):
    {"lb": {endereço: [[tipo, qtd, nível extra]]}, "bc": {endereço: [[tipo, nº, produto, qtd, presumida]]},
     "si": {endereço: [[produto, qtd]]}, "pol": {produto: endereço padrão}, "lv": {nível: vão},
     "occ": {endereço: ocupado}}.
    As chaves são texto (como ficam no JSON). `only` = (endereços, produtos, níveis): lê só esses (um passo da execução do
    plano, services/plan_exec)."""
    locs = select(StorageLocation.id).where(StorageLocation.branch_id == branch_id)
    pick = lambda q, col, i: q if only is None else q.where(col.in_(list(only[i])))  # noqa: E731
    locs = pick(locs, StorageLocation.id, 0)
    lb: dict[str, list] = {}
    for lid, t, n, sl in db.execute(select(LocationBin.location_id, LocationBin.bin_type_id, LocationBin.quantity,
                                           LocationBin.shelf_level_id).where(LocationBin.location_id.in_(locs))):
        lb.setdefault(str(lid), []).append([t, int(n or 0), sl])
    bc: dict[str, list] = {}
    for lid, t, seq, pid, q, pr in db.execute(select(BinContent.location_id, BinContent.bin_type_id, BinContent.seq,
                                                     BinContent.product_id, BinContent.quantity, BinContent.presumed)
                                              .where(BinContent.location_id.in_(locs))):
        bc.setdefault(str(lid), []).append([t, seq, pid, _q(q), bool(pr)])
    si: dict[str, list] = {}
    for lid, pid, q in db.execute(select(StockItem.location_id, StockItem.product_id, StockItem.quantity)
                                  .where(StockItem.location_id.in_(locs))):
        si.setdefault(str(lid), []).append([pid, _q(q)])
    pol = {str(pid): dl for pid, dl in db.execute(pick(select(StockPolicy.product_id, StockPolicy.default_location_id)
                                                       .where(StockPolicy.branch_id == branch_id), StockPolicy.product_id, 1))}
    lv = {str(i): (_q(h) if h is not None else None)
          for i, h in db.execute(pick(select(ShelfLevel.id, ShelfLevel.height_cm).where(ShelfLevel.branch_id == branch_id),
                                      ShelfLevel.id, 2))}
    occ = {str(i): bool(o) for i, o in db.execute(select(StorageLocation.id, StorageLocation.is_occupied)
                                                    .where(StorageLocation.id.in_(locs)))}
    key = lambda r: [(x is None, x) for x in r]  # noqa: E731  (None no fim, sem comparar None com número)
    for d in (lb, bc, si):
        for k in d:
            d[k].sort(key=key)
    return {"lb": lb, "bc": bc, "si": si, "pol": pol, "lv": lv, "occ": occ}


def diff(before: dict, after: dict) -> dict:
    """Só o que mudou: {"locs": {endereço: {"before": {lb, bc, si}, "after": {...}}}, "occ": {endereço: ocupado
    antes}, "pol": {produto: [antes,
    depois]}, "pol_new": [produtos cuja política foi criada], "lv": {nível: [antes, depois]}, "lv_new": [níveis criados]}."""
    locs: dict[str, dict] = {}
    for lid in set().union(*(before[k].keys() | after[k].keys() for k in ("lb", "bc", "si"))):
        b = {k: before[k].get(lid, []) for k in ("lb", "bc", "si")}
        a = {k: after[k].get(lid, []) for k in ("lb", "bc", "si")}
        if a != b:
            locs[lid] = {"before": b, "after": a}
    pol = {p: [before["pol"].get(p), after["pol"].get(p)] for p in before["pol"].keys() | after["pol"].keys()
           if before["pol"].get(p) != after["pol"].get(p)}
    lv = {i: [before["lv"][i], after["lv"][i]] for i in before["lv"].keys() & after["lv"].keys()
          if before["lv"][i] != after["lv"][i]}
    occ = {i: before["occ"][i] for i in before["occ"].keys() & after["occ"].keys()
           if before["occ"][i] != after["occ"][i]}
    return {"locs": locs, "occ": occ, "pol": pol, "pol_new": sorted(after["pol"].keys() - before["pol"].keys(), key=int), "lv": lv,
            "lv_new": sorted(after["lv"].keys() - before["lv"].keys(), key=int)}


# --------------------------------------------------------------------------- #
# Indicadores medidos no cadastro
# --------------------------------------------------------------------------- #
MEASURES = [  # (chave, rótulo, unidade, casas, melhor: "low" | "high" | None, dica)
    ("locs_stock", N_("Endereços com saldo"), "", 0, None, ""),
    ("locs_bins", N_("Endereços com bins"), "", 0, "low", ""),
    ("bins", N_("Bins cadastradas"), "", 0, "low", N_("soma das bins dos endereços do escopo")),
    ("bins_used", N_("Bins com conteúdo"), "", 0, "low", N_("bins com algum produto dentro")),
    ("volume", N_("Volume de bins"), " L", 1, "low", ""),
    ("volume_used", N_("Volume das bins com conteúdo"), " L", 1, "low", ""),
    ("width", N_("Largura de frente"), " cm", 1, "low", ""),
    ("fill", N_("Ocupação das bins"), "%", 1, "high",
     N_("volume dos produtos (medidas da unidade × saldo) ÷ volume das bins; produtos sem medidas não entram")),
]


def measure(db: Session, state: dict, location_ids, types=None, pvol: Optional[dict] = None) -> dict:
    """Indicadores dos endereços `location_ids` num estado de `capture`, com as definições da otimização para bins,
    volume e largura (services.bin_optimizer.metrics)."""
    from services.bin_optimizer import metrics
    from services.optimization_service import load_types

    types = types if types is not None else load_types(db)
    ids = [str(i) for i in location_ids]
    if pvol is None:
        pvol = product_volumes(db, {r[0] for i in ids for r in state["si"].get(i, [])})
    out = {"locs_stock": 0, "locs_bins": 0, "bins": 0, "bins_used": 0, "volume": 0.0, "volume_used": 0.0, "width": 0.0}
    used_l = 0.0
    for i in ids:
        si = state["si"].get(i, [])
        if any(Decimal(q) > 0 for _p, q in si):
            out["locs_stock"] += 1
        cfg: dict[int, int] = {}
        for t, n, _sl in state["lb"].get(i, []):
            cfg[t] = cfg.get(t, 0) + n
        if any(cfg.values()):
            out["locs_bins"] += 1
        m = metrics(cfg, types)
        out["bins"] += m.bins
        out["volume"] += m.volume_l
        out["width"] += m.width_cm
        used = {(t, seq) for t, seq, _p, q, _pr in state["bc"].get(i, []) if Decimal(q) > 0}
        out["bins_used"] += len(used)
        out["volume_used"] += sum((types[t].unit_volume_cm3 or 0.0) / 1000.0 for t, _s in used if t in types)
        used_l += sum(float(q) * pvol.get(p, 0.0) for p, q in si)
    out["volume"] = round(out["volume"], 4)
    out["volume_used"] = round(out["volume_used"], 4)
    out["width"] = round(out["width"], 4)
    out["fill"] = used_l / out["volume"] * 100.0 if out["volume"] else None
    return out


def product_volumes(db: Session, pids) -> dict:
    """{produto: volume da unidade em L} (produtos com as 3 medidas)."""
    out = {}
    pids = [p for p in pids if p]
    for i in range(0, len(pids), 900):
        for pid, h, w, ln in db.execute(select(Product.id, Product.height, Product.width, Product.length)
                                        .where(Product.id.in_(pids[i:i + 900]))):
            if h and w and ln:
                out[pid] = float(h) * float(w) * float(ln) / 1000.0
    return out


def kpi_rows(log: OptimizationApply) -> list[dict]:
    """Linhas da tela: indicador, antes e depois medidos no cadastro, e a diferença."""
    b, a = (log.measured or {}).get("before") or {}, (log.measured or {}).get("after") or {}
    out = []
    for key, label, unit, places, better, hint in MEASURES:
        lb = _(label)
        vb, va = b.get(key), a.get(key)
        delta = (va - vb) if isinstance(va, (int, float)) and isinstance(vb, (int, float)) else None
        good = None
        if delta is not None and abs(delta) > 1e-9 and better:
            good = (delta < 0) == (better == "low")
        out.append({"key": key, "label": lb, "unit": unit, "places": places, "hint": _(hint) if hint else "",
                    "before": vb, "after": va, "delta": delta, "good": good})
    return out


# --------------------------------------------------------------------------- #
# Gravar
# --------------------------------------------------------------------------- #
class Recorder:
    """Uso no Aplicar: rec = Recorder(db, filial, ...); rec.start(); <aplica e grava>; rec.finish(rodada).
    Nunca impede o Aplicar: se a captura falhar, a aplicação segue sem registro (fica no log do servidor)."""

    def __init__(self, db: Session, kind: str, branch_id: Optional[int], scope_ids, title: str = ""):
        self.db, self.kind, self.branch_id, self.scope_ids, self.title = db, kind, branch_id, list(scope_ids or []), title
        self.before: Optional[dict] = None
        self.ms = 0.0

    def start(self) -> None:
        if not self.branch_id:
            return
        t = time.perf_counter()
        try:
            self.before = capture(self.db, self.branch_id)
        except Exception:  # noqa: BLE001
            import logging

            logging.getLogger("slotta").exception("apply_log.capture")
            self.before = None
        self.ms += (time.perf_counter() - t) * 1000

    def finish(self, run_id: Optional[int] = None) -> Optional[OptimizationApply]:
        if self.before is None:
            return None
        db = self.db
        t = time.perf_counter()
        try:
            after = capture(db, self.branch_id)
            ch = diff(self.before, after)
            if not any(ch.values()):
                return None  # nada mudou: não há o que mostrar nem desfazer
            self.ms += (time.perf_counter() - t) * 1000
            log = create_log(db, self.kind, self.branch_id, self.scope_ids, self.before, after, ch, run_id, self.title,
                             int(round(self.ms)))
            db.commit()
            return log
        except Exception:  # noqa: BLE001  (o registro nunca desfaz uma aplicação já gravada)
            import logging

            db.rollback()
            logging.getLogger("slotta").exception("apply_log.finish")
            return None


def create_log(db: Session, kind: str, branch_id: int, scope_ids, before: Optional[dict], after: dict, ch: Optional[dict],
               run_id: Optional[int] = None, title: str = "", ms: int = 0, measured_before: Optional[dict] = None,
               changed: Optional[dict] = None) -> OptimizationApply:
    """Registra uma aplicação (sem commit). `before` = o estado de antes ou, na execução passo a passo, os indicadores
    dele já medidos (`measured_before`). `ch` None = não dá para desfazer; `changed` = as mudanças só para as contagens."""
    from models import OptimizationRun
    from services.auth import current_user
    from services.optimization_service import load_types

    types = load_types(db)
    pids = {r[0] for st in (before, after) if st is not None for i in scope_ids for r in st["si"].get(str(i), [])}
    pvol = product_volumes(db, pids)
    measured = {"before": measured_before if before is None else measure(db, before, scope_ids, types, pvol),
                "after": measure(db, after, scope_ids, types, pvol)}
    run = db.get(OptimizationRun, run_id) if run_id else None
    planned = list((run.summary or {}).get("kpis", [])) if run else []
    cnt = ch or changed or {"locs": {}, "pol": {}}
    pids_changed = {int(p) for p in cnt["pol"]}
    for c in cnt["locs"].values():
        b, a = dict(map(tuple, c["before"]["si"])), dict(map(tuple, c["after"]["si"]))
        pids_changed |= {p for p in b.keys() | a.keys() if b.get(p) != a.get(p)}
    log = OptimizationApply(kind=kind, branch_id=branch_id, run_id=run.id if run else None,
                            title=(title or (run.title if run else ""))[:300],
                            user_name=str((current_user() or {}).get("name") or "")[:150], n_scope=len(scope_ids),
                            n_locations=len(cnt["locs"]), n_products=len(pids_changed),
                            snap_ms=ms, planned=planned, measured=measured, changes=ch)
    db.add(log)
    db.flush()
    _prune(db, branch_id)
    return log


def _prune(db: Session, branch_id: int) -> None:
    """Descarta o estado anterior das aplicações mais antigas que as KEEP últimas da filial."""
    ids = list(db.scalars(select(OptimizationApply.id).where(OptimizationApply.branch_id == branch_id,
                                                              OptimizationApply.changes.is_not(None))
                          .order_by(OptimizationApply.id.desc())))
    for old in ids[KEEP:]:
        log = db.get(OptimizationApply, old)
        log.changes = None


# --------------------------------------------------------------------------- #
# Desfazer
# --------------------------------------------------------------------------- #
def blocker(db: Session, log: OptimizationApply) -> str:
    """Motivo para não poder desfazer ("" = pode): já desfeita, sem estado guardado ou outra aplicação mais recente
    da filial ainda valendo."""
    if log.undone:
        return _("Esta aplicação já foi desfeita.")
    if log.changes is None:
        return _("O estado anterior desta aplicação não está mais guardado (o sistema guarda as últimas {n} aplicações "
                 "de cada filial).", n=KEEP)
    newer = db.scalar(select(OptimizationApply.id).where(OptimizationApply.branch_id == log.branch_id,
                                                         OptimizationApply.id > log.id,
                                                         OptimizationApply.undone.is_(False))
                      .order_by(OptimizationApply.id.desc()))
    if newer:
        return _("Há uma aplicação mais recente nesta filial (nº {n}): desfaça-a primeiro.", n=newer)
    return ""


def conflicts(db: Session, log: OptimizationApply, now: Optional[dict] = None) -> list[str]:
    """Endereços, produtos e níveis que mudaram depois da aplicação (o que ela gravou não está mais lá)."""
    return state_conflicts(db, log.changes or {}, now if now is not None else capture(db, log.branch_id))


def state_conflicts(db: Session, ch: dict, now: dict) -> list[str]:
    """O que não está mais como `ch` (formato de `diff`) deixou, no estado `now`."""
    bad_locs = [lid for lid, c in (ch.get("locs") or {}).items()
                if {k: now[k].get(lid, []) for k in ("lb", "bc", "si")} != c["after"]]
    addr = _addresses(db, bad_locs)
    out = [addr.get(int(lid), lid) for lid in bad_locs]
    bad_p = [p for p, (_b, a) in (ch.get("pol") or {}).items() if now["pol"].get(p) != a]
    if bad_p:
        skus = dict(db.execute(select(Product.id, Product.sku).where(Product.id.in_([int(p) for p in bad_p]))).all())
        out += [_("endereço padrão de {sku}", sku=skus.get(int(p), p)) for p in bad_p]
    bad_l = [i for i, (_b, a) in (ch.get("lv") or {}).items() if now["lv"].get(i) != a]
    if bad_l:
        out += [_("vão do nível {code}", code=c) for c in _level_codes(db, bad_l).values()]
    return sorted(out)


def undo(db: Session, log: OptimizationApply) -> dict:
    """Volta ao estado anterior. ValueError com o motivo se não puder (nada é alterado).
    Retorna {"locations", "products", "levels"}."""
    from services.plan_exec import running_over

    why = blocker(db, log) or running_over(db, log.branch_id, ["L" + i for i in (log.changes or {}).get("locs") or {}])
    if why:
        raise ValueError(why)
    bad = conflicts(db, log)
    if bad:
        raise ValueError(_("Não dá para desfazer: {n} item(ns) mudaram depois desta aplicação ({list}). Nada foi "
                           "alterado.", n=len(bad), list=", ".join(bad[:12]) + ("…" if len(bad) > 12 else "")))
    out = restore(db, log.branch_id, log.changes)
    from services.auth import current_user

    log.undone = True
    log.undone_at = datetime.now()
    log.undone_by = str((current_user() or {}).get("name") or "")[:150]
    db.commit()
    return out


def restore(db: Session, branch_id: int, ch: dict) -> dict:
    """Volta o cadastro ao "antes" de `ch` (formato de `diff`), sem commit. Não confere nada: ver `state_conflicts`."""
    from services.level_service import drop_unused_levels
    from services.stock_service import refresh_occupancy

    lids = [int(i) for i in ch["locs"]]
    for i in range(0, len(lids), 900):  # em blocos: apagar o que está lá e gravar o de antes
        chunk = lids[i:i + 900]
        for model in (BinContent, LocationBin, StockItem):
            db.execute(delete(model).where(model.location_id.in_(chunk)))
    db.flush()
    lb, si, bc = [], [], []
    for lid_s, c in ch["locs"].items():
        lid, b = int(lid_s), c["before"]
        lb += [{"location_id": lid, "bin_type_id": t, "quantity": n, "shelf_level_id": sl} for t, n, sl in b["lb"]]
        si += [{"location_id": lid, "product_id": p, "quantity": Decimal(q)} for p, q in b["si"]]
        bc += [{"location_id": lid, "bin_type_id": t, "seq": s_, "product_id": p, "quantity": Decimal(q), "presumed": pr}
               for t, s_, p, q, pr in b["bc"]]
    for model, rows in ((LocationBin, lb), (StockItem, si), (BinContent, bc)):
        for i in range(0, len(rows), 5000):
            db.execute(insert(model), rows[i:i + 5000])
    pols = {pol.product_id: pol for pol in db.scalars(select(StockPolicy).where(
        StockPolicy.branch_id == branch_id, StockPolicy.product_id.in_([int(p) for p in ch["pol"]])))} if ch["pol"] else {}
    created = set(ch.get("pol_new") or [])
    for p, (before, _after) in ch["pol"].items():
        pol = pols.get(int(p))
        if pol is None:
            continue
        if p in created and pol.min_level is None and pol.max_level is None and not pol.material_type:
            db.delete(pol)  # criada pela aplicação só para o endereço padrão
        else:
            pol.default_location_id = before
    bays: set[tuple] = set()
    for i, (before, _after) in ch["lv"].items():
        sl = db.get(ShelfLevel, int(i))
        if sl is not None:
            sl.height_cm = Decimal(before) if before is not None else None
            bays.add((sl.branch_id, sl.warehouse_id, sl.aisle, sl.bay))
    db.flush()
    if bays:
        from services.structure_service import recalc_capacities

        recalc_capacities(db, bays)  # vão de volta: a capacidade calculada acompanha
    new_lv = [db.get(ShelfLevel, int(i)) for i in ch.get("lv_new") or []]
    if new_lv:
        drop_unused_levels(db, [(s.branch_id, s.warehouse_id, s.aisle, s.bay, s.level) for s in new_lv if s is not None])
    for flag in (True, False):  # "ocupado" de antes (o que o Aplicar recalculou), sem recalcular endereço a endereço
        ids = [int(i) for i, o in (ch.get("occ") or {}).items() if o is flag]
        for i in range(0, len(ids), 900):
            db.execute(update(StorageLocation).where(StorageLocation.id.in_(ids[i:i + 900])).values(is_occupied=flag))
    if "occ" not in ch:
        refresh_occupancy(db, lids)
    db.flush()
    db.expire_all()  # gravado direto nas tabelas: o que a sessão já tinha lido não vale mais
    return {"locations": len(lids), "products": len(ch["pol"]), "levels": len(ch["lv"]) + len(new_lv)}


# --------------------------------------------------------------------------- #
# Consultas
# --------------------------------------------------------------------------- #
def _addresses(db: Session, ids) -> dict:
    ids = [int(i) for i in ids]
    out = {}
    for i in range(0, len(ids), 900):
        out.update(dict(db.execute(select(StorageLocation.id, StorageLocation.address)
                                   .where(StorageLocation.id.in_(ids[i:i + 900]))).all()))
    return out


def _level_codes(db: Session, ids) -> dict:
    ids = [int(i) for i in ids]
    return {i: "-".join(x for x in (a, b, lv) if x) for i, a, b, lv in db.execute(
        select(ShelfLevel.id, ShelfLevel.aisle, ShelfLevel.bay, ShelfLevel.level).where(ShelfLevel.id.in_(ids)))}


def last_for_branch(db: Session, branch_id) -> Optional[OptimizationApply]:
    if not branch_id:
        return None
    return db.scalar(select(OptimizationApply).where(OptimizationApply.branch_id == branch_id)
                     .order_by(OptimizationApply.id.desc()))


def changed_rows(db: Session, log: OptimizationApply) -> list[dict]:
    """Uma linha por endereço alterado: bins, saldos e conteúdo antes × depois (texto), para a tela e o Excel."""
    ch = log.changes or {}
    locs = ch.get("locs") or {}
    addr = _addresses(db, locs.keys())
    pids = {r[0] for c in locs.values() for side in ("before", "after") for r in c[side]["si"]}
    pids |= {r[2] for c in locs.values() for side in ("before", "after") for r in c[side]["bc"]}
    sku = dict(db.execute(select(Product.id, Product.sku).where(Product.id.in_(list(pids)))).all()) if pids else {}
    tids = {r[0] for c in locs.values() for side in ("before", "after") for r in c[side]["lb"]}
    code = dict(db.execute(select(BinType.id, BinType.code).where(BinType.id.in_(list(tids)))).all()) if tids else {}
    lvs = _level_codes(db, {r[2] for c in locs.values() for side in ("before", "after") for r in c[side]["lb"] if r[2]})

    def bins(rows):
        return " + ".join(f"{n}× {code.get(t, t)}" + (f" ↳{lvs.get(sl, sl)}" if sl else "") for t, n, sl in rows) or "—"

    def stock(rows):
        return ", ".join(f"{sku.get(p, p)}: {_fmt(q)}" for p, q in rows) or "—"

    out = []
    for lid, c in locs.items():
        b, a = c["before"], c["after"]
        out.append({"id": int(lid), "address": addr.get(int(lid), lid), "bins_before": bins(b["lb"]),
                    "bins_after": bins(a["lb"]), "stock_before": stock(b["si"]), "stock_after": stock(a["si"]),
                    "contents_only": b["lb"] == a["lb"] and b["si"] == a["si"]})
    from services.action_plan import _addr_key

    out.sort(key=lambda r: _addr_key(str(r["address"])))
    return out


def _fmt(q) -> str:
    """Quantidade para leitura, sem zeros à direita (3; 2,5)."""
    from services.action_plan import _fmt as fmtn

    return fmtn(q)


# --------------------------------------------------------------------------- #
# Plano de movimentação de volta
# --------------------------------------------------------------------------- #
def rollback_plan(db: Session, log: OptimizationApply, staging: str = ""):
    """O que fazer no depósito para voltar ao estado anterior à aplicação (do gravado por ela para o de antes), no
    formato do plano de ação. Ordem: 1) tirar o saldo que sai dos endereços (direto para o destino quando as bins do
    destino não mudam; senão para a área de espera); 2) trocar as bins e arrumar o conteúdo dos endereços cujas bins
    mudam; 3) da área de espera para o destino; 4) vãos dos níveis."""
    from services.action_plan import ActionPlan, Kpi, Step, _addr_key

    staging = staging or _("ÁREA DE ESPERA")
    ch = log.changes or {}
    locs = ch.get("locs") or {}
    br = log.branch
    plan = ActionPlan(_("Plano de movimentação de volta — aplicação nº {n}", n=log.id), "rollback", datetime.now(),
                      [(_("Filial"), f"{br.code} - {br.name}" if br else "—"),
                       (_("Aplicação"), f"nº {log.id} · {_(KINDS.get(log.kind, log.kind))} · "
                                       f"{log.created_at.strftime('%d/%m/%Y %H:%M') if log.created_at else ''}"),
                       (_("Endereços a voltar"), str(len(locs)))],
                      [(_("Área de espera"), staging)])
    if log.changes is None:
        plan.applicable = False
        plan.warnings.append(_("O estado anterior desta aplicação não está mais guardado: não há plano de volta."))
        return plan
    addr = _addresses(db, locs.keys())
    A = lambda lid: str(addr.get(int(lid), lid))  # noqa: E731
    pids = {r[0] for c in locs.values() for side in ("before", "after") for r in c[side]["si"]}
    pids |= {r[2] for c in locs.values() for side in ("before", "after") for r in c[side]["bc"]}
    sku = dict(db.execute(select(Product.id, Product.sku).where(Product.id.in_(list(pids)))).all()) if pids else {}
    tids = {r[0] for c in locs.values() for side in ("before", "after") for r in c[side]["lb"]}
    tids |= {r[0] for c in locs.values() for side in ("before", "after") for r in c[side]["bc"]}
    code = dict(db.execute(select(BinType.id, BinType.code).where(BinType.id.in_(list(tids)))).all()) if tids else {}
    lvs = _level_codes(db, {r[2] for c in locs.values() for side in ("before", "after") for r in c[side]["lb"] if r[2]})

    def cfg_txt(rows):
        return " + ".join(f"{n}× {code.get(t, t)}" + (f" ↳{lvs.get(sl, sl)}" if sl else "") for t, n, sl in rows) \
            or _("nenhuma bin")

    def where_in(lid, pid) -> str:
        """Em que bins o produto fica no estado anterior (tipo nº: qtd)."""
        rows = [r for r in locs[lid]["before"]["bc"] if r[2] == pid]
        return ", ".join(f"{code.get(t, t)} #{s_}: {_fmt(q)}" for t, s_, _p, q, _pr in rows)

    changing = {lid for lid, c in locs.items() if c["before"]["lb"] != c["after"]["lb"]}
    # saldo por produto: o que cada endereço tem a mais (sai) e a menos (recebe) agora em relação ao estado anterior
    surplus: dict[int, list] = {}
    deficit: dict[int, list] = {}
    for lid, c in locs.items():
        b = {p: Decimal(q) for p, q in c["before"]["si"]}
        a = {p: Decimal(q) for p, q in c["after"]["si"]}
        for p in b.keys() | a.keys():
            d = a.get(p, Decimal(0)) - b.get(p, Decimal(0))
            if d > 0:
                surplus.setdefault(p, []).append([lid, d])
            elif d < 0:
                deficit.setdefault(p, []).append([lid, -d])
    direct, to_stage, from_stage = [], [], []
    for p in sorted(surplus.keys() | deficit.keys(), key=lambda p: str(sku.get(p, p))):
        src = sorted(surplus.get(p, []), key=lambda x: _addr_key(A(x[0])))
        dst = sorted(deficit.get(p, []), key=lambda x: _addr_key(A(x[0])))
        for d in dst:
            while d[1] > 0 and src:
                s = src[0]
                q = min(s[1], d[1])
                (direct if d[0] not in changing else to_stage).append((p, s[0], d[0], q))
                if d[0] in changing:
                    from_stage.append((p, s[0], d[0], q))
                s[1] -= q
                d[1] -= q
                if s[1] <= 0:
                    src.pop(0)
        for s in src:  # sobra sem destino no escopo (não deveria ocorrer: a otimização só move dentro da filial)
            if s[1] > 0:
                to_stage.append((p, s[0], None, s[1]))
        for d in dst:
            if d[1] > 0:
                from_stage.append((p, None, d[0], d[1]))
    n = 0
    qtxt = _fmt
    for p, s, d, q in sorted(direct, key=lambda m: (_addr_key(A(m[1])), str(sku.get(m[0], m[0])))):
        n += 1
        bins = where_in(d, p)
        plan.steps.append(Step(n, _("Etapa 1 · Retirar"), _("Mover"), A(s),
                               _("Mover {q} un. de {sku} de {src} para {dst}", q=qtxt(q), sku=sku.get(p, p), src=A(s),
                                 dst=A(d)) + (f" ({bins})" if bins else ""), A(d), qtxt(q), "move", _("livre agora")))
        plan.depara.append([sku.get(p, p), A(s), A(d), float(q), ""])
    for p, s, d, q in sorted(to_stage, key=lambda m: (_addr_key(A(m[1])), str(sku.get(m[0], m[0])))):
        n += 1
        plan.steps.append(Step(n, _("Etapa 1 · Retirar"), _("Para a espera"), A(s),
                               _("Levar {q} un. de {sku} de {src} para {staging}", q=qtxt(q), sku=sku.get(p, p),
                                 src=A(s), staging=staging), staging, qtxt(q), "remove",
                               _("o destino {dst} troca de bins antes", dst=A(d)) if d else _("sem destino")))
    def kept_txt(c) -> str:
        """O que fica no endereço, em que bin (estado anterior)."""
        stay = {p for p, _q in c["after"]["si"]} & {p for p, _q in c["before"]["si"]}
        return "; ".join(f"{code.get(t, t)} #{s_}: {sku.get(p, p)} {_fmt(q)} un."
                         for t, s_, p, q, _pr in c["before"]["bc"] if p in stay)

    for lid in sorted(locs, key=lambda x: _addr_key(A(x))):
        c = locs[lid]
        kept = kept_txt(c)
        if lid in changing:
            txt = _("Deixar {before} (hoje: {after})", before=cfg_txt(c["before"]["lb"]), after=cfg_txt(c["after"]["lb"]))
            if kept:
                txt += ". " + _("O que fica no endereço vai para: {txt}", txt=kept)
            n += 1
            plan.steps.append(Step(n, _("Etapa 2 · Bins"), _("Trocar bins"), A(lid), txt, "", "", "change"))
        elif kept and c["before"]["bc"] != c["after"]["bc"]:
            n += 1
            plan.steps.append(Step(n, _("Etapa 2 · Bins"), _("Arrumar conteúdo"), A(lid),
                                   _("Deixar o que fica no endereço nas bins de antes: {txt}", txt=kept), "", "", "change"))
    for p, s, d, q in sorted(from_stage, key=lambda m: (_addr_key(A(m[2])), str(sku.get(m[0], m[0])))):
        n += 1
        bins = where_in(d, p)
        plan.steps.append(Step(n, _("Etapa 3 · Colocar"), _("Da espera"), staging,
                               _("Levar {q} un. de {sku} da {staging} para {dst}", q=qtxt(q), sku=sku.get(p, p),
                                 staging=staging, dst=A(d)) + (f" ({bins})" if bins else ""), A(d), qtxt(q), "move"))
        plan.depara.append([sku.get(p, p), A(s) if s else "—", A(d), float(q), _("sim")])
    lv = ch.get("lv") or {}
    if lv:
        names = _level_codes(db, lv.keys())
        for i, (before, after) in sorted(lv.items(), key=lambda kv: _addr_key(names.get(int(kv[0]), kv[0]))):
            n += 1
            plan.steps.append(Step(n, _("Etapa 4 · Estrutura"), _("Vão do nível"), names.get(int(i), i),
                                   _("Vão volta de {after} para {before} cm", after=after or "—", before=before or "—"),
                                   "", "", "info"))
    plan.depara_cols = ["SKU", _("Endereço origem"), _("Endereço destino"), N_("Quantidade"),
                        _("Passa pela área de espera")]
    # indicadores: do estado gravado pela aplicação (agora) para o anterior
    mb, ma = (log.measured or {}).get("before") or {}, (log.measured or {}).get("after") or {}
    for key, label, unit, places, better, _hint in MEASURES:
        if mb.get(key) is not None or ma.get(key) is not None:
            plan.kpis.append(Kpi(_(label), ma.get(key), mb.get(key), unit, better != "high", places))
    by: dict[str, list] = {}
    for c in locs.values():
        for i, side in ((1, "after"), (2, "before")):
            for t, k, _sl in c[side]["lb"]:
                by.setdefault(code.get(t, str(t)), [code.get(t, str(t)), 0, 0])[i] += k
    plan.by_type = sorted((tuple(v) for v in by.values()), key=lambda v: v[0])
    if to_stage:
        plan.warnings.append(_("{n} retirada(s) passam pela {staging}: o endereço de destino troca de bins antes de "
                               "receber.", n=len(to_stage), staging=staging))
    if not plan.steps:
        plan.warnings.append(_("Nada a mover no depósito: a aplicação só mudou o cadastro (endereço padrão)."))
    if ch.get("pol"):
        plan.warnings.append(_("O endereço padrão de {n} produto(s) também volta ao de antes (só no cadastro).",
                               n=len(ch["pol"])))
    if log.undone:
        plan.warnings.insert(0, _("Esta aplicação já foi desfeita no sistema: use o plano para conferir o depósito."))
    return plan
