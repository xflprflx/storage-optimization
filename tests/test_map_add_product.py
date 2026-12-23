"""Mapa do estoque: adicionar produto em um ou mais níveis (criando o endereço que falta) e marcar o nível como direto."""
from decimal import Decimal

import pytest


@pytest.fixture()
def shelf(client):
    """Estante P-01, níveis 01 a 03: 01 e 02 com endereço (posição 01), 03 sem endereço; 01 e 03 diretos."""
    from database import SessionLocal
    from models import Branch, Product, ShelfLevel, StockItem, StockPolicy, StorageLocation
    from services import map_edit

    map_edit._UNDO.clear()
    with SessionLocal() as db:
        br = Branch(code="MAP", name="Adicionar produto")
        prods = [Product(sku="MAP-A", name="A", handling="direct"), Product(sku="MAP-B", name="B", handling="bin")]
        db.add_all([br, *prods])
        db.flush()
        locs = [StorageLocation(branch_id=br.id, aisle="P", bay="01", level=lv, position="01", compartment="",
                                address=f"P-01-{lv}-01") for lv in ("01", "02")]
        lvls = [ShelfLevel(branch_id=br.id, aisle="P", bay="01", level=lv, notes="", direct=lv != "02")
                for lv in ("01", "02", "03")]
        db.add_all(locs + lvls)
        db.commit()
        ids = {"b": br.id, "l1": locs[0].id, "l2": locs[1].id, "s2": lvls[1].id, "a": prods[0].id}
        pids = [p.id for p in prods]
    yield ids
    with SessionLocal() as db:
        lids = [x.id for x in db.query(StorageLocation).filter_by(branch_id=ids["b"])]
        db.query(StockPolicy).filter_by(branch_id=ids["b"]).delete()
        db.query(StockItem).filter(StockItem.location_id.in_(lids)).delete(synchronize_session=False)
        db.query(StorageLocation).filter_by(branch_id=ids["b"]).delete()
        db.query(ShelfLevel).filter_by(branch_id=ids["b"]).delete()
        db.query(Product).filter(Product.id.in_(pids)).delete(synchronize_session=False)
        db.query(Branch).filter_by(id=ids["b"]).delete()
        db.commit()


def _add(client, s, items, sku="map-a", **extra):
    r = client.post("/layout/edit/bay/product", json={"branch_id": s["b"], "warehouse_id": "none", "bays": [["P", "01"]],
                                                      "sku": sku, "items": items, **extra})
    return r.status_code, r.json()


def _stock(db, s):
    from models import StockItem, StorageLocation

    db.expire_all()
    return {(x.product.sku, x.location.address): float(x.quantity)
            for x in db.query(StockItem).join(StorageLocation).filter(StorageLocation.branch_id == s["b"])}


def _default(db, s):
    from models import StockPolicy

    db.expire_all()
    pol = db.query(StockPolicy).filter_by(branch_id=s["b"], product_id=s["a"]).one_or_none()
    return pol and pol.default_location_id


def test_same_product_in_two_levels_creates_the_missing_address_and_undoes(client, db, shelf):
    from models import StorageLocation

    code, j = _add(client, shelf, [{"location_id": shelf["l1"], "qty": "10"}, {"level": "03", "qty": "2,5"}])
    assert (code, j["level"]) == (200, "success"), j
    assert _stock(db, shelf) == {("MAP-A", "P-01-01-01"): 10, ("MAP-A", "P-01-03-01"): 2.5}
    assert "P-01-03-01" in j["msg"] and _default(db, shelf) == shelf["l1"]
    assert db.query(StorageLocation).filter_by(address="P-01-03-01", branch_id=shelf["b"]).one().is_occupied
    assert client.post("/layout/edit/undo").json()["ok"]
    assert _stock(db, shelf) == {} and _default(db, shelf) is None
    assert {x.address for x in db.query(StorageLocation).filter_by(branch_id=shelf["b"])} == {"P-01-01-01", "P-01-02-01"}
    assert not db.get(StorageLocation, shelf["l1"]).is_occupied


def test_adding_again_sums_and_undo_goes_back_one_step(client, db, shelf):
    _add(client, shelf, [{"location_id": shelf["l1"], "qty": "10"}])
    code, j = _add(client, shelf, [{"location_id": shelf["l1"], "qty": "5"}])
    assert code == 200 and "15" in j["msg"] and _stock(db, shelf) == {("MAP-A", "P-01-01-01"): 15}
    client.post("/layout/edit/undo")
    assert _stock(db, shelf) == {("MAP-A", "P-01-01-01"): 10} and _default(db, shelf) == shelf["l1"]


@pytest.mark.parametrize("items, sku", [
    ([], "MAP-A"), ([{"level": "03", "qty": "0"}], "MAP-A"), ([{"level": "03", "qty": "x"}], "MAP-A"),
    ([{"level": "03", "qty": "1"}], "NAO-EXISTE"), (["03"], "MAP-A"),
    ([{"level": "03", "qty": "1"}, {"level": "09", "qty": "1"}], "MAP-A"),  # um erro: nada é gravado
    ([{"level": "03", "qty": "1"}, {"location_id": 999999, "qty": "1"}], "MAP-A"),
    ([{"level": "01", "qty": "1"}], "MAP-A")])  # o nível já tem endereço
def test_invalid_input_changes_nothing(client, db, shelf, items, sku):
    from models import StorageLocation

    code, j = _add(client, shelf, items, sku)
    assert code == 400 and j["undo"]["n"] == 0 and _stock(db, shelf) == {}
    assert db.query(StorageLocation).filter_by(branch_id=shelf["b"]).count() == 2


def test_warns_when_handling_does_not_match_the_level(client, shelf):
    assert "exige bin" in _add(client, shelf, [{"location_id": shelf["l1"], "qty": 1}], "MAP-B")[1]["msg"]
    assert "só direto" in _add(client, shelf, [{"location_id": shelf["l2"], "qty": 1}])[1]["msg"]
    assert "não tem bin" in _add(client, shelf, [{"location_id": shelf["l2"], "qty": 1}], "MAP-B")[1]["msg"]


def test_out_of_range_asks_before_saving(client, db, shelf, monkeypatch):
    from services import climate

    monkeypatch.setattr(climate, "range_problems", lambda *a, **k: ["muito quente"])
    items = [{"level": "03", "qty": 1}]
    code, j = _add(client, shelf, items)
    assert code == 409 and j["confirm"] and _stock(db, shelf) == {}
    code, j = _add(client, shelf, items, confirm_range=True)
    assert code == 200 and j["level"] == "warning" and _stock(db, shelf) == {("MAP-A", "P-01-03-01"): 1}


def test_level_panel_marks_direct_and_undoes(client, db, shelf):
    from models import ShelfLevel

    def direct():
        db.expire_all()
        return db.get(ShelfLevel, shelf["s2"]).direct

    assert client.post("/layout/edit/level", json={"sl_id": shelf["s2"], "direct": True}).status_code == 200 and direct()
    client.post("/layout/edit/level", json={"sl_id": shelf["s2"], "notes": "x"})  # sem o campo: fica como está
    assert direct()
    client.post("/layout/edit/undo")
    client.post("/layout/edit/undo")
    assert not direct()
