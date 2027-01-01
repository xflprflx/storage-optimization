"""Estantes travadas: motivos (cadastro), posição fixa (rearranjo, editor e planta gerada) e não recompor."""
from decimal import Decimal

from tests.plan_helper import finish


def _plan(db, code):
    from models import BranchLayout
    from services.branch_layout import auto_layout, clean, scope_bays
    from tests.test_shared_sides import _depot

    bid, _pc = _depot(db, code, ("01", "03", "05", "07", "09", "11"), width=880 + len(code))
    data = clean(auto_layout(scope_bays(db, bid, None)))
    data["L"] += 1000
    db.add(BranchLayout(branch_id=bid, warehouse_id=None, data=data))
    db.commit()
    return bid, data


def test_reasons_crud(client, db):
    from models import BayLock, LockReason

    r = client.post("/lock-reasons/new", data={"name": "Cravada no chão", "notes": "parabolt"}, follow_redirects=False)
    assert r.status_code == 303
    assert client.post("/lock-reasons/new", data={"name": "cravada no chão"}).status_code == 422  # nome repetido
    rs = db.query(LockReason).filter_by(name="Cravada no chão").one()
    assert client.post(f"/lock-reasons/{rs.id}/edit", data={"name": "Cravada no piso", "notes": ""},
                       follow_redirects=False).status_code == 303
    db.refresh(rs)
    assert rs.name == "Cravada no piso" and "Cravada no piso" in client.get("/lock-reasons").text
    bid, _d = _plan(db, "LKR")
    db.add(BayLock(branch_id=bid, aisle="S", bay="01", fixed_position=True, reason_id=rs.id))
    db.commit()
    r = client.post(f"/lock-reasons/{rs.id}/delete", follow_redirects=False)
    assert "msg=" in r.headers["location"] and db.query(LockReason).filter_by(id=rs.id).count() == 1  # em uso: fica
    db.query(BayLock).filter_by(branch_id=bid).delete()
    db.commit()
    client.post(f"/lock-reasons/{rs.id}/delete")
    assert db.query(LockReason).filter_by(id=rs.id).count() == 0


def test_lock_and_unlock_bays_on_the_levels_page(client, db):
    from models import BayLock, LockReason

    bid, _d = _plan(db, "LKP")
    rs = LockReason(name="Câmara com tomadas LKP", notes="")
    db.add(rs)
    db.commit()
    base = {"f_branch_id": str(bid), "f_warehouse_id": "none", "f_level": ""}
    r = client.post("/levels/locks", data={**base, "k_aisle": "S", "k_bay": "01-03", "fixed": "1", "no_recompose": "1",
                                           "reason_id": str(rs.id), "action": "save"}, follow_redirects=False)
    loc = r.headers["location"]
    assert "msg_level=success" in loc and "&level=" not in loc  # o aviso não vira filtro de nível
    got = {(x.bay, x.fixed_position, x.no_recompose, x.reason_id) for x in db.query(BayLock).filter_by(branch_id=bid)}
    assert got == {("01", True, True, rs.id), ("03", True, True, rs.id)}
    html = client.get(f"/levels?branch_id={bid}&warehouse_id=none").text
    assert "bi-lock-fill" in html and "Câmara com tomadas LKP" in html
    # o formulário abre com o estado das estantes filtradas
    one = client.get(f"/levels?branch_id={bid}&warehouse_id=none&aisle=S&bay=01").text
    assert 'id="lk_norec" checked' in one and f'value="{rs.id}" selected' in one
    # salvar grava exatamente o que está marcado: desmarcar "posição fixa" tira a posição fixa
    client.post("/levels/locks", data={**base, "k_aisle": "S", "k_bay": "01", "no_recompose": "1", "action": "save"})
    db.expire_all()
    assert {(x.bay, x.fixed_position, x.no_recompose) for x in db.query(BayLock).filter_by(branch_id=bid)} == \
        {("01", False, True), ("03", True, True)}
    client.post("/levels/locks", data={**base, "k_aisle": "S", "k_bay": "03", "action": "save"})  # nada marcado
    db.expire_all()
    assert {x.bay for x in db.query(BayLock).filter_by(branch_id=bid)} == {"01"}
    # estante sem trava: o formulário abre sem nada marcado (marcar só "não recompor" não leva a posição fixa junto)
    free = client.get(f"/levels?branch_id={bid}&warehouse_id=none&aisle=S&bay=03").text
    assert 'id="lk_fixed" checked' not in free and 'id="lk_norec" checked' not in free
    client.post("/levels/locks", data={**base, "k_aisle": "S", "k_bay": "03", "no_recompose": "1", "action": "save"})
    db.expire_all()
    lk3 = db.query(BayLock).filter_by(branch_id=bid, bay="03").one()
    assert (lk3.fixed_position, lk3.no_recompose) == (False, True)
    only_fixed = client.get(f"/levels?branch_id={bid}&warehouse_id=none&aisle=S&bay=03").text
    assert 'id="lk_fixed" checked' not in only_fixed and 'id="lk_norec" checked' in only_fixed
    client.post("/levels/locks", data={**base, "k_aisle": "S", "k_bay": "03", "action": "save"})
    client.post("/levels/locks", data={**base, "k_aisle": "S", "k_bay": "", "action": "unlock"})
    assert db.query(BayLock).filter_by(branch_id=bid).count() == 0


def test_no_recompose_bays_stay_as_they_are(db):
    from services.bay_locks import set_locks
    from services.recompose import propose

    bid, _d = _plan(db, "LKC")
    assert {c["bay"] for c in propose(db, bid, None, pieces="unlimited")["changes"]} >= {"01", "03"}
    set_locks(db, [(bid, None, "S", "01")], None, True)
    db.commit()
    res = propose(db, bid, None, pieces="unlimited")
    assert "01" not in {c["bay"] for c in res["changes"]} and res["skipped"]["locked"] == 1


def _levels(db, bid):
    """Estrutura, vãos e capacidades de cada estante da filial, como gravados."""
    from models import BayStructure, LevelCapacity, ShelfLevel

    db.expire_all()
    caps = {}
    for c in db.query(LevelCapacity).join(ShelfLevel, ShelfLevel.id == LevelCapacity.shelf_level_id).filter(
            ShelfLevel.branch_id == bid):
        caps.setdefault(c.shelf_level_id, set()).add((c.bin_type_id, c.max_bins, c.calc_bins, c.manual_bins))
    out = {x.bay: [x.structure_type_id] for x in db.query(BayStructure).filter_by(branch_id=bid)}
    for sl in db.query(ShelfLevel).filter_by(branch_id=bid).order_by(ShelfLevel.bay, ShelfLevel.level):
        out[sl.bay].append((sl.id, sl.level, sl.height_cm, sl.notes, frozenset(caps.get(sl.id, ()))))
    return out


def test_bay_locked_after_the_proposal_is_not_recomposed(client, db):
    """Gera a proposta, trava a estante e aplica a proposta antiga: recusada, com níveis e estrutura intactos."""
    import re

    from models import RecompositionLog
    from tests.test_recompose import _wait

    bid, _d = _plan(db, "LKA")
    before = _levels(db, bid)
    r = client.post("/levels/recompose", data={"branch_id": bid, "warehouse_id": "none", "pieces": "unlimited", "min_gain": "1"})
    base = re.search(r"const base = '([^']+)'", r.text).group(1)
    assert not _wait(client, base)["error"]
    token = base.rsplit("/", 1)[1]
    from services import jobs

    changes = jobs.get(token, jobs.owner_of(token))["res"]["changes"]
    pos = {c["bay"]: str(i) for i, c in enumerate(changes)}
    assert {"01", "03"} <= set(pos)
    client.post("/levels/locks", data={"f_branch_id": str(bid), "f_warehouse_id": "none", "f_level": "", "k_aisle": "S",
                                       "k_bay": "01", "no_recompose": "1", "action": "save"})
    assert "S-01" in client.get(base + "/result").text.split("marcada(s) como não recompor: ")[1][:200]  # a tela já avisa
    for pick in ({}, {"only": "1", "pick": [pos["01"], pos["03"]]}):  # tudo, ou uma seleção com a travada
        r = client.post("/levels/recompose/apply", data={"token": token, **pick})
        assert "S-01" in r.text and "nova proposta" in r.text
        assert _levels(db, bid) == before
        assert db.query(RecompositionLog).filter_by(branch_id=bid).count() == 0
    # só estantes sem trava: aplica, e a travada fica como estava
    r = client.post("/levels/recompose/apply", data={"token": token, "only": "1", "pick": [pos["03"]]}, follow_redirects=False)
    finish(client, r)
    after = _levels(db, bid)
    assert after["01"] == before["01"] and after["03"] != before["03"]


def test_combined_proposal_respects_a_bay_locked_later(db):
    """Na proposta combinada, a trava nova recusa tudo: nem a planta nem as estruturas mudam."""
    from services.bay_locks import set_locks
    from services.branch_layout import get_layout
    from services.proposals import propose_combined, start_combined
    from tests.test_proposals import _with_plan
    from models import StorageLocation

    bid = _with_plan(db, "PWP")
    lid = db.query(StorageLocation).filter_by(branch_id=bid, address="S-11-1-1").one().id
    res = propose_combined(db, bid, None, assign={"X": [(lid, 1)]}, pieces="unlimited")
    idx = next(i for i, o in enumerate(res["options"]) if not o["variant"].get("current") and o["feasible"]
               and any(c["bay"] == "01" for c in o["recomp"]["changes"]))
    before, plan = _levels(db, bid), get_layout(db, bid, None).data
    set_locks(db, [(bid, None, "S", "01")], None, True)
    db.commit()
    ex, msg, level = start_combined(db, res, idx)
    assert ex is None and level == "warning" and "S-01" in msg
    assert _levels(db, bid) == before and get_layout(db, bid, None).data == plan


def test_fixed_bays_do_not_move(client, db):
    from services.bay_locks import keep_fixed, set_locks
    from services.branch_layout import build, clean, scope_bays
    from services.rearrange import add_passages

    bid, data = _plan(db, "LKF")
    bays = scope_bays(db, bid, None)
    g = build(data, bays)
    row = next(r for r in data["rows"] if r.get("side") in ("odd", "all"))
    rr = g.row_rects[data["rows"].index(row)]
    lo, hi = (rr[0], rr[0] + rr[2]) if row["orient"] == "h" else (rr[1], rr[1] + rr[3])
    cut = [lo + (hi - lo) / 2]
    assert add_passages(data, g, row["orient"], cut)[0] is not None
    last = max((p for p in g.placed.values() if p.bay.aisle == "S"), key=lambda p: p.x if row["orient"] == "h" else p.y)
    fixed = {("S", last.bay.bay): "cravada"}
    new, why = add_passages(data, g, row["orient"], cut, fixed=fixed)
    assert new is None and f"S-{last.bay.bay}" in why and "cravada" in why
    set_locks(db, [(bid, None, "S", last.bay.bay)], True, None)
    db.commit()
    # salvar a planta com a estante fixa em outro lugar: recusado
    moved = clean({**data, "rows": [{**r, "x": r["x"] + 100} for r in data["rows"]]})
    r = client.post("/layout/plan/save", json={"branch_id": bid, "warehouse_id": "none", "data": moved})
    assert r.status_code == 400 and f"S-{last.bay.bay}" in r.json()["error"]
    assert client.post("/layout/plan/save", json={"branch_id": bid, "warehouse_id": "none", "data": data}).status_code == 200
    # planta gerada (automática): a fileira da estante fixa fica onde estava
    gen = clean({**data, "rows": [{**r, "y": r["y"] + 500} for r in data["rows"]]})
    kept, note = keep_fixed(db, bid, None, gen)
    assert note and build(kept, bays).placed[("S", last.bay.bay)].y == last.y
    # o editor recebe o cadeado
    bj = client.get(f"/layout/plan/data?branch_id={bid}&warehouse_id=none").json()["bays"]["S"]
    assert any(e.get("lock") for e in bj if e["bay"] == last.bay.bay)


def test_import_locks_with_new_reason(db, tmp_path):
    from models import BayLock, LockReason
    from services.master_importer import MasterOptions
    from services.structure_importer import STRUCTURE_KINDS
    from tests.test_structure_import import _map

    bid, _d = _plan(db, "LKI")
    text = "Filial;Corredor;Estante;Estrutura;Posicao fixa;Nao recompor;Motivo da trava\nLKI;S;05;;sim;nao;Sprinkler LKI\n"
    p = tmp_path / "t.csv"
    p.write_text(text, encoding="utf-8")
    k = STRUCTURE_KINDS["bay_structures"]
    res = k["run"](db, p, _map(text.splitlines()[0], k["fields"]), MasterOptions())
    assert not res.errors
    lk = db.query(BayLock).filter_by(branch_id=bid).one()
    assert (lk.bay, lk.fixed_position, lk.no_recompose) == ("05", True, False)
    assert lk.reason_id == db.query(LockReason).filter_by(name="Sprinkler LKI").one().id


def test_plan_walk_zone_measures_each_bay_from_the_reference(client, db):
    from services.branch_layout import bay_walks, build, scope_bays

    bid, data = _plan(db, "WLK")
    walks = bay_walks(build(data, scope_bays(db, bid, None)))
    assert walks and all(v >= 0 for v in walks.values())
    r = client.post("/layout/plan/walk", json={"branch_id": bid, "warehouse_id": "none", "data": data})
    assert r.status_code == 200 and r.json()["walk"] == walks
    # a estante mais perto da referência anda menos que a mais longe, e mover a referência muda as distâncias
    far = {**data, "ref": {**data["ref"], "x": data["L"], "y": data["W"]}}
    moved = client.post("/layout/plan/walk", json={"branch_id": bid, "warehouse_id": "none", "data": far}).json()["walk"]
    assert moved.keys() == walks.keys() and moved != walks
    assert "walkOn" in client.get(f"/layout/plan?branch_id={bid}").text


def test_plan_areas_are_display_only_and_can_hold_the_reference(client, db):
    from types import SimpleNamespace

    from services.branch_layout import bay_walks, build, clean, from_plan, scope_bays, svg

    bid, data = _plan(db, "ARE")
    bays = scope_bays(db, bid, None)
    sec = {"kind": "sector", "x": 100, "y": 100, "w": 400, "d": 300, "name": "Expedição"}
    with_areas = clean({**data, "areas": [sec, {"kind": "xx", "x": 0, "y": 0, "w": 50, "d": 50, "name": ""}],
                        "ref": {"x": 0, "y": 0, "label": "x", "area": "Expedição"}})
    # tipo desconhecido vira setor; a referência presa ao setor fica no centro dele
    assert [a["kind"] for a in with_areas["areas"]] == ["sector", "sector"]
    assert with_areas["ref"] == {"x": 300.0, "y": 250.0, "label": "x", "area": "Expedição"}
    # área que sumiu: a referência volta a ser um ponto
    assert "area" not in clean({**with_areas, "areas": []})["ref"]
    # só exibição: a caminhada é a mesma com e sem as áreas (com a referência no mesmo ponto)
    plain = clean({**data, "ref": {**with_areas["ref"], "area": ""}})
    assert bay_walks(build(with_areas, bays)) == bay_walks(build(plain, bays))
    assert "Expedição · 12 m²" in svg(build(with_areas, bays))
    # salvar e reabrir guarda as áreas e a referência presa
    assert client.post("/layout/plan/save", json={"branch_id": bid, "warehouse_id": "none", "data": with_areas}).status_code == 200
    back = client.get(f"/layout/plan/data?branch_id={bid}&warehouse_id=none").json()["data"]
    assert back["areas"][0]["name"] == "Expedição" and back["ref"]["area"] == "Expedição"
    page = client.get(f"/layout/plan?branch_id={bid}").text
    assert 'id="refArea"' in page and 'id="layer_areas"' in page and 'id="layer_fences"' in page and '"reserved"' in page
    # planta de um projeto de filial nova: setores, faixas, avenidas e zonas entram como áreas; a referência no centro
    # do setor fica presa a ele
    shapes = [("reserved", 30, 30, 800, 2000, "Docas / expedição"), ("sector", 900, 100, 500, 500, "Expedição"),
              ("avenue", 2000, 30, 200, 2000, "Avenida 1"), ("zone", 2300, 30, 1000, 2000, "Zona A"),
              ("aisle", 2400, 100, 100, 1000, ""), ("obstacle", 3500, 100, 50, 50, "Pilar")]
    fl = SimpleNamespace(length_cm=4000, width_cm=2100, obstacles=[], shapes=lambda: shapes)
    plan = SimpleNamespace(floor=fl, modules=[], slotting={"ref": {"x": 1150, "y": 350, "label": "setor Expedição"}})
    got = from_plan(plan)
    assert [(a["kind"], a["name"]) for a in got["areas"]] == [("reserved", "Docas / expedição"), ("sector", "Expedição"),
                                                              ("avenue", "Avenida 1"), ("zone", "Zona A")]
    assert got["ref"]["area"] == "Expedição"
