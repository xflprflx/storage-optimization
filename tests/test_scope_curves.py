"""Escopo das otimizações e do Plano de ocupação: vários SKUs separados por vírgula e as curvas ABC e PQR."""
import re
from decimal import Decimal

import pytest
from sqlalchemy import select

from database import split_list
from models import BinType, Branch, LocationBin, PickHistory, Product, StockItem, StorageLocation
from routers.optimization import NO_PRODUCT, _scope_desc, _scope_ids, address_scope, pool_scope, scope_products

# SKU: [linhas de pedido, unidades] -> VOL = A/R, MIX = B/P, FREQ = C/Q, RARO = C/R; PARADO não saiu
SKUS = {"VOL": [3, 800.0], "MIX": [80, 150.0], "FREQ": [15, 30.0], "RARO": [2, 20.0]}
NAMES = (*SKUS, "PARADO")


def _seed(db, code: str, history=True, **data):
    """Um endereço por SKU, na ordem de NAMES, e mais um vazio com bin."""
    br = Branch(code=code, name="Escopo")
    bt = BinType(code=f"{code}-B", name="Bin", height=Decimal(20), width=Decimal(30), length=Decimal(40),
                 max_weight=Decimal(50))
    db.add_all([br, bt])
    db.flush()
    locs = {}
    for i, s in enumerate((*NAMES, "LIVRE"), 1):
        loc = StorageLocation(branch_id=br.id, aisle="E", bay="01", level="1", position=str(i), address=f"{code}-01-1-{i}")
        loc.bins.append(LocationBin(bin_type_id=bt.id, quantity=1))
        db.add(loc)
        locs[s] = loc
    ps = {s: Product(sku=f"{code}-{s}", name=f"Produto {code} {s}", height=Decimal(5), width=Decimal(5), length=Decimal(5),
                     weight=Decimal("0.1")) for s in NAMES}
    db.add_all(ps.values())
    db.flush()
    for s, p in ps.items():
        db.add(StockItem(product_id=p.id, location_id=locs[s].id, quantity=Decimal(10)))
    if history:
        db.add(PickHistory(branch_id=br.id, filename="pedidos.xlsx", data={
            "kind": "orders", "orders": 80, "lines": 100, "skus": {f"{code}-{s}": v for s, v in SKUS.items()},
            "dates": ["2026-11-01", "2026-11-10"], **data}))
    db.commit()
    return br, locs, ps


def _names(ids, items) -> list[str]:
    return [s for s, x in items.items() if x.id in ids]


def test_split_list():
    assert split_list("1001, 1002,,1003 ,") == ["1001", "1002", "1003"]
    assert split_list('"cabo 1,5", 1002') == ['"cabo 1,5"', "1002"]
    assert split_list("") == [] and split_list(None) == [] and split_list(" , ") == []


@pytest.mark.parametrize("sku, expected", [
    ("SCA-VOL, SCA-FREQ", ["VOL", "FREQ"]),
    ("=sca-vol,=SCA-RARO,=SCA-NADA", ["VOL", "RARO"]),
    ("SCA-*O", ["RARO", "PARADO"]),
    ("produto sca mix, SCA-VOL", ["VOL", "MIX"]),
    ("SCA-VOL", ["VOL"]),
])
def test_many_skus(db, sku, expected):
    br = db.scalar(select(Branch).where(Branch.code == "SCA"))
    if br is None:
        _seed(db, "SCA")
        br = db.scalar(select(Branch).where(Branch.code == "SCA"))
    f = {**NO_PRODUCT, "branch_id": str(br.id), "sku": sku}
    names = {p.id: p.sku[4:] for p in db.scalars(select(Product).where(Product.sku.like("SCA-%")))}
    assert sorted(names[i] for i in scope_products(db, f)) == sorted(expected)
    addr = dict(db.execute(select(StorageLocation.id, StorageLocation.position).where(StorageLocation.branch_id == br.id)).all())
    assert sorted(NAMES[int(addr[i]) - 1] for i in _scope_ids(db, f)) == sorted(expected)


def test_long_sku_list(db):
    br, locs, _ps = _seed(db, "SCL")
    sku = ", ".join([f"=9{i:05d}" for i in range(1500)] + ["=SCL-MIX"])
    assert _names(_scope_ids(db, {"branch_id": str(br.id), "sku": sku}), locs) == ["MIX"]


def test_curves_scope(db):
    br, locs, ps = _seed(db, "SCB")

    def got(**f):
        f = {"branch_id": str(br.id), **f}
        names = _names(_scope_ids(db, f), locs)
        prods = scope_products(db, f)
        assert _names(prods, ps) == names  # os produtos e os endereços do escopo são os mesmos
        return names

    assert got(abc="A") == ["VOL"]
    assert got(abc="AB") == ["VOL", "MIX"]
    assert got(abc="C") == ["FREQ", "RARO"]
    assert got(pqr="R") == ["VOL", "RARO"]
    assert got(abc="C", pqr="R") == ["RARO"]  # as duas curvas cruzam
    assert got(abc="A", pqr="P") == []
    assert got(idle="1") == ["PARADO"]
    assert got(abc="A", idle="1") == ["VOL", "PARADO"]
    assert got(abc="ABC", sku="SCB-MIX, SCB-PARADO") == ["MIX"]
    assert _scope_desc(db, {"branch_id": str(br.id), "abc": "AB", "pqr": "P", "idle": "1"})[-3:] == [
        ("Curva ABC", "A, B"), ("Curva PQR", "P"), ("Sem saída", "incluídos")]


def test_focus_uses_the_other_bins(db):
    br, locs, ps = _seed(db, "SCF")
    f = {"branch_id": str(br.id), "abc": "A"}
    ids, focus = pool_scope(db, f, {"focus": "1"})
    assert _names(ids, locs) == [*NAMES, "LIVRE"] and _names(focus, ps) == ["VOL"]
    ids, focus = pool_scope(db, f, {"focus": ""})
    assert _names(ids, locs) == ["VOL"] and focus is None
    ids, donors = address_scope(db, f, {"focus": "1"})
    assert _names(ids, locs) == ["VOL"] and _names(donors, locs) == ["MIX", "FREQ", "RARO", "PARADO", "LIVRE"]


def test_history_problems_are_shown(client, db):
    br, _l, _p = _seed(db, "SCN", history=False)
    col, _l, _p = _seed(db, "SCC", kind="column")
    no_hist = "a filial não tem histórico de pedidos"
    for url in ("/optimization?run=1&objective=min_volume&", "/optimization/pool?run=1&objective=min_bins&", "/optimization/occupancy?run=1&"):
        r = client.get(f"{url}branch_id={br.id}&abc=A")
        assert r.status_code == 200 and no_hist in r.text
        r = client.get(f"{url}branch_id={col.id}&pqr=P")
        assert r.status_code == 200 and "veio pela coluna Saída" in r.text
    r = client.post("/optimization/apply", data={"f_branch_id": br.id, "f_abc": "A", "objective": "min_volume", "scope": "all"},
                    follow_redirects=False)
    assert r.status_code == 303 and "msg_level=warning" in r.headers["location"]


def _checked(html):
    return re.findall(r'id="cv_(\w+)"[^>]* checked', html)


def test_pages_keep_the_curves(client, db):
    br, _locs, _ps = _seed(db, "SCP")
    for url in ("/optimization?objective=min_volume", "/optimization/pool?objective=min_bins&focus=1"):
        r = client.get(f"{url}&run=1&branch_id={br.id}&abc=AB&pqr=P&idle=1")
        assert r.status_code == 200 and _checked(r.text) == ["A", "B", "P", "idle"]
        assert '<input type="hidden" name="f_abc" value="AB">' in r.text  # o Aplicar usa o mesmo escopo
        assert "SCP-VOL" not in re.sub(r"(?s)<script.*?</script>", "", r.text)  # AR não está em (A ou B) com P


def test_occupancy_only_the_chosen_skus(client, db):
    from models import StockPolicy

    br, locs, ps = _seed(db, "SCO")
    db.add(StockItem(product_id=ps["MIX"].id, location_id=locs["VOL"].id, quantity=Decimal(10)))  # divide a bin com o A
    db.commit()
    r = client.get(f"/optimization/occupancy?run=1&branch_id={br.id}&abc=A")
    assert r.status_code == 200 and _checked(r.text) == ["A"]
    assert "SCO-VOL" in r.text and "SCO-MIX" not in r.text
    r = client.post("/optimization/occupancy/apply", data={"p_branch_id": br.id, "p_abc": "A", "scope": "all"}, follow_redirects=False)
    assert r.status_code == 303
    pols = set(db.scalars(select(StockPolicy.product_id).where(StockPolicy.branch_id == br.id)))
    assert pols == {ps["VOL"].id}


def test_new_branch_demand_many_skus(db):
    from services.site_service import load_demand

    _seed(db, "SCS")
    skus = [d.sku for d in load_demand(db, {"sku": "SCS-VOL, scs-raro"})[0]]
    assert skus == ["SCS-RARO", "SCS-VOL"]
