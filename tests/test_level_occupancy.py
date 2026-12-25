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


def _raw(db, br, basis=None):
    from services.branch_layout import auto_layout, build, clean, layout_3d, scope_bays
    from services.level_occupancy import level_stock

    bays = scope_bays(db, br.id, None)
    return layout_3d(db, build(clean(auto_layout(bays)), bays, with_net=True), br.id, None, None,
                     level_stock(db, br.id, None, basis) if basis else None)


def test_layout_3d_draws_the_level_in_the_same_bins(sess):
    """Estoque representado: as bins são as mesmas, na mesma ordem; o conteúdo, a ocupação e o SKU são os do nível."""
    br, bt = _branch(sess, "LVO7", {("a", "1"): 5, ("b", "3"): 7}, {"a": ("2", 4, 18)}, locations=("1", "2", "3"))
    now, mx = _raw(sess, br), _raw(sess, br, "max")
    assert [b[:7] + b[8:10] for b in mx["bins"]] == [b[:7] + b[8:10] for b in now["bins"]]
    assert mx["bin_seq"] == now["bin_seq"]
    content = lambda d: {a[-3]: e["items"] for a, e in d["stock"].items()}  # noqa: E731
    a, b = "LVO7-a", "LVO7-b"
    assert content(now) == {"1": [[a, 5.0, 5.0]], "3": [[b, 7.0, 7.0]]}
    # o nível entra no endereço padrão (vazio hoje); o saldo dos outros endereços continua
    assert content(mx) == {"1": [[a, 5.0, 5.0]], "2": [[a, 18.0, 18.0]], "3": [[b, 7.0, 7.0]]}
    assert _qty(mx["stock"]["A-01-2-1"]) == {"0:1": [(a, 9.0, 10)], "0:2": [(a, 9.0, 10)]}
    of = lambda d: {(x[9][-3], x[10], x[7]) for x in d["bins"]}  # noqa: E731
    assert of(now) == {("1", a, 25.0), ("2", "", None), ("3", b, 35.0)}
    assert of(mx) == {("1", a, 25.0), ("2", a, 90.0), ("3", b, 35.0)}


def test_layout_3d_draws_the_level_directly_on_the_structure(client, db):
    """Endereço sem bin em nível direto: o bloco tem a faixa de que o nível precisa (20 peças = 10 cm), mesmo sem
    saldo no endereço."""
    from models import Product, StockPolicy
    from tests.test_direct_arrangement import _stock

    br, locs = _stock(db, "LVO8", "free")
    p = db.query(Product).filter_by(sku="LVO8-any").one()
    db.add(StockPolicy(branch_id=br.id, product_id=p.id, default_location_id=locs[("2", "2")], min_level=D(15),
                       max_level=D(60)))
    db.commit()
    lanes = lambda d: {b[9]: b[3] for b in d["bins"] if d["types"][b[6]].get("direct")}  # noqa: E731
    one, two = "LVO8-S-01-2-1", "LVO8-S-01-2-2"
    now, mn, mx = _raw(db, br), _raw(db, br, "min"), _raw(db, br, "max")
    assert lanes(now) == {one: 20.0}
    assert lanes(mn) == {one: 20.0, two: 10.0}
    assert lanes(mx) == {one: 20.0, two: 30.0}
    assert mx["stock"][two]["items"] == [["LVO8-any", 60.0, 60.0]]


def test_plan3d_endpoint_with_the_level(client, db):
    from models import BranchLayout
    from services.branch_layout import auto_layout, clean, scope_bays

    br, bt = _branch(db, "LVO9", {("a", "1"): 12, ("b", "1"): 1}, {"a": ("1", 4, 30)})
    bid = br.id
    db.commit()
    db.add(BranchLayout(branch_id=bid, warehouse_id=None, data=clean(auto_layout(scope_bays(db, bid, None)))))
    db.commit()
    url = f"/layout/plan/plan3d.json?branch_id={bid}&warehouse_id=none"
    now, mn = client.get(url).json(), client.get(url + "&basis=min").json()
    assert "level" not in now and now["stock"]["A-01-1-1"]["items"] == [["LVO9-a", 12.0, 12.0], ["LVO9-b", 1.0, 1.0]]
    assert mn["level"] == {"applied": 1, "missing": ["LVO9-b"]}
    assert mn["stock"]["A-01-1-1"]["items"] == [["LVO9-a", 4.0, 4.0], ["LVO9-b", 1.0, 1.0]]
    html = client.get(f"/layout/plan/3d?branch_id={bid}&warehouse_id=none").text
    assert 'id="nkView"' in html
