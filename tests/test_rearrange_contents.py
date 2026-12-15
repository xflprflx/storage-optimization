"""Refazer em lote o arranjo das bins (conteúdo presumido) com a capacidade atual, na lista de endereços."""
from decimal import Decimal

import pytest


@pytest.fixture()
def two(client):
    """Filial RA, dois endereços com 2 bins cada e 6 unidades: conteúdo desatualizado (tudo na bin 1), um presumido e
    um informado."""
    from database import SessionLocal
    from models import BinContent, BinType, Branch, LocationBin, Product, StockItem, StorageLocation

    with SessionLocal() as db:
        br = Branch(code="RA", name="Rearranjo")
        bt = BinType(code="RA-B", name="Bin RA", height=Decimal(20), width=Decimal(30), length=Decimal(40))
        db.add_all([br, bt])
        db.flush()
        p = Product(sku="RA-P", name="Peça", height=Decimal(5), width=Decimal(5), length=Decimal(5), weight=Decimal("0.1"))
        db.add(p)
        db.flush()
        ids = []
        for i, presumed in ((1, True), (2, False)):
            loc = StorageLocation(branch_id=br.id, aisle="R", bay="01", level=str(i), position="1", compartment="",
                                  address=f"R-01-{i}-1")
            db.add(loc)
            db.flush()
            db.add(LocationBin(location_id=loc.id, bin_type_id=bt.id, quantity=2))
            db.add(StockItem(location_id=loc.id, product_id=p.id, quantity=Decimal(6)))
            db.add(BinContent(location_id=loc.id, bin_type_id=bt.id, seq=1, product_id=p.id, quantity=Decimal(6),
                              presumed=presumed))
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


def _contents(lid):
    from database import SessionLocal
    from models import BinContent

    with SessionLocal() as db:
        return sorted((c.seq, float(c.quantity), c.presumed) for c in db.query(BinContent).filter_by(location_id=lid))


def test_rearrange_redoes_presumed_and_keeps_informed(client, two):
    r = client.post("/locations/rearrange", data={"scope_rearr": "filtered", "f_branch_id": str(two["b"])},
                    follow_redirects=False)
    assert r.status_code in (302, 303)
    assert _contents(two["l1"]) == [(1, 3.0, True), (2, 3.0, True)]  # dividido pelas 2 bins
    assert _contents(two["l2"]) == [(1, 6.0, False)]  # informado: fica

    client.post("/locations/rearrange", data={"scope_rearr": "filtered", "f_branch_id": str(two["b"]), "informed": "1"})
    assert _contents(two["l2"]) == [(1, 3.0, True), (2, 3.0, True)]


def test_rearrange_counts(client, two):
    from database import SessionLocal
    from services.bin_content_service import rearrange_contents

    with SessionLocal() as db:
        res = rearrange_contents(db, [two["l1"], two["l2"]])
        db.commit()
        assert res == {"total": 1, "changed": 1, "kept": 1}
        assert rearrange_contents(db, [two["l1"], two["l2"]]) == {"total": 1, "changed": 0, "kept": 1}


def test_rearrange_button_on_list(client, two):
    html = client.get(f"/locations?branch_id={two['b']}").text
    assert 'action="/locations/rearrange"' in html and 'name="scope_rearr"' in html
