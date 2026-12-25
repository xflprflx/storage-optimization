"""Bin aberta em cima: a carga pode passar da borda — até o vão do nível (menos a folga) ou até o máximo acima da
borda do tipo — no Por endereço, no Pool (a menor altura entre os níveis das bins do tipo) e no projeto de filial
nova (só com o máximo; em cada nível, até o vão menos a folga)."""
from dataclasses import replace
from decimal import Decimal

from services.bin_optimizer import BinSpec, Params, ProductUnit, at_vao, capacity, open_height

PAL = BinSpec(1, "PAL", 15, 100, 120, open_top=True, store_as="pallet")  # palete fechado: 15 cm de altura
BOX = BinSpec(1, "CX", 15, 100, 120, open_top=True)  # caixa aberta, sem máximo acima da borda
TALL = ProductUnit("ALTO", 8, 40, 50, 60)  # 40 cm de altura: não cabe nos 15 cm do palete


def test_usable_height_goes_up_to_the_level_or_the_maximum():
    prm = Params(fill_limit=1.0)
    assert capacity(TALL, PAL, prm) == 0  # sem o nível: só a altura da bin
    assert open_height(PAL, 100) == 100  # até o vão do nível (sem folga)
    assert capacity(TALL, at_vao({1: PAL}, 100)[1], prm) == 8  # 2 camadas × 2 × 2
    capped = BinSpec(1, "PAL", 15, 100, 120, open_top=True, over_cm=50)
    assert open_height(capped, 100) == 65 and capacity(TALL, at_vao({1: capped}, 100)[1], prm) == 4
    assert open_height(capped, None) == 65  # nível sem vão: vale o máximo do tipo
    closed = BinSpec(1, "CX", 15, 100, 120)
    assert open_height(closed, 100) is None and capacity(TALL, at_vao({1: closed}, 100)[1], prm) == 0
    assert open_height(PAL, 15) is None and open_height(PAL, 18) == 18  # vão igual à bin: nada acima da borda
    # aberta sem "máximo acima da borda" (e que não é palete fechado): a carga para na borda, com ou sem o vão
    assert open_height(BOX, 100) is None and capacity(TALL, at_vao({1: BOX}, 100)[1], prm) == 0
    # o volume útil acompanha a altura útil (o limite de volume não corta a carga acima da borda)
    assert at_vao({1: PAL}, 100)[1].unit_volume_cm3 == 100 * 100 * 120


def test_address_mode_uses_the_vao_of_the_address_level():
    from services.bin_optimizer import AddressIn, optimize_address

    prm = Params(fill_limit=1.0, objective="min_bins")
    a = AddressIn(1, "A-01-1-1", {1: 1}, [TALL], vao=100)
    r = optimize_address(a, {1: PAL}, prm)
    assert r.suggested == {1: 1} and r.status != "inviavel"
    low = AddressIn(2, "A-01-2-1", {1: 1}, [TALL], vao=30)  # 30 − 5 = 25 cm: o produto de 40 cm não cabe
    assert optimize_address(low, {1: PAL}, prm).status == "inviavel"


def test_pool_uses_the_smallest_height_among_the_levels(db):
    from models import Branch, ShelfLevel, StorageLocation
    from services.pool_optimizer import PoolBin
    from services.pool_service import _open_types

    br = Branch(code="OT", name="Aberta em cima")
    db.add(br)
    db.flush()
    locs = []
    for lv, h in (("1", 60), ("2", 120)):
        db.add(ShelfLevel(branch_id=br.id, aisle="P", bay="01", level=lv, height_cm=Decimal(h), notes=""))
        loc = StorageLocation(branch_id=br.id, aisle="P", bay="01", level=lv, position="1", compartment="",
                              address=f"P-01-{lv}-1")
        db.add(loc)
        locs.append(loc)
    db.flush()
    bins = [PoolBin(i + 1, loc.id, loc.address, 1, 1) for i, loc in enumerate(locs)]
    types, note = _open_types(db, {1: PAL}, bins, unlimited=False)
    assert types[1].unit_h == 60 and "PAL" in note  # o nível de 60 cm limita
    types, _n = _open_types(db, {1: PAL}, bins[1:], unlimited=False)
    assert types[1].unit_h == 120
    types, _n = _open_types(db, {1: PAL}, bins, unlimited=True)  # bins ilimitadas: sem nível, só o máximo (nenhum)
    assert types[1].unit_h is None
    db.rollback()


G = BinSpec(15, "BIN G", 19, 29.5, 47.5, open_top=True, over_cm=20, ext_h=20.2, ext_w=30.2, ext_l=50)


def _project(vaos: list, units: int, over=20, skus=1, types=None, parents=None, **prm):
    """Projeto com uma estante de 100 × 50 cm (3 bins por nível) e o SKU de 1,3 × 9 × 6 cm (22 por camada)."""
    from services.site_planner import Building, Demand, SiteParams, StructureSpec, plan_site

    st = StructureSpec(1, "E", "E", 100, 50, sum(vaos), len(vaos), vaos[0], level_hs=vaos)
    dem = [Demand(f"S{i}", "s", "", ProductUnit(f"S{i}", units, 1.3, 9, 6)) for i in range(skus)]
    return plan_site(Building(length_m=20, width_m=12, clear_height_m=4, aisle_m=2), [st],
                     types or {15: replace(G, over_cm=over)}, dem, SiteParams(time_limit=5, fill_limit=1, **prm), parents)


def _levels(plan) -> dict:
    """{nível: unidades por bin} das posições do plano."""
    return {p.level: p.units / p.bins for p in plan.positions}


def test_new_branch_project_load_goes_up_to_the_level():
    """Máximo de 20 cm cadastrado alto: os níveis de 26,5 cm não comportam a bin + 20 cm, mas recebem a bin com a carga
    até o vão menos a folga de 5 cm (1,3 cm acima da borda: 15 camadas de 22)."""
    plan = _project([26.5] * 3, 3300)
    assert not plan.shortage and plan.demands[0].bins == {15: 10} and set(_levels(plan).values()) == {330}
    assert any("BIN G +1.3 cm" in n for n in plan.notes)
    plan = _project([26.5] * 3, 3300, over=None)  # sem o máximo: na borda, 14 camadas (308)
    assert plan.demands[0].bins == {15: 11} and any("sem máximo acima da borda (BIN G)" in n for n in plan.notes)
    assert _project([25] * 3, 3300).demands[0].status == "nao_cabe"  # nem a bin vazia cabe (20,2 + 5)


def test_new_branch_project_each_level_has_its_own_height():
    """Níveis de 26,5 e 50 cm: 330 un. por bin embaixo e 660 em cima; o plano volta com um tipo de bin só."""
    plan = _project([26.5, 50], 1980, skus=2)  # em cima, 3 bins por SKU; embaixo, 6 (2 níveis)
    assert not plan.shortage and {t.spec.id for t in plan.types} == {15} and set(plan.specs) == {15}
    assert all(set(d.bins) == {15} for d in plan.demands) and len(plan.types) == 1
    assert all(upb <= {"1": 330, "2": 660}[lv] for lv, upb in _levels(plan).items())
    line = plan.types[0]
    assert line.needed == line.placed == sum(p.bins for p in plan.positions) == plan.bins_needed
    assert 0 < plan.bin_fill <= 100 and line.bin_fill == plan.bin_fill
    # poucas unidades: uma bin basta em qualquer nível, e os dois níveis são usados
    plan = _project([26.5, 50], 300, skus=6)
    assert plan.total_modules == 1 and {p.level for p in plan.positions} == {"1", "2"} and plan.bins_needed == 6


def test_new_branch_project_compartment_goes_up_with_its_parent():
    half = BinSpec(16, "G/2", 19, 14.5, 47.5, open_top=True, over_cm=20)
    plan = _project([26.5, 50], 600, types={15: G, 16: half}, parents={16: (G, 2)}, allowed_types={16})
    assert not plan.shortage and set(plan.demands[0].bins) == {16} and plan.parents == {16: (G, 2)}
    assert plan.types[0].parent_code == "BIN G" and plan.bins_placed == plan.demands[0].placed_bins


def test_bin_type_form_import_and_packing_drawing(client, db):
    from models import BinType
    from services.packing import arrange, svg_mini

    r = client.post("/bin-types/new", data={"code": "OT-PAL", "name": "Palete aberto", "height": "15", "width": "100",
                                            "length": "120", "open_top": "1", "over_cm": "60"}, follow_redirects=False)
    assert r.status_code == 303
    bt = db.query(BinType).filter_by(code="OT-PAL").one()
    assert bt.open_top and bt.over_cm == Decimal("60")
    bad = client.post("/bin-types/new", data={"code": "OT-X", "name": "x", "height": "10", "width": "10", "length": "10",
                                              "open_top": "1", "over_cm": "0"})
    assert bad.status_code == 422
    # sem a opção, o máximo é ignorado
    client.post(f"/bin-types/{bt.id}/edit", data={"code": "OT-PAL", "name": "Palete", "height": "15", "width": "100",
                                                  "length": "120", "over_cm": "60"})
    db.expire_all()
    assert not db.get(BinType, bt.id).open_top and db.get(BinType, bt.id).over_cm is None
    # desenho: a carga passa da borda (o produto de 40 cm num palete de 15)
    arr = arrange("PAL", (15, 100, 120), [("ALTO", 8, (40, 50, 60))], open_top=True)
    assert arr.items[0].overflow == 0 and arr.load_h == 80 and "borda da bin" in svg_mini(arr, 160)
    closed = arrange("CX", (15, 100, 120), [("ALTO", 8, (40, 50, 60))])
    assert closed.load_h is None and not closed.items[0].per_bin
    db.delete(db.get(BinType, bt.id))
    db.commit()


def test_address_optimization_end_to_end_reads_the_level_vao(db):
    """Endereço real: o vão do nível (cadastro) chega ao otimizador e o produto mais alto que o palete cabe."""
    from models import BinType, Branch, LocationBin, Product, ShelfLevel, StockItem, StorageLocation
    from services.optimization_service import run

    br = Branch(code="OT2", name="Aberta em cima 2")
    pal = BinType(code="OT2-PAL", name="Palete", height=Decimal(15), width=Decimal(100), length=Decimal(120), open_top=True,
                  store_as="pallet")
    pr = Product(sku="OT2-ALTO", name="Produto alto", height=Decimal(40), width=Decimal(50), length=Decimal(60))
    db.add_all([br, pal, pr])
    db.flush()
    ids = {}
    for lv, h in (("1", 100), ("2", 30)):
        db.add(ShelfLevel(branch_id=br.id, aisle="Q", bay="01", level=lv, height_cm=Decimal(h), notes=""))
        loc = StorageLocation(branch_id=br.id, aisle="Q", bay="01", level=lv, position="1", compartment="",
                              address=f"Q-01-{lv}-1")
        db.add(loc)
        db.flush()
        db.add(LocationBin(location_id=loc.id, bin_type_id=pal.id, quantity=1))
        db.add(StockItem(product_id=pr.id, location_id=loc.id, quantity=Decimal(8)))
        ids[lv] = loc.id
    db.commit()
    prm = Params(fill_limit=1.0, objective="min_bins", allowed_types={pal.id})  # só o palete (o banco é compartilhado)
    results, _s, _t = run(db, [ids["1"], ids["2"]], prm)
    by = {r.id: r for r in results}
    assert by[ids["1"]].status != "inviavel" and by[ids["1"]].suggested.get(pal.id) == 1  # vão de 100: 8 cabem
    assert by[ids["2"]].status == "inviavel"  # vão de 30: o produto de 40 cm não cabe


def test_cd_example_uses_an_open_pallet(client, db):
    """Exemplo "CD com porta-paletes e picking": o palete é uma bin de 15 cm aberta em cima, com até 135 cm acima da
    borda — a planilha cadastra o tipo assim e o projeto põe os itens volumosos em paletes no porta-palete."""
    import copy
    import re
    from urllib.parse import unquote_plus, urlencode

    from models import BinType, SiteProject
    from services.file_reader import token_path
    from services.site_import import auto_mapping, read_sheets
    from services.site_service import merged, run_project

    r = client.post("/optimization/site/new", data={"sample": "cd-paletes-picking", "name": "CD aberto"})
    token = re.search(r'name="token" value="([^"]+)"', r.text).group(1)
    action = re.search(r'action="(/optimization/site/(\d+)/upload/confirm)"', r.text)
    mapping = auto_mapping(read_sheets(token_path(token)))
    assert {"open_top", "over_cm"} <= set(mapping["bins"]["cols"])
    fields = {"token": token, "orders_abs": "1"}
    for kind, v in mapping.items():
        fields[f"sheet_{kind}"] = v["sheet"]
        for fld, i in v["cols"].items():
            fields[f"col_{kind}_{fld}"] = "" if i is None else str(i)
    r = client.post(action.group(1), content=urlencode(fields), headers={"Content-Type": "application/x-www-form-urlencoded"},
                    follow_redirects=False)
    assert "level=danger" not in r.headers["location"], unquote_plus(r.headers["location"])
    pal = db.query(BinType).filter_by(code="PALETE").one()
    if float(pal.height) == 15:  # o banco dos testes pode já ter o palete antigo (150 cm, fechado): ele é mantido
        assert pal.open_top and float(pal.over_cm) == 135
    cfg = merged(copy.deepcopy(db.get(SiteProject, int(action.group(2))).config))
    cfg["params"].update({"time_limit": "10"})
    plan, errs = run_project(db, cfg)
    assert not errs and not plan.errors
    on_pallet = [p for p in plan.positions if p.type_id == pal.id]
    assert on_pallet and all(p.struct_code.startswith("PP") for p in on_pallet)


def test_level_clearance_without_hidden_gap():
    """Sem folga escondida: a carga sobe até o vão do nível. Bin 9,5 × 11,5 × 47,5 com 20 cm acima da borda num nível
    de 11,5: o produto 5,1 × 10,5 × 1,8 fica com os 10,5 na vertical (6 × 9 = 54 por camada)."""
    b = BinSpec(1, "P", 9.5, 11.5, 47.5, open_top=True, over_cm=20)
    assert open_height(b, 11.5) == 11.5
    prm = Params(fill_limit=1.0, rotation="any", volume_cap=False)
    assert capacity(ProductUnit("X", 0, 5.1, 10.5, 1.8), at_vao({1: b}, 11.5)[1], prm) == 54
