"""Mapa de calor do 3D: a movimentação do histórico (por SKU) dividida pelos endereços, a soma por estante e a escala da
filial real na filial fictícia."""
from decimal import Decimal as D

import pytest


@pytest.fixture
def sess(db):
    yield db
    db.rollback()


def _branch(db, code, stock, data, wh=None):
    """`stock`: [(endereço "corredor-estante-nível", SKU, saldo)]; `wh`: {corredor: armazém}."""
    from models import Branch, PickHistory, Product, StockItem, StorageLocation, Warehouse

    br = Branch(code=code, name=code)
    db.add(br)
    db.flush()
    whs, locs, prods = {}, {}, {}
    for w in sorted(set((wh or {}).values())):
        whs[w] = Warehouse(code=f"{code}-{w}", name=w)
        db.add(whs[w])
    db.flush()
    for a, sku, q in stock:
        if a not in locs:
            aisle, bay, level = a.split("-")
            w = (wh or {}).get(aisle)
            locs[a] = StorageLocation(branch_id=br.id, warehouse_id=whs[w].id if w else None, aisle=aisle, bay=bay,
                                      level=level, position="1", address=a)
            db.add(locs[a])
        if sku not in prods:
            prods[sku] = Product(sku=f"{code}-{sku}", name=sku, height=D(10), width=D(10), length=D(10))
            db.add(prods[sku])
        db.flush()
        db.add(StockItem(location_id=locs[a].id, product_id=prods[sku].id, quantity=D(q)))
    if data is not None:
        db.add(PickHistory(branch_id=br.id, filename="h.xlsx",
                           data={**data, "skus": {f"{code}-{s}": v for s, v in data["skus"].items()}}))
    db.flush()
    return br, {k: w.id for k, w in whs.items()}


ORDERS = {"kind": "orders", "orders": 50, "dates": ["2026-01-01", "2026-01-10"]}
MODS = [{"code": "A-01"}, {"code": "A-02"}, {"code": "A-03"}]


def test_movement_is_split_by_the_stock_of_each_address(sess):
    from services.heat_map import heat

    br, _w = _branch(sess, "HM1", [("A-01-1", "x", 30), ("A-02-1", "x", 10), ("A-01-2", "y", 5), ("A-02-1", "z", 0),
                                   ("A-02-2", "z", 0), ("A-03-1", "x", 0)],
                     {**ORDERS, "skus": {"x": [40, 400], "y": [6, 7], "z": [10, 20], "sem": [3, 9]}})
    h = heat(sess, br.id, None, MODS)
    # x: 30 e 10 de 40 em saldo (o endereço zerado não recebe); z: sem saldo em nenhum, metade em cada
    assert h["by"] == {"A-01-1": [30, 300], "A-02-1": [15, 110], "A-01-2": [6, 7], "A-02-2": [5, 10]}
    assert h["mods"] == [[36, 307], [20, 120], [0, 0]]
    assert h["max"] == {"address": [30, 300], "bay": [36, 307]} and not h["shared"]
    assert h["lost"] == [3, 9]  # SKU sem endereço
    assert h["lines"] and h["days"] == 10 and h["periods"] == [["2026-01-01", "2026-01-10"]]


def test_each_warehouse_shows_its_part(sess):
    from services.heat_map import heat, scales

    br, w = _branch(sess, "HM2", [("A-01-1", "x", 10), ("B-01-1", "x", 30)], {**ORDERS, "skus": {"x": [8, 80]}},
                    wh={"A": "W1", "B": "W2"})
    assert heat(sess, br.id, w["W1"], MODS)["by"] == {"A-01-1": [2, 20]}
    assert heat(sess, br.id, w["W2"], MODS)["by"] == {"B-01-1": [6, 60]}
    assert scales(sess, br.id) == {w["W1"]: {"address": [2, 20], "bay": [2, 20]}, w["W2"]: {"address": [6, 60], "bay": [6, 60]}}


def test_history_by_column_has_only_units(sess):
    from services.heat_map import heat

    br, _w = _branch(sess, "HM3", [("A-01-1", "x", 1)], {"kind": "column", "skus": {"x": [70, 70]}})
    h = heat(sess, br.id, None, MODS)
    assert h["by"] == {"A-01-1": [0, 70]} and h["lines"] is False and h["days"] is None


def test_says_why_there_is_no_map(sess):
    from services.heat_map import heat

    br, _w = _branch(sess, "HM4", [("A-01-1", "x", 1)], None)
    assert "Importe o histórico" in heat(sess, br.id, None, MODS)["error"]
    br, _w = _branch(sess, "HM5", [("A-01-1", "x", 1)], {**ORDERS, "skus": {"outro": [1, 1]}})
    assert "Nenhum SKU com saída" in heat(sess, br.id, None, MODS)["error"]


def test_reference_scale_replaces_the_own(sess):
    from services.heat_map import heat

    br, _w = _branch(sess, "HM6", [("A-01-1", "x", 1), ("A-01-2", "y", 1)], {**ORDERS, "skus": {"x": [4, 8], "y": [1, 1]}})
    ref = {None: {"address": [2, 3], "bay": [2, 4]}}
    h = heat(sess, br.id, None, MODS, ref)
    assert h["max"] == ref[None] and h["shared"] and h["by"]["A-01-1"] == [4, 8]


def test_3d_data_and_controls(client, db):
    from models import BranchLayout
    from services.branch_layout import auto_layout, clean, scope_bays

    br, _w = _branch(db, "HM7", [("A-01-1", "x", 3), ("A-02-1", "y", 1)], {**ORDERS, "skus": {"x": [4, 8], "y": [1, 1]}})
    db.add(BranchLayout(branch_id=br.id, warehouse_id=None, data=clean(auto_layout(scope_bays(db, br.id, None)))))
    bid = br.id
    db.commit()
    q = f"branch_id={bid}&warehouse_id=none"
    d = client.get(f"/layout/plan/plan3d.json?{q}").json()
    assert d["heat"]["by"] == {"A-01-1": [4, 8], "A-02-1": [1, 1]}
    assert dict(zip([m["code"] for m in d["modules"]], d["heat"]["mods"])) == {"A-01": [4, 8], "A-02": [1, 1]}
    assert "heat" not in client.get(f"/layout/plan/plan3d.json?{q}&basis=max").json()
    html = client.get(f"/layout/plan/3d?{q}").text
    for i in ("nkHlOcc", "nkHlHeat", "nkHlOff", "nkHeatMeas", "nkHeatTop", "nkHeatFloor"):
        assert f'id="{i}"' in html, i
