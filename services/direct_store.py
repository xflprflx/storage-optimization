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
    space: Optional[tuple] = None  # (frente, profundidade, vão) do desenho: o espaço do endereço ou, no livre, a faixa
    front: Optional[float] = None  # frente útil do nível de destino
    branch_id: Optional[int] = None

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
    from services.structure_service import front_of, vaos_of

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
        structs[(canon(link.aisle), canon(link.bay))] = (link, st)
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
        link, st = structs.get(k, (None, None))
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
            v = vaos_of(link, st)
            h = v[i] if i < len(v) else (v[-1] if v else None)
        if not h:
            no_struct.append(join_parts((sl.aisle, sl.bay, sl.level)))
            continue
        out.append(DLevel((branch_id, warehouse_id, sl.aisle, sl.bay, sl.level), sl.id, front_of(link, st),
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
        p.space = (round(w if lv.free else lv.slot, 1), lv.depth, lv.height)
        p.front, p.branch_id = lv.width, lv.key[0]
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


# --------------------------------------------------------------------------- desenho do arranjo
def direct_spaces(db: Session, location_ids) -> dict[int, DLevel]:
    """Endereço (dos `location_ids`) de um nível direto na estrutura -> o nível (DLevel: frente, profundidade, vão)."""
    from models import ShelfLevel, StorageLocation

    ids = sorted(set(location_ids))
    if not ids or db.scalar(select(ShelfLevel.id).where(ShelfLevel.direct.is_(True)).limit(1)) is None:
        return {}
    scopes = set()
    for i in range(0, len(ids), 900):
        scopes |= set(db.execute(select(StorageLocation.branch_id, StorageLocation.warehouse_id)
                                 .where(StorageLocation.id.in_(ids[i:i + 900]))).all())
    want, out = set(ids), {}
    for b, w in scopes:
        for lv in direct_levels(db, b, w)[0]:  # o nível com todos os endereços dele (o espaço de cada um)
            for lid, _a in lv.locs:
                if lid in want:
                    out[lid] = lv
    return out


def need_width(arranger, lv: DLevel, items: list, branch_id: int) -> tuple[Optional[float], bool]:
    """Faixa da frente (cm) de que o saldo de um endereço precisa: a soma das faixas de cada SKU, o mesmo cálculo do
    planejamento do direto. `items` = [(produto, quantidade)]. Retorna (faixa, não cabe nem na frente toda?); faixa
    None = algum SKU sem medidas ou que não cabe."""
    from services.bin_optimizer import Params
    from services.packaging import unit_of

    prm = Params(fill_limit=1.0, rotation=arranger.rotation, combine=arranger.combine, volume_cap=False)
    mode = arranger._mode(branch_id)
    need, known, too_big = 0.0, True, False
    for p, q in items:
        u = unit_of(p, 0, mode, branch_id)
        w = lane_width(u, float(q), lv, prm) if u.has_dims else None
        if w is None:
            known = False
            too_big = too_big or u.has_dims
        else:
            need += w
    return (need if known else None), too_big


def _view(arranger, items: list, title: str, size: int, branch_id, space: tuple, front: Optional[float]) -> tuple[dict, tuple]:
    """(desenho, espaço desenhado). `front` = a frente toda do nível (espaço livre): usada quando a faixa mínima da
    capacidade não serve ao desenho."""
    pack = arranger.view(0, items, title, size, branch=branch_id, space=space)
    if pack["overflow"] and front and space[0] < front:
        space = (round(front, 1), *space[1:])
        pack = arranger.view(0, items, title, size, branch=branch_id, space=space)
    return pack, space


def direct_card(arranger, lv: DLevel, items: list, address: str, branch_id: int, size: int = 130) -> dict:
    """O endereço de um nível direto como um "cartão de bin": o espaço do endereço (a frente do nível ÷ os endereços do
    nível) × a profundidade × o vão, com o desenho do arranjo. `items` = [(produto, quantidade)]. Ocupação = a faixa
    de que o saldo precisa ÷ a largura do espaço."""
    items = sorted(items, key=lambda it: it[0].sku)
    n = max(1, lv.n_locs or len(lv.locs))
    space = lv.slot  # espaço fixo: todos os endereços do nível com o mesmo espaço; livre: a frente toda
    need, too_big = need_width(arranger, lv, items, branch_id)
    known = need is not None
    over = too_big or (known and need > space + EPS)
    fill = round(need / space * 100, 1) if known and space > 0 and not lv.free else None
    draw = min(need, lv.width) if lv.free and need else space  # livre: o desenho na faixa de que o saldo precisa
    tag = _("Direto na estrutura")
    pack, drawn = _view(arranger, [(p.sku, float(q)) for p, q in items], f"{address} · {tag}", size, branch_id,
                        (round(draw, 1), lv.depth, lv.height), lv.width if lv.free else None)
    return {"tag": tag, "direct": True, "type_id": 0, "seq": None, "fill": fill,
            "level": (_("espaço livre: faixa de {w} cm de {total} cm da frente · {d} cm de profundidade · vão {h} cm",
                        w=f"{round(need, 1):g}" if known else "?", total=f"{lv.width:g}", d=f"{lv.depth:g}",
                        h=f"{lv.height:g}") if lv.free else
                      _("espaço do endereço: {w} cm de frente ({total} cm ÷ {n} endereços do nível) · {d} cm de "
                        "profundidade · vão {h} cm", w=f"{round(space, 1):g}", total=f"{lv.width:g}", n=n,
                        d=f"{lv.depth:g}", h=f"{lv.height:g}")),
            "over": over or bool(pack["overflow"]),
            "items": [{"sku": p.sku, "name": p.name or "", "qty": float(q), "text": pack["texts"].get(p.sku, ""),
                       "limit": None} for p, q in items],
            "svg": pack["svg"], "url": pack["url"], "above": None, "over_max": None,
            "pack": pack, "need": need, "space": drawn}


def direct_cards(db: Session, location_ids, arranger, size: int = 130) -> dict[int, dict]:
    """O cartão (`direct_card`) de cada endereço de nível direto com saldo e sem bins cadastradas, entre os
    `location_ids`."""
    from models import LocationBin, Product, StockItem, StorageLocation

    spaces = direct_spaces(db, location_ids)
    ids = sorted(spaces)
    rows: dict[int, list] = {}
    for i in range(0, len(ids), 900):
        ch = ids[i:i + 900]
        binned = set(db.scalars(select(LocationBin.location_id).where(LocationBin.location_id.in_(ch)).distinct()))
        for lid, addr, br, q, p in db.execute(
                select(StorageLocation.id, StorageLocation.address, StorageLocation.branch_id, StockItem.quantity, Product)
                .join(StockItem, StockItem.location_id == StorageLocation.id)
                .join(Product, Product.id == StockItem.product_id)
                .where(StorageLocation.id.in_(ch), StockItem.quantity > 0)):
            if lid not in binned:
                rows.setdefault(lid, [addr, br, []])[2].append((p, q))
    return {lid: direct_card(arranger, spaces[lid], items, addr, br, size) for lid, (addr, br, items) in rows.items()}


def plan_view(arranger, p: DirectPlan, size: int = 46) -> Optional[dict]:
    """O desenho do SKU no endereço planejado (`plan_direct`): o saldo de hoje e, se o plano é maior que ele, a reserva."""
    if p.space is None or p.qty <= 0:
        return None
    here = min(p.qty, sum(q for q in p.current.values() if q > 0))
    free = p.level_width is not None and p.front is not None and p.level_width >= round(p.front, 1)
    return _view(arranger, [(p.sku, here, p.qty - here)], f"{p.dst_address} · {_('Direto na estrutura')}", size,
                 p.branch_id, p.space, p.front if free else None)[0]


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
