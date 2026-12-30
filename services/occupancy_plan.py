"""Plano de ocupação X%: o max level de cada SKU para que as bins que ele ocupa hoje fiquem com X% do volume.

Para que serve: eliminar a ociosidade volumétrica (bins com espaço sobrando), subir o max level para a filial receber
lotes maiores — menos reposições a partir do CD que a abastece, menos separação lá e menos frete.

O max level é da filial inteira: o filtro escolhe os SKUs do plano (os que têm bin nos endereços do escopo), mas o saldo,
as bins e a capacidade de cada um contam em todos os endereços da filial.

Como calcula, por SKU:
- as bins do SKU são as do conteúdo por bin (BinContent: o informado ou o presumido pela distribuição do saldo);
- a capacidade de uma bin para o SKU é a mesma da otimização (medidas, rotação, peso, unitização da filial) com o
  enchimento máximo = X%; na bin aberta em cima, a carga sobe até o máximo acima da borda do tipo ou até o vão do nível do
  endereço, o que for menor; numa bin com mais de um SKU, cada um fica com a parte proporcional ao volume que ocupa hoje;
- novo max level = a soma das capacidades (arredondado para embalagens inteiras, se pedido), nunca abaixo do saldo; com
  "só aumentar", nunca abaixo do max level atual;
- o max level nunca é gravado abaixo do min level: se o espaço não chega ao min, o SKU aparece como conflito, sem
  sugestão, e não é gravado. Com o saldo acima do que cabe, o max é o saldo, com aviso;
- com a cobertura máxima (dias) informada, o max level também não passa da saída por dia × dias (`cover_limit`): vale o
  menor entre o espaço e a demanda. O limite cede ao min level, a uma embalagem inteira, ao saldo e, com "só aumentar",
  ao max level atual. SKU sem saída no histórico fica só pelo espaço;
- SKU cujo tipo de material na filial não permite aumentar o max level (cadastro Tipos de material, ex.: obsoletos) nunca passa do
  max level atual, nem para cobrir o saldo; sem max level atual, fica fora do plano;
- a saída por dia vem de services/demand_rate.py: média ajustada (demanda recente, picos e itens novos) ou simples;
- com o histórico de saídas da filial: cobertura (dias) e reposições por mês antes e depois — reposição = repor do min
  ao max (lote = max − min; sem min, o max).
"""
from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from services.demand_rate import HALF_LIFE, PEAK_TIMES, Rate, rates
from services.i18n import N_, _, fmt_num

TRUST = {"high": N_("alta"), "mid": N_("média"), "low": N_("baixa")}  # confiança da média da saída por dia


@dataclass
class PlanRow:
    product_id: int
    sku: str
    name: str
    addresses: list = field(default_factory=list)
    bins: int = 0
    capacity: int = 0  # unidades que cabem nas bins do SKU a X%
    stock: float = 0.0
    min_level: Optional[float] = None
    max_level: Optional[float] = None
    new_max: Optional[float] = None
    fill_now: Optional[float] = None  # % do volume das bins ocupado pelo saldo
    fill_max_now: Optional[float] = None  # % com o max level atual
    fill_new: Optional[float] = None  # % com o novo max level
    daily: Optional[float] = None  # unidades por dia (histórico)
    rate: Optional[Rate] = None  # como a saída por dia foi calculada
    note: str = ""
    pack: int = 0
    space_max: Optional[int] = None  # o que o espaço permite (em embalagens inteiras, se pedido)
    cover_max: Optional[int] = None  # unidades que saem na cobertura máxima, só quando fica abaixo do espaço
    limited: bool = False  # o limite pela cobertura reduziu o max level sugerido
    rule: str = ""  # a regra que definiu o max level sugerido (cobertura máxima ou tipo de material)
    blocked: bool = False  # o tipo de material impediu o aumento do max level
    conflict: bool = False  # não há max level válido (abaixo do min level): sem sugestão, nada é gravado
    outside: float = 0.0  # parte do saldo em endereços fora do filtro

    @property
    def delta(self) -> Optional[float]:
        if self.new_max is None:
            return None
        return self.new_max - (self.max_level or 0)

    def coverage(self, level) -> Optional[float]:
        return round(level / self.daily, 1) if level and self.daily else None

    def per_month(self, level) -> Optional[float]:
        if not level or not self.daily:
            return None
        lot = level - (self.min_level or 0) if self.min_level and level > self.min_level else level
        return round(self.daily * 30.0 / lot, 2) if lot > 0 else None


def _vol(p) -> float:
    return float(p.height) * float(p.width) * float(p.length) if p.height and p.width and p.length else 0.0


def _bin_vol(bt, vao: Optional[float] = None) -> float:
    from services.branch_insights import _bin_vol as bv

    return bv(bt, vao)


def history_days(data: Optional[dict], default: int = 30) -> int:
    """Dias do período do histórico (pelas datas dos pedidos); sem datas, o informado. Com arquivos somados que deixam
    um intervalo entre eles, o intervalo não conta."""
    from datetime import date

    from services.slotting import history_periods

    ps = history_periods(data)
    if ps:
        try:
            return max(1, sum((date.fromisoformat(str(b)[:10]) - date.fromisoformat(str(a)[:10])).days + 1 for a, b in ps))
        except ValueError:
            pass
    return max(1, int(default or 30))


def cover_limit(daily: float, cover_days: float, min_level: Optional[float] = None,
                pack: int = 0) -> tuple[int, int, str]:
    """Unidades que saem em `cover_days` dias, o max level com esse limite e a regra que o definiu: "days", "pack" (os
    dias não chegam a uma embalagem) ou "min" (o max não fica abaixo do min level). Com `pack`, o max level vai em
    embalagens inteiras."""
    k = pack if pack > 1 else 1
    units = int(math.floor(daily * cover_days + 1e-9))
    limit, rule = (units // k) * k, "days"
    if not limit:
        limit, rule = k, "pack"
    need = int(math.ceil((min_level or 0) / k - 1e-9)) * k
    return (units, need, "min") if need > limit else (units, limit, rule)


def _whole_branch(db: Session, branch_id: int, scope: set, products: Optional[set]) -> list[int]:
    """Os endereços do escopo mais os outros da filial onde está o saldo dos SKUs que têm saldo no escopo."""
    from models import StockItem, StorageLocation

    ids, pids = sorted(scope), set()
    for i in range(0, len(ids), 900):
        pids |= set(db.scalars(select(StockItem.product_id).where(StockItem.location_id.in_(ids[i:i + 900]),
                                                                  StockItem.quantity > 0)))
    look, more = sorted(pids if products is None else pids & products), set()
    for i in range(0, len(look), 900):
        more |= set(db.scalars(select(StockItem.location_id).join(StorageLocation, StorageLocation.id == StockItem.location_id)
                               .where(StorageLocation.branch_id == branch_id, StockItem.product_id.in_(look[i:i + 900]),
                                      StockItem.quantity > 0)))
    return ids + sorted(more - scope)


def build(db: Session, branch_id: int, location_ids: list[int], target: float, only_increase: bool = True,
          round_packs: bool = True, days: int = 30, unit_run: str = "branch",
          cover_days: Optional[float] = None, adjusted: bool = True, half_life: Optional[float] = HALF_LIFE,
          peak_times: Optional[float] = PEAK_TIMES, products: Optional[set[int]] = None) -> dict:
    """O plano de ocupação `target`% (1–100) nos endereços do escopo da filial; `cover_days` = por quantos dias, no
    máximo, o max level deve durar (None = sem limite pela demanda). `adjusted`, `half_life` e `peak_times`: a média da
    saída por dia (services/demand_rate.py). `products`: só estes SKUs entram no plano (None = todos do escopo); os outros
    que dividem as bins com eles continuam contando no espaço."""
    from models import BinContent, BinType, PickHistory, Product, StockItem, StockPolicy, StorageLocation
    from services.bin_content_service import _caps, location_vaos, refresh_contents
    from services.bin_optimizer import Params
    from services.material_service import blocked_materials
    from services.packaging import branch_mode, product_packs, run_mode

    target = max(1.0, min(100.0, float(target)))
    scope = set(location_ids)
    ids = _whole_branch(db, branch_id, scope, products)
    refresh_contents(db, ids)  # o conteúdo por bin (presumido quando não informado) coerente com o saldo
    db.flush()
    types = {t.id: t for t in db.scalars(select(BinType))}
    addr = {}
    contents = []
    for i in range(0, len(ids), 900):
        for c in db.scalars(select(BinContent).where(BinContent.location_id.in_(ids[i:i + 900]), BinContent.quantity > 0)):
            contents.append(c)
        for lid, a in db.execute(select(StorageLocation.id, StorageLocation.address).where(StorageLocation.id.in_(ids[i:i + 900]))):
            addr[lid] = a
    inside = {c.product_id for c in contents if c.location_id in scope}  # os SKUs do plano
    pids = sorted({c.product_id for c in contents})
    prods = {}
    for i in range(0, len(pids), 900):
        for p in db.scalars(select(Product).where(Product.id.in_(pids[i:i + 900]))):
            prods[p.id] = p
    stock, outside = defaultdict(float), defaultdict(float)
    for i in range(0, len(ids), 900):
        for pid, lid, q in db.execute(select(StockItem.product_id, StockItem.location_id, StockItem.quantity)
                                      .where(StockItem.location_id.in_(ids[i:i + 900]))):
            stock[pid] += float(q)
            if lid not in scope:
                outside[pid] += float(q)
    pols = {p.product_id: p for p in db.scalars(select(StockPolicy).where(StockPolicy.branch_id == branch_id))}
    mode = run_mode(branch_mode(db, branch_id), unit_run)
    prm = Params(fill_limit=target / 100.0)

    # bins físicas (endereço, tipo, nº) e o que está em cada uma: a capacidade é dividida pelo volume ocupado hoje
    phys = defaultdict(list)
    for c in contents:
        phys[(c.location_id, c.bin_type_id, c.seq)].append(c)
    vaos = location_vaos(db, ids)  # vão do nível de cada endereço: até onde sobe a carga das bins abertas em cima
    cap_cache: dict = {}
    rows: dict[int, PlanRow] = {}
    bin_vol = defaultdict(float)
    for (lid, tid, _seq), items in phys.items():
        bt = types.get(tid)
        vols = {c.product_id: _vol(prods[c.product_id]) * float(c.quantity) for c in items if c.product_id in prods}
        tv = sum(vols.values())
        for c in items:
            p = prods.get(c.product_id)
            if p is None or p.id not in inside or (products is not None and p.id not in products):
                continue
            r = rows.get(p.id)
            if r is None:
                r = rows[p.id] = PlanRow(p.id, p.sku, p.name)
            if lid in addr and addr[lid] not in r.addresses:
                r.addresses.append(addr[lid])
            share = (vols.get(p.id, 0.0) / tv) if tv else 1.0 / len(items)
            r.bins += 1
            if bt is None:
                continue
            vao = vaos.get(lid)
            key = (p.id, tid, vao)
            if key not in cap_cache:
                cap_cache[key] = _caps(p, bt, prm, (mode, branch_id, vao)) or 0
            r.capacity += int(math.floor(cap_cache[key] * share + 1e-9))
            bin_vol[p.id] += _bin_vol(bt, vao) * share
    # histórico: unidades por dia
    h = db.scalar(select(PickHistory).where(PickHistory.branch_id == branch_id))
    hd = (h.data or {}) if h is not None else {}
    ndays = history_days(hd, days)
    flow = h.flow if h is not None else None
    daily = rates(hd, flow, ndays, half_life, peak_times, adjusted)

    no_increase = blocked_materials(db)
    out_rows = []
    for pid, r in rows.items():
        p = prods[pid]
        pol = pols.get(pid)
        r.stock, r.outside = round(stock.get(pid, 0.0), 4), round(outside.get(pid, 0.0), 4)
        r.min_level = float(pol.min_level) if pol is not None and pol.min_level is not None else None
        r.max_level = float(pol.max_level) if pol is not None and pol.max_level is not None else None
        r.rate = daily.get(p.sku)
        r.daily = r.rate.daily if r.rate else None
        uv, bv = _vol(p), bin_vol.get(pid, 0.0)
        pct = (lambda q: round(q * uv * 100.0 / bv, 1) if uv and bv and q is not None else None)  # noqa: E731
        r.fill_now, r.fill_max_now = pct(r.stock), pct(r.max_level)
        if not uv:
            r.note = _("SKU sem medidas: fica de fora.")
            out_rows.append(r)
            continue
        if not r.capacity:
            r.note = _("Não cabe nas bins atuais com {p}%: confira medidas ou troque a bin.", p=f"{target:g}")
            out_rows.append(r)
            continue
        material = (pol.material_type if pol is not None else "") or p.material_type or ""  # o da filial ou o geral
        locked = material.casefold() in no_increase
        if locked and r.max_level is None:
            r.blocked = True
            r.note = _("Sem max level e o tipo de material não permite aumentar: fica de fora.")
            out_rows.append(r)
            continue
        new = r.capacity
        # o lote que o CD manda: a 1ª embalagem habilitada na filial (mesmo com a unitização da armazenagem desligada)
        pk, _alts = product_packs(p, "cases", branch_id)
        if round_packs and pk is not None and pk.qty > 1:
            r.pack = pk.qty
            new = (new // pk.qty) * pk.qty or new  # embalagens inteiras (sem zerar)
        r.space_max = new
        floor_stock = int(math.ceil(r.stock - 1e-9))  # nunca abaixo do saldo
        floor_max = int(math.ceil(r.max_level - 1e-9)) if only_increase and r.max_level else 0
        by_space = max(new, floor_stock, floor_max)
        if cover_days and not r.daily:
            r.rule = _("Sem saída no histórico: só pelo espaço")
        elif cover_days:
            units, limit, why = cover_limit(r.daily, cover_days, r.min_level, r.pack)
            if units < new:
                r.cover_max = units
                new = limit = min(limit, new)
                if max(floor_stock, floor_max) > limit:
                    r.rule = (_("Acima do limite: mantido o max atual (Só aumentar)") if floor_max >= floor_stock
                              else _("Acima do limite: mantido o saldo"))
                elif why == "min":
                    r.rule = _("Acima do limite: mantido o min level")
                elif why == "pack":
                    r.rule = _("Mínimo de uma embalagem ou unidade")
                else:
                    r.rule = _("Limitado pela cobertura")
            else:
                r.rule = _("Limitado pelo espaço")
        new = max(new, floor_stock, floor_max)
        if locked and new > r.max_level:
            r.blocked = True
            r.rule = _("Tipo de material não permite aumentar: mantido o max atual")
            new = int(r.max_level) if r.max_level == int(r.max_level) else r.max_level
        if new < (r.min_level or 0) <= r.capacity and not r.blocked:
            new = int(math.ceil(r.min_level - 1e-9))
            r.rule = _("Embalagens inteiras não chegam ao min level: mantido o min level")
        if new < (r.min_level or 0) and not r.blocked:  # nem com o saldo e o max atual chega ao min level
            r.conflict, r.rule = True, ""
            r.note = _("Conflito: o min level ({a} un.) passa do que cabe nas bins com {p}% ({b} un.). Nada é gravado: "
                       "reduza o min level, dê mais bins ao SKU ou aumente a ocupação desejada.", a=fmt_num(r.min_level),
                       p=f"{target:g}", b=fmt_num(r.space_max))
            out_rows.append(r)
            continue
        r.limited = new < by_space and not r.blocked
        r.new_max = new
        r.fill_new = pct(new)
        if new < max(r.stock, r.min_level or 0):  # só com o tipo de material travado: o max atual continua como está
            r.note = _("Atenção: o max level atual está abaixo do saldo ou do min level, e o tipo de material não permite "
                       "aumentar.")
        elif new == floor_stock > r.space_max:
            r.note = _("Atenção: o saldo ({a} un.) passa do que cabe nas bins com {p}% ({b} un.).", a=fmt_num(r.stock),
                       p=f"{target:g}", b=fmt_num(r.space_max))
        if not r.note and r.max_level and by_space < r.max_level:
            r.note = _("O max level atual não cabe nas bins com {p}%.", p=f"{target:g}")
        out_rows.append(r)
    out_rows.sort(key=lambda r: (-(r.delta or 0), r.sku))

    ok = [r for r in out_rows if r.new_max is not None]

    def tot(f):
        vals = [f(r) for r in ok]
        vals = [v for v in vals if v is not None]
        return round(sum(vals), 2) if vals else None
    hist = [r for r in ok if r.daily]
    vol_tot = sum(bin_vol.get(r.product_id, 0.0) for r in ok)

    def wfill(level_of):
        if not vol_tot:
            return None
        used = sum((level_of(r) or 0) * _vol(prods[r.product_id]) for r in ok)
        return round(used * 100.0 / vol_tot, 1)
    summary = {
        "target": target, "skus": len(out_rows), "planned": len(ok),
        "skipped": len(out_rows) - len(ok), "raised": sum(1 for r in ok if (r.delta or 0) > 0),
        "lowered": sum(1 for r in ok if (r.delta or 0) < 0), "no_max": sum(1 for r in ok if not r.max_level),
        "max_now": tot(lambda r: r.max_level), "max_new": tot(lambda r: r.new_max),
        "fill_stock": wfill(lambda r: r.stock), "fill_max_now": wfill(lambda r: r.max_level),
        "fill_new": wfill(lambda r: r.new_max),
        "history": bool(daily), "days": ndays, "adjusted": adjusted and flow is not None,
        "no_flow": bool(daily) and flow is None, "trust": {k: sum(1 for r in hist if r.rate.trust == k) for k in TRUST}, "new_items": sum(1 for r in hist if r.rate.new_days),
        "peaks": sum(1 for r in hist if r.rate.peaks), "hist_skus": len(hist),
        "repl_now": round(sum(r.per_month(r.max_level) or 0 for r in hist if r.max_level), 1) if hist else None,
        "repl_new": round(sum(r.per_month(r.new_max) or 0 for r in hist), 1) if hist else None,
        "unit_mode": mode, "cover_days": cover_days, "limited": sum(1 for r in ok if r.limited),
        "cover_kept": sum(1 for r in ok if r.cover_max is not None and r.new_max > r.cover_max),
        "conflicts": sum(1 for r in out_rows if r.conflict),
        "blocked": sum(1 for r in out_rows if r.blocked),
        "no_history": sum(1 for r in ok if not r.daily),
    }
    return {"rows": out_rows, "summary": summary}


def apply(db: Session, branch_id: int, plan_rows: list[PlanRow], only: Optional[set] = None) -> int:
    """Grava o novo max level na política de estoque da filial (cria a política quando não há)."""
    from models import StockPolicy

    pols = {p.product_id: p for p in db.scalars(select(StockPolicy).where(StockPolicy.branch_id == branch_id))}
    n = 0
    for r in plan_rows:
        if r.new_max is None or (only is not None and r.product_id not in only):
            continue
        pol = pols.get(r.product_id)
        if pol is None:
            pol = StockPolicy(branch_id=branch_id, product_id=r.product_id)
            db.add(pol)
        if pol.max_level is None or float(pol.max_level) != r.new_max:
            pol.max_level = Decimal(r.new_max)
            n += 1
    db.flush()
    return n


def to_xlsx(plan: dict, title: str) -> bytes:
    from io import BytesIO

    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    wb = Workbook()
    ws = wb.active
    ws.title = _("Plano de ocupação")
    head = [_("SKU"), _("Produto"), _("Endereços"), _("Bins"), _("Saldo"), _("Min level"), _("Max level atual"),
            _("Capacidade a {p}%", p=f"{plan['summary']['target']:g}"), _("Max level sugerido"), _("Variação"),
            _("Ocupação com o saldo (%)"), _("Ocupação com o max atual (%)"), _("Ocupação com o novo max (%)"),
            _("Saída por dia"), _("Cobertura atual (dias)"), _("Cobertura nova (dias)"), _("Reposições/mês atuais"),
            _("Reposições/mês novas"), _("Max pelo espaço"), _("Max pela cobertura"), _("Regra aplicada"),
            _("Observação"), _("Saída por dia pela média simples"), _("Item novo: dias contados"),
            _("Pedidos de pico limitados"), _("Limite por pedido de pico (un.)"), _("Confiança da média"),
            _("Margem da média (%)"), _("Motivo da confiança")]
    ws.append([title])
    ws["A1"].font = Font(bold=True, size=13)
    ws.append(head)
    for c in ws[2]:
        c.font, c.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="0F2A2A")
    for r in plan["rows"]:
        ws.append([r.sku, r.name, ", ".join(r.addresses), r.bins, r.stock, r.min_level, r.max_level, r.capacity,
                   r.new_max, r.delta, r.fill_now, r.fill_max_now, r.fill_new,
                   round(r.daily, 3) if r.daily else None, r.coverage(r.max_level), r.coverage(r.new_max),
                   r.per_month(r.max_level), r.per_month(r.new_max), r.space_max, r.cover_max, r.rule, r.note,
                   round(r.rate.simple, 3) if r.rate else None, r.rate.new_days if r.rate else None,
                   (r.rate.peaks or None) if r.rate else None, (r.rate.peak_limit or None) if r.rate else None,
                   *((_(TRUST[r.rate.trust]), round(r.rate.margin * 100), r.rate.why or None) if r.rate and r.rate.trust else ())])
    for col, w in zip([*"ABCDEFGHIJKLMNOPQRSTUVWXYZ", "AA", "AB", "AC"], (14, 36, 28, 7, 10, 10, 12, 14, 14, 10, 12, 12, 12, 10, 12, 12, 12, 12, 12, 12, 36, 40, 14, 12, 12, 14, 12, 12, 32)):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "B3"
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()
