"""O que está em uso numa filial que o usuário não acessa não sai (nem dá erro 500): tipo de bin, armazém e modelo de
estrutura, na exclusão simples, em lote e na sincronização por planilha. A mensagem não diz qual é a filial."""
from html import unescape
from urllib.parse import unquote_plus

import pytest

from tests.test_multicompany import _login

HIDE, SEE = "HBUOCULTA", "HBUVISTA"


@pytest.fixture(scope="module")
def setup(client):
    from database import SessionLocal
    from models import (BayStructure, BinContent, BinType, Branch, LevelCapacity, LocationBin, Product, ShelfLevel, StockItem,
                        StorageLocation, StructureType, Warehouse)

    with SessionLocal() as db:
        a, b = Branch(code=SEE, name="Vista"), Branch(code=HIDE, name=f"Filial {HIDE}")
        shared, linked, own = (Warehouse(code=f"HBU-{c}", name=c) for c in ("COMUM", "LIGADO", "MEU"))
        shared.branches, linked.branches, own.branches = [a, b], [a, b], [a]
        d = dict(height=20, width=30, length=40)
        types = {k: BinType(code=f"HBU-{k}", name=k, **d) for k in ("USADO", "LIMITE", "LIVRE", "PAI")}
        st, st2 = (StructureType(code=f"HBU-{k}", name=k, width=100, depth=50, height=200, levels=3, level_height=50) for k in ("EST", "EST2"))
        db.add_all([a, b, shared, linked, own, st, st2, *types.values()])
        db.flush()
        types["FILHO"] = BinType(code="HBU-FILHO", name="FILHO", height=20, width=30, length=19, parent_id=types["PAI"].id)
        loc = StorageLocation(branch_id=b.id, warehouse_id=shared.id, aisle="H", bay="01", level="1", address=f"{HIDE}-01")
        lv = ShelfLevel(branch_id=b.id, warehouse_id=shared.id, aisle="H", bay="01", level="1")
        p = Product(sku="HBU-1", name="Produto")
        db.add_all([types["FILHO"], loc, lv, p])
        db.flush()
        db.add_all([LocationBin(location_id=loc.id, bin_type_id=types[k].id, quantity=1) for k in ("USADO", "FILHO")])
        db.add_all([StockItem(location_id=loc.id, product_id=p.id, quantity=7),
                    BinContent(location_id=loc.id, bin_type_id=types["USADO"].id, seq=1, product_id=p.id, quantity=7),
                    LevelCapacity(shelf_level_id=lv.id, bin_type_id=types["LIMITE"].id, max_bins=3, manual_bins=3),
                    LevelCapacity(shelf_level_id=lv.id, bin_type_id=types["LIVRE"].id, max_bins=9, calc_bins=9),
                    BayStructure(branch_id=b.id, warehouse_id=shared.id, aisle="H", bay="01", structure_type_id=st.id)])
        db.commit()
        out = {"a": a.id, "b": b.id, "st": st.id, "st2": st2.id, **{k: t.id for k, t in types.items()},
               **{w.name: w.id for w in (shared, linked, own)}}
    r = client.post("/users/new", data={"username": "hbu_user", "password": "filSenha123", "branch_scope": "some",
                                        "branch_ids": [str(out["a"])]}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return {**out, "c": _login("hbu_user", "filSenha123")}


def _hidden(db, setup) -> tuple:
    """Tudo o que a filial oculta usa."""
    from models import BayStructure, BinContent, LevelCapacity, LocationBin, StorageLocation, branch_warehouse

    db.expire_all()
    loc = db.query(StorageLocation).filter_by(branch_id=setup["b"]).one()
    return (loc.warehouse_id, sorted((x.bin_type_id, x.quantity) for x in db.query(LocationBin).filter_by(location_id=loc.id)),
            [(x.bin_type_id, x.quantity) for x in db.query(BinContent).filter_by(location_id=loc.id)],
            [(x.bin_type_id, x.manual_bins) for x in db.query(LevelCapacity).filter(LevelCapacity.manual_bins.is_not(None))],
            [x.structure_type_id for x in db.query(BayStructure).filter_by(branch_id=setup["b"])],
            sorted(w for _b, w in db.execute(branch_warehouse.select().where(branch_warehouse.c.branch_id == setup["b"]))))


@pytest.mark.parametrize("url,key", [("/bin-types/{}/delete", "USADO"), ("/bin-types/{}/delete", "LIMITE"),
                                     ("/warehouses/{}/delete", "COMUM"), ("/warehouses/{}/delete", "LIGADO"),
                                     ("/structures/{}/delete", "st")])
def test_deleting_one(setup, db, url, key):
    before = _hidden(db, setup)
    r = setup["c"].post(url.format(setup[key]), follow_redirects=False)
    msg = unquote_plus(r.headers["location"])
    assert r.status_code == 303 and "em uso em filial que você não acessa" in msg and HIDE not in msg
    assert _hidden(db, setup) == before


@pytest.mark.parametrize("kind,keys", [("bin_types", ["USADO", "LIMITE", "PAI", "FILHO"]), ("warehouses", ["COMUM", "LIGADO"]),
                                       ("structures", ["st"])])
def test_deleting_many_even_with_the_related(setup, db, kind, keys):
    before = _hidden(db, setup)
    ids = [str(setup[k]) for k in keys]
    page = setup["c"].post(f"/bulk-delete/{kind}/preview", data={"ids": ids})
    text = unescape(page.text)
    assert page.status_code == 200 and "está em uso em filial que você não acessa" in text and HIDE not in text
    r = setup["c"].post(f"/bulk-delete/{kind}/run", data={"ids": ids, "cascade": "1"}, follow_redirects=False)
    assert f"{len(ids)} não pode(m) ser excluído(s)" in unquote_plus(r.headers["location"])
    assert _hidden(db, setup) == before


def test_syncing_from_a_file(setup, db):
    from services import branch_scope
    from services.import_sync import sync_bin_types, sync_warehouses

    before = _hidden(db, setup)
    tok = branch_scope.set_allowed([setup["a"]])
    try:
        _n, notes = sync_bin_types(db, set())
        _c, notes2 = sync_warehouses(db, {setup["LIGADO"]}, {setup["LIGADO"]: {setup["a"]}})
        db.flush()
    finally:
        branch_scope.reset(tok)
    text = " ".join([*notes, *notes2])
    assert "HBU-USADO" in text and "HBU-LIMITE" in text and "HBU-COMUM" in text and HIDE not in text
    from models import BinType

    assert db.get(BinType, setup["LIVRE"]) is None  # só a capacidade calculada: não conta como uso
    assert _hidden(db, setup) == before
    db.rollback()


def test_the_list_does_not_name_the_hidden_branch(setup, client):
    for page in ("/warehouses", f"/warehouses/{setup['COMUM']}/edit", "/bin-types", "/structures"):
        text = setup["c"].get(page).text
        assert HIDE not in text, page
    assert SEE in setup["c"].get("/warehouses").text
    assert HIDE in client.get("/warehouses").text  # o administrador vê as duas


def test_saving_a_shared_warehouse_keeps_the_hidden_link(setup, db):
    before = _hidden(db, setup)
    r = setup["c"].post(f"/warehouses/{setup['LIGADO']}/edit", data={"code": "HBU-LIGADO", "name": "LIGADO",
                                                                     "branch_ids": [str(setup["a"])]}, follow_redirects=False)
    assert r.status_code == 303 and _hidden(db, setup) == before


def test_what_nobody_uses_can_still_be_deleted(setup, db):
    from models import BinType, StructureType, Warehouse

    for url in (f"/bin-types/{setup['LIVRE']}/delete", f"/warehouses/{setup['MEU']}/delete", f"/structures/{setup['st2']}/delete"):
        assert "excluído" in unquote_plus(setup["c"].post(url, follow_redirects=False).headers["location"])
    db.expire_all()
    assert (db.get(BinType, setup["LIVRE"]), db.get(Warehouse, setup["MEU"]), db.get(StructureType, setup["st2"])) == (None,) * 3


def test_joined_tables_are_filtered_too(setup, db):
    """select(A).join(B), com e sem LEFT JOIN: a tabela unida também só traz as filiais permitidas."""
    from sqlalchemy import func, select

    from models import Product, StockItem
    from services import branch_scope

    inner = select(func.count(StockItem.id)).select_from(Product).join(StockItem, StockItem.product_id == Product.id).where(
        Product.sku == "HBU-1")
    outer = select(Product.sku, StockItem.quantity).outerjoin(StockItem, StockItem.product_id == Product.id).where(
        Product.sku == "HBU-1")
    assert db.scalar(inner) == 1 and db.execute(outer).one().quantity == 7
    tok = branch_scope.set_allowed([setup["a"]])
    try:
        assert db.scalar(inner) == 0
        assert tuple(db.execute(outer).one()) == ("HBU-1", None)  # o produto continua visível, sem o saldo da outra filial
    finally:
        branch_scope.reset(tok)
