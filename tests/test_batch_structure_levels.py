"""Lote de endereços que não vai até o último nível do modelo de estrutura: a estante fica fiel ao modelo (os
níveis sem endereço viram reservados), na prévia e depois de gerar, para ajustar no mapa do estoque."""
import re
from decimal import Decimal


def _levels(client, bid, bay, preview=""):
    d = client.get(f"/layout/data?branch_id={bid}&warehouse_id=none&aisle=Q{'&preview=' + preview if preview else ''}").json()
    aisle = next(a for a in d["aisles"] if a["code"] == "Q")
    b = next(x for x in aisle["children"] if x["code"] == bay)
    return {lv["code"]: lv["lvl"]["reserved"] for lv in b["children"]}


def _form(bid, st_id, action):
    return {"branch_id": str(bid), "warehouse_id": "", "structure_type_id": str(st_id), "action": action,
            "aisle_type": "EXACT", "aisle_value": "Q",
            "bay_type": "NUMERIC", "bay_start": "1", "bay_end": "2", "bay_padding": "2",
            "level_type": "NUMERIC", "level_start": "1", "level_end": "3",
            "position_type": "NONE", "compartment_type": "NONE"}


def test_batch_below_the_top_level_keeps_the_structure_levels(client, db):
    from models import Branch, ShelfLevel, StorageLocation, StructureType

    br = Branch(code="BQL", name="BQL")
    st = StructureType(code="BQL-5N", name="5 níveis", kind="Prateleira", width=Decimal(100), depth=Decimal(50),
                       height=Decimal(220), levels=5, level_height=Decimal(40))
    db.add_all([br, st])
    db.commit()
    # prévia: os níveis 4 e 5 do modelo aparecem reservados nas estantes novas
    html = client.post("/locations/batch", data=_form(br.id, st.id, "preview")).text
    token = re.search(r"preview=([0-9a-f]{32})", html).group(1)
    assert _levels(client, br.id, "01", token) == {"1": False, "2": False, "3": False, "4": True, "5": True}
    # gerar: os níveis sem endereço são criados (reservados), com o vão do modelo
    html = client.post("/locations/batch", data=_form(br.id, st.id, "execute")).text
    assert "ficaram reservados" in html
    assert db.query(StorageLocation).filter_by(branch_id=br.id).count() == 6
    lv = {(x.bay, x.level): x for x in db.query(ShelfLevel).filter_by(branch_id=br.id)}
    assert sorted(lv) == [(b, str(n)) for b in ("01", "02") for n in range(1, 6)]
    assert float(lv[("01", "5")].height_cm) == 40.0
    assert _levels(client, br.id, "02") == {"1": False, "2": False, "3": False, "4": True, "5": True}


def test_batch_with_letter_levels_does_not_invent_numbered_levels(client, db):
    from models import Branch, ShelfLevel, StructureType

    br = Branch(code="BQA", name="BQA")
    st = StructureType(code="BQA-5N", name="5 níveis", kind="Prateleira", width=Decimal(100), depth=Decimal(50),
                       height=Decimal(220), levels=5, level_height=Decimal(40))
    db.add_all([br, st])
    db.commit()
    form = {**_form(br.id, st.id, "execute"), "level_type": "ALPHABETIC", "level_start": "A", "level_end": "C"}
    client.post("/locations/batch", data=form)
    assert {x.level for x in db.query(ShelfLevel).filter_by(branch_id=br.id)} <= {"A", "B", "C"}
