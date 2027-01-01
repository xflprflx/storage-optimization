"""Execução passo a passo (services/plan_exec e plan_steps): fazer todos os passos dá o mesmo que aplicar de uma vez, cada
passo grava só a parte dele, e nenhum passa na frente do que depende."""
import random
from collections import Counter
from decimal import Decimal

import pytest

from services import plan_exec


def _world(code: str, seed: int, n_loc: int = 14, n_sku: int = 9, spread: bool = True):
    """Filial com bins de 3 tipos (o médio é meio do grande e pode fracionar) e saldo espalhado, registrado nas bins."""
    from database import SessionLocal
    from models import BinType, Branch, LocationBin, Product, StockItem, StockPolicy, StorageLocation
    from services.bin_content_service import refresh_contents

    rnd = random.Random(seed)
    with SessionLocal() as db:
        br = Branch(code=code, name="Execução " + code)
        big = BinType(code=f"{code}-G", name="Grande", height=Decimal(30), width=Decimal(40), length=Decimal(60))
        sml = BinType(code=f"{code}-P", name="Pequena", height=Decimal(12), width=Decimal(15), length=Decimal(30))
        db.add_all([br, big, sml])
        db.flush()
        mid = BinType(code=f"{code}-M", name="Meia", height=Decimal(30), width=Decimal(20), length=Decimal(60), parent_id=big.id,
                      div_w=2, div_l=1, allow_split=True)
        db.add(mid)
        db.flush()
        prods = []
        for i in range(n_sku):
            d = rnd.choice([(5, 5, 5), (10, 10, 10), (12, 18, 25), (8, 6, 20)])
            p = Product(sku=f"{code}-{i:02d}", name=f"Peça {i}", height=Decimal(d[0]), width=Decimal(d[1]), length=Decimal(d[2]),
                        weight=Decimal("0.1"))
            db.add(p)
            prods.append(p)
        db.flush()
        locs = []
        for i in range(n_loc):
            a, b, lv = "AB"[i % 2], f"{i // 8 + 1:02d}", str(i // 2 % 4 + 1)
            loc = StorageLocation(branch_id=br.id, aisle=a, bay=b, level=lv, position="1", compartment="", address=f"{code}{a}-{b}-{lv}-1")
            db.add(loc)
            db.flush()
            locs.append(loc.id)
            for t, n in ((big, rnd.choice([0, 1, 1])), (mid, rnd.choice([0, 0, 2])), (sml, rnd.choice([0, 1, 2]))):
                if n:
                    db.add(LocationBin(location_id=loc.id, bin_type_id=t.id, quantity=n))
        for p in prods[:-1]:
            for lid in rnd.sample(locs, rnd.choice([1, 1, 2, 3]) if spread else 1):
                db.add(StockItem(location_id=lid, product_id=p.id, quantity=Decimal(rnd.choice([1, 3, 6, 12]))))
        db.add(StockPolicy(branch_id=br.id, product_id=prods[-1].id, default_location_id=locs[0]))  # sem saldo
        db.flush()
        from services.stock_service import sync_default_locations

        sync_default_locations(db, {p.id for p in prods[:-1]})
        refresh_contents(db, locs, force=True)
        db.commit()
        return {"b": br.id, "locs": locs, "types": [big.id, sml.id, mid.id], "p": [p.id for p in prods]}


def _wipe(w):
    from database import SessionLocal
    from models import (BinContent, BinType, Branch, LocationBin, OptimizationApply, PlanExecution, PlanStep, Product, StockItem,
                        StockPolicy, StorageLocation)

    with SessionLocal() as db:
        exs = [i for (i,) in db.query(PlanExecution.id).filter_by(branch_id=w["b"])]
        db.query(PlanStep).filter(PlanStep.execution_id.in_(exs)).delete(synchronize_session=False)
        db.query(PlanExecution).filter_by(branch_id=w["b"]).delete()
        db.query(OptimizationApply).filter_by(branch_id=w["b"]).delete()
        db.query(StockPolicy).filter_by(branch_id=w["b"]).delete()
        for m in (BinContent, StockItem, LocationBin):
            db.query(m).filter(m.location_id.in_(w["locs"])).delete(synchronize_session=False)
        db.query(StorageLocation).filter_by(branch_id=w["b"]).delete()
        db.query(Product).filter(Product.id.in_(w["p"])).delete(synchronize_session=False)
        db.query(BinType).filter(BinType.id == w["types"][2]).delete(synchronize_session=False)
        db.query(BinType).filter(BinType.id.in_(w["types"])).delete(synchronize_session=False)
        db.query(Branch).filter_by(id=w["b"]).delete()
        db.commit()


@pytest.fixture()
def world(client):
    made = []

    def make(*a, **k):
        made.append(_world(*a, **k))
        return made[-1]
    yield make
    for w in made:
        _wipe(w)


def state(db, w) -> dict:
    """O cadastro sem a numeração das bins: por endereço, as bins com o que têm dentro e o saldo; e os endereços padrão."""
    from services.apply_log import capture
    from services.plan_steps import _level_keys, _phys

    c = capture(db, w["b"])
    code = {i: k[3] for i, k in _level_keys(db, w["b"]).items()}
    locs = {}
    for lid in map(str, w["locs"]):
        bins = Counter((t, lv, tuple(sorted(x.items()))) for t, lv, x in _phys(c["lb"].get(lid, []), c["bc"].get(lid, []), code))
        locs[lid] = (bins, {p: q for p, q in c["si"].get(lid, []) if q != "0"})
    return {"locs": locs, "pol": c["pol"], "occ": c["occ"]}


def run_all(db, ex, rnd=None):
    """Faz todos os passos, um de cada vez, numa ordem qualquer que respeite as dependências."""
    n = 0
    while True:
        ex = plan_exec.lock(db, ex.id)
        st = plan_exec.statuses(db, ex)
        free = [k for k in sorted(st) if st[k] == "pending" and not plan_exec.waiting(st, plan_exec.get_step(db, ex, k))]
        if not free:
            assert "pending" not in st.values()
            return n
        k = rnd.choice(free) if rnd else free[0]
        assert plan_exec.do(db, ex, plan_exec.get_step(db, ex, k)) == ""
        n += 1


POOL_CASES = {"plain": {}, "split": {"splits": True}, "short": {"short_split": True, "short_reuse": True, "short_staging": True},
              "all": {"splits": True, "short_split": True, "short_reuse": True, "short_rearrange": True, "short_staging": True, "mix_skus": True}}


def _pool_prm(db, **kw):
    from services.optimization_service import load_splits
    from services.pool_optimizer import PoolParams

    if kw.pop("splits", False):
        kw["splits"] = load_splits(db)
    return PoolParams(objective=kw.pop("objective", "min_bins"), **kw)


@pytest.mark.parametrize("case", list(POOL_CASES))
@pytest.mark.parametrize("seed", range(4))
def test_pool_steps_equal_apply(world, case, seed):
    from database import SessionLocal
    from services.plan_steps import start_pool
    from services.pool_service import apply_pool, run_pool

    w = world(f"X{seed}", seed)
    with SessionLocal() as db:
        prm = _pool_prm(db, **POOL_CASES[case])
        start = state(db, w)
        res = run_pool(db, w["locs"], prm)[0]
        try:
            ex, _out = start_pool(db, w["b"], w["locs"], prm, "stock", None, None, res, complete=True)
        except ValueError:
            pytest.skip("nenhum SKU completo")
        assert state(db, w) == start  # criar a execução não muda nada
        if ex is None:
            pytest.skip("nada a fazer")
        run_all(db, ex, random.Random(seed))
        db.expire_all()
        done = state(db, w)
        assert ex.status == "done" and ex.apply_id
        back = plan_exec.start_back(db, ex)
        run_all(db, back, random.Random(seed + 1))
        db.expire_all()
        undone = state(db, w)
        assert undone["locs"] == start["locs"]
        assert undone["pol"] == start["pol"]
        apply_pool(db, w["locs"], prm, results=run_pool(db, w["locs"], prm)[0], complete_only=True)
        direct = state(db, w)
        assert done["locs"] == direct["locs"]
        assert done["pol"] == direct["pol"]
        assert done["occ"] == direct["occ"]


@pytest.mark.parametrize("mode", ["existing", "free"])
@pytest.mark.parametrize("seed", range(4))
def test_address_steps_equal_apply(world, mode, seed):
    from database import SessionLocal
    from services.bin_optimizer import Params
    from services.optimization_service import apply
    from services.plan_steps import start_address

    w = world(f"Y{seed}", seed)
    with SessionLocal() as db:
        prm = Params(objective="min_volume", limit_inventory=mode == "existing", allowed_types=set(w["types"]))
        start = state(db, w)
        ex, n = start_address(db, w["b"], w["locs"], prm, None, None, None)
        assert state(db, w) == start
        assert ex is not None and n
        run_all(db, ex, random.Random(seed))
        db.expire_all()
        done = state(db, w)
        back = plan_exec.start_back(db, ex)
        run_all(db, back)
        db.expire_all()
        assert state(db, w)["locs"] == start["locs"]
        apply(db, w["locs"], prm)
        assert done["locs"] == state(db, w)["locs"]


# --------------------------------------------------------------------------- #
# As regras da execução, pela tela
# --------------------------------------------------------------------------- #
def _open(client, w, seed=1, **case):
    """Aplica o Pool do mundo `w`: (sessão do nº da execução, função de apontar)."""
    from database import SessionLocal
    from services.plan_steps import start_pool
    from services.pool_service import run_pool

    with SessionLocal() as db:
        prm = _pool_prm(db, **case)
        ex, _o = start_pool(db, w["b"], w["locs"], prm, "stock", None, None, run_pool(db, w["locs"], prm)[0], complete=True)
        eid = ex.id

    def post(path, key="celular-1", **body):
        return client.post(f"/optimization/executions/{eid}/{path}", json={"key": key, **body})
    return eid, post


def _steps(db, eid):
    from models import PlanStep

    db.expire_all()
    return db.query(PlanStep).filter_by(execution_id=eid).order_by(PlanStep.n).all()


def test_each_step_changes_only_its_part_and_can_be_repeated(client, db, world):
    from models import StockItem

    w = world("ZA", 1)
    eid, post = _open(client, w)
    before = state(db, w)
    step = post("next").json()["step"]
    assert step["n"] == 1 and not step["stale"] and not step["wait"]
    assert state(db, w) == before
    r = post("done", n=1)
    assert r.status_code == 200 and r.json()["state"]["made"] == 1 and r.json()["step"]["n"] != 1
    now = state(db, w)
    changed = {l for l in before["locs"] if before["locs"][l] != now["locs"][l]}
    op = _steps(db, eid)[0].ops[0]
    assert changed and changed <= {str(op["a"][0]), str(op["b"][0])}
    total = db.query(StockItem).filter(StockItem.location_id.in_(w["locs"])).count()
    r = post("done", n=1)  # a resposta se perdeu e o aparelho manda de novo: não grava outra vez
    assert r.status_code == 200 and r.json()["state"]["made"] == 1
    assert state(db, w) == now and db.query(StockItem).filter(StockItem.location_id.in_(w["locs"])).count() == total
    assert post("done", key="celular-2", n=1).status_code == 409  # outro aparelho: já foi feito
    r = post("undo", n=1)
    assert r.status_code == 200 and r.json()["step"]["n"] == 1 and state(db, w) == before


def test_a_step_waits_for_the_ones_that_free_its_place(client, db, world):
    w = world("ZB", 0)
    eid, post = _open(client, w)
    dep = next(s for s in _steps(db, eid) if s.after)
    first = dep.after[0]
    before = state(db, w)
    r = post("done", n=dep.n)
    assert r.status_code == 409 and str(first) in r.json()["error"] and state(db, w) == before
    assert post("skip", n=first).status_code == 200
    r = post("open", n=dep.n).json()
    assert first in r["step"]["wait"] and r["state"]["count"]["blocked"] >= 1
    seen = set()
    while (j := post("next").json())["step"] is not None:  # a tela nunca oferece o que depende do pulado
        assert not j["step"]["wait"] and j["step"]["n"] not in (first, dep.n)
        seen.add(j["step"]["n"])
        assert post("done", n=j["step"]["n"]).status_code == 200
    assert seen and post("retry").json()["step"]["n"] == first


def test_two_people_never_get_the_same_step(client, db, world):
    from datetime import datetime, timedelta

    from models import PlanStep

    w = world("ZC", 1)
    eid, post = _open(client, w)
    a, b = post("next", key="A").json()["step"]["n"], post("next", key="B").json()["step"]["n"]
    assert a != b
    before = state(db, w)
    r = post("done", key="B", n=a)
    assert r.status_code == 409 and r.json()["taken"] and state(db, w) == before
    assert post("open", key="B", n=a).status_code == 409
    assert post("next", key="A").json()["step"]["n"] == a  # a página recarregada volta ao mesmo passo
    db.query(PlanStep).filter_by(execution_id=eid, n=a).update(
        {"claim_at": datetime.now() - timedelta(minutes=plan_exec.CLAIM_MIN, seconds=5)})
    db.commit()
    assert post("open", key="B", n=a).status_code == 200  # reserva vencida: outro pode pegar
    assert post("done", key="A", n=a).status_code == 409
    post("release", key="B")
    assert post("open", key="A", n=a).status_code == 200


def test_changed_stock_blocks_the_step_and_nothing_is_written(client, db, world):
    from models import StockItem

    w = world("ZD", 1)
    eid, post = _open(client, w)
    s = next(s for s in _steps(db, eid) if not s.after and s.ops[0]["t"] == "move" and Decimal(s.ops[0]["q"]) > 1)
    o = s.ops[0]
    si = db.query(StockItem).filter_by(product_id=o["pid"], location_id=o["a"][0]).one()
    old, si.quantity = si.quantity, Decimal("0.5")
    db.commit()
    before = state(db, w)
    assert "0,5" in post("open", n=s.n).json()["step"]["stale"]
    r = post("done", n=s.n)
    assert r.status_code == 409 and "0,5" in r.json()["error"] and state(db, w) == before
    r = client.post(f"/optimization/executions/{eid}/batch", json={"key": "x"}).json()  # todos de uma vez: para nele e diz por quê
    assert "0,5" in r["why"]
    db.expire_all()
    db.query(StockItem).filter_by(product_id=o["pid"], location_id=o["a"][0]).update({"quantity": old})
    db.commit()


def test_changed_bins_block_the_step(client, db, world):
    from models import LocationBin

    w = world("ZE", 1)
    eid, post = _open(client, w)
    s = next(s for s in _steps(db, eid) if not s.after and s.ops[0]["t"] == "move")
    lid = s.ops[0]["a"][0]
    db.add(LocationBin(location_id=lid, bin_type_id=w["types"][0], quantity=1, shelf_level_id=None)
           if not db.query(LocationBin).filter_by(location_id=lid, bin_type_id=w["types"][0]).count() else
           LocationBin(location_id=lid, bin_type_id=w["types"][1], quantity=1))
    db.commit()
    before = state(db, w)
    assert post("done", n=s.n).status_code == 409 and state(db, w) == before


def test_found_less_moves_what_was_found(client, db, world):
    from models import StockItem

    w = world("ZF", 1)
    eid, post = _open(client, w)
    s = next(s for s in _steps(db, eid) if not s.after and s.ops[0]["t"] == "move" and s.ops[0]["a"][0] != s.ops[0]["b"][0]
             and Decimal(s.ops[0]["q"]) > 1)
    o = s.ops[0]
    q = Decimal(o["q"])
    total = lambda: sum(x.quantity for x in db.query(StockItem).filter_by(product_id=o["pid"]))  # noqa: E731
    at = lambda lid: sum(x.quantity for x in db.query(StockItem).filter_by(product_id=o["pid"], location_id=lid))  # noqa: E731
    t0, a0, b0, start = total(), at(o["a"][0]), at(o["b"][0]), state(db, w)
    assert post("done", n=s.n, qty=float(q) + 1).status_code == 409  # não aceita mais que o plano
    assert post("done", n=s.n, qty=1).status_code == 200
    db.expire_all()
    assert (total(), at(o["a"][0]), at(o["b"][0])) == (t0, a0 - 1, b0 + 1)
    done = _steps(db, eid)[s.n - 1]
    assert done.status == "partial" and done.found_qty == 1
    assert post("undo", n=s.n).status_code == 200 and state(db, w) == start


def test_problem_writes_nothing_and_closing_keeps_the_done_steps(client, db, world):
    from models import OptimizationApply, PlanExecution

    w = world("ZG", 1)
    eid, post = _open(client, w)
    start = state(db, w)
    assert post("problem", n=1, reason="busy", note="caixa de outro item").status_code == 200
    assert post("problem", n=2, reason="xxx").status_code == 409
    assert state(db, w) == start
    n = post("next").json()["step"]["n"]
    post("done", n=n)
    mid = state(db, w)
    page = client.get(f"/optimization/executions/{eid}").text
    assert "Destino ocupado · caixa de outro item" in page and "Encerrar com pendências" in page
    client.post(f"/optimization/executions/{eid}/close")
    db.expire_all()
    ex = db.get(PlanExecution, eid)
    assert ex.status == "closed" and state(db, w) == mid
    left = next(s.n for s in _steps(db, eid) if s.status == "problem")
    assert post("done", n=left).status_code == 409
    log = db.get(OptimizationApply, ex.apply_id)  # o que foi feito se desfaz de uma vez, como antes
    r = client.post(f"/optimization/applies/{log.id}/undo", follow_redirects=False)
    assert "level=secondary" in r.headers["location"] and state(db, w)["locs"] == start["locs"]


def test_running_execution_blocks_another_over_the_same_places(client, db, world):
    from models import PlanExecution

    w = world("ZH", 1)
    one, _p1 = _open(client, w)
    two, post = _open(client, w)  # a primeira nem tinha começado: dá lugar à nova
    db.expire_all()
    assert db.get(PlanExecution, one).status == "cancelled" and db.get(PlanExecution, two).status == "open"
    assert post("next").status_code == 200
    with pytest.raises(ValueError, match=f"nº {two}"):
        _open(client, w)
    page = client.get("/imports/stock").text
    assert "Há execução de plano em andamento" in page and f"/optimization/executions/{two}" in page


def test_selected_skus_only(client, db, world):
    """A execução lista só o que foi aplicado: os SKUs escolhidos e os que precisam sair do lugar deles."""
    from database import SessionLocal
    from models import Product
    from services.plan_steps import start_pool
    from services.pool_service import run_pool

    w = world("ZI", 1)
    with SessionLocal() as s:
        prm = _pool_prm(s)
        res = run_pool(s, w["locs"], prm)[0]
        moved = sorted(p.sku for r in res for p in r.plans if p.moves)
        ex, (_n, _nl, applied, _left) = start_pool(s, w["b"], w["locs"], prm, "stock", {moved[0]}, None, res)
        pids = {o["pid"] for st in _steps(s, ex.id) for o in st.ops if o["t"] == "move"}
        skus = {x for (x,) in s.query(Product.sku).filter(Product.id.in_(pids))}
        assert moved[0] in skus and skus <= applied and len(skus) < len(moved)
        rest = {p for (p,) in s.query(Product.id).filter(Product.id.in_(w["p"])) if p not in pids}
        before = state(s, w)
        run_all(s, ex)
        s.expire_all()
        after = state(s, w)
        for l in before["locs"]:
            for p in rest:
                assert before["locs"][l][1].get(p) == after["locs"][l][1].get(p)


# --------------------------------------------------------------------------- #
# Estantes e planta
# --------------------------------------------------------------------------- #
def _shelves(db, bid) -> dict:
    """Estrutura, vãos e capacidades de cada estante e a planta da filial."""
    from models import BayStructure, BranchLayout, LevelCapacity, ShelfLevel

    db.expire_all()
    caps = {(c.shelf_level_id, c.bin_type_id): c.max_bins for c in db.query(LevelCapacity)}
    lay = db.query(BranchLayout).filter_by(branch_id=bid).one_or_none()
    return {"st": {(x.aisle, x.bay): x.structure_type_id for x in db.query(BayStructure).filter_by(branch_id=bid)},
            "lv": {(x.aisle, x.bay, x.level): (x.height_cm, tuple(sorted((t, n) for (s, t), n in caps.items() if s == x.id)))
                   for x in db.query(ShelfLevel).filter_by(branch_id=bid)},
            "plan": plan_exec._clean(lay.data) if lay is not None else None}


def test_combined_steps_change_shelf_by_shelf_and_go_back(db):
    from models import PlanExecution, RecompositionLog, StorageLocation
    from services.branch_layout import clean, get_layout
    from services.proposals import propose_combined, start_combined
    from tests import test_proposals

    test_proposals.WIDTHS["PXE"] = 777
    bid = test_proposals._with_plan(db, "PXE")
    lid = db.query(StorageLocation).filter_by(branch_id=bid, address="S-11-1-1").one().id
    res = propose_combined(db, bid, None, assign={"X": [(lid, 1)]}, pieces="unlimited")
    idx = next(i for i, o in enumerate(res["options"]) if not o["variant"].get("current") and o["feasible"])
    start = _shelves(db, bid)
    ex, msg, level = start_combined(db, res, idx)
    assert level == "success", msg
    assert _shelves(db, bid) == start and ex.kind == "combined"
    steps = _steps(db, ex.id)
    bays = [s for s in steps if s.ops[0]["t"] == "bay"]
    recs = [s for s in steps if s.ops[0]["t"] == "recomp"]
    assert bays and len(recs) == 6
    # a recomposição de uma estante muda só ela, e se desfaz sozinha
    r = next(s for s in recs if not s.after) if any(not s.after for s in recs) else None
    if r is not None:
        k = tuple(r.ops[0]["bay"])
        plan_exec.do(db, plan_exec.lock(db, ex.id), plan_exec.get_step(db, ex, r.n), "eu")
        now = _shelves(db, bid)
        assert {b for b in now["st"] if now["st"][b] != start["st"][b]} == {k} and now["plan"] == start["plan"]
        plan_exec.undo_step(db, plan_exec.lock(db, ex.id), plan_exec.get_step(db, ex, r.n))
        assert _shelves(db, bid) == start
    # a planta só muda depois da última estante do corredor
    for s in bays:
        assert _shelves(db, bid)["plan"] == start["plan"] or len({b.ops[0]["group"] for b in bays}) > 1
        plan_exec.do(db, plan_exec.lock(db, ex.id), plan_exec.get_step(db, ex, s.n), "eu")
    assert _shelves(db, bid)["plan"] == clean(res["options"][idx]["variant"]["data"])
    last = bays[-1].n
    plan_exec.undo_step(db, plan_exec.lock(db, ex.id), plan_exec.get_step(db, ex, last))
    assert _shelves(db, bid)["plan"] != clean(res["options"][idx]["variant"]["data"])
    run_all(db, ex)
    ex = db.get(PlanExecution, ex.id)
    assert ex.status == "done" and "_prev" in get_layout(db, bid, None).data
    log = db.get(RecompositionLog, ex.data["recomp_log"])
    assert len(log.data["before"]) == 6 and not log.undone
    back = plan_exec.start_back(db, ex)
    assert len(_steps(db, back.id)) == len(steps)
    run_all(db, back)
    assert _shelves(db, bid) == start
    db.expire_all()
    assert db.get(RecompositionLog, log.id).undone and "_prev" not in get_layout(db, bid, None).data


def test_edited_plan_blocks_the_move(db):
    from services.branch_layout import get_layout
    from services.plan_steps import start_shelves
    from tests import test_proposals

    test_proposals.WIDTHS["PXF"] = 779
    bid = test_proposals._with_plan(db, "PXF")
    lay = get_layout(db, bid, None)
    new = {**lay.data, "rows": [{**r, "x": r["x"] + 100, "y": r["y"] + 100} for r in lay.data["rows"]]}
    ex = start_shelves(db, "rearrange", bid, None, [], new)
    lay = get_layout(db, bid, None)
    lay.data = {**lay.data, "rows": [{**r, "x": r["x"] + 50} for r in lay.data["rows"]]}
    db.commit()
    edited = _shelves(db, bid)
    with pytest.raises(plan_exec.Stale, match="planta"):
        plan_exec.do(db, plan_exec.lock(db, ex.id), plan_exec.get_step(db, ex, 1), "eu")
    db.rollback()
    assert _shelves(db, bid) == edited
