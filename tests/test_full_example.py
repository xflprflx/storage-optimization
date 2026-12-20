"""Exemplo "Filial completa": a planilha usa todas as funcionalidades do projeto de filial nova e o projeto roda de
ponta a ponta, com todas as bins no lugar."""


def _load(db, tmp_path):
    from services.site_examples import BY_SLUG, write_workbook
    from services.site_import import auto_mapping, import_file, read_sheets
    from services.site_service import merged

    path = write_workbook(BY_SLUG["filial-completa"], tmp_path / "filial-completa.xlsx")
    m = auto_mapping(read_sheets(path))
    m["orders"]["abs"] = True  # saídas com sinal negativo, como no relatório de movimentação
    return import_file(db, path, merged(None), m)


def test_full_example_imports_every_feature(db, tmp_path):
    from models import PackagingModel, StructureType
    from services.structure_kinds import kind_of

    cfg, msgs, errs = _load(db, tmp_path)
    assert not errs, errs
    bd = cfg["building"]
    assert (bd["address_mode"], bd["serpentine"], bd["cap_align"], cfg["demand"]["unitization"]) == ("row", "1", "edge", "full")
    assert [z["name"] for z in bd["zones"]] == ["Porta-paletes", "Picking", "Câmaras", "Freezers", "Seguros"] and len(bd["obstacles"]) == 3
    assert {s["place"] for s in bd["sectors"]} == {"front", "back", "fixed"}
    modes = {st.code: cfg["structures"][str(st.id)] for st in db.query(StructureType).all() if str(st.id) in cfg["structures"]}
    assert modes["EST-100-40"]["mode"] == "fixed" and modes["EST-100-40"]["qty"] == "16"
    assert (modes["EST-100-60"]["min_qty"], modes["EST-100-60"]["max_qty"]) == ("10", "80")
    assert modes["EST-120-60"]["mode"] == "off"
    var = db.query(StructureType).filter_by(code="EST-VAR-100-50").one()
    assert float(var.first_level_cm) == 15 and var.level_heights == [50, 40, 35, 30, 25]
    frz = kind_of(db, db.query(StructureType).filter_by(code="FRZ-70-80").one())
    assert (frz.condition, frz.door_type, frz.unit_modules, frz.shared_sides) == ("congelado", "sliding", 3, False)
    arm = kind_of(db, db.query(StructureType).filter_by(code="ARM-90-45").one())
    assert (arm.condition, arm.door_type, arm.door_angle) == ("controlado", "swing", 180)
    assert float(db.query(PackagingModel).filter_by(code="CX-TERM").one().in_height) == 22
    conds = {it.get("condition", "") for it in cfg["items"]}
    assert conds == {"", "refrigerado", "congelado", "controlado"}
    assert cfg["sku_packs"] and any(e[3] for e in cfg["orders"]["sample"])  # embalagens dos SKUs e liberação


def test_full_example_runs_with_every_bin_placed(db, tmp_path):
    from services.site_service import run_project

    cfg, _m, _e = _load(db, tmp_path)
    plan, errs = run_project(db, cfg)
    assert not errs and not plan.errors
    used = {s.struct.code: s.qty for s in plan.structs}
    assert used["EST-100-40"] == 16 and used["EST-120-60"] == 0 and used["EST-VAR-100-50"] >= 8
    assert all(used[c] > 0 for c in ("PP-270-110", "CAM-120-70", "FRZ-70-80", "ARM-90-45"))
    assert not plan.shortage, [n for n in plan.notes if "sem lugar" in n]
    assert not [n for n in plan.notes if "não coube" in n], plan.notes  # os 4 setores na planta
    for m in plan.modules:  # cada SKU na estrutura da sua condição
        for lv in m.levels:
            for p in lv.positions:
                for d in getattr(p, "demands", []) or []:
                    assert d.condition == m.struct.condition


def test_bins_follow_the_structures_of_the_condition():
    """SKU refrigerado: só tipos de bin que cabem nas estruturas refrigeradas (a caixa alta que só cabe no seco
    deixava o SKU sem lugar)."""
    from services.bin_optimizer import BinSpec, ProductUnit
    from services.site_planner import Building, Demand, SiteParams, StructureSpec, plan_site

    dry = StructureSpec(1, "SECO", "Seco", 100, 60, 200, 4, 45, cost=100)
    cold = StructureSpec(2, "FRIO", "Frio", 100, 60, 200, 5, 30, cost=500, condition="refrigerado")
    tall, low = BinSpec(1, "ALTA", 35, 30, 50, cost=1), BinSpec(2, "BAIXA", 20, 30, 50, cost=5)
    dem = [Demand("SECO-1", "a", "", ProductUnit("SECO-1", 200, 10, 10, 10)),
           Demand("FRIO-1", "f", "", ProductUnit("FRIO-1", 200, 10, 10, 10), condition="refrigerado")]
    plan = plan_site(Building(length_m=20, width_m=12, clear_height_m=4, aisle_m=2), [dry, cold], {1: tall, 2: low},
                     dem, SiteParams(time_limit=5))
    by = {d.sku: d for d in plan.demands}
    assert set(by["FRIO-1"].bins) == {2} and not plan.shortage, (by["FRIO-1"].bins, plan.notes)


def test_full_example_fences_go_to_the_new_branch(client, db, tmp_path):
    """Aba Cercas e faixa dos SKUs: a filial criada a partir do projeto nasce com as cercas na planta e os produtos
    com condição e faixa; o estoque lançado fica conforme e a câmara de faixa ajustável diz em que faixa ficar."""
    import re

    from models import Branch, Product, SiteProject, StorageLocation
    from services.climate import conformity

    cfg, msgs, errs = _load(db, tmp_path)
    assert not errs and any("Cercas: 5 cerca(s)" in m for m in msgs), (errs, msgs)
    assert {f["name"] for f in cfg["fences"]} == {"Salão", "Porta-paletes alto", "Câmaras", "Freezers", "Seguros"}
    items = {it["sku"]: it for it in cfg["items"]}
    sorv = next(it for it in items.values() if it["name"].startswith("Sorvete"))
    assert (sorv["t_min"], sorv["t_max"], sorv["condition"]) == (-30, -18, "congelado")
    sp = SiteProject(name="FCX projeto", config=cfg)
    db.add(sp)
    db.commit()
    client.get(f"/optimization/site/{sp.id}?run=1")
    r = client.post(f"/optimization/site/{sp.id}/create-branch", follow_redirects=False,
                    data={"branch_code": "FCX", "branch_name": "Filial completa", "wh_code": "FCXA",
                          "wh_name": "Armazém FCX", "link_skus": "1", "create_products": "1", "update_products": "1",
                          "launch_stock": "1"})
    assert r.status_code == 303 and "danger" not in r.headers["location"], r.headers["location"]
    db.expire_all()
    br = db.query(Branch).filter_by(code="FCX").one()
    wid = br.warehouses[0].id
    p = db.query(Product).filter_by(sku=sorv["sku"]).one()
    assert (p.storage_condition, float(p.temp_min), float(p.temp_max)) == ("congelado", -30, -18)
    cf = conformity(db, br.id, wid)
    assert {f.name for f in cf["climate"].fences} == {"Salão", "Porta-paletes alto", "Câmaras", "Freezers", "Seguros"}
    assert cf["n_items"] and not cf["bad"] and not cf["unv"], (cf["bad"][:3], cf["unv"][:3])
    assert [(s["fences"], s["keep"]) for s in cf["setpoints"]] == [("Câmaras", "4,0 a 7,0 °C")]
    # Pool na filial: nenhum SKU sem endereço da faixa exigida
    from services.pool_optimizer import PoolParams
    from services.pool_service import _run_pool

    ids = [i for i, in db.query(StorageLocation.id).filter_by(branch_id=br.id)]
    *_r, notes = _run_pool(db, ids, PoolParams())
    assert not [n for n in notes if "faixa de armazenagem exigida" in n or "sem cerca" in n], notes
    assert any("Câmaras" in n and "4,0 a 7,0 °C" in n for n in notes), notes
    html = client.get(f"/conformity?branch_id={br.id}&warehouse_id={wid}").text
    assert "Câmaras" in html and re.search(r"4,0 a 7,0 °C", html)


def test_template_keeps_fences_and_ranges(db, tmp_path):
    """O modelo baixado do projeto traz a aba Cercas e as colunas de faixa dos SKUs, e volta a ser lido igual."""
    from services.site_import import import_file, template_xlsx
    from services.site_service import merged

    cfg, _m, _e = _load(db, tmp_path)
    path = tmp_path / "modelo.xlsx"
    path.write_bytes(template_xlsx(db, cfg))
    back, _m2, errs = import_file(db, path, merged(None))
    assert errs == ["Pedidos: a aba não tem linhas."], errs  # o projeto guarda só o resumo dos pedidos
    assert back["fences"] == cfg["fences"]
    keys = ("t_min", "t_max", "rh_max", "light", "haz", "condition")
    assert [{k: it.get(k) for k in keys} for it in back["items"]] == [{k: it.get(k) for k in keys} for it in cfg["items"]]
