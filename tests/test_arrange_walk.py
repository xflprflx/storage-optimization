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
