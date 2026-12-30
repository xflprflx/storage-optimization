"""Multiempresa: cada empresa vê só os próprios dados; o mesmo código pode existir nas duas; usuários só entram nas
empresas a que têm acesso; o administrador de uma empresa não mexe na conta de quem acessa outras."""
import pytest
from fastapi.testclient import TestClient

from tests.conftest import ADMIN_PASSWORD

MARK = "VAZAMARCA"  # aparece nos cadastros da empresa 1; nunca pode aparecer nas telas da outra
PAGES = ["/", "/branches", "/warehouses", "/locations", "/levels", "/bin-types", "/structures", "/structure-kinds",
         "/lock-reasons", "/material-types", "/packaging-models", "/packagings", "/products", "/stock", "/imports", "/imports/history",
         "/optimization", "/optimization/site", "/optimization/runs", "/optimization/occupancy", "/insights", "/demand",
         "/simulator", "/settings", "/users", "/layout"]


def _login(username: str, password: str) -> TestClient:
    from main import app

    c = TestClient(app)
    r = c.post("/login", data={"username": username, "password": password}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return c


@pytest.fixture(scope="module")
def two(client):
    """Empresa 1 com cadastros marcados; empresa "Beta" criada pelo superadmin, com um administrador próprio."""
    from database import SessionLocal
    from models import Branch, Company, Product, Warehouse
    from services import tenancy

    with SessionLocal() as db, tenancy.use(1):
        if not db.query(Branch).filter_by(code=MARK).count():
            br = Branch(code=MARK, name=f"Filial {MARK}", unitization="off")
            br.warehouses.append(Warehouse(code=MARK, name=f"Armazém {MARK}"))
            db.add_all([br, Product(sku=MARK, name=f"Produto {MARK}")])
            db.commit()
    r = client.post("/companies/new", data={"name": "Beta"}, follow_redirects=False)
    assert r.status_code == 303
    with SessionLocal() as db, tenancy.system():
        beta = db.query(Company).filter_by(name="Beta").one().id
    sa = _login("admin", ADMIN_PASSWORD)  # outra sessão do superadmin, na empresa Beta
    assert sa.post("/company/switch", data={"company_id": str(beta)}, follow_redirects=False).status_code == 303
    r = sa.post("/users/new", data={"username": "beta_adm", "name": "Adm Beta", "password": "betaSenha12",
                                    "is_admin": "1"}, follow_redirects=False)
    assert r.status_code == 303
    return {"beta": beta, "sa": sa, "badm": _login("beta_adm", "betaSenha12")}


@pytest.fixture(autouse=True)
def _sa_in_beta(two):
    """Todo teste começa com o superadmin na empresa Beta (alguns testes trocam a empresa dele)."""
    two["sa"].post("/company/switch", data={"company_id": str(two["beta"])}, follow_redirects=False)


def test_nothing_of_company_1_shows_in_the_other(two, client):
    # empresa 1 vê (com busca: a 1ª página de produtos e de filiais depende de quantos a suíte já criou)
    assert f"Produto {MARK}" in client.get(f"/products?q={MARK}").text
    assert f"Filial {MARK}" in client.get(f"/branches?q={MARK}").text
    for who in ("sa", "badm"):
        c = two[who]
        for page in PAGES:
            r = c.get(page)
            assert r.status_code in (200, 303), (page, r.status_code)
            assert MARK not in r.text, f"{page} mostra dado da empresa 1 para {who}"


def test_ids_of_the_other_company_are_not_found(two, db):
    from models import Branch, Product

    br = db.query(Branch).filter_by(code=MARK).one()
    pr = db.query(Product).filter_by(sku=MARK).one()
    c = two["badm"]
    for url in (f"/branches/{br.id}/edit", f"/products/{pr.id}", f"/products/{pr.id}/edit"):
        r = c.get(url)
        assert MARK not in r.text, url
    # gravar com o id da outra empresa não altera nada
    c.post(f"/branches/{br.id}/edit", data={"code": "X", "name": "Invadida", "unitization": "off"})
    db.expire_all()
    assert db.get(Branch, br.id).name == f"Filial {MARK}"


def test_same_code_in_both_companies(two, db):
    from database import SessionLocal
    from models import Product
    from services import tenancy

    with SessionLocal() as s2, tenancy.use(two["beta"]):
        s2.add(Product(sku=MARK, name="Produto da Beta"))
        s2.commit()
        assert [p.name for p in s2.query(Product).filter_by(sku=MARK)] == ["Produto da Beta"]
    assert [p.name for p in db.query(Product).filter_by(sku=MARK)] == [f"Produto {MARK}"]
    assert "Produto da Beta" in two["badm"].get("/products").text
    with SessionLocal() as s2, tenancy.use(two["beta"]):
        s2.query(Product).filter_by(sku=MARK).delete()
        s2.commit()


def test_settings_are_per_company(two, settings, db):
    settings.save(db, {"addr_sort": "alpha"})
    from database import SessionLocal
    from services import app_settings, tenancy

    with tenancy.use(two["beta"]):
        assert app_settings.get("addr_sort") == "natural"
    assert app_settings.get("addr_sort") == "alpha"
    with SessionLocal() as s2, tenancy.use(two["beta"]):
        app_settings.save(s2, {"addr_sort": "natural", "sim_v": 2.5})
    assert app_settings.get("sim_v") == 1.0  # a empresa 1 não muda


def test_users_only_enter_their_companies(two, db):
    from models import User

    c = two["badm"]
    assert c.post("/company/switch", data={"company_id": "1"}, follow_redirects=False).headers["location"].startswith("/?msg=")
    assert MARK not in c.get("/products").text  # continua na Beta
    assert c.get("/companies").status_code == 403  # só o superadmin
    admin = db.query(User).filter_by(username="admin").one()
    r = c.get(f"/users/{admin.id}/edit", follow_redirects=False)
    assert r.status_code == 303  # o admin não é usuário da Beta (o superadmin vê todas sem ser membro)
    users_page = c.get("/users").text
    assert "beta_adm" in users_page and ">admin<" not in users_page


def test_company_admin_cannot_take_over_a_multi_company_account(two, client, db):
    """O administrador da Beta não troca a senha de quem também acessa a empresa 1."""
    from models import User

    r = client.post("/users/new", data={"username": "duplo", "password": "duploSenha1"}, follow_redirects=False)
    assert r.status_code == 303
    duplo = db.query(User).filter_by(username="duplo").one()
    two["sa"].post(f"/companies/{two['beta']}/members", data={"user_id": str(duplo.id)})
    old = duplo.password_hash
    c = two["badm"]
    page = c.get(f"/users/{duplo.id}/edit").text
    assert 'name="password"' not in page
    c.post(f"/users/{duplo.id}/edit", data={"name": "x", "password": "trocadaSenha9", "active": "", "is_admin": ""})
    db.expire_all()
    u = db.get(User, duplo.id)
    assert u.password_hash == old and u.active
    # excluir na Beta só tira o acesso à Beta; a conta continua (acessa a empresa 1)
    c.post("/bulk-delete/users/run", data={"ids": [str(duplo.id)]})
    db.expire_all()
    from models import UserCompany

    assert db.get(User, duplo.id) is not None
    assert {m.company_id for m in db.query(UserCompany).filter_by(user_id=duplo.id)} == {1}


def test_query_without_company_fails_closed(db):
    from database import SessionLocal
    from models import Product
    from services import tenancy

    t = tenancy.set_company(None)
    try:
        with SessionLocal() as s, pytest.raises(tenancy.NoCompanyError):
            s.query(Product).count()
    finally:
        tenancy.reset(t)


def test_companies_screens_and_switcher(two, client):
    sa = two["sa"]
    page = sa.get("/companies").text
    assert "Beta" in page and "Minha empresa" in page
    detail = sa.get(f"/companies/{two['beta']}").text
    assert "beta_adm" in detail and "Dar acesso" in detail
    home = sa.get("/").text  # superadmin: seletor com as duas empresas, a Beta marcada
    assert 'action="/company/switch"' in home and "Minha empresa" in home
    assert 'name="company_id" value="1"' in home
    assert 'action="/company/switch"' not in two["badm"].get("/").text  # só uma empresa: sem seletor
    r = sa.post(f"/companies/{two['beta']}/edit", data={"name": "Beta", "active": ""}, follow_redirects=False)
    assert r.status_code == 303
    assert two["badm"].get("/", follow_redirects=False).headers["location"].startswith("/account")  # sem empresa ativa
    sa.post(f"/companies/{two['beta']}/edit", data={"name": "Beta", "active": "1"})
    assert two["badm"].get("/").status_code == 200
