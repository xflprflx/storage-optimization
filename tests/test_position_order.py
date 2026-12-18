"""Ordem das posições no nível (3D da filial): automática (como a numeração das estantes) ou fixa, da esquerda para a
direita ou da direita para a esquerda, visto do corredor."""
from decimal import Decimal as D

import pytest


@pytest.mark.parametrize("row, desc", [
    ({"orient": "h", "face": "+"}, False), ({"orient": "h", "face": "+", "rev": True}, True),  # automático
    ({"orient": "h", "face": "+", "pos": "l"}, False), ({"orient": "h", "face": "+", "pos": "r"}, True),
    ({"orient": "h", "face": "-", "pos": "l"}, True), ({"orient": "h", "face": "-", "pos": "r"}, False),
    ({"orient": "v", "face": "+", "pos": "l"}, True), ({"orient": "v", "face": "-", "pos": "l"}, False),
    ({"orient": "v", "face": "+", "pos": "r", "rev": True}, False),  # fixo: a numeração das estantes não muda
])
def test_which_end_position_01_goes(row, desc):
    from services.branch_layout import positions_desc

    assert positions_desc(row) is desc


def test_3d_bins_follow_the_row_position_order(db):
    from models import BinType, Branch, LocationBin, StorageLocation, StructureKind, StructureType
    from services.branch_layout import auto_layout, build, clean, layout_3d, scope_bays
    from services.structure_service import apply_structure

    br = Branch(code="POS3D", name="POS3D")
    k = StructureKind(name="POS3D-E", notes="")
    bt = BinType(code="POS3D-B", name="B", height=D(10), width=D(20), length=D(50))
    db.add_all([br, k, bt])
    db.flush()
    st = StructureType(code="POS3D-S", name="S", kind=k.name, kind_id=k.id, width=D(100), depth=D(50), height=D(200),
                       levels=2, level_height=D(60))
    db.add(st)
    db.flush()
    for i in (1, 2, 3):
        loc = StorageLocation(branch_id=br.id, aisle="A", bay="01", level="1", position=str(i), address=f"A-01-1-{i}")
        db.add(loc)
        db.flush()
        db.add(LocationBin(location_id=loc.id, bin_type_id=bt.id, quantity=1))
    db.flush()
    apply_structure(db, [(br.id, None, "A", "01")], st)
    bays = scope_bays(db, br.id, None)
    base = clean(auto_layout(bays))
    (row,) = base["rows"]
    assert (row["orient"], row["face"]) == ("h", "+")

    def xs(**opts):
        data = clean({**base, "rows": [{**row, **opts}]})
        d = layout_3d(db, build(data, bays), br.id, None)
        (m,) = d["modules"]
        return [round(b[0] - m["x"], 1) for b in sorted(d["bins"], key=lambda b: b[9])], m["w"]

    got, w = xs()
    assert got == [0.0, 20.0, 40.0]  # automático: 01 na ponta onde começa a numeração
    assert xs(rev=True)[0] == [w - 20, w - 40, w - 60]  # numeração invertida: as posições também
    assert xs(pos="l")[0] == [0.0, 20.0, 40.0]  # corredor em Y maior: a esquerda é X menor
    assert xs(pos="r")[0] == [w - 20, w - 40, w - 60]
    assert xs(pos="l", face="-")[0] == [w - 20, w - 40, w - 60]  # corredor do outro lado: a esquerda troca
    assert xs(pos="l", rev=True)[0] == [0.0, 20.0, 40.0]  # fixo: a numeração das estantes não muda as posições
    assert clean({**base, "rows": [{**row, "pos": "x"}]})["rows"][0].get("pos") is None
    db.rollback()
