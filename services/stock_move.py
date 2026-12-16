"""
Mudar um item de endereço: o saldo (tudo ou parte) e/ou o endereço padrão do produto na filial, juntos ou separados.
Também é o que esvazia um endereço antes de excluí-lo (move_location_items).
"""
from __future__ import annotations

from decimal import Decimal
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from models import Product, StockItem, StockPolicy, StorageLocation
from services.i18n import _


def _num(v) -> str:
    """28.0000 -> 28; 2.5000 -> 2.5."""
    if v is None:
        return "0"
    t = format(Decimal(v).normalize(), "f")
    return t


def places(db: Session, product_id: int, branch_id: int) -> list[dict]:
    """Onde o produto está na filial: cada endereço com saldo (ou registro zerado) e o endereço padrão."""
    pol = db.scalar(select(StockPolicy).where(StockPolicy.product_id == product_id, StockPolicy.branch_id == branch_id))
    default = pol.default_location_id if pol else None
    out: dict[int, dict] = {}
    for si, loc in db.execute(select(StockItem, StorageLocation).join(StorageLocation, StorageLocation.id == StockItem.location_id)
                              .where(StockItem.product_id == product_id, StorageLocation.branch_id == branch_id)):
        out[loc.id] = {"id": loc.id, "address": loc.address, "qty": si.quantity, "default": loc.id == default}
    if default and default not in out:
        loc = db.get(StorageLocation, default)
        if loc is not None:
            out[loc.id] = {"id": loc.id, "address": loc.address, "qty": None, "default": True}
    from services.layout_service import natural_key

    return sorted(out.values(), key=lambda p: (not p["default"], natural_key(p["address"])))


def _refresh(db: Session, location_ids, product_ids) -> None:
    from services.bin_content_service import refresh_contents
    from services.stock_service import refresh_occupancy, sync_default_locations

    db.flush()
    refresh_occupancy(db, location_ids)
    sync_default_locations(db, product_ids)
    refresh_contents(db, location_ids)


def _move(db: Session, product_id: int, src: StorageLocation, dst: StorageLocation, qty: Optional[Decimal],
          set_default: bool) -> tuple[Decimal, bool]:
    """Sem validação nem recálculo. qty None = todo o saldo (o registro de origem sai). Retorna (movido, padrão mudou)."""
    si = db.scalar(select(StockItem).where(StockItem.product_id == product_id, StockItem.location_id == src.id))
    moved = Decimal(0)
    if si is not None:
        take = si.quantity if qty is None else min(qty, si.quantity)
        if take > 0 or qty is None:
            to = db.scalar(select(StockItem).where(StockItem.product_id == product_id, StockItem.location_id == dst.id))
            if to is None:
                db.add(StockItem(product_id=product_id, location_id=dst.id, quantity=take))
            else:
                to.quantity = to.quantity + take
            moved = take
            if qty is None or take >= si.quantity:
                db.delete(si)
            else:
                si.quantity = si.quantity - take
    pol = db.scalar(select(StockPolicy).where(StockPolicy.product_id == product_id, StockPolicy.branch_id == src.branch_id))
    changed = False
    if set_default:
        if pol is None:
            pol = StockPolicy(branch_id=src.branch_id, product_id=product_id)
            db.add(pol)
        changed = pol.default_location_id != dst.id
        pol.default_location_id = dst.id
    return moved, changed


def move_item(db: Session, product_id: int, src_id: int, dst_id: int, qty: Optional[Decimal], move_stock: bool,
              set_default: bool) -> tuple[str, str]:
    """Move o saldo do produto de um endereço para outro (mesma filial) e/ou troca o endereço padrão. qty None = tudo.
    Retorna (mensagem, nível)."""
    prod = db.get(Product, product_id)
    src, dst = db.get(StorageLocation, src_id), db.get(StorageLocation, dst_id)
    if prod is None or src is None:
        return _("Item não encontrado."), "danger"
    if dst is None:
        return _("Escolha o endereço de destino."), "danger"
    if dst.id == src.id:
        return _("O destino é o mesmo endereço de origem."), "warning"
    if dst.branch_id != src.branch_id:
        return _("O destino precisa ser da mesma filial ({address} é de outra).", address=dst.address), "danger"
    if not move_stock and not set_default:
        return _("Nada a fazer: marque mover o saldo e/ou o endereço padrão."), "warning"
    have = db.scalar(select(StockItem.quantity).where(StockItem.product_id == product_id, StockItem.location_id == src.id))
    if move_stock and qty is not None:
        if qty <= 0 or have is None or qty > have:
            return _("Quantidade inválida (de 0 a {max}).", max=_num(have)), "danger"
        if qty >= have:
            qty = None  # tudo: o registro de origem sai
    moved, changed = _move(db, product_id, src, dst, qty, set_default) if move_stock else \
        (Decimal(0), _move_default_only(db, product_id, src, dst))
    _refresh(db, [src.id, dst.id], [product_id])
    db.commit()
    parts = []
    if move_stock and have is not None:
        parts.append(_("{q} un. de {sku} movida(s) de {a} para {b}.", q=_num(moved), sku=prod.sku, a=src.address, b=dst.address))
    if set_default:
        parts.append(_("Endereço padrão de {sku}: {b}.", sku=prod.sku, b=dst.address))
    pol = db.scalar(select(StockPolicy).where(StockPolicy.product_id == product_id, StockPolicy.branch_id == src.branch_id))
    if set_default and pol is not None and pol.default_location_id != dst.id:
        parts.append(_("Atenção: o padrão voltou para {a}, porque o produto tem saldo lá e não no destino.",
                       a=pol.default_location.address if pol.default_location else "—"))
        return " ".join(parts), "warning"
    return " ".join(parts) or _("Nada mudou."), "success"


def _move_default_only(db: Session, product_id: int, src: StorageLocation, dst: StorageLocation) -> bool:
    pol = db.scalar(select(StockPolicy).where(StockPolicy.product_id == product_id, StockPolicy.branch_id == src.branch_id))
    if pol is None:
        pol = StockPolicy(branch_id=src.branch_id, product_id=product_id)
        db.add(pol)
    changed = pol.default_location_id != dst.id
    pol.default_location_id = dst.id
    return changed


def location_items(db: Session, location_id: int) -> list[dict]:
    """Itens atrelados ao endereço: saldo (inclusive zerado) e produtos com ele como endereço padrão."""
    rows: dict[int, dict] = {}
    for si, p in db.execute(select(StockItem, Product).join(Product, Product.id == StockItem.product_id)
                            .where(StockItem.location_id == location_id)):
        rows[p.id] = {"product_id": p.id, "sku": p.sku, "name": p.name or "", "qty": si.quantity, "default": False}
    for pol, p in db.execute(select(StockPolicy, Product).join(Product, Product.id == StockPolicy.product_id)
                             .where(StockPolicy.default_location_id == location_id)):
        rows.setdefault(p.id, {"product_id": p.id, "sku": p.sku, "name": p.name or "", "qty": None, "default": False})
        rows[p.id]["default"] = True
    return sorted(rows.values(), key=lambda r: r["sku"])


def move_location_items(db: Session, src: StorageLocation, dst: StorageLocation) -> int:
    """Leva tudo o que está atrelado ao endereço para outro (mesma filial): todo o saldo e o endereço padrão de quem
    o tinha. Sem recálculo nem commit. Retorna quantos SKUs."""
    items = location_items(db, src.id)
    for it in items:
        _move(db, it["product_id"], src, dst, None, it["default"])
    return len(items)
