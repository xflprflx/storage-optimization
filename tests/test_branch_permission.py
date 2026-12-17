"""Permissão por filial: o usuário com filiais definidas só vê e grava dados delas; o cadastro de produtos continua
visível; o administrador da empresa vê todas."""
from decimal import Decimal

import pytest

from tests.test_multicompany import PAGES, _login

HIDE = "OCULTAFIL"  # aparece só na filial proibida
SEE = "VISIVELFIL"


@pytest.fixture(scope="module")
def setup(client):
    from database import SessionLocal
    from models import Branch, Product, StockItem, StockPolicy, StorageLocation, Warehouse
    from services import tenancy

    with SessionLocal() as db, tenancy.use(1):
        a = Branch(code=SEE, name=f"Filial {SEE}", unitization="off")
        b = Branch(code=HIDE, name=f"Filial {HIDE}", unitization="off")
        b.warehouses.append(Warehouse(code=HIDE, name=f"Armazém {HIDE}"))
        db.add_all([a, b])
        db.flush()
        la = StorageLocation(branch_id=a.id, aisle="Z", bay="01", address=f"{SEE}-01")
        lb = StorageLocation(branch_id=b.id, aisle="Z", bay="01", address=f"{HIDE}-01")
        p = Product(sku="BRP-1", name="Produto compartilhado")
        db.add_all([la, lb, p])
        db.flush()
        db.add_all([StockItem(product_id=p.id, location_id=la.id, quantity=Decimal(3)),
                    StockItem(product_id=p.id, location_id=lb.id, quantity=Decimal(400)),
                    StockPolicy(product_id=p.id, branch_id=b.id, default_location_id=lb.id)])
        db.commit()
        ids = {"a": a.id, "b": b.id, "la": la.id, "lb": lb.id, "p": p.id}
    r = client.post("/users/new", data={"username": "fil_user", "password": "filSenha123", "branch_scope": "some",
                                        "branch_ids": [str(ids["a"])]}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return {**ids, "c": _login("fil_user", "filSenha123")}


def test_pages_do_not_show_other_branches(setup, client):
    c = setup["c"]
    assert HIDE in client.get("/branches").text  # o administrador vê todas
    for page in PAGES + ["/products/measures", "/products/measures/walk", "/packagings/walk", "/locations/arrange-walk", "/layout/plan", "/conformity"]:
        r = c.get(page)
        assert r.status_code in (200, 303, 403), (page, r.status_code)
        assert HIDE not in r.text, f"{page} mostra a filial proibida"
    assert SEE in c.get("/branches").text and "Nova filial" not in c.get("/branches").text
    # produto compartilhado: visível, mas o saldo é só o da filial permitida
    r = c.get(f"/products/{setup['p']}")
    import re

    assert r.status_code == 200 and "Produto compartilhado" in r.text and HIDE not in r.text
    assert not re.search(r">\s*40[03]\s*<", r.text)  # saldo da filial proibida (400) não entra no total


def test_ids_of_other_branches_are_not_found_and_writes_are_denied(setup, db):
    from models import StorageLocation

    c = setup["c"]
    for url in (f"/branches/{setup['b']}/edit", f"/locations/{setup['lb']}/edit"):
        assert HIDE not in c.get(url).text, url
    r = c.post("/locations/new", data={"branch_id": str(setup["b"]), "aisle": "Q", "bay": "01", "level": "",
                                       "position": "", "compartment": ""})
    assert r.status_code in (403, 422), r.status_code
    assert db.query(StorageLocation).filter_by(branch_id=setup["b"], aisle="Q").count() == 0
    assert c.get("/branches/new", follow_redirects=False).status_code == 303


def test_user_form_saves_branches(setup, client, db):
    from models import User, UserCompany

    uid = db.query(User).filter_by(username="fil_user").one().id
    m = db.get(UserCompany, (uid, 1))
    assert m.branch_ids == [setup["a"]]
    assert "VISIVELFIL" in client.get("/users").text
    # sem filial marcada: erro
    r = client.post(f"/users/{uid}/edit", data={"branch_scope": "some", "name": "x"})
    assert r.status_code == 400 and "Marque ao menos uma filial" in r.text
    # todas
    client.post(f"/users/{uid}/edit", data={"branch_scope": "all", "name": "x", "active": "1"})
    db.expire_all()
    assert db.get(UserCompany, (uid, 1)).branch_ids is None
    assert HIDE in setup["c"].get("/locations").text  # vale na próxima tela
    client.post(f"/users/{uid}/edit", data={"branch_scope": "some", "branch_ids": [str(setup["a"])], "name": "x",
                                            "active": "1"})
    db.expire_all()
    assert HIDE not in setup["c"].get("/locations").text





def test_restricted_user_cannot_delete_product_used_elsewhere(setup, db):
    from models import Product

    c = setup["c"]
    r = c.post(f"/products/{setup['p']}/delete", follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    assert db.get(Product, setup["p"]) is not None
    from services import branch_scope
    from services.delete_service import impact

    t = branch_scope.set_allowed([setup["a"]])
    try:
        assert setup["p"] in impact(db, "products", [setup["p"]])["hard"]
    finally:
        branch_scope.reset(t)
