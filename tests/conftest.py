"""Testes de regressão: cada sessão de testes usa um banco SQLite próprio, em pasta temporária, e cada arquivo de teste
começa com esse banco vazio. A ordem é aleatória (pytest-randomly): o cabeçalho mostra a semente, e a mesma ordem se repete
com `--randomly-seed=<semente>`.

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
else:
    # consulta sem ORDER BY não tem ordem garantida: no SQLite elas voltam ao contrário nos testes, e no PostgreSQL na ordem
    # que ele escolher. Um resultado que dependa dessa ordem falha aqui, e não só de vez em quando no PostgreSQL
    from sqlalchemy import event as _event  # noqa: E402
    from sqlalchemy.engine import Engine as _Engine  # noqa: E402

    @_event.listens_for(_Engine, "connect")
    def _reverse_unordered(dbapi_connection, _record) -> None:
        if type(dbapi_connection).__module__.startswith("sqlite3"):
            dbapi_connection.execute("PRAGMA reverse_unordered_selects=ON")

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


def _drop_extra_columns(conn, tables) -> None:
    """Tira as colunas que não são dos modelos: um teste de migração recria as de versões antigas."""
    from sqlalchemy import inspect, text

    insp = inspect(conn)
    for t in tables:
        for c in insp.get_columns(t.name):
            if c["name"] not in t.c:
                conn.execute(text(f'ALTER TABLE "{t.name}" DROP COLUMN "{c["name"]}"'))


def _reset_db(rows: dict) -> None:
    """Volta todas as tabelas às linhas de `rows` ({tabela: linhas}), com a numeração dos ids recomeçando."""
    from sqlalchemy import text

    from database import IS_SQLITE, Base, engine

    tables = Base.metadata.sorted_tables
    with engine.connect() as conn:
        _drop_extra_columns(conn, tables)
        conn.commit()
        if IS_SQLITE:
            conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
            conn.commit()
        else:
            conn.execute(text("TRUNCATE " + ", ".join(f'"{t.name}"' for t in tables) + " RESTART IDENTITY CASCADE"))
        for t in tables:
            if IS_SQLITE:
                conn.execute(t.delete())
            if rows[t.name]:
                conn.execute(t.insert(), rows[t.name])
                if not IS_SQLITE and "id" in t.c:
                    conn.execute(text(f"SELECT setval(pg_get_serial_sequence('{t.name}', 'id'), (SELECT MAX(id) FROM \"{t.name}\"))"))
        conn.commit()
        if IS_SQLITE:
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")
            conn.commit()


def _reset_memory() -> None:
    """Esvazia o que o servidor guarda em memória: rodadas e cache do solver, filiais fictícias, histórico de desfazer,
    planos de projeto, tarefas, prévias, configurações e tentativas de login; e volta empresa, usuário e idioma ao inicial."""
    from routers import site
    from services import (app_settings, auth, branch_layout, branch_scope, calc_jobs, fictitious, i18n, jobs, layout_service, map_edit,
                          or_engine, route_compare, run_store)

    for token in list(fictitious._STORE):
        fictitious._STORE.pop(token).dispose()
    calc_jobs.INLINE_WAIT = 3600  # as telas esperam o cálculo terminar (test_calc_jobs testa o andamento)
    for store in (calc_jobs._JOBS, run_store._STORE, or_engine._CACHE, map_edit._UNDO, jobs._JOBS, site._PLAN_CACHE, site._JOBS,
                  layout_service._PREVIEWS, route_compare._STORE, branch_layout._NET_CACHE, app_settings._caches, auth._fails):
        store.clear()
    tenancy.set_company(1)
    auth.set_current(None)
    branch_scope.set_allowed(None)
    i18n.set_lang(i18n.DEFAULT_LANG)
    i18n.set_units("auto")


@pytest.fixture(scope="session")
def _start(client):
    """O banco e o navegador logo depois do 1º login: o ponto de partida de cada arquivo de teste."""
    from database import Base, engine

    with engine.connect() as conn:
        rows = {t.name: [dict(r) for r in conn.execute(t.select()).mappings()] for t in Base.metadata.sorted_tables}
    return rows, dict(client.cookies)


@pytest.fixture(scope="module", autouse=True)
def _fresh_db(_start):
    """Cada arquivo começa com o banco vazio (só o cadastro inicial): não vê o que os outros criaram, em qualquer ordem."""
    _reset_memory()
    _reset_db(_start[0])


@pytest.fixture(autouse=True)
def _fresh_memory(_start, _fresh_db, client):
    """Cada teste começa sem caches, rodadas guardadas, filiais fictícias, desfazer ou idioma deixados por outro."""
    _reset_memory()
    client.cookies.clear()
    client.cookies.update(_start[1])
    yield
    _reset_memory()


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
    """Dados de exemplo das telas (filial HB com endereços, planta, histórico e projeto), criados uma vez por arquivo."""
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
