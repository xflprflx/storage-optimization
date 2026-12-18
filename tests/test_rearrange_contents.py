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


@pytest.fixture()
def one(client):
    """Filial RB, 1 endereço com 1 bin 19,5 × 29,5 × 47,5 e 200 peças 5 × 10,3 × 3,2: grade = 108, combinado = 120."""
    from database import SessionLocal
    from models import BinType, Branch, LocationBin, Product, StockItem, StorageLocation

    with SessionLocal() as db:
        br = Branch(code="RB", name="Rearranjo B")
        bt = BinType(code="RB-B", name="Bin RB", height=Decimal("19.5"), width=Decimal("29.5"), length=Decimal("47.5"))
        db.add_all([br, bt])
        db.flush()
        p = Product(sku="RB-P", name="Peça", height=Decimal(5), width=Decimal("10.3"), length=Decimal("3.2"))
        db.add(p)
        db.flush()
        loc = StorageLocation(branch_id=br.id, aisle="R", bay="02", level="1", position="1", compartment="",
                              address="R-02-1-1")
        db.add(loc)
        db.flush()
        db.add(LocationBin(location_id=loc.id, bin_type_id=bt.id, quantity=1))
        db.add(StockItem(location_id=loc.id, product_id=p.id, quantity=Decimal(200)))
        db.commit()
        out = {"b": br.id, "bt": bt.id, "p": p.id, "l": loc.id}
    yield out
    from models import BinContent
    from services import app_settings

    with SessionLocal() as db:
        db.query(BinContent).filter_by(location_id=out["l"]).delete(synchronize_session=False)
        db.query(LocationBin).filter_by(location_id=out["l"]).delete(synchronize_session=False)
        db.query(StockItem).filter_by(location_id=out["l"]).delete(synchronize_session=False)
        db.query(StorageLocation).filter_by(id=out["l"]).delete()
        db.query(Product).filter_by(id=out["p"]).delete()
        db.query(BinType).filter_by(id=out["bt"]).delete()
        db.query(Branch).filter_by(id=out["b"]).delete()
        db.commit()
        app_settings.save(db, {"arr_rotation": "upright", "arr_combine": True, "arr_overflow": "in"})


def _run(client, one, **opts):
    data = {"scope_rearr": "filtered", "f_branch_id": str(one["b"])}
    data.update(opts)
    client.post("/locations/rearrange", data=data)
    return _contents(one["l"])


def test_rearrange_overflow_and_fit_options(client, one):
    assert _run(client, one, arr_overflow="in") == [(1, 200.0, True)]  # tudo na bin (acima de 100%)
    assert _run(client, one, arr_overflow="out") == [(1, 120.0, True)]  # até o topo, combinado
    assert _run(client, one, arr_overflow="out", arr_combine="0") == [(1, 108.0, True)]  # grade 9 × 4 × 3
    from services import app_settings

    assert app_settings.arr_options() == ("upright", False, "out")  # as escolhas ficam salvas
    html = client.get(f"/locations/{one['l']}/edit").text
    assert "mix=0" in html  # o arranjo das unidades do endereço usa o mesmo encaixe


def test_open_top_bin_follows_the_options(client):
    from services.packing import arrange

    a = arrange("G", (19.5, 29.5, 47.5), [("P", 200, (5, 10.3, 3.2))], "upright", combine=False)
    assert a.items[0].per_bin == 108 and not a.items[0].mixed
