"""Saldos nas bins no 3D da filial existente: os saldos de cada endereço (quantidade e volume) e a capacidade das bins."""
from decimal import Decimal as D


def test_3d_sends_the_stock_of_each_location(db):
    from models import (BinType, Branch, LocationBin, Product, StockItem, StorageLocation, StructureKind,
                        StructureType)
    from services.branch_layout import auto_layout, build, clean, layout_3d, scope_bays
    from services.structure_service import apply_structure

    br = Branch(code="STK3D", name="STK3D")
    k = StructureKind(name="STK3D-E", notes="")
    bt = BinType(code="STK3D-B", name="B", height=D(10), width=D(20), length=D(50))  # 10 L
    db.add_all([br, k, bt])
    db.flush()
    st = StructureType(code="STK3D-S", name="S", kind=k.name, kind_id=k.id, width=D(100), depth=D(50), height=D(200),
                       levels=2, level_height=D(60))
    p1 = Product(sku="STK3D-1", name="um", height=D(10), width=D(10), length=D(10))  # 1 L
    p2 = Product(sku="STK3D-2", name="dois")  # sem medidas
    db.add_all([st, p1, p2])
    db.flush()
    loc = StorageLocation(branch_id=br.id, aisle="A", bay="01", level="1", position="1", address="A-01-1-1")
    db.add(loc)
    db.flush()
    db.add_all([LocationBin(location_id=loc.id, bin_type_id=bt.id, quantity=2),
                StockItem(product_id=p1.id, location_id=loc.id, quantity=5),
                StockItem(product_id=p2.id, location_id=loc.id, quantity=3)])
    db.flush()
    apply_structure(db, [(br.id, None, "A", "01")], st)
    bays = scope_bays(db, br.id, None)
    d = layout_3d(db, build(clean(auto_layout(bays)), bays, with_net=True), br.id, None)
    e = d["stock"]["A-01-1-1"]
    assert e["cap"] == 20  # 2 bins × 10 L
    assert e["items"] == [["STK3D-1", 5.0, 5.0], ["STK3D-2", 3.0, None]]
    db.rollback()


def test_3d_draws_each_bin_content_and_the_excess_outside(db):
    """Com o conteúdo das bins, cada bin desenha o que guarda; o que ficou fora (até o topo) vem em "out"."""
    from models import (BinContent, BinType, Branch, LocationBin, Product, StockItem, StorageLocation, StructureKind,
                        StructureType)
    from services.branch_layout import auto_layout, build, clean, layout_3d, scope_bays
    from services.structure_service import apply_structure

    br = Branch(code="STK3E", name="STK3E")
    k = StructureKind(name="STK3E-E", notes="")
    bt = BinType(code="STK3E-B", name="B", height=D(10), width=D(20), length=D(50))  # 10 L
    db.add_all([br, k, bt])
    db.flush()
    st = StructureType(code="STK3E-S", name="S", kind=k.name, kind_id=k.id, width=D(100), depth=D(50), height=D(200),
                       levels=2, level_height=D(60))
    p1 = Product(sku="STK3E-1", name="um", height=D(10), width=D(10), length=D(10))  # 1 L
    db.add_all([st, p1])
    db.flush()
    loc = StorageLocation(branch_id=br.id, aisle="A", bay="01", level="1", position="1", address="A-01-1-1")
    db.add(loc)
    db.flush()
    db.add_all([LocationBin(location_id=loc.id, bin_type_id=bt.id, quantity=2),
                StockItem(product_id=p1.id, location_id=loc.id, quantity=25),
                BinContent(location_id=loc.id, bin_type_id=bt.id, seq=1, product_id=p1.id, quantity=10),
                BinContent(location_id=loc.id, bin_type_id=bt.id, seq=2, product_id=p1.id, quantity=10)])
    db.flush()
    apply_structure(db, [(br.id, None, "A", "01")], st)
    bays = scope_bays(db, br.id, None)
    d = layout_3d(db, build(clean(auto_layout(bays)), bays, with_net=True), br.id, None)
    e = d["stock"]["A-01-1-1"]
    assert sorted(e["per"].values(), key=str) == [{"v": 10.0, "items": [["STK3E-1", 10.0, 10.0, 10, None, None]]}] * 2
    assert e["out"] == [["STK3E-1", 5.0, 5.0]]
    seqs = [s for b, s in zip(d["bins"], d["bin_seq"]) if b[9] == "A-01-1-1"]
    assert sorted(seqs) == [1, 2]
    db.rollback()
