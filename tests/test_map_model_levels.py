"""Mapa do estoque: os níveis do modelo de estrutura que a estante ainda não tem no cadastro aparecem, como no 3D."""
from decimal import Decimal

import pytest

VAOS = [31.5, 31.4, 31.6, 31.8, 31.0]  # modelo EST-0.25X1.0-06: 6 níveis, o de cima com o vão útil (31,5)


@pytest.fixture()
def shelf(client):
    """Estante H-08 com os níveis 01 a 05 cadastrados, ligada a um modelo de 6 níveis (o "06" não existe)."""
    from database import SessionLocal
    from models import BayStructure, Branch, ShelfLevel, StorageLocation, StructureKind, StructureType

    with SessionLocal() as db:
        br = Branch(code="MML", name="Níveis do modelo")
        kd = StructureKind(name="Mini Porta Palete MML", beam_cm=Decimal("2.5"))
        db.add_all([br, kd])
        db.flush()
        st = StructureType(code="MML-06", name="0,25 x 1,0 06 níveis", kind=kd.name, kind_id=kd.id, width=Decimal(91),
                           depth=Decimal(25), height=Decimal(220), levels=6, level_height=Decimal("31.5"),
                           first_level_cm=Decimal(6), level_heights=VAOS)
        db.add(st)
        db.flush()
        db.add(BayStructure(branch_id=br.id, aisle="H", bay="08", structure_type_id=st.id))
        for lv in ("01", "02", "03", "04", "05"):
            db.add(StorageLocation(branch_id=br.id, aisle="H", bay="08", level=lv, position="01", compartment="",
                                   address=f"MML-H-08-{lv}-01"))
            db.add(ShelfLevel(branch_id=br.id, aisle="H", bay="08", level=lv, notes="", direct=True))
        db.commit()
        ids = {"b": br.id, "st": st.id, "kd": kd.id}
    yield ids
    with SessionLocal() as db:
        for m in (BayStructure, ShelfLevel, StorageLocation):
            db.query(m).filter_by(branch_id=ids["b"]).delete(synchronize_session=False)
        db.query(Branch).filter_by(id=ids["b"]).delete()
        db.query(StructureType).filter_by(id=ids["st"]).delete()
        db.query(StructureKind).filter_by(id=ids["kd"]).delete()
        db.commit()


def _levels(client, bid):
    r = client.get(f"/layout/data?branch_id={bid}&warehouse_id=none")
    assert r.status_code == 200, r.text
    return [(n["code"], n["lvl"]["model"], n["lvl"]["reserved"], n["lvl"]["height"])
            for n in r.json()["aisles"][0]["children"][0]["children"]]


def test_map_shows_the_model_level_missing_in_the_bay(client, shelf):
    assert _levels(client, shelf["b"]) == [
        ("01", False, False, 31.5), ("02", False, False, 31.4), ("03", False, False, 31.6), ("04", False, False, 31.8),
        ("05", False, False, 31.0), ("06", True, True, 31.5)]


def test_create_the_model_level_from_the_map(client, shelf):
    r = client.post("/layout/edit/bay/level", json={"branch_id": shelf["b"], "warehouse_id": "none",
                                                    "bays": [["H", "08"]], "code": "06"})
    assert r.status_code == 200 and r.json()["level"] == "success", r.text
    assert _levels(client, shelf["b"])[-1] == ("06", False, True, 31.5)


def test_bay_with_fewer_and_taller_levels_gets_no_extra_level(client, db, shelf):
    """Recomposta: 5 níveis de 40 cm ocupam a altura toda (6 + 5 × 40 + 4 × 2,5 = 216 de 220 cm)."""
    from models import ShelfLevel

    db.query(ShelfLevel).filter_by(branch_id=shelf["b"]).update({"height_cm": Decimal(40)})
    db.commit()
    assert [(c, h) for c, _m, _r, h in _levels(client, shelf["b"])] == [(f"0{i}", 40.0) for i in range(1, 6)]


@pytest.mark.parametrize("have, n, out", [
    (["01", "02", "03", "04", "05"], 6, ["06"]),
    (["01", "02", "04"], 4, ["03"]),
    (["2", "3"], 3, ["1"]),
    (["10", "20"], 3, ["21"]),
    (["99"], 2, ["100"]),
    (["A", "B"], 3, ["1"]),
    (["01", "01D1", "02"], 3, ["03"]),
    (["1", "01", "02"], 3, ["03"]),
    (["1", "2", "3"], 2, []),
])
def test_missing_level_codes(have, n, out):
    from services.structure_service import missing_level_codes

    assert missing_level_codes(have, n) == out
