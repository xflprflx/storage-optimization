"""Módulos por equipamento: um equipamento com várias portas ou seções (ex.: freezer de 3 portas) em que cada seção é
uma estante. No 3D, os módulos vizinhos do tipo formam um equipamento a cada N, com a lateral compartilhada só dentro
dele, e as peças "each_unit" são desenhadas uma vez sobre o equipamento inteiro."""
from decimal import Decimal

import pytest

SECTION = {"parts": [
    {"shape": "box", "x": 0, "y": 0.18, "z": 0, "w": 0.03, "h": 0.74, "d": 1, "color": "#b9bcbf"},
    {"shape": "box", "x": 0.97, "y": 0.18, "z": 0, "w": 0.03, "h": 0.74, "d": 1, "color": "#b9bcbf"},
    {"shape": "box", "x": 0.03, "y": 0, "z": 0.1, "w": 0.94, "h": 0.01, "d": 0.8, "color": "#444444", "each_level": True},
    {"shape": "box", "x": 0, "y": 0, "z": 0, "w": 1, "h": 0.18, "d": 1, "color": "#b9bcbf", "each_unit": True},
    {"shape": "cylinder", "x": 0.01, "y": 0, "z": 0.05, "w": 0.02, "h": 0.03, "d": 0.04, "color": "#2b2b2b",
     "each_unit": True},
]}


def test_each_unit_parts_are_not_sides_nor_posts():
    from services.appearance import normalize, side_band, usable_insets

    look, err = normalize(SECTION, structure=True)
    assert not err
    flags = [(p.get("u"), p.get("l")) for p in look["parts"]]
    assert flags == [(None, None), (None, None), (None, 1), (1, None), (1, None)]
    # o pé encostado na borda e a base inteira não contam como lateral nem como montante do módulo
    assert side_band(look) == (pytest.approx(0.03), pytest.approx(0.03))
    left, right, _floor = usable_insets(look, 100, 200)
    assert left == pytest.approx(3) and right == pytest.approx(3)
    # each_level vence each_unit; fora das estruturas (bins) a marca é ignorada
    both, _e = normalize({"parts": [{**SECTION["parts"][2], "each_unit": True}]}, structure=True)
    assert both["parts"][0].get("l") == 1 and "u" not in both["parts"][0]
    binl, _e = normalize({"parts": [SECTION["parts"][3]]}, structure=False)
    assert "u" not in binl["parts"][0]


def test_prompt_has_the_units_block():
    from services.appearance import prompt

    t = prompt("struct")
    assert "[[units]]" in t and "[[/units]]" in t and "each_unit" in t and "{units}" in t


def _freezers(db, bays, unit_modules=3, widths=None):
    """Filial com o tipo Freezer (laterais por seção) e estantes R-xx; widths = frente de cada estante (cm)."""
    from models import Branch, StorageLocation, StructureKind, StructureType
    from services.structure_service import apply_structure

    br = Branch(code="FRZ", name="FRZ")
    db.add(br)
    db.flush()
    k = StructureKind(name="FRZ Freezer", notes="", unit_modules=unit_modules, look_model="custom", appearance=SECTION)
    db.add(k)
    db.flush()
    models = {}
    for bay, w in zip(bays, widths or [60] * len(bays)):
        st = models.get(w)
        if st is None:
            st = StructureType(code=f"FRZ-{w}", name=f"Freezer {w}", kind=k.name, kind_id=k.id, width=Decimal(w),
                               depth=Decimal(70), height=Decimal(200), levels=4, level_height=Decimal(30))
            db.add(st)
            db.flush()
            models[w] = st
        for n in range(1, 5):
            db.add(StorageLocation(branch_id=br.id, warehouse_id=None, aisle="R", bay=bay, level=str(n), position="",
                                   compartment="", address=f"R-{bay}-{n}"))
        db.flush()
        apply_structure(db, [(br.id, None, "R", bay)], st, create_levels=False)
    return br


def _view(db, br):
    from services.appearance import enrich
    from services.branch_layout import auto_layout, build, clean, layout_3d, scope_bays

    bays = scope_bays(db, br.id, None)
    g = build(clean(auto_layout(bays)), bays, with_net=True)
    d = enrich(db, layout_3d(db, g, br.id, None))
    return d, {m["code"]: m for m in d["modules"]}


def test_neighbors_form_equipment_every_n_modules(db):
    """6 estantes vizinhas (larguras diferentes) com 3 módulos por equipamento: 2 freezers; a lateral é compartilhada
    dentro de cada um e nunca entre eles."""
    br = _freezers(db, ("01", "03", "05", "07", "09", "11"), widths=[60, 80, 60, 60, 80, 60])
    d, mods = _view(db, br)
    code = {i: m["code"] for i, m in enumerate(d["modules"])}
    units = [[code[i] for i in u] for u in d["units"]]
    assert sorted(sorted(u) for u in units) == [["R-01", "R-03", "R-05"], ["R-07", "R-09", "R-11"]]
    assert all(mods[c]["u"] == n for n, u in enumerate(units) for c in u)
    assert {mods[c]["w"] if mods[c]["fx"] else mods[c]["d"] for c in ("R-01", "R-03")} == {60, 80}  # a frente de cada um
    # dentro do equipamento: lateral compartilhada; entre R-05 e R-07 (equipamentos diferentes): cada um a sua
    first, last = units[0], units[1]
    inner = {s for c in first[1:-1] for s in mods[c].get("shared", [])}
    assert inner == {"lo", "hi"}
    assert len(mods[first[-1]].get("shared", [])) == 1 and len(mods[last[0]].get("shared", [])) == 1
    pa, pb = mods[first[-1]], mods[last[0]]
    fx = pa["fx"]
    pos, size = ("x", "w") if fx else ("y", "d")
    a, b = (pa, pb) if pa[pos] < pb[pos] else (pb, pa)
    assert b[pos] - (a[pos] + a[size]) == pytest.approx(2 * 0.03 * 60, abs=0.6)  # as duas laterais (3% de 60 cm)


def test_incomplete_equipment_and_types_without_units(db):
    """4 estantes vizinhas com 3 por equipamento: R-01, R-03 e R-05 formam um freezer, pela ordem dos códigos, e R-07
    sobra sozinho. Sem módulos por equipamento, não há equipamentos e nada muda."""
    br = _freezers(db, ("01", "03", "05", "07"))
    d, mods = _view(db, br)
    code = {i: m["code"] for i, m in enumerate(d["modules"])}
    assert sorted(sorted(code[i] for i in u) for u in d["units"]) == [["R-01", "R-03", "R-05"], ["R-07"]]
    from models import StructureKind

    db.query(StructureKind).filter_by(name="FRZ Freezer").one().unit_modules = None
    db.flush()
    d2, mods2 = _view(db, br)
    assert "units" not in d2 and all("u" not in m for m in d2["modules"])
    assert all(not m.get("shared") for m in d2["modules"])  # o tipo não compartilha a lateral


def test_kind_form_and_import_with_unit_modules(client, db, tmp_path):
    from models import StructureKind
    from services.master_importer import MASTER_KINDS, MasterOptions
    from tests.test_structure_import import _map

    r = client.post("/structure-kinds/new", data={"name": "EQ Form", "unit_modules": "3"}, follow_redirects=False)
    assert r.status_code == 303 and db.query(StructureKind).filter_by(name="EQ Form").one().unit_modules == 3
    r = client.post("/structure-kinds/new", data={"name": "EQ Ruim", "unit_modules": "abc"})
    assert r.status_code == 422 and "Módulos por equipamento: um número inteiro" in r.text
    r = client.post("/structure-kinds/new", data={"name": "EQ Um", "unit_modules": "1"}, follow_redirects=False)
    assert r.status_code == 303 and db.query(StructureKind).filter_by(name="EQ Um").one().unit_modules is None
    text = "Tipo de estrutura;Módulos por equipamento\nEQ Imp;2\n"
    p = tmp_path / "k.csv"
    p.write_text(text, encoding="utf-8")
    k = MASTER_KINDS["structure_kinds"]
    res = k["run"](db, p, _map(text.splitlines()[0], k["fields"]), MasterOptions())
    assert not res.errors
    assert db.query(StructureKind).filter_by(name="EQ Imp").one().unit_modules == 2


def test_project_sheet_column_sets_unit_modules(db):
    """Aba Estruturas da planilha do projeto: a coluna "Módulos por equipamento" vai para o tipo da estrutura."""
    from models import StructureKind, StructureType
    from services.site_import import _kind_extras, guess_columns

    k = StructureKind(name="EQ Planilha", notes="")
    db.add(k)
    db.flush()
    st = StructureType(code="EQ-PL", name="EQ-PL", kind=k.name, kind_id=k.id, width=Decimal(60), depth=Decimal(70),
                       height=Decimal(200), levels=4, level_height=Decimal(30))
    db.add(st)
    db.flush()
    headers = ["Código", "Nome", "Tipo", "Módulos por equipamento"]
    cm = guess_columns("structures", headers)
    assert cm.get("units") == 3
    _kind_extras(db, st, ["EQ-PL", "EQ-PL", k.name, "3"], cm)
    assert k.unit_modules == 3
    _kind_extras(db, st, ["EQ-PL", "EQ-PL", k.name, "1"], cm)
    assert k.unit_modules is None  # 1 = cada módulo é uma estrutura
    _kind_extras(db, st, ["EQ-PL", "EQ-PL", k.name, ""], cm)
    assert k.unit_modules is None  # vazio não muda
