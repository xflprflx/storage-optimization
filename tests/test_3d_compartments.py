"""3D dos compartimentos: as irmãs de uma mesma bin pai são desenhadas dentro dela (a bin pai com a aparência do
cadastro dela e as divisórias da grade, na espessura cadastrada), cada compartimento numa célula. Só os compartimentos
da mesma posição (endereço sem o compartimento) dividem uma bin pai."""
from decimal import Decimal as D


def _inside(cell, box, eps=0.11):
    x, y, w, d = cell
    bx, by, bw, bd = box
    return bx - eps <= x and x + w <= bx + bw + eps and by - eps <= y and y + d <= by + bd + eps


def test_branch_3d_draws_the_parent_with_the_compartments_in_its_cells(client, db):
    from models import BinType, LocationBin, StorageLocation
    from tests.test_bay_locks import _plan

    bid, _d = _plan(db, "C3D")
    par = BinType(code="C3D-P", name="pai", height=D(15), width=D(20), length=D(40), ext_height=D(16), ext_width=D(22),
                  ext_length=D(42), look_model="tote")
    db.add(par)
    db.flush()
    comp = BinType(code="C3D-P/4", name="quarto", height=D(15), width=D("9.75"), length=D("19.75"), parent_id=par.id,
                   div_w=2, div_l=2, fraction_num=1, fraction_den=4, split_axis="grid", dims_auto=True, div_thick=D("0.5"))
    db.add(comp)
    db.flush()
    loc = db.query(StorageLocation).filter_by(branch_id=bid, address="S-01-1-1").one()
    lb = db.query(LocationBin).filter_by(location_id=loc.id).one()
    before = (lb.bin_type_id, lb.quantity)
    lb.bin_type_id, lb.quantity = comp.id, 5
    db.commit()
    try:
        _check_branch(client, bid)
    finally:  # os tipos são de todas as filiais: não deixar para os outros testes (a otimização os veria)
        lb.bin_type_id, lb.quantity = before
        db.flush()
        db.delete(comp)
        db.flush()
        db.delete(par)
        db.commit()


def test_branch_3d_parent_is_shared_only_within_the_position(client, db):
    from models import BinType, LocationBin, StorageLocation
    from tests.test_bay_locks import _plan

    bid, _d = _plan(db, "C3P")
    par = BinType(code="C3P-P", name="pai", height=D(15), width=D(20), length=D(40), look_model="tote")
    db.add(par)
    db.flush()
    comp = BinType(code="C3P-P/4", name="quarto", height=D(15), width=D(10), length=D(20), parent_id=par.id,
                   div_w=2, div_l=2, fraction_num=1, fraction_den=4, split_axis="grid", dims_auto=True)
    db.add(comp)
    db.flush()
    loc = db.query(StorageLocation).filter_by(branch_id=bid, address="S-01-1-1").one()
    lb = db.query(LocationBin).filter_by(location_id=loc.id).one()
    before = (lb.bin_type_id, lb.quantity)
    lb.bin_type_id, lb.quantity = comp.id, 1
    new = []
    for pos, cp in (("1", "B"), ("2", "B")):  # S-01-1-1-B: mesma posição; S-01-1-2-B: outra posição
        x = StorageLocation(branch_id=bid, aisle="S", bay="01", level="1", position=pos, compartment=cp,
                            address=f"S-01-1-{pos}-{cp}")
        db.add(x)
        db.flush()
        db.add(LocationBin(location_id=x.id, bin_type_id=comp.id, quantity=1))
        new.append(x)
    db.commit()
    try:
        d = client.get(f"/layout/plan/plan3d.json?branch_id={bid}&warehouse_id=none").json()
        ti = {t["code"]: i for i, t in enumerate(d["types"])}
        pbs = [pb for pb in d["pbins"] if pb[6] == ti["C3P-P"]]
        groups = sorted(sorted(d["bins"][i][9] for i in pb[10]) for pb in pbs)
        assert groups == [["S-01-1-1", "S-01-1-1-B"], ["S-01-1-2-B"]]
        boxes = [(d["bins"][pb[0]][0] + pb[1], d["bins"][pb[0]][1] + pb[2]) for pb in pbs]
        assert len(set(boxes)) == 2  # duas bins pai, cada uma no seu lugar
    finally:
        for x in new:
            db.query(LocationBin).filter_by(location_id=x.id).delete()
            db.delete(x)
        lb.bin_type_id, lb.quantity = before
        db.flush()
        db.delete(comp)
        db.flush()
        db.delete(par)
        db.commit()


def _check_branch(client, bid):
    d = client.get(f"/layout/plan/plan3d.json?branch_id={bid}&warehouse_id=none").json()
    ti = {t["code"]: i for i, t in enumerate(d["types"])}
    assert d["types"][ti["C3D-P"]].get("shell") and d["types"][ti["C3D-P"]]["look"]  # a bin pai, com a aparência dela
    cells = [i for i, b in enumerate(d["bins"]) if b[6] == ti["C3D-P/4"]]
    assert len(cells) == 5
    pbs = [pb for pb in d["pbins"] if pb[6] == ti["C3D-P"]]
    assert [len(pb[10]) for pb in pbs] == [4, 1] and all(pb[7:10] == [2, 2, 0.5] for pb in pbs)  # 4 irmãs + 1
    for pb in pbs:
        c0 = d["bins"][pb[0]]
        box = (c0[0] + pb[1], c0[1] + pb[2], pb[3], pb[4])
        assert sorted([pb[3], pb[4]]) == [22, 42] and pb[5] == 16  # a bin pai por fora
        for i in pb[10]:
            b = d["bins"][i]
            assert sorted([b[3], b[4]]) == [11, 21] and _inside(b[:2] + b[3:5], box)  # célula de 22/2 × 42/2
    first = [tuple(d["bins"][i][:2]) for i in pbs[0][10]]
    assert len(set(first)) == 4  # as 4 células da bin pai, sem sobrepor


def test_site_3d_draws_the_parent_with_the_compartments_in_its_cells():
    from services.bin_optimizer import BinSpec, ProductUnit
    from services.site_3d import plan_3d
    from services.site_planner import Building, Demand, SiteParams, StructureSpec, plan_site

    st = StructureSpec(1, "EST", "Estante", 100, 60, 200, 4, 45)
    comp = BinSpec(11, "CX/4", 15, 9.75, 19.75, ext_w=11, ext_l=21, ext_h=16)
    par = BinSpec(10, "CX", 15, 20, 40, ext_w=22, ext_l=42, ext_h=16)
    dem = [Demand(f"A{i}", "a", "", ProductUnit(f"A{i}", 6, 5, 5, 5)) for i in range(7)]
    plan = plan_site(Building(length_m=20, width_m=12, clear_height_m=4, aisle_m=2), [st], {11: comp}, dem,
                     SiteParams(time_limit=5), {11: (par, 4)})
    plan.grids = {11: (2, 2, 0.5)}
    d = plan_3d(plan)
    ti = {t["code"]: i for i, t in enumerate(d["types"])}
    assert d["types"][ti["CX"]].get("shell")
    assert sum(len(pb[10]) for pb in d["pbins"]) == len(d["bins"]) == 7
    for pb in d["pbins"]:
        c0 = d["bins"][pb[0]]
        box = (c0[0] + pb[1], c0[1] + pb[2], pb[3], pb[4])
        assert pb[7:10] == [2, 2, 0.5] and sorted([pb[3], pb[4]]) == [22, 42]
        assert len({tuple(d["bins"][i][:2]) for i in pb[10]}) == len(pb[10])
        for i in pb[10]:
            b = d["bins"][i]
            assert sorted([b[3], b[4]]) == [11, 21] and _inside(b[:2] + b[3:5], box)
        assert len({d["bins"][i][9] for i in pb[10]}) == 1  # só compartimentos da mesma posição na bin pai
    # cada posição usa as suas bins pai: as bins pai a comprar são as desenhadas
    assert sum(ln.parents for ln in plan.types if ln.parent_code == "CX") == len(d["pbins"])
    lvs = [lv for m in plan.modules for lv in m.levels if lv.type_id == 11]
    assert all(lv.used + lv.pad <= lv.cap for lv in lvs)
