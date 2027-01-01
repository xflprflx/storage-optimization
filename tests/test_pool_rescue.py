"""Pool: alternativas quando falta bin para um SKU (encher até 100%, dividir entre endereços, trazer bins vazias de
outros endereços, acrescentar bins novas no espaço livre do nível e deixar o resto na área de espera)."""
from services.bin_optimizer import BinSpec, LevelLedger, LevelSlot, ProductUnit
from services.pool_optimizer import PoolBin, PoolParams, SkuDemand, optimize_pool

from tests.plan_helper import finish

T = {1: BinSpec(1, "T", 10, 10, 10)}  # cubos de 5 cm: 6 por bin com 85%, 8 com 100%
L1, L2, L3 = 101, 102, 103
ADDR = {L1: "A-01-1-1", L2: "A-01-1-2", L3: "A-02-1-1"}


def _unit(sku):
    return ProductUnit(sku, 0, 5, 5, 5, 0.1)


def _scene(qty_x=12, empty_l3=False):
    """X (qty_x un.) numa bin em L1; Y (6 un.) numa bin em L2; L3 com uma bin vazia, se pedido."""
    bins = [PoolBin(1, L1, ADDR[L1], 1, 1, orig={"X": qty_x}, type_code="T"),
            PoolBin(2, L2, ADDR[L2], 1, 1, orig={"Y": 6}, type_code="T")]
    if empty_l3:
        bins.append(PoolBin(3, L3, ADDR[L3], 1, 1, type_code="T"))
    dem = [SkuDemand("X", 1, _unit("X"), qty_x, {L1: qty_x}), SkuDemand("Y", 2, _unit("Y"), 6, {L2: 6})]
    return bins, dem


def _room(caps_l1=4, used_l1=2):
    """L1 e L2 no mesmo nível (A-01-1, cabem `caps_l1` bins T, `used_l1` em uso); L3 noutra estante."""
    k1, k3 = (1, None, "A", "01", "1"), (1, None, "A", "02", "1")
    slots = {k1: LevelSlot(k1, "A-01-1", {1: caps_l1}), k3: LevelSlot(k3, "A-02-1", {1: 4})}
    return {"slot": {L1: k1, L2: k1, L3: k3}, "ledger": LevelLedger(slots, {k1: {1: used_l1}, k3: {1: 1}}),
            "addr": ADDR}


def _plan(res, sku):
    return next(p for p in res.plans if p.sku == sku)


def test_without_options_sku_stays_short():
    bins, dem = _scene()
    res = optimize_pool(bins, dem, T, PoolParams(room=_room()))
    assert _plan(res, "X").shortage > 0 and res.shortage and not res.reshape


def test_fill_to_100_only_for_short_sku():
    bins, dem = _scene(qty_x=8)
    res = optimize_pool(bins, dem, T, PoolParams(short_fill=True))
    x = _plan(res, "X")
    assert x.shortage == 0 and [b.location_id for b, _m in x.allocations] == [L1]
    assert [r["kind"] for r in x.rescue] == ["fill"]
    assert _plan(res, "Y").rescue == [] and not res.shortage


def test_split_between_addresses_only_for_short_sku():
    bins, dem = _scene(empty_l3=True)
    res = optimize_pool(bins, dem, T, PoolParams(short_split=True))
    x = _plan(res, "X")
    assert x.shortage == 0 and {b.location_id for b, _m in x.allocations} == {L1, L3}
    assert [r["kind"] for r in x.rescue] == ["split"]


def test_add_new_bins_next_to_sku_bins():
    bins, dem = _scene()
    res = optimize_pool(bins, dem, T, PoolParams(short_add=True, room=_room()))
    x = _plan(res, "X")
    assert x.shortage == 0 and {b.location_id for b, _m in x.allocations} == {L1}  # juntas, no mesmo endereço
    adds = [op for op in res.reshape if op["kind"] == "add"]
    assert len(adds) == 1 and adds[0]["location_id"] == L1 and adds[0]["created"][0].seq == 2
    assert x.rescue == [{"kind": "add", "n": 1, "type": "T", "to": ADDR[L1], "level": "", "unknown_room": False}]
    assert not res.shortage


def test_add_respects_level_free_space():
    bins, dem = _scene()  # nível de L1 e L2 cheio
    res = optimize_pool(bins, dem, T, PoolParams(short_add=True, room=_room(caps_l1=2, used_l1=2)))
    assert _plan(res, "X").shortage == 6 and not res.reshape
    # com outro endereço do escopo com espaço no nível (L3, que guarda Z), o SKU vai inteiro para lá, em bins novas
    bins, dem = _scene()
    bins.append(PoolBin(3, L3, ADDR[L3], 1, 1, orig={"Z": 2}, type_code="T"))
    dem.append(SkuDemand("Z", 3, _unit("Z"), 2, {L3: 2}))
    res = optimize_pool(bins, dem, T, PoolParams(short_add=True, room=_room(caps_l1=2, used_l1=2)))
    x = _plan(res, "X")
    assert x.shortage == 0 and {b.location_id for b, _m in x.allocations} == {L3}
    assert [op["location_id"] for op in res.reshape] == [L3, L3]


def test_reuse_empty_bin_from_other_address_before_buying():
    bins, dem = _scene(empty_l3=True)
    res = optimize_pool(bins, dem, T, PoolParams(short_reuse=True, short_add=True, room=_room()))
    x = _plan(res, "X")
    assert x.shortage == 0 and {b.location_id for b, _m in x.allocations} == {L1}
    assert [op["kind"] for op in res.reshape] == ["move"]
    op = res.reshape[0]
    assert op["removed"][0].location_id == L3 and op["created"][0].location_id == L1
    assert [r["kind"] for r in x.rescue] == ["move"] and x.rescue[0]["from"] == [ADDR[L3]]


def test_staging_lets_plan_apply_with_leftover():
    bins, dem = _scene()
    res = optimize_pool(bins, dem, T, PoolParams(short_staging=True))
    x = _plan(res, "X")
    assert x.shortage == 6 and x.staged == 6 and not res.shortage
    assert x.rescue == [{"kind": "staging", "units": 6}]


def test_staging_with_partial_extra_bins():
    """Não dá para resolver tudo: com a área de espera, as bins que cabem no nível entram e o resto vai para a espera."""
    bins, dem = _scene(qty_x=40)
    res = optimize_pool(bins, dem, T, PoolParams(short_add=True, short_staging=True, room=_room()))
    x = _plan(res, "X")
    assert sorted(m for _b, m in x.allocations) == [6, 6, 6] and x.staged == 22 and not res.shortage
    assert [r["kind"] for r in x.rescue] == ["add", "staging"] and x.rescue[0]["n"] == 2


def test_extra_bins_that_fit_stay_even_without_staging():
    """Sem a área de espera o SKU continua com falta, mas as 2 bins que o nível ainda comporta entram."""
    bins, dem = _scene(qty_x=40)  # precisa de 7 bins: o nível só tem espaço para 2 a mais
    res = optimize_pool(bins, dem, T, PoolParams(short_add=True, room=_room()))
    x = _plan(res, "X")
    assert x.shortage == 22 and not x.staged and res.shortage
    assert [op["kind"] for op in res.reshape] == ["add", "add"] and all(op["partial"] for op in res.reshape)


def test_no_extra_bin_when_the_level_is_full():
    bins, dem = _scene(qty_x=40)
    res = optimize_pool(bins, dem, T, PoolParams(short_add=True, room=_room(caps_l1=2, used_l1=2), allowed_types={1}))
    assert not [op for op in res.reshape if op["location_id"] == L1]


# --------------------------------------------------------------------------- #
# Na tela e no Aplicar (banco)
# --------------------------------------------------------------------------- #
import re  # noqa: E402
from decimal import Decimal  # noqa: E402
from html import unescape  # noqa: E402
from urllib.parse import unquote_plus  # noqa: E402

import pytest  # noqa: E402


@pytest.fixture(scope="module")
def rs(client):
    """Filial RS: X (12 un.) numa bin em L1, Y (6) numa bin em L2, L3 com uma bin vazia e Z (20) numa bin em L4.
    Bins de 10 cm: cabem 6 cubos de 5 cm com 85%."""
    from database import SessionLocal
    from models import BinType, Branch, LocationBin, Product, StockItem, StorageLocation

    with SessionLocal() as db:
        br = Branch(code="RS", name="Falta de bin")
        bt = BinType(code="RS-T", name="Cubo", height=Decimal(10), width=Decimal(10), length=Decimal(10))
        db.add_all([br, bt])
        db.flush()
        prods = {}
        for sku in ("RS-X", "RS-Y", "RS-Z"):
            prods[sku] = Product(sku=sku, name=sku, height=Decimal(5), width=Decimal(5), length=Decimal(5),
                                 weight=Decimal("0.1"))
            db.add(prods[sku])
        db.flush()
        locs = []
        for i, (bay, sku, q) in enumerate([("01", "RS-X", 12), ("01", "RS-Y", 6), ("02", None, 0), ("03", "RS-Z", 20)], 1):
            loc = StorageLocation(branch_id=br.id, aisle="R", bay=bay, level="1", position=str(i), compartment="",
                                  address=f"R-{bay}-1-{i}")
            db.add(loc)
            db.flush()
            db.add(LocationBin(location_id=loc.id, bin_type_id=bt.id, quantity=1))
            if sku:
                db.add(StockItem(location_id=loc.id, product_id=prods[sku].id, quantity=Decimal(q)))
            locs.append(loc.id)
        db.commit()
        out = {"b": br.id, "bt": bt.id, "p": {k: v.id for k, v in prods.items()}, "locs": locs}
    yield out
    from models import BinContent

    with SessionLocal() as db:
        for model in (BinContent, StockItem, LocationBin):
            db.query(model).filter(model.location_id.in_(out["locs"])).delete(synchronize_session=False)
        db.query(StorageLocation).filter(StorageLocation.id.in_(out["locs"])).delete(synchronize_session=False)
        db.query(Product).filter(Product.id.in_(list(out["p"].values()))).delete(synchronize_session=False)
        db.query(BinType).filter_by(id=out["bt"]).delete()
        db.query(Branch).filter_by(id=out["b"]).delete()
        db.commit()


def _form(html: str) -> dict:
    m = re.search(r'<form method="post" action="/optimization/pool/apply" id="applyForm">(.*?)</form>', html, re.S)
    data: dict = {}
    for name, value in re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', m.group(1)):
        data.setdefault(name, []).append(unescape(value))
    return data


def test_page_and_apply_with_reused_bin_and_staging(client, db, rs):
    from models import BinContent, LocationBin, StockItem

    q = {"branch_id": rs["b"], "warehouse_id": "", "run": "1", "bins_mode": "existing", "objective": "min_bins",
         "engine": "heuristic", "geometry": "1", "rotation": "upright", "weight": "1", "fill_limit": "85", "growth": "0",
         "basis": "stock", "focus": "", "split": "", "short_reuse": "1", "short_staging": "1"}
    page = client.get("/optimization/pool", params=q).text
    assert "Alternativas para falta de bin" in page and "Quando faltar bin, o sistema pode:" in page
    assert "trazida(s) de R-02-1-3 para R-01-1-1" in page
    assert "14 un. ficam fora de bin, no próprio endereço" in page
    assert 'value="complete"' not in page  # nada bloqueado: tudo pode ser aplicado
    plan = client.get("/optimization/pool/plan", params=q)
    assert plan.status_code == 200 and "Trazer bin" in plan.text and "Deixar fora de bin" in plan.text
    r = client.post("/optimization/pool/apply", data={**_form(page), "scope": ["all"]}, follow_redirects=False)
    msg = unquote_plus(r.headers["location"])
    assert "level=danger" not in msg, msg
    finish(client, r)
    db.expire_all()
    l1, _l2, l3, l4 = rs["locs"]
    assert [lb.quantity for lb in db.query(LocationBin).filter_by(location_id=l1)] == [2]  # a bin vazia veio para L1
    assert db.query(LocationBin).filter_by(location_id=l3).count() == 0
    x = db.query(BinContent).filter_by(location_id=l1, product_id=rs["p"]["RS-X"]).all()
    assert sorted(float(c.quantity) for c in x) == [6, 6]
    # Z: 6 na bin, 14 fora de bin no mesmo endereço (o saldo não muda)
    assert [float(s.quantity) for s in db.query(StockItem).filter_by(product_id=rs["p"]["RS-Z"])] == [20]
    assert [float(c.quantity) for c in db.query(BinContent).filter_by(location_id=l4)] == [6]


def test_new_bins_follow_level_capacity(client, db):
    """Nível R/01/1 cheio (cabem 2 bins, já tem 2): a bin nova vai para o endereço da estante 02, que tem espaço, e o SKU
    vai inteiro para lá — junto da bin que já existe ali."""
    from models import BinContent, BinType, Branch, LevelCapacity, LocationBin, Product, ShelfLevel, StockItem, StorageLocation

    br = Branch(code="RT", name="Capacidade do nível")
    bt = BinType(code="RT-T", name="Cubo", height=Decimal(10), width=Decimal(10), length=Decimal(10))
    db.add_all([br, bt])
    db.flush()
    x = Product(sku="RT-X", name="X", height=Decimal(5), width=Decimal(5), length=Decimal(5), weight=Decimal("0.1"))
    y = Product(sku="RT-Y", name="Y", height=Decimal(5), width=Decimal(5), length=Decimal(5), weight=Decimal("0.1"))
    db.add_all([x, y])
    db.flush()
    locs, levels = [], []
    for i, (bay, p, q) in enumerate([("01", x, 12), ("01", y, 6), ("02", None, 0)], 1):
        loc = StorageLocation(branch_id=br.id, aisle="R", bay=bay, level="1", position=str(i), compartment="",
                              address=f"R-{bay}-1-{i}")
        db.add(loc)
        db.flush()
        db.add(LocationBin(location_id=loc.id, bin_type_id=bt.id, quantity=1))
        if p is not None:
            db.add(StockItem(location_id=loc.id, product_id=p.id, quantity=Decimal(q)))
        locs.append(loc.id)
    for bay, n in (("01", 2), ("02", 4)):
        sl = ShelfLevel(branch_id=br.id, aisle="R", bay=bay, level="1", notes="")
        db.add(sl)
        db.flush()
        db.add(LevelCapacity(shelf_level_id=sl.id, bin_type_id=bt.id, max_bins=n))
        levels.append(sl.id)
    db.commit()
    try:
        q = {"branch_id": br.id, "warehouse_id": "", "run": "1", "bins_mode": "existing", "objective": "min_bins",
             "engine": "heuristic", "geometry": "1", "rotation": "upright", "weight": "1", "fill_limit": "85",
             "growth": "0", "basis": "stock", "focus": "", "split": "", "short_add": "1"}
        page = client.get("/optimization/pool", params=q).text
        assert "1× RT-T nova(s) em R-02-1-3, junto às bins dele (a providenciar)" in page, page[:0]
        assert "Bins novas a providenciar: <b>1× RT-T</b>" in page
        r = client.post("/optimization/pool/apply", data={**_form(page), "scope": ["all"]}, follow_redirects=False)
        assert "level=danger" not in unquote_plus(r.headers["location"])
        finish(client, r)
        db.expire_all()
        assert [lb.quantity for lb in db.query(LocationBin).filter_by(location_id=locs[2])] == [2]
        assert [float(s.quantity) for s in db.query(StockItem).filter_by(product_id=x.id, location_id=locs[2])] == [12]
    finally:
        db.rollback()
        for model in (BinContent, StockItem, LocationBin):
            db.query(model).filter(model.location_id.in_(locs)).delete(synchronize_session=False)
        db.query(LevelCapacity).filter(LevelCapacity.shelf_level_id.in_(levels)).delete(synchronize_session=False)
        db.query(ShelfLevel).filter(ShelfLevel.id.in_(levels)).delete(synchronize_session=False)
        db.query(StorageLocation).filter(StorageLocation.id.in_(locs)).delete(synchronize_session=False)
        db.query(Product).filter(Product.id.in_([x.id, y.id])).delete(synchronize_session=False)
        db.query(BinType).filter_by(id=bt.id).delete()
        db.query(Branch).filter_by(id=br.id).delete()
        db.commit()
