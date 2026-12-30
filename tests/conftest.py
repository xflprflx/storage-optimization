"""Testes de regressão: cada sessão de testes usa um banco SQLite próprio, em pasta temporária.

Com SLOTTA_TEST_DB_URL (ex.: postgresql://postgres@/slotta_test?host=/tmp), os testes rodam nesse banco, que é
APAGADO no início (schema public recriado)."""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
_TMP = tempfile.mkdtemp(prefix="slotta-tests-")
os.environ["SLOTTA_DB_URL"] = os.getenv("SLOTTA_TEST_DB_URL") or f"sqlite:///{_TMP}/test.db"  # antes de importar a app
if os.getenv("SLOTTA_TEST_DB_URL"):
    from database import engine as _engine  # noqa: E402
    from sqlalchemy import text as _text  # noqa: E402

    with _engine.begin() as _conn:
        _conn.execute(_text("DROP SCHEMA public CASCADE"))
        _conn.execute(_text("CREATE SCHEMA public"))
os.environ["SLOTTA_ADMIN_PASSWORD"] = ADMIN_PASSWORD = "senha-de-teste-123"  # administrador criado no 1º uso

import pytest  # noqa: E402


from services import tenancy  # noqa: E402

# os testes usam direto os serviços e o banco como a primeira empresa (a do administrador)
tenancy.set_company(1)


@pytest.fixture(scope="session")
def client():
    from fastapi.testclient import TestClient

    from main import app

    with TestClient(app) as c:
        r = c.post("/login", data={"username": "admin", "password": ADMIN_PASSWORD}, follow_redirects=False)
        assert r.status_code == 303, r.text  # os testes navegam logados como administrador
        yield c


@pytest.fixture(scope="session", autouse=True)
def _app(client):
    """As tabelas e o cadastro inicial existem em todo teste: cada arquivo (e cada teste) passa também quando roda sozinho."""


@pytest.fixture()
def db(client):
    from database import SessionLocal

    with SessionLocal() as session:
        yield session


@pytest.fixture()
def settings(db):
    """Configurações de endereço; voltam ao padrão no fim do teste."""
    from services import app_settings

    yield app_settings
    app_settings.save(db, dict(app_settings.DEFAULTS))


@pytest.fixture()
def seeded(db):
    """Dados de exemplo das telas (filial HB com endereços, planta, histórico e projeto), criados uma vez por sessão."""
    from models import Branch, BinType, Product, SiteProject, StorageLocation, StructureType, Warehouse
    from tests.test_field_help import _seed

    br = db.query(Branch).filter_by(code="HB").first()
    if br is None:
        return _seed(db)
    return {"b": br.id, "w": db.query(Warehouse).filter_by(code="HW").one().id,
            "st": db.query(StructureType).filter_by(code="H-EST").one().id, "bt": db.query(BinType).filter_by(code="H-CX").one().id,
            "p": db.query(Product).filter_by(sku="H-SKU1").one().id,
            "loc": db.query(StorageLocation).filter_by(branch_id=br.id).order_by(StorageLocation.id).first().id,
            "prj": db.query(SiteProject).filter_by(name="Projeto da ajuda").one().id}
