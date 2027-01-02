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


def test_movement_is_split_by_the_stock_of_each_address(sess):
    from services.heat_map import heat

    br, _w = _branch(sess, "HM1", [("A-01-1", "x", 30), ("A-02-1", "x", 10), ("A-01-2", "y", 5), ("A-02-1", "z", 0),
                                   ("A-02-2", "z", 0), ("A-03-1", "x", 0)],
                     {**ORDERS, "skus": {"x": [40, 400], "y": [6, 7], "z": [10, 20], "sem": [3, 9]}})
    h = heat(sess, br.id, None)
    # x: 30 e 10 de 40 em saldo (o endereço zerado não recebe); z: sem saldo em nenhum, metade em cada
    assert h["by"] == {"A-01-1": [30, 300], "A-02-1": [15, 110], "A-01-2": [6, 7], "A-02-2": [5, 10]}
    assert h["bays"] == {"A-01": [36, 307], "A-02": [20, 120]}
    assert h["max"] == {"address": [30, 300], "bay": [36, 307]} and not h["shared"]
    assert h["lost"] == [3, 9]  # SKU sem endereço
    assert h["lines"] and h["days"] == 10 and h["periods"] == [["2026-01-01", "2026-01-10"]]


def test_each_warehouse_shows_its_part(sess):
    from services.heat_map import heat

    br, w = _branch(sess, "HM2", [("A-01-1", "x", 10), ("B-01-1", "x", 30)], {**ORDERS, "skus": {"x": [8, 80]}},
                    wh={"A": "W1", "B": "W2"})
    assert heat(sess, br.id, w["W1"])["by"] == {"A-01-1": [2, 20]}
    assert heat(sess, br.id, w["W2"])["by"] == {"B-01-1": [6, 60]}


def test_history_by_column_has_only_units(sess):
    from services.heat_map import heat

    br, _w = _branch(sess, "HM3", [("A-01-1", "x", 1)], {"kind": "column", "skus": {"x": [70, 70]}})
    h = heat(sess, br.id, None)
    assert h["by"] == {"A-01-1": [0, 70]} and h["lines"] is False and h["days"] is None


def test_says_why_there_is_no_map(sess):
    from services.heat_map import heat

    br, _w = _branch(sess, "HM4", [("A-01-1", "x", 1)], None)
    assert "Importe o histórico" in heat(sess, br.id, None)["error"]
    br, _w = _branch(sess, "HM5", [("A-01-1", "x", 1)], {**ORDERS, "skus": {"outro": [1, 1]}})
    assert "Nenhum SKU com saída" in heat(sess, br.id, None)["error"]


def test_reference_scale_replaces_the_own(sess):
    from services.heat_map import heat

    br, _w = _branch(sess, "HM6", [("A-01-1", "x", 1), ("A-01-2", "y", 1)], {**ORDERS, "skus": {"x": [4, 8], "y": [1, 1]}})
    ref = {"HM6-x": [((None, "A", "01", "A-01-1"), 0.5), ((None, "A", "02", "A-02-1"), 0.5)]}
    h = heat(sess, br.id, None, ref)
    assert h["max"] == {"address": [2, 4], "bay": [2, 4]} and h["shared"] and h["by"]["A-01-1"] == [4, 8]


def _flow(db, br, flow):
    from datetime import date

    from models import PickHistory

    h = db.query(PickHistory).filter_by(branch_id=br.id).one()
    h.flow = {f"{br.code}-{s}": [[date(2026, 1, d).toordinal(), *v] for d, *v in e] for s, e in flow.items()}
    db.flush()


def test_period_counts_only_its_days(sess):
    from datetime import date

    from services.heat_map import heat

    br, _w = _branch(sess, "HM8", [("A-01-1", "x", 3), ("A-02-1", "x", 1), ("A-01-2", "y", 1)],
                     {**ORDERS, "skus": {"x": [7, 70], "y": [5, 9]}})
    _flow(sess, br, {"x": [[1, 10, 10, 1], [4, 20, 20, 2], [6, 20, 10, 2]], "y": [[6, 4, 4, 1], [10, 5, 1, 4]]})
    h = heat(sess, br.id, None, period=(date(2026, 1, 4), date(2026, 1, 6)))  # as duas pontas contam
    assert h["by"] == {"A-01-1": [3, 30], "A-02-1": [1, 10], "A-01-2": [1, 4]}
    assert h["max"] == {"address": [3, 30], "bay": [4, 34]} and h["lines"]
    assert h["days"] == 3 and h["periods"] == [["2026-01-04", "2026-01-06"]]
    assert h["undated"] == [2, 20]  # x: 7 linhas e 70 un. na base, 5 e 50 com data
    empty = heat(sess, br.id, None, period=(date(2026, 1, 2), date(2026, 1, 3)))
    assert empty["by"] == {} and empty["max"] == {"address": [0, 0], "bay": [0, 0]}
    whole = heat(sess, br.id, None)
    assert whole["undated"] == [0, 0] and whole["range"] == {"from": "2026-01-01", "to": "2026-01-10"}


def test_period_without_lines_per_day_has_only_units(sess):
    from datetime import date

    from services.heat_map import heat

    br, _w = _branch(sess, "HM9", [("A-01-1", "x", 3)], {**ORDERS, "skus": {"x": [2, 30]}})
    _flow(sess, br, {"x": [[1, 10, 10], [4, 20, 20]]})  # salvo antes de as linhas entrarem
    h = heat(sess, br.id, None, period=(date(2026, 1, 1), date(2026, 1, 1)))
    assert h["by"] == {"A-01-1": [0, 10]} and h["lines"] is False and h["undated"] == [0, 0]
    assert heat(sess, br.id, None)["lines"] is True


def test_period_says_why_it_is_not_available(sess):
    from datetime import date

    from services.heat_map import heat

    p = (date(2026, 1, 1), date(2026, 1, 2))
    br, _w = _branch(sess, "HMA", [("A-01-1", "x", 3)], {**ORDERS, "skus": {"x": [2, 30]}})
    assert "antes das saídas por dia" in heat(sess, br.id, None)["range"]["error"]
    assert "antes das saídas por dia" in heat(sess, br.id, None, period=p)["error"]
    br, _w = _branch(sess, "HMB", [("A-01-1", "x", 3)], {"kind": "column", "skus": {"x": [30, 30]}})
    assert "não tem a data" in heat(sess, br.id, None)["range"]["error"]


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
    assert d["heat"]["bays"] == {"A-01": [4, 8], "A-02": [1, 1]} and d["heat"]["keys"] == [m["code"] for m in d["modules"]]
    assert "heat" not in client.get(f"/layout/plan/plan3d.json?{q}&basis=max").json()
    html = client.get(f"/layout/plan/3d?{q}").text
    for i in ("nkHlOcc", "nkHlHeat", "nkHlOff", "nkHeatMeas", "nkHeatTop", "nkHeatFloor", "nkHeatPer", "nkHeatFrom", "nkHeatTo"):
        assert f'id="{i}"' in html, i
    _flow(db, br, {"x": [[2, 3, 3, 1]]})
    db.commit()
    p = f"/layout/plan/heat3d.json?{q}"
    assert client.get(f"{p}&start=2026-01-02&end=2026-01-02").json()["by"] == {"A-01-1": [1, 3]}
    for bad in ("", "&start=2026-01-02&end=2026-01-01", "&start=x&end=2026-01-01"):
        assert client.get(p + bad).status_code == 400, bad
    assert client.get("/layout/plan/heat3d.json?branch_id=999999&start=2026-01-02&end=2026-01-02").status_code == 404
