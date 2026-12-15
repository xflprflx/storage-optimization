"""Endereços gerados depois de desenhar a planta: as estantes novas (num corredor novo, ou fora da lista fixa de uma
fileira) aparecem na planta e no 3D numa fileira automática, abaixo das outras, até a planta ser salva de novo."""


def _new_aisle(db, bid, aisle, bays):
    from models import StorageLocation

    for b in bays:
        db.add(StorageLocation(branch_id=bid, aisle=aisle, bay=b, level="1", position="1", compartment="",
                               address=f"{aisle}-{b}-1-1"))
    db.commit()


def test_new_aisle_gets_automatic_rows(client, db):
    from services.branch_layout import geometry, get_layout
    from tests.test_bay_locks import _plan

    bid, saved = _plan(db, "NWB")
    _new_aisle(db, bid, "T", ("01", "02", "03", "04"))
    g = geometry(db, bid, None)
    assert {("T", b) for b in ("01", "02", "03", "04")} <= set(g.placed) and not g.unplaced
    assert g.added == ["T"]
    # abaixo das fileiras salvas, sem encostar nelas; ímpares frente a frente com as pares
    bottom = max(r["y"] + r["depth"] for r in saved["rows"])
    new = [r for r in g.data["rows"] if r["aisle"] == "T"]
    assert len(new) == 2 and all(r["y"] > bottom for r in new)
    assert sorted(b for r in new for b in r["bays"]) == ["01", "02", "03", "04"]
    assert g.data["W"] >= max(r["y"] + r["depth"] for r in new)
    # 3D: os módulos novos aparecem, com o aviso
    d = client.get(f"/layout/plan/plan3d.json?branch_id={bid}&warehouse_id=none").json()
    codes = {m["code"] for m in d["modules"]}
    assert {"T-01", "T-02", "T-03", "T-04"} <= codes and "T" in d["note"]
    # editor: a planta vem com as fileiras novas para salvar; a planta salva não mudou
    r = client.get(f"/layout/plan/data?branch_id={bid}&warehouse_id=none").json()
    assert r["added"] == ["T"] and not r["unplaced"] and sum(x["aisle"] == "T" for x in r["data"]["rows"]) == 2
    db.expire_all()
    assert not any(x["aisle"] == "T" for x in get_layout(db, bid, None).data["rows"])
    client.post("/layout/plan/save", json={"branch_id": bid, "warehouse_id": "none", "data": r["data"]})
    assert client.get(f"/layout/plan/data?branch_id={bid}&warehouse_id=none").json()["added"] == []
    assert geometry(db, bid, None).added == []


def test_new_bay_outside_a_fixed_row_list(client, db):
    from models import BranchLayout
    from services.branch_layout import clean, geometry, row_bays, scope_bays
    from tests.test_bay_locks import _plan

    bid, saved = _plan(db, "NWF")
    lay = db.query(BranchLayout).filter_by(branch_id=bid).one()
    data = clean(lay.data)
    for r in data["rows"]:  # fileiras com a lista fixa das estantes de hoje
        r["bays"] = [b.bay for b in row_bays(r, scope_bays(db, bid, None))]
    lay.data = data
    db.commit()
    _new_aisle(db, bid, "S", ("13",))
    g = geometry(db, bid, None)
    assert ("S", "13") in g.placed and not g.dup and g.added == ["S"]
