"""Conferência das condições de armazenagem no resultado das otimizações.

Os motores já separam as bins por condição (tipo de estrutura) e por faixa (cercas da planta). Esta conferência não
confia neles: pega o plano pronto e verifica, item por item, todo lugar em que um produto COM exigência vai ficar.
O que não atende, ou não tem como ser confirmado, vira um aviso em destaque na tela, no plano de ação (Excel e PDF),
ao aplicar e na filial fictícia.

Exigência do produto: condição de armazenagem (refrigerado, congelado, controlado) e/ou faixa (temperatura, umidade,
luz, classe de risco). Produto sem exigência nunca gera aviso.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from services.i18n import N_, _

EPS = 1e-6

# o que acontece com o item, na ordem em que os avisos aparecem
KINDS = {"move": N_("O plano leva para lá"), "default": N_("Novo endereço padrão (sem saldo)"),
         "lost": N_("Perde o endereço padrão (sem saldo)"), "short": N_("Sem bin no plano"),
         "staging": N_("Fica fora de bin no endereço"), "transit": N_("Passa pela área de espera"),
         "stay": N_("Já está lá e o plano não tira"), "default_stay": N_("Endereço padrão de hoje (sem saldo)")}


@dataclass
class Alert:
    sku: str
    kind: str  # KINDS
    address: str
    qty: float
    need: str  # o que o produto exige
    why: str
    loc: Optional[int] = None

    @property
    def label(self) -> str:
        return _(KINDS[self.kind])

    @property
    def text(self) -> str:
        return f"{self.sku} · {self.label}: {self.address or '—'} · " + _("exige {need}", need=self.need) + f" · {self.why}"


def _chunks(ids, n=900):
    ids = list(ids)
    for i in range(0, len(ids), n):
        yield ids[i:i + n]


def condition_problem(need: str, have: str) -> str:
    """Motivo quando a condição do produto não é a da estrutura ("" = atende ou o produto não exige condição)."""
    from services.structure_kinds import CONDITIONS

    if not need or need == have:
        return ""
    lab = lambda c: _(CONDITIONS.get(c, c))  # noqa: E731
    if have:
        return _("exige estrutura {a}; a do endereço é {b}", a=lab(need), b=lab(have))
    return _("exige estrutura {a}; a do endereço é ambiente ou não tem condição cadastrada", a=lab(need))


class StorageCheck:
    """Exigência dos produtos × o que os endereços garantem."""

    def __init__(self, db: Session, location_ids, product_ids):
        from models import StorageLocation
        from services.climate import address_climate, product_reqs
        from services.structure_kinds import CONDITIONS, location_conditions, product_conditions

        self.db = db
        self.addr: dict[int, str] = {}
        self.depot: dict[int, tuple] = {}
        for ch in _chunks(set(location_ids)):
            for lid, a, b, w in db.execute(select(StorageLocation.id, StorageLocation.address, StorageLocation.branch_id,
                                                  StorageLocation.warehouse_id).where(StorageLocation.id.in_(ch))):
                self.addr[lid], self.depot[lid] = a, (b, w)
        pids = set(product_ids)
        self.cond = product_conditions(db, pids)
        self.reqs = product_reqs(db, pids)
        self.needs: dict[int, str] = {}
        for pid in pids:
            r, c = self.reqs.get(pid), self.cond.get(pid, "")
            parts = ([_(CONDITIONS.get(c, c))] if c else []) + ([r.text()] if r is not None else [])
            if parts:
                self.needs[pid] = " · ".join(parts)
        self.loc_cond = location_conditions(db, self.addr)
        self.cl = ({d: address_climate(db, *d) for d in set(self.depot.values())}
                   if any(r is not None for r in self.reqs.values()) else {})
        self.held: dict[tuple, dict] = {}  # cerca ajustável -> {produto: exigência} do que fica guardado nela
        self._outside()

    def _outside(self) -> None:
        """O que está nas cercas ajustáveis fora do escopo da rodada também define a faixa em que elas são mantidas."""
        from models import StockItem
        from services.climate import product_reqs

        locs = {l: k for d, cl in self.cl.items() for l in cl.by_loc if l not in self.addr and (k := self._fence(d, l))}
        rows = []
        for ch in _chunks(locs):
            rows += db_rows(self.db, select(StockItem.location_id, StockItem.product_id)
                            .where(StockItem.location_id.in_(ch), StockItem.quantity > 0))
        reqs = product_reqs(self.db, {p for _l, p in rows})
        for l, p in rows:
            if reqs.get(p) is not None:
                self.held.setdefault(locs[l], {})[p] = reqs[p]

    def _fence(self, depot: tuple, lid: int) -> Optional[tuple]:
        """A cerca ajustável do endereço: (filial, armazém, faixa, nomes)."""
        cl = self.cl.get(depot)
        st = cl.by_loc.get(lid) if cl is not None and cl.active else None
        return (*depot, st[1], st[2]) if st is not None and st[0] == "ok" and st[1].adj else None

    def hold(self, pid: int, lid: int) -> None:
        """O produto fica nesse endereço: numa cerca ajustável, a faixa dele restringe a dos outros."""
        k = self._fence(self.depot.get(lid), lid)
        if k is not None and self.reqs.get(pid) is not None:
            self.held.setdefault(k, {})[pid] = self.reqs[pid]

    def why(self, pid: int, lid: int) -> list[str]:
        """Motivos para o endereço não atender, ou não ter como confirmar, a exigência do produto ([] = atende)."""
        from services.climate import check, setpoint

        c = condition_problem(self.cond.get(pid, ""), self.loc_cond.get(lid, ""))
        out = [c] if c else []
        req = self.reqs.get(pid)
        if req is None:
            return out
        cl = self.cl.get(self.depot.get(lid))
        if cl is None or not cl.active:
            return out + [_("a planta da filial não tem cerca de condição: não dá para confirmar a faixa exigida")]
        st = cl.by_loc.get(lid, ("none", None, ()))
        if st[0] == "conflict":
            return out + [_("o endereço está em cercas com faixas diferentes ({v})", v=", ".join(st[2]))]
        ok, why = check(st[1] if st[0] == "ok" else None, req)
        if ok is None:
            return out + [_("o endereço está fora das cercas da planta: a faixa exigida não tem como ser garantida")]
        if ok and st[1].adj and (req.t_min is not None or req.t_max is not None):
            held = self.held.get(self._fence(self.depot[lid], lid), {})
            if setpoint(st[1], [*held.values(), req]) is None:
                return out + [_("faixa sem sobreposição com a de outros produtos da mesma cerca ajustável")]
        return out + why

    def serves(self, pid: int, lid: int) -> bool:
        """O item pode receber este endereço: a mesma regra do Pool (mesma condição, inclusive ambiente em ambiente) e a
        faixa exigida. Sem cerca na planta a faixa não é verificada (o aviso sai na conferência)."""
        if self.cond.get(pid, "") != self.loc_cond.get(lid, ""):
            return False
        cl = self.cl.get(self.depot.get(lid))
        return cl is None or not cl.active or not self.why(pid, lid)


def db_rows(db: Session, stmt) -> list:
    return list(db.execute(stmt).all())


def _stock(db: Session, ids) -> list[tuple]:
    from models import StockItem

    return [(l, p, float(q)) for ch in _chunks(ids)
            for l, p, q in db.execute(select(StockItem.location_id, StockItem.product_id, StockItem.quantity)
                                      .where(StockItem.location_id.in_(ch), StockItem.quantity > 0))]


def _skus(db: Session, pids) -> dict[int, str]:
    from models import Product

    return {i: s for ch in _chunks(set(pids)) for i, s in db.execute(select(Product.id, Product.sku).where(Product.id.in_(ch)))}


def _alerts(chk: StorageCheck, pairs: list[tuple]) -> list[Alert]:
    """`pairs` = [(situação, produto, SKU, endereço ou None, texto do lugar, unidades)] -> avisos."""
    pairs = [x for x in pairs if x[1] in chk.needs]
    for _k, pid, _s, lid, _a, _q in pairs:
        if lid is not None:
            chk.hold(pid, lid)
    out = []
    for kind, pid, sku, lid, place, qty in pairs:
        if lid is not None:
            why = chk.why(pid, lid)
        else:
            why = [{"lost": _("nenhum endereço livre do escopo atende: definir à mão"),
                    "short": _("não há bin suficiente em endereço que atenda: definir o destino à mão"),
                    "transit": _("a área de espera não tem condição cadastrada: manter a condição exigida durante a troca")}[kind]]
        if why:
            out.append(Alert(sku, kind, place or chk.addr.get(lid, ""), round(qty, 4), chk.needs[pid], "; ".join(why), lid))
    order = list(KINDS)
    return sorted(out, key=lambda a: (order.index(a.kind), a.sku, a.address))


def pool_alerts(db: Session, location_ids, results: list, staging: str) -> list[Alert]:
    """Avisos do plano do Pool: tudo o que fica no escopo depois dele, o que fica fora de bin ou sem bin."""
    from services.action_plan import plan_sequence
    from services.pool_rehome import _zero_items

    if any(r.unlimited for r in results):
        return []
    plans = [p for r in results for p in r.plans]
    direct = [dp for r in results for dp in (r.direct or [])]
    rehomed = [x for r in results for x in (r.rehomed or [])]
    ids = set(location_ids)
    stock = _stock(db, ids)
    zero = _zero_items(db, {l: () for l in ids})
    pids = {p.product_id for p in (*plans, *direct, *rehomed)} | {p for _l, p, _q in stock} | {z[0] for z in zero}
    chk = StorageCheck(db, ids, pids)
    if not chk.needs:
        return []
    pairs: list[tuple] = []
    planned = set()  # (produto, depósito) que o plano decide
    for p in plans:
        if p.product_id not in chk.needs:
            continue
        had = {l for l, q in p.current.items() if q > 0}
        planned |= {(p.product_id, chk.depot.get(l)) for l in {*had, *p.planned}}
        at: dict[int, float] = {l: 0.0 for l in p.planned}
        for b in {b.id: b for b, _n in p.allocations}.values():
            at[b.location_id] += p.physical_after.get(b.id, 0)
        kind = "move" if had else "default"
        pairs += [("stay" if l in had else kind, p.product_id, p.sku, l, "", q) for l, q in at.items()]
        if p.unplaced > EPS:
            if p.shortage > p.staged:
                pairs.append(("short", p.product_id, p.sku, None, "—", p.unplaced))
            else:  # fica no próprio endereço, fora de bin ou na bin de hoje
                out_of: dict[tuple, float] = {}
                for l, b, q in p.left:
                    k = ("stay" if b is not None and b.id in p.held else "staging", l)
                    out_of[k] = out_of.get(k, 0) + q
                pairs += [(k, p.product_id, p.sku, l, "", q) for (k, l), q in out_of.items()]
    for dp in direct:
        had = {l for l, q in dp.current.items() if q > 0}
        planned |= {(dp.product_id, chk.depot.get(l)) for l in had}
        pairs.append(("short", dp.product_id, dp.sku, None, "—", dp.qty) if dp.dst is None else
                     ("stay" if dp.dst in had else "move", dp.product_id, dp.sku, dp.dst, "", dp.qty))
    for x in rehomed:
        if not x.planned:
            pairs.append(("default" if x.dst_loc else "lost", x.product_id, x.sku, x.dst_loc, x.dst_address or "—", 0.0))
    moving = {x.product_id for x in rehomed} | {pid for pid, _d in planned}
    names = _skus(db, chk.needs)
    pairs += [("stay", pid, names[pid], l, "", q) for l, pid, q in stock
              if pid in chk.needs and (pid, chk.depot.get(l)) not in planned]
    pairs += [("default_stay", pid, sku, l, "", 0.0) for pid, sku, l in zero if pid not in moving]
    if any(p.product_id in chk.needs and p.moves for p in plans):  # trocas circulares passam pela espera
        thru: dict[tuple, float] = {}
        for it in plan_sequence(results, lambda l: chk.addr.get(l, "?"), staging)[0]:
            if it["leg"] == "to_staging":
                k = (it["move"].product_id, it["move"].sku)
                thru[k] = thru.get(k, 0) + it["move"].qty
        pairs += [("transit", pid, sku, None, staging, q) for (pid, sku), q in thru.items()]
    return _alerts(chk, pairs)


def address_alerts(db: Session, results: list, changes_of, staging: str) -> list[Alert]:
    """Avisos da otimização por endereço: os itens ficam onde estão (o endereço atende?), mas trocar as bins pode levá-los
    à área de espera no caminho. `changes_of(ids)` = conteúdo que muda ({endereço: content_changes})."""
    from services.pool_rehome import _zero_items

    ids = {r.id for r in results}
    stock = _stock(db, ids)
    zero = _zero_items(db, {l: () for l in ids})
    chk = StorageCheck(db, ids, {p for _l, p, _q in stock} | {z[0] for z in zero})
    if not chk.needs:
        return []
    names = _skus(db, chk.needs)
    pairs = [("stay", pid, names[pid], l, "", q) for l, pid, q in stock if pid in chk.needs]
    pairs += [("default_stay", pid, sku, l, "", 0.0) for pid, sku, l in zero]
    by_sku = {s: i for i, s in names.items()}
    thru: dict[str, float] = {}
    for cc in changes_of({l for l, pid, _q in stock if pid in chk.needs}).values():
        for _tag, sku, q in cc["empty"]:
            if sku in by_sku:
                thru[sku] = thru.get(sku, 0) + float(q)
    pairs += [("transit", by_sku[s], s, None, staging, q) for s, q in thru.items()]
    return _alerts(chk, pairs)


def applied_alerts(alerts: list, results: list, applied: set) -> list[Alert]:
    """Os avisos do que o Aplicar gravou: os SKUs aplicados, os itens sem saldo que perderam o endereço para eles e o que
    já estava em lugar que não atende e continua lá."""
    ok = set(applied) | {dp.sku for r in results for dp in (r.direct or []) if dp.dst is not None and dp.sku in applied}
    ok |= {x.sku for r in results for x in (r.rehomed or []) if x.done or x.missed}
    return [a for a in alerts if a.sku in ok or a.kind in ("stay", "default_stay", "short")]


def headline(alerts: list) -> str:
    return _("ATENÇÃO: {n} SKU(s) com exigência de armazenagem em lugar que não atende ou que não dá para confirmar",
             n=len({a.sku for a in alerts}))


def summary(alerts: list, n: int = 8) -> str:
    """Uma frase para a mensagem depois de aplicar."""
    if not alerts:
        return ""
    return (headline(alerts) + ": " + "; ".join(f"{a.sku} ({a.label}: {a.address})" for a in alerts[:n])
            + ("…" if len(alerts) > n else "") + ".")
