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
    assert [z["name"] for z in bd["zones"]] == ["Porta-paletes", "Picking", "Frio", "Seguros"] and len(bd["obstacles"]) == 3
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
