"""Modelo de estrutura e paletes no chão pelo cadastro do endereço: um só passo (sem Capacidade dos níveis), inclusive
em endereço sem nível; lado a lado, empilhado, duplicado e em massa pela lista."""
from decimal import Decimal as D

from sqlalchemy import select


def _setup(db, code, kind="Palete no chão", levels=1, vao=200):
    from models import BinType, Branch, StructureKind, StructureType

    k = db.scalar(select(StructureKind).where(StructureKind.name == kind))
    br = Branch(code=code, name=code)
    st = StructureType(code=f"{code}-P", name="Palete 50x50", kind=k.name, kind_id=k.id, width=D(50), depth=D(50),
                       height=D(220), levels=levels, level_height=D(vao))
    bt = BinType(code=f"{code}-B", name="Caixa", height=D(40), width=D(50), length=D(50))
    db.add_all([br, st, bt])
    db.commit()
    return br.id, st.id, bt.id


def _post(client, url, **data):
    r = client.post(url, data=data, follow_redirects=False)
    return r


def _module(db, bid):
    from services.branch_layout import auto_layout, build, clean, layout_3d, scope_bays

    db.expire_all()
    bays = scope_bays(db, bid, None)
    return layout_3d(db, build(clean(auto_layout(bays)), bays), bid, None)["modules"]


def _link(db, bid, bay="10"):
    from models import BayStructure

    db.expire_all()
    return db.scalar(select(BayStructure).where(BayStructure.branch_id == bid, BayStructure.bay == bay))


def _levels(db, bid, bay="10"):
    from models import ShelfLevel

    db.expire_all()
    return [(s.level, float(s.height_cm)) for s in db.scalars(select(ShelfLevel).where(
        ShelfLevel.branch_id == bid, ShelfLevel.bay == bay).order_by(ShelfLevel.level))]


def _loc(db, bid, bay="10"):
    from models import StorageLocation

    return db.scalar(select(StorageLocation.id).where(StorageLocation.branch_id == bid, StorageLocation.bay == bay))


def test_two_pallets_side_by_side_in_one_step(client, db):
    from models import LevelCapacity, ShelfLevel

    bid, sid, tid = _setup(db, "BF1")
    r = _post(client, "/locations/new", branch_id=bid, aisle="H", bay="10", structure_type_id=sid, pallets_wide=2)
    assert r.status_code == 303
    ln = _link(db, bid)
    assert (ln.structure_type_id, ln.pallets_wide, ln.pallet_layers) == (sid, 2, None)
    assert _levels(db, bid) == [("1", 200.0)]
    (m,) = _module(db, bid)
    assert (m["w"], m["d"], m["pw"]) == (100.0, 50.0, 2)
    cap = db.scalar(select(LevelCapacity.max_bins).join(ShelfLevel, ShelfLevel.id == LevelCapacity.shelf_level_id)
                    .where(ShelfLevel.branch_id == bid, LevelCapacity.bin_type_id == tid))
    assert cap == 2  # uma caixa de 50 cm em cada palete


def test_stacked_layers_split_the_model_space_or_use_the_height(client, db):
    bid, sid, _t = _setup(db, "BF2")
    _post(client, "/locations/new", branch_id=bid, aisle="H", bay="10", structure_type_id=sid, pallets_wide=1, pallet_layers=2)
    assert _levels(db, bid) == [("1", 100.0), ("2", 100.0)]
    (m,) = _module(db, bid)
    assert [lv["z"] for lv in m["levels"]] == [0.0, 100.0] and "pw" not in m
    url = f"/locations/{_loc(db, bid)}/edit"
    base = dict(branch_id=bid, aisle="H", bay="10", structure_type_id=sid, pallets_wide=1)
    _post(client, url, **base, pallet_layers=3, layer_cm="60")
    assert _levels(db, bid) == [("1", 60.0), ("2", 60.0), ("3", 60.0)]
    page = client.get(url).text
    assert 'name="layer_cm" id="bfLayerCm" data-u="cm" inputmode="decimal" value="60"' in page
    r = _post(client, url, **base, pallet_layers=4, layer_cm="60")  # 240 cm num modelo de 220
    assert r.status_code == 422 and "passa da altura total do modelo (220 cm)" in r.text
    _post(client, url, **base, pallet_layers=1)
    assert _levels(db, bid) == [("1", 200.0)]
    (m,) = _module(db, bid)
    assert [lv["z"] for lv in m["levels"]] == [0.0]


def test_fewer_layers_than_the_model(client, db):
    bid, sid, _t = _setup(db, "BF3", levels=2, vao=100)
    _post(client, "/locations/new", branch_id=bid, aisle="H", bay="10", structure_type_id=sid, pallet_layers=1)
    assert _link(db, bid).pallet_layers == 1 and _levels(db, bid) == [("1", 200.0)]
    (m,) = _module(db, bid)
    assert len(m["levels"]) == 1


def test_saving_without_change_keeps_adjusted_levels_and_only_the_width_too(client, db):
    from models import ShelfLevel

    bid, sid, _t = _setup(db, "BF4", levels=2, vao=100)
    _post(client, "/locations/new", branch_id=bid, aisle="H", bay="10", structure_type_id=sid, pallets_wide=1, pallet_layers=2)
    db.scalar(select(ShelfLevel).where(ShelfLevel.branch_id == bid, ShelfLevel.level == "1")).height_cm = D(70)
    db.commit()
    url = f"/locations/{_loc(db, bid)}/edit"
    base = dict(branch_id=bid, aisle="H", bay="10", structure_type_id=sid, pallet_layers=2)
    _post(client, url, **base, pallets_wide=1)
    assert _levels(db, bid) == [("1", 70.0), ("2", 100.0)]
    _post(client, url, **base, pallets_wide=3)
    assert _levels(db, bid) == [("1", 70.0), ("2", 100.0)] and _link(db, bid).pallets_wide == 3
    _post(client, url, branch_id=bid, aisle="H", bay="10")  # envio sem o campo: não mexe
    assert _link(db, bid).pallets_wide == 3
    _post(client, url, branch_id=bid, aisle="H", bay="10", structure_type_id="")
    assert _link(db, bid) is None


def test_duplicate_brings_the_model_and_new_address_does_not_reset_the_bay(client, db):
    bid, sid, _t = _setup(db, "BF5")
    _post(client, "/locations/new", branch_id=bid, aisle="H", bay="10", structure_type_id=sid, pallets_wide=2)
    page = client.get(f"/locations/new?copy={_loc(db, bid)}").text
    assert f'<option value="{sid}" data-floor="1" data-levels="1" data-width="50.0" selected>' in page
    assert 'name="pallets_wide" id="bfWide" value="2"' in page
    _post(client, "/locations/new", branch_id=bid, aisle="J", bay="10", level="1", position="1", structure_type_id=sid, pallets_wide=2)
    _post(client, "/locations/new", branch_id=bid, aisle="J", bay="10", level="1", position="2", structure_type_id="")
    from models import BayStructure

    db.expire_all()
    assert db.scalar(select(BayStructure.pallets_wide).where(BayStructure.branch_id == bid, BayStructure.aisle == "J")) == 2


def test_model_needs_the_bay_and_valid_numbers(client, db):
    bid, sid, _t = _setup(db, "BF6")
    r = _post(client, "/locations/new", branch_id=bid, aisle="H", structure_type_id=sid)
    assert r.status_code == 422 and "informe a Estante" in r.text
    r = _post(client, "/locations/new", branch_id=bid, aisle="H", bay="10", structure_type_id=sid, pallets_wide=0)
    assert r.status_code == 422 and "informe um número de 1 a 100" in r.text


def test_apply_in_bulk_from_the_list_and_from_levels_without_level(client, db):
    bid, sid, _t = _setup(db, "BF7")
    for bay in ("10", "12", "14"):
        _post(client, "/locations/new", branch_id=bid, aisle="H", bay=bay)
    _post(client, "/locations/structure", ids=[_loc(db, bid, "10"), _loc(db, bid, "12")], st_scope="selected",
          structure_type_id=sid, pallets_wide=2)
    assert [_link(db, bid, b).pallets_wide for b in ("10", "12")] == [2, 2] and _link(db, bid, "14") is None
    _post(client, "/locations/structure", st_scope="filtered", f_branch_id=bid, structure_type_id=sid)  # em branco: mantém
    assert [_link(db, bid, b).pallets_wide for b in ("10", "12", "14")] == [2, 2, 1]
    _post(client, "/locations/structure", st_scope="filtered", f_branch_id=bid, structure_type_id="remove")
    assert _link(db, bid, "10") is None
    # Capacidade dos níveis → Aplicar modelo: a estante só com endereço sem nível também entra
    from models import ShelfLevel

    for sl in db.scalars(select(ShelfLevel).where(ShelfLevel.branch_id == bid)):
        db.delete(sl)
    db.commit()
    _post(client, "/levels/structure", f_branch_id=bid, f_warehouse_id="none", s_aisle="H", s_bay="14", structure_type_id=sid,
          set_heights="1")
    assert _link(db, bid, "14").structure_type_id == sid and _levels(db, bid, "14") == [("1", 200.0)]


def test_other_structures_ignore_pallets_and_model_edit_keeps_layers(client, db):
    from models import StructureType
    from services.structure_service import sync_structure

    bid, sid, _t = _setup(db, "BF8", kind="Estante", levels=2, vao=100)
    _post(client, "/locations/new", branch_id=bid, aisle="H", bay="10", structure_type_id=sid, pallets_wide=4, pallet_layers=9)
    ln = _link(db, bid)
    assert (ln.pallets_wide, ln.pallet_layers) == (1, None) and len(_levels(db, bid)) == 2
    bid, sid, _t = _setup(db, "BF9")
    _post(client, "/locations/new", branch_id=bid, aisle="H", bay="10", structure_type_id=sid, pallet_layers=2)
    st = db.get(StructureType, sid)
    st.level_height = D(180)
    sync_structure(db, st, [200.0], 50.0)
    db.commit()
    assert _levels(db, bid) == [("1", 90.0), ("2", 90.0)]


def test_floor_kind_by_name_has_no_columns(db):
    from models import StructureKind, StructureType
    from services.structure_kinds import column_of

    k = StructureKind(name="Palete no chão BF", floor=False, look_model="custom", appearance={"parts": [
        {"shape": "box", "x": 0, "y": 0, "z": 0, "w": 0.12, "h": 0.84, "d": 1, "color": "#f2f2f2"}]})
    db.add(k)
    db.flush()
    st = StructureType(code="BF-COL", name="P", kind=k.name, kind_id=k.id, width=D(50), depth=D(50), height=D(220),
                       levels=1, level_height=D(200))
    assert column_of(db, st, k) == (0.0, None)
    db.rollback()
