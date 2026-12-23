"""Cercas de condição na planta: faixa de cada endereço (posição + altura), conformidade do estoque, avisos e
otimizadores (pool, trocas, recomposição) que não levam um item para fora da faixa exigida."""
from decimal import Decimal

import pytest

from services.climate import Fence, Range, Req, check, clean_fence, fences_of, fits, resolve


# --------------------------------------------------------------------------- regras puras
def _f(name, x, y, w, d, t0=None, t1=None, z0=None, z1=None):
    return Fence(name, x, y, w, d, Range(t0, t1, None, False, ()), z0, z1)


def test_resolve_nested_overlap_and_height():
    hall = _f("Salão", 0, 0, 1000, 1000, 15, 25)
    cold = _f("Câmara", 100, 100, 200, 200, 2, 8)
    assert resolve([hall, cold], 50, 50, 0)[:2] == ("ok", hall.rng)
    assert resolve([hall, cold], 150, 150, 0) == ("ok", cold.rng, ("Câmara",))  # cerca dentro de cerca: a de dentro
    assert resolve([hall, cold], 2000, 50, 0)[0] == "none"
    # sobrepostas (nenhuma dentro da outra) com faixas diferentes: conflito; com a mesma faixa: ok
    a, b = _f("A", 0, 0, 500, 500, 15, 25), _f("B", 400, 0, 500, 500, 2, 8)
    assert resolve([a, b], 450, 100, 0)[0] == "conflict"
    b2 = _f("B", 400, 0, 500, 500, 15, 25)
    assert resolve([a, b2], 450, 100, 0)[:2] == ("ok", a.rng)
    # altura: o mesmo lugar com faixas por altura (níveis altos mais quentes)
    low, high = _f("Baixo", 0, 0, 1000, 1000, 15, 25, None, 150), _f("Alto", 0, 0, 1000, 1000, 15, 30, 150)
    assert resolve([low, high], 10, 10, 0)[1] == low.rng and resolve([low, high], 10, 10, 149)[1] == low.rng
    assert resolve([low, high], 10, 10, 150)[1] == high.rng
    # câmara sem limite de altura dentro do salão dividido por altura: a câmara vale em todas as alturas
    cold2 = _f("Câmara", 100, 100, 200, 200, 2, 8)
    assert resolve([low, high, cold2], 150, 150, 200)[1] == cold2.rng
    assert resolve([low, high, cold2], 150, 150, 0)[1] == cold2.rng


def test_check_reasons_and_clean():
    rng = Range(15.0, 25.0, 60.0, False, ("3",))
    assert check(rng, None) == (True, [])
    assert check(None, Req(2.0, 8.0, None, False, ""))[0] is None  # endereço sem faixa: não verificado
    assert fits(None, None) and not fits(None, Req(None, 25.0, None, False, ""))
    assert check(rng, Req(None, 25.0, None, False, ""))[0] is True
    ok, why = check(rng, Req(2.0, 8.0, 50.0, True, "8"))
    assert ok is False and len(why) == 4  # máxima, umidade, luz e classe de risco
    assert check(rng, Req(None, None, None, False, "3"))[0] is True
    c = clean_fence({"t_min": "30", "t_max": "10", "rh_max": 150, "z_from": 200, "z_to": 100, "dark": 1, "haz": "3; 8 ,3"})
    assert (c["t_min"], c["t_max"], c["rh_max"], c["z_from"], c["dark"], c["haz"]) == (10.0, 30.0, 100.0, 200.0, True, ["3", "8"])
    assert "z_to" not in c
    f = fences_of({"areas": [{"kind": "fence", "name": "F", "x": 0, "y": 0, "w": 1, "d": 1, **c}, {"kind": "sector", "x": 0}]})
    assert len(f) == 1 and f[0].rng.text()


# --------------------------------------------------------------------------- depósito com planta
def _site(db, code: str):
    """Filial com 6 estantes (corredor S, 4 níveis de 45 cm), 1 endereço por nível com uma bin, planta automática e
    produtos: um de geladeira (2 a 8 °C), um de ambiente (até 25 °C) e um sem exigência."""
    from models import BinType, Branch, BranchLayout, LocationBin, Product, StorageLocation, StructureType
    from services.branch_layout import auto_layout, clean, scope_bays
    from services.structure_service import apply_structure

    br = Branch(code=code, name=code)
    st = StructureType(code=f"{code}-E", name="E", kind="Prateleira", width=Decimal(100), depth=Decimal(50),
                       height=Decimal(200), levels=4, level_height=Decimal(45))
    bt = BinType(code=f"{code}-BX", name="bx", height=Decimal(20), width=Decimal(30), length=Decimal(40))
    db.add_all([br, st, bt])
    db.flush()
    locs = {}
    for bay in ("01", "02", "03", "04", "05", "06"):
        for lv in ("1", "2", "3", "4"):
            loc = StorageLocation(branch_id=br.id, aisle="S", bay=bay, level=lv, position="1", compartment="",
                                  address=f"{code}-S-{bay}-{lv}")
            db.add(loc)
            db.flush()
            db.add(LocationBin(location_id=loc.id, bin_type_id=bt.id, quantity=2))
            locs[(bay, lv)] = loc.id
    prods = {}
    for k, t0, t1 in (("cold", 2, 8), ("amb", None, 25), ("any", None, None)):
        p = Product(sku=f"{code}-{k}", name=k, height=Decimal(5), width=Decimal(5), length=Decimal(5),
                    weight=Decimal("0.1"), temp_min=None if t0 is None else Decimal(t0),
                    temp_max=None if t1 is None else Decimal(t1))
        db.add(p)
        prods[k] = p
    db.flush()
    apply_structure(db, [(br.id, None, "S", b) for b in ("01", "02", "03", "04", "05", "06")], st, create_levels=True)
    data = clean(auto_layout(scope_bays(db, br.id, None)))
    db.add(BranchLayout(branch_id=br.id, warehouse_id=None, data=data))
    db.commit()
    return br, bt, locs, prods, data


def _fence_bays(db, br, keys):
    """Retângulo que cobre só as estantes `keys` (centros na planta)."""
    from services.branch_layout import geometry

    g = geometry(db, br.id, None)
    pbs = [p for k, p in g.placed.items() if k[1] in keys]
    x0, y0 = min(p.x for p in pbs), min(p.y for p in pbs)
    return {"x": x0, "y": y0, "w": max(p.x + p.w for p in pbs) - x0, "d": max(p.y + p.d for p in pbs) - y0}


def _set_fences(db, br, areas):
    from models import BranchLayout
    from services.branch_layout import clean

    lay = db.query(BranchLayout).filter_by(branch_id=br.id).one()
    lay.data = clean({**lay.data, "areas": areas})
    db.commit()


@pytest.fixture(autouse=True)
def _drop_bin_types(db):
    """Os tipos de bin são globais: os criados aqui saem no fim de cada teste (com as bins dos endereços)."""
    yield
    from models import BinType, LocationBin

    db.rollback()
    for bt in db.query(BinType).filter(BinType.code.like("CL_-BX")).all():
        db.query(LocationBin).filter_by(bin_type_id=bt.id).delete()
        db.delete(bt)
    db.commit()


def test_address_climate_and_conformity(client, db):
    from models import StockItem
    from services.climate import address_climate, conformity

    br, _bt, locs, prods, data = _site(db, "CLA")
    cl = address_climate(db, br.id, None)
    assert cl.has_layout and not cl.active and set(s for s, _r, _n in cl.by_loc.values()) == {"none"}
    cold = _fence_bays(db, br, {"01", "02"})
    hall = {"x": 0, "y": 0, "w": data["L"], "d": data["W"]}
    _set_fences(db, br, [{"kind": "fence", "name": "Salão", **hall, "t_min": 15, "t_max": 25, "z_to": 90},
                         {"kind": "fence", "name": "Câmara", **cold, "t_min": 2, "t_max": 8}])
    cl = address_climate(db, br.id, None)
    assert cl.active
    st = {k: cl.by_loc[lid] for k, lid in locs.items()}
    assert st[("01", "1")][1].t_max == 8 and st[("02", "4")][1].t_max == 8  # câmara: todas as alturas
    assert st[("03", "1")][1].t_max == 25 and st[("03", "2")][1].t_max == 25  # salão até 90 cm (base 0 e 45)
    assert st[("03", "3")][0] == "none" and st[("06", "4")][0] == "none"  # acima de 90 cm: fora das cercas
    # estoque: geladeira na câmara (ok), geladeira no salão (fora), ambiente no alto (não verificado)
    db.add_all([StockItem(location_id=locs[("01", "1")], product_id=prods["cold"].id, quantity=Decimal(3)),
                StockItem(location_id=locs[("03", "1")], product_id=prods["cold"].id, quantity=Decimal(2)),
                StockItem(location_id=locs[("04", "4")], product_id=prods["amb"].id, quantity=Decimal(1)),
                StockItem(location_id=locs[("05", "4")], product_id=prods["any"].id, quantity=Decimal(1))])
    db.commit()
    cf = conformity(db, br.id, None)
    assert [r["address"] for r in cf["bad"]] == ["CLA-S-03-1"] and "8" in cf["bad"][0]["why"][0]
    assert [r["address"] for r in cf["unv"]] == ["CLA-S-04-4"]
    assert cf["ok"] == 2  # geladeira na câmara + sem exigência fora das cercas
    assert cf["counts"]["none"] == 8 and len(cf["no_range"]) == 8  # estantes 03 a 06, níveis 3 (base 90) e 4
    # relatório, mapa (cor "Condição"), 3D e Raio-X
    html = client.get(f"/conformity?branch_id={br.id}&warehouse_id=none").text
    assert "CLA-S-03-1" in html and "CLA-cold" in html and "Câmara" in html
    d = client.get(f"/layout/data?branch_id={br.id}&warehouse_id=none").json()
    assert d["has_fences"]
    leaves = {}

    def walk(n):
        if "leaf" in n:
            leaves[n["leaf"]["address"]] = n["leaf"]["clim"]
        for k in n.get("children", []):
            walk(k)
    for a in d["aisles"]:
        walk(a)
    assert leaves["CLA-S-03-1"][2] == "bad" and leaves["CLA-S-01-1"][:1] == ["ok"] and leaves["CLA-S-06-4"][0] == "none"
    j = client.get(f"/layout/plan/plan3d.json?branch_id={br.id}&warehouse_id=none").json()
    assert {f["name"] for f in j["fences"]} == {"Salão", "Câmara"} and j["clim"]["CLA-S-03-1"][2] == "bad"
    from services.branch_insights import build

    d = build(db, br.id)
    ins = " ".join(i["text"] for i in d["insights"])
    assert "fora da faixa" in ins and "sem faixa" in ins
    assert [(r[0].text, r[1].text, r[3]) for r in d["cases"]["climate_bad"]["rows"]] == [("CLA-S-03-1", "CLA-cold", 2.0)]
    assert [r[0].text for r in d["cases"]["climate_unv"]["rows"]] == ["CLA-S-04-4"]
    assert [r[0].text for r in d["cases"]["no_range"]["rows"]] == [f"CLA-S-0{b}-{n}" for b in range(3, 7) for n in (3, 4)]


def test_plan_save_keeps_the_fence(client, db):
    br, _bt, _locs, _p, data = _site(db, "CLS")
    body = {"branch_id": br.id, "warehouse_id": "none",
            "data": {**data, "areas": [{"kind": "fence", "name": "Câmara", "x": 10, "y": 10, "w": 300, "d": 200,
                                        "t_min": "8", "t_max": "2", "dark": True, "haz": "3", "z_from": 0, "z_to": 120}]}}
    r = client.post("/layout/plan/save", json=body)
    assert r.status_code == 200, r.text
    from models import BranchLayout

    db.expire_all()
    a = db.query(BranchLayout).filter_by(branch_id=br.id).one().data["areas"][0]
    assert (a["kind"], a["t_min"], a["t_max"], a["dark"], a["haz"], a["z_to"]) == ("fence", 2.0, 8.0, True, ["3"], 120.0)
    assert "Cerca" in client.get(f"/layout/plan?branch_id={br.id}&warehouse_id=none").text


def test_product_range_form_and_import(client, db, tmp_path):
    from models import Product
    from services.product_importer import PRODUCT_FIELDS, ImportOptions, import_products
    from tests.test_structure_import import _map

    r = client.post("/products/new", data={"sku": "CLP-1", "name": "Vacina", "temp_min": "2", "temp_max": "8",
                                           "rh_max": "60", "light_protect": "1", "hazard_class": "6.1"},
                    follow_redirects=False)
    assert r.status_code == 303, r.text
    p = db.query(Product).filter_by(sku="CLP-1").one()
    assert (float(p.temp_min), float(p.temp_max), float(p.rh_max), p.light_protect, p.hazard_class) == (2, 8, 60, True, "6.1")
    r = client.post("/products/new", data={"sku": "CLP-2", "name": "X", "temp_min": "8", "temp_max": "2"})
    assert r.status_code == 422 and db.query(Product).filter_by(sku="CLP-2").count() == 0
    client.post("/products/new", data={"sku": "CLP-3", "name": "Congelado", "temp_min": "-25", "temp_max": "-18"})
    assert float(db.query(Product).filter_by(sku="CLP-3").one().temp_min) == -25
    text = "SKU;Descricao;Temperatura minima;Temperatura maxima;Proteger da luz;Classe de risco\nCLP-4;Y;-5;4;sim;3\n"
    f = tmp_path / "p.csv"
    f.write_text(text, encoding="utf-8")
    res = import_products(db, f, _map(text.splitlines()[0], PRODUCT_FIELDS), ImportOptions())
    assert not res.errors, res.errors
    p4 = db.query(Product).filter_by(sku="CLP-4").one()
    assert (float(p4.temp_min), float(p4.temp_max), p4.light_protect, p4.hazard_class) == (-5, 4, True, "3")


def test_pool_and_moves_respect_the_range(client, db):
    from models import StockItem, StorageLocation
    from services.climate import address_climate, product_reqs
    from services.pool_optimizer import PoolParams
    from services.pool_service import _run_pool

    br, bt, locs, prods, data = _site(db, "CLO")
    cold = _fence_bays(db, br, {"01", "02"})
    _set_fences(db, br, [{"kind": "fence", "name": "Salão", "x": 0, "y": 0, "w": data["L"], "d": data["W"],
                          "t_min": 15, "t_max": 25},
                         {"kind": "fence", "name": "Câmara", **cold, "t_min": 2, "t_max": 8}])
    # hoje: geladeira no salão e ambiente na câmara (os dois fora da faixa)
    db.add_all([StockItem(location_id=locs[("05", "1")], product_id=prods["cold"].id, quantity=Decimal(10)),
                StockItem(location_id=locs[("01", "2")], product_id=prods["amb"].id, quantity=Decimal(10))])
    db.commit()
    ids = [lid for lid, in db.query(StorageLocation.id).filter_by(branch_id=br.id)]
    results, _l, _t, _n = _run_pool(db, ids, PoolParams())
    cl = address_climate(db, br.id, None)
    req = product_reqs(db, [prods["cold"].id, prods["amb"].id])
    where = {p.sku: {cl.key(b.location_id) for b, _q in p.allocations} for r in results for p in r.plans}
    assert where["CLO-cold"] and all(k is not None and k.t_max == 8 for k in where["CLO-cold"])
    # ambiente (até 25 °C) também cabe na câmara (2 a 8 °C): fica onde já está
    assert where["CLO-amb"] and all(fits(k, req[prods["amb"].id]) for k in where["CLO-amb"])
    # trocas da posição pela saída: só entre endereços da mesma faixa
    from routers.optimization import _climate_keys

    ck = _climate_keys(db, ids)
    assert ck[locs[("01", "1")]] == ck[locs[("02", "3")]] and ck[locs[("01", "1")]] != ck[locs[("05", "1")]]
    # sem endereço compatível: o SKU fica com falta (nunca num endereço fora da faixa)
    _set_fences(db, br, [{"kind": "fence", "name": "Salão", "x": 0, "y": 0, "w": data["L"], "d": data["W"],
                          "t_min": 15, "t_max": 25}])
    results, _l, _t, notes = _run_pool(db, ids, PoolParams())
    plan = next(p for r in results for p in r.plans if p.sku == "CLO-cold")
    assert plan.shortage and not plan.allocations and any("faixa" in n for n in notes)
    # mover bins no mapa para um nível fora da faixa: avisa
    from services import map_edit

    _set_fences(db, br, [{"kind": "fence", "name": "Salão", "x": 0, "y": 0, "w": data["L"], "d": data["W"],
                          "t_min": 15, "t_max": 25},
                         {"kind": "fence", "name": "Câmara", **cold, "t_min": 2, "t_max": 8, "z_to": 40}])
    db.add(StockItem(location_id=locs[("01", "1")], product_id=prods["cold"].id, quantity=Decimal(1)))
    db.commit()
    assert address_climate(db, br.id, None, [locs[("01", "1")]]).key(locs[("01", "1")]).t_max == 8
    # 1 das 2 bins vai para o nível 2 (base 45, fora da câmara): o endereço passa a garantir só 2 a 25 °C
    msg, level = map_edit.move_bins(db, locs[("01", "1")], bt.id, "1", locs[("01", "1")], "2", 1)
    assert level == "warning" and "CLO-cold" in msg, msg
    k = address_climate(db, br.id, None, [locs[("01", "1")]]).key(locs[("01", "1")])
    assert (k.t_min, k.t_max) == (2, 25)


def test_pool_warns_when_the_branch_has_no_fence(client, db):
    """Filial sem cerca na planta e SKU com faixa exigida: o otimizador avisa que a faixa não é verificada; com uma
    cerca desenhada, o aviso some."""
    from models import StockItem, StorageLocation
    from services.pool_optimizer import PoolParams
    from services.pool_service import _run_pool

    br, _bt, locs, prods, data = _site(db, "CLN")
    db.add(StockItem(location_id=locs[("05", "1")], product_id=prods["cold"].id, quantity=Decimal(10)))
    db.commit()
    ids = [lid for lid, in db.query(StorageLocation.id).filter_by(branch_id=br.id)]
    *_r, notes = _run_pool(db, ids, PoolParams())
    warn = [n for n in notes if "sem cerca na planta" in n]
    assert len(warn) == 1 and "CLN-cold" in warn[0] and warn[0].startswith("Filial CLN ")
    html = client.get(f"/optimization/pool?branch_id={br.id}&warehouse_id=none&run=1").text
    assert "sem cerca na planta" in html
    _set_fences(db, br, [{"kind": "fence", "name": "Salão", "x": 0, "y": 0, "w": data["L"], "d": data["W"],
                          "t_min": 15, "t_max": 25}])
    *_r, notes = _run_pool(db, ids, PoolParams())
    assert not [n for n in notes if "sem cerca na planta" in n]


def test_recompose_keeps_the_level_in_its_range(client, db):
    from services import recompose

    br, _bt, locs, prods, data = _site(db, "CLR")
    base = recompose.propose(db, br.id, None, time_s=5)
    assert base.get("clim_blocked") == 0
    # cerca até 45 cm: o conteúdo do nível 2 (base 45) não pode descer para baixo de 45 cm
    _set_fences(db, br, [{"kind": "fence", "name": "Baixo", "x": 0, "y": 0, "w": data["L"], "d": data["W"],
                          "t_min": 2, "t_max": 8, "z_to": 45},
                         {"kind": "fence", "name": "Alto", "x": 0, "y": 0, "w": data["L"], "d": data["W"],
                          "t_min": 15, "t_max": 25, "z_from": 45}])
    res = recompose.propose(db, br.id, None, time_s=5)
    assert base["changes"] and res["clim_blocked"] > 0 and len(res["changes"]) < len(base["changes"])


# --------------------------------------------------------------------------- cerca com faixa ajustável
def test_adjustable_range_rules():
    from services.climate import overlap, setpoint

    fixed, adj = Range(2.0, 8.0), Range(2.0, 8.0, adj=True)
    inside, partial, apart = Req(5.0, 7.0), Req(0.0, 5.0), Req(15.0, 25.0)
    assert not fits(fixed, inside) and fits(fixed, Req(2.0, 8.0))  # fixa: o local garante 2 a 8, o produto exige 5 a 7
    assert fits(adj, inside) and fits(adj, partial) and not fits(adj, apart)
    ok, why = check(adj, apart)
    assert ok is False and "faixa de ajuste" in why[0]
    assert not fits(adj, Req(5.0, 7.0, 60.0))  # a umidade continua valendo
    assert setpoint(adj, [inside, partial]) == (5.0, 5.0) and setpoint(adj, [inside, Req(0.0, 3.0)]) is None
    assert setpoint(adj, [None, Req(None, None, 50.0)]) == (2.0, 8.0) and overlap((None, 4.0), (2.0, None)) == (2.0, 4.0)
    assert clean_fence({"t_min": 2, "t_max": 8, "adj": 1})["adj"] is True and "ajustável" in adj.text()
    f = fences_of({"areas": [{"kind": "fence", "name": "F", "x": 0, "y": 0, "w": 1, "d": 1, "t_min": 2, "t_max": 8, "adj": True}]})
    assert f[0].rng.adj


def _pool_case(db, code, fence, prod_ranges, cond=""):
    """Câmara (estantes 01 e 02) com a cerca dada; produtos com as faixas dadas, hoje no salão (estante 05)."""
    from models import Product, StockItem, StorageLocation
    from services.pool_optimizer import PoolParams
    from services.pool_service import _run_pool

    br, _bt, locs, _prods, _data = _site(db, code)
    _set_fences(db, br, [{"kind": "fence", "name": "Câmara", **_fence_bays(db, br, {"01", "02"}), **fence}])
    for i, (t0, t1) in enumerate(prod_ranges):
        p = Product(sku=f"{code}-P{i}", name="p", height=Decimal(5), width=Decimal(5), length=Decimal(5),
                    weight=Decimal("0.1"), temp_min=Decimal(t0), temp_max=Decimal(t1), storage_condition=cond)
        db.add(p)
        db.flush()
        db.add(StockItem(location_id=locs[("05", str(i + 1))], product_id=p.id, quantity=Decimal(10)))
    db.commit()
    ids = [lid for lid, in db.query(StorageLocation.id).filter_by(branch_id=br.id)]
    results, _l, _t, notes = _run_pool(db, ids, PoolParams())
    plans = {p.sku: p for r in results for p in r.plans}
    return plans, notes


def test_pool_exact_match_and_reason(client, db):
    """Faixa do produto igual à da cerca: vai para a cerca. Faixa mais estreita numa cerca fixa: falta de bin, com o
    motivo no aviso."""
    plans, notes = _pool_case(db, "CLX", {"t_min": 2, "t_max": 8}, [(2, 8), (5, 7)])
    assert plans["CLX-P0"].allocations and not plans["CLX-P0"].shortage
    assert plans["CLX-P1"].shortage and not plans["CLX-P1"].allocations
    msg = next(n for n in notes if "faixa de armazenagem exigida" in n)
    assert "CLX-P1 (exige a partir de 5" in msg and "CLX-P0" not in msg


def test_pool_adjustable_fence(client, db):
    """Cerca ajustável 2 a 8 °C: entra o SKU de 5 a 7 °C e o plano diz em que faixa manter a cerca; um SKU de 0 a 3 °C
    não fica junto (sem sobreposição) e fica com falta, com o motivo."""
    plans, notes = _pool_case(db, "CLJ", {"t_min": 2, "t_max": 8, "adj": True}, [(5, 7), (0, 3)])
    assert plans["CLJ-P0"].allocations and not plans["CLJ-P0"].shortage
    assert plans["CLJ-P1"].shortage and not plans["CLJ-P1"].allocations
    assert any("Câmara" in n and "manter a temperatura na faixa 5,0 a 7,0 °C" in n for n in notes), notes
    assert any("CLJ-P1 (a cerca ajustável já ficou" in n for n in notes), notes


def test_pool_condition_without_structure_is_not_a_range_problem(client, db):
    """Produto "Refrigerado" sem estrutura refrigerada: o aviso fala da condição, não da faixa (que bate)."""
    plans, notes = _pool_case(db, "CLC", {"t_min": 2, "t_max": 8}, [(2, 8)], cond="refrigerado")
    assert plans["CLC-P0"].shortage
    assert not [n for n in notes if "faixa de armazenagem exigida" in n], notes
    assert any("condição de armazenagem Refrigerado" in n and "CLC-P0" in n for n in notes), notes


def test_conformity_setpoint_of_adjustable_fence(client, db):
    from models import Product, StockItem
    from services.climate import conformity

    br, _bt, locs, _prods, _data = _site(db, "CLT")
    _set_fences(db, br, [{"kind": "fence", "name": "Câmara", **_fence_bays(db, br, {"01", "02"}), "t_min": 2,
                          "t_max": 8, "adj": True}])
    ps = []
    for i, (t0, t1) in enumerate([(5, 7), (4, 6)]):
        p = Product(sku=f"CLT-P{i}", name="p", height=Decimal(5), width=Decimal(5), length=Decimal(5),
                    weight=Decimal("0.1"), temp_min=Decimal(t0), temp_max=Decimal(t1))
        db.add(p)
        db.flush()
        ps.append(p)
        db.add(StockItem(location_id=locs[("01", str(i + 1))], product_id=p.id, quantity=Decimal(1)))
    db.commit()
    cf = conformity(db, br.id, None)
    assert not cf["bad"] and cf["setpoints"] == [{"fences": "Câmara", "range": "2,0 a 8,0 °C", "keep": "5,0 a 6,0 °C", "ok": True}]
    assert "5,0 a 6,0 °C" in client.get(f"/conformity?branch_id={br.id}&warehouse_id=none").text
    p3 = Product(sku="CLT-P3", name="p", height=Decimal(5), width=Decimal(5), length=Decimal(5),
                 weight=Decimal("0.1"), temp_min=Decimal(2), temp_max=Decimal(3))
    db.add(p3)
    db.flush()
    db.add(StockItem(location_id=locs[("02", "1")], product_id=p3.id, quantity=Decimal(1)))
    db.commit()
    cf = conformity(db, br.id, None)
    assert len(cf["bad"]) == 3 and not cf["setpoints"][0]["ok"]


# --------------------------------------------------------------------------- confirmação fora da faixa
def test_move_stock_out_of_range_asks_then_warns(client, db):
    """Mover saldo (ou trocar o padrão) para endereço fora da faixa: a tela pergunta; confirmado, grava e avisa."""
    from urllib.parse import unquote_plus

    from models import StockItem, StockPolicy

    br, _bt, locs, prods, data = _site(db, "CLM")
    _set_fences(db, br, [{"kind": "fence", "name": "Salão", "x": 0, "y": 0, "w": data["L"], "d": data["W"],
                          "t_min": 15, "t_max": 25},
                         {"kind": "fence", "name": "Câmara", **_fence_bays(db, br, {"01", "02"}), "t_min": 2, "t_max": 8}])
    cold, a, b, c = prods["cold"].id, locs[("01", "1")], locs[("05", "1")], locs[("02", "1")]
    db.add(StockItem(location_id=a, product_id=cold, quantity=Decimal(10)))
    db.commit()
    form = {"product_id": cold, "from_id": a, "to_id": b, "move_stock": "1", "how": "all", "back": "/stock"}
    r = client.post("/stock/move", data=form, follow_redirects=False)
    assert r.status_code == 200 and "Mudar mesmo assim" in r.text and "exige até 8" in r.text
    db.expire_all()
    assert db.query(StockItem).filter_by(product_id=cold, location_id=a).one().quantity == 10  # nada mudou
    r = client.post("/stock/move", data={**form, "confirm_range": str(b)}, follow_redirects=False)
    assert r.status_code == 303 and "msg_level=warning" in r.headers["location"]
    assert "fora da faixa" in unquote_plus(r.headers["location"])
    db.expire_all()
    assert db.query(StockItem).filter_by(product_id=cold, location_id=b).one().quantity == 10
    # dentro da faixa: sem pergunta
    r = client.post("/stock/move", data={**form, "from_id": b, "to_id": c}, follow_redirects=False)
    assert r.status_code == 303 and "msg_level=success" in r.headers["location"]
    # só o endereço padrão (sem mover o saldo): também pergunta
    r = client.post("/stock/move", data={"product_id": cold, "from_id": c, "to_id": b, "set_default": "1",
                                         "back": "/stock"}, follow_redirects=False)
    assert r.status_code == 200 and "Mudar mesmo assim" in r.text
    db.expire_all()
    assert db.query(StockPolicy).filter_by(product_id=cold, branch_id=br.id).one().default_location_id == c


def test_product_default_location_out_of_range_asks_then_warns(client, db):
    from urllib.parse import unquote_plus

    from models import Product, StockPolicy

    br, _bt, locs, prods, data = _site(db, "CLD")
    _set_fences(db, br, [{"kind": "fence", "name": "Salão", "x": 0, "y": 0, "w": data["L"], "d": data["W"],
                          "t_min": 15, "t_max": 25}])
    p = prods["cold"]
    form = {"sku": p.sku, "name": p.name, "height": "5", "width": "5", "length": "5", "weight": "0,1",
            "temp_min": "2", "temp_max": "8", "pol_idx": "e0", "pol_branch_e0": str(br.id),
            "pol_loc_e0": str(locs[("05", "1")]), "pol_loc_label_e0": "x"}
    r = client.post(f"/products/{p.id}/edit", data=form, follow_redirects=False)
    assert r.status_code == 200 and "Salvar mesmo assim" in r.text and "exige até 8" in r.text
    db.expire_all()
    assert db.query(StockPolicy).filter_by(product_id=p.id).count() == 0
    r = client.post(f"/products/{p.id}/edit", data={**form, "confirm_range": str(locs[("05", "1")])},
                    follow_redirects=False)
    assert r.status_code == 303 and "msg_level=warning" in r.headers["location"]
    assert "fora da faixa" in unquote_plus(r.headers["location"])
    db.expire_all()
    assert db.query(StockPolicy).filter_by(product_id=p.id).one().default_location_id == locs[("05", "1")]
    # salvar de novo sem mudar o padrão nem a faixa: não pergunta outra vez
    r = client.post(f"/products/{p.id}/edit", data=form, follow_redirects=False)
    assert r.status_code == 303
    # produto novo, sem exigência: não pergunta
    r = client.post("/products/new", data={**form, "sku": "CLD-NEW", "temp_min": "", "temp_max": ""},
                    follow_redirects=False)
    assert r.status_code == 303 and db.query(Product).filter_by(sku="CLD-NEW").count() == 1


def test_range_problems_on_adjustable_fence(client, db):
    from models import Product, StockItem
    from services.climate import range_problems

    br, _bt, locs, _p, _d = _site(db, "CLQ")
    _set_fences(db, br, [{"kind": "fence", "name": "Câmara", **_fence_bays(db, br, {"01", "02"}), "t_min": 0,
                          "t_max": 10, "adj": True}])
    ps = {}
    for k, t0, t1 in (("a", 5, 7), ("b", 6, 9), ("c", 0, 3)):
        ps[k] = Product(sku=f"CLQ-{k}", name=k, temp_min=Decimal(t0), temp_max=Decimal(t1))
        db.add(ps[k])
    db.flush()
    db.add(StockItem(location_id=locs[("01", "1")], product_id=ps["a"].id, quantity=Decimal(1)))
    db.commit()
    assert range_problems(db, ps["b"].id, locs[("02", "1")]) == []  # 6 a 7 em comum com o que já está lá
    why = range_problems(db, ps["c"].id, locs[("02", "1")])
    assert why and "Câmara" in why[0] and "5,0 a 7,0" in why[0]
    assert range_problems(db, ps["a"].id, locs[("05", "1")])  # fora das cercas: não tem como garantir


def test_new_stock_out_of_range_asks_then_warns(client, db):
    """Lançar saldo num endereço fora da faixa: pergunta; confirmado, grava e avisa."""
    from urllib.parse import unquote_plus

    from models import Product, StockItem

    br, _bt, locs, _prods, data = _site(db, "CLN2")
    _set_fences(db, br, [{"kind": "fence", "name": "Salão", "x": 0, "y": 0, "w": data["L"], "d": data["W"],
                          "t_min": 15, "t_max": 25}])
    p, free = Product(sku="CLN2-FRIO", name="f", temp_min=Decimal(2), temp_max=Decimal(8)), Product(sku="CLN2-LIVRE", name="l")
    db.add_all([p, free])
    db.commit()
    lid = locs[("05", "1")]
    form = {"sku": p.sku, "location_id": str(lid), "location_label": "x", "quantity": "4"}
    r = client.post("/stock/new", data=form, follow_redirects=False)
    assert r.status_code == 200 and "Salvar mesmo assim" in r.text and "exige até 8" in r.text
    assert db.query(StockItem).filter_by(product_id=p.id, location_id=lid).count() == 0
    r = client.post("/stock/new", data={**form, "confirm_range": str(lid)}, follow_redirects=False)
    assert r.status_code == 303 and "msg_level=warning" in r.headers["location"]
    assert "fora da faixa" in unquote_plus(r.headers["location"])
    db.expire_all()
    assert db.query(StockItem).filter_by(product_id=p.id, location_id=lid).one().quantity == 4
    # produto sem exigência: não pergunta
    r = client.post("/stock/new", data={**form, "sku": free.sku}, follow_redirects=False)
    assert r.status_code == 303 and "msg_level=success" in r.headers["location"]
