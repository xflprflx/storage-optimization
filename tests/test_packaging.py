"""Unitização: caixa do produto e palete fechado — capacidade por tipo de bin (Armazena em), sugestões pelas medidas,
cadastros (produto, modelos de embalagem, tipo de bin) e importações."""
from decimal import Decimal

from services.bin_optimizer import BinSpec, Pack, Params, ProductUnit, _cap_units, at_vao, capacity

PRM = Params(fill_limit=1.0)
CASE = Pack(12, 20, 30, 20, 7.0)  # 12 un. numa caixa 20 (alt.) × 30 × 20
UNIT = ProductUnit("P", 0, 10, 10, 10, 0.5, CASE)


def test_capacity_by_store_mode():
    units = BinSpec(1, "U", 40, 40, 40)
    cases = BinSpec(2, "C", 40, 40, 40, store_as="cases")
    both = BinSpec(3, "B", 40, 40, 40, store_as="both")
    n_units = _cap_units(UNIT, units, PRM)
    n_cases = _cap_units(ProductUnit("", 0, 20, 30, 20, 7.0), cases, PRM)
    assert capacity(UNIT, units, PRM) == n_units == 64
    assert capacity(UNIT, cases, PRM) == n_cases * 12 and n_cases == 4  # caixas inteiras
    # caixas inteiras + peças soltas no espaço que sobra (40 cm de lado: 4 caixas e uma faixa de 10 cm = 16 peças)
    assert capacity(UNIT, both, PRM) == n_cases * 12 + 16
    no_case = ProductUnit("Q", 0, 10, 10, 10, 0.5)
    assert capacity(no_case, cases, PRM) == n_units  # sem caixa cadastrada: unidades
    only_case = ProductUnit("P", 0, 10, 10, 10, 0.5, Pack(12, 20, 30, 20, 7.0, pref="cases"))
    assert capacity(only_case, units, PRM) == 0  # "sempre na caixa": não vai para bin de unidades
    loose = ProductUnit("P", 0, 10, 10, 10, 0.5, Pack(12, 20, 30, 20, 7.0, pref="units"))
    assert capacity(loose, both, PRM) == n_units


def test_closed_pallet_uses_layers_that_fit_the_level():
    pal = BinSpec(9, "PAL", 15, 100, 120, max_weight=1000, open_top=True, store_as="pallet")
    unit = ProductUnit("P", 0, 10, 10, 10, 0.5, Pack(12, 20, 30, 20, 7.0, layer=10, layers=8))
    assert capacity(unit, at_vao({9: pal}, 150)[9], PRM) == 10 * 7 * 12  # 150 cm úteis: 7 camadas de 20 cm
    assert capacity(unit, at_vao({9: pal}, 300)[9], PRM) == 10 * 8 * 12  # todas as 8 camadas
    heavy = ProductUnit("P", 0, 10, 10, 10, 0.5, Pack(12, 20, 30, 20, 20.0, layer=10, layers=8))
    assert capacity(heavy, at_vao({9: pal}, 300)[9], PRM) == 50 * 12  # 1000 kg ÷ 20 kg = 50 caixas


def test_choice_default_first_then_alternatives_and_pallet_configs():
    """Embalagem padrão primeiro; as outras só onde a padrão não serve (embalagens diferentes por bin). No palete,
    a paletização cadastrada para aquele palete que mais guarda; sem paletização, calculada."""
    from services.bin_optimizer import choose

    big = Pack(48, 45, 33, 43, 30.0, name="Master", pallets={9: [(4, 3), (4, 5)]})
    small = BinSpec(3, "B", 40, 40, 40, store_as="both")
    pal = BinSpec(9, "PAL", 15, 100, 120, max_weight=1000, open_top=True, store_as="pallet")
    other_pal = BinSpec(8, "PAL2", 15, 100, 120, max_weight=1000, open_top=True, store_as="pallet")
    only_big = ProductUnit("P", 0, 10, 10, 10, 0.5, big)
    assert choose(only_big, small).how == "units"  # master não cabe e não há alternativa: unidades soltas
    mixed = ProductUnit("P", 0, 10, 10, 10, 0.5, big, (CASE,))
    ch = choose(mixed, small)
    assert ch.how == "cases" and ch.pack is CASE  # a caixa entra onde o master não cabe
    ch = choose(mixed, at_vao({9: pal}, 300)[9])
    assert (ch.pack is big, ch.layer, ch.layers) == (True, 4, 5)  # a paletização mais alta que cabe
    ch = choose(mixed, at_vao({9: pal}, 120)[9])
    assert capacity(mixed, at_vao({9: pal}, 120)[9], PRM) == 4 * 2 * 48  # 120 cm úteis: 2 camadas de 45 cm
    assert choose(mixed, other_pal).layer is None  # sem paletização para este palete: calculada
    from dataclasses import replace

    no_pal = ProductUnit("P", 0, 10, 10, 10, 0.5, replace(big, no_pallet=True))
    assert choose(no_pal, pal).how == "units"  # unitização "só caixas"


def test_suggestions_hierarchy_and_checks():
    from types import SimpleNamespace

    from services.packaging import _K, check, fill, fit_in_case, suggest_pallet

    assert fit_in_case((10, 10, 10), None, (20, 30, 20)) == 12
    pallet = SimpleNamespace(code="PAL", width=Decimal(100), length=Decimal(120), over_cm=None, max_weight=Decimal(1000))
    layer, layers = suggest_pallet((20, 30, 20), 7.0, pallet)
    assert layer == 20 and layers == 7  # 100 × 120 com caixas 30 × 20 = 20 por camada; 150 cm ÷ 20 cm = 7 camadas
    prod = SimpleNamespace(height=10, width=10, length=10, weight=0.5)
    disp = _K(name="Display", inner_qty=None, model=None, height=20, width=30, length=20, weight=None)
    fill(disp, prod)
    assert disp.inner_qty == 12 and disp.units() == 12
    case = _K(name="Caixa", inner=disp, inner_qty=None, model=None, height=40, width=60, length=20, weight=None)
    case.pallets = [SimpleNamespace(pallet_type_id=1, pallet_type=pallet, layer=None, layers=None)]
    fill(case, prod)
    assert case.inner_qty == 4 and case.units() == 48  # 4 displays de 12
    assert (case.pallets[0].layer, case.pallets[0].layers) == (10, 3)  # base 60 × 20: 10 por camada; 150 cm ÷ 40 cm
    bad = _K(name="Caixa", inner_qty=20, model=None, height=20, width=30, length=20, weight=None)
    bad.pallets = [SimpleNamespace(pallet_type_id=1, pallet_type=pallet, layer=25, layers=None)]
    txt = " ".join(check(bad, prod))
    assert "20 não cabem" in txt and "cabem até 12" in txt and "até 20" in txt


def test_unitization_switch_branch_run_and_sku(db):
    """Filial desligada (padrão) ignora as embalagens; a rodada pode escolher outro modo (simulação); SKU "nunca" fica
    em unidades; a embalagem só vale nas filiais em que está habilitada."""
    from models import BinType, Branch, LocationBin, PackagingModel, Product, ProductPackaging, StockItem, StorageLocation
    from services.optimization_service import run

    br = Branch(code="PKE", name="Caixas")
    bu = BinType(code="PKE-U", name="U", height=Decimal(40), width=Decimal(40), length=Decimal(40))
    bc = BinType(code="PKE-C", name="C", height=Decimal(40), width=Decimal(40), length=Decimal(40), store_as="cases")
    m = PackagingModel(code="PKE-CX", name="Caixa", height=Decimal(20), width=Decimal(30), length=Decimal(20))
    pr = Product(sku="PKE-P", name="P", height=Decimal(10), width=Decimal(10), length=Decimal(10), weight=Decimal("0.5"))
    k = ProductPackaging(model=m, name="PKE-CX", inner_qty=12)
    pr.packagings.append(k)
    db.add_all([br, bu, bc, m, pr])
    db.flush()
    loc = StorageLocation(branch_id=br.id, aisle="K", bay="01", level="1", position="1", compartment="", address="K-01-1-1")
    db.add(loc)
    db.flush()
    db.add(LocationBin(location_id=loc.id, bin_type_id=bu.id, quantity=1))
    db.add(StockItem(product_id=pr.id, location_id=loc.id, quantity=Decimal(60)))
    db.commit()
    base = dict(fill_limit=1.0, objective="min_bins", respect_levels=False, allowed_types={bc.id})
    got = lambda r: (r[0].suggested if r[0].applicable else r[0].current)  # noqa: E731
    br.unitization = "full"
    db.commit()
    assert got(run(db, [loc.id], Params(**base))[0]) == {bc.id: 1}  # embalagem não habilitada na filial: unidades
    k.branches.append(br)
    db.commit()
    assert got(run(db, [loc.id], Params(**base))[0]) == {bc.id: 2}  # caixas de 12: 4 por bin = 48 → 2 bins
    assert got(run(db, [loc.id], Params(**base, unitization="off"))[0]) == {bc.id: 1}  # a rodada restringe
    br.unitization = "off"
    db.commit()
    assert got(run(db, [loc.id], Params(**base))[0]) == {bc.id: 1}  # filial desligada
    assert got(run(db, [loc.id], Params(**base, unitization="full"))[0]) == {bc.id: 2}  # a rodada simula com caixas
    br.unitization = "full"
    pr.unitization = "never"
    db.commit()
    assert got(run(db, [loc.id], Params(**base))[0]) == {bc.id: 1}  # SKU nunca


def test_screens_product_packagings_branch_and_models(client, db):
    from models import BinType, Branch, PackagingModel, Product, ProductPackaging

    for code, h, w, ln in (("PK-CX40", "20", "30", "20"), ("PK-MST", "40", "60", "40")):
        r = client.post("/packaging-models/new", data={"code": code, "name": code, "height": h, "width": w,
                                                         "length": ln, "tare": "0,5"}, follow_redirects=False)
        assert r.status_code == 303
    m = db.query(PackagingModel).filter_by(code="PK-CX40").one()
    mm = db.query(PackagingModel).filter_by(code="PK-MST").one()
    r = client.post("/bin-types/new", data={"code": "PK-PAL", "name": "Palete", "height": "15", "width": "100",
                                             "length": "120", "max_weight": "1000", "store_as": "pallet", "open_top": "1"},
                    follow_redirects=False)
    assert r.status_code == 303
    pal = db.query(BinType).filter_by(code="PK-PAL").one()
    r = client.post("/branches/new", data={"code": "PKB", "name": "Filial", "unitization": "cases"}, follow_redirects=False)
    assert r.status_code == 303
    fb = db.query(Branch).filter_by(code="PKB").one()
    assert fb.unitization == "cases"
    r = client.post("/products/new", data={"sku": "PK-SKU", "name": "Produto", "height": "10", "width": "10",
                                           "length": "10", "weight": "0,5", "store_pref": "auto",
                                           "unitization": "branch", "mixed_packs": "1"}, follow_redirects=False)
    assert r.status_code == 303
    p = db.query(Product).filter_by(sku="PK-SKU").one()
    assert p.mixed_packs and p.unitization == "branch"
    base = f"/products/{p.id}/packagings"
    assert "Nenhuma embalagem" in client.get(base).text
    assert f'value="{fb.id}" id="br{fb.id}" checked' in client.get(base + "/new").text  # filial com unitização: marcada
    calc = client.post(base + "/calc", data={"model_id": str(m.id), "pal_idx": "n0", "pal_type_n0": str(pal.id)}).json()
    assert calc["inner_qty"] == 12 and calc["pallets"]["n0"] == [20, 7]
    # salvar sem quantidade nem paletização: calculadas pelas medidas do modelo; habilitada na filial PKB
    r = client.post(base + "/new", data={"model_id": str(m.id), "pal_idx": "n0", "sort": "1",
                                         "pal_type_n0": str(pal.id), "branch_ids": str(fb.id)}, follow_redirects=False)
    assert r.status_code == 303
    cx = db.query(ProductPackaging).filter_by(product_id=p.id, model_id=m.id).one()
    db.refresh(cx)
    assert cx.branch_ids == {fb.id} and cx.inner_qty == 12 and (cx.pallets[0].layer, cx.pallets[0].layers) == (20, 7)
    assert client.post(base + "/new", data={"model_id": str(m.id)}).status_code == 422  # o mesmo modelo de novo
    r = client.post(base + "/new", data={"model_id": str(mm.id), "inner_id": str(cx.id), "inner_qty": "4", "sort": "2"},
                    follow_redirects=False)  # master sem filial habilitada
    assert r.status_code == 303
    db.expire_all()
    ms = db.query(ProductPackaging).filter_by(product_id=p.id, model_id=mm.id).one()
    assert not ms.branches and ms.units() == 48
    page = client.get(base).text
    assert "PK-MST" in page and "48" in page and "nenhuma (não entra na otimização)" in page
    from services.packaging import product_packs

    db.expire_all()
    prod = db.get(Product, p.id)
    pk, alts = product_packs(prod, "full", fb.id)
    assert pk.qty == 12 and alts == ()  # só a caixa (habilitada na filial) vai para o otimizador
    assert product_packs(prod, "full", fb.id + 999) == (None, ())  # outra filial: nenhuma habilitada
    # a caixa está dentro do master: não pode ser excluída; o modelo em uso também não
    client.post(f"{base}/{cx.id}/delete")
    assert db.query(ProductPackaging).filter_by(id=cx.id).count() == 1
    client.post(f"/packaging-models/{m.id}/delete")
    assert db.query(PackagingModel).filter_by(id=m.id).count() == 1
    assert "PK-MST" in client.get(f"/products/{p.id}").text


def test_imports(db, tmp_path):
    from models import BinType, Branch, PackagingModel, Product
    from services.master_importer import MASTER_KINDS, MasterOptions
    from services.product_importer import PRODUCT_FIELDS, ImportOptions, import_products
    from tests.test_structure_import import _map

    text = "Codigo;Nome;Altura (cm);Largura (cm);Comprimento (cm);Armazena em\nPKI-CX;Caixa;40;40;40;ambos\nPKI-PAL;Palete;15;100;120;palete\n"
    p = tmp_path / "b.csv"
    p.write_text(text, encoding="utf-8")
    k = MASTER_KINDS["bin_types"]
    res = k["run"](db, p, _map(text.splitlines()[0], k["fields"]), MasterOptions())
    assert not res.errors
    assert {b.code: b.store_as for b in db.query(BinType).filter(BinType.code.like("PKI-%"))} == {"PKI-CX": "both", "PKI-PAL": "pallet"}
    for code, h, w, ln in (("PKI-M", 20, 30, 20), ("PKI-D", 10, 30, 20), ("PKI-MS", 20, 60, 40)):
        db.add(PackagingModel(code=code, name=code, height=Decimal(h), width=Decimal(w), length=Decimal(ln)))
    if not db.query(Branch).filter_by(code="PKI").count():
        db.add(Branch(code="PKI", name="Filial PKI"))
    db.commit()
    # colunas do produto = a embalagem do modelo informado (ou de um modelo criado pelas medidas da caixa)
    text = ("SKU;Descricao;Altura;Largura;Comprimento;Peso;Unidades por caixa;Modelo de embalagem;Altura da caixa;"
            "Largura da caixa;Comprimento da caixa;Palete;Caixas por camada;Camadas;Unitizacao do SKU\n"
            "PKI-1;A;10;10;10;0,5;;PKI-M;;;;PKI-PAL;;;\nPKI-2;B;10;10;10;0,5;30;PKI-M;;;;;;;nunca\n"
            "PKI-3;C;10;10;10;0,5;8;;20;40;20;;;;\n")
    p2 = tmp_path / "p.csv"
    p2.write_text(text, encoding="utf-8")
    r = import_products(db, p2, _map(text.splitlines()[0], PRODUCT_FIELDS), ImportOptions())
    a, b, c = (db.query(Product).filter_by(sku=s).one() for s in ("PKI-1", "PKI-2", "PKI-3"))
    ka, kb, kc = a.packagings[0], b.packagings[0], c.packagings[0]
    assert ka.model.code == "PKI-M" and ka.inner_qty == 12 and (ka.pallets[0].layer, ka.pallets[0].layers) == (20, 7)
    assert {x.code for x in ka.branches} >= {"PKI"}  # nova: habilitada em todas as filiais
    assert kb.inner_qty == 30 and b.unitization == "never" and any("não cabem" in w for _l, w in r.warnings)
    assert kc.model.code == "EMB-20X40X20" and kc.inner_qty == 8  # modelo criado pelas medidas da caixa
    # importação de embalagens: hierarquia por modelo, filiais habilitadas e dois paletes para a mesma embalagem
    text = ("SKU;Modelo de embalagem;Quantidade;Feita de;Filiais habilitadas;Palete;Caixas por camada;Camadas\n"
            "PKI-1;PKI-D;6;;nenhuma;;;\nPKI-1;PKI-MS;4;PKI-D;PKI;PKI-PAL;5;3\n"
            "PKI-1;PKI-MS;4;PKI-D;PKI;PKI-PAL;5;6\nPKI-1;PKI-M;2;NAO-EXISTE;;;;\n")
    p3 = tmp_path / "k.csv"
    p3.write_text(text, encoding="utf-8")
    kk = MASTER_KINDS["packagings"]
    res = kk["run"](db, p3, _map(text.splitlines()[0], kk["fields"]), MasterOptions())
    assert len(res.errors) == 1 and "não encontrada" in res.errors[0][1]
    db.expire_all()
    a = db.query(Product).filter_by(sku="PKI-1").one()
    by = {x.model.code: x for x in a.packagings}
    assert not by["PKI-D"].branches and [b.code for b in by["PKI-MS"].branches] == ["PKI"]
    assert by["PKI-MS"].units() == 24 and sorted(pp.layers for pp in by["PKI-MS"].pallets) == [3, 6]
    assert len(a.packagings) == 3  # PKI-M (das colunas), PKI-D e PKI-MS


def test_migration_of_product_cases(db):
    """Migração: a caixa e o palete gravados no produto pela versão anterior viram uma embalagem do produto, com um
    modelo criado pelas medidas da caixa, habilitada em todas as filiais."""
    from sqlalchemy import text

    from sqlalchemy import inspect

    from database import _migrate_product_cases, engine
    from models import Branch, PackagingModel, Product, ProductPackaging

    pr = Product(sku="PKM-1", name="M", height=Decimal(10), width=Decimal(10), length=Decimal(10))
    db.add(pr)
    if not db.query(Branch).filter_by(code="PKM").count():
        db.add(Branch(code="PKM", name="M"))
    db.commit()
    with engine.begin() as conn:
        cols = {c["name"] for c in inspect(conn).get_columns("products")}
        if "case_qty" not in cols:
            conn.execute(text("ALTER TABLE products ADD COLUMN case_qty INTEGER"))
            for c in ("case_model_id", "case_height", "case_width", "case_length", "case_weight", "pallet_type_id",
                      "pallet_layer", "pallet_layers"):
                if c not in cols:
                    conn.execute(text(f"ALTER TABLE products ADD COLUMN {c} BIGINT"))
        conn.execute(text("UPDATE products SET case_qty = 6, case_model_id = NULL, case_height = 210000, "
                          "case_width = 310000, case_length = 410000 WHERE sku = 'PKM-1'"))
        _migrate_product_cases(conn)
    db.expire_all()
    k = db.query(ProductPackaging).filter_by(product_id=pr.id).one()
    m = k.model  # modelo pelas medidas da caixa: o já cadastrado com essas medidas ou um novo "EMB-21X31X41"
    assert (k.inner_qty, float(m.height), float(m.width), float(m.length)) == (6, 21.0, 31.0, 41.0)
    assert m.code == "EMB-21X31X41" or db.query(PackagingModel).filter_by(code="EMB-21X31X41").count() == 0
    assert db.query(Branch).count() == len(k.branches)


def test_project_sheet_and_examples_bring_packaging(db, tmp_path):
    """A planilha do projeto (exemplo CD paletes + picking) traz Embalagens, Armazena em e as colunas de embalagem
    dos SKUs: a importação cadastra os modelos e a demanda do projeto usa caixa e palete."""
    from models import BinType, PackagingModel
    from services.site_examples import BY_SLUG, write_workbook
    from services.site_import import import_file, template_xlsx
    from services.site_service import load_uploaded_demand, merged

    path = write_workbook(BY_SLUG["cd-paletes-picking"], tmp_path / "ex.xlsx")
    cfg, msgs, errs = import_file(db, path, merged(None))
    assert not [e for e in errs if not e.startswith("Pedidos")], errs  # pedidos: sem a conversão (outro teste)
    assert db.query(PackagingModel).filter_by(code="CX-P").one().height == 15
    assert db.query(BinType).filter_by(code="PALETE").one().store_as == "pallet"
    assert db.query(BinType).filter_by(code="BIN-8").one().store_as == "both"
    assert any("Embalagem:" in m for m in msgs)
    assert cfg["demand"]["unitization"] == "full"  # linha Unitização da aba Imóvel
    items = {it["sku"]: it for it in cfg["items"]}
    cim = next(it for it in items.values() if it["name"].startswith("Cimento"))
    assert (cim["case_qty"], cim["pallet"], cim["pallet_layer"], cim["pallet_layers"]) == (1, "PALETE", 2, 10)
    boxed = next(it for it in items.values() if it.get("case_model"))
    demands, _notes = load_uploaded_demand(db, cfg["items"], cfg["demand"])
    by = {d.sku: d for d in demands}
    pal = db.query(BinType).filter_by(code="PALETE").one()
    assert by[cim["sku"]].unit.pack.pallets[pal.id] == [(2, 10)]
    assert by[boxed["sku"]].unit.pack.qty == boxed["case_qty"] and by[boxed["sku"]].unit.pack.h
    # sem unidades por caixa: calculadas pelas medidas da caixa
    it = {"sku": "PKX-1", "h": 10, "w": 10, "l": 10, "wt": 0.5, "stock": 30, "case_model": "CX-P"}
    d, notes = load_uploaded_demand(db, [it], {"basis": "stock", "unitization": "off"})
    assert d[0].unit.pack is None  # projeto com a unitização desligada: unidades soltas
    d, notes = load_uploaded_demand(db, [it], {"basis": "stock", "unitization": "full"})
    assert d[0].unit.pack.qty == 1 * 2 * 3 and any("calculadas" in n for n in notes)
    # o modelo da planilha traz as colunas novas
    from io import BytesIO

    from openpyxl import load_workbook

    wb = load_workbook(BytesIO(template_xlsx(db, cfg)), read_only=True)
    assert "Embalagens" in wb.sheetnames
    head = next(wb["SKUs"].iter_rows(values_only=True))
    assert "Unidades por caixa" in head and "Camadas" in head


def test_unitization_example_sku_packagings(db, tmp_path):
    """Exemplo de unitização: a aba Embalagens dos SKUs vira a lista de embalagens de cada SKU no projeto (hierarquia,
    habilitada ou não, várias paletizações); SKU "nunca" e embalagem não habilitada ficam em unidades."""
    from models import BinType
    from services.site_examples import BY_SLUG, write_workbook
    from services.site_import import import_file
    from services.site_service import load_uploaded_demand, merged

    cfg, msgs, errs = import_file(db, write_workbook(BY_SLUG["unitizacao"], tmp_path / "u.xlsx"), merged(None))
    assert not [e for e in errs if not e.startswith("Pedidos")], errs  # pedidos: saídas negativas (opção de valor absoluto)
    assert cfg["demand"]["unitization"] == "full" and len(cfg["sku_packs"]) == 11
    assert any("SACO-50" in m and "cabem até 3" in m for m in msgs)  # lastro maior que a base: aviso
    d = {x.sku: x.unit for x in load_uploaded_demand(db, cfg["items"], cfg["demand"], cfg["sku_packs"])[0]}
    pal = db.query(BinType).filter_by(code="PALETE").one()
    p1 = d["UN0001"]
    assert p1.pack.qty == 96 and p1.alts == ()  # só o master (4 caixas de 4 displays de 6) habilitado
    assert sorted(p1.pack.pallets[pal.id]) == [(6, 2), (6, 4)]  # palete baixo e alto
    assert d["UN0012"].pack.qty == 4 and [a.qty for a in d["UN0012"].alts] == [24]  # master = 6 caixas (do modelo)
    assert d["UN0002"].pack.qty == 12 and d["UN0002"].alts == ()  # sem embalagens diferentes por bin
    assert d["UN0005"].pack is None  # SKU "nunca"
    assert d["UN0009"].pack is None  # embalagem não habilitada
    assert d["UN0010"].pack.qty and d["UN0010"].pack.qty > 1  # quantidade calculada pelas medidas
    assert d["UN0006"].pack.pref == "cases" and d["UN0007"].pack.pref == "units"


def test_bulk_apply_skus_then_level_above_and_calc_weight(client, db):
    """Lote: marcar SKUs e aplicar a caixa (quantidade calculada por SKU); marcar as caixas e aplicar o master por
    cima; o Calcular devolve o peso da embalagem cheia."""
    from models import BinType, Branch, PackagingModel, Product, ProductPackaging

    br = db.query(Branch).filter_by(code="PKL").first() or Branch(code="PKL", name="Lote", unitization="full")
    cx = PackagingModel(code="PKL-CX", name="Caixa", height=Decimal(20), width=Decimal(30), length=Decimal(20),
                        tare=Decimal("0.5"))
    ms = PackagingModel(code="PKL-MS", name="Master", height=Decimal(40), width=Decimal(60), length=Decimal(40))
    pal = BinType(code="PKL-PAL", name="Palete", height=Decimal(15), width=Decimal(100), length=Decimal(120),
                  max_weight=Decimal(1000), store_as="pallet", open_top=True)
    a = Product(sku="PKL-A", name="A", height=Decimal(10), width=Decimal(10), length=Decimal(10), weight=Decimal("0.5"))
    b = Product(sku="PKL-B", name="B", height=Decimal(5), width=Decimal(10), length=Decimal(10), weight=Decimal("0.2"))
    db.add_all([br, cx, ms, pal, a, b])
    db.commit()
    page = client.post("/packagings/apply", data={"ids": [str(a.id), str(b.id)], "back": "/products"})
    assert page.status_code == 200 and "2 SKU(s)" in page.text
    r = client.post("/packagings/apply/confirm", data={
        "mode": "skus", "ids": f"{a.id},{b.id}", "model_id": str(cx.id), "branch_ids": str(br.id),
        "pal_idx": "n0", "pal_type_n0": str(pal.id), "back": "/products"}, follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    ka = next(k for k in db.get(Product, a.id).packagings if k.model_id == cx.id)
    kb = next(k for k in db.get(Product, b.id).packagings if k.model_id == cx.id)
    assert (ka.inner_qty, kb.inner_qty) == (12, 24)  # calculadas pelas medidas de cada SKU
    assert [x.code for x in ka.branches] == ["PKL"] and (ka.pallets[0].layer, ka.pallets[0].layers) == (20, 7)
    assert "PKL-A" in client.get(f"/packagings?model={cx.id}").text
    # nível acima: marcar as caixas e aplicar o master (quantidade calculada: 4 caixas 20 × 30 × 20 no 40 × 60 × 40)
    page = client.post("/packagings/apply", data={"mode": "level", "ids": [str(ka.id), str(kb.id)]})
    assert page.status_code == 200 and "PKL-CX: 2" in page.text
    r = client.post("/packagings/apply/confirm", data={"mode": "level", "ids": f"{ka.id},{kb.id}",
                                                      "model_id": str(ms.id), "branch_ids": str(br.id)},
                    follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    ma = next(k for k in db.get(Product, a.id).packagings if k.model_id == ms.id)
    assert ma.inner.model_id == cx.id and ma.inner_qty == 8 and ma.units() == 96
    # remover: a caixa de B está dentro do master de B (não marcado) e fica; a de A sai junto com o master de A
    ka_id, kb_id, ma_id = ka.id, kb.id, ma.id
    mb_id = next(k.id for k in db.get(Product, b.id).packagings if k.model_id == ms.id)
    r = client.post("/packagings/delete", data={"ids": [str(ka_id), str(ma_id), str(kb_id)]}, follow_redirects=False)
    assert "mantida" in r.headers["location"]
    db.expire_all()
    assert db.query(ProductPackaging).filter(ProductPackaging.id.in_([ka_id, ma_id])).count() == 0
    assert db.query(ProductPackaging).filter(ProductPackaging.id.in_([kb_id, mb_id])).count() == 2
    # Calcular: o peso da embalagem cheia = 24 × 0,2 + tara 0,5
    calc = client.post(f"/products/{b.id}/packagings/calc", data={"model_id": str(cx.id), "inner_qty": "24"}).json()
    assert calc["weight"] == 5.3


def test_model_hierarchy_imports_and_3d(client, db, tmp_path):
    """Hierarquia no modelo (independe dos produtos): aplicar o master cria a caixa no SKU; importação de modelos e de
    filiais com unitização; o 3D do exemplo traz como cada bin guarda e as caixas dos paletes."""
    from models import Branch, PackagingModel, Product, SiteProject
    from services.master_importer import MASTER_KINDS, MasterOptions
    from tests.test_structure_import import _map

    text = ("Codigo;Nome;Altura (cm);Largura (cm);Comprimento (cm);Tara (kg);Contem;Quantidade\n"
            "PKH-CX;Caixa;20;30;20;0,5;;\nPKH-MS;Master;40;60;40;1;PKH-CX;\n")
    p = tmp_path / "m.csv"
    p.write_text(text, encoding="utf-8")
    k = MASTER_KINDS["packaging_models"]
    res = k["run"](db, p, _map(text.splitlines()[0], k["fields"]), MasterOptions())
    assert not res.errors, res.errors
    ms = db.query(PackagingModel).filter_by(code="PKH-MS").one()
    assert [(c.inner_model.code, c.qty) for c in ms.contents] == [("PKH-CX", 8)]  # vazia: quantas cabem
    text = "Codigo;Nome;Unitizacao\nPKH;Filial H;caixas e paletes\n"
    p = tmp_path / "b.csv"
    p.write_text(text, encoding="utf-8")
    k = MASTER_KINDS["branches"]
    assert not k["run"](db, p, _map(text.splitlines()[0], k["fields"]), MasterOptions()).errors
    br = db.query(Branch).filter_by(code="PKH").one()
    assert br.unitization == "full"
    pr = Product(sku="PKH-1", name="H", height=Decimal(10), width=Decimal(10), length=Decimal(10), weight=Decimal("0.5"))
    db.add(pr)
    db.commit()
    r = client.post("/packagings/apply/confirm", data={"mode": "skus", "ids": str(pr.id), "model_id": str(ms.id),
                                                      "branch_ids": str(br.id)}, follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    by = {x.model.code: x for x in db.get(Product, pr.id).packagings}
    assert set(by) == {"PKH-CX", "PKH-MS"}  # a caixa foi criada pela hierarquia do modelo
    assert by["PKH-MS"].inner is by["PKH-CX"] and by["PKH-CX"].inner_qty == 12 and by["PKH-MS"].units() == 96
    assert float(by["PKH-CX"].weight) == 6.5 and float(by["PKH-MS"].weight) == 53.0  # peso cheia gravado
    assert [b.code for b in by["PKH-CX"].branches] == ["PKH"]
    # 3D do exemplo de unitização
    from services.site_examples import BY_SLUG, write_workbook
    from services.site_import import import_file
    from services.site_service import merged

    cfg, _m, errs = import_file(db, write_workbook(BY_SLUG["unitizacao"], tmp_path / "u.xlsx"), merged(None))
    sp = SiteProject(name="PKH-3D", config=cfg)
    db.add(sp)
    db.commit()
    js = client.get(f"/optimization/site/{sp.id}/plan3d.json").json()
    hows = {b[14] for b in js["bins"]}
    assert hows == {"u", "c", "p"} and js["loads"]
    master = [b for b in js["bins"] if b[10] == "UN0001"]
    assert master and all(b[14] == "p" and "MST-PAR" in b[15] and "cadastrada" in b[15] for b in master)
    assert any(b[10] == "UN0002" and b[14] == "c" for b in js["bins"])  # sempre na caixa: bandeja de caixas


def test_model_contents_list_calc_and_example_orders(client, db, tmp_path):
    """Contém é uma lista (vale o 1º que o produto já tem; senão o 1º); o Calcular da tela do modelo mostra quantos
    cabem e avisa o que não cabe; o exemplo de unitização traz pedidos."""
    from models import PackagingModel, Product, ProductPackaging

    for code, h, w, ln in (("PKL2-P", 20, 30, 20), ("PKL2-M", 20, 30, 40), ("PKL2-G", 50, 50, 50)):
        db.add(PackagingModel(code=code, name=code, height=Decimal(h), width=Decimal(w), length=Decimal(ln)))
    db.commit()
    ids = {m.code: m.id for m in db.query(PackagingModel).filter(PackagingModel.code.like("PKL2-%"))}
    calc = client.post("/packaging-models/calc", data={
        "height": "40", "width": "60", "length": "40", "cont_idx": ["a", "b", "c"],
        "cont_model_a": str(ids["PKL2-P"]), "cont_model_b": str(ids["PKL2-M"]), "cont_qty_b": "9",
        "cont_model_c": str(ids["PKL2-G"])}).json()
    assert calc["rows"] == {"a": 8, "b": 4, "c": 0}
    assert any("9 × PKL2-M" in w for w in calc["warnings"]) and any("PKL2-G" in w and "não cabe" in w for w in calc["warnings"])
    r = client.post("/packaging-models/new", data={"code": "PKL2-MS", "name": "Master", "height": "40", "width": "60",
                                                   "length": "40", "cont_idx": ["a", "b"],
                                                   "cont_model_a": str(ids["PKL2-P"]), "cont_model_b": str(ids["PKL2-M"])},
                    follow_redirects=False)
    assert r.status_code == 303
    ms = db.query(PackagingModel).filter_by(code="PKL2-MS").one()
    assert [(c.inner_model.code, c.qty) for c in ms.contents] == [("PKL2-P", 8), ("PKL2-M", 4)]
    assert client.post("/packaging-models/new", data={"code": "PKL2-X", "height": "40", "width": "60", "length": "40",
                                                       "cont_idx": "a", "cont_model_a": str(ids["PKL2-G"])}).status_code == 422
    # produto que já tem a PKL2-M: o master usa ela (2ª da lista); produto sem nenhuma: cria a 1ª (PKL2-P)
    a = Product(sku="PKL2-A", name="A", height=Decimal(10), width=Decimal(10), length=Decimal(10), weight=Decimal("0.5"))
    b = Product(sku="PKL2-B", name="B", height=Decimal(10), width=Decimal(10), length=Decimal(10), weight=Decimal("0.5"))
    a.packagings.append(ProductPackaging(model_id=ids["PKL2-M"], name="PKL2-M", inner_qty=24, sort=1))
    db.add_all([a, b])
    db.commit()
    r = client.post("/packagings/apply/confirm", data={"mode": "skus", "ids": f"{a.id},{b.id}", "model_id": str(ms.id)},
                    follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    ka = next(k for k in db.get(Product, a.id).packagings if k.model_id == ms.id)
    kb = next(k for k in db.get(Product, b.id).packagings if k.model_id == ms.id)
    assert (ka.inner.model.code, ka.inner_qty, ka.units()) == ("PKL2-M", 4, 96)
    assert (kb.inner.model.code, kb.inner_qty) == ("PKL2-P", 8)
    # exemplo de unitização: tem a aba de pedidos
    from openpyxl import load_workbook

    from services.site_examples import BY_SLUG, write_workbook

    wb = load_workbook(write_workbook(BY_SLUG["unitizacao"], tmp_path / "u.xlsx"), read_only=True)
    assert "Pedidos" in wb.sheetnames and wb["Pedidos"].max_row > 100


def test_branch_insights_page(client, db):
    """Raio-X da filial: indicadores e insights do estado atual (bins ociosas, ocupação baixa/acima de 100%, SKUs sem
    medida, fragmentados, acima do max, histórico com curva PQR)."""
    from models import (BinType, Branch, LocationBin, PickHistory, Product, StockItem, StockPolicy,
                        StorageLocation)
    from services.branch_insights import build

    br = Branch(code="PKX", name="Raio-X")
    bt = BinType(code="PKX-B", name="B", height=Decimal(20), width=Decimal(30), length=Decimal(40))
    db.add_all([br, bt])
    db.flush()
    mk = lambda a, n: StorageLocation(branch_id=br.id, aisle=a, bay="01", level="1", position=str(n), compartment="",  # noqa: E731
                                      address=f"{a}-01-1-{n}")
    locs = [mk("A", 1), mk("A", 2), mk("A", 3), mk("B", 1)]
    db.add_all(locs)
    db.flush()
    for l in locs:
        db.add(LocationBin(location_id=l.id, bin_type_id=bt.id, quantity=1))
    p1 = Product(sku="PKX-1", name="Pequeno", height=Decimal(5), width=Decimal(5), length=Decimal(5))  # 125 cm³
    p2 = Product(sku="PKX-2", name="Grande", height=Decimal(20), width=Decimal(30), length=Decimal(40))  # = a bin
    p3 = Product(sku="PKX-3", name="Sem medidas")
    db.add_all([p1, p2, p3])
    db.flush()
    db.add_all([StockItem(product_id=p1.id, location_id=locs[0].id, quantity=Decimal(10)),   # 5%: baixa ocupação
                 StockItem(product_id=p1.id, location_id=locs[3].id, quantity=Decimal(5)),    # fragmentado
                 StockItem(product_id=p2.id, location_id=locs[1].id, quantity=Decimal(2)),    # 200%
                 StockItem(product_id=p3.id, location_id=locs[1].id, quantity=Decimal(1)),
                 StockPolicy(branch_id=br.id, product_id=p1.id, min_level=Decimal(1), max_level=Decimal(10)),
                 PickHistory(branch_id=br.id, filename="h.xlsx", data={"skus": {"PKX-1": [50, 80], "PKX-2": [2, 2]}})])
    db.commit()
    d = build(db, br.id)
    assert d["locations"]["total"] == 4 and d["locations"]["idle"] == 1  # A-01-1-3: bin sem saldo
    assert d["fill"]["low_n"] == 2 and d["fill"]["over_n"] == 1
    assert d["skus"]["no_dims"] == 1 and d["skus"]["frag"] == 1 and d["skus"]["above"] == 1
    assert d["history"]["curve"] == "PQR" and d["history"]["classes"]["P"] >= 1 and d["history"]["dead"] == 1  # PKX-3 não saiu
    texts = " ".join(i["text"] for i in d["insights"])
    assert "sem altura" in texts and "acima de 100%" in texts and "sem saldo ainda têm" in texts
    page = client.get(f"/insights?branch_id={br.id}")
    assert page.status_code == 200 and "Raio-X da filial" in page.text and "A-01-1-2" in page.text
    assert client.get("/insights").status_code == 200

    # cada insight traz os casos que contou, com o endereço/SKU de cada um
    rows = {k: [[getattr(c, "text", c) for c in r] for r in t["rows"]] for k, t in d["cases"].items()}
    assert rows["over"] == [["A-01-1-2", 200.0, 48.0, 24.0, "1× PKX-B",
                             "PKX-2: 2 un. (20×30×40 cm); PKX-3: 1 un. (sem medidas)"]]
    assert [(r[0], r[1]) for r in rows["low"]] == [("B-01-1-1", 2.6), ("A-01-1-1", 5.2)]
    assert rows["idle"] == [["A-01-1-3", 1, "1× PKX-B"]]
    assert rows["no_dims"] == [["PKX-3", "Sem medidas", "altura, largura, comprimento", 1.0, "A-01-1-2"]]
    assert rows["above"] == [["PKX-1", "Pequeno", 15.0, 10.0, 5.0, "A-01-1-1, B-01-1-1"]]
    assert rows["frag"] == [["PKX-1", "Pequeno", 15.0, 2, "A-01-1-1, B-01-1-1"]]
    assert [r[0] for r in rows["no_policy"]] == ["PKX-2", "PKX-3"] and [r[0] for r in rows["dead"]] == ["PKX-3"]
    for i in d["insights"]:  # o número do texto é o número de casos
        if i["case"] and i["case"] != "a_out":
            assert i["text"].startswith(f"{len(rows[i['case']])} "), i["text"]
    assert f'href="/locations/{locs[1].id}/edit"' in page.text and "Ver os casos (1)" in page.text


def test_insight_cases_page(client, db):
    """Lista completa dos casos: paginada, com busca (separadores do endereço não contam) e exportação de todas as
    linhas."""
    import csv
    import io

    from models import BinType, Branch, LocationBin, StorageLocation

    br = Branch(code="PKC", name="Casos")
    bt = BinType(code="PKC-B", name="B", height=Decimal(20), width=Decimal(30), length=Decimal(40))
    db.add_all([br, bt])
    db.flush()
    locs = [StorageLocation(branch_id=br.id, aisle="C", bay=f"{i:03d}", level="1", position="1", compartment="",
                            address=f"C-{i:03d}-1-1") for i in range(1, 121)]
    db.add_all(locs)
    db.flush()
    db.add_all([LocationBin(location_id=l.id, bin_type_id=bt.id, quantity=1) for l in locs])
    db.commit()
    page = client.get(f"/insights?branch_id={br.id}").text  # no insight, só os primeiros
    assert "C-010-1-1" in page and "C-011-1-1" not in page and "Ver todos os 120" in page
    url = f"/insights/cases?kind=idle&branch_id={br.id}"
    p1, p2 = client.get(url).text, client.get(url + "&page=2").text
    assert "C-100-1-1" in p1 and "C-101-1-1" not in p1 and "C-101-1-1" in p2 and "C-100-1-1" not in p2
    found = client.get(url + "&q=c0071").text
    assert "C-007-1-1" in found and "C-008-1-1" not in found
    assert "Nenhum caso encontrado." in client.get(url + "&q=nada").text
    r = client.get(url + "&_export=csv&_t=0")
    data = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig")), delimiter=";"))
    assert data[0] == ["Endereço", "Quantidade de bins", "Bins"] and len(data) == 121
    assert data[120] == ["C-120-1-1", "1", "1× PKC-B"]
    # tipo desconhecido ou já resolvido: volta ao Raio-X da mesma filial
    r = client.get(f"/insights/cases?kind=over&branch_id={br.id}", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith(f"/insights?branch_id={br.id}&")


def test_occupancy_plan(client, db):
    """Plano de ocupação X%: max level = o que cabe nas bins atuais do SKU a X% do volume (nunca abaixo do saldo; com
    "só aumentar", nunca abaixo do max atual; arredondado para embalagens inteiras); reposições por mês com o
    histórico; aplicar grava o max level na política da filial."""
    from models import (BinType, Branch, LocationBin, PackagingModel, PickHistory, Product, ProductPackaging,
                        StockItem, StockPolicy, StorageLocation)
    from services.occupancy_plan import build

    br = Branch(code="PKO", name="Ocupação")
    bt = BinType(code="PKO-B", name="B", height=Decimal(20), width=Decimal(30), length=Decimal(40))  # 24 L
    db.add_all([br, bt])
    db.flush()
    locs = [StorageLocation(branch_id=br.id, aisle="O", bay="01", level="1", position=str(n), compartment="",
                            address=f"O-01-1-{n}") for n in (1, 2)]
    db.add_all(locs)
    db.flush()
    for l in locs:
        db.add(LocationBin(location_id=l.id, bin_type_id=bt.id, quantity=1))
    a = Product(sku="PKO-A", name="A", height=Decimal(10), width=Decimal(10), length=Decimal(10), weight=Decimal("0.1"))
    b = Product(sku="PKO-B", name="B", height=Decimal(10), width=Decimal(10), length=Decimal(10), weight=Decimal("0.1"))
    m = PackagingModel(code="PKO-CX", name="CX", height=Decimal(10), width=Decimal(10), length=Decimal(50))
    db.add_all([a, b, m])
    db.flush()
    kb = ProductPackaging(model=m, name="PKO-CX", inner_qty=5, sort=1)
    kb.branches.append(br)
    b.packagings.append(kb)
    db.add_all([StockItem(product_id=a.id, location_id=locs[0].id, quantity=Decimal(6)),
                StockItem(product_id=b.id, location_id=locs[1].id, quantity=Decimal(4)),
                StockPolicy(branch_id=br.id, product_id=a.id, min_level=Decimal(2), max_level=Decimal(10)),
                StockPolicy(branch_id=br.id, product_id=b.id, max_level=Decimal(30)),
                PickHistory(branch_id=br.id, filename="h", data={"skus": {"PKO-A": [30, 60]}, "dates": ["2026-01-01", "2026-01-30"]})])
    db.commit()
    plan = build(db, br.id, [l.id for l in locs], 80, only_increase=True, round_packs=True)
    rows = {r.sku: r for r in plan["rows"]}
    ra, rb = rows["PKO-A"], rows["PKO-B"]
    assert ra.capacity == 19 and ra.new_max == 19  # 24 cabem pela geometria; 80% do volume = 19
    assert rb.new_max == 30  # 15 com embalagens de 5 (19 → 15), mas "só aumentar" mantém o max 30
    plan2 = build(db, br.id, [l.id for l in locs], 80, only_increase=False, round_packs=True)
    assert {r.sku: r.new_max for r in plan2["rows"]}["PKO-B"] == 15 and plan2["summary"]["lowered"] == 1
    assert ra.daily == 2.0 and ra.per_month(10) == 7.5 and ra.per_month(19) == round(60 / 17, 2)
    S = plan["summary"]
    assert S["history"] and S["repl_new"] < S["repl_now"] and S["fill_new"] > S["fill_max_now"]
    db.rollback()
    q = f"branch_id={br.id}&target=80&only_increase=1&round_packs=1&days=30&unitization=branch&run=1"
    page = client.get(f"/optimization/occupancy?{q}")
    assert page.status_code == 200 and "PKO-A" in page.text and "Aplicar max levels" in page.text
    assert client.get(f"/optimization/occupancy/plan.xlsx?{q}").status_code == 200
    r = client.post("/optimization/occupancy/apply", data={"p_branch_id": str(br.id), "p_target": "80",
                                                          "p_only_increase": "1", "p_round_packs": "1",
                                                          "p_days": "30", "p_unitization": "branch",
                                                          "ids": str(a.id)}, follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    assert float(db.query(StockPolicy).filter_by(branch_id=br.id, product_id=a.id).one().max_level) == 19
    assert float(db.query(StockPolicy).filter_by(branch_id=br.id, product_id=b.id).one().max_level) == 30


def test_sheet_packaging_inner_from_model_not_in_sku_list(db):
    """Aba Embalagens dos SKUs com uma embalagem cujo modelo contém outro que não está na lista do SKU (sem
    quantidade): a de dentro é calculada pelas medidas (como o Calcular) — antes quebrava a rodada do projeto."""
    from types import SimpleNamespace

    from models import PackagingModel, PackagingModelContent
    from services.packaging import _K, item_packs

    inner = PackagingModel(code="ZZ-IN", name="in", height=Decimal(10), width=Decimal(10), length=Decimal(10), notes="")
    outer = PackagingModel(code="ZZ-OUT", name="out", height=Decimal(30), width=Decimal(30), length=Decimal(30), notes="")
    db.add_all([inner, outer])
    db.flush()
    db.add(PackagingModelContent(model_id=outer.id, inner_model_id=inner.id, qty=None, sort=0))
    db.commit()
    db.refresh(outer)
    pk, _alts, _sug = item_packs({"h": 5, "w": 5, "l": 5, "wt": 0.1}, None, {"ZZ-IN": inner, "ZZ-OUT": outer}, {},
                                 "full", sheet=[{"model": "ZZ-OUT", "qty": 4, "enabled": True, "sort": 0}])
    assert pk is not None and pk.qty == 32  # 4 caixas de dentro × 8 unidades (2 × 2 × 2 de 5 cm em 10 cm)
    # hierarquia com um nível sem quantidade: sem total (None), nunca erro
    k = _K(name="X", inner=_K(name="Y", inner=None, inner_qty=None, model=SimpleNamespace()), inner_qty=4,
           model=SimpleNamespace())
    assert k.units() is None
    db.delete(outer)
    db.delete(inner)
    db.commit()


def test_inner_dimensions_decide_how_many_fit(client, db):
    """Medidas internas (opcionais) do modelo: o cálculo de quantas peças ou caixas cabem usa o espaço interno; sem
    elas, as externas. A arrumação nas bins continua pelas externas."""
    from models import PackagingModel, Product, ProductPackaging
    from services.packaging import dims_of, fill, space_of

    db.add(PackagingModel(code="PKI-CUBO", name="cubo", height=Decimal(10), width=Decimal(10), length=Decimal(10)))
    db.commit()
    cubo = db.query(PackagingModel).filter_by(code="PKI-CUBO").one().id
    base = {"code": "PKI-CX", "name": "Caixa", "height": "20", "width": "30", "length": "40", "cont_idx": "a",
            "cont_model_a": str(cubo)}
    # sem as internas: 2 × 3 × 4 = 24 cubos; com 18 × 28 × 38: 1 × 2 × 3 = 6
    calc = client.post("/packaging-models/calc", data=base).json()
    assert calc["rows"] == {"a": 24}
    calc = client.post("/packaging-models/calc", data={**base, "in_height": "18", "in_width": "28",
                                                       "in_length": "38"}).json()
    assert calc["rows"] == {"a": 6}
    # só uma interna, ou interna maior que a externa: recusado
    assert client.post("/packaging-models/new", data={**base, "in_height": "18"}).status_code == 422
    assert client.post("/packaging-models/new", data={**base, "in_height": "18", "in_width": "28",
                                                      "in_length": "45"}).status_code == 422
    r = client.post("/packaging-models/new", data={**base, "in_height": "18", "in_width": "28", "in_length": "38"},
                    follow_redirects=False)
    assert r.status_code == 303
    m = db.query(PackagingModel).filter_by(code="PKI-CX").one()
    assert (float(m.in_height), float(m.in_width), float(m.in_length)) == (18.0, 28.0, 38.0)
    assert [c.qty for c in m.contents] == [6]
    assert 'name="in_length"' in client.get(f"/packaging-models/{m.id}/edit").text
    # embalagem do produto: a quantidade calculada usa o espaço interno; as medidas para as bins, as externas
    pr = Product(sku="PKI-SKU", name="peça", height=Decimal(10), width=Decimal(10), length=Decimal(10))
    k = ProductPackaging(product=pr, name="PKI-CX", model=m, inner_qty=None)
    fill(k, pr)
    assert k.inner_qty == 6
    assert dims_of(k) == (20.0, 30.0, 40.0) and space_of(k) == (18.0, 28.0, 38.0)
    db.rollback()


def test_saving_the_project_keeps_the_sku_packagings(client, db, tmp_path):
    """"Salvar e otimizar" refaz a configuração pelo formulário: as embalagens dos SKUs da planilha (que não vêm no
    formulário) continuam no projeto, para o plano e para a filial criada por ele."""
    from models import SiteProject
    from services.site_examples import BY_SLUG, write_workbook
    from services.site_import import import_file
    from services.site_service import merged

    cfg, _m, _e = import_file(db, write_workbook(BY_SLUG["unitizacao"], tmp_path / "u.xlsx"), merged(None))
    sp = SiteProject(name="PKS-salvar", config=cfg)
    db.add(sp)
    db.commit()
    packs = dict(cfg["sku_packs"])
    assert packs
    r = client.post(f"/optimization/site/{sp.id}", data={"name": "PKS-salvar", "d_source": "upload", "action": "save"},
                    follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    assert db.get(SiteProject, sp.id).config["sku_packs"] == packs
    client.post(f"/optimization/site/{sp.id}/clear-items")
    db.expire_all()
    assert db.get(SiteProject, sp.id).config["sku_packs"] == {}  # sem os SKUs do arquivo, sem as embalagens deles


def test_mixed_cases_and_loose_units():
    """Bin "unidades ou caixas": caixas inteiras primeiro e, nas sobras, peças soltas — limitadas pelo volume
    (enchimento) e pelo peso que restam; "sempre na caixa" não mistura."""
    from services.unit_layout import loose_capacity, loose_layout

    # bin 30 × 40 × 60, caixa 20 × 25 × 25 (2 cabem), peça de 5 cm: as sobras somam o volume que falta
    assert loose_capacity(30, 40, 60, (20, 25, 25), (5, 5, 5)) == (30 * 40 * 60 - 2 * 20 * 25 * 25) // 125
    boxes = loose_layout(30, 40, 60, (20, 25, 25), (5, 5, 5), limit=50)
    assert len(boxes) == 50
    for x, y, z, dx, dy, dz in boxes:  # nenhuma peça dentro das caixas (x < 25, z < 50, y < 20)
        assert not (x < 25 - 1e-6 and z < 50 - 1e-6 and y < 20 - 1e-6)
        assert x + dx <= 40 + 1e-6 and y + dy <= 30 + 1e-6 and z + dz <= 60 + 1e-6

    pk = Pack(24, 20, 25, 25, 3.0)
    unit = ProductUnit("M", 0, 5, 5, 5, 0.1, pk)
    both = BinSpec(1, "B", 30, 40, 60, store_as="both")
    assert capacity(unit, both, PRM) == 2 * 24 + 376
    assert capacity(unit, BinSpec(1, "B", 30, 40, 60, store_as="cases"), PRM) == 2 * 24  # só caixas: sem soltas
    always_case = ProductUnit("M", 0, 5, 5, 5, 0.1, Pack(24, 20, 25, 25, 3.0, pref="cases"))
    assert capacity(always_case, both, PRM) == 2 * 24
    # peso: 20 kg − 2 caixas de 3 kg = 14 kg ÷ 0,1 = 140 peças soltas
    assert capacity(unit, BinSpec(1, "B", 30, 40, 60, max_weight=20, store_as="both"), PRM) == 2 * 24 + 140
    # enchimento de 50%: 36.000 cm³ − 25.000 das caixas = 11.000 ÷ 125 = 88 peças
    assert capacity(unit, both, Params(fill_limit=0.5)) == 2 * 24 + 88


def test_mixed_drawing_splits_cases_and_loose():
    """O desenho reparte o saldo: caixas inteiras, o resto solto nas sobras; o resto que não cabe solto vai numa
    caixa aberta enquanto houver lugar para caixa."""
    from services.packing import arrange

    def draw(q):
        a = arrange("B", (30, 40, 60), [("S", q, (20, 25, 25), 0, "caixa de 24 un.", {"unit": (5, 5, 5), "k": 24})])
        cases = a.items[0]
        loose = a.items[1] if len(a.items) > 1 else None
        return cases.real, (loose.real if loose else 0), (loose.overflow if loose else 0)

    assert draw(5) == (0, 5, 0)  # menos que uma caixa: nenhuma caixa, só peças soltas
    assert draw(48) == (2, 0, 0)
    assert draw(30) == (1, 6, 0)
    assert draw(400) == (2, 352, 0)
    assert draw(2000) == (2, 376, 2000 - 48 - 376)
    # sobra pequena (sem espaço para soltas): o resto vai numa caixa aberta
    a = arrange("B", (20, 25, 50), [("S", 30, (20, 25, 25), 0, "caixa", {"unit": (5, 5, 5), "k": 24})])
    assert [i.real for i in a.items] == [2] and not a.items[0].overflow


def test_mixed_strapped_pack_never_holds_less_than_loose():
    """Cinta de 5 peças (a embalagem é só as peças juntas): a bin "unidades ou caixas" divide o espaço entre cintas e
    peças soltas e nunca guarda menos que só com peças soltas (antes: 28 cintas = 140, contra 156 soltas)."""
    from services.packing import arrange
    from services.unit_layout import capacity as fit, mix_plan

    case, piece = (5, 10.5, 16), (5, 2.1, 16)
    assert fit(22, 28, 48, case) == 28 and fit(22, 28, 48, piece) == 156  # o caso relatado
    cs, lo, region, spaces = mix_plan(22, 28, 48, case, piece, 5)
    assert cs * 5 + lo >= 156 and cs > 0
    for H, W, L in ((22, 28, 48), (20, 24, 61), (30, 40, 60), (21, 34, 37), (25, 33, 41)):
        for rot in ("upright", "any"):
            cs, lo, _r, _s = mix_plan(H, W, L, case, piece, 5, rot)
            assert cs * 5 + lo >= max(fit(H, W, L, piece, rot), fit(H, W, L, case, rot) * 5)

    pk = Pack(5, 5, 10.5, 16)
    unit = ProductUnit("C", 0, 5, 2.1, 16, None, pk)
    assert capacity(unit, BinSpec(1, "B", 22, 28, 48, store_as="both"), PRM) >= 156
    assert capacity(unit, BinSpec(1, "B", 22, 28, 48, store_as="cases"), PRM) == 140  # só caixas: como antes

    # o desenho na lotação máxima: cintas na região delas e as soltas ao lado, sem sobrepor
    a = arrange("B", (22, 28, 48), [("C", 156, case, 0, "cinta de 5 un.", {"unit": piece, "k": 5}, "", 5, 156)])
    cases, loose = a.items
    assert cases.units + loose.units == 156 and loose.overflow == 0
    boxes = cases.boxes + loose.boxes
    for i, (x, y, z, dx, dy, dz) in enumerate(boxes):
        assert x + dx <= 28 + 1e-6 and y + dy <= 22 + 1e-6 and z + dz <= 48 + 1e-6
        for (x2, y2, z2, dx2, dy2, dz2) in boxes[i + 1:]:
            assert not (x < x2 + dx2 - 1e-6 and x2 < x + dx - 1e-6 and y < y2 + dy2 - 1e-6 and y2 < y + dy - 1e-6
                        and z < z2 + dz2 - 1e-6 and z2 < z + dz - 1e-6)


def test_mixed_small_stock_prefers_packs():
    """Saldo pequeno numa bin que, cheia, guarda mais só com peças soltas: o desenho usa as cintas que cabem (7 peças em
    cintas de 5 = 1 cinta + 2 soltas, não 7 soltas). A capacidade da bin cheia não muda."""
    from services.packing import arrange
    from services.unit_layout import mix_plan

    case, piece = (5, 10.5, 16), (5, 2.1, 16)
    assert mix_plan(10, 23, 20, case, piece, 5)[:2] == (0, 24)  # cheia: só soltas guarda mais
    a = arrange("B", (10, 23, 20), [("C", 7, case, 0, "cinta de 5 un.", {"unit": piece, "k": 5}, "", 5, 7)])
    cases, loose = a.items
    assert (cases.real, cases.units, loose.real) == (1, 5, 2)
    a = arrange("B", (10, 23, 20), [("C", 10, case, 0, "cinta", {"unit": piece, "k": 5}, "", 5, 10)])
    assert [(i.real, i.loose) for i in a.items] == [(2, False)]  # 2 cintas, nenhuma solta
    a = arrange("B", (10, 23, 20), [("C", 24, case, 0, "cinta", {"unit": piece, "k": 5}, "", 5, 24)])
    assert sum(i.units for i in a.items) == 24 and not any(i.overflow for i in a.items)


def test_mixed_rows_of_k_loose_pieces_become_packs():
    """Cinta de 5: no desenho, nenhuma fila de 5 peças soltas encostadas no mesmo sentido fica solta — vira uma cinta.
    O total de peças da bin não muda (a mesma ocupação)."""
    from services.packing import arrange
    from services.unit_layout import mix_plan, mix_slots, regroup

    case, piece = (5, 10.5, 16), (5, 2.1, 16)
    for H, W, L in ((10, 23, 20), (22, 28, 48), (20, 24, 61), (30, 40, 60), (25, 33, 41)):
        cs, lo, _r, _s = mix_plan(H, W, L, case, piece, 5)
        cb, lb = mix_slots(H, W, L, case, piece, 5)
        assert len(cb) * 5 + len(lb) >= cs * 5 + lo and len(cb) >= cs
        again, _rest = regroup(lb, 2.1, 5)
        assert again == []  # nenhuma fila de 5 sobrou solta
        for x, y, z, dx, dy, dz in cb:  # cada cinta tem a medida da embalagem
            assert sorted((round(dx, 3), round(dy, 3), round(dz, 3))) == [5, 10.5, 16]
    # bin que cheia guarda mais só com peças: as filas de 5 viram cintas
    a = arrange("B", (10, 23, 20), [("C", 24, case, 0, "cinta de 5 un.", {"unit": piece, "k": 5}, "", 5, 24)])
    cases, loose = a.items
    assert cases.real >= 2 and cases.units + loose.units == 24


def test_drawing_counts_units_in_packages():
    """Desenho em embalagens: além das embalagens, a quantidade e a capacidade em unidades (peças)."""
    from services.packing import arrange

    # só caixas: 28 caixas de 5 = 140 un. (saldo cheio) e 137 un. quando a última está aberta
    a = arrange("B", (30, 40, 60), [("S", 28, (5, 10.5, 16), 0, "cinta de 5 un.", None, "", 5, 140)])
    it = a.items[0]
    assert (it.qty, it.units, it.per_bin_units) == (28, 140, it.per_bin * 5)
    assert arrange("B", (30, 40, 60), [("S", 28, (5, 10.5, 16), 0, "c", None, "", 5, 137)]).items[0].units == 137
    assert arrange("B", (30, 40, 60), [("S", 28, (5, 10.5, 16), 0, "c", None, "", 5)]).items[0].units == 140
    # sem embalagem: unidades = qty
    u = arrange("B", (30, 40, 60), [("S", 7, (5, 5, 5))]).items[0]
    assert (u.pack_k, u.units, u.per_bin_units) == (0, 7, u.per_bin)
    # caixas + peças soltas: as caixas contam 24, as soltas 6
    a = arrange("B", (30, 40, 60), [("S", 30, (20, 25, 25), 0, "caixa de 24 un.", {"unit": (5, 5, 5), "k": 24}, "", 24, 30)])
    assert [(i.qty, i.units) for i in a.items] == [(1, 24), (6, 6)]
    # caixa aberta: 2 caixas com 30 peças
    a = arrange("B", (20, 25, 50), [("S", 30, (20, 25, 25), 0, "caixa", {"unit": (5, 5, 5), "k": 24}, "", 24, 30)])
    assert [(i.qty, i.units) for i in a.items] == [(2, 30)]
    # vários SKUs: só caixas, com as peças do saldo
    a = arrange("B", (30, 40, 60), [("S", 30, (20, 25, 25), 0, "caixa", {"unit": (5, 5, 5), "k": 24}, "", 24, 30),
                                    ("T", 3, (5, 5, 5))])
    assert [(i.qty, i.units) for i in a.items] == [(2, 30), (3, 3)]
    assert a.as_json()["items"][0]["units"] == 30


def test_missing_qty_reason_refill_and_list(client, db):
    """Embalagem salva sem quantidade e sem como calcular: o motivo aparece (salvar, lista, filtro). Quando as medidas
    que faltavam chegam (coleta de medidas, cadastro do produto ou do modelo), a quantidade é calculada sozinha."""
    from models import Branch, PackagingModel, Product, ProductPackaging
    from services.packaging import check, qty_problem

    br = Branch(code="PKQ", name="Q", unitization="cases")
    m = PackagingModel(code="PKQ-CX", name="Caixa", height=Decimal(20), width=Decimal(30), length=Decimal(20))
    m2 = PackagingModel(code="PKQ-SEM", name="Sem medidas")
    a = Product(sku="PKQ-A", name="Sem medidas")
    b = Product(sku="PKQ-B", name="Grande", height=Decimal(50), width=Decimal(50), length=Decimal(50))
    c = Product(sku="PKQ-C", name="Modelo sem medidas", height=Decimal(10), width=Decimal(10), length=Decimal(10))
    ka, kb, kc = (ProductPackaging(model=mm, name=mm.code, inner_qty=None) for mm in (m, m, m2))
    a.packagings.append(ka)
    b.packagings.append(kb)
    c.packagings.append(kc)
    ka.branches.append(br)
    db.add_all([br, m, m2, a, b, c])
    db.commit()
    assert qty_problem(ka, a) == "o produto não tem altura, largura e comprimento"
    assert "não cabe no modelo PKQ-CX" in qty_problem(kb, b)
    assert "PKQ-SEM" in qty_problem(kc, c)
    assert any("quantidade não calculada" in w for w in check(ka, a))

    r = client.get("/packagings?noqty=1&q=PKQ-")
    assert r.status_code == 200
    assert "PKQ-A" in r.text and "o produto não tem altura, largura e comprimento" in r.text

    # coleta de medidas grava as medidas do produto: a quantidade da embalagem é calculada
    r = client.post("/products/measures/walk/set", json={"product_id": a.id, "vals": {"height": 10, "width": 10, "length": 10}})
    assert r.status_code == 200
    db.expire_all()
    assert db.get(ProductPackaging, ka.id).inner_qty == 12
    assert '<td class="mono">PKQ-A</td>' not in client.get("/packagings?noqty=1&q=PKQ-").text  # já tem quantidade

    # o modelo ganha medidas: as embalagens dele que estavam sem quantidade são calculadas
    r = client.post(f"/packaging-models/{m2.id}/edit", data={"code": "PKQ-SEM", "name": "Agora com medidas",
                                                               "height": "20", "width": "20", "length": "20"},
                    follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    assert db.get(ProductPackaging, kc.id).inner_qty == 8
    assert db.get(ProductPackaging, kb.id).inner_qty is None  # a peça continua não cabendo


def test_drawing_says_why_loose_units(db):
    """O desenho diz por que um SKU com embalagem ficou em unidades soltas, com o modo e as embalagens da filial."""
    from models import BinType, Branch, PackagingModel, Product, ProductPackaging
    from routers.packing import Arranger

    br = Branch(code="PKW", name="W", unitization="off")
    bu = BinType(code="PKW-U", name="U", height=Decimal(40), width=Decimal(40), length=Decimal(40))
    bb = BinType(code="PKW-B", name="B", height=Decimal(40), width=Decimal(40), length=Decimal(40), store_as="both")
    m = PackagingModel(code="PKW-CX", name="Caixa", height=Decimal(20), width=Decimal(30), length=Decimal(20))
    pr = Product(sku="PKW-P", name="P", height=Decimal(10), width=Decimal(10), length=Decimal(10))
    k = ProductPackaging(model=m, name="PKW-CX", inner_qty=None)
    pr.packagings.append(k)
    db.add_all([br, bu, bb, m, pr])
    db.commit()
    text = lambda bt: Arranger(db).view(bt.id, [("PKW-P", 30)], branch=br.id)["texts"]["PKW-P"]  # noqa: E731
    assert "o tipo de bin guarda só unidades soltas" in text(bu)
    assert "a unitização da filial está desligada" in text(bb)
    br.unitization = "cases"
    db.commit()
    assert "nenhuma embalagem do SKU está habilitada na filial" in text(bb)
    k.branches.append(br)
    db.commit()
    assert "a embalagem PKW-CX está sem quantidade" in text(bb)
    k.inner_qty = 12
    db.commit()
    t = text(bb)
    assert "unidades soltas:" not in t and "× pkw-cx de 12 un." in t  # caixas (e peças soltas nas sobras)


def test_apply_packagings_to_branches(client, db):
    """Aplicar Embalagem nas Filiais: habilita nas filiais escolhidas sem tirar das outras nem mudar o resto."""
    from urllib.parse import unquote

    from models import Branch, PackagingModel, Product, ProductPackaging

    brs = [Branch(code=f"KBF{i}", name=f"Filial {i}", unitization=u) for i, u in enumerate(("full", "full", "off"))]
    cx, ms = (PackagingModel(code=c, name=c, height=Decimal(20), width=Decimal(30), length=Decimal(20)) for c in ("KBF-CX", "KBF-MS"))
    db.add_all(brs + [cx, ms])
    db.flush()
    ps = [Product(sku=f"KBF-{x}", name=x, height=Decimal(10), width=Decimal(10), length=Decimal(10)) for x in "AB"]
    for p in ps:
        p.packagings.append(ProductPackaging(model_id=cx.id, name=cx.code, inner_qty=7, weight=Decimal(3), sort=1, branches=[brs[0]]))
    db.add_all(ps)
    db.commit()
    ka, kb = (p.packagings[0].id for p in ps)
    b0, b1, b2 = (b.id for b in brs)
    codes = lambda kid: [b.code for b in db.get(ProductPackaging, kid).branches]  # noqa: E731
    page = client.get(f"/packagings?model={cx.id}").text
    assert "Aplicar Embalagem nas Filiais" in page and f'id="pkBr{b1}"' in page

    def post(**data):
        r = client.post("/packagings/branches", data={"mode": "level", "back": f"/packagings?model={cx.id}", **data},
                        follow_redirects=False)
        db.expire_all()
        assert r.status_code == 303 and r.headers["location"].startswith("/packagings?model=")
        return unquote(r.headers["location"]).replace("+", " ")

    # sem filial (ou filial que não existe): nada muda
    assert "Marque ao menos uma filial" in post(ids=str(ka)) and "Marque ao menos uma filial" in post(ids=str(ka), branch_ids="999999")
    assert codes(ka) == ["KBF0"]
    # só a marcada; a filial de antes continua, e a quantidade e o peso ficam
    assert "1 embalagem(ns) aplicada(s) em: KBF1." in post(ids=str(ka), branch_ids=str(b1))
    k = db.get(ProductPackaging, ka)
    assert codes(ka) == ["KBF0", "KBF1"] and codes(kb) == ["KBF0"] and (k.inner_qty, float(k.weight)) == (7, 3.0)
    # todas as filtradas, em mais de uma filial; repetir não duplica; avisa a unitização desligada
    msg = post(scope="filtered", f_model=str(cx.id), branch_ids=[str(b1), str(b2)])
    assert "2 embalagem(ns) aplicada(s)" in msg and "Unitização desligada em KBF2" in msg
    assert codes(ka) == codes(kb) == ["KBF0", "KBF1", "KBF2"]
    msg = post(scope="filtered", f_model=str(cx.id), branch_ids=str(b1))
    assert "0 embalagem(ns)" in msg and "2 já estava(m) habilitada(s)" in msg and codes(ka) == ["KBF0", "KBF1", "KBF2"]
    # 2ª embalagem do SKU atrás da 1ª na filial, e embalagem sem quantidade: avisa
    db.get(Product, ps[0].id).packagings.append(ProductPackaging(model_id=ms.id, name=ms.code, inner_qty=9, sort=2))
    db.get(Product, ps[1].id).packagings.append(ProductPackaging(model_id=ms.id, name=ms.code, sort=2))
    db.commit()
    msg = post(scope="filtered", f_model=str(ms.id), branch_ids=str(b0))
    assert "1 fica(m) atrás de outra embalagem" in msg and "1 sem quantidade" in msg
    # não deixa a embalagem sem quantidade para os outros testes: salvar um modelo preenche todas as que faltam
    pb = db.get(Product, ps[1].id)
    pb.packagings.remove(next(x for x in pb.packagings if x.model_id == ms.id))
    db.commit()


def test_restricted_user_applies_only_to_allowed_branches(client, db):
    """Usuário com filiais definidas: não vê nem habilita outra filial, e as que ele não vê continuam habilitadas."""
    from models import Branch, PackagingModel, Product, ProductPackaging
    from tests.test_multicompany import _login

    a, b, c = (Branch(code=f"PKR{x}", name=x, unitization="full") for x in "ABC")
    m = PackagingModel(code="PKR-CX", name="CX", height=Decimal(20), width=Decimal(30), length=Decimal(20))
    db.add_all([a, b, c, m])
    db.flush()
    p = Product(sku="PKR-1", name="R", height=Decimal(10), width=Decimal(10), length=Decimal(10))
    p.packagings.append(ProductPackaging(model_id=m.id, name=m.code, inner_qty=7, sort=1, branches=[b]))
    db.add(p)
    db.commit()
    kid = p.packagings[0].id
    r = client.post("/users/new", data={"username": "pkr_user", "password": "pkrSenha123", "branch_scope": "some",
                                        "branch_ids": [str(a.id)]}, follow_redirects=False)
    assert r.status_code == 303, r.text
    u = _login("pkr_user", "pkrSenha123")
    page = u.get(f"/packagings?model={m.id}").text
    assert f'id="pkBr{a.id}"' in page and f'id="pkBr{c.id}"' not in page
    r = u.post("/packagings/branches", data={"mode": "level", "ids": str(kid), "branch_ids": [str(a.id), str(c.id)]},
               follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    assert [x.code for x in db.get(ProductPackaging, kid).branches] == ["PKRA", "PKRB"]
