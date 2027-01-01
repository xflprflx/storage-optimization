"""
Mapa de calor do 3D da filial: a movimentação de cada endereço e de cada estante, pelo histórico de pedidos.

O histórico (PickHistory) diz quanto cada SKU saiu, não de qual endereço. A movimentação do SKU vai para os endereços
dele na filial na proporção do saldo de cada um; sem saldo em nenhum, em partes iguais entre os endereços a que está
atribuído (saldo zero). Duas medidas: linhas de pedido (quantas vezes se vai ao endereço) e unidades. O histórico pela
coluna Saída só tem unidades.

A escala de cores vai até o endereço (e a estante) de maior movimentação do armazém. Na filial fictícia, ela é a da
filial real no momento da cópia: a mesma cor vale o mesmo número nas duas telas.
"""
from __future__ import annotations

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


def _spread(db: Session, branch_id: int, moves: dict[str, Pair]) -> tuple[dict[tuple, Pair], Pair]:
    """({(armazém, corredor, estante, endereço): movimentação}, a dos SKUs sem endereço na filial)."""
    from models import Product, StockItem

    L = StorageLocation
    held: dict[str, list] = {}
    for sku, q, *loc in db.execute(
            select(Product.sku, StockItem.quantity, L.warehouse_id, L.aisle, L.bay, L.address)
            .join(StockItem, StockItem.product_id == Product.id).join(L, L.id == StockItem.location_id)
            .where(L.branch_id == branch_id, StockItem.quantity >= 0)):
        if sku in moves:
            held.setdefault(sku, []).append((tuple(loc), float(q)))
    by: dict[tuple, Pair] = {}
    lost: Pair = [0.0, 0.0]
    for sku, (n, u) in moves.items():
        rows = held.get(sku)
        if not rows:
            lost = [lost[0] + n, lost[1] + u]
            continue
        total = sum(q for _loc, q in rows)
        for loc, q in rows:
            part = q / total if total > 0 else 1.0 / len(rows)
            if part:
                _add(by, loc, [n * part, u * part])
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


def scales(db: Session, branch_id: int) -> dict[Optional[int], dict]:
    """A escala de cada armazém da filial ({armazém: {"address", "bay"}}), guardada ao criar a filial fictícia."""
    by, _lost = _spread(db, branch_id, _history(db, branch_id)[1])
    out = {}
    for wid in {k[0] for k in by}:
        addr, bays = _scope(by, wid)
        out[wid] = {"address": _top(addr), "bay": _top(bays)}
    return out


def heat(db: Session, branch_id: int, warehouse_id: Optional[int], modules: list[dict],
         ref: Optional[dict] = None) -> dict:
    """O mapa de calor do armazém para o 3D, ou {"error": motivo}. `modules`: as estantes desenhadas (com "code").
    `ref`: as escalas da filial real (`scales`), na filial fictícia."""
    from models import Branch
    from services.demand import period_days
    from services.plan_params import saved_days
    from services.slotting import history_periods

    data, moves = _history(db, branch_id)
    if not moves:
        return {"error": _("A filial não tem histórico de pedidos. Importe o histórico para ver o mapa de calor.")}
    by, lost = _spread(db, branch_id, moves)
    addr, bays = _scope(by, warehouse_id)
    if not addr:
        return {"error": _("Nenhum SKU com saída no histórico está em um endereço deste armazém.")}
    top = (ref or {}).get(warehouse_id)
    return {
        "by": {a: [round(x, 2) for x in v] for a, v in addr.items()},
        "mods": [[round(x, 2) for x in bays.get(bay_key(m["code"]), (0.0, 0.0))] for m in modules],
        "max": top or {"address": _top(addr), "bay": _top(bays)},
        "shared": top is not None,
        "lines": data.get("kind") != "column",
        "periods": history_periods(data),
        "days": period_days(data, saved_days(db.get(Branch, branch_id))),
        "lost": [round(x, 2) for x in lost],
    }
