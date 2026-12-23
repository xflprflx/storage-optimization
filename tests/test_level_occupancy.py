"""Destacar ocupação no 3D pelo saldo atual, pelo nível mínimo ou pelo nível máximo (services/level_occupancy.py)."""
from decimal import Decimal as D

import pytest


def _branch(db, px, stock, policies, locations=("1",), bins=2):
    """Filial com `locations` (níveis) de `bins` bins em que cabem 10 un. `stock` = {(sku, nível): qtd};
    `policies` = {sku: (nível do endereço padrão ou None, min, max)}."""
    from models import BinType, Branch, LocationBin, Product, StockItem, StockPolicy, StorageLocation
    from services.bin_content_service import refresh_contents

    br = Branch(code=px, name=px)
    bt = BinType(code=f"{px}-B", name="B", height=D(10), width=D(20), length=D(50))  # 10 L
    db.add_all([br, bt])
    db.flush()
    skus = sorted({s for s, _l in stock} | set(policies))
    prods = {s: Product(sku=f"{px}-{s}", name=s, height=D(10), width=D(10), length=D(10)) for s in skus}  # 1 L
    locs = {lv: StorageLocation(branch_id=br.id, aisle="A", bay="01", level=lv, position="1", address=f"A-01-{lv}-1")
            for lv in locations}
    db.add_all([*prods.values(), *locs.values()])
    db.flush()
    db.add_all([LocationBin(location_id=x.id, bin_type_id=bt.id, quantity=bins) for x in locs.values()])
    db.add_all([StockItem(product_id=prods[s].id, location_id=locs[lv].id, quantity=q) for (s, lv), q in stock.items()])
    db.add_all([StockPolicy(branch_id=br.id, product_id=prods[s].id, default_location_id=locs[lv].id if lv else None,
                            min_level=mn, max_level=mx) for s, (lv, mn, mx) in policies.items()])
    db.flush()
    refresh_contents(db, [x.id for x in locs.values()])
    return br, bt


@pytest.fixture()
def sess(db):
    yield db
    db.rollback()


def _qty(entry):
    return {k: [(i[0], i[1], i[3]) for i in v["items"]] for k, v in entry["per"].items()}


def test_levels_replace_the_stock_and_fill_the_bins(sess):
    from services.level_occupancy import level_stock_3d

    br, bt = _branch(sess, "LVO1", {("a", "1"): 12}, {"a": ("1", 4, 30)})
    mx = level_stock_3d(sess, br.id, None, "max")
    assert _qty(mx["stock"]["A-01-1-1"]) == {f"{bt.id}:1": [("LVO1-a", 15.0, 10)], f"{bt.id}:2": [("LVO1-a", 15.0, 10)]}
    assert (mx["applied"], mx["missing"]) == (1, [])
    mn = level_stock_3d(sess, br.id, None, "min")  # menor que o saldo: vale o nível
    assert sum(i[1] for v in mn["stock"]["A-01-1-1"]["per"].values() for i in v["items"]) == 4


def test_without_level_keeps_the_stock(sess):
    from services.level_occupancy import level_stock_3d

    br, bt = _branch(sess, "LVO2", {("a", "1"): 5, ("b", "1"): 3, ("c", "2"): 7},
                     {"a": ("1", None, 8), "b": ("1", 2, 0)}, locations=("1", "2"))
    r = level_stock_3d(sess, br.id, None, "max")
    assert list(r["stock"]) == ["A-01-1-1"]  # o nível 2 não tem SKU com nível: vale o saldo atual
    assert r["stock"]["A-01-1-1"]["items"] == [["LVO2-a", 8.0, 8.0], ["LVO2-b", 3.0, 3.0]]
    assert (r["applied"], r["missing"]) == (1, ["LVO2-b", "LVO2-c"])


def test_level_goes_to_the_default_or_only_location(sess):
    from services.level_occupancy import level_stock_3d

    br, bt = _branch(sess, "LVO3", {("a", "2"): 5, ("b", "2"): 1, ("c", "1"): 2, ("c", "2"): 2},
                     {"a": ("1", None, 9), "b": (None, None, 6), "c": (None, None, 50)}, locations=("1", "2"), bins=3)
    r = level_stock_3d(sess, br.id, None, "max")
    # a: padrão no nível 1, sem saldo lá; b: sem padrão, só no nível 2; c: sem padrão e em dois endereços = saldo
    assert r["stock"]["A-01-1-1"]["items"] == [["LVO3-a", 9.0, 9.0], ["LVO3-c", 2.0, 2.0]]
    assert r["stock"]["A-01-2-1"]["items"] == [["LVO3-a", 5.0, 5.0], ["LVO3-b", 6.0, 6.0], ["LVO3-c", 2.0, 2.0]]
    assert (r["applied"], r["missing"]) == (2, ["LVO3-c"])


def test_overflow_out_leaves_the_excess_outside(sess, settings):
    from services.level_occupancy import level_stock_3d

    settings.save(sess, {**settings.DEFAULTS, "arr_overflow": "out"})
    br, bt = _branch(sess, "LVO4", {("a", "1"): 12}, {"a": ("1", 4, 30)})
    e = level_stock_3d(sess, br.id, None, "max")["stock"]["A-01-1-1"]
    assert _qty(e) == {f"{bt.id}:1": [("LVO4-a", 10.0, 10)], f"{bt.id}:2": [("LVO4-a", 10.0, 10)]}
    assert e["out"] == [["LVO4-a", 10.0, 10.0]]


def test_same_level_as_stock_matches_the_current_content(sess):
    """Com o nível igual ao saldo, a distribuição é a do conteúdo presumido de hoje."""
    from sqlalchemy import select

    from models import BinContent, StorageLocation
    from services.level_occupancy import level_stock_3d

    br, bt = _branch(sess, "LVO5", {("a", "1"): 17, ("b", "1"): 6}, {"a": ("1", 17, 17), "b": ("1", 6, 6)}, bins=4)
    now = sorted((c.seq, c.product.sku, float(c.quantity)) for c in sess.scalars(
        select(BinContent).join(StorageLocation, StorageLocation.id == BinContent.location_id)
        .where(StorageLocation.branch_id == br.id)))
    e = level_stock_3d(sess, br.id, None, "max")["stock"]["A-01-1-1"]
    assert sorted((int(k.split(":")[1]), i[0], i[1]) for k, v in e["per"].items() for i in v["items"]) == now


def test_endpoint(client, db):
    br, bt = _branch(db, "LVO6", {("a", "1"): 12}, {"a": ("1", 4, 30)})
    bid = br.id
    db.commit()
    r = client.get(f"/layout/plan/levels3d.json?branch_id={bid}&warehouse_id=none&basis=min")
    assert r.status_code == 200 and r.json()["stock"]["A-01-1-1"]["items"] == [["LVO6-a", 4.0, 4.0]]
    assert client.get("/layout/plan/levels3d.json?branch_id=999999").status_code == 404
    html = client.get(f"/layout/plan/3d?branch_id={bid}&warehouse_id=none").text
    assert 'id="nkHlBasis"' in html and f"/layout/plan/levels3d.json?branch_id={bid}" in html
