"""3D da filial: o endereço de um nível com saldo e medidas nunca some — sem bin em nível não marcado como direto, ou com
bin sem medidas, vira um bloco de alerta com o motivo."""
from decimal import Decimal

import pytest


def _raw(db, code: str, direct: bool, bin_dims, rows: dict):
    """Estante A-01 (frente 100, prof. 50, vão 50): o nível 1 com os endereços de `rows` {posição: (SKU mede?, qtd, tem
    bin?)}. Peça de 10 cm = 1 L; faixa por volume = litros ÷ (50 × 48)."""
    from models import BinType, Branch, LocationBin, Product, ShelfLevel, StockItem, StorageLocation, StructureType
    from services.branch_layout import auto_layout, build, clean, layout_3d, scope_bays
    from services.structure_service import apply_structure

    br = Branch(code=code, name=code)
    st = StructureType(code=f"{code}-E", name="E", width=Decimal(100), depth=Decimal(50), height=Decimal(60), levels=1,
                       level_height=Decimal(50), first_level_cm=Decimal(0), level_heights=[50])
    h, w, ln = bin_dims or (None, None, None)
    bt = BinType(code=f"{code}-BX", name="bx", height=h, width=w, length=ln)
    dim = Product(sku=f"{code}-P", name="p", height=Decimal(10), width=Decimal(10), length=Decimal(10))
    nodim = Product(sku=f"{code}-N", name="n")
    db.add_all([br, st, bt, dim, nodim])
    db.flush()
    for pos, (measured, qty, has_bin) in rows.items():
        loc = StorageLocation(branch_id=br.id, aisle="A", bay="01", level="1" if pos else "", position=pos, compartment="",
                              address=f"{code}-A-01-{pos}", is_generic=not pos)
        db.add(loc)
        db.flush()
        if has_bin:
            db.add(LocationBin(location_id=loc.id, bin_type_id=bt.id, quantity=1))
        if qty:
            db.add(StockItem(location_id=loc.id, product_id=(dim if measured else nodim).id, quantity=Decimal(qty)))
    db.flush()
    apply_structure(db, [(br.id, None, "A", "01")], st, create_levels=True)
    for sl in db.query(ShelfLevel).filter_by(branch_id=br.id):
        sl.direct = direct
    db.commit()
    bays = scope_bays(db, br.id, None)
    raw = layout_3d(db, build(clean(auto_layout(bays)), bays, with_net=True), br.id, None)
    for m in db.query(LocationBin).filter_by(bin_type_id=bt.id):
        db.delete(m)
    db.delete(bt)
    db.commit()
    x0 = raw["modules"][0]["x"]
    return raw, [(b[9][-1], raw["types"][b[6]].get("check", False), round(b[0] - x0, 1), b[3]) for b in raw["bins"]]


def test_stock_without_bin_on_a_level_not_marked_as_direct(client, db):
    # 48 L = 20 cm; 72 L = 30 cm. Vazio, SKU sem medidas e genérico: sem bloco
    raw, got = _raw(db, "SCK1", False, None, {"1": (True, 48, False), "2": (True, 72, False), "3": (True, 0, False),
                                             "4": (False, 5, False), "": (True, 10, False)})
    assert got == [("1", True, 0.0, 20.0), ("2", True, 20.0, 30.0)]
    assert raw["stock"]["SCK1-A-01-1"]["why"] == "level" and "why" not in raw["stock"]["SCK1-A-01-4"]
    assert raw["kpis"]["bins"] == 0 and [(t["id"], t["placed"]) for t in raw["types"]] == [(-2, 2)]


def test_stock_blocks_shrink_to_the_front_that_is_left(client, db):
    # a bin de 40 cm fica; sobram 60 cm para 40 + 80 cm de faixa: metade de cada
    _r, got = _raw(db, "SCK2", False, (20, 40, 40), {"1": (True, 5, True), "2": (True, 96, False), "3": (True, 192, False)})
    assert got == [("1", False, 0.0, 40.0), ("2", True, 40.0, 20.0), ("3", True, 60.0, 40.0)]


@pytest.mark.parametrize("code, direct", [("SCK3", False), ("SCK4", True)])
def test_bins_without_measures(client, db, code, direct):
    raw, got = _raw(db, code, direct, None, {"1": (True, 48, True)})
    assert got == [("1", True, 0.0, 20.0)] and raw["stock"][f"{code}-A-01-1"]["why"] == "bin"


def test_direct_level_has_no_alert(client, db):
    raw, got = _raw(db, "SCK5", True, None, {"1": (True, 48, False)})
    assert [g[:2] for g in got] == [("1", False)] and "why" not in raw["stock"]["SCK5-A-01-1"]
    assert [t["id"] for t in raw["types"]] == [-1]
