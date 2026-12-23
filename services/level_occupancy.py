"""Ocupação das bins no nível mínimo ou máximo de estoque, para o "Destacar ocupação" do 3D da filial.

O 3D mostra a ocupação com o saldo de hoje. Aqui o saldo de cada SKU é trocado pelo min/max level da política de
estoque da filial e distribuído pelas bins do endereço com a mesma regra do conteúdo presumido
(bin_content_service.presume_distribution). Nada é gravado.

Onde o nível entra:
  - no endereço padrão do SKU, mesmo sem saldo lá; sem endereço padrão, no único endereço da filial com saldo dele;
  - o saldo que o SKU tem em outros endereços continua como está;
  - SKU sem o nível cadastrado (ou 0), ou sem endereço padrão e com saldo em vários endereços, usa o saldo atual.

Diferente do dimensionamento da otimização, o nível vale mesmo quando é menor que o saldo: a pergunta é "como ficam as
bins com o estoque nesse nível", não "que espaço reservar".
"""
from __future__ import annotations

from decimal import Decimal
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from models import BinType, LocationBin, Product, StockItem, StockPolicy, StorageLocation
from services.addressing import scope_filter

BASES = ("min", "max")


def _chunks(ids, n=900):
    ids = list(ids)
    for i in range(0, len(ids), n):
        yield ids[i:i + n]


def level_stock_3d(db: Session, branch_id: int, warehouse_id: Optional[int], basis: str) -> dict:
    """{"stock": {endereço: saldos no formato do 3D (branch_layout._stock_3d)}, "applied": nº de SKUs que usaram o
    nível, "missing": [SKUs que ficaram com o saldo atual]}. As chaves de "per" são "id do tipo:nº da bin". Só vêm os
    endereços com bins em que algum SKU usa o nível: nos outros vale a ocupação do saldo atual."""
    from services.app_settings import arr_options
    from services.bin_content_service import location_vaos, physical_bins, presume_distribution
    from services.branch_layout import _stock_3d, bin_cap_rows
    from services.layout_service import unit_volume_l
    from services.packaging import branch_mode, run_mode

    if basis not in BASES:
        raise ValueError(basis)
    L = StorageLocation
    locs = {r.id: r for r in db.execute(scope_filter(select(L.id, L.address), branch_id, warehouse_id))}
    bins_of: dict[int, list] = {}
    for ch in _chunks(locs):
        for lid, tid, q, sl in db.execute(select(LocationBin.location_id, LocationBin.bin_type_id, LocationBin.quantity,
                                                 LocationBin.shelf_level_id).where(LocationBin.location_id.in_(ch))):
            bins_of.setdefault(lid, []).append((tid, int(q or 1), sl))
    # saldos da filial inteira: o endereço único de um SKU sem padrão pode estar em outro armazém
    stock: dict[int, dict[int, Decimal]] = {}
    where: dict[int, list[int]] = {}
    for lid, pid, q in db.execute(select(StockItem.location_id, StockItem.product_id, StockItem.quantity)
                                  .join(L, L.id == StockItem.location_id)
                                  .where(L.branch_id == branch_id, StockItem.quantity > 0)):
        stock.setdefault(lid, {})[pid] = q
        where.setdefault(pid, []).append(lid)
    col = StockPolicy.min_level if basis == "min" else StockPolicy.max_level
    changed: set[int] = set()
    applied: set[int] = set()
    for pid, dflt, lvl in db.execute(select(StockPolicy.product_id, StockPolicy.default_location_id, col)
                                     .where(StockPolicy.branch_id == branch_id, col > 0)):
        at = where.get(pid, [])
        lid = dflt or (at[0] if len(at) == 1 else None)
        if lid in bins_of:
            stock.setdefault(lid, {})[pid] = lvl
            changed.add(lid)
            applied.add(pid)
    left = {pid for lid in bins_of for pid in stock.get(lid, {})} - applied
    products: dict[int, Product] = {}
    for ch in _chunks({pid for lid in changed for pid in stock[lid]}):
        products.update({p.id: p for p in db.scalars(select(Product).where(Product.id.in_(ch)))})
    missing: list[str] = []
    for ch in _chunks(left):
        missing += db.scalars(select(Product.sku).where(Product.id.in_(ch)))

    types = {t.id: t for t in db.scalars(select(BinType))}
    vaos = location_vaos(db, changed)
    umode, over = run_mode(branch_mode(db, branch_id), None), arr_options()[2]
    cap_row = bin_cap_rows(db, branch_id, vaos, types)
    phys = physical_bins(db, changed)
    caps: dict = {}
    litres = {p.id: unit_volume_l(p.height, p.width, p.length) for p in products.values()}

    def row(pid, q):
        uv = litres[pid]
        return [products[pid].sku, float(q), round(uv * float(q), 3) if uv is not None else None]

    stock_of, per_of = {}, {}
    for lid in changed:
        its = stock[lid]
        stock_of[lid] = sorted(row(pid, q) for pid, q in its.items())
        per = per_of.setdefault(lid, {})
        for b, pid, q in presume_distribution(phys[lid], its, products, types, None, (umode, branch_id, vaos.get(lid)),
                                              over, caps):
            per.setdefault((b.type_id, b.seq), []).append([*row(pid, q), *cap_row(products[pid], b.type_id, lid)])
    return {"stock": _stock_3d([locs[i] for i in sorted(changed)], stock_of, bins_of, types, per_of,
                               {t: t for t in types}, over == "out", vaos),
            "applied": len(applied), "missing": sorted(missing)}
