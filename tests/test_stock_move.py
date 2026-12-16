"""Mudar item de endereço (saldo e/ou endereço padrão), excluir endereço com itens e o enchimento das bins."""
from decimal import Decimal

import pytest


@pytest.fixture()
def mv(client):
    """Filial MV: A (P1: 10 un., padrão), B vazio, C (P1: 5 un.), D (padrão de P2, sem saldo); E em outra filial."""
    from database import SessionLocal
    from models import Branch, Product, StockItem, StockPolicy, StorageLocation

    with SessionLocal() as db:
        br, br2 = Branch(code="MV", name="Mover"), Branch(code="MV2", name="Mover 2")
        db.add_all([br, br2])
        db.flush()
        p1, p2 = Product(sku="MV-P1", name="um"), Product(sku="MV-P2", name="dois")
        db.add_all([p1, p2])
        db.flush()
        locs = {}
        for k, b in (("A", br), ("B", br), ("C", br), ("D", br), ("E", br2)):
            locs[k] = StorageLocation(branch_id=b.id, aisle="M", bay="01", level="1", position=k, compartment="",
                                      address=f"M-01-1-{k}")
            db.add(locs[k])
        db.flush()
        db.add_all([StockItem(product_id=p1.id, location_id=locs["A"].id, quantity=Decimal(10)),
                    StockItem(product_id=p1.id, location_id=locs["C"].id, quantity=Decimal(5)),
                    StockPolicy(branch_id=br.id, product_id=p1.id, default_location_id=locs["A"].id),
                    StockPolicy(branch_id=br.id, product_id=p2.id, default_location_id=locs["D"].id)])
        from services.stock_service import refresh_occupancy

        db.flush()
        refresh_occupancy(db, [l.id for l in locs.values()])
        db.commit()
        out = {"b": br.id, "b2": br2.id, "p1": p1.id, "p2": p2.id, **{k: l.id for k, l in locs.items()}}
    yield out
    from models import UnaddressedStock

    with SessionLocal() as db:
        ids = [out[k] for k in "ABCDE"]
        db.query(UnaddressedStock).filter(UnaddressedStock.branch_id.in_([out["b"], out["b2"]])).delete(synchronize_session=False)
        db.query(StockItem).filter(StockItem.location_id.in_(ids)).delete(synchronize_session=False)
        db.query(StockPolicy).filter(StockPolicy.product_id.in_([out["p1"], out["p2"]])).delete(synchronize_session=False)
        db.query(StorageLocation).filter(StorageLocation.id.in_(ids)).delete(synchronize_session=False)
        db.query(Product).filter(Product.id.in_([out["p1"], out["p2"]])).delete(synchronize_session=False)
        db.query(Branch).filter(Branch.id.in_([out["b"], out["b2"]])).delete(synchronize_session=False)
        db.commit()


def _state(mv, pid):
    from database import SessionLocal
    from models import StockItem, StockPolicy

    with SessionLocal() as db:
        stock = {si.location_id: float(si.quantity) for si in db.query(StockItem).filter_by(product_id=pid)}
        pol = db.query(StockPolicy).filter_by(product_id=pid, branch_id=mv["b"]).first()
        return stock, pol.default_location_id if pol else None


def _move(client, mv, pid, src, dst, **kw):
    data = {"product_id": pid, "from_id": src, "to_id": dst, "back": "/stock"}
    data.update(kw)
    return client.post("/stock/move", data=data, follow_redirects=False)


def test_move_all_stock_and_default_together(client, mv):
    assert client.get(f"/stock/move?product_id={mv['p1']}&from={mv['A']}").status_code == 200
    _move(client, mv, mv["p1"], mv["A"], mv["B"], move_stock="1", how="all", set_default="1")
    assert _state(mv, mv["p1"]) == ({mv["B"]: 10.0, mv["C"]: 5.0}, mv["B"])


def test_move_part_keeps_default(client, mv):
    _move(client, mv, mv["p1"], mv["C"], mv["B"], move_stock="1", how="part", quantity="4")
    assert _state(mv, mv["p1"]) == ({mv["A"]: 10.0, mv["C"]: 1.0, mv["B"]: 4.0}, mv["A"])
    r = _move(client, mv, mv["p1"], mv["C"], mv["B"], move_stock="1", how="part", quantity="9")  # mais do que tem
    assert "/stock/move" in r.headers["location"]
    assert _state(mv, mv["p1"])[0][mv["C"]] == 1.0


def test_move_default_only_and_other_branch_refused(client, mv):
    _move(client, mv, mv["p2"], mv["D"], mv["B"], set_default="1")
    assert _state(mv, mv["p2"]) == ({}, mv["B"])
    _move(client, mv, mv["p1"], mv["A"], mv["E"], move_stock="1", how="all", set_default="1")
    assert _state(mv, mv["p1"]) == ({mv["A"]: 10.0, mv["C"]: 5.0}, mv["A"])  # outra filial: nada muda


def test_delete_location_moving_its_items(client, mv):
    assert "M-01-1-A" in client.get(f"/locations/{mv['A']}/delete").text
    r = client.post(f"/locations/{mv['A']}/delete", data={}, follow_redirects=False)
    assert "/delete" in r.headers["location"]  # com itens: pede a escolha
    client.post(f"/locations/{mv['A']}/delete", data={"items": "move", "to_id": mv["B"]})
    assert _state(mv, mv["p1"]) == ({mv["B"]: 10.0, mv["C"]: 5.0}, mv["B"])


def test_delete_location_leaving_stock_unaddressed_or_dropping(client, mv):
    from database import SessionLocal
    from models import StorageLocation, UnaddressedStock

    client.post(f"/locations/{mv['C']}/delete", data={"items": "pending"})
    with SessionLocal() as db:
        u = db.query(UnaddressedStock).filter_by(product_id=mv["p1"]).one()
        assert float(u.quantity) == 5 and u.former_address == "M-01-1-C"
    client.post(f"/locations/{mv['A']}/delete", data={"items": "drop"})
    with SessionLocal() as db:
        assert db.get(StorageLocation, mv["A"]) is None
    assert _state(mv, mv["p1"]) == ({}, None)


def test_bins_fill_to_the_fit_before_any_excess():
    """O volume cadastrado da bin não corta o conteúdo quando há medidas; o peso máximo, sim (e é explicado)."""
    from models import BinType, Product
    from services.bin_content_service import _caps, cap_limit

    p = Product(sku="X", height=Decimal(10), width=Decimal(10), length=Decimal(10), weight=Decimal(1))
    bt = BinType(code="X", height=Decimal(20), width=Decimal(30), length=Decimal(40), max_volume=Decimal(12))  # 24 pelo encaixe
    assert _caps(p, bt) == 24 and cap_limit(p, bt) is None
    bt.max_weight = Decimal(10)
    assert _caps(p, bt) == 10 and cap_limit(p, bt) == {"cap": 10, "geo": 24, "kg": 10.0}


def test_plan_contents_fill_the_bin_physically():
    """Conteúdo de um plano aplicado: o enchimento máximo da otimização não corta o que cabe em cada bin."""
    from models import BinType, Product
    from services.bin_content_service import PhysBin, presume_distribution
    from services.bin_optimizer import Params

    p = Product(id=1, sku="Y", height=Decimal(10), width=Decimal(10), length=Decimal(10))
    bt = BinType(id=1, code="Y", height=Decimal(20), width=Decimal(30), length=Decimal(40), max_volume=Decimal(12))
    out = presume_distribution([PhysBin(1, 1, 1, ""), PhysBin(1, 1, 2, "")], {1: Decimal(30)}, {1: p}, {1: bt},
                               Params(fill_limit=0.5), overflow="out")
    assert sorted(float(q) for _b, _p, q in out) == [15.0, 15.0]  # cabem 24 em cada: nada fora, dividido igual


def test_open_top_bin_stops_at_the_rim_unless_the_type_allows_more(db):
    """Bin aberta em cima: sem "máximo acima da borda" a carga para na borda; com ele, sobe até o máximo e até o vão
    do nível. O conteúdo e o desenho usam a mesma altura, e o desenho diz quanto a carga passa da borda."""
    from models import BinType, Branch, Product, ShelfLevel, StorageLocation
    from routers.packing import Arranger, bin_arrangement
    from services.bin_content_service import _caps, _loc_mode
    from services.bin_optimizer import OPEN_TOP_GAP

    br = Branch(code="OTV", name="OTV")
    db.add(br)
    db.flush()
    bt = BinType(code="OTV-B", name="B", height=Decimal(20), width=Decimal(10), length=Decimal(90), open_top=True)
    p = Product(sku="OTV-1", name="um", height=Decimal(10), width=Decimal(10), length=Decimal(10))
    loc = StorageLocation(branch_id=br.id, aisle="V", bay="01", level="1", position="1", address="V-01-1-1")
    lv = ShelfLevel(branch_id=br.id, aisle="V", bay="01", level="1", height_cm=Decimal(20 + 25 + OPEN_TOP_GAP))
    db.add_all([bt, p, loc, lv])
    db.flush()
    mode = _loc_mode(db, loc.id)
    per_bin = lambda vao: bin_arrangement(db, bt.id, [("OTV-1", 1000)], "upright", None, True, vao).items[0].per_bin  # noqa: E731
    # sem máximo acima da borda: para na borda (2 camadas de 9), com ou sem o vão
    assert _caps(p, bt, None, mode) == 18 and per_bin(mode[2]) == 18 and _caps(p, bt) == 18 and per_bin(None) == 18
    bt.over_cm = Decimal(10)  # sobe até 10 cm: 3 camadas (o vão deixaria 25)
    assert _caps(p, bt, None, mode) == 27 and per_bin(mode[2]) == 27
    bt.over_cm = Decimal(40)  # o máximo passa do vão: vale o vão (25 cm acima da borda -> 4 camadas)
    assert _caps(p, bt, None, mode) == 36 and per_bin(mode[2]) == 36
    v = Arranger(db).view(bt.id, [("OTV-1", 30)], "x", vao=mode[2])
    assert v["above"] == 20.0 and v["over_max"] == 40.0  # 30 peças: 4 camadas, 40 cm de carga numa bin de 20
    bt.over_cm, bt.store_as = None, "pallet"  # palete fechado sem máximo: sobe até o vão (25 cm -> 4 camadas)
    assert _caps(p, bt, None, mode) == 36 and per_bin(mode[2]) == 36
    assert _caps(p, bt) == 18 and per_bin(None) == 18  # nível sem vão: para na borda
    db.rollback()
