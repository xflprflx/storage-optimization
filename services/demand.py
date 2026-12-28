"""
Demanda da filial: o que o histórico de pedidos (PickHistory) diz de cada SKU, numa tela só.

- **ABC por unidades**: A = os SKUs que somam 80% das unidades que saíram, B = até 95%, C = o resto (volume);
- **PQR por frequência**: o mesmo corte pelas linhas de pedido (em quantos pedidos o SKU aparece): P, Q e R. É a
  mesma curva PQR do Relatório de SKUs, do Raio-X e do 3D;
- **matriz ABC × PQR**: SKUs, % das unidades e % das linhas em cada cruzamento;
- por SKU: unidades por linha, saída por dia, saldo, cobertura do saldo (dias) e reposições por mês (do min ao max, a
  mesma conta do Plano de ocupação).

O histórico pela coluna Saída tem um número só por SKU: não separa unidades de linhas, então sai só a ABC. A saída por
dia precisa do período: o das datas dos pedidos ou, sem datas, os dias informados na tela (sem eles, fica vazia).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from sqlalchemy import bindparam, func, or_, select
from sqlalchemy.orm import Session

from services.demand_rate import rates
from services.i18n import _
from services.plan_params import mean_args, saved, saved_days
from services.slotting import ABC, PQR, classify_abc, popularity

CURVE_POINTS = 200  # pontos do desenho da curva (a tabela tem todos os SKUs)


@dataclass
class Row:
    sku: str
    name: str
    product_id: Optional[int]
    units: float
    lines: Optional[int]  # None = histórico pela coluna Saída (sem linhas de pedido)
    abc: str
    pqr: str
    units_pct: float
    units_cum: float
    lines_pct: Optional[float] = None
    lines_cum: Optional[float] = None
    daily: Optional[float] = None  # unidades por dia
    stock: float = 0.0
    coverage: Optional[float] = None  # dias que o saldo dura (0 = sem saldo)
    per_month: Optional[float] = None  # reposições por mês, do min ao max level

    @property
    def per_line(self) -> Optional[float]:
        return self.units / self.lines if self.lines else None


def classes(data: dict) -> dict[str, tuple[str, str]]:
    """SKU com saída -> (ABC por unidades, PQR por frequência); PQR vazia no histórico pela coluna Saída."""
    abc = classify_abc(popularity(data, "units"))
    lines = popularity(data, "lines") if data.get("kind") != "column" else {}
    pqr = classify_abc(lines, PQR)
    return {s: (c, pqr.get(s, "")) for s, c in abc.items()}


def curve_filter(filters: dict) -> tuple[str, str, bool]:
    """(classes ABC, classes PQR, inclui os sem saída) escolhidos no escopo; vazio = sem filtro."""
    abc, pqr = str(filters.get("abc") or "").upper(), str(filters.get("pqr") or "").upper()
    return ("".join(c for c in ABC if c in abc), "".join(c for c in PQR if c in pqr),
            str(filters.get("idle") or "") in ("1", "on", "true"))


def curve_condition(db: Session, filters: dict):
    """Condição SQL sobre Product das curvas do escopo (None = sem filtro): as classes ABC e PQR marcadas (as duas curvas
    juntas = o cruzamento) e, com `idle`, também os produtos sem saída no histórico. As classes são as da filial inteira,
    as mesmas da tela Demanda, sem depender dos outros filtros do escopo."""
    from models import PickHistory, Product

    abc, pqr, idle = curve_filter(filters)
    if not (abc or pqr or idle):
        return None
    bid = str(filters.get("branch_id") or "")
    if not bid.isdigit():
        raise ValueError(_("Curvas ABC e PQR: escolha a filial."))
    data = db.scalar(select(PickHistory.data).where(PickHistory.branch_id == int(bid))) or {}
    cls = classes(data)
    if not cls:
        raise ValueError(_("Curvas ABC e PQR: a filial não tem histórico de pedidos. Importe o histórico ou limpe esse filtro."))
    if pqr and data.get("kind") == "column":
        raise ValueError(_("Curva PQR: o histórico desta filial veio pela coluna Saída, sem as linhas de pedido. Use só a ABC ou importe os pedidos."))
    ids = {}
    skus = list(cls)
    for i in range(0, len(skus), 900):
        ids.update((s, pid) for pid, s in db.execute(select(Product.id, Product.sku).where(Product.sku.in_(skus[i:i + 900]))))

    def among(pids):  # os ids vão escritos no SQL: a lista pode passar do limite de parâmetros do banco
        return Product.id.in_(bindparam(None, sorted(pids), expanding=True, literal_execute=True, unique=True))

    conds = []
    if abc or pqr:
        conds.append(among(pid for s, pid in ids.items()
                           if (not abc or cls[s][0] in abc) and (not pqr or (cls[s][1] and cls[s][1] in pqr))))
    if idle:
        conds.append(~among(ids.values()))
    return or_(*conds)


def _shares(pop: dict[str, float]) -> dict[str, tuple[float, float]]:
    """SKU -> (% do total, % acumulado), na mesma ordem de `classify_abc`."""
    total = sum(pop.values()) or 1.0
    out, acc = {}, 0.0
    for s, v in sorted(pop.items(), key=lambda kv: -kv[1]):
        acc += v
        out[s] = (v * 100.0 / total, acc * 100.0 / total)
    return out


def curve(pop: dict[str, float]) -> list[list[float]]:
    """Pontos [% dos SKUs, % acumulado] da curva, do que mais sai para o que menos sai, a partir de [0, 0]."""
    acc = [c for _p, c in _shares(pop).values()]
    n = len(acc)
    if not n:
        return []
    step = max(1, -(-n // CURVE_POINTS))
    idx = sorted(set(range(0, n, step)) | {n - 1})
    return [[0.0, 0.0]] + [[round((i + 1) * 100.0 / n, 2), round(acc[i], 2)] for i in idx]


def period_days(data: dict, informed: Optional[int]) -> Optional[int]:
    """Dias do histórico: pelas datas dos pedidos; sem datas, os informados (None = não dá para saber)."""
    from services.occupancy_plan import history_days

    if data.get("dates"):
        return history_days(data)
    return informed if informed and informed > 0 else None


def branches_with(db: Session, sku: str) -> list:
    """As filiais com saída do SKU no histórico de pedidos."""
    from models import Branch, PickHistory

    ids = [bid for bid, skus in db.execute(select(PickHistory.branch_id, PickHistory.data["skus"])) if sku in (skus or {})]
    return list(db.scalars(select(Branch).where(Branch.id.in_(ids)).order_by(Branch.code)))


def build(db: Session, branch_id: int, days: Optional[int] = None) -> Optional[dict]:
    """A demanda da filial (None = sem histórico de pedidos), com a média da saída por dia salva para ela."""
    from models import Branch, PickHistory, Product, StockItem, StockPolicy, StorageLocation
    from services.occupancy_plan import PlanRow

    h = db.scalar(select(PickHistory).where(PickHistory.branch_id == branch_id))
    data = (h.data or {}) if h is not None else {}
    units = popularity(data, "units")
    if not units:
        return None
    by_lines = data.get("kind") != "column"
    lines = popularity(data, "lines") if by_lines else {}
    cls = classes(data)
    u_sh, l_sh = _shares(units), _shares(lines)
    branch = db.scalar(select(Branch).where(Branch.id == branch_id))
    ndays = period_days(data, days or saved_days(branch))
    mean = mean_args(saved(branch))
    flow = h.flow if ndays else None
    rate = rates(data, flow, ndays, **mean) if ndays else {}  # a mesma média do Plano de ocupação

    prods: dict[str, tuple[int, str]] = {}
    skus = list(units)
    for i in range(0, len(skus), 900):
        for pid, sku, name in db.execute(select(Product.id, Product.sku, Product.name)
                                         .where(Product.sku.in_(skus[i:i + 900]))):
            prods[sku] = (pid, name)
    stock = {pid: float(q) for pid, q in db.execute(
        select(StockItem.product_id, func.sum(StockItem.quantity))
        .join(StorageLocation, StorageLocation.id == StockItem.location_id)
        .where(StorageLocation.branch_id == branch_id, StockItem.quantity > 0).group_by(StockItem.product_id))}
    levels = {pid: (mn, mx) for pid, mn, mx in db.execute(
        select(StockPolicy.product_id, StockPolicy.min_level, StockPolicy.max_level)
        .where(StockPolicy.branch_id == branch_id))}

    rows = []
    for sku in u_sh:
        pid, name = prods.get(sku, (None, ""))
        mn, mx = levels.get(pid, (None, None))
        daily = rate[sku].daily if sku in rate else None
        calc = PlanRow(product_id=pid or 0, sku=sku, name=name, daily=daily, min_level=float(mn) if mn else None)
        st = round(stock.get(pid, 0.0), 4)
        rows.append(Row(
            sku=sku, name=name, product_id=pid, units=units[sku], lines=int(lines[sku]) if sku in lines else None,
            abc=cls[sku][0], pqr=cls[sku][1], units_pct=u_sh[sku][0], units_cum=u_sh[sku][1],
            lines_pct=l_sh[sku][0] if sku in l_sh else None, lines_cum=l_sh[sku][1] if sku in l_sh else None,
            daily=daily, stock=st, coverage=round(st / daily, 1) if daily and pid else None, per_month=calc.per_month(float(mx) if mx else None)))

    n_orders = int(data.get("orders") or 0)
    n_lines = int(sum(lines.values()))
    n_units = sum(units.values())
    moved = {r.product_id for r in rows}
    return {
        "filename": h.filename, "updated": h.updated_at, "dates": data.get("dates"), "days": ndays, "by_lines": by_lines,
        "adjusted": flow is not None and mean["adjusted"], "mean": mean, "rows": rows, "matrix": matrix(rows) if by_lines else None,
        "abc": totals(rows, "abc", ABC), "pqr": totals(rows, "pqr", PQR) if by_lines else None,
        "curves": {"units": curve(units), "lines": curve(lines)},
        "skus": len(rows), "orders": n_orders, "lines": n_lines, "units": n_units,
        "lines_per_order": n_lines / n_orders if n_orders else None,
        "units_per_line": n_units / n_lines if n_lines else None,
        "orders_day": n_orders / ndays if ndays and n_orders else None, "units_day": n_units / ndays if ndays else None,
        "no_product": sum(1 for r in rows if r.product_id is None),
        "dead": sum(1 for pid in stock if pid not in moved),
    }


def _cell(rows: list[Row]) -> dict:
    return {"n": len(rows), "units": sum(r.units_pct for r in rows), "lines": sum(r.lines_pct or 0.0 for r in rows)}


def totals(rows: list[Row], attr: str, classes: str) -> dict[str, dict]:
    """Classe -> SKUs, % das unidades e % das linhas."""
    return {c: _cell([r for r in rows if getattr(r, attr) == c]) for c in classes}


def matrix(rows: list[Row]) -> dict[str, dict[str, dict]]:
    """ABC (linhas) × PQR (colunas)."""
    return {a: {p: _cell([r for r in rows if r.abc == a and r.pqr == p]) for p in PQR} for a in ABC}


SORTS = {
    "sku": lambda r: r.sku, "name": lambda r: r.name.lower() or None, "abc": lambda r: r.abc, "pqr": lambda r: r.pqr or None,
    "units": lambda r: r.units, "lines": lambda r: r.lines, "per_line": lambda r: r.per_line, "daily": lambda r: r.daily,
    "stock": lambda r: r.stock, "coverage": lambda r: r.coverage, "per_month": lambda r: r.per_month,
}


def select_rows(rows: list[Row], q: str = "", abc: str = "", pqr: str = "", sort: str = "units",
                desc: bool = True) -> list[Row]:
    """Filtra (todas as palavras de `q` no SKU ou no nome, sem acento nem maiúsculas) e ordena; vazios no fim."""
    from database import fold_text

    words = fold_text(q).split()
    out = [r for r in rows if (not abc or r.abc == abc) and (not pqr or r.pqr == pqr)
           and all(w in fold_text(f"{r.sku} {r.name}") for w in words)]
    key = SORTS[sort]
    full = [r for r in out if key(r) is not None]
    return sorted(full, key=key, reverse=desc) + [r for r in out if key(r) is None]
