"""Condição por SKU da quantidade considerada ("Quando saldo < mín, considere máx"), no Por endereço e no Pool."""
from decimal import Decimal

import pytest

from services.qty_rule import OPS, QtyRule, parse_rule, quantity

LOW = QtyRule("stock", "lt", "min", "max")  # saldo < mín -> máx
CAP = QtyRule("stock", "gt", "max", "max")  # saldo > máx -> máx (valor exato, abaixo do saldo)


@pytest.mark.parametrize("basis,rule,stock,mn,mx,want", [
    ("stock", LOW, 20, 50, 200, (200, None)),  # atende
    ("stock", LOW, 80, 50, 200, (80, None)),  # não atende: o padrão
    ("stock", LOW, 20, None, 200, (20, None)),  # sem mínimo não há comparação
    ("stock", LOW, 20, 0, 200, (20, None)),  # 0 = não cadastrado
    ("stock", LOW, 20, 50, None, (20, "max")),  # atende, sem máximo: o saldo, com aviso
    ("stock", LOW, 0, 50, 200, (200, None)),  # sem saldo também compara
    ("max", LOW, 80, 50, 200, (200, None)),
    ("stock", CAP, 150, 50, 100, (100, None)),  # valor exato
    ("max", None, 150, 50, 100, (150, None)),  # sem condição, nunca abaixo do saldo
    ("min", LOW, 80, 50, 200, (80, None)),
    ("max", None, 10, 5, None, (10, "max")),
])
def test_quantity(basis, rule, stock, mn, mx, want):
    assert quantity(basis, rule, stock, mn, mx) == want


def test_operators():
    met = {op: [QtyRule("stock", op, "min", "max").met({"stock": s, "min": 5.0, "max": 9.0}) for s in (4.0, 5.0, 6.0)]
           for op in OPS}
    assert met == {"gt": [False, False, True], "lt": [True, False, False], "eq": [False, True, False],
                   "ge": [False, True, True], "le": [True, True, False], "ne": [True, False, True]}


def test_parse():
    errors = []
    assert parse_rule({"cond_when": "stock"}, errors) is None  # desligada
    raw = {"cond": "1", "cond_when": "x", "cond_op": "gt"}
    assert parse_rule(raw, errors) == QtyRule("stock", "gt", "min", "max") and not errors
    assert parse_rule({"cond": "1", "cond_when": "min", "cond_than": "min"}, errors) is None and len(errors) == 1


@pytest.fixture()
def shop(client):
    """Filial QR: 2 SKUs, cada um no seu endereço padrão com 2 bins de 100 un.; Q-LOW abaixo do mínimo e Q-HIGH acima do
    máximo (150 un., máx. 60)."""
    from database import SessionLocal
    from models import (BinContent, BinType, Branch, LocationBin, Product, StockItem, StockPolicy, StorageLocation)

    with SessionLocal() as db:
        br = Branch(code="QR", name="Condição")
        bt = BinType(code="QR-B", name="Cem", height=Decimal(10), width=Decimal(20), length=Decimal(50))
        db.add_all([br, bt])
        db.flush()
        ids = {"b": br.id, "bt": bt.id, "locs": [], "p": []}
        for i, (sku, q, mn, mx) in enumerate([("Q-LOW", 20, 50, 180), ("Q-HIGH", 150, 10, 60)], start=1):
            loc = StorageLocation(branch_id=br.id, aisle="Q", bay="01", level=str(i), position="1", compartment="",
                                  address=f"Q-01-{i}-1")
            p = Product(sku=sku, name=sku, height=Decimal(10), width=Decimal(5), length=Decimal(2))
            db.add_all([loc, p])
            db.flush()
            db.add_all([LocationBin(location_id=loc.id, bin_type_id=bt.id, quantity=2),
                        StockItem(location_id=loc.id, product_id=p.id, quantity=Decimal(q)),
                        StockPolicy(branch_id=br.id, product_id=p.id, default_location_id=loc.id, min_level=Decimal(mn),
                                    max_level=Decimal(mx))])
            ids["locs"].append(loc.id)
            ids["p"].append(p.id)
        db.commit()
        from services.bin_content_service import refresh_contents

        refresh_contents(db, ids["locs"])
        db.commit()
    yield ids
    with SessionLocal() as db:
        for m in (BinContent, StockItem, LocationBin):
            db.query(m).filter(m.location_id.in_(ids["locs"])).delete(synchronize_session=False)
        db.query(StockPolicy).filter_by(branch_id=ids["b"]).delete()
        db.query(StorageLocation).filter(StorageLocation.id.in_(ids["locs"])).delete(synchronize_session=False)
        db.query(Product).filter(Product.id.in_(ids["p"])).delete(synchronize_session=False)
        db.query(BinType).filter_by(id=ids["bt"]).delete()
        db.query(Branch).filter_by(id=ids["b"]).delete()
        db.commit()


def _url(shop, path, cond="cond_when=stock&cond_op=lt&cond_than=min&cond_use=max", extra=""):
    return (f"{path}?branch_id={shop['b']}&objective=min_bins&basis=stock&engine=heuristic&bins_mode=existing"
            f"&fill_limit=100&geometry=1&rotation=upright&cond=1&{cond}{extra}")


def test_load_addresses(db, shop):
    from services.optimization_service import load_addresses

    qty = lambda **k: {i.sku: i.qty for a in load_addresses(db, shop["locs"], **k)[0] for i in a.items}  # noqa: E731
    assert qty() == {"Q-LOW": 20, "Q-HIGH": 150}
    assert qty(basis="max") == {"Q-LOW": 180, "Q-HIGH": 150}
    assert qty(rule=LOW) == {"Q-LOW": 180, "Q-HIGH": 150}
    assert qty(rule=CAP) == {"Q-LOW": 20, "Q-HIGH": 60}
    a = next(a for a in load_addresses(db, shop["locs"], rule=CAP)[0] if a.over)
    assert a.over == [("Q-HIGH", 150, 60)] and any("saldo 150, considerado 60" in n for n in a.notes)


def _pool(db, shop, rule, **k):
    from services.pool_optimizer import PoolParams
    from services.pool_service import run_pool

    prm = PoolParams(fill_limit=1.0, rule=rule, **k)
    results, locs, types, notes = run_pool(db, shop["locs"], prm)
    return prm, results, {p.sku: p for r in results for p in r.plans}, (locs, types, notes)


def test_pool_raises_quantity(db, shop):
    _prm, _r, plans, _x = _pool(db, shop, LOW)
    assert (plans["Q-LOW"].needed, plans["Q-HIGH"].needed) == (180, 150)
    assert all(p.excess == 0 and not p.top_up and not p.shortage for p in plans.values())


@pytest.mark.parametrize("engine", ["heuristic", "or"])
def test_pool_excess_leaves_the_bins(db, shop, engine):
    """Saldo 150, considerado 60: uma bin (100 un.) leva 60 + 40 do excesso; 50 un. ficam fora de bin, no mesmo endereço."""
    from models import BinContent, StockItem
    from services.action_plan import build_pool_plan
    from services.pool_service import apply_pool

    prm, results, plans, (locs, types, notes) = _pool(db, shop, CAP, engine=engine)
    p = plans["Q-HIGH"]
    assert p.needed == 60 and sum(p.top_up.values()) == 40 and p.excess == 50 and not p.shortage
    assert sum(p.physical_after.values()) == 100 and sum(q for _l, _b, q in p.left) == 50
    assert any("Q-HIGH (saldo 150, considerado 60)" in n for n in notes)
    from routers.optimization import pool_row

    row = pool_row(p, types, False)
    assert row["status"] == "espera" and round(row["fill_after"]) == 100  # só o que está na bin
    plan = build_pool_plan(results, locs, types, [], [], False)
    assert sum(1 for s in plan.steps if "acima da quantidade considerada" in str(vars(s)) and "Q-HIGH" in str(vars(s))) == 1
    assert plan.applicable
    apply_pool(db, shop["locs"], prm, results=results)
    pid = p.product_id
    assert sum(q for (q,) in db.query(StockItem.quantity).filter_by(product_id=pid)) == 150  # o saldo não some
    assert sum(q for (q,) in db.query(BinContent.quantity).filter_by(product_id=pid)) == 100


def test_pages(client, shop):
    for path in ("/optimization", "/optimization/pool"):
        html = client.get(path).text
        assert 'name="cond"' in html and 'name="cond_use"' in html
        r = client.get(_url(shop, path, extra="&run=1"))
        assert r.status_code == 200 and "Q-01-1-1" in r.text
        assert 'id="sw_cond" checked' in r.text and 'name="cond" value="1"' in r.text  # também no Aplicar
        r = client.get(_url(shop, path, "cond_when=stock&cond_op=gt&cond_than=max&cond_use=max", "&run=1"))
        assert "Q-HIGH (saldo 150, considerado 60)" in r.text
        r = client.get(_url(shop, path, "cond_when=min&cond_op=gt&cond_than=min&cond_use=max", "&run=1"))
        assert "escolha quantidades diferentes" in r.text
        r = client.get(_url(shop, path + "/plan" if path.endswith("pool") else path + "/plan"))
        assert r.status_code == 200 and "quando Saldo &lt; Mín, considere Máx" in r.text


def test_case_page_has_the_condition_scenario(client, shop):
    for mode, key in (("address", shop["locs"][0]), ("pool", "Q-LOW")):
        html = client.get(_url(shop, "/optimization/case", extra=f"&mode={mode}&key={key}")).text
        assert 'value="cond"' in html and "planejado 180 un." in html
        off = client.get(_url(shop, "/optimization/case", extra=f"&mode={mode}&key={key}").replace("&cond=1", "")).text
        assert 'value="cond"' not in off
