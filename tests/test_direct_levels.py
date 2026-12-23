"""Endereço direto na estrutura que ocupa mais de um nível: o item continua no mesmo endereço e a capacidade é a soma.
Nível de 100 × 50 × 45 cm e peças de 10 cm: 4 de altura × 5 de fundo × 10 de frente = 200 num endereço sozinho."""
from decimal import Decimal

import pytest


@pytest.fixture()
def shelf(client, db):
    """Modelo de 4 níveis; a estante tem 01 (não direto, com endereço), 02 direto com 260 peças e 03 sem endereço; o 04 só
    existe no modelo."""
    from models import BayStructure, Branch, Product, ShelfLevel, StockItem, StorageLocation, StructureType
    from services import map_edit

    map_edit._UNDO.clear()
    br = Branch(code="DLV", name="Dois níveis")
    st = StructureType(code="DLV-E", name="E", kind="Prateleira", width=Decimal(100), depth=Decimal(50),
                       height=Decimal(200), levels=4, level_height=Decimal(45))
    prods = [Product(sku=f"DLV-{k}", name=k, height=Decimal(10), width=Decimal(10), length=Decimal(10), handling="direct")
             for k in ("P", "Q")]
    db.add_all([br, st, *prods])
    db.flush()
    locs = [StorageLocation(branch_id=br.id, aisle="S", bay="01", level=lv, position="01", compartment="",
                            address=f"DLV-S-01-{lv}-01") for lv in ("01", "02")]
    lvls = [ShelfLevel(branch_id=br.id, aisle="S", bay="01", level=lv, notes="", direct=lv == "02", height_cm=Decimal(45))
            for lv in ("01", "02", "03")]
    db.add_all([*locs, *lvls, BayStructure(branch_id=br.id, aisle="S", bay="01", structure_type_id=st.id)])
    db.flush()
    db.add(StockItem(location_id=locs[1].id, product_id=prods[0].id, quantity=Decimal(260)))
    db.commit()
    ids = {"b": br.id, "l1": locs[0].id, "l2": locs[1].id, "p": prods[0].id, "q": prods[1].id, "s2": lvls[1].id, "s3": lvls[2].id}
    st_id = st.id
    yield ids
    db.rollback()
    lids = [x.id for x in db.query(StorageLocation).filter_by(branch_id=ids["b"])]
    db.query(StockItem).filter(StockItem.location_id.in_(lids)).delete(synchronize_session=False)
    for m in (StorageLocation, ShelfLevel, BayStructure):
        db.query(m).filter_by(branch_id=ids["b"]).delete(synchronize_session=False)
    db.query(Product).filter(Product.id.in_([ids["p"], ids["q"]])).delete(synchronize_session=False)
    db.query(Branch).filter_by(id=ids["b"]).delete()
    db.query(StructureType).filter_by(id=st_id).delete()
    db.commit()


def _use(client, s, level, on=True, loc="l2"):
    r = client.post("/layout/edit/direct-level", json={"location_id": s[loc], "level": level, "on": on})
    return r.status_code, r.json()


def _info(client, s, loc="l2"):
    return client.get(f"/layout/edit/direct-level?location_id={s[loc]}").json()


def _state(db, s):
    from models import ShelfLevel, StockItem, StorageLocation

    db.expire_all()
    locs = db.query(StorageLocation).filter_by(branch_id=s["b"]).order_by(StorageLocation.id).all()
    return ([(x.address, x.direct_levels) for x in locs],
            {x.level: x.direct for x in db.query(ShelfLevel).filter_by(branch_id=s["b"])},
            {(x.location_id, x.product_id): float(x.quantity)
             for x in db.query(StockItem).filter(StockItem.location_id.in_([x.id for x in locs]))})


def _add_loc(db, s, level, pos, qty):
    from models import StockItem, StorageLocation

    loc = StorageLocation(branch_id=s["b"], aisle="S", bay="01", level=level, position=pos, compartment="",
                          address=f"DLV-S-01-{level}-{pos}")
    db.add(loc)
    db.flush()
    if qty:
        db.add(StockItem(location_id=loc.id, product_id=s["q"], quantity=Decimal(qty)))
    db.commit()
    return loc.id


def test_info_before(client, shelf):
    j = _info(client, shelf)
    assert [(u["code"], u["cap"], u["items"][0]["qty"]) for u in j["used"]] == [("02", 200, 200)]
    assert j["over"] == [{"sku": "DLV-P", "qty": 60}] and j["next"] == "03"
    assert [(f["code"], f["ok"]) for f in j["free"]] == [("01", False), ("03", True), ("04", True)]
    assert _info(client, shelf, "l1") is None  # nível não direto


@pytest.mark.parametrize("level", ["03", "04"])
def test_same_address_uses_the_level_above_and_undoes(client, db, shelf, level):
    before = _state(db, shelf)
    code, j = _use(client, shelf, level)
    assert (code, j["level"]) == (200, "success"), j
    locs, lvls, stock = _state(db, shelf)
    assert [a for a, _u in locs] == [a for a, _u in before[0]] and stock == before[2] and lvls[level]  # nem endereço nem saldo
    j = _info(client, shelf)
    assert [(u["code"], u["cap"], u["items"][0]["qty"]) for u in j["used"]] == [("02", 200, 200), (level, 200, 60)]
    assert j["over"] == []
    assert client.post("/layout/edit/undo").json()["ok"] and _state(db, shelf) == before


def test_stop_using_the_level(client, db, shelf):
    _use(client, shelf, "03")
    code, j = _use(client, shelf, "03", on=False)
    assert code == 200 and j["level"] == "warning" and "DLV-P (60)" in j["msg"]
    assert _state(db, shelf)[0][1][1] is None


def test_still_exceeds_after_two_levels(client, db, shelf):
    from models import StockItem

    db.query(StockItem).filter_by(location_id=shelf["l2"]).one().quantity = Decimal(650)
    db.commit()
    assert "DLV-P (250)" in _use(client, shelf, "03")[1]["msg"] and _info(client, shelf)["next"] == "04"
    assert "DLV-P (50)" in _use(client, shelf, "04")[1]["msg"]
    assert [u["items"][0]["qty"] for u in _info(client, shelf)["used"]] == [200, 200, 200]


@pytest.mark.parametrize("level, loc", [("01", "l2"), ("09", "l2"), ("", "l2"), ("03", "l1")])
def test_refused(client, db, shelf, level, loc):
    before = _state(db, shelf)
    code, j = _use(client, shelf, level, loc=loc)
    assert code == 400 and _state(db, shelf) == before and j["undo"]["n"] == 0


def test_level_in_use_cannot_be_deleted_nor_stop_being_direct(client, db, shelf):
    _use(client, shelf, "03")
    before = _state(db, shelf)
    for url, body in (("/layout/edit/level/delete", {}), ("/layout/edit/level", {"direct": False})):
        r = client.post(url, json={"sl_id": shelf["s3"], **body})
        assert r.status_code == 400 and "DLV-S-01-02-01" in r.json()["msg"]
    client.post(f"/levels/{shelf['s3']}/delete", data={})
    client.post("/levels/save", data={f"direct_on_{shelf['s3']}": "1"})
    assert _state(db, shelf) == before


def test_fixed_level_is_shared_with_its_own_address(client, db, shelf):
    """O nível 03, direto, com um endereço: a frente é dividida por 2 (50 cm = 100 peças para cada um)."""
    from models import ShelfLevel

    db.get(ShelfLevel, shelf["s3"]).direct = True
    new = _add_loc(db, shelf, "03", "01", 120)
    shelf["l3"] = new
    assert _info(client, shelf, "l3")["over"] == []
    _use(client, shelf, "03")
    assert [u["cap"] for u in _info(client, shelf)["used"]] == [200, 100] and _info(client, shelf)["over"] == []
    assert _info(client, shelf, "l3")["over"] == [{"sku": "DLV-Q", "qty": 20}]


def test_free_level_uses_what_is_left_of_the_front(client, db, shelf):
    from models import ShelfLevel

    for i in ("s2", "s3"):
        db.get(ShelfLevel, shelf[i]).direct, db.get(ShelfLevel, shelf[i]).direct_space = True, "free"
    _add_loc(db, shelf, "03", "01", 160)  # 80 cm
    _add_loc(db, shelf, "02", "02", 60)  # 30 cm ao lado
    _use(client, shelf, "03")
    j = _info(client, shelf)
    assert [(u["cap"], u["items"][0]["qty"]) for u in j["used"]] == [(140, 140), (40, 40)]
    assert j["over"] == [{"sku": "DLV-P", "qty": 80}]


def test_two_skus_in_the_address(client, db, shelf):
    from models import StockItem

    db.add(StockItem(location_id=shelf["l2"], product_id=shelf["q"], quantity=Decimal(50)))
    db.commit()
    _use(client, shelf, "03")
    j = _info(client, shelf)
    assert [[(i["sku"], i["qty"]) for i in u["items"]] for u in j["used"]] == \
        [[("DLV-P", 200)], [("DLV-P", 60), ("DLV-Q", 50)]] and j["over"] == []


def test_map_draws_the_part_in_the_other_level(client, db, shelf):
    _use(client, shelf, "03")
    d = client.get(f"/layout/data?branch_id={shelf['b']}&warehouse_id=none").json()
    lvls = {n["code"]: n for n in d["aisles"][0]["children"][0]["children"]}
    (e,) = lvls["03"]["lvl"]["extra"]
    assert (e["owner_id"], e["qty"], e["w"], e["h"], e["direct"]) == (shelf["l2"], 60, 30, 45, True)
    leaf = lvls["02"]["children"][0]["leaf"]
    assert leaf["lane"] == 100 and leaf["up"] == [{"level": "03", "qty": 60}] and leaf["extra"] == []


def test_address_page_walk_and_optimization_show_both_levels(client, db, shelf):
    from services.arrange_walk import walk_items

    html = client.get(f"/locations/{shelf['l2']}/edit").text
    assert "Não cabe no espaço do endereço" in html
    _use(client, shelf, "03")
    html = client.get(f"/locations/{shelf['l2']}/edit").text
    assert "Não cabe no espaço do endereço" not in html and "nível 03" in html and "65%" in html  # 260 de 400
    (item,), _n = walk_items(db, [shelf["l2"]], "all")
    assert [sum(i["qty"] for i in b["items"]) for b in item["bins"]] == [200, 60] and not item["issues"]
    assert client.get(f"/optimization?run=1&branch_id={shelf['b']}").status_code == 200
    assert client.get(f"/optimization/pool?run=1&branch_id={shelf['b']}").status_code == 200


def test_pool_keeps_the_sku_when_the_sum_fits(client, db, shelf):
    from services.pool_optimizer import PoolParams
    from services.pool_service import _run_pool

    def plan():
        db.expire_all()
        res = _run_pool(db, [shelf["l1"], shelf["l2"]], PoolParams(fill_limit=1.0))[0]
        return next(p for r in res for p in (r.direct or []))

    assert plan().short
    _use(client, shelf, "03")
    p = plan()
    assert p.status == "keep" and p.own_qty == 200 and "03" in p.note


def test_3d_draws_one_block_per_level(client, db, shelf):
    from services.branch_layout import auto_layout, build, clean, layout_3d, scope_bays

    _use(client, shelf, "03")
    db.expire_all()
    bays = scope_bays(db, shelf["b"], None)
    d = layout_3d(db, build(clean(auto_layout(bays)), bays, with_net=True), shelf["b"], None)
    mine = [(i, b) for i, b in enumerate(d["bins"]) if b[9] == "DLV-S-01-02-01"]
    assert len(mine) == 2 and mine[1][1][2] > mine[0][1][2]  # um acima do outro
    at = d["stock"]["DLV-S-01-02-01"]["direct_at"]
    assert [at[i]["items"][0][:2] for i, _b in mine] == [["DLV-P", 200], ["DLV-P", 60]]
