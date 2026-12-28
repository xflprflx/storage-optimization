"""Ajuste do arranjo: percorrer os endereços, ver o conteúdo de cada bin e marcar como arranjado (conferido)."""
from decimal import Decimal

import pytest


@pytest.fixture()
def walk(client):
    """Filial AW: A-01-1-1 com 2 bins e 6 un. (3 + 3, calculado) e A-01-2-1 com 1 bin, 10 un. e só 4 dentro."""
    from database import SessionLocal
    from models import BinContent, BinType, Branch, LocationBin, Product, StockItem, StorageLocation

    with SessionLocal() as db:
        br = Branch(code="AW", name="Ajuste")
        bt = BinType(code="AW-B", name="Bin AW", height=Decimal(20), width=Decimal(30), length=Decimal(40))
        db.add_all([br, bt])
        db.flush()
        p = Product(sku="AW-P", name="Peça AW", height=Decimal(5), width=Decimal(5), length=Decimal(5))
        db.add(p)
        db.flush()
        ids = []
        for lv, nb, q, rows in (("1", 2, 6, [(1, 3), (2, 3)]), ("2", 1, 10, [(1, 4)])):
            loc = StorageLocation(branch_id=br.id, aisle="A", bay="01", level=lv, position="1", compartment="",
                                  address=f"A-01-{lv}-1")
            db.add(loc)
            db.flush()
            db.add(LocationBin(location_id=loc.id, bin_type_id=bt.id, quantity=nb))
            db.add(StockItem(location_id=loc.id, product_id=p.id, quantity=Decimal(q)))
            for seq, n in rows:
                db.add(BinContent(location_id=loc.id, bin_type_id=bt.id, seq=seq, product_id=p.id, quantity=Decimal(n),
                                  presumed=True))
            ids.append(loc.id)
        db.commit()
        out = {"b": br.id, "bt": bt.id, "p": p.id, "l1": ids[0], "l2": ids[1]}
    yield out
    with SessionLocal() as db:
        db.query(BinContent).filter(BinContent.location_id.in_(ids)).delete(synchronize_session=False)
        db.query(LocationBin).filter(LocationBin.location_id.in_(ids)).delete(synchronize_session=False)
        db.query(StockItem).filter(StockItem.location_id.in_(ids)).delete(synchronize_session=False)
        db.query(StorageLocation).filter(StorageLocation.id.in_(ids)).delete(synchronize_session=False)
        db.query(Product).filter_by(id=out["p"]).delete()
        db.query(BinType).filter_by(id=out["bt"]).delete()
        db.query(Branch).filter_by(id=out["b"]).delete()
        db.commit()


def _items(walk, status="pending"):
    from database import SessionLocal
    from routers.locations import _apply_filters
    from models import StorageLocation
    from sqlalchemy import select
    from services.arrange_walk import walk_items

    with SessionLocal() as db:
        ids = list(db.scalars(_apply_filters(select(StorageLocation.id), {"branch_id": str(walk["b"])})))
        return walk_items(db, ids, status)


def test_walk_lists_bins_in_order_with_the_excess(client, walk):
    items, total = _items(walk)
    assert total == 2 and [i["address"] for i in items] == ["A-01-1-1", "A-01-2-1"]
    a, b = items
    assert [(x["tag"], [(i["sku"], i["qty"]) for i in x["items"]]) for x in a["bins"]] == \
        [("AW-B #1", [("AW-P", 3.0)]), ("AW-B #2", [("AW-P", 3.0)])]
    assert a["bins"][0]["svg"].startswith("<svg") and a["bins"][0]["url"].startswith("/packing/3d?")
    assert not a["issues"] and b["issues"] and b["excess"] == [{"sku": "AW-P", "name": "Peça AW", "qty": 6.0}]
    issues, n = _items(walk, "issues")
    assert n == 1 and issues[0]["address"] == "A-01-2-1"
    html = client.get(f"/locations/arrange-walk?branch_id={walk['b']}").text
    assert "A-01-1-1" in html and 'id="awDoneBtn"' in html


def test_done_marks_checked_and_undo_restores(client, walk):
    from database import SessionLocal
    from models import BinContent

    a = _items(walk)[0][0]
    assert client.post("/locations/arrange-walk/set", json={"location_id": a["id"], "sig": "x"}).status_code == 409
    r = client.post("/locations/arrange-walk/set", json={"location_id": a["id"], "sig": a["sig"]})
    assert r.status_code == 200
    prev = r.json()["prev"]
    with SessionLocal() as db:
        assert {c.presumed for c in db.query(BinContent).filter_by(location_id=walk["l1"])} == {False}
    left, total = _items(walk)
    assert total == 1 and left[0]["address"] == "A-01-2-1"  # o arranjado sai da lista de pendentes
    assert _items(walk, "all")[0][0]["checked"]
    client.post("/locations/arrange-walk/set", json={"location_id": a["id"], "restore": prev})
    with SessionLocal() as db:
        assert {c.presumed for c in db.query(BinContent).filter_by(location_id=walk["l1"])} == {True}


def test_walk_bins_have_3d_data(client, walk):
    a = _items(walk)[0][0]
    url = a["bins"][0]["url"].replace("/packing/3d?", "/packing/data?")
    d = client.get(url).json()
    assert d["w"] == 30 and d["l"] == 40 and len(d["items"][0]["boxes"]) == 3
    assert client.get("/packing/data?bt=999999&i=X:1").status_code == 404


def test_walk_includes_direct_levels(client, db):
    """Nível direto na estrutura (sem bin): entra na lista com o espaço do endereço (frente 100 ÷ 2 endereços = 50,
    profundidade 30, vão 25) e a ocupação (20 peças de 10 cm = 2 de altura × 3 de fundo por coluna → 4 colunas = 40 cm
    de 50 = 80%), o desenho nesse espaço, e "arranjado" vale enquanto o saldo não mudar."""
    from models import Branch, Product, ShelfLevel, StockItem, StorageLocation, StructureType
    from services.arrange_walk import walk_items
    from services.structure_service import apply_structure

    br = Branch(code="AWD", name="Direto")
    st = StructureType(code="AWD-E", name="E", width=Decimal(100), depth=Decimal(30), height=Decimal(60), levels=2,
                       level_height=Decimal(25), first_level_cm=Decimal(0), level_heights=[25, 25])
    p = Product(sku="AWD-P", name="Peça", height=Decimal(10), width=Decimal(10), length=Decimal(10))
    db.add_all([br, st, p])
    db.flush()
    loc = StorageLocation(branch_id=br.id, aisle="A", bay="01", level="1", position="1", compartment="",
                          address="A-01-1-1")
    loc2 = StorageLocation(branch_id=br.id, aisle="A", bay="01", level="1", position="2", compartment="",
                           address="A-01-1-2")
    db.add_all([loc, loc2])
    db.flush()
    apply_structure(db, [(br.id, None, "A", "01")], st)
    for sl in db.query(ShelfLevel).filter_by(branch_id=br.id):
        sl.direct = True
    si = StockItem(location_id=loc.id, product_id=p.id, quantity=Decimal(20))
    db.add(si)
    db.commit()

    items, total = walk_items(db, [loc.id])
    assert total == 1
    b = items[0]["bins"][0]
    assert b["direct"] and not b["over"] and [(i["sku"], i["qty"]) for i in b["items"]] == [("AWD-P", 20.0)]
    assert b["fill"] == 80 and "50 cm de frente (100 cm ÷ 2" in b["level"] and b["svg"].startswith("<svg")
    d = client.get(b["url"].replace("/packing/3d?", "/packing/data?")).json()
    assert (d["w"], d["l"], d["h"]) == (50, 30, 25) and len(d["items"][0]["boxes"]) == 20
    assert client.get(b["url"]).status_code == 200

    # arranjado: sai dos pendentes; desfazer volta; saldo mudou: volta a pendente
    r = client.post("/locations/arrange-walk/set", json={"location_id": loc.id, "sig": items[0]["sig"]})
    assert r.status_code == 200, r.text
    prev = r.json()["prev"]
    db.expire_all()
    assert walk_items(db, [loc.id])[1] == 0 and walk_items(db, [loc.id], "all")[0][0]["checked"]
    client.post("/locations/arrange-walk/set", json={"location_id": loc.id, "restore": prev})
    db.expire_all()
    assert walk_items(db, [loc.id])[1] == 1
    client.post("/locations/arrange-walk/set", json={"location_id": loc.id, "sig": items[0]["sig"]})
    db.expire_all()
    db.get(StockItem, si.id).quantity = Decimal(30)  # 5 colunas = 50 cm: enche o espaço
    db.commit()
    assert walk_items(db, [loc.id], "all")[0][0]["bins"][0]["fill"] == 100
    db.get(StockItem, si.id).quantity = Decimal(36)  # 6 colunas = 60 cm: passa do espaço do endereço
    db.commit()
    assert walk_items(db, [loc.id], "all")[0][0]["bins"][0]["fill"] == 120
    db.get(StockItem, si.id).quantity = Decimal(200)  # não cabe nem no nível todo
    db.commit()
    it = walk_items(db, [loc.id], "issues")[0]
    assert len(it) == 1 and it[0]["issues"] and not it[0]["checked"] and it[0]["bins"][0]["over"]



def test_direct_space_is_the_same_for_every_address_of_the_level(db):
    """Nicho (frente 388, 32,5 de fundo, vão 27,5, 10 endereços): todo endereço tem 38,8 cm, com 1 ou 6 peças, e o
    desenho põe tudo dentro (antes, com rotação livre, 1 peça pedia uma faixa de 6 cm e o desenho saía vazio)."""
    from models import Product
    from routers.packing import bin_arrangement

    db.add(Product(sku="AWN-P", name="x", height=Decimal("5.9"), width=Decimal("20.8"), length=Decimal("31.9")))
    db.commit()
    for q in (1, 6):
        arr = bin_arrangement(db, 0, [("AWN-P", q)], "any", space=(38.8, 32.5, 27.5))
        assert arr.ok and arr.dims and not any(i.overflow for i in arr.items)
        assert sum(len(i.boxes) for i in arr.items) == q


def test_walk_direct_free_space_shows_the_lane(client, db):
    """Espaço livre: o cartão mostra a faixa de que o saldo precisa (40 cm de 100), sem % de ocupação."""
    from models import Branch, Product, ShelfLevel, StockItem, StorageLocation, StructureType
    from services.arrange_walk import walk_items
    from services.structure_service import apply_structure

    br = Branch(code="AWF", name="Livre")
    st = StructureType(code="AWF-E", name="E", width=Decimal(100), depth=Decimal(30), height=Decimal(60), levels=2,
                       level_height=Decimal(25), first_level_cm=Decimal(0), level_heights=[25, 25])
    p = Product(sku="AWF-P", name="Peça", height=Decimal(10), width=Decimal(10), length=Decimal(10))
    db.add_all([br, st, p])
    db.flush()
    locs = [StorageLocation(branch_id=br.id, aisle="A", bay="01", level="1", position=str(i), compartment="",
                            address=f"AWF-1-{i}") for i in (1, 2)]
    db.add_all(locs)
    db.flush()
    apply_structure(db, [(br.id, None, "A", "01")], st)
    for sl in db.query(ShelfLevel).filter_by(branch_id=br.id):
        sl.direct, sl.direct_space = True, "free"
    db.add(StockItem(location_id=locs[0].id, product_id=p.id, quantity=Decimal(20)))
    db.commit()
    (it,), _n = walk_items(db, [locs[0].id])
    b = it["bins"][0]
    assert b["fill"] is None and not b["over"] and "faixa de 40 cm de 100 cm" in b["level"]
    d = client.get(b["url"].replace("/packing/3d?", "/packing/data?")).json()
    assert d["w"] == 40 and len(d["items"][0]["boxes"]) == 20


def test_walk_balance_filter_and_empty_addresses(client, db):
    """Com saldo (padrão), sem saldo (endereços vazios, com bins ou diretos na estrutura) e todos; "Está vazio" tira o
    endereço dos pendentes até entrar saldo. Com busca de SKU, conta o saldo do SKU buscado."""
    import json
    import re

    from models import (BinType, Branch, LocationBin, Product, ShelfLevel, StockItem, StockPolicy, StorageLocation,
                        StructureType)
    from services.bin_content_service import refresh_contents
    from services.structure_service import apply_structure

    br = Branch(code="AWB", name="Saldo")
    bt = BinType(code="AWB-B", name="Bin", height=Decimal(20), width=Decimal(30), length=Decimal(40))
    st = StructureType(code="AWB-E", name="E", width=Decimal(100), depth=Decimal(30), height=Decimal(30), levels=1,
                       level_height=Decimal(25), first_level_cm=Decimal(0), level_heights=[25])
    p, z = [Product(sku=s, name="x", height=Decimal(5), width=Decimal(5), length=Decimal(5)) for s in ("AWB-P", "AWB-Z")]
    db.add_all([br, bt, st, p, z])
    db.flush()
    full, empty, direct, nothing = [StorageLocation(branch_id=br.id, aisle="A", bay=b, level="1", position="1", compartment="",
                                                    address=f"AWB-{b}") for b in ("01", "02", "03", "04")]
    db.add_all([full, empty, direct, nothing])  # nothing: sem bin nem direto, não há o que arrumar
    db.flush()
    db.add_all([LocationBin(location_id=x.id, bin_type_id=bt.id, quantity=1) for x in (full, empty)])
    apply_structure(db, [(br.id, None, "A", "03")], st)
    for sl in db.query(ShelfLevel).filter_by(branch_id=br.id, bay="03"):
        sl.direct = True
    db.add_all([StockItem(location_id=full.id, product_id=p.id, quantity=Decimal(4)),
                StockPolicy(product_id=z.id, branch_id=br.id, default_location_id=full.id)])
    db.flush()
    refresh_contents(db, [full.id])
    db.commit()

    def items(extra=""):
        r = client.get(f"/locations/arrange-walk?branch_id={br.id}{extra}")
        assert r.status_code == 200
        return json.loads(re.search(r"const ITEMS = (\[.*?\]);\n", r.text).group(1))

    addr = lambda extra="": [x["address"] for x in items(extra)]  # noqa: E731
    assert addr() == ["AWB-01"]
    assert addr("&balance=without") == ["AWB-02", "AWB-03"]
    assert addr("&balance=all") == ["AWB-01", "AWB-02", "AWB-03"]
    assert addr("&balance=without&status=issues") == []
    # o endereço padrão do Z tem saldo, mas não do Z
    assert addr("&sku=AWB-Z") == [] and addr("&sku=AWB-Z&balance=without") == ["AWB-01"]
    assert addr("&sku=AWB-P") == ["AWB-01"] and addr("&sku=AWB-P&balance=without") == []

    # conferido vazio: sai dos pendentes; desfazer volta
    it = items("&balance=without")[0]
    assert it["empty"] and it["bins"] == [] and not it["checked"]
    done = lambda **k: client.post("/locations/arrange-walk/set", json={"location_id": empty.id, **k})  # noqa: E731
    prev = done(sig=it["sig"]).json()["prev"]
    assert addr("&balance=without") == ["AWB-03"]
    assert [x["checked"] for x in items("&balance=without&status=all")] == [True, False]
    done(restore=prev)
    assert addr("&balance=without") == ["AWB-02", "AWB-03"]
    # entrou e saiu saldo: precisa conferir de novo
    done(sig=it["sig"])
    si = StockItem(location_id=empty.id, product_id=p.id, quantity=Decimal(2))
    db.add(si)
    db.flush()
    refresh_contents(db, [empty.id])
    db.commit()
    assert done(sig=it["sig"]).status_code == 409  # a lista aberta dizia vazio
    db.delete(si)
    db.flush()
    refresh_contents(db, [empty.id])
    db.commit()
    assert addr("&balance=without") == ["AWB-02", "AWB-03"]
