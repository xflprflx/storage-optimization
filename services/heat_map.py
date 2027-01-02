"""
Mapa de calor do 3D da filial: a movimentação de cada endereço e de cada estante, pelo histórico de pedidos.

O histórico (PickHistory) diz quanto cada SKU saiu, não de qual endereço. A movimentação do SKU vai para os endereços
dele na filial na proporção do saldo de cada um; sem saldo em nenhum, em partes iguais entre os endereços a que está
atribuído (saldo zero). Duas medidas: linhas de pedido (quantas vezes se vai ao endereço) e unidades. O histórico pela
coluna Saída só tem unidades.

Com um período escolhido, contam só os pedidos dos dias dele, pelas saídas por dia (PickHistory.flow): unidades e, nos
históricos importados depois que elas passaram a ser guardadas, linhas de pedido. As posições são sempre as de hoje.

A escala de cores vai até o endereço (e a estante) de maior movimentação do armazém no período. Na filial fictícia, ela
é a da filial real no momento da cópia (`places`): a mesma cor vale o mesmo número nas duas telas.
"""
from __future__ import annotations

from datetime import date
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from models import StorageLocation
from services.i18n import _

Pair = list[float]  # [linhas de pedido, unidades]


def _add(acc: dict, key, v: Pair) -> None:
    e = acc.setdefault(key, [0.0, 0.0])
    e[0] += v[0]
    e[1] += v[1]


def _history(db: Session, branch_id: int) -> tuple[dict, dict[str, Pair]]:
    """(dados do histórico, {SKU: [linhas, unidades]}); linhas = 0 no histórico pela coluna Saída."""
    from models import PickHistory
    from services.slotting import popularity

    data = db.scalar(select(PickHistory.data).where(PickHistory.branch_id == branch_id)) or {}
    units = popularity(data, "units")
    lines = popularity(data, "lines") if data.get("kind") != "column" else {}
    return data, {s: [lines.get(s, 0.0), units.get(s, 0.0)] for s in {**units, **lines}}


def places(db: Session, branch_id: int) -> dict[str, list]:
    """Onde está cada SKU com saída no histórico: {SKU: [((armazém, corredor, estante, endereço), parte da saída)]}."""
    from models import Product, StockItem

    moves = _history(db, branch_id)[1]
    L = StorageLocation
    held: dict[str, list] = {}
    for sku, q, *loc in db.execute(
            select(Product.sku, StockItem.quantity, L.warehouse_id, L.aisle, L.bay, L.address)
            .join(StockItem, StockItem.product_id == Product.id).join(L, L.id == StockItem.location_id)
            .where(L.branch_id == branch_id, StockItem.quantity >= 0)):
        if sku in moves:
            held.setdefault(sku, []).append((tuple(loc), float(q)))
    out = {}
    for sku, rows in held.items():
        total = sum(q for _loc, q in rows)
        out[sku] = [(loc, q / total if total > 0 else 1.0 / len(rows)) for loc, q in rows if q or not total]
    return out


def _spread(where: dict[str, list], moves: dict[str, Pair]) -> tuple[dict[tuple, Pair], Pair]:
    """({(armazém, corredor, estante, endereço): movimentação}, a dos SKUs sem endereço na filial)."""
    by: dict[tuple, Pair] = {}
    lost: Pair = [0.0, 0.0]
    for sku, (n, u) in moves.items():
        for loc, part in where.get(sku, ()):
            _add(by, loc, [n * part, u * part])
        if sku not in where:
            lost = [lost[0] + n, lost[1] + u]
    return by, lost


def _scope(by: dict[tuple, Pair], warehouse_id: Optional[int]) -> tuple[dict[str, Pair], dict[str, Pair]]:
    """(por endereço, por estante) do armazém. A chave da estante é a de `bay_key`."""
    addr: dict[str, Pair] = {}
    bays: dict[str, Pair] = {}
    for (wid, aisle, bay, address), v in by.items():
        if wid == warehouse_id:
            _add(addr, address, v)
            _add(bays, bay_key(f"{aisle or ''}-{bay or ''}"), v)
    return addr, bays


def bay_key(code: str) -> str:
    """"corredor-estante", como o "code" dos módulos do 3D, para comparar."""
    from services.app_settings import canon

    return canon(code)


def _top(rows: dict[str, Pair]) -> Pair:
    return [round(max((v[k] for v in rows.values()), default=0.0), 2) for k in (0, 1)]


def period_error(data: dict, has_flow: bool) -> str:
    """Por que não dá para escolher um período neste histórico; "" = dá."""
    if data.get("kind") == "column" or not data.get("dates"):
        return _("O histórico não tem a data dos pedidos: não dá para escolher um período.")
    if not has_flow:
        return _("O histórico salvo é de antes das saídas por dia. Importe o período completo de novo, com substituir, para "
                 "escolher um período no mapa de calor.")
    return ""


def _cut(data: dict, flow: dict, period: tuple[date, date]) -> tuple[dict[str, Pair], bool, int, list]:
    """(saídas por SKU no período, tem as linhas de pedido?, dias com histórico nele, trechos cobertos)."""
    from services.demand_rate import covered_days, has_lines
    from services.slotting import history_periods

    a, b = period[0].toordinal(), period[1].toordinal()
    lines = has_lines(flow)
    moves: dict[str, Pair] = {}
    for sku, entries in flow.items():
        for n, u, _m, *k in entries:
            if a <= n <= b:
                _add(moves, sku, [float(k[0]) if lines else 0.0, float(u)])
    lo, hi = period[0].isoformat(), period[1].isoformat()
    parts = [[max(p[0], lo), min(p[1], hi)] for p in history_periods(data) if p[0] <= hi and p[1] >= lo]
    return moves, lines, sum(1 for n in covered_days(data) if a <= n <= b), parts


def heat(db: Session, branch_id: int, warehouse_id: Optional[int], ref: Optional[dict] = None,
         period: Optional[tuple[date, date]] = None) -> dict:
    """O mapa de calor do armazém para o 3D, ou {"error": motivo}. `ref`: as posições da filial real (`places`), que dão a
    escala na filial fictícia. `period`: (primeiro dia, último dia); None = toda a base."""
    from models import Branch, PickHistory
    from services.demand import period_days
    from services.plan_params import saved_days
    from services.slotting import history_periods

    data, moves = _history(db, branch_id)
    if not moves:
        return {"error": _("A filial não tem histórico de pedidos. Importe o histórico para ver o mapa de calor.")}
    where = places(db, branch_id)
    if not any(loc[0] == warehouse_id for rows in where.values() for loc, _part in rows):
        return {"error": _("Nenhum SKU com saída no histórico está em um endereço deste armazém.")}
    has_flow = db.scalar(select(PickHistory.id).where(PickHistory.branch_id == branch_id, PickHistory.flow.is_not(None))) is not None
    why = period_error(data, has_flow)
    lines, periods = data.get("kind") != "column", history_periods(data)
    days = period_days(data, saved_days(db.get(Branch, branch_id)))
    undated: Pair = [0.0, 0.0]
    if period is not None:
        if why:
            return {"error": why}
        flow = db.scalar(select(PickHistory.flow).where(PickHistory.branch_id == branch_id))
        whole = moves
        moves, lines, days, periods = _cut(data, flow, period)
        for sku, v in whole.items():  # pedidos sem data: estão em toda a base e em nenhum período
            entries = flow.get(sku) or []
            _add({0: undated}, 0, [v[0] - sum(e[3] for e in entries) if lines else 0.0, v[1] - sum(e[1] for e in entries)])
    by, lost = _spread(where, moves)
    addr, bays = _scope(by, warehouse_id)
    top_addr, top_bays = (addr, bays) if ref is None else _scope(_spread(ref, moves)[0], warehouse_id)
    return {
        "by": {a: [round(x, 2) for x in v] for a, v in addr.items()},
        "bays": {k: [round(x, 2) for x in v] for k, v in bays.items()},
        "max": {"address": _top(top_addr), "bay": _top(top_bays)},
        "shared": ref is not None,
        "lines": lines,
        "periods": periods,
        "days": days,
        "lost": [round(x, 2) for x in lost],
        "undated": [max(0.0, round(x, 2)) for x in undated],
        "range": {"error": why} if why else {"from": data["dates"][0][:10], "to": data["dates"][1][:10]},
    }
