"""Palete no chão: o modelo 3D do tipo desenha o palete de cada nível; aplicar a estrutura numa estante cujos endereços
usam outro código de nível (ex.: "99") não cria um nível a mais (o "aéreo")."""
import json
from decimal import Decimal as D

from sqlalchemy import select

PALLET = {"parts": [{"shape": "box", "x": 0, "y": 0, "z": 0, "w": 0.12, "h": 0.84, "d": 1, "color": "#f2f2f2",
                     "repeat": {"count": 3, "dx": 0.44}},
                    {"shape": "box", "x": 0, "y": 0.84, "z": 0, "w": 1, "h": 0.16, "d": 1, "color": "#f4f4f4"}]}


def _bay(db, code, kind):
    from models import Branch, StorageLocation, StructureKind, StructureType

    k = db.scalar(select(StructureKind).where(StructureKind.name == kind))
    br = Branch(code=code, name=code)
    db.add(br)
    db.flush()
    st = StructureType(code=f"{code}-P", name="Palete 50x50", kind=k.name, kind_id=k.id, width=D(50), depth=D(50),
                       height=D(220), levels=1, level_height=D(200))
    db.add_all([st, StorageLocation(branch_id=br.id, aisle="Z", bay="99", level="99", position="99",
                                    address="Z.99.99.99")])
    db.flush()
    return br, st, k


def _levels(db, br):
    from models import ShelfLevel

    return sorted(s.level for s in db.scalars(select(ShelfLevel).where(ShelfLevel.branch_id == br.id)))


def test_address_level_code_takes_the_structure_level_and_reapply_cleans_the_extra(db):
    from models import ShelfLevel
    from services.branch_layout import auto_layout, build, clean, layout_3d, scope_bays
    from services.structure_service import apply_structure

    br, st, _k = _bay(db, "FLP1", "Palete no chão")
    stats = apply_structure(db, [(br.id, None, "Z", "99")], st)
    assert _levels(db, br) == ["99"] and stats["levels_created"] == 0
    bays = scope_bays(db, br.id, None)
    (m,) = layout_3d(db, build(clean(auto_layout(bays)), bays), br.id, None)["modules"]
    assert [lv["z"] for lv in m["levels"]] == [0.0]  # um nível só: nada no alto
    # base com o nível a mais de uma aplicação anterior: reaplicar tira o vazio criado pela estrutura
    db.add(ShelfLevel(branch_id=br.id, aisle="Z", bay="99", level="01", notes=f"Estrutura {st.code}"))
    db.add(ShelfLevel(branch_id=br.id, aisle="Z", bay="98", level="02", notes="reservado para o inventário"))
    db.flush()
    apply_structure(db, [(br.id, None, "Z", "99"), (br.id, None, "Z", "98")], st)
    assert _levels(db, br) == ["02", "99"]  # o com observação do usuário fica
    st.levels = 3
    apply_structure(db, [(br.id, None, "Z", "99")], st)
    assert _levels(db, br) == ["01", "02", "02", "99"]  # faltavam 2: criados (Z-98 continua com o seu "02")
    db.rollback()


def test_floor_kind_look_is_the_pallet_of_each_level(client, db):
    from services.appearance import enrich, floor_look

    br, st, k = _bay(db, "FLP2", "Palete no chão")
    assert floor_look(db, st) is None  # automático: o palete de madeira próprio do 3D
    k.look_model, k.appearance = "simple", None
    assert floor_look(db, st) is None
    from services.appearance import parse

    k.look_model = "custom"
    k.appearance = parse(json.dumps(PALLET), None, structure=True)[0]
    db.flush()
    look = floor_look(db, st)
    assert look["pal"] == 14.0 and len(look["parts"]) == 4
    data = enrich(db, {"structs": [{"id": st.id, "floor": True}], "types": [], "modules": [], "bins": []})
    assert data["structs"][0]["look"]["pal"] == 14.0
    db.rollback()


def test_stock_without_bin_sits_on_the_pallet(db):
    """O saldo sem bin (direto na estrutura ou o bloco de alerta) começa no topo do palete, não dentro dele, e não
    passa do vão da camada (em cima dela está o palete seguinte)."""
    from models import Product, ShelfLevel, StockItem, StorageLocation
    from services.branch_layout import PALLET_H, auto_layout, build, clean, layout_3d, scope_bays
    from services.structure_service import apply_structure

    br, st, _k = _bay(db, "FLP3", "Palete no chão")
    st.levels, st.level_height, st.level_heights = 2, D(100), [100, 100]
    prod = Product(sku="FLP3-P", name="p", height=D(10), width=D(10), length=D(10))
    top = StorageLocation(branch_id=br.id, aisle="Z", bay="99", level="100", position="99", address="Z.99.100.99")
    db.add_all([prod, top])
    db.flush()
    low = db.scalar(select(StorageLocation).where(StorageLocation.address == "Z.99.99.99",
                                                  StorageLocation.branch_id == br.id))
    db.add_all([StockItem(location_id=x.id, product_id=prod.id, quantity=D(40)) for x in (low, top)])
    apply_structure(db, [(br.id, None, "Z", "99")], st, create_levels=True)
    for direct in (False, True):
        for sl in db.scalars(select(ShelfLevel).where(ShelfLevel.branch_id == br.id)):
            sl.direct = direct
        db.flush()
        bays = scope_bays(db, br.id, None)
        raw = layout_3d(db, build(clean(auto_layout(bays)), bays), br.id, None)
        zs = [(lv["z"], lv["h"]) for lv in raw["modules"][0]["levels"]]
        blocks = sorted((b[2], b[5]) for b in raw["bins"])
        assert len(blocks) == 2 and all(raw["types"][b[6]].get("direct" if direct else "check") for b in raw["bins"])
        assert blocks == [(z + PALLET_H, h - PALLET_H) for z, h in zs]
    db.rollback()
