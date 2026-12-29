"""Direto na estrutura: nível sem bins (ShelfLevel.direct) cujo espaço (frente × profundidade × vão) é o contêiner;
produtos "só direto na estrutura" lado a lado, um endereço por SKU; pool, aplicar, recomposição e avisos."""
from decimal import Decimal

import pytest


@pytest.fixture(autouse=True)
def _drop_bin_types(db):
    yield
    from models import BinType, LocationBin

    db.rollback()
    for bt in db.query(BinType).filter(BinType.code.like("DS_-BX")).all():
        db.query(LocationBin).filter_by(bin_type_id=bt.id).delete()
        db.delete(bt)
    db.commit()


def _site(db, code: str):
    """Estante S-01 (frente 100, prof. 50, 4 níveis de 45 cm): níveis 1, 3 e 4 com um endereço e 3 bins cada; nível 2
    direto na estrutura com 3 endereços (posições 1 a 3) sem bin. Produtos 10 × 10 × 10 cm."""
    from models import BinType, Branch, LocationBin, Product, ShelfLevel, StorageLocation, StructureType
    from services.structure_service import apply_structure

    br = Branch(code=code, name=code)
    st = StructureType(code=f"{code}-E", name="E", kind="Prateleira", width=Decimal(100), depth=Decimal(50),
                       height=Decimal(200), levels=4, level_height=Decimal(45))
    bt = BinType(code=f"{code}-BX", name="bx", height=Decimal(20), width=Decimal(30), length=Decimal(40))
    db.add_all([br, st, bt])
    db.flush()
    locs = {}
    for lv, poss in (("1", ("1",)), ("2", ("1", "2", "3")), ("3", ("1",)), ("4", ("1",))):
        for pos in poss:
            loc = StorageLocation(branch_id=br.id, aisle="S", bay="01", level=lv, position=pos, compartment="",
                                  address=f"{code}-S-01-{lv}-{pos}")
            db.add(loc)
            db.flush()
            if lv != "2":
                db.add(LocationBin(location_id=loc.id, bin_type_id=bt.id, quantity=3))
            locs[(lv, pos)] = loc.id
    db.flush()
    apply_structure(db, [(br.id, None, "S", "01")], st, create_levels=True)
    sl = db.query(ShelfLevel).filter_by(branch_id=br.id, level="2").one()
    sl.direct = True
    prods = {}
    for k, hd in (("d1", "direct"), ("d2", "direct"), ("d3", "direct"), ("any", "any"), ("bin", "bin")):
        p = Product(sku=f"{code}-{k}", name=k, height=Decimal(10), width=Decimal(10), length=Decimal(10),
                    weight=Decimal("0.1"), handling=hd)
        db.add(p)
        prods[k] = p
    db.commit()
    return br, locs, prods


def test_lane_width_uses_the_level_space(client, db):
    from services.bin_optimizer import Params, ProductUnit
    from services.direct_store import DLevel, lane_width

    lv = DLevel(("b", None, "S", "01", "2"), 1, 100.0, 50.0, 45.0, [(1, "x")])
    u = ProductUnit("X", 0, 10.0, 10.0, 10.0, 0.1)
    prm = Params(fill_limit=1.0, use_geometry=True, rotation="upright", enforce_weight=True)
    # 10 cm de frente = 1 coluna × 5 na profundidade × 4 no vão (45 cm) = 20 unidades
    assert lane_width(u, 20, lv, prm) == 10.0 and lane_width(u, 21, lv, prm) == 20.0
    assert lane_width(u, 200, lv, prm) == 100.0 and lane_width(u, 201, lv, prm) is None
    tall = DLevel(lv.key, 1, 100.0, 50.0, 8.0, [(1, "x")])  # vão menor que o produto: não cabe
    assert lane_width(u, 1, tall, prm) is None


def test_pool_plans_direct_skus_side_by_side_and_applies(client, db):
    from models import StockItem, StorageLocation
    from services.pool_optimizer import PoolParams
    from services.pool_service import _run_pool, apply_pool

    br, locs, prods = _site(db, "DSP")
    # hoje: os 3 "só direto" estão em bins do nível 1; o "bin ou direto" já está no nível direto
    db.add_all([StockItem(location_id=locs[("1", "1")], product_id=prods["d1"].id, quantity=Decimal(40)),
                StockItem(location_id=locs[("3", "1")], product_id=prods["d2"].id, quantity=Decimal(60)),
                StockItem(location_id=locs[("4", "1")], product_id=prods["d3"].id, quantity=Decimal(100)),
                StockItem(location_id=locs[("2", "3")], product_id=prods["any"].id, quantity=Decimal(10))])
    db.commit()
    ids = [i for i, in db.query(StorageLocation.id).filter_by(branch_id=br.id)]
    prm = PoolParams(fill_limit=1.0)
    results, _l, _t, _n = _run_pool(db, ids, prm)
    dp = {p.sku: p for r in results for p in (r.direct or [])}
    assert set(dp) == {"DSP-d1", "DSP-d2", "DSP-d3", "DSP-any"}  # o "bin ou direto" que já está ali fica no nível
    assert not any(p.sku in dp for r in results for p in r.plans)  # e saem do pool de bins
    assert dp["DSP-any"].status == "keep" and dp["DSP-any"].width == 10.0
    placed = [p for p in dp.values() if not p.short]
    assert len({p.dst for p in placed}) == len(placed)  # 1 endereço por SKU
    # 3 endereços no nível, cada um com 100 ÷ 3 = 33,3 cm: "any" fica no seu; d2 (60 un. = 30 cm) e d1 (40 = 20 cm)
    # entram; d3 (100 un. = 50 cm) não cabe no espaço de nenhum endereço
    assert all(p.width <= p.level_width for p in placed) and dp["DSP-any"].level_width == 33.3
    assert dp["DSP-d2"].width == 30.0 and dp["DSP-d1"].width == 20.0 and dp["DSP-d3"].short
    assert "não cabe no espaço de nenhum endereço" in dp["DSP-d3"].note
    html = client.get(f"/optimization/pool?branch_id={br.id}&warehouse_id=none&run=1&fill_limit=100").text
    assert "Direto na estrutura (sem bin)" in html and "DSP-d3" in html and "Sem espaço" in html
    with pytest.raises(ValueError):
        apply_pool(db, ids, prm, results=results)  # incompleto: nada muda
    apply_pool(db, ids, prm, results=results, complete_only=True)
    db.expire_all()
    where = {(si.product_id, si.location_id) for si in db.query(StockItem).filter(StockItem.location_id.in_(ids))}
    assert (prods["d1"].id, dp["DSP-d1"].dst) in where and (prods["d2"].id, dp["DSP-d2"].dst) in where
    assert (prods["d3"].id, locs[("4", "1")]) in where  # o sem espaço ficou onde estava
    assert db.get(StorageLocation, dp["DSP-d2"].dst).is_occupied


def test_product_handling_form_import_and_level_flag(client, db, tmp_path):
    from models import Product, ShelfLevel
    from services.product_importer import PRODUCT_FIELDS, ImportOptions, import_products
    from tests.test_structure_import import _map

    r = client.post("/products/new", data={"sku": "DSF-1", "name": "Fardo", "handling": "direct"}, follow_redirects=False)
    assert r.status_code == 303
    p = db.query(Product).filter_by(sku="DSF-1").one()
    assert p.handling == "direct" and 'value="direct" selected' in client.get(f"/products/{p.id}/edit").text
    text = "SKU;Descricao;Acondicionamento\nDSF-2;A;exige bin\nDSF-3;B;direto na estrutura\nDSF-4;C;\n"
    f = tmp_path / "p.csv"
    f.write_text(text, encoding="utf-8")
    res = import_products(db, f, _map(text.splitlines()[0], PRODUCT_FIELDS), ImportOptions())
    assert not res.errors, res.errors
    assert [db.query(Product).filter_by(sku=s).one().handling for s in ("DSF-2", "DSF-3", "DSF-4")] == ["bin", "direct", "any"]
    br, _locs, _p = _site(db, "DSL")
    sl = db.query(ShelfLevel).filter_by(branch_id=br.id, level="3").one()
    page = client.get(f"/levels?branch_id={br.id}&warehouse_id=none").text
    assert f'name="direct_{sl.id}"' in page
    client.post("/levels/save", data={"f_branch_id": str(br.id), "f_warehouse_id": "none",
                                      f"direct_on_{sl.id}": "1", f"direct_{sl.id}": "1"})
    db.expire_all()
    assert db.get(ShelfLevel, sl.id).direct
    client.post("/levels/save", data={"f_branch_id": str(br.id), "f_warehouse_id": "none", f"direct_on_{sl.id}": "1"})
    db.expire_all()
    assert not db.get(ShelfLevel, sl.id).direct
    # espaço dos endereços: fixo (padrão) ou livre
    assert db.get(ShelfLevel, sl.id).direct_space == "fixed" and f'name="dspace_{sl.id}"' in page
    client.post("/levels/save", data={"f_branch_id": str(br.id), "f_warehouse_id": "none", f"dspace_{sl.id}": "free"})
    db.expire_all()
    assert db.get(ShelfLevel, sl.id).direct_space == "free"
    assert 'value="free" selected' in client.get(f"/levels?branch_id={br.id}&warehouse_id=none").text
    client.post("/levels/save", data={"f_branch_id": str(br.id), "f_warehouse_id": "none", f"dspace_{sl.id}": "x"})
    db.expire_all()
    assert db.get(ShelfLevel, sl.id).direct_space == "fixed"


def test_recompose_keeps_the_gap_of_a_direct_level_with_stock(client, db):
    from models import StockItem
    from services.recompose import _Ctx, _bays, _respace

    br, locs, prods = _site(db, "DSR")
    (b,) = _bays(db, br.id, None)
    assert b["direct"] == frozenset({1}) and b["hold"] == {}  # nível 2 direto, ainda vazio
    db.add(StockItem(location_id=locs[("2", "1")], product_id=prods["d1"].id, quantity=Decimal(5)))
    db.commit()
    (b,) = _bays(db, br.id, None)
    assert b["hold"] == {1: 45.0}
    ctx = _Ctx(db)
    vaos = _respace(ctx, b["st"], b["base"], b["content"], b["locked"], None, b["vaos"], b["hold"])
    assert vaos is None or vaos[1] >= 45.0


def test_handling_issues_and_insights(client, db):
    from models import StockItem
    from services import branch_insights
    from services.direct_store import handling_cases

    br, locs, prods = _site(db, "DSI")
    db.add_all([StockItem(location_id=locs[("2", "1")], product_id=prods["bin"].id, quantity=Decimal(3)),
                StockItem(location_id=locs[("1", "1")], product_id=prods["d1"].id, quantity=Decimal(3)),
                StockItem(location_id=locs[("2", "2")], product_id=prods["d2"].id, quantity=Decimal(3))])
    db.commit()
    assert handling_cases(db, br.id, None) == {"bin_on_direct": {prods["bin"].id: [locs[("2", "1")]]},
                                               "direct_off": {prods["d1"].id: [locs[("1", "1")]]}}
    d = branch_insights.build(db, br.id, None)
    txt = " ".join(i["text"] for i in d["insights"])
    assert [r[0].text for r in d["cases"]["bin_on_direct"]["rows"]] == ["DSI-bin"]
    assert [(r[0].text, r[2], r[3]) for r in d["cases"]["direct_off"]["rows"]] == [("DSI-d1", 3.0, 1)]
    assert "exigem bin" in txt and "DSI-d1" in txt
    # mapa: o nível 2 é direto e o endereço com produto solto vira a faixa da frente que ele ocupa
    import json

    from services.layout_service import load_layout

    txt = json.dumps(load_layout(db, br.id, None))
    assert '"direct": true' in txt and '"lane": 1.3' in txt  # 3 un. × 1 L ÷ (50 × 45 cm) ≈ 1,3 cm de frente


def test_address_optimizer_skips_direct_levels_and_direct_only_skus(client, db):
    """Otimização por endereço: endereço de nível direto e endereço só com SKUs "só direto" não recebem bins
    (situação "direto", não aplicável); SKU "só direto" misturado sai do cálculo; o nível direto não é "outro nível"."""
    from models import LocationBin, StockItem, StorageLocation
    from services.bin_optimizer import Params
    from services.optimization_service import apply, run

    br, locs, prods = _site(db, "DSA")
    db.add_all([StockItem(location_id=locs[("2", "1")], product_id=prods["bin"].id, quantity=Decimal(3)),
                StockItem(location_id=locs[("1", "1")], product_id=prods["d1"].id, quantity=Decimal(3)),
                StockItem(location_id=locs[("3", "1")], product_id=prods["d2"].id, quantity=Decimal(3)),
                StockItem(location_id=locs[("3", "1")], product_id=prods["any"].id, quantity=Decimal(60)),
                StockItem(location_id=locs[("4", "1")], product_id=prods["any"].id, quantity=Decimal(90))])
    db.commit()
    ids = [i for i, in db.query(StorageLocation.id).filter_by(branch_id=br.id).all()]
    prm = Params(fill_limit=1.0, objective="min_volume", limit_inventory=False, allow_other_levels=True)
    results, summary, _t = run(db, ids, prm)
    by = {r.id: r for r in results}
    assert len(results) == len(ids) and summary.by_status.get("direto") == 4  # 3 endereços do nível 2 + o d1 sozinho
    r = by[locs[("2", "1")]]
    assert r.status == "direto" and not r.applicable and any("Exigem bin" in n and "DSA-bin" in n for n in r.notes)
    r = by[locs[("1", "1")]]
    assert r.status == "direto" and any("DSA-d1" in n for n in r.notes)
    r = by[locs[("3", "1")]]
    assert r.status != "direto" and any("Fora do cálculo" in n and "DSA-d2" in n for n in r.notes)
    level2 = {(k[4] if k else None) for rr in results for k in (rr.placement or {})}
    assert "2" not in level2  # o nível direto não recebe bins de outros endereços
    apply(db, ids, prm, results=results)
    assert not db.query(LocationBin).filter(LocationBin.location_id.in_([locs[("2", p)] for p in "123"])).count()


def test_layout_3d_draws_direct_content_in_the_slot_of_its_address(client, db):
    """Planta 3D: nível direto com 4 endereços (frente 100 → 25 cm cada). Só o 3º tem saldo: o bloco começa a 50 cm
    da lateral e não passa dos 25 cm do espaço dele, mesmo com volume para mais."""
    from models import Branch, Product, ShelfLevel, StockItem, StorageLocation, StructureType
    from services.branch_layout import auto_layout, build, clean, layout_3d, scope_bays
    from services.structure_service import apply_structure

    br = Branch(code="DSQ", name="DSQ")
    st = StructureType(code="DSQ-E", name="E", width=Decimal(100), depth=Decimal(40), height=Decimal(60), levels=1,
                       level_height=Decimal(50), first_level_cm=Decimal(0), level_heights=[50])
    p = Product(sku="DSQ-P", name="p", height=Decimal(10), width=Decimal(10), length=Decimal(10))
    db.add_all([br, st, p])
    db.flush()
    locs = [StorageLocation(branch_id=br.id, aisle="A", bay="01", level="1", position=str(i), compartment="",
                            address=f"DSQ-A-01-1-{i}") for i in range(1, 5)]
    db.add_all(locs)
    db.flush()
    apply_structure(db, [(br.id, None, "A", "01")], st)
    for sl in db.query(ShelfLevel).filter_by(branch_id=br.id):
        sl.direct = True
    db.add(StockItem(location_id=locs[2].id, product_id=p.id, quantity=Decimal(100)))  # 100 L: 50 cm de faixa
    db.commit()
    bays = scope_bays(db, br.id, None)
    raw = layout_3d(db, build(clean(auto_layout(bays)), bays, with_net=True), br.id, None)
    boxes = [b for b in raw["bins"] if b[9] == "DSQ-A-01-1-3"]
    assert len(boxes) == 1 and not [b for b in raw["bins"] if b[9] != "DSQ-A-01-1-3"]
    mod = raw["modules"][boxes[0][8]]
    assert mod["fx"] and boxes[0][0] - mod["x"] == pytest.approx(50) and boxes[0][3] == pytest.approx(25)


def _pool_site(db, code: str, space: str):
    from models import ShelfLevel, StockItem

    br, locs, prods = _site(db, code)
    db.query(ShelfLevel).filter_by(branch_id=br.id, level="2").one().direct_space = space
    db.add_all([StockItem(location_id=locs[("1", "1")], product_id=prods["d1"].id, quantity=Decimal(40)),
                StockItem(location_id=locs[("3", "1")], product_id=prods["d2"].id, quantity=Decimal(60)),
                StockItem(location_id=locs[("4", "1")], product_id=prods["d3"].id, quantity=Decimal(100)),
                StockItem(location_id=locs[("2", "3")], product_id=prods["any"].id, quantity=Decimal(10))])
    db.commit()
    return br, locs, prods


def test_pool_free_space_level_uses_lanes_of_any_width(client, db):
    """Nível direto com espaço livre: cada SKU ocupa a faixa de que precisa e as faixas somam no máximo a frente (100).
    "any" (10 cm) fica; d3 (50 cm) e d2 (30 cm) entram — no espaço fixo, de 33,3 cm, o d3 não caberia; d1 fica sem
    endereço livre."""
    from models import StorageLocation
    from services.pool_optimizer import PoolParams
    from services.pool_service import _run_pool

    br, _locs, _p = _pool_site(db, "DSV", "free")
    ids = [i for i, in db.query(StorageLocation.id).filter_by(branch_id=br.id)]
    results, _l, _t, _n = _run_pool(db, ids, PoolParams(fill_limit=1.0))
    dp = {p.sku: p for r in results for p in (r.direct or [])}
    assert dp["DSV-any"].status == "keep" and dp["DSV-d3"].width == 50.0 and dp["DSV-d2"].width == 30.0
    assert sum(p.width for p in dp.values() if not p.short) <= 100.0 and dp["DSV-d3"].level_width == 100.0
    assert dp["DSV-d1"].short and "sem espaço livre" in dp["DSV-d1"].note


def test_fixed_space_counts_every_address_of_the_level_even_out_of_scope(db):
    """Espaço fixo com escopo parcial (só 1 dos 3 endereços do nível): o espaço continua 100 ÷ 3."""
    from services.direct_store import direct_levels

    br, locs, _p = _site(db, "DSW")
    lvs = direct_levels(db, br.id, None, {locs[("2", "1")]})[0]
    (lv,) = lvs
    assert len(lv.locs) == 1 and lv.n_locs == 3 and lv.slot == pytest.approx(100 / 3) and not lv.free


def test_layout_3d_free_space_puts_blocks_side_by_side(client, db):
    """Planta 3D, espaço livre: só o 3º endereço tem saldo e o bloco começa na lateral, com a largura que ocupa."""
    from models import Branch, Product, ShelfLevel, StockItem, StorageLocation, StructureType
    from services.branch_layout import auto_layout, build, clean, layout_3d, scope_bays
    from services.structure_service import apply_structure

    br = Branch(code="DSY", name="DSY")
    st = StructureType(code="DSY-E", name="E", width=Decimal(100), depth=Decimal(40), height=Decimal(60), levels=1,
                       level_height=Decimal(50), first_level_cm=Decimal(0), level_heights=[50])
    p = Product(sku="DSY-P", name="p", height=Decimal(10), width=Decimal(10), length=Decimal(10))
    db.add_all([br, st, p])
    db.flush()
    locs = [StorageLocation(branch_id=br.id, aisle="A", bay="01", level="1", position=str(i), compartment="",
                            address=f"DSY-A-01-1-{i}") for i in range(1, 5)]
    db.add_all(locs)
    db.flush()
    apply_structure(db, [(br.id, None, "A", "01")], st)
    for sl in db.query(ShelfLevel).filter_by(branch_id=br.id):
        sl.direct, sl.direct_space = True, "free"
    db.add(StockItem(location_id=locs[2].id, product_id=p.id, quantity=Decimal(100)))  # 5 de altura × 4 de fundo = 20 por coluna: 5 colunas = 50 cm
    db.commit()
    bays = scope_bays(db, br.id, None)
    raw = layout_3d(db, build(clean(auto_layout(bays)), bays, with_net=True), br.id, None)
    (box,) = [b for b in raw["bins"] if b[9] == "DSY-A-01-1-3"]
    mod = raw["modules"][box[8]]
    assert mod["fx"] and box[0] - mod["x"] == pytest.approx(0) and box[3] == 50.0


def test_pool_rehomes_the_zeroed_item_of_a_direct_address(client, db):
    """O endereço direto que é o padrão de um item sem saldo é usado, e o item vai para outro endereço direto livre."""
    from models import StockItem, StockPolicy
    from services.pool_optimizer import PoolParams
    from services.pool_service import apply_pool, run_pool

    br, locs, prods = _site(db, "DSZ")
    db.add_all([StockItem(location_id=locs[("3", "1")], product_id=prods["d2"].id, quantity=Decimal(60)),
                StockPolicy(branch_id=br.id, product_id=prods["d1"].id, default_location_id=locs[("2", "1")])])
    db.commit()
    prm = PoolParams(fill_limit=1.0)
    results = run_pool(db, list(locs.values()), prm)[0]
    assert [dp.dst for r in results for dp in r.direct] == [locs[("2", "1")]]
    assert [(x.sku, x.takers, x.dst_loc) for x in results[0].rehomed] == [("DSZ-d1", ["DSZ-d2"], locs[("2", "2")])]
    apply_pool(db, list(locs.values()), prm, results=results)
    db.expire_all()
    pol = db.query(StockPolicy).filter_by(product_id=prods["d1"].id).one()
    assert pol.default_location_id == locs[("2", "2")] and results[0].rehomed[0].done
