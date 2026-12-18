"""Aparência 3D das embalagens: cadastro do modelo, prévia, as caixas do arranjo e o arranjo de várias bins (planta 3D
sob demanda)."""
import json
from decimal import Decimal

from services.appearance import LIBRARY_PACKS, look_of, suggest


def test_library_and_suggestion_by_name():
    assert {"carton", "bundle", "bag", "display", "tote", "drum"} <= set(LIBRARY_PACKS)
    assert suggest("pack", "Fardo 12 garrafas") == "bundle"
    assert suggest("pack", "Saco 25 kg") == "bag"
    assert suggest("pack", "Tambor 200 L") == "drum"
    assert suggest("pack", "CX-40") == "carton"
    assert suggest("pack", "Embalagem X") == "carton"  # nada combina: caixa de papelão
    look = look_of("pack", "", None, (30, 20, 40), "Saco 25 kg")
    assert look["model"] == "bag" and look["parts"]
    assert look_of("pack", "simple", None, (30, 20, 40), "Saco") is None  # desenho simples: a caixa lisa


def test_model_form_saves_the_look_and_preview(client, db):
    from models import PackagingModel

    r = client.post("/packaging-models/new", data={"code": "PLK-FD", "name": "Fardo", "height": "20", "width": "30",
                                                    "length": "40", "look_model": "bundle"}, follow_redirects=False)
    assert r.status_code == 303
    m = db.query(PackagingModel).filter_by(code="PLK-FD").one()
    assert m.look_model == "bundle" and m.appearance is None
    code = {"parts": [{"w": 1, "h": 0.9, "d": 1, "color": "#c8a165"}, {"y": 0.9, "w": 1, "h": 0.1, "d": 1, "color": "#ffffff"}]}
    r = client.post(f"/packaging-models/{m.id}/edit", data={"code": "PLK-FD", "name": "Fardo", "height": "20",
                                                           "width": "30", "length": "40", "look_model": "custom",
                                                           "look_code": json.dumps(code)}, follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    m = db.get(PackagingModel, m.id)
    assert m.look_model == "custom" and len(m.appearance["parts"]) == 2
    html = client.get(f"/packaging-models/{m.id}/edit").text
    assert 'name="look_model"' in html and 'name="look_code"' in html and "#c8a165" in html
    pv = client.post("/appearance/preview", json={"kind": "pack", "model": "", "w": 30, "h": 20, "d": 40,
                                                  "name": "Display de balcão"}).json()
    assert pv["auto"] == "display" and pv["look"]["model"] == "display" and not pv["error"]


def _setup(db, c):
    from models import BinType, Branch, PackagingModel, Product, ProductPackaging

    br = Branch(code=f"{c}", name="L", unitization="cases")
    bt = BinType(code=f"{c}-B", name="B", height=Decimal(40), width=Decimal(60), length=Decimal(40), store_as="cases")
    m = PackagingModel(code=f"{c}-SC", name="Saco", height=Decimal(20), width=Decimal(30), length=Decimal(20),
                       look_model="bag")
    p1 = Product(sku=f"{c}-1", name="A", height=Decimal(10), width=Decimal(10), length=Decimal(10))
    p2 = Product(sku=f"{c}-2", name="B", height=Decimal(10), width=Decimal(10), length=Decimal(10))
    k1 = ProductPackaging(model=m, name=f"{c}-SC", inner_qty=12)
    m2 = PackagingModel(code=f"{c}-F2", name="Fardo", height=Decimal(20), width=Decimal(30), length=Decimal(20))
    k2 = ProductPackaging(model=m2, name=f"{c}-F2", inner_qty=12)
    p1.packagings.append(k1)
    p2.packagings.append(k2)
    k1.branches.append(br)
    k2.branches.append(br)
    db.add_all([br, bt, m, m2, p1, p2])
    db.commit()
    return br, bt


def test_arrangement_boxes_carry_the_pack_look(db):
    from routers.packing import bin_arrangement

    br, bt = _setup(db, "PLA")
    arr = bin_arrangement(db, bt.id, [("PLA-1", 24)], branch=br.id)
    (it,) = arr.items
    assert it.unit and it.real == 2 and it.look["model"] == "bag"  # o modelo da embalagem
    assert arr.as_json()["items"][0]["look"]["model"] == "bag"
    arr = bin_arrangement(db, bt.id, [("PLA-2", 24)], branch=br.id)
    assert arr.items[0].look["model"] == "bundle"  # modelo automático: pelo nome, "Fardo"
    br.unitization = "off"
    db.commit()
    arr = bin_arrangement(db, bt.id, [("PLA-1", 24)], branch=br.id)
    assert all(i.look is None for i in arr.items)  # unidades soltas: sem embalagem


def test_many_bins_at_once_with_a_box_limit(client, db, monkeypatch):
    import routers.packing as rp

    br, bt = _setup(db, "PLM")
    body = {"br": br.id, "bins": [{"bt": bt.id, "seq": 1, "i": [["PLM-1", 24]]}, {"bt": bt.id, "i": []},
                                  {"bt": bt.id, "i": [["PLM-2", 12], ["PLM-1", "x"]]}]}
    r = client.post("/packing/many", json=body).json()
    assert r["limit"] == rp.MANY_BOXES and r["capped"] is False and r["boxes"] == 3
    a, empty, c = r["bins"]
    assert empty is None and a["items"][0]["look"]["model"] == "bag" and c["items"][0]["look"]["model"] == "bundle"
    monkeypatch.setattr(rp, "MANY_BOXES", 2)
    r = client.post("/packing/many", json=body).json()
    assert r["capped"] is True and r["boxes"] == 2 and r["bins"][0] is not None and r["bins"][2] is None
