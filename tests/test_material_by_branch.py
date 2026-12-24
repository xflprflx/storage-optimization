"""Tipo de material por filial: o geral do produto e o próprio de cada filial (política de estoque)."""
import re
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, delete, inspect, select, text

from models import (BinType, Branch, LocationBin, MaterialTypeRule, Product, StockItem, StockPolicy, StorageLocation)
from routers.locations import linked_location_ids, location_contents
from routers.products import filtered_products
from routers.stock import filtered_stock
from services.material_service import branch_materials, material_types, save_material_rules
from services.occupancy_plan import build
from services.product_importer import ImportOptions, import_products
from services.site_service import load_demand


@pytest.fixture(autouse=True)
def _clean(db):
    yield
    db.rollback()
    db.execute(delete(MaterialTypeRule))
    db.commit()


def _seed(db, code: str):
    """Um SKU nas filiais 1 e 2: tipo geral "Ativo" e "Obsoleto" só na 2. Bins em que cabem 19 unidades a 80%."""
    b1, b2 = Branch(code=f"{code}1", name="Um"), Branch(code=f"{code}2", name="Dois")
    bt = BinType(code=f"{code}-B", name="B", height=Decimal(20), width=Decimal(30), length=Decimal(40))
    p = Product(sku=f"{code}-SKU", name="Item", material_type=f"{code} Ativo", height=Decimal(10), width=Decimal(10),
                length=Decimal(10), weight=Decimal("0.1"))
    db.add_all([b1, b2, bt, p])
    db.flush()
    locs = []
    for br, own in ((b1, ""), (b2, f"{code} Obsoleto")):
        loc = StorageLocation(branch_id=br.id, aisle="M", bay="01", level="1", position="1", compartment="",
                              address=f"{br.code}-01-1-1")
        db.add(loc)
        db.flush()
        db.add_all([LocationBin(location_id=loc.id, bin_type_id=bt.id, quantity=1),
                    StockItem(product_id=p.id, location_id=loc.id, quantity=Decimal(3)),
                    StockPolicy(branch_id=br.id, product_id=p.id, max_level=5, material_type=own)])
        locs.append(loc)
    db.commit()
    return p, b1, b2, locs


def test_plan_uses_the_type_of_the_branch(db):
    _p, b1, b2, locs = _seed(db, "MBA")
    save_material_rules(db, {"MBA Obsoleto": False})
    assert [r.new_max for r in build(db, b1.id, [locs[0].id], 80)["rows"]] == [19]
    row = build(db, b2.id, [locs[1].id], 80)["rows"][0]
    assert (row.new_max, row.blocked) == (5, True)
    # o tipo geral bloqueado não vale na filial que tem um tipo próprio permitido
    save_material_rules(db, {"MBA Obsoleto": True, "MBA Ativo": False})
    assert build(db, b1.id, [locs[0].id], 80)["rows"][0].new_max == 5
    assert build(db, b2.id, [locs[1].id], 80)["rows"][0].new_max == 19


def test_filters_and_lists(client, db):
    p, b1, b2, locs = _seed(db, "MBF")
    counts = dict(material_types(db))
    assert (counts["MBF Ativo"], counts["MBF Obsoleto"]) == (1, 1)
    skus = lambda **k: [x.sku for x in db.scalars(filtered_products(q="MBF-SKU", **k))]  # noqa: E731
    assert skus(material="MBF Ativo") == skus(material="MBF Obsoleto") == ["MBF-SKU"]  # sem filial: em qualquer uma
    assert skus(material="MBF Obsoleto", branch_id=b1.id) == [] and skus(material="MBF Ativo", branch_id=b2.id) == []
    assert skus(material="MBF Obsoleto", branch_id=b2.id) == ["MBF-SKU"]
    assert [x.sku for x in db.scalars(filtered_products(q="MBF Obsoleto", field="material"))] == ["MBF-SKU"]
    assert [s.location_id for s in db.scalars(filtered_stock({"material": "MBF Obsoleto"}))] == [locs[1].id]
    assert [s.location_id for s in db.scalars(filtered_stock({"material": "MBF Ativo"}))] == [locs[0].id]
    assert {r[0] for r in db.execute(linked_location_ids(material="MBF Obsoleto"))} == {locs[1].id}
    got = location_contents(db, [x.id for x in locs])
    assert [got[x.id][0]["material"] for x in locs] == ["MBF Ativo", "MBF Obsoleto"]
    for bid, mat in ((b1.id, "MBF Ativo"), (b2.id, "MBF Obsoleto"), ("", "MBF Ativo")):
        assert [d.material for d in load_demand(db, {"branch_id": str(bid), "sku": "MBF-SKU"})[0]] == [mat]
    for url in ("/products?q=MBF-SKU", f"/products/{p.id}", "/stock?sku=MBF-SKU&sort=material", "/material-types",
                "/locations?sku=MBF-SKU&sort=material&material=MBF+Obsoleto"):
        r = client.get(url)
        assert r.status_code == 200 and "MBF Obsoleto" in r.text, url


def test_locations_sorted_by_product(client, db):
    """Ordenar endereços por SKU ou tipo de material (saldo e endereço padrão) funciona no SQLite e no Postgres."""
    _p, b1, _b2, _locs = _seed(db, "MBO")
    for n, (sku, mat) in enumerate((("MBO-A", "MBO Zinco"), ("MBO-Z", "MBO Aco"), ("", "")), 2):
        loc = StorageLocation(branch_id=b1.id, aisle="M", bay="01", level="1", position=str(n), compartment="",
                              address=f"MBO1-01-1-{n}")
        db.add(loc)
        if sku:  # só o endereço padrão, sem saldo
            p = Product(sku=sku, name=sku, material_type=mat)
            db.add(p)
            db.flush()
            db.add(StockPolicy(branch_id=b1.id, product_id=p.id, default_location_id=loc.id))
    db.commit()
    for sort, want in (("sku", ["2", "1", "3", "4"]), ("material", ["3", "1", "2", "4"])):
        r = client.get(f"/locations?branch_id={b1.id}&sort={sort}")
        assert r.status_code == 200
        assert list(dict.fromkeys(re.findall(r"MBO1-01-1-(\d)", r.text))) == want, sort


def test_product_form_saves_type_by_branch(client, db):
    p, b1, b2, _locs = _seed(db, "MBC")
    form = {"sku": p.sku, "name": p.name, "material_type": "MBC Ativo", "height": "10", "width": "10", "length": "10",
            "weight": "0,1", "pol_idx": ["e0", "e1"], "pol_branch_e0": str(b1.id), "pol_branch_e1": str(b2.id),
            "pol_max_e0": "5", "pol_mat_e0": "mbc obsoleto", "pol_mat_e1": "MBC ativo"}
    assert client.post(f"/products/{p.id}/edit", data=form, follow_redirects=False).status_code == 303
    db.expire_all()
    assert branch_materials(db, [p.id]) == {p.id: {b1.id: "MBC Obsoleto"}}  # grafia já usada; igual ao geral = vazio
    assert 'name="pol_mat_e0" maxlength="60" list="materialTypes" value="MBC Obsoleto"' in client.get(f"/products/{p.id}/edit").text


def _import(db, tmp_path, lines, **opts):
    f = tmp_path / "p.csv"
    f.write_text("SKU;Tipo;Filial\n" + "\n".join(lines), encoding="utf-8")
    res = import_products(db, f, {"sku": 0, "material_type": 1, "branch_code": 2}, ImportOptions(**opts))
    assert res.error_count == 0
    db.expire_all()


def _types(db, sku: str) -> tuple:
    p = db.scalar(select(Product).where(Product.sku == sku))
    codes = dict(db.execute(select(Branch.id, Branch.code)).all())
    return p.material_type, {codes[b]: m for b, m in branch_materials(db, [p.id]).get(p.id, {}).items()}


def test_import_type_by_branch(db, tmp_path):
    _import(db, tmp_path, ["MBI-1;MBI Ativo;MBI1", "MBI-1;MBI Obsoleto;MBI2", "MBI-1;mbi ativo;MBI3"])
    assert _types(db, "MBI-1") == ("MBI Ativo", {"MBI2": "MBI Obsoleto"})
    # em outro arquivo: só a filial da linha muda
    _import(db, tmp_path, ["MBI-1;MBI Obsoleto;MBI1"])
    assert _types(db, "MBI-1") == ("MBI Ativo", {"MBI1": "MBI Obsoleto", "MBI2": "MBI Obsoleto"})
    _import(db, tmp_path, ["MBI-1;MBI Ativo;MBI2", "MBI-1;;MBI1"])  # tipo vazio não apaga
    assert _types(db, "MBI-1") == ("MBI Ativo", {"MBI1": "MBI Obsoleto"})
    # sem filial: o tipo geral; o próprio das filiais fica
    _import(db, tmp_path, ["MBI-1;MBI Novo;"])
    assert _types(db, "MBI-1") == ("MBI Novo", {"MBI1": "MBI Obsoleto"})
    _import(db, tmp_path, ["MBI-1;MBI Outro;MBI3"], update_existing=False)
    assert _types(db, "MBI-1") == ("MBI Novo", {"MBI1": "MBI Obsoleto"})


def test_import_single_branch_updates_the_general_type(db, tmp_path):
    _import(db, tmp_path, ["MBS-1;MBS Ativo;MBS1"])
    _import(db, tmp_path, ["MBS-1;MBS Obsoleto;MBS1"])  # o produto só está nesta filial: continua um tipo só
    assert _types(db, "MBS-1") == ("MBS Obsoleto", {})


def test_import_does_not_change_other_branch_without_type(db, tmp_path):
    p, b1, b2, _locs = _seed(db, "MBN")
    p.material_type = ""
    db.execute(StockPolicy.__table__.update().where(StockPolicy.product_id == p.id).values(material_type=""))
    db.commit()
    _import(db, tmp_path, ["MBN-SKU;MBN Obsoleto;MBN2"])
    assert _types(db, "MBN-SKU") == ("", {"MBN2": "MBN Obsoleto"})


def test_old_database_gains_the_column(tmp_path):
    from database import _add_missing_columns

    eng = create_engine(f"sqlite:///{tmp_path}/old.db")
    with eng.begin() as c:
        c.execute(text("CREATE TABLE stock_policies (id INTEGER PRIMARY KEY, branch_id INTEGER, product_id INTEGER, "
                       "min_level BIGINT, max_level BIGINT)"))
        c.execute(text("INSERT INTO stock_policies (id, branch_id, product_id) VALUES (1, 1, 1)"))
        _add_missing_columns(c)
        assert c.execute(text("SELECT material_type FROM stock_policies")).scalar() == ""
        assert "material_type" in {x["name"] for x in inspect(c).get_columns("stock_policies")}
