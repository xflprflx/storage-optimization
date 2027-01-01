"""Pool: o endereço padrão de um item sem saldo pode ser usado, e o plano inclui a realocação do item, com aviso."""
from decimal import Decimal
from urllib.parse import unquote_plus

import pytest

from tests.plan_helper import finish

Q = {"run": "1", "bins_mode": "existing", "objective": "min_bins", "engine": "heuristic", "geometry": "1",
     "rotation": "upright", "weight": "1", "fill_limit": "100", "growth": "0", "basis": "stock", "focus": "", "split": ""}


@pytest.fixture()
def shop(client):
    """Filial RH: RH-A tem 60 un. em cada uma das bins de 100 dos endereços 1 e 2. Uma bin de 200 basta para as 120: a do
    endereço 3, que é o padrão de RH-Z (sem saldo, com registro zerado). O endereço 4 tem uma bin de 200 vazia."""
    from database import SessionLocal
    from models import (BinContent, BinType, Branch, LocationBin, OptimizationApply, OptimizationRun, Product, StockItem,
                        StockPolicy, StorageLocation)

    with SessionLocal() as db:
        br = Branch(code="RH", name="Realocar")
        sml = BinType(code="RH-S", name="Cem", height=Decimal(10), width=Decimal(20), length=Decimal(50))
        big = BinType(code="RH-G", name="Duzentas", height=Decimal(10), width=Decimal(40), length=Decimal(50))
        a, z = (Product(sku=s, name=s, height=Decimal(10), width=Decimal(5), length=Decimal(2)) for s in ("RH-A", "RH-Z"))
        db.add_all([br, sml, big, a, z])
        db.flush()
        locs = []
        for i, bt in enumerate((sml, sml, big, big), start=1):
            loc = StorageLocation(branch_id=br.id, aisle="R", bay="01", level=str(i), position="1", compartment="",
                                  address=f"R-01-{i}-1")
            db.add(loc)
            db.flush()
            db.add(LocationBin(location_id=loc.id, bin_type_id=bt.id, quantity=1))
            locs.append(loc.id)
        db.add_all([StockItem(location_id=locs[0], product_id=a.id, quantity=Decimal(60)),
                    StockItem(location_id=locs[1], product_id=a.id, quantity=Decimal(60)),
                    StockItem(location_id=locs[2], product_id=z.id, quantity=Decimal(0)),
                    StockPolicy(branch_id=br.id, product_id=a.id, default_location_id=locs[0]),
                    StockPolicy(branch_id=br.id, product_id=z.id, default_location_id=locs[2])])
        db.commit()
        ids = {"b": br.id, "locs": locs, "a": a.id, "z": z.id, "s": sml.id, "g": big.id}
        from services.bin_content_service import refresh_contents

        refresh_contents(db, locs)
        db.commit()
    yield ids
    with SessionLocal() as db:
        for m in (BinContent, StockItem, LocationBin):
            db.query(m).filter(m.location_id.in_(ids["locs"])).delete(synchronize_session=False)
        for m in (OptimizationApply, OptimizationRun, StockPolicy):
            db.query(m).filter_by(branch_id=ids["b"]).delete()
        db.query(StorageLocation).filter(StorageLocation.id.in_(ids["locs"])).delete(synchronize_session=False)
        db.query(Product).filter(Product.sku.like("RH-%")).delete(synchronize_session=False)
        db.query(BinType).filter(BinType.id.in_([ids["s"], ids["g"]])).delete(synchronize_session=False)
        db.query(Branch).filter_by(id=ids["b"]).delete()
        db.commit()


def _run(db, shop, basis="stock", locs=None, focus=None, **k):
    from services.pool_optimizer import PoolParams
    from services.pool_service import run_pool

    db.expire_all()
    prm = PoolParams(fill_limit=1.0, **k)
    return prm, run_pool(db, locs or shop["locs"], prm, basis, focus)


def _items(results):
    return [(x.sku, x.src_address, x.takers, x.dst_address or None) for r in results for x in r.rehomed]


def _plan(out):
    from services.action_plan import build_pool_plan

    results, locs, types, _notes = out
    return build_pool_plan(results, locs, types, [], [], False)


def _default(db, shop, pid):
    from models import StockPolicy

    db.expire_all()
    return db.query(StockPolicy).filter_by(product_id=pid, branch_id=shop["b"]).one().default_location_id


def _rows(db, pid):
    from models import StockItem

    return sorted((s.location_id, float(s.quantity)) for s in db.query(StockItem).filter_by(product_id=pid))


@pytest.mark.parametrize("engine", ["heuristic", "or"])
def test_plan_includes_the_relocation(db, shop, engine):
    _prm, out = _run(db, shop, engine=engine)
    assert _items(out[0]) == [("RH-Z", "R-01-3-1", ["RH-A"], "R-01-4-1")]
    plan = _plan(out)
    first = plan.steps[0]
    assert (first.action, first.where, first.to, first.status) == ("Realocar", "R-01-3-1", "R-01-4-1 · RH-G #1", "livre agora")
    assert "RH-Z está sem saldo e o plano usa o endereço padrão dele para RH-A" in first.detail
    assert [s.n for s in plan.steps] == list(range(1, len(plan.steps) + 1))
    assert [w for w in plan.warnings if "sem saldo" in w] == [
        "1 item(ns) sem saldo mudam de endereço padrão neste plano: RH-Z (R-01-3-1 → R-01-4-1)."]
    assert [row[:6] for row in plan.depara if row[0] == "RH-Z"] == [["RH-Z", "R-01-3-1", "", "R-01-4-1", "RH-G #1", 0]]


def test_page_apply_and_undo(client, db, shop):
    from models import OptimizationApply
    from services import apply_log
    from services.stock_service import sync_default_locations
    from tests.test_apply_stored import _form

    q = {**Q, "branch_id": shop["b"]}
    page = client.get("/optimization/pool", params=q).text
    assert 'id="rehomed"' in page and "R-01-4-1" in page.split('id="rehomed"')[1][:2500]
    assert "Realocar itens sem saldo" in client.get("/optimization/pool/plan", params=q).text
    for ext in ("xlsx", "pdf"):
        assert client.get(f"/optimization/pool/plan.{ext}", params=q).status_code == 200
    r = client.post("/optimization/pool/apply", data={**_form(page, "/optimization/pool/apply"), "scope": ["all"]},
                    follow_redirects=False)
    finish(client, r)
    assert "1 item(ns) sem saldo mudam de endereço padrão: RH-Z → R-01-4-1." in unquote_plus(r.headers["location"])
    l1, l2, l3, l4 = shop["locs"]
    assert (_default(db, shop, shop["a"]), _default(db, shop, shop["z"])) == (l3, l4)
    assert (_rows(db, shop["a"]), _rows(db, shop["z"])) == ([(l3, 120.0)], [(l4, 0.0)])
    assert sync_default_locations(db, [shop["z"]]) == 0  # a sincronização não volta o padrão para o endereço antigo
    log = db.query(OptimizationApply).filter_by(branch_id=shop["b"]).one()
    apply_log.undo(db, log)
    db.commit()
    assert (_default(db, shop, shop["z"]), _rows(db, shop["z"])) == (l3, [(l3, 0.0)])


def test_fictitious_branch_shows_the_relocation(client, db, shop):
    """"Aplicar em Filial Fictícia" grava a troca só na cópia em memória; a filial de verdade não muda."""
    from database import SessionLocal, use_engine
    from models import StockPolicy
    from services import fictitious
    from tests.test_apply_stored import _form

    page = client.get("/optimization/pool", params={**Q, "branch_id": shop["b"]}).text
    r = client.post("/optimization/fictitious/pool", data={**_form(page, "/optimization/pool/apply"), "scope": ["all"]},
                    follow_redirects=False)
    assert r.status_code == 303
    token = r.headers["location"].rsplit("/", 1)[1]
    with use_engine(fictitious._STORE[token].engine), SessionLocal() as mem:
        assert mem.query(StockPolicy).filter_by(product_id=shop["z"]).one().default_location_id == shop["locs"][3]
    assert _default(db, shop, shop["z"]) == shop["locs"][2]
    client.post(f"/optimization/fictitious/{token}/close")


def test_item_stays_when_a_bin_is_left(db, shop):
    """Duas bins no endereço 3: RH-A usa uma e RH-Z continua com a outra."""
    from models import LocationBin

    db.query(LocationBin).filter_by(location_id=shop["locs"][2]).one().quantity = 2
    db.commit()
    _prm, out = _run(db, shop)
    assert {b.location_id for r in out[0] for p in r.plans for b, _n in p.allocations} == {shop["locs"][2]}
    assert _items(out[0]) == [] and not any("sem saldo" in w for w in _plan(out).warnings)


def test_no_free_address(db, shop):
    """RH-Z só cabe na bin grande e não há outra: o plano avisa, e o endereço padrão não muda ao aplicar."""
    from models import Product
    from services.pool_service import apply_pool

    z = db.get(Product, shop["z"])
    z.width, z.length = Decimal(35), Decimal(45)
    db.commit()
    prm, out = _run(db, shop, locs=shop["locs"][:3])
    assert _items(out[0]) == [("RH-Z", "R-01-3-1", ["RH-A"], None)]
    plan = _plan(out)
    assert plan.steps[0].action == "Definir endereço"
    assert any(w.startswith("1 item(ns) sem saldo perdem o endereço padrão") for w in plan.warnings)
    apply_pool(db, shop["locs"][:3], prm, results=out[0])
    x = out[0][0].rehomed[0]
    assert (x.done, x.missed) == (False, True) and _default(db, shop, shop["z"]) == shop["locs"][2]


def test_freed_bin_as_destination(db, shop):
    """Sem o endereço 4, RH-Z vai para uma das bins que RH-A desocupa; o passo diz de quem depende."""
    _prm, out = _run(db, shop, locs=shop["locs"][:3])
    assert _items(out[0]) == [("RH-Z", "R-01-3-1", ["RH-A"], "R-01-1-1")]
    assert _plan(out).steps[0].status == "livre quando sair: RH-A"


def test_focus_covers_items_outside_the_filter(db, shop):
    _prm, out = _run(db, shop, focus={shop["a"]})
    assert _items(out[0]) == [("RH-Z", "R-01-3-1", ["RH-A"], "R-01-4-1")]


def test_max_level_item_that_changes_address(db, shop):
    """Com o nível máximo, RH-Z entra no plano (espaço reservado): se o endereço dele muda, o passo aparece."""
    from models import StockPolicy
    from services.pool_service import apply_pool

    db.query(StockPolicy).filter_by(product_id=shop["z"]).one().max_level = Decimal(50)
    db.commit()
    prm, out = _run(db, shop, basis="max")
    z = next(p for r in out[0] for p in r.plans if p.sku == "RH-Z")
    (dst,) = z.planned
    assert dst != shop["locs"][2]
    x = out[0][0].rehomed[0]
    assert (x.sku, x.planned, x.dst_loc) == ("RH-Z", True, dst)
    assert "o plano reserva espaço" in _plan(out).steps[0].detail
    apply_pool(db, shop["locs"], prm, "max", results=out[0])
    assert x.done and _default(db, shop, shop["z"]) == dst and _rows(db, shop["z"]) == [(dst, 0.0)]


def test_unlimited_bins_have_no_relocation(db, shop):
    _prm, out = _run(db, shop, bins_mode="unlimited")
    assert _items(out[0]) == []


def test_steps_refer_to_the_right_number():
    """"Livre após o passo N" conta os passos que vêm antes das ondas (a realocação é o passo 1)."""
    from services.pool_optimizer import PoolBin, PoolResult, SkuPlan
    from services.pool_rehome import Rehome

    b1, b2, b3 = (PoolBin(i, i, f"R-0{i}", 1, 1, type_code="T") for i in (1, 2, 3))
    b1.orig, b2.orig, b2.contents, b3.contents = {"A": 5}, {"B": 5}, {"A": 5}, {"B": 5}
    plans = [SkuPlan("A", 1, 5, 5, {1: 5}, [(b2, 5)], orig_bins=[(b1, 5)]),
             SkuPlan("B", 2, 5, 5, {2: 5}, [(b3, 5)], orig_bins=[(b2, 5)])]
    res = PoolResult(plans, [b1, b2, b3], [], set())
    res.rehomed = [Rehome("Z", 3, 1, 3, "R-03", ["B"], 1, "R-01", b1, ["A"])]
    steps = _plan(([res], {i: (f"R-0{i}", 1, None) for i in (1, 2, 3)}, {}, [])).steps
    assert [(s.n, s.action, s.where, s.status) for s in steps[:3]] == [
        (1, "Realocar", "R-03", "livre quando sair: A"), (2, "Mover", "R-02 · T #1", "livre agora"),
        (3, "Mover", "R-01 · T #1", "livre após o(s) passo(s) 2")]
