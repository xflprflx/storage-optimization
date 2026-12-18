"""Armazenagem direto na estrutura (sem bin).

Um nível marcado "direto na estrutura" (ShelfLevel.direct) não tem bins: os produtos ficam soltos na prateleira,
cada SKU num endereço do nível, lado a lado. A faixa da frente de que o SKU precisa é a largura mínima em que a
quantidade cabe (o mesmo cálculo de encaixe das bins — unidades ou caixas, empilhando até o vão, com o enchimento
máximo), na profundidade da estrutura e no vão do nível. O espaço dos endereços depende do nível (ShelfLevel.direct_space):

    "fixed"  espaço fixo (nichos/vagas com divisória): todo endereço tem a frente útil ÷ os endereços do nível; o SKU
             cabe quando a faixa dele não passa dessa largura
    "free"   espaço livre (prateleira sem divisória): cada SKU ocupa a faixa de que precisa e as faixas do nível somam
             no máximo a frente útil Acondicionamento do produto (Product.handling):

    "direct"  só direto na estrutura: vai para os níveis diretos
    "any"     bin ou direto: vai para bins, mas o que já está num nível direto fica nesse tipo de nível
    "bin"     exige bin: nunca vai para um nível direto (e é apontado se estiver num)
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Callable, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from services.i18n import _
from services.addressing import join_parts

EPS = 1e-6


@dataclass
class DLevel:
    """Um nível direto: o espaço (cm) e os endereços (faixas) dele, na ordem das posições."""
    key: tuple  # (filial, armazém, corredor, estante, nível)
    sl_id: int
    width: float
    depth: float
    height: float
    locs: list = field(default_factory=list)  # [(location_id, endereço)]
    free: bool = False  # espaço livre (faixas de largura variável); False = espaço fixo por endereço
    n_locs: int = 0  # endereços do nível (todos, mesmo fora do escopo): divide a frente no espaço fixo

    @property
    def label(self) -> str:
        return join_parts(self.key[2:])

    @property
    def slot(self) -> float:
        """Largura (cm) do espaço de cada endereço: no espaço fixo, a frente dividida igualmente entre os endereços do
        nível; no livre, a frente toda (o limite de uma faixa)."""
        return self.width if self.free else self.width / max(1, self.n_locs or len(self.locs))


@dataclass
class DirectPlan:
    sku: str
    product_id: int
    qty: float
    current: dict  # endereço -> unidades hoje
    width: Optional[float] = None  # faixa da frente que o SKU ocupa (cm)
    dst: Optional[int] = None  # endereço planejado (None = sem espaço)
    dst_address: str = ""
    level: str = ""
    level_width: Optional[float] = None  # largura do espaço do endereço (frente do nível ÷ endereços)
    note: str = ""

    @property
    def short(self) -> bool:
        return self.dst is None

    @property
    def status(self) -> str:
        if self.dst is None:
            return "short"
        return "keep" if set(l for l, q in self.current.items() if q > 0) <= {self.dst} else "move"

    @property
    def moves(self) -> list[tuple[int, float]]:
        return [(l, q) for l, q in self.current.items() if q > 0 and l != self.dst] if self.dst is not None else []


def product_handling(db: Session, pids) -> dict[int, str]:
    from models import Product

    ids = sorted(set(pids))
    out: dict[int, str] = {}
    for i in range(0, len(ids), 900):
        out.update(dict(db.execute(select(Product.id, Product.handling).where(Product.id.in_(ids[i:i + 900]))).all()))
    return {k: (v or "any") for k, v in out.items()}


def direct_levels(db: Session, branch_id: int, warehouse_id: Optional[int], scope_ids=None) -> tuple[list[DLevel], list[str]]:
    """Níveis diretos do depósito com o espaço de cada um (estrutura da estante + vão) e os endereços deles.
    `scope_ids`: só os endereços desse conjunto (o escopo da otimização). Retorna (níveis, observações)."""
    from models import BayStructure, ShelfLevel, StorageLocation, StructureType
    from services.addressing import scope_filter
    from services.app_settings import canon
    from services.level_service import bay_levels

    sls = list(db.scalars(select(ShelfLevel).where(ShelfLevel.branch_id == branch_id, ShelfLevel.direct.is_(True),
                                                   ShelfLevel.warehouse_id.is_(None) if warehouse_id is None
                                                   else ShelfLevel.warehouse_id == warehouse_id)))
    if not sls:
        return [], []
    structs = {}
    for link, st in db.execute(select(BayStructure, StructureType)
                               .join(StructureType, StructureType.id == BayStructure.structure_type_id)
                               .where(BayStructure.branch_id == branch_id,
                                      BayStructure.warehouse_id.is_(None) if warehouse_id is None
                                      else BayStructure.warehouse_id == warehouse_id)):
        structs[(canon(link.aisle), canon(link.bay))] = st
    locs: dict[tuple, list] = {}
    L = StorageLocation
    for lid, a, b, lv, pos, addr, gen in db.execute(scope_filter(select(L.id, L.aisle, L.bay, L.level, L.position, L.address,
                                                                        L.is_generic), branch_id, warehouse_id)):
        if gen:
            continue
        locs.setdefault((canon(a), canon(b), canon(lv or "")), []).append((pos or "", addr, lid))
    from services.layout_service import natural_key

    out, notes, no_struct = [], [], []
    for sl in sls:
        k = (canon(sl.aisle), canon(sl.bay))
        st = structs.get(k)
        every = locs.get(k + (canon(sl.level),), [])
        lst = sorted((r for r in every if scope_ids is None or r[2] in scope_ids), key=lambda r: (natural_key(r[0]), r[1]))
        if not lst:
            continue
        if st is None or not st.width or not st.depth:
            no_struct.append(join_parts((sl.aisle, sl.bay, sl.level)))
            continue
        h = float(sl.height_cm) if sl.height_cm else None
        if h is None:
            levels = [lv["level"] for lv in bay_levels(db, branch_id, warehouse_id, sl.aisle, sl.bay)]
            i = next((j for j, c in enumerate(levels) if canon(c) == canon(sl.level)), 0)
            v = st.vaos()
            h = v[i] if i < len(v) else (v[-1] if v else None)
        if not h:
            no_struct.append(join_parts((sl.aisle, sl.bay, sl.level)))
            continue
        out.append(DLevel((branch_id, warehouse_id, sl.aisle, sl.bay, sl.level), sl.id, float(st.width),
                          float(st.depth), float(h), [(lid, addr) for _p, addr, lid in lst],
                          free=(sl.direct_space or "fixed") == "free", n_locs=len(every)))
    if no_struct:
        notes.append(_("{n} nível(is) direto(s) sem estrutura ou sem vão cadastrado (ficam de fora): {v}",
                       n=len(no_struct), v=", ".join(no_struct[:8]) + ("…" if len(no_struct) > 8 else "")) + ".")
    return out, notes


def _spec(lv: DLevel, w: float):
    from services.bin_optimizer import BinSpec

    return BinSpec(id=0, code="", h=lv.height, w=w, l=lv.depth, store_as="both")


def lane_width(unit, qty: float, lv: DLevel, params) -> Optional[float]:
    """Menor faixa da frente (cm, inteiro) em que `qty` cabe no nível; None = não cabe nem na frente toda."""
    from services.bin_optimizer import capacity

    if qty <= 0:
        return 0.0
    full = int(math.floor(lv.width + EPS))
    if full <= 0 or capacity(unit, _spec(lv, full), params) < qty - EPS:
        return None
    lo, hi = 1, full
    while lo < hi:
        mid = (lo + hi) // 2
        if capacity(unit, _spec(lv, mid), params) >= qty - EPS:
            hi = mid
        else:
            lo = mid + 1
    return float(lo)


def plan_direct(levels: list[DLevel], demands: list, params, blocked: dict[int, float],
                allowed: Optional[Callable] = None) -> list[DirectPlan]:
    """Distribui os SKUs nos níveis diretos. `demands` = SkuDemand (unidade + quantidade + saldo de hoje);
    `blocked` = endereço de nível direto ocupado por produto que não entra no plano -> largura que ele ocupa;
    `allowed(sku_demand, location_id)` = o endereço serve (condição / faixa de armazenagem).
    Cada endereço guarda um SKU. Espaço fixo: o SKU cabe no endereço quando a faixa dele não passa de `lv.slot`; livre:
    quando a faixa cabe no que sobra da frente do nível. 1º os SKUs que já estão num nível direto e cabem ali ficam onde
    estão; depois os demais, dos mais largos para os mais estreitos, onde sobra menos largura (melhor encaixe), no 1º
    endereço livre."""
    allowed = allowed or (lambda _d, _l: True)
    by_loc = {lid: lv for lv in levels for lid, _a in lv.locs}
    addr = {lid: a for lv in levels for lid, a in lv.locs}
    used_w = {lv.sl_id: sum(blocked.get(lid, 0.0) for lid, _a in lv.locs) for lv in levels}  # espaço livre
    taken = {lid for lid in blocked if lid in by_loc}
    plans = {d.sku: DirectPlan(d.sku, d.product_id, float(d.qty), dict(d.current)) for d in demands}
    widths: dict[tuple, Optional[float]] = {}

    def width(d, lv) -> Optional[float]:
        k = (d.sku, lv.height, lv.depth, lv.width)
        if k not in widths:
            widths[k] = lane_width(d.unit, float(d.qty), lv, params)
        return widths[k]

    def put(d, lv, lid, w) -> None:
        p = plans[d.sku]
        p.dst, p.dst_address, p.level, p.width, p.level_width = lid, addr[lid], lv.label, w, round(lv.slot, 1)
        used_w[lv.sl_id] += w
        taken.add(lid)

    def room(lv) -> float:
        """Largura que um SKU ainda pode ocupar: o espaço do endereço (fixo) ou o que sobra da frente (livre)."""
        return lv.width - used_w[lv.sl_id] if lv.free else lv.slot

    def fits(w, lv, now: bool = True) -> bool:
        return w is not None and w <= (room(lv) if now else lv.slot) + EPS

    rest = []
    for d in demands:  # quem já está num nível direto e cabe ali, fica
        here = sorted(((q, l) for l, q in d.current.items() if q > 0 and l in by_loc and l not in taken), reverse=True)
        done = False
        for _q, l in here[:1]:
            lv = by_loc[l]
            w = width(d, lv)
            if fits(w, lv) and allowed(d, l):
                put(d, lv, l, w)
                done = True
        if not done:
            rest.append(d)
    order = {lv.sl_id: i for i, lv in enumerate(levels)}
    ref = max(levels, key=lambda lv: lv.width * lv.height * lv.depth, default=None)
    rest.sort(key=lambda d: (-(width(d, ref) or 1e9) if ref is not None else 0, d.sku))
    for d in rest:
        best = None
        for lv in levels:
            free = [lid for lid, _a in lv.locs if lid not in taken and allowed(d, lid)]
            if not free:
                continue
            w = width(d, lv)
            if not fits(w, lv):
                continue
            key = (room(lv) - w, order[lv.sl_id])
            if best is None or key < best[0]:
                best = (key, lv, free[0], w)
        if best is not None:
            put(d, best[1], best[2], best[3])
            continue
        p = plans[d.sku]
        if not levels:
            p.note = _("nenhum nível direto na estrutura no escopo")
        elif not any(fits(width(d, lv), lv, now=False) for lv in levels):
            p.note = _("não cabe no espaço de nenhum endereço de nível direto (frente do endereço × profundidade × vão)")
        else:
            p.note = _("sem espaço livre nos níveis diretos em que ele cabe (frente ocupada ou sem endereço livre)")
    return [plans[d.sku] for d in demands]


def blocked_widths(db: Session, levels: list[DLevel], skip_pids: set, params) -> dict[int, float]:
    """Endereços dos níveis diretos com produto que fica fora do plano (ficam ocupados): a largura que ocupam (o
    nível todo se o produto não tem medidas)."""
    from models import Product, StockItem
    from services.bin_optimizer import ProductUnit

    lv_of = {lid: lv for lv in levels for lid, _a in lv.locs}
    if not lv_of:
        return {}
    out: dict[int, float] = {}
    ids = list(lv_of)
    for i in range(0, len(ids), 900):
        for lid, pid, sku, q, h, w, ln, wt in db.execute(
                select(StockItem.location_id, Product.id, Product.sku, StockItem.quantity, Product.height, Product.width,
                       Product.length, Product.weight).join(Product, Product.id == StockItem.product_id)
                .where(StockItem.location_id.in_(ids[i:i + 900]), StockItem.quantity > 0)):
            if pid in skip_pids:
                continue
            lv = lv_of[lid]
            f = lambda v: float(v) if v is not None else None  # noqa: E731
            unit = ProductUnit(sku, 0, f(h), f(w), f(ln), f(wt))
            wd = lane_width(unit, float(q), lv, params) if unit.has_dims else None
            out[lid] = out.get(lid, 0.0) + (wd if wd is not None else lv.width)
    return out


def handling_issues(db: Session, branch_id: int, warehouse_id: Optional[int]) -> dict:
    """SKUs com saldo guardados contra o acondicionamento: "exige bin" num nível direto na estrutura e "só direto"
    fora dos níveis diretos. {"bin_on_direct": [sku], "direct_off": [sku]}."""
    from models import Product, StockItem, StorageLocation
    from services.addressing import scope_filter

    levels, _n = direct_levels(db, branch_id, warehouse_id)
    dlocs = {lid for lv in levels for lid, _a in lv.locs}
    bad_bin, bad_direct = set(), set()
    stmt = (select(StockItem.location_id, Product.sku, Product.handling)
            .join(StorageLocation, StorageLocation.id == StockItem.location_id)
            .join(Product, Product.id == StockItem.product_id)
            .where(StockItem.quantity > 0, Product.handling.in_(("bin", "direct"))))
    for lid, sku, hd in db.execute(scope_filter(stmt, branch_id, warehouse_id)):
        if hd == "bin" and lid in dlocs:
            bad_bin.add(sku)
        elif hd == "direct" and lid not in dlocs:
            bad_direct.add(sku)
    return {"bin_on_direct": sorted(bad_bin), "direct_off": sorted(bad_direct)}
