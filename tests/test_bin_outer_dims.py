"""Medidas internas × externas do tipo de bin: as internas (altura, largura, comprimento) são o espaço do conteúdo;
as externas (opcionais; vazias = as internas) são o espaço na prateleira e o desenho no 3D."""
from decimal import Decimal as D


def test_outer_dims_fall_back_to_inner_and_compartments_split_the_parent():
    from models import BinType

    bt = BinType(code="X", name="X", height=D(30), width=D(40), length=D(60))
    assert (bt.out_height, bt.out_width, bt.out_length) == (D(30), D(40), D(60))
    bt.ext_height, bt.ext_width, bt.ext_length = D(32), D(42), D(62)
    assert (bt.out_height, bt.out_width, bt.out_length) == (D(32), D(42), D(62))
    half = BinType(code="X/2", name="X/2", height=D(30), width=D(20), length=D(60), div_w=2, div_l=1)
    half.parent, half.parent_id = bt, 1
    assert half.out_width == D(21) and half.out_length == D(62) and half.out_height == D(32)  # uma célula do pai por fora


def test_shelf_capacity_uses_the_outer_size():
    from services.bin_optimizer import BinSpec
    from services.site_planner import SiteParams, StructureSpec, level_capacity

    s = StructureSpec(1, "E", "E", 100, 60, 200, 4, 40)
    prm = SiteParams(top_gap_cm=5)
    inner = BinSpec(1, "B", 30, 20, 60)
    assert level_capacity(inner, s, prm, None, 1) == 5  # 100 / 20
    outer = BinSpec(1, "B", 30, 20, 60, ext_h=35, ext_w=24, ext_l=60)
    assert level_capacity(outer, s, prm, None, 1) == 4  # 100 / 24
    assert level_capacity(BinSpec(1, "B", 30, 20, 60, ext_h=35.5), s, prm, None, 1) == 0  # 35,5 + 5 > 40
    assert outer.fw == 24 and outer.need_h == 35


def test_bin_type_form_saves_outer_dims_and_blocks_smaller_than_inner(client, db):
    from models import BinType

    base = {"code": "EXT-CX", "name": "Caixa ext", "height": "30", "width": "40", "length": "60"}
    r = client.post("/bin-types/new", data={**base, "ext_width": "38"}, follow_redirects=False)
    assert r.status_code == 422 and "Largura externa" in r.text
    r = client.post("/bin-types/new", data={**base, "ext_height": "32", "ext_width": "42", "ext_length": "62"},
                    follow_redirects=False)
    assert r.status_code == 303
    bt = db.query(BinType).filter_by(code="EXT-CX").one()
    try:
        assert (bt.ext_height, bt.ext_width, bt.ext_length) == (D(32), D(42), D(62))
        page = client.get(f"/bin-types/{bt.id}/edit").text
        assert 'name="ext_width"' in page and "42" in page
    finally:
        db.delete(bt)
        db.commit()


def test_3d_draws_the_bin_by_its_outer_size(db):
    from models import Branch, LocationBin, StorageLocation, StructureKind, StructureType, BinType
    from services.appearance import enrich
    from services.branch_layout import auto_layout, build, clean, layout_3d, scope_bays
    from services.structure_service import apply_structure

    br = Branch(code="EXT3D", name="EXT3D")
    k = StructureKind(name="EXT3D-E", notes="")
    bt = BinType(code="EXT3D-B", name="B", height=D(30), width=D(20), length=D(40), ext_height=D(33), ext_width=D(23),
                 ext_length=D(43))
    db.add_all([br, k, bt])
    db.flush()
    st = StructureType(code="EXT3D-S", name="S", kind=k.name, kind_id=k.id, width=D(100), depth=D(50), height=D(200),
                       levels=2, level_height=D(60))
    db.add(st)
    db.flush()
    loc = StorageLocation(branch_id=br.id, warehouse_id=None, aisle="A", bay="01", level="1", position="1",
                          compartment="", address="A-01-1-1")
    db.add(loc)
    db.flush()
    db.add(LocationBin(location_id=loc.id, bin_type_id=bt.id, quantity=2))
    db.flush()
    apply_structure(db, [(br.id, None, "A", "01")], st)
    bays = scope_bays(db, br.id, None)
    d = enrich(db, layout_3d(db, build(clean(auto_layout(bays)), bays, with_net=True), br.id, None))
    b = d["bins"][0]
    assert sorted([b[3], b[4]]) == [23, 43] and b[5] == 33  # por fora
    t = d["types"][b[6]]
    assert t["dims"] == {"in": [20, 40, 30], "out": [23, 43, 33]}
    db.rollback()
