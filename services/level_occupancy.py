"""O estoque no nível mínimo ou máximo, para o 3D da filial: a ocupação do "Destacar ocupação" (level_stock_3d) e o
desenho inteiro do "Estoque representado" (level_stock, usado por branch_layout.layout_3d).

O 3D mostra a ocupação com o saldo de hoje. Aqui o saldo de cada SKU é trocado pelo min/max level da política de
estoque da filial e distribuído pelas bins do endereço com a mesma regra do conteúdo presumido
(bin_content_service.presume_distribution). Nada é gravado.

Onde o nível entra:
  - no endereço padrão do SKU, mesmo sem saldo lá; sem endereço padrão, no único endereço da filial com saldo dele;
  - o saldo que o SKU tem em outros endereços continua como está;
  - SKU sem o nível cadastrado (ou 0), ou sem endereço padrão e com saldo em vários endereços, usa o saldo atual.

Diferente do dimensionamento da otimização, o nível vale mesmo quando é menor que o saldo: a pergunta é "como ficam as
bins com o estoque nesse nível", não "que espaço reservar".

O destaque só olha endereços com bins (a ocupação é da bin); o desenho vale também para os endereços sem bin, como os
níveis direto na estrutura.
"""
from __future__ import annotations

from dataclasses import dataclass, field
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


@dataclass
class LevelStock:
    """O estoque com o min/max level no lugar do saldo, nos endereços em que algum SKU usa o nível (`stock` e `per`); nos
    outros vale o saldo atual."""
    stock: dict[int, dict[int, Decimal]] = field(default_factory=dict)  # endereço -> {produto: unidades}
    per: dict[int, dict[tuple, list]] = field(default_factory=dict)  # endereço -> {(tipo, nº da bin): [(produto, unidades)]}
    products: dict[int, Product] = field(default_factory=dict)
    applied: int = 0  # nº de SKUs que usaram o nível
    missing: list[str] = field(default_factory=list)  # SKUs que ficaram com o saldo atual

    def items(self, lid: int) -> list[tuple[Product, Decimal]]:
        return sorted(((self.products[pid], q) for pid, q in self.stock[lid].items()), key=lambda it: it[0].sku)


def level_stock(db: Session, branch_id: int, warehouse_id: Optional[int], basis: str, bins_only: bool = False) -> LevelStock:
    """O estoque do depósito no nível mínimo ("min") ou máximo ("max"). `bins_only`: só os endereços com bins."""
    from services.app_settings import arr_options
    from services.bin_content_service import location_vaos, physical_bins, presume_distribution
    from services.packaging import branch_mode, run_mode

    if basis not in BASES:
        raise ValueError(basis)
    L = StorageLocation
    scope = set(db.scalars(scope_filter(select(L.id), branch_id, warehouse_id)))
    if bins_only:
        scope = {lid for ch in _chunks(scope) for lid in db.scalars(select(LocationBin.location_id)
                                                                    .where(LocationBin.location_id.in_(ch)))}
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
        if lid in scope:
            stock.setdefault(lid, {})[pid] = lvl
            changed.add(lid)
            applied.add(pid)
    left = {pid for lid in scope for pid in stock.get(lid, {})} - applied
    out = LevelStock({lid: stock[lid] for lid in changed}, applied=len(applied))
    for ch in _chunks({pid for its in out.stock.values() for pid in its}):
        out.products.update({p.id: p for p in db.scalars(select(Product).where(Product.id.in_(ch)))})
    for ch in _chunks(left):
        out.missing += db.scalars(select(Product.sku).where(Product.id.in_(ch)))
    out.missing.sort()

    types = {t.id: t for t in db.scalars(select(BinType))}
    vaos = location_vaos(db, changed)
    umode, over = run_mode(branch_mode(db, branch_id), None), arr_options()[2]
    caps: dict = {}
    for lid, phys in physical_bins(db, changed).items():
        per = out.per.setdefault(lid, {})
        for b, pid, q in presume_distribution(phys, out.stock[lid], out.products, types, None,
                                              (umode, branch_id, vaos.get(lid)), over, caps):
            per.setdefault((b.type_id, b.seq), []).append((pid, q))
    return out


def level_stock_3d(db: Session, branch_id: int, warehouse_id: Optional[int], basis: str) -> dict:
    """{"stock": {endereço: saldos no formato do 3D (branch_layout._stock_3d)}, "applied": nº de SKUs que usaram o
    nível, "missing": [SKUs que ficaram com o saldo atual]}. As chaves de "per" são "id do tipo:nº da bin". Só vêm os
    endereços com bins em que algum SKU usa o nível: nos outros vale a ocupação do saldo atual."""
    from services.app_settings import arr_options
    from services.bin_content_service import location_vaos
    from services.branch_layout import _stock_3d, bin_cap_rows, stock_row

    lv = level_stock(db, branch_id, warehouse_id, basis, bins_only=True)
    L = StorageLocation
    locs, bins_of = [], {}
    for ch in _chunks(sorted(lv.stock)):
        locs += db.execute(select(L.id, L.address).where(L.id.in_(ch)).order_by(L.id)).all()
        for lid, tid, q, sl in db.execute(select(LocationBin.location_id, LocationBin.bin_type_id, LocationBin.quantity,
                                                 LocationBin.shelf_level_id).where(LocationBin.location_id.in_(ch))):
            bins_of.setdefault(lid, []).append((tid, int(q or 1), sl))
    types = {t.id: t for t in db.scalars(select(BinType))}
    vaos = location_vaos(db, set(lv.stock))
    cap_row = bin_cap_rows(db, branch_id, vaos, types)
    stock_of = {lid: [stock_row(p, q) for p, q in lv.items(lid)] for lid in lv.stock}
    per_of = {lid: {k: [[*stock_row(lv.products[pid], q), *cap_row(lv.products[pid], k[0], lid)] for pid, q in rows]
                    for k, rows in per.items()} for lid, per in lv.per.items()}
    return {"stock": _stock_3d(locs, stock_of, bins_of, types, per_of, {t: t for t in types}, arr_options()[2] == "out", vaos),
            "applied": lv.applied, "missing": lv.missing}
