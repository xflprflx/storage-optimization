"""Execução passo a passo: o que mudou entre criar a lista e apontar "Feito" (bin de destino ocupada, bin que deixou de
caber no vão novo) e a volta feita só em parte. Os testes conferem o que ficou gravado no banco."""
from decimal import Decimal

import pytest

from services import plan_exec
from tests.test_plan_exec import _open, _shelves, _steps, run_all, state, world  # noqa: F401  (world: fixture)


# --------------------------------------------------------------------------- #
# 1. Pool: bin de destino
# --------------------------------------------------------------------------- #
def _slot(db, eid, lid, uid) -> tuple:
    """(tipo, nº) no cadastro da bin `uid` da execução."""
    from models import PlanExecution

    db.expire_all()
    seq: dict = {}
    for u, t, _lv in db.get(PlanExecution, eid).bins[str(lid)]:
        seq[t] = seq.get(t, 0) + 1
        if u == uid:
            return t, seq[t]
    raise AssertionError("bin não encontrada")


def _first_move(db, eid):
    """O 1º passo livre que leva um SKU para uma bin de outro endereço."""
    return next(s for s in _steps(db, eid) if not s.after and s.ops[0]["t"] == "move" and s.ops[0]["b"][1] is not None
                and s.ops[0]["a"][0] != s.ops[0]["b"][0])


def _put(db, lid, slot, pid, qty) -> None:
    """Outro SKU entra na bin: saldo e conteúdo, sem mexer nas bins do endereço."""
    from models import BinContent, StockItem

    db.add_all([StockItem(location_id=lid, product_id=pid, quantity=Decimal(qty)),
                BinContent(location_id=lid, bin_type_id=slot[0], seq=slot[1], product_id=pid, quantity=Decimal(qty), presumed=False)])
    db.commit()


def _refused(client, db, w, eid, post, n, text) -> None:
    """"Feito" e "Apontar todos" recusam o passo `n` com o aviso, sem mudar saldos, bins, conteúdo nem o passo."""
    before = state(db, w)
    seen = post("open", n=n).json()["step"]
    assert text in seen["stale"]
    r = post("done", n=n)
    assert r.status_code == 409 and text in r.json()["error"]
    db.expire_all()
    assert state(db, w) == before
    post("release")
    j = client.post(f"/optimization/executions/{eid}/batch", json={"key": "lote"}).json()
    assert f"Passo {n}:" in j["why"] and text in j["why"]
    st = _steps(db, eid)[n - 1]
    assert (st.status, st.changes, st.done_at, st.order_no) == ("pending", None, None, 0)


def _only(db, eid, n) -> None:
    """Pula os outros passos livres, para o apontamento em massa começar no passo `n`."""
    from models import PlanStep

    db.query(PlanStep).filter(PlanStep.execution_id == eid, PlanStep.n < n).update({"status": "skipped"})
    db.commit()


def test_pool_refuses_destination_bin_taken_by_another_sku(client, db, world):  # noqa: F811
    w = world("RA", 1)
    eid, post = _open(client, w)
    s = _first_move(db, eid)
    lid, uid = s.ops[0]["b"]
    _put(db, lid, _slot(db, eid, lid, uid), w["p"][-1], 1)  # as bins do endereço continuam as mesmas
    _only(db, eid, s.n)
    before = state(db, w)
    _refused(client, db, w, eid, post, s.n, "RA-08")
    assert state(db, w) == before  # o apontamento em massa parou nele: nada foi gravado


def test_pool_accepts_when_the_other_sku_leaves(client, db, world):  # noqa: F811
    from models import BinContent, StockItem

    w = world("RB", 1)
    eid, post = _open(client, w)
    s = _first_move(db, eid)
    lid, uid = s.ops[0]["b"]
    slot = _slot(db, eid, lid, uid)
    _put(db, lid, slot, w["p"][-1], 1)
    assert post("done", n=s.n).status_code == 409
    for m in (StockItem, BinContent):
        db.query(m).filter_by(location_id=lid, product_id=w["p"][-1]).delete()
    db.commit()
    assert post("done", n=s.n).status_code == 200
    db.expire_all()
    got = db.query(BinContent).filter_by(location_id=lid, bin_type_id=slot[0], seq=slot[1]).all()
    assert [(c.product_id, c.quantity) for c in got] == [(s.ops[0]["pid"], Decimal(s.ops[0]["q"]))]


def test_pool_refuses_when_the_destination_no_longer_holds_the_quantity(client, db, world):  # noqa: F811
    from models import Product

    w = world("RC", 1)
    eid, post = _open(client, w)
    s = _first_move(db, eid)
    p = db.get(Product, s.ops[0]["pid"])
    p.height, p.width, p.length = Decimal(300), Decimal(300), Decimal(300)  # medida corrigida: não cabe em bin nenhuma
    db.commit()
    _only(db, eid, s.n)
    _refused(client, db, w, eid, post, s.n, "Não cabe na bin de destino")


def _old_format(db, eid, run=None) -> None:
    """A execução como a versão anterior a gravava: sem os parâmetros da rodada nem o que o plano previa em cada bin."""
    from models import PlanExecution

    ex = db.get(PlanExecution, eid)
    ex.data = {k: v for k, v in ex.data.items() if k != "pool"}
    ex.run_id = run
    db.commit()
    for s in _steps(db, eid):
        s.ops = [{k: v for k, v in o.items() if k not in ("with", "load", "dims")} for o in s.ops]
    db.commit()
    db.expire_all()
    assert "pool" not in db.get(PlanExecution, eid).data
    assert not any({"with", "load"} & o.keys() for s in _steps(db, eid) for o in s.ops)


def _places(db, o) -> tuple:
    """Saldo e conteúdo das bins na origem e no destino da movimentação, lidos do banco."""
    from models import BinContent, StockItem

    db.expire_all()
    lids = [o["a"][0], o["b"][0]]
    return (sorted((x.location_id, x.product_id, x.quantity) for x in db.query(StockItem).filter(StockItem.location_id.in_(lids))),
            sorted((x.location_id, x.bin_type_id, x.seq, x.product_id, x.quantity)
                   for x in db.query(BinContent).filter(BinContent.location_id.in_(lids))))


@pytest.mark.parametrize("how", ["done", "batch"])
@pytest.mark.parametrize("size, text", [(300, "Não cabe na bin de destino"), (None, "sem medidas")])
def test_old_format_execution_checks_the_capacity_of_today(client, db, world, how, size, text):  # noqa: F811
    from models import Product

    w = world(f"RO{how[0]}{'G' if size else 'N'}".upper(), 1)
    eid, post = _open(client, w)
    _old_format(db, eid)
    s = _first_move(db, eid)
    n, o = s.n, s.ops[0]
    _only(db, eid, n)
    p = db.get(Product, o["pid"])
    p.height = p.width = p.length = Decimal(size) if size else None
    db.commit()
    before, all_before = _places(db, o), state(db, w)
    assert before[0] and before[1]
    if how == "done":
        r = post("done", n=n)
        assert r.status_code == 409
        why = r.json()["error"]
    else:
        j = post("batch").json()
        assert j["made"] == 0
        why = j["why"]
    assert text in why and "gere uma nova" in why
    assert _places(db, o) == before and state(db, w) == all_before
    st = _steps(db, eid)[n - 1]
    assert (st.status, st.changes, st.done_at, st.order_no) == ("pending", None, None, 0)


@pytest.mark.parametrize("seed", range(4))
def test_old_format_execution_still_finishes_and_goes_back(client, db, world, seed):  # noqa: F811
    """Sem nada mudado, a execução antiga vai até o fim, e a volta dela também."""
    from models import PlanExecution

    w = world(f"RP{seed}", seed)
    start = state(db, w)
    eid, _post_ = _open(client, w)
    _old_format(db, eid)
    run_all(db, db.get(PlanExecution, eid))
    db.commit()
    ex = db.get(PlanExecution, eid)
    assert ex.status == "done"
    run_all(db, plan_exec.start_back(db, ex))
    db.commit()
    assert state(db, w)["locs"] == start["locs"]


def test_old_format_execution_uses_the_parameters_of_its_run(client, db, world):  # noqa: F811
    """A rodada guardada diz como a capacidade foi calculada: só pelo volume, uma peça de 61 cm cabe numa bin de 60."""
    from models import OptimizationRun, Product

    w = world("RQ", 1)
    eid, post = _open(client, w)
    run = OptimizationRun(kind="pool", key="RQ", params={"objective": "min_bins", "weight": "1"})  # sem "geometry"
    db.add(run)
    db.flush()
    rid = run.id
    s = _first_move(db, eid)
    p = db.get(Product, s.ops[0]["pid"])
    p.height, p.width, p.length = Decimal(1), Decimal(61), Decimal(1)  # não entra em nenhuma bin, mas o volume cabe
    db.commit()
    _old_format(db, eid)
    assert post("done", n=s.n).status_code == 409
    _old_format(db, eid, rid)
    r = post("done", n=s.n)
    assert r.status_code == 200, r.json()


@pytest.mark.parametrize("qty, ok", [("1", True), ("5000", False)])
def test_pool_with_mixing_checks_only_the_room(client, db, world, qty, ok):  # noqa: F811
    from models import BinContent, Product

    w = world("RD" + ("A" if ok else "B"), 1)
    for pid in w["p"]:  # medidas pequenas: sobra lugar na bin para 1 unidade de outro SKU, não para 5000
        p = db.get(Product, pid)
        p.height = p.width = p.length = Decimal(2)
    db.commit()
    eid, post = _open(client, w, mix_skus=True)
    s = _first_move(db, eid)
    lid, uid = s.ops[0]["b"]
    slot = _slot(db, eid, lid, uid)
    _put(db, lid, slot, w["p"][-1], qty)
    _only(db, eid, s.n)
    if not ok:
        return _refused(client, db, w, eid, post, s.n, "Não cabe na bin de destino")
    assert post("done", n=s.n).status_code == 200
    db.expire_all()
    got = {c.product_id for c in db.query(BinContent).filter_by(location_id=lid, bin_type_id=slot[0], seq=slot[1])}
    assert {s.ops[0]["pid"], w["p"][-1]} <= got


# --------------------------------------------------------------------------- #
# 2. Recomposição: as bins de agora no vão novo
# --------------------------------------------------------------------------- #
def _bay(db, code: str):
    """Uma estante de 4 níveis com vão de 45 cm (espessura 2, furação 5) e uma bin de 20 cm nos níveis 1 e 2."""
    from models import BinType, Branch, LocationBin, StorageLocation, StructureKind, StructureType
    from services.structure_service import apply_structure

    br = Branch(code=code, name=code)
    k = StructureKind(name=f"Estante {code}", pitch_cm=Decimal(5), beam_cm=Decimal(2), notes="")
    db.add_all([br, k])
    db.flush()
    st = StructureType(code=f"{code}-E", name=code, kind=k.name, kind_id=k.id, width=Decimal(97), depth=Decimal(60),
                       height=Decimal(200), levels=4, level_height=Decimal(45))
    bt = BinType(code=f"{code}-B", name=code, height=Decimal(20), width=Decimal(30), length=Decimal(40))
    db.add_all([st, bt])
    db.flush()
    for lv in ("1", "2"):
        loc = StorageLocation(branch_id=br.id, aisle="R", bay="01", level=lv, position="1", compartment="", address=f"{code}-{lv}")
        db.add(loc)
        db.flush()
        db.add(LocationBin(location_id=loc.id, bin_type_id=bt.id, quantity=1))
    db.flush()
    apply_structure(db, [(br.id, None, "R", "01")], st)
    db.commit()
    return br.id, bt.id


def _recomp(db, code: str):
    from services.plan_steps import start_shelves
    from services.recompose import propose

    bid, tid = _bay(db, code)
    res = propose(db, bid, None, pieces="unlimited", allow_swap=False)
    assert res["changes"][0]["vaos_to"][:2] == [28.0, 28.0]
    return bid, tid, start_shelves(db, "recompose", bid, None, res["changes"]).id


def _post(client, eid):
    return lambda path, **body: client.post(f"/optimization/executions/{eid}/{path}", json={"key": "celular-1", **body})


def _not_done(client, db, eid, n, text) -> None:
    post = _post(client, eid)
    assert text in post("open", n=n).json()["step"]["stale"]
    r = post("done", n=n)
    assert r.status_code == 409 and text in r.json()["error"]
    post("release")
    why = post("batch").json()["why"]
    assert text in why and f"Passo {n}:" in why
    st = _steps(db, eid)[n - 1]
    assert (st.status, st.changes) == ("pending", None)


def test_recompose_refuses_a_bin_that_no_longer_fits(client, db):
    from models import BinType

    bid, tid, eid = _recomp(db, "VA")
    db.get(BinType, tid).height = Decimal(35)
    db.commit()
    start = _shelves(db, bid)
    assert start["lv"][("R", "01", "1")][0] == 45
    _not_done(client, db, eid, 1, "28")
    assert _shelves(db, bid) == start
    db.get(BinType, tid).height = Decimal(20)  # a medida volta: o passo vale de novo
    db.commit()
    assert _post(client, eid)("done", n=1).status_code == 200
    assert _shelves(db, bid)["lv"][("R", "01", "1")][0] == 28


def test_recompose_uses_the_gap_of_the_bay(client, db):
    """A folga acima da bin da estante mudou: 20 + 10 cm não cabem em 28."""
    from models import BayStructure

    bid, _tid, eid = _recomp(db, "VB")
    link = db.query(BayStructure).filter_by(branch_id=bid).one()
    link.cap_params = {**(link.cap_params or {}), "top_gap": 10}
    db.commit()
    start = _shelves(db, bid)
    _not_done(client, db, eid, 1, "28")
    assert _shelves(db, bid) == start


def test_recompose_proposal_keeps_the_gap_of_the_bay(db):
    """A proposta nasce com a folga da estante: o passo dela pode ser feito."""
    from models import BayStructure
    from services.plan_steps import start_shelves
    from services.recompose import propose

    bid, _tid = _bay(db, "VC")
    link = db.query(BayStructure).filter_by(branch_id=bid).one()
    link.cap_params = {**(link.cap_params or {}), "top_gap": 10}
    db.commit()
    res = propose(db, bid, None, pieces="unlimited", allow_swap=False)
    assert res["changes"][0]["vaos_to"][:2] == [33.0, 33.0]  # 20 + 10, com a base num furo de 5 em 5
    ex = start_shelves(db, "recompose", bid, None, res["changes"])
    run_all(db, ex)
    assert _shelves(db, bid)["lv"][("R", "01", "1")][0] == 33


def test_going_back_refuses_a_bin_that_no_longer_fits(client, db):
    """A volta da recomposição também confere: um nível que ganha vão não volta ao vão antigo com uma bin mais alta nele."""
    from models import BinType, LocationBin, PlanExecution, StorageLocation

    bid, tid, eid = _recomp(db, "VD")
    assert _post(client, eid)("done", n=1).status_code == 200
    back = plan_exec.start_back(db, db.get(PlanExecution, eid)).id
    tall = BinType(code="VD-T", name="alta", height=Decimal(42), width=Decimal(30), length=Decimal(40))
    db.add(tall)
    db.flush()
    loc = db.query(StorageLocation).filter_by(branch_id=bid, level="1").one()
    db.query(LocationBin).filter_by(location_id=loc.id).update({"bin_type_id": tall.id})
    db.commit()
    start = _shelves(db, bid)
    _not_done(client, db, back, 1, "45")
    assert _shelves(db, bid) == start
    db.query(LocationBin).filter_by(location_id=loc.id).update({"bin_type_id": tid})
    db.commit()
    assert _post(client, back)("done", n=1).status_code == 200
    assert _shelves(db, bid)["lv"][("R", "01", "1")][0] == 45


def test_combined_refuses_only_the_recomposition_that_no_longer_fits(client, db):
    from models import BinType, PlanStep, StorageLocation
    from services.proposals import propose_combined, start_combined
    from tests import test_proposals

    test_proposals.WIDTHS["VEC"] = 781
    bid = test_proposals._with_plan(db, "VEC")
    lid = db.query(StorageLocation).filter_by(branch_id=bid, address="S-11-1-1").one().id
    res = propose_combined(db, bid, None, assign={"X": [(lid, 1)]}, pieces="unlimited")
    idx = next(i for i, o in enumerate(res["options"]) if not o["variant"].get("current") and o["feasible"])
    ex, msg, _lv = start_combined(db, res, idx)
    assert ex is not None and ex.kind == "combined", msg
    eid = ex.id
    steps = _steps(db, eid)
    rec = next(s for s in steps if s.ops[0]["t"] == "recomp")
    for n in [s.n for s in steps if s.ops[0]["t"] == "bay"]:
        assert _post(client, eid)("done", n=n).status_code == 200  # mudar a estante de lugar não depende do vão
    db.query(BinType).filter_by(code="VEC-BX").one().height = Decimal(70)
    db.commit()
    db.query(PlanStep).filter(PlanStep.execution_id == eid, PlanStep.n < rec.n, PlanStep.status == "pending").update({"status": "skipped"})
    db.commit()
    start = _shelves(db, bid)
    _not_done(client, db, eid, rec.n, "-".join(rec.ops[0]["bay"]))
    assert _shelves(db, bid) == start


# --------------------------------------------------------------------------- #
# 3. Volta feita em parte
# --------------------------------------------------------------------------- #
def _six(db, code: str, staging: bool = False):
    """6 unidades movidas do endereço A para o B numa execução terminada (com `staging`, em duas pernas pela espera)."""
    from models import BinContent, BinType, Branch, LocationBin, Product, StockItem, StorageLocation

    br = Branch(code=code, name=code)
    bt = BinType(code=f"{code}-B", name=code, height=Decimal(30), width=Decimal(40), length=Decimal(60))
    p = Product(sku=f"{code}-1", name=code, height=Decimal(10), width=Decimal(10), length=Decimal(10), weight=Decimal("0.1"))
    db.add_all([br, bt, p])
    db.flush()
    a, b = (StorageLocation(branch_id=br.id, aisle="A", bay="01", level=lv, position="1", compartment="", address=f"{code}-{lv}")
            for lv in "12")
    db.add_all([a, b])
    db.flush()
    db.add_all([LocationBin(location_id=x.id, bin_type_id=bt.id, quantity=1) for x in (a, b)])
    db.add_all([StockItem(location_id=a.id, product_id=p.id, quantity=Decimal(6)),
                BinContent(location_id=a.id, bin_type_id=bt.id, seq=1, product_id=p.id, quantity=Decimal(6), presumed=False)])
    from services.stock_service import refresh_occupancy, sync_default_locations

    db.flush()
    sync_default_locations(db, {p.id})
    refresh_occupancy(db, [a.id, b.id])
    db.commit()
    view = {"group": ["Onda {wave}", {"wave": 1}], "action": "Mover", "tone": "move", "sku": p.sku, "name": "", "qty": "6",
            "src": a.address, "dst": b.address}
    op = {"t": "move", "pid": p.id, "q": "6", "a": [a.id, 1], "b": [b.id, 2]}
    steps = [{"view": view, "ops": [op], "after": []}]
    if staging:
        steps = [{"view": {**view, "action": "Para a espera", "pair": 2}, "ops": [{**op, "b": [a.id, None]}], "after": []},
                 {"view": {**view, "action": "Da espera", "pair": 1}, "ops": [{**op, "a": [a.id, None]}], "after": [1]}]
    ex = plan_exec.create(db, "pool", br.id, steps, [f"L{a.id}", f"L{b.id}"],
                          {str(a.id): [[1, bt.id, ""]], str(b.id): [[2, bt.id, ""]]}, {"scope": [a.id, b.id], "pol": {str(p.id): b.id}})
    run_all(db, ex)
    db.commit()  # solta a trava da execução
    assert ex.status == "done" and ex.apply_id
    return {"b": br.id, "p": p.id, "at": (a.id, b.id), "ex": ex.id, "apply": ex.apply_id}


def _now(db, w) -> tuple:
    """(saldo em A, saldo em B, na bin de A, na bin de B)."""
    from models import BinContent, StockItem

    db.expire_all()
    one = lambda m, l: sum((x.quantity for x in db.query(m).filter_by(location_id=l, product_id=w["p"])), Decimal(0))  # noqa: E731
    return tuple(int(one(m, l)) for m in (StockItem, BinContent) for l in w["at"])


def _back(client, db, w):
    from models import PlanExecution

    r = client.post(f"/optimization/executions/{w['ex']}/back", follow_redirects=False)
    db.expire_all()
    bid = db.query(PlanExecution).filter_by(branch_id=w["b"], kind="rollback").one().id
    assert f"/optimization/executions/{bid}" in r.headers["location"]
    return bid, _post(client, bid)


def _ends(db, w, bid) -> tuple:
    """(situação da volta, aplicação original desfeita?)."""
    from models import OptimizationApply, PlanExecution

    db.expire_all()
    return db.get(PlanExecution, bid).status, db.get(OptimizationApply, w["apply"]).undone


def test_partial_return_keeps_the_difference_pending(client, db):
    from models import StockPolicy

    w = _six(db, "PA")
    assert _now(db, w) == (0, 6, 0, 6)
    bid, post = _back(client, db, w)
    j = post("done", n=1, qty=2).json()
    assert _now(db, w) == (2, 4, 2, 0)  # o que não foi encontrado: saldo de B, fora de bin, a conferir
    assert _ends(db, w, bid) == ("open", False)
    assert [(s.status, s.found_qty) for s in _steps(db, bid)] == [("partial", Decimal(2)), ("pending", None)]
    assert j["step"]["n"] == 2 and j["step"]["qty"] == "4" and (j["state"]["made"], j["state"]["total"]) == (1, 2)
    assert "Falta devolver: o passo 1 levou 2 de 6 un." in client.get(f"/optimization/executions/{bid}").text
    j = post("done", n=2, qty=1).json()  # em parte de novo
    assert _now(db, w) == (3, 3, 3, 0) and _ends(db, w, bid) == ("open", False) and j["step"]["qty"] == "3"
    assert post("done", n=3).status_code == 200
    assert _now(db, w) == (6, 0, 6, 0) and _ends(db, w, bid) == ("done", True)
    assert db.query(StockPolicy).filter_by(branch_id=w["b"], product_id=w["p"]).one().default_location_id == w["at"][0]


def test_partial_return_closed_with_the_difference_does_not_undo_the_source(client, db):
    w = _six(db, "PB")
    bid, post = _back(client, db, w)
    post("done", n=1, qty=2)
    assert post("problem", n=2, reason="missing").status_code == 200
    assert _ends(db, w, bid) == ("open", False)
    client.post(f"/optimization/executions/{bid}/close")
    assert _now(db, w) == (2, 4, 2, 0) and _ends(db, w, bid) == ("closed", False)


def test_undoing_the_partial_return_removes_the_difference(client, db):
    w = _six(db, "PC")
    bid, post = _back(client, db, w)
    post("done", n=1, qty=2)
    post("done", n=2)
    assert _ends(db, w, bid) == ("done", True)
    w = _six(db, "PD")
    bid, post = _back(client, db, w)
    post("done", n=1, qty=2)
    post("done", n=2, qty=3)
    assert post("undo", n=1).status_code == 409  # o passo 2 já contou com ele
    assert post("undo", n=2).status_code == 200 and _now(db, w) == (2, 4, 2, 0)
    assert post("undo", n=1).status_code == 200 and _now(db, w) == (0, 6, 0, 6)
    assert [(s.n, s.status) for s in _steps(db, bid)] == [(1, "pending")]
    assert post("done", n=1).status_code == 200
    assert _now(db, w) == (6, 0, 6, 0) and _ends(db, w, bid) == ("done", True)


def test_partial_return_through_the_waiting_area(client, db):
    w = _six(db, "PE", staging=True)
    bid, post = _back(client, db, w)
    assert len(_steps(db, bid)) == 2
    assert post("done", n=1, qty=2).status_code == 200  # de B para a espera: 2 das 6
    assert _now(db, w) == (2, 4, 0, 0)
    assert [(s.n, Decimal(s.ops[0]["q"])) for s in _steps(db, bid) if s.status == "pending"] == [(2, 2), (3, 4), (4, 4)]
    assert post("done", n=2, qty=1).status_code == 200  # da espera para a bin de A: 1 das 2
    assert _now(db, w) == (2, 4, 1, 0)
    for _i in range(3):
        assert _ends(db, w, bid) == ("open", False)
        assert post("done", n=post("next").json()["step"]["n"]).status_code == 200
    assert _now(db, w) == (6, 0, 6, 0) and _ends(db, w, bid) == ("done", True)


# --------------------------------------------------------------------------- #
# 4. Por endereço: o que o endereço guarda nas bins que o passo põe
# --------------------------------------------------------------------------- #
def _row(st) -> tuple:
    return st.status, st.changes, st.done_at, st.order_no


PENDING = ("pending", None, None, 0)


def _swap(db, code: str, qty: int = 3):
    """Um endereço com `qty` peças de 5 cm numa bin grande; a otimização a troca por uma de 10 cm de altura."""
    from models import BinType, Branch, LocationBin, Product, StockItem, StorageLocation
    from services.bin_content_service import refresh_contents
    from services.bin_optimizer import Params
    from services.plan_steps import start_address

    br = Branch(code=code, name=code)
    big = BinType(code=f"{code}-G", name="Grande", height=Decimal(30), width=Decimal(40), length=Decimal(60))
    low = BinType(code=f"{code}-B", name="Baixa", height=Decimal(10), width=Decimal(30), length=Decimal(40))
    p = Product(sku=f"{code}-P", name="Peça", height=Decimal(5), width=Decimal(5), length=Decimal(5), weight=Decimal("0.1"))
    db.add_all([br, big, low, p])
    db.flush()
    loc = StorageLocation(branch_id=br.id, aisle="E", bay="01", level="1", position="1", compartment="", address=f"{code}-1")
    db.add(loc)
    db.flush()
    db.add_all([LocationBin(location_id=loc.id, bin_type_id=big.id, quantity=1),
                StockItem(location_id=loc.id, product_id=p.id, quantity=Decimal(qty))])
    db.flush()
    refresh_contents(db, [loc.id], force=True)
    db.commit()
    w = {"b": br.id, "loc": loc.id, "big": big.id, "low": low.id, "p": p.id}
    ex, _n = start_address(db, br.id, [loc.id], Params(objective="min_volume", allowed_types={big.id, low.id}), None, None, None)
    assert {b[0] for b in _steps(db, ex.id)[0].ops[-1]["to"]} == {low.id}
    return w, ex.id


def _inside(db, lids) -> dict:
    """Bins, conteúdo e saldo dos endereços, lidos do banco."""
    from models import BinContent, LocationBin, StockItem

    db.expire_all()
    return {"bins": sorted((x.location_id, x.bin_type_id, x.quantity) for x in db.query(LocationBin).filter(LocationBin.location_id.in_(lids))),
            "in": sorted((x.location_id, x.bin_type_id, x.seq, x.product_id, x.quantity)
                         for x in db.query(BinContent).filter(BinContent.location_id.in_(lids))),
            "stock": sorted((x.location_id, x.product_id, x.quantity) for x in db.query(StockItem).filter(StockItem.location_id.in_(lids)))}


def _resize_sku(db, pid, side) -> None:
    from models import Product

    p = db.get(Product, pid)
    p.height = p.width = p.length = Decimal(side) if side else None
    db.commit()


def _without(db, eid, *names) -> None:
    """A execução como a versão anterior a gravava."""
    from models import PlanExecution

    db.expire_all()
    ex = db.get(PlanExecution, eid)
    ex.data = {k: v for k, v in ex.data.items() if k not in names}
    for s in _steps_raw(db, eid):
        s.ops = [{k: v for k, v in o.items() if k not in names} for o in s.ops]
    db.commit()


def _steps_raw(db, eid):
    from models import PlanStep

    return db.query(PlanStep).filter_by(execution_id=eid).order_by(PlanStep.n).all()


@pytest.mark.parametrize("old", [False, True])
@pytest.mark.parametrize("side, text", [(12, "não cabe mais nas bins deste passo"), (None, "sem medidas")])
def test_address_refuses_a_bin_that_no_longer_holds_the_sku(client, db, old, side, text):
    w, eid = _swap(db, f"EA{int(old)}{side or 0}")
    if old:
        _without(db, eid, "levels", "loads", "out", "nodims", "pool")
    _resize_sku(db, w["p"], side)
    before = _inside(db, [w["loc"]])
    assert before == {"bins": [(w["loc"], w["big"], 1)], "in": [(w["loc"], w["big"], 1, w["p"], Decimal(3))],
                      "stock": [(w["loc"], w["p"], Decimal(3))]}
    _not_done(client, db, eid, 1, text)
    assert _inside(db, [w["loc"]]) == before
    assert _row(_steps(db, eid)[0]) == PENDING
    _resize_sku(db, w["p"], 5)  # a medida volta: o passo vale de novo
    assert _post(client, eid)("done", n=1).status_code == 200
    assert _inside(db, [w["loc"]])["in"] == [(w["loc"], w["low"], 1, w["p"], Decimal(3))]


@pytest.mark.parametrize("qty, side, ok", [(4, 5, True), (4, 12, False), (5000, 5, False)])
def test_address_with_another_stock_checks_the_stock_of_now(client, db, qty, side, ok):
    """O saldo mudou: o passo distribui o de agora, desde que ele caiba nas bins novas como cabia nas de hoje."""
    from models import StockItem
    from services.bin_content_service import refresh_contents

    w, eid = _swap(db, f"EB{qty}{side}")
    db.query(StockItem).filter_by(location_id=w["loc"]).update({"quantity": Decimal(qty)})
    _resize_sku(db, w["p"], side)
    refresh_contents(db, [w["loc"]], force=True)
    db.commit()
    before = _inside(db, [w["loc"]])
    if ok:
        assert _post(client, eid)("done", n=1).status_code == 200
        assert _inside(db, [w["loc"]])["in"] == [(w["loc"], w["low"], 1, w["p"], Decimal(qty))]
        return
    _not_done(client, db, eid, 1, "não cabe mais nas bins deste passo")
    assert _inside(db, [w["loc"]]) == before


def test_address_refuses_more_bins_than_the_level_holds(client, db):
    """O limite do nível baixou depois do plano: as bins menores, em maior número, não cabem mais nele."""
    from services.level_service import set_capacity

    w, eid = _swap(db, "EC", qty=300)
    n = len(_steps(db, eid)[0].ops[-1]["to"])
    assert n > 1
    set_capacity(db, [(w["b"], None, "E", "01", "1")], w["low"], n - 1)
    db.commit()
    before = _inside(db, [w["loc"]])
    _not_done(client, db, eid, 1, "não comporta mais")
    assert _inside(db, [w["loc"]]) == before


def test_a_bin_waits_for_the_one_that_leaves_the_full_level(db):
    """Nível para 1 bin, com dois endereços: a bin que entra num deles só cabe depois que sai a do outro."""
    from models import BinType, Branch, LocationBin, StorageLocation
    from services.level_service import set_capacity

    br, bt = Branch(code="ED", name="ED"), BinType(code="ED-B", name="B", height=Decimal(10), width=Decimal(10), length=Decimal(10))
    db.add_all([br, bt])
    db.flush()
    a, b = (StorageLocation(branch_id=br.id, aisle="E", bay="01", level="1", position=p, compartment="", address=f"ED-{p}") for p in "12")
    db.add_all([a, b])
    db.flush()
    db.add(LocationBin(location_id=a.id, bin_type_id=bt.id, quantity=1))
    set_capacity(db, [(br.id, None, "E", "01", "1")], bt.id, 1)
    db.commit()
    bin_ = [bt.id, "", {}]
    steps = [{"view": {"action": "x"}, "after": [], "ops": [{"t": "set", "loc": x.id, "from": f, "to": t, "stock": {}}]}
             for x, f, t in ((a, [bin_], []), (b, [], [bin_]))]
    ex = plan_exec.create(db, "address", br.id, steps, {f"L{a.id}", f"L{b.id}"})
    assert [s.after for s in _steps(db, ex.id)] == [[], [1]]
    run_all(db, ex)
    db.commit()
    assert _inside(db, [a.id, b.id])["bins"] == [(b.id, bt.id, 1)]


# --------------------------------------------------------------------------- #
# 5. Pool: limite do nível ao acrescentar uma bin
# --------------------------------------------------------------------------- #
def _add_one(db, code: str):
    """Um nível com 1 bin e limite de 4, e saldo para 2 bins: o Pool acrescenta uma."""
    from models import BinType, Branch, LocationBin, Product, StockItem, StorageLocation
    from services.bin_content_service import refresh_contents
    from services.level_service import set_capacity
    from services.plan_steps import start_pool
    from services.pool_optimizer import PoolParams
    from services.pool_service import run_pool

    br = Branch(code=code, name=code)
    bt = BinType(code=f"{code}-B", name="Bin", height=Decimal(10), width=Decimal(10), length=Decimal(10))
    p = Product(sku=f"{code}-P", name="Peça", height=Decimal(5), width=Decimal(5), length=Decimal(5), weight=Decimal("0.1"))
    db.add_all([br, bt, p])
    db.flush()
    loc = StorageLocation(branch_id=br.id, aisle="N", bay="01", level="1", position="1", compartment="", address=f"{code}-1")
    db.add(loc)
    db.flush()
    db.add_all([LocationBin(location_id=loc.id, bin_type_id=bt.id, quantity=1),
                StockItem(location_id=loc.id, product_id=p.id, quantity=Decimal(16))])
    db.flush()
    set_capacity(db, [(br.id, None, "N", "01", "1")], bt.id, 4)
    refresh_contents(db, [loc.id], force=True)
    db.commit()
    prm = PoolParams(objective="min_bins", fill_limit=1.0, short_add=True, allowed_types={bt.id})
    ex, _o = start_pool(db, br.id, [loc.id], prm, "stock", None, None, run_pool(db, [loc.id], prm)[0])
    n = next(s.n for s in _steps(db, ex.id) for o in s.ops if o["t"] == "bins" and len(o["add"]) == 1 and not o["rm"])
    return {"b": br.id, "loc": loc.id, "bt": bt.id, "p": p.id}, ex.id, n


def _limit(db, w, value=None):
    from models import LevelCapacity, ShelfLevel
    from services.level_service import set_capacity

    if value:
        set_capacity(db, [(w["b"], None, "N", "01", "1")], w["bt"], value)
        db.commit()
    db.expire_all()
    c = db.query(LevelCapacity).join(ShelfLevel, ShelfLevel.id == LevelCapacity.shelf_level_id).filter(ShelfLevel.branch_id == w["b"]).one()
    return c.manual_bins, c.max_bins


@pytest.mark.parametrize("old", [False, True])
def test_pool_refuses_a_new_bin_above_the_limit_of_the_level(client, db, old):
    w, eid, n = _add_one(db, f"NA{int(old)}")
    if old:
        _without(db, eid, "levels", "pool", "with", "load", "dims")
    assert _limit(db, w, 1) == (1, 1)
    before = _inside(db, [w["loc"]])
    assert before["bins"] == [(w["loc"], w["bt"], 1)] and before["in"] and before["stock"] == [(w["loc"], w["p"], Decimal(16))]
    _not_done(client, db, eid, n, "não comporta mais as bins deste passo")
    assert _inside(db, [w["loc"]]) == before and _limit(db, w) == (1, 1)
    assert _row(_steps(db, eid)[n - 1]) == PENDING
    _limit(db, w, 2)  # cabe a original e a nova
    assert _post(client, eid)("done", n=n).status_code == 200
    assert _inside(db, [w["loc"]])["bins"] == [(w["loc"], w["bt"], 2)]


# --------------------------------------------------------------------------- #
# 6. Recomposição: as peças que outra estante libera
# --------------------------------------------------------------------------- #
def _donor(db, code: str):
    """R-01 com 6 níveis e uma bin alta (fica com 4 e libera 2 prateleiras) e R-02 com 4 níveis e bins baixas (vai a 6)."""
    from models import (BinType, Branch, LocationBin, ShelfLevel, StorageLocation, StructureKind, StructureKindPiece, StructurePiece,
                        StructureType)
    from services.plan_steps import start_shelves
    from services.recompose import propose
    from services.structure_service import apply_structure, recalc_capacities

    br = Branch(code=code, name=code)
    shelf = StructurePiece(code=f"{code}-PRAT", name="Prateleira", notes="")
    db.add_all([br, shelf])
    db.flush()
    k = StructureKind(name=f"Estante {code}", pitch_cm=Decimal(5), beam_cm=Decimal(2), notes="")
    k.pieces = [StructureKindPiece(piece_id=shelf.id, qty=Decimal(1), per="level")]
    db.add(k)
    db.flush()
    six, four = (StructureType(code=f"{code}-E{n}", name=code, kind=k.name, kind_id=k.id, width=Decimal(97), depth=Decimal(60),
                               height=Decimal(200), levels=n, level_height=Decimal(h)) for n, h in ((6, 28), (4, 45)))
    tall, low = (BinType(code=f"{code}-{c}", name=c, height=Decimal(h), width=Decimal(30), length=Decimal(40)) for c, h in (("A", 40), ("B", 20)))
    db.add_all([six, four, tall, low])
    db.flush()
    for bay, lv, t in (("01", "1", tall), ("02", "1", low), ("02", "2", low)):
        loc = StorageLocation(branch_id=br.id, aisle="R", bay=bay, level=lv, position="1", compartment="", address=f"{code}-{bay}-{lv}")
        db.add(loc)
        db.flush()
        db.add(LocationBin(location_id=loc.id, bin_type_id=t.id, quantity=1))
    db.flush()
    apply_structure(db, [(br.id, None, "R", "01")], six)
    apply_structure(db, [(br.id, None, "R", "02")], four)
    db.query(ShelfLevel).filter_by(branch_id=br.id, bay="01", level="1").update({"height_cm": Decimal(48)})
    db.flush()
    recalc_capacities(db, [(br.id, None, "R", "01")])
    db.commit()
    res = propose(db, br.id, None, pieces="existing", allow_swap=False)
    got = {c["bay"]: c for c in res["changes"]}
    assert got["01"]["pieces"] == {shelf.id: -2.0} and got["02"]["pieces"] == {shelf.id: 2.0}
    assert (got["02"]["levels_from"], got["02"]["levels_to"]) == (4, 6)
    return br.id, start_shelves(db, "recompose", br.id, None, res["changes"], pieces=res["pieces"]).id


@pytest.mark.parametrize("old", [False, True])
def test_recompose_waits_for_the_shelf_that_frees_its_parts(client, db, old):
    from models import PlanExecution, RecompositionLog

    bid, eid = _donor(db, f"RW{int(old)}")
    if old:  # a lista criada antes: sem a dependência gravada
        _without(db, eid, "linked")
        for s in _steps_raw(db, eid):
            s.after = []
        db.commit()
    n = {s.ops[0]["bay"][1]: s.n for s in _steps(db, eid)}
    post, start = _post(client, eid), _shelves(db, bid)
    r = post("done", n=n["02"])
    assert r.status_code == 409 and f"depende do(s) passo(s) {n['01']}" in r.json()["error"]
    assert _shelves(db, bid) == start
    assert [_row(s) for s in _steps(db, eid)] == [PENDING, PENDING]
    assert db.query(RecompositionLog).filter_by(branch_id=bid).count() == 0
    assert post("open", n=n["02"]).json()["step"]["wait"] == [n["01"]]
    assert post("done", n=n["01"]).status_code == 200
    assert post("open", n=n["02"]).json()["step"]["wait"] == []
    # a doadora não volta atrás enquanto a receptora usa as peças dela
    assert post("done", n=n["02"]).status_code == 200
    now = _shelves(db, bid)
    assert sum(1 for k in now["lv"] if k[1] == "02") == 6
    ex = db.get(PlanExecution, eid)
    assert ex.status == "done" and db.query(RecompositionLog).filter_by(branch_id=bid, undone=False).count() == 1
    back = _steps(db, plan_exec.start_back(db, ex).id)  # na volta, a receptora devolve as peças antes
    at = {s.ops[0]["bay"][1]: s for s in back}
    assert at["01"].after == [at["02"].n]


def test_undoing_the_donor_needs_the_receiver_undone(client, db):
    from models import PlanStep

    bid, eid = _donor(db, "RU")
    n = {s.ops[0]["bay"][1]: s.n for s in _steps(db, eid)}
    db.add(PlanStep(execution_id=eid, n=99, view={"action": "x"}, ops=[], after=[]))  # mantém a execução aberta
    db.commit()
    post = _post(client, eid)
    assert post("done", n=n["01"]).status_code == post("done", n=n["02"]).status_code == 200
    start = _shelves(db, bid)
    assert post("undo", n=n["01"]).status_code == 409
    assert _shelves(db, bid) == start
    assert post("undo", n=n["02"]).status_code == post("undo", n=n["01"]).status_code == 200


def test_piece_links():
    from services.plan_steps import piece_links

    assert piece_links([("a", {1: -2.0}), ("b", {1: 2.0})]) == ({"a": set(), "b": {"a"}}, {})
    assert piece_links([("a", {1: -2.0}), ("b", {1: 2.0}), ("c", {1: 1.0})])[0]["c"] == {"a"}  # 1 comprada, 2 da estante "a"
    assert piece_links([("b", {1: 2.0}), ("c", {1: 1.0})]) == ({"b": set(), "c": set()}, {})  # tudo comprado
    need, short = piece_links([("a", {1: -1.0, 2: 1.0}), ("b", {1: 1.0, 2: -1.0})])  # uma usa peças da outra
    assert need == {"a": set(), "b": {"a"}} and short == {"a": ["b"]}
