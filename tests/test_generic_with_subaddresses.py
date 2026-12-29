"""Endereço com bins que também tem sub-endereços (D.03.03 com 3 bins e D.03.03.01 a 03 com 1 cada): todos aparecem no
mapa do estoque e no 3D da filial, em qualquer ordem de cadastro."""
from decimal import Decimal as D

import pytest

from services.master_importer import MasterOptions, import_locations

SUBS = [("D.03.03.01", 1), ("D.03.03.02", 1), ("D.03.03.03", 1)]
ALL = {"D-03-03", "D-03-03-01", "D-03-03-02", "D-03-03-03"}


def _bay(db, code, depth=40):
    """Estante D-03 com frente para 3 bins G (29 cm) por fila e `depth` de profundidade (a bin tem 38)."""
    from models import BayStructure, BinType, Branch, StructureType

    br = Branch(code=code, name=code)
    st = StructureType(code=f"{code}-E", name="E", width=D(91), depth=D(depth), height=D(220), levels=4,
                       level_height=D(45), first_level_cm=D(6))
    db.add_all([br, st, BinType(code=f"{code}-G", name="G", width=D(29), height=D(20), length=D(38))])
    db.flush()
    db.add(BayStructure(branch_id=br.id, aisle="D", bay="03", structure_type_id=st.id))
    db.commit()
    return br


def _import(db, tmp_path, code, rows):
    p = tmp_path / "enderecos.csv"
    p.write_text("Filial;Endereço;Bin;Qtd\n" + "".join(f"{code};{a};{code}-G;{q}\n" for a, q in rows), encoding="utf-8")
    res = import_locations(db, p, {"branch_code": 0, "address": 1, "bin_type": 2, "bin_qty": 3},
                           MasterOptions(mixed_hierarchy="allow", replace_bins=True))
    assert not res.errors, res.errors
    db.expire_all()


def _bins(db, br):
    from services.branch_layout import auto_layout, build, clean, layout_3d, scope_bays

    bays = scope_bays(db, br.id, None)
    return layout_3d(db, build(clean(auto_layout(bays)), bays, with_net=True), br.id, None)


def _overlaps(bins):
    return [(a[9], b[9]) for i, a in enumerate(bins) for b in bins[i + 1:]
            if all(a[k] < b[k] + b[k + 3] - 0.11 and b[k] < a[k] + a[k + 3] - 0.11 for k in (0, 1, 2))]


@pytest.mark.parametrize("code, files", [("GSA", [SUBS, [("D.03.03", 3)]]), ("GSB", [[("D.03.03", 3)] + SUBS])])
def test_map_and_3d_show_the_address_and_its_subaddresses(client, db, tmp_path, code, files):
    br = _bay(db, code)
    for rows in files:
        _import(db, tmp_path, code, rows)
    data = client.get(f"/layout/data?branch_id={br.id}&warehouse_id=none&aisle=D").json()
    level = next(n for n in data["aisles"][0]["children"][0]["children"] if n["code"] == "03")
    # o mapa desenha o "leaf" de um nó ou os filhos dele, nunca os dois
    assert "leaf" not in level
    assert {k["leaf"]["address"]: k["leaf"]["n_bins"] for k in level["children"]} == {a: 3 if a == "D-03-03" else 1 for a in ALL}
    assert [k["leaf"]["address"] for k in level["children"] if k["leaf"].get("whole")] == ["D-03-03"]

    raw = _bins(db, br)
    bins, m = raw["bins"], raw["modules"][0]
    assert len(bins) == 6 and {b[9] for b in bins} == ALL
    assert _overlaps(bins) == []
    assert min(b[0] for b in bins) >= m["x"] - 0.1 and max(b[0] + b[3] for b in bins) <= m["x"] + m["w"] + 0.1


def test_bins_keep_their_size_when_the_level_has_room(client, db, tmp_path):
    br = _bay(db, "GSC", depth=80)  # duas filas de 3
    _import(db, tmp_path, "GSC", [("D.03.03", 3)] + SUBS)
    bins = _bins(db, br)["bins"]
    assert [b[3] for b in bins] == [29.0] * 6 and _overlaps(bins) == []


def test_importing_again_keeps_the_level_chosen_for_the_bins(client, db, tmp_path):
    """D.03.03 no nível 03 e as bins dos sub-endereços levadas para o 04: importar o arquivo de novo não as traz de volta."""
    from models import LocationBin, StorageLocation
    from services.level_service import ensure_level

    br = _bay(db, "GSD")
    rows = [("D.03.03", 3)] + SUBS
    _import(db, tmp_path, "GSD", rows)
    sl = ensure_level(db, (br.id, None, "D", "03", "04")).id
    subs = [x.id for x in db.query(StorageLocation).filter_by(branch_id=br.id) if x.position]
    db.query(LocationBin).filter(LocationBin.location_id.in_(subs)).update({"shelf_level_id": sl})
    db.commit()
    before = sorted(_bins(db, br)["bins"])
    assert {b[9]: b[2] for b in before} == {a: 8.0 if a == "D-03-03" else 53.0 for a in ALL}
    _import(db, tmp_path, "GSD", rows)
    assert sorted(_bins(db, br)["bins"]) == before
    lvls = client.get(f"/layout/data?branch_id={br.id}&warehouse_id=none&aisle=D").json()["aisles"][0]["children"][0]["children"]
    assert {e["owner"] for n in lvls if n["code"] == "04" for e in n["lvl"]["extra"]} == ALL - {"D-03-03"}
