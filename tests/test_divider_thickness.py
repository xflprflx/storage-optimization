"""Espessura das divisórias dos compartimentos: nas dimensões automáticas, cada compartimento desconta as divisórias
entre eles, nos dois sentidos (largura: colunas − 1; comprimento: fileiras − 1). O lugar na prateleira não muda."""
from decimal import Decimal as D


def test_derived_dims_discount_the_dividers():
    from models import BinType
    from services.bin_type_service import derived_dims, thick_error

    p = BinType(code="P", name="p", height=D(20), width=D(30), length=D(40), max_volume=D(24), max_weight=D(12))
    d0 = derived_dims(p, 2, 3)
    assert (d0["width"], d0["length"], d0["max_volume"]) == (D(15), D("13.3333"), D(4))
    d = derived_dims(p, 2, 3, D("0.5"))
    assert d["height"] == D(20) and d["width"] == D("14.75") and d["length"] == D(13)  # (30−0,5)/2 e (40−2×0,5)/3
    assert d["max_weight"] == D(2)
    assert d["max_volume"] == (D(4) * (D("14.75") * 2 / 30) * (D(13) * 3 / 40)).quantize(D("0.0001"))
    assert thick_error(p, 2, 3, D(1)) == "" and thick_error(p, 2, 1, D(30)) != ""


def test_form_saves_the_thickness_and_follows_the_parent(client, db):
    from models import BinType

    client.post("/bin-types/new", data={"code": "DV-P", "name": "pai", "height": "20", "width": "30", "length": "40"})
    par = db.query(BinType).filter_by(code="DV-P").one()
    base = {"code": "DV-C", "name": "comp", "parent_id": str(par.id), "div_w": "2", "div_l": "3"}
    r = client.post("/bin-types/new", data={**base, "div_thick": "30"}, follow_redirects=False)
    assert r.status_code == 422 and "Divisórias grossas demais" in r.text
    assert client.post("/bin-types/new", data={**base, "div_thick": "0,5"}, follow_redirects=False).status_code == 303
    c = db.query(BinType).filter_by(code="DV-C").one()
    assert c.dims_auto and c.div_thick == D("0.5") and (c.width, c.length, c.height) == (D("14.75"), D(13), D(20))
    assert 'name="div_thick"' in client.get(f"/bin-types/{c.id}/edit").text
    # a bin pai muda: o compartimento acompanha, ainda descontando as divisórias
    client.post(f"/bin-types/{par.id}/edit", data={"code": "DV-P", "name": "pai", "height": "20", "width": "40", "length": "40"})
    db.expire_all()
    c = db.query(BinType).filter_by(code="DV-C").one()
    assert c.width == D("19.75")
    # na prateleira, o compartimento continua ocupando a fração da bin pai (as divisórias ficam dentro dela)
    from services.bin_type_service import footprint_width

    assert abs(footprint_width(c) - 40 / 6) < 1e-9


def test_import_reads_the_thickness(db, tmp_path):
    from models import BinType
    from tests.test_structure_import import _run

    text = ("Código;Nome;Altura;Largura;Comprimento;Bin pai;Divisões na largura;Divisões no comprimento;"
            "Espessura da divisória (cm)\n"
            "DVI-P;pai;20;30;40;;;;\n"
            "DVI-C;comp;;;;DVI-P;2;3;0,5\n"
            "DVI-X;grossa;;;;DVI-P;2;1;40\n")
    res = _run(db, "bin_types", tmp_path, text)
    c = db.query(BinType).filter_by(code="DVI-C").one()
    assert c.div_thick == D("0.5") and (c.width, c.length) == (D("14.75"), D(13))
    assert db.query(BinType).filter_by(code="DVI-X").count() == 0 and res.errors
