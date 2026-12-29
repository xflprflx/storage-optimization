"""
Configuração do banco de dados (SQLite padrão; PostgreSQL opcional) + SQLAlchemy 2.x.

- SLOTTA_DB_URL=postgresql://usuario:senha@host/banco usa o PostgreSQL (driver psycopg 3); o banco nasce vazio e
  as tabelas são criadas no primeiro uso. As funções nk_fold/nk_canon viram funções SQL (extensão unaccent).

- PRAGMA foreign_keys=ON  -> garante ON DELETE CASCADE / SET NULL no SQLite.
- PRAGMA journal_mode=WAL -> melhor concorrência leitura/escrita.
- DecimalType            -> armazena Decimal de forma EXATA (inteiro escalado),
                            evitando erros de ponto flutuante do SQLite.
"""
from __future__ import annotations

import os
import re
import unicodedata
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Iterator

from sqlalchemy import BigInteger, case, create_engine, event, or_
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.types import TypeDecorator

BASE_DIR = Path(__file__).resolve().parent
# banco: SLOTTA_DB_URL (ou NEOKIOSKI_DB_URL, o nome antigo); sem ela, slotta.db na pasta do app — ou neokioski.db, se
# existir (instalação de antes da troca do nome: o banco continua o mesmo)
_DB_FILE = BASE_DIR / ("neokioski.db" if (BASE_DIR / "neokioski.db").exists() and not (BASE_DIR / "slotta.db").exists()
                       else "slotta.db")
DATABASE_URL = os.getenv("SLOTTA_DB_URL") or os.getenv("NEOKIOSKI_DB_URL") or f"sqlite:///{_DB_FILE.as_posix()}"
# postgresql:// (ou postgres://) sem driver -> psycopg 3 (o psycopg2, padrão do SQLAlchemy, não é dependência)
DATABASE_URL = re.sub(r"^postgres(?:ql)?://", "postgresql+psycopg://", DATABASE_URL)
IS_SQLITE = DATABASE_URL.startswith("sqlite")

engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False, "timeout": 30} if IS_SQLITE else {},
    pool_pre_ping=True,
)


def fold_text(value) -> str:
    """Normaliza texto para busca: sem acentos e minúsculo ('Açúcar' -> 'acucar')."""
    if value is None:
        return ""
    text = unicodedata.normalize("NFKD", str(value))
    return "".join(ch for ch in text if not unicodedata.combining(ch)).casefold()


def split_list(q) -> list[str]:
    """Partes de uma busca separadas por vírgula, sem as vazias ('1001, 1002' -> ['1001', '1002']). Entre aspas a vírgula
    faz parte do texto ('"cabo 1,5"')."""
    return [p for p in (m.strip() for m in re.findall(r'(?:"[^"]*"|[^,])+', str(q or ""))) if p]


def any_of(conds: list):
    """OU entre as condições, em blocos: o SQLite recusa uma expressão com mais de 1.000 níveis (listas longas)."""
    if len(conds) <= 200:
        return or_(*conds)
    return or_(*(case((or_(*conds[i:i + 200]), 1), else_=0) == 1 for i in range(0, len(conds), 200)))


def _sqlite_pragmas(dbapi_connection, _connection_record) -> None:
    # Função SQL usada nas buscas: ignora acentos e maiúsculas (o LIKE do SQLite só trata ASCII).
    dbapi_connection.create_function("nk_fold", 1, fold_text, deterministic=True)
    # Código de endereço para comparar (zeros à esquerda conforme a configuração; não é determinística: muda com ela)
    from services.app_settings import sql_canon

    dbapi_connection.create_function("nk_canon", 1, sql_canon)
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.close()


if IS_SQLITE:
    event.listen(engine, "connect", _sqlite_pragmas)

def sql_total(expr: str) -> str:
    """Soma em SQL que vale 0 sem linhas: TOTAL() no SQLite (mantém o mesmo valor de sempre), COALESCE(SUM) nos demais."""
    return f"TOTAL({expr})" if IS_SQLITE else f"COALESCE(SUM({expr}), 0)"


def try_sql(db, stmt, params=None):
    """Executa uma consulta que pode falhar sem estragar a transação (no PostgreSQL, um erro aborta a transação:
    roda dentro de um savepoint). Devolve o Result ou None se falhou."""
    try:
        if IS_SQLITE:
            return db.execute(stmt, params)
        with db.begin_nested():
            return db.execute(stmt, params)
    except Exception:  # noqa: BLE001
        return None


# PostgreSQL: as mesmas funções em SQL (criadas no init_db). nk_fold ~ fold_text (sem acentos, minúsculo);
# nk_canon = canon() com "07 = 7" (só é chamada com essa configuração ligada): maiúsculas, sem zeros à esquerda.
_PG_FUNCTIONS = (
    "CREATE EXTENSION IF NOT EXISTS unaccent",
    "CREATE OR REPLACE FUNCTION nk_fold(v text) RETURNS text LANGUAGE sql STABLE AS "
    "$$ SELECT lower(unaccent(coalesce(v, ''))) $$",
    "CREATE OR REPLACE FUNCTION nk_canon(v text) RETURNS text LANGUAGE sql IMMUTABLE AS "
    "$$ SELECT regexp_replace(upper(btrim(coalesce(v, ''), E' \\t\\r\\n\\f\\v')), "
    "'(^|[^0-9])0+([0-9])', '\\1\\2', 'g') $$",
)


# banco da filial fictícia aberta nesta requisição (services/fictitious): com ele, toda sessão vai para a cópia em memória
_ENGINE: ContextVar = ContextVar("nk_engine", default=None)


class _SessionMaker(sessionmaker):
    def __call__(self, **kw):
        override = _ENGINE.get()
        if override is not None:
            kw.setdefault("bind", override)
        return super().__call__(**kw)


@contextmanager
def use_engine(other) -> Iterator[None]:
    """Dentro do bloco, SessionLocal() abre sessões em `other` no lugar do banco do app."""
    t = _ENGINE.set(other)
    try:
        yield
    finally:
        _ENGINE.reset(t)


SessionLocal = _SessionMaker(bind=engine, autoflush=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class DecimalType(TypeDecorator):
    """Decimal exato persistido como inteiro escalado (padrão: 4 casas decimais).

    Funciona com comparações (>, <, =), ORDER BY e func.sum() diretamente no SQL,
    pois todos os valores compartilham a mesma escala.
    """

    impl = BigInteger
    cache_ok = True

    def __init__(self, scale: int = 4, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.scale = scale
        self._quant = Decimal(1).scaleb(-scale)

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        try:
            dec = value if isinstance(value, Decimal) else Decimal(str(value))
        except InvalidOperation as exc:  # pragma: no cover - proteção
            raise ValueError(f"Valor decimal inválido: {value!r}") from exc
        return int(dec.scaleb(self.scale).quantize(Decimal(1), rounding=ROUND_HALF_UP))

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return Decimal(int(value)).scaleb(-self.scale).quantize(self._quant)

    @property
    def python_type(self):
        return Decimal


def get_db() -> Iterator[Session]:
    """Dependência FastAPI: uma sessão por requisição."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _migrate_location_bins(conn) -> None:
    """Versões anteriores: location_bins sem shelf_level_id e com unicidade (endereço, tipo).
    Reconstrói a tabela no formato novo preservando os dados (bins ficam no nível próprio)."""
    from sqlalchemy import inspect, text

    insp = inspect(conn)
    if "location_bins" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("location_bins")}
    if "shelf_level_id" in cols:
        return
    conn.execute(text("ALTER TABLE location_bins RENAME TO location_bins_old"))
    for idx in insp.get_indexes("location_bins_old"):
        if idx.get("name"):
            conn.execute(text(f'DROP INDEX IF EXISTS "{idx["name"]}"'))
    for idx_name in ("ix_location_bins_location_id", "ix_location_bins_bin_type_id"):
        conn.execute(text(f"DROP INDEX IF EXISTS {idx_name}"))
    Base.metadata.tables["location_bins"].create(conn)
    conn.execute(text(
        "INSERT INTO location_bins (id, location_id, bin_type_id, quantity, shelf_level_id, created_at, updated_at) "
        "SELECT id, location_id, bin_type_id, quantity, NULL, created_at, updated_at FROM location_bins_old "
        "WHERE location_id IN (SELECT id FROM storage_locations) AND bin_type_id IN (SELECT id FROM bin_types)"
    ))
    conn.execute(text("DROP TABLE location_bins_old"))


_CAPS_MIGRATED = False  # True quando a coluna calc_bins acabou de ser criada (migração da capacidade dos níveis)


def _add_missing_columns(conn) -> None:
    """Colunas novas em tabelas existentes (SQLite: ALTER TABLE ADD COLUMN)."""
    from sqlalchemy import inspect, text

    insp = inspect(conn)
    tables = insp.get_table_names()
    if "shelf_levels" in tables and "height_cm" not in {c["name"] for c in insp.get_columns("shelf_levels")}:
        conn.execute(text("ALTER TABLE shelf_levels ADD COLUMN height_cm BIGINT"))
    if "shelf_levels" in tables and "direct" not in {c["name"] for c in insp.get_columns("shelf_levels")}:
        conn.execute(text("ALTER TABLE shelf_levels ADD COLUMN direct BOOLEAN NOT NULL DEFAULT FALSE"))
    if "shelf_levels" in tables and "direct_space" not in {c["name"] for c in insp.get_columns("shelf_levels")}:
        conn.execute(text("ALTER TABLE shelf_levels ADD COLUMN direct_space VARCHAR(10) NOT NULL DEFAULT 'fixed'"))
    pmcols = {c["name"] for c in insp.get_columns("packaging_models")} if "packaging_models" in tables else set()
    if "packaging_models" in tables and "look_model" not in pmcols:
        conn.execute(text("ALTER TABLE packaging_models ADD COLUMN look_model VARCHAR(20) NOT NULL DEFAULT ''"))
    if "packaging_models" in tables and "appearance" not in pmcols:
        conn.execute(text("ALTER TABLE packaging_models ADD COLUMN appearance JSON"))
    if "storage_locations" in tables and "arranged_sig" not in {c["name"] for c in insp.get_columns("storage_locations")}:
        conn.execute(text("ALTER TABLE storage_locations ADD COLUMN arranged_sig VARCHAR(16)"))
    if "pick_histories" in tables and "flow" not in {c["name"] for c in insp.get_columns("pick_histories")}:
        conn.execute(text("ALTER TABLE pick_histories ADD COLUMN flow JSON"))
    if "storage_locations" in tables and "direct_levels" not in {c["name"] for c in insp.get_columns("storage_locations")}:
        conn.execute(text("ALTER TABLE storage_locations ADD COLUMN direct_levels JSON"))
    pcols = {c["name"] for c in insp.get_columns("products")} if "products" in tables else set()
    # min/max level ficavam no produto (versões anteriores; agora na política de estoque por filial): a coluna é
    # criada em bancos bem antigos só para a migração de políticas encontrar o formato esperado
    for col in ("min_level", "max_level"):
        if "products" in tables and col not in pcols and "default_location_id" in pcols:
            conn.execute(text(f"ALTER TABLE products ADD COLUMN {col} BIGINT"))
    btcols = {c["name"] for c in insp.get_columns("bin_types")} if "bin_types" in tables else set()
    for col, ddl in (("parent_id", "INTEGER REFERENCES bin_types(id)"), ("fraction_num", "INTEGER"),
                     ("fraction_den", "INTEGER"), ("split_axis", "VARCHAR(10) NOT NULL DEFAULT 'width'"),
                     ("dims_auto", "BOOLEAN NOT NULL DEFAULT FALSE"), ("div_w", "INTEGER"), ("div_l", "INTEGER"),
                     ("cost", "BIGINT"), ("open_top", "BOOLEAN NOT NULL DEFAULT FALSE"), ("over_cm", "BIGINT"),
                     ("allow_split", "BOOLEAN NOT NULL DEFAULT FALSE"), ("store_as", "VARCHAR(10) NOT NULL DEFAULT 'units'"),
                     ("ext_height", "BIGINT"), ("ext_width", "BIGINT"), ("ext_length", "BIGINT"),
                     ("div_thick", "BIGINT")):  # medidas externas
        if "bin_types" in tables and col not in btcols:
            conn.execute(text(f"ALTER TABLE bin_types ADD COLUMN {col} {ddl}"))
    if "bin_types" in tables and "div_w" not in btcols:
        # frações da versão anterior (1/n numa direção) viram grade n×1 ou 1×n
        conn.execute(text("UPDATE bin_types SET div_w = fraction_den / fraction_num, div_l = 1 "
                          "WHERE parent_id IS NOT NULL AND fraction_num > 0 AND split_axis != 'length'"))
        conn.execute(text("UPDATE bin_types SET div_w = 1, div_l = fraction_den / fraction_num "
                          "WHERE parent_id IS NOT NULL AND fraction_num > 0 AND split_axis = 'length'"))
    stc = {c["name"] for c in insp.get_columns("structure_types")} if "structure_types" in tables else set()
    for col, ddl in (("first_level_cm", "BIGINT"), ("level_heights", "JSON")):
        if "structure_types" in tables and col not in stc:
            conn.execute(text(f"ALTER TABLE structure_types ADD COLUMN {col} {ddl}"))
    if "bay_structures" in tables and "first_level_cm" not in {c["name"] for c in insp.get_columns("bay_structures")}:
        conn.execute(text("ALTER TABLE bay_structures ADD COLUMN first_level_cm BIGINT"))
    if "bay_structures" in tables and "cap_params" not in {c["name"] for c in insp.get_columns("bay_structures")}:
        conn.execute(text("ALTER TABLE bay_structures ADD COLUMN cap_params JSON"))
    bscols = {c["name"] for c in insp.get_columns("bay_structures")} if "bay_structures" in tables else set()
    for col, ddl in (("pallets_wide", "INTEGER NOT NULL DEFAULT 1"), ("pallet_layers", "INTEGER")):  # palete no chão
        if "bay_structures" in tables and col not in bscols:
            conn.execute(text(f"ALTER TABLE bay_structures ADD COLUMN {col} {ddl}"))
    if "structure_kinds" in tables and "shared_sides" not in {c["name"] for c in insp.get_columns("structure_kinds")}:
        conn.execute(text("ALTER TABLE structure_kinds ADD COLUMN shared_sides BOOLEAN NOT NULL DEFAULT FALSE"))
    if "structure_kinds" in tables and "unit_modules" not in {c["name"] for c in insp.get_columns("structure_kinds")}:
        conn.execute(text("ALTER TABLE structure_kinds ADD COLUMN unit_modules INTEGER"))  # módulos por equipamento
    if "structure_kinds" in tables and "column_cm" not in {c["name"] for c in insp.get_columns("structure_kinds")}:
        conn.execute(text("ALTER TABLE structure_kinds ADD COLUMN column_cm BIGINT"))  # largura da coluna (DecimalType)
    lccols = {c["name"] for c in insp.get_columns("level_capacities")} if "level_capacities" in tables else set()
    if "level_capacities" in tables and "calc_bins" not in lccols:
        # capacidade calculada × limite manual: o que estava gravado vira limite manual; na inicialização, as
        # estantes com estrutura ganham a capacidade calculada e o limite igual ou acima dela é descartado
        conn.execute(text("ALTER TABLE level_capacities ADD COLUMN calc_bins INTEGER"))
        conn.execute(text("ALTER TABLE level_capacities ADD COLUMN manual_bins INTEGER"))
        conn.execute(text("UPDATE level_capacities SET manual_bins = max_bins"))
        global _CAPS_MIGRATED
        _CAPS_MIGRATED = True
    lcols = {c["name"] for c in insp.get_columns("storage_locations")} if "storage_locations" in tables else set()
    if "storage_locations" in tables and "is_generic" not in lcols:
        conn.execute(text("ALTER TABLE storage_locations ADD COLUMN is_generic BOOLEAN NOT NULL DEFAULT FALSE"))
    stcols = {c["name"] for c in insp.get_columns("structure_types")} if "structure_types" in tables else set()
    for col in ("golden_from", "golden_to"):
        if "structure_types" in tables and col not in stcols:
            conn.execute(text(f"ALTER TABLE structure_types ADD COLUMN {col} BIGINT"))
    if "structure_kind_pieces" in tables and "color" not in {c["name"] for c in insp.get_columns("structure_kind_pieces")}:
        conn.execute(text("ALTER TABLE structure_kind_pieces ADD COLUMN color VARCHAR(7)"))  # cor da peça no 3D
    kcols = {c["name"] for c in insp.get_columns("structure_kinds")} if "structure_kinds" in tables else set()
    for col, ddl in (("condition", "VARCHAR(20) NOT NULL DEFAULT ''"), ("door_type", "VARCHAR(10) NOT NULL DEFAULT ''"),
                     ("door_leaves", "INTEGER NOT NULL DEFAULT 1"), ("door_hinge", "VARCHAR(5) NOT NULL DEFAULT 'left'"),
                     ("door_angle", "INTEGER NOT NULL DEFAULT 90"), ("door_time_s", "BIGINT")):  # porta e condição
        if "structure_kinds" in tables and col not in kcols:
            conn.execute(text(f"ALTER TABLE structure_kinds ADD COLUMN {col} {ddl}"))
    pc2 = {c["name"] for c in insp.get_columns("products")} if "products" in tables else set()
    for col, ddl in (("store_pref", "VARCHAR(10) NOT NULL DEFAULT 'auto'"),
                     ("unitization", "VARCHAR(10) NOT NULL DEFAULT 'branch'"), ("mixed_packs", "BOOLEAN NOT NULL DEFAULT FALSE"),
                     ("temp_min", "BIGINT"), ("temp_max", "BIGINT"), ("rh_max", "BIGINT"),  # faixa exigida (cercas)
                     ("light_protect", "BOOLEAN NOT NULL DEFAULT FALSE"), ("hazard_class", "VARCHAR(20) NOT NULL DEFAULT ''"),
                     ("handling", "VARCHAR(10) NOT NULL DEFAULT 'any'")):
        if "products" in tables and pc2 and col not in pc2:  # unitização do SKU
            conn.execute(text(f"ALTER TABLE products ADD COLUMN {col} {ddl}"))
    mcols = {c["name"] for c in insp.get_columns("packaging_models")} if "packaging_models" in tables else set()
    if "inner_model_id" in mcols and "packaging_model_contents" in tables:  # versão anterior: um só "contém"
        conn.execute(text("INSERT INTO packaging_model_contents (model_id, inner_model_id, qty, sort) SELECT id, "
                          "inner_model_id, inner_qty, 1 FROM packaging_models WHERE inner_model_id IS NOT NULL AND id "
                          "NOT IN (SELECT model_id FROM packaging_model_contents)"))
        conn.execute(text("UPDATE packaging_models SET inner_model_id = NULL, inner_qty = NULL"))
    if "branches" in tables and "unitization" not in {c["name"] for c in insp.get_columns("branches")}:
        conn.execute(text("ALTER TABLE branches ADD COLUMN unitization VARCHAR(10) NOT NULL DEFAULT 'off'"))
    if "branches" in tables and "plan_params" not in {c["name"] for c in insp.get_columns("branches")}:
        conn.execute(text("ALTER TABLE branches ADD COLUMN plan_params JSON"))
    if "products" in tables and "storage_condition" not in {c["name"] for c in insp.get_columns("products")}:
        conn.execute(text("ALTER TABLE products ADD COLUMN storage_condition VARCHAR(20) NOT NULL DEFAULT ''"))
    if "structure_types" in tables and "kind_id" not in stcols:  # tipo de estrutura cadastrado
        conn.execute(text("ALTER TABLE structure_types ADD COLUMN kind_id INTEGER REFERENCES structure_kinds(id)"))
    for tbl, cols in (("bin_types", btcols), ("structure_types", stcols)):  # aparência no 3D
        if tbl in tables and "look_model" not in cols:
            conn.execute(text(f"ALTER TABLE {tbl} ADD COLUMN look_model VARCHAR(20) NOT NULL DEFAULT ''"))
        if tbl in tables and "appearance" not in cols:
            conn.execute(text(f"ALTER TABLE {tbl} ADD COLUMN appearance JSON"))
    pmcols = {c["name"] for c in insp.get_columns("packaging_models")} if "packaging_models" in tables else set()
    for col in ("in_height", "in_width", "in_length"):  # medidas internas do modelo de embalagem
        if pmcols and col not in pmcols:
            conn.execute(text(f"ALTER TABLE packaging_models ADD COLUMN {col} BIGINT"))
    if "user_companies" in tables and "branch_ids" not in {c["name"] for c in insp.get_columns("user_companies")}:
        conn.execute(text("ALTER TABLE user_companies ADD COLUMN branch_ids JSON"))  # permissão por filial
    if "products" in tables and "material_type" not in {c["name"] for c in insp.get_columns("products")}:
        conn.execute(text("ALTER TABLE products ADD COLUMN material_type VARCHAR(60) NOT NULL DEFAULT ''"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_products_material_type ON products (material_type)"))
    if "stock_policies" in tables and "material_type" not in {c["name"] for c in insp.get_columns("stock_policies")}:
        conn.execute(text("ALTER TABLE stock_policies ADD COLUMN material_type VARCHAR(60) NOT NULL DEFAULT ''"))  # por filial


def _migrate_stock_policies(conn) -> None:
    """Versões anteriores guardavam endereço padrão, min e max level no PRODUTO (valia para todas as filiais).
    Agora ficam na política de estoque (produto × filial). Migração única (tabela de políticas vazia):
      - endereço padrão -> política da filial desse endereço;
      - min/max level -> políticas das filiais onde o produto tem endereço padrão ou saldo; sem nenhuma
        referência, em todas as filiais.
    As colunas antigas ficam no banco (não são mais usadas)."""
    from sqlalchemy import inspect, text

    insp = inspect(conn)
    if "products" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("products")}
    if not {"default_location_id", "min_level", "max_level"} <= cols:
        return
    if conn.execute(text("SELECT COUNT(*) FROM stock_policies")).scalar():
        return
    rows = conn.execute(text("SELECT p.id, p.default_location_id, p.min_level, p.max_level, l.branch_id FROM products p "
                             "LEFT JOIN storage_locations l ON l.id = p.default_location_id "
                             "WHERE p.default_location_id IS NOT NULL OR p.min_level IS NOT NULL "
                             "OR p.max_level IS NOT NULL")).all()
    if not rows:
        return
    stock_br: dict[int, set] = {}
    for pid, bid in conn.execute(text("SELECT DISTINCT s.product_id, l.branch_id FROM stock_items s "
                                      "JOIN storage_locations l ON l.id = s.location_id")):
        stock_br.setdefault(pid, set()).add(bid)
    all_br = [b for (b,) in conn.execute(text("SELECT id FROM branches"))]
    for pid, loc, mn, mx, loc_br in rows:
        brs = set(stock_br.get(pid, set())) | ({loc_br} if loc_br else set())
        if not brs and (mn is not None or mx is not None):
            brs = set(all_br)
        for b in brs:
            conn.execute(text("INSERT INTO stock_policies (branch_id, product_id, default_location_id, min_level, "
                              "max_level, created_at, updated_at) VALUES (:b, :p, :l, :mn, :mx, CURRENT_TIMESTAMP, "
                              "CURRENT_TIMESTAMP)"),
                         {"b": b, "p": pid, "l": loc if b == loc_br else None, "mn": mn, "mx": mx})


# id da linha inserida: lastrowid no SQLite (RETURNING só existe a partir do 3.35); RETURNING id nos demais
_RETURNING = "" if IS_SQLITE else " RETURNING id"


def _new_id(res):
    return res.lastrowid if IS_SQLITE else res.scalar()


def _auto_model(conn, h, w, ln, cid=None) -> Optional[int]:
    """Modelo de embalagem com essas medidas (valores gravados, escala 10⁴): o existente ou um novo "EMB-AxLxC"."""
    from sqlalchemy import text

    if not (h and w and ln):
        return None
    same = " AND company_id = :c" if cid is not None else ""  # banco já multiempresa: modelos da mesma empresa
    row = conn.execute(text("SELECT id FROM packaging_models WHERE height = :h AND width = :w AND length = :l"
                            + same + " ORDER BY id LIMIT 1"), {"h": h, "w": w, "l": ln, "c": cid}).first()
    if row:
        return row[0]
    fmt = lambda v: f"{v / 10000:g}".replace(".", ",")  # noqa: E731
    code = f"EMB-{fmt(h)}X{fmt(w)}X{fmt(ln)}"[:30]
    cc, cv = (", company_id", ", :cid") if cid is not None else ("", "")
    res = conn.execute(text(f"INSERT INTO packaging_models (code, name, height, width, length, notes{cc}, created_at, "
                            f"updated_at) VALUES (:c, :n, :h, :w, :l, ''{cv}, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)" + _RETURNING),
                       {"c": code, "n": f"Caixa {fmt(h)} × {fmt(w)} × {fmt(ln)}", "h": h, "w": w, "l": ln, "cid": cid})
    return _new_id(res)


def _migrate_product_cases(conn) -> None:
    """Versões anteriores da unitização:
    - a caixa e o palete ficavam no produto (case_qty, case_*, pallet_*): viram uma embalagem do produto (o modelo é o
      informado ou um criado com as medidas da caixa), habilitada em todas as filiais, com a paletização;
    - a embalagem do produto tinha medidas próprias e "habilitada": as medidas viram um modelo de embalagem e a
      habilitada vale para todas as filiais (as colunas antigas são removidas)."""
    from sqlalchemy import inspect, text

    insp = inspect(conn)
    multi = "company_id" in {c["name"] for c in insp.get_columns("products")}  # banco já multiempresa
    branches = conn.execute(text("SELECT id, " + ("company_id" if multi else "NULL") + " FROM branches")).all()

    def enable_all(kid, cid=None):
        for bid, bc in branches:
            if bc != cid:
                continue
            conn.execute(text(("INSERT OR IGNORE INTO packaging_branches (packaging_id, branch_id) VALUES (:k, :b)" if IS_SQLITE else
                               "INSERT INTO packaging_branches (packaging_id, branch_id) VALUES (:k, :b) ON CONFLICT DO NOTHING")),
                         {"k": kid, "b": bid})
    pcols = {c["name"] for c in insp.get_columns("products")}
    if "case_qty" in pcols:
        rows = conn.execute(text(
            "SELECT " + ("p.company_id" if multi else "NULL") + ", p.id, p.case_qty, p.case_model_id, p.case_height, p.case_width, p.case_length, p.case_weight, "
            "p.pallet_type_id, p.pallet_layer, p.pallet_layers FROM products p WHERE p.case_qty IS NOT NULL AND NOT "
            "EXISTS (SELECT 1 FROM product_packagings k WHERE k.product_id = p.id)")).all()
        cc, cv = (", company_id", ", :cid") if multi else ("", "")
        for cid, pid, qty, mid, h, w, ln, wt, pal, lay, lays in rows:
            mid = mid or _auto_model(conn, h, w, ln, cid)
            code = conn.execute(text("SELECT code FROM packaging_models WHERE id = :m"), {"m": mid}).scalar() if mid else ""
            res = conn.execute(text(
                f"INSERT INTO product_packagings (product_id, name, inner_qty, model_id, weight, sort{cc}, created_at, "
                f"updated_at) VALUES (:p, :n, :q, :m, :wt, 1{cv}, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)" + _RETURNING),
                {"p": pid, "n": (code or "Caixa")[:40], "q": qty, "m": mid, "wt": wt, "cid": cid})
            kid = _new_id(res)
            enable_all(kid, cid)
            if pal:
                conn.execute(text(
                    f"INSERT INTO packaging_pallets (packaging_id, pallet_type_id, layer, layers{cc}, created_at, "
                    f"updated_at) VALUES (:k, :t, :a, :b{cv}, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"),
                    {"k": kid, "t": pal, "a": lay, "b": lays, "cid": cid})
            conn.execute(text("UPDATE products SET case_qty = NULL WHERE id = :p"), {"p": pid})
    kcols = {c["name"] for c in insp.get_columns("product_packagings")}
    if "height" in kcols:
        for kid, mid, h, w, ln, cid in conn.execute(text(
                "SELECT id, model_id, height, width, length, " + ("company_id" if multi else "NULL")
                + " FROM product_packagings")).all():
            if not mid:
                conn.execute(text("UPDATE product_packagings SET model_id = :m WHERE id = :k"),
                             {"m": _auto_model(conn, h, w, ln, cid), "k": kid})
    if "enabled" in kcols:
        for kid, cid in conn.execute(text("SELECT id, " + ("company_id" if multi else "NULL")
                                          + " FROM product_packagings WHERE enabled = TRUE")).all():
            enable_all(kid, cid)
    for col in ("height", "width", "length", "enabled", "is_default"):
        if col in kcols:
            conn.execute(text(f"ALTER TABLE product_packagings DROP COLUMN {col}"))


DEFAULT_COMPANY = "Minha empresa"
# códigos únicos por empresa (versões anteriores: únicos no sistema todo)
_PER_COMPANY_UNIQUE = {"branches": "code", "warehouses": "code", "bin_types": "code", "packaging_models": "code",
                       "products": "sku", "structure_pieces": "code", "structure_types": "code",
                       "structure_kinds": "name", "lock_reasons": "name"}


def _sqlite_rebuild(table) -> None:
    """SQLite não remove restrição UNIQUE nem troca a chave primária: recria a tabela no formato atual copiando os
    dados (com as chaves estrangeiras desligadas, como manda a documentação do SQLite)."""
    import re as _re

    from sqlalchemy import inspect
    from sqlalchemy.schema import CreateTable

    name, tmp = table.name, f"{table.name}__mc"
    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        conn.commit()
        old = {c["name"] for c in inspect(conn).get_columns(name)}
        cols = ", ".join(f'"{c.name}"' for c in table.columns if c.name in old)
        ddl = str(CreateTable(table).compile(engine))  # o formato atual, com outro nome
        conn.exec_driver_sql(_re.sub(r'^\s*CREATE TABLE "?' + name + r'"? \(', f'CREATE TABLE "{tmp}" (', ddl, count=1))
        conn.exec_driver_sql(f'INSERT INTO "{tmp}" ({cols}) SELECT {cols} FROM "{name}"')
        conn.exec_driver_sql(f'DROP TABLE "{name}"')
        conn.exec_driver_sql(f'ALTER TABLE "{tmp}" RENAME TO "{name}"')
        conn.commit()
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        conn.commit()


def _migrate_multicompany() -> None:
    """Multiempresa. Banco de versão anterior: os dados ficam na primeira empresa ("Minha empresa"), os códigos
    passam a ser únicos por empresa e cada usuário ganha acesso a ela (os administradores viram superadmin, que
    cria empresas). Banco novo: só cria a primeira empresa."""
    from sqlalchemy import inspect, text

    from models import TenantMixin
    from services.tenancy import _tenant_tables

    tenant = sorted(_tenant_tables(TenantMixin), key=lambda t: t.name)
    with engine.begin() as conn:
        first = conn.execute(text("SELECT MIN(id) FROM companies")).scalar()
        if first is None:
            first = _new_id(conn.execute(text(
                "INSERT INTO companies (name, active, created_at, updated_at) "
                "VALUES (:n, TRUE, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)" + _RETURNING), {"n": DEFAULT_COMPANY}))
        insp = inspect(conn)
        fk = "" if IS_SQLITE else " REFERENCES companies(id) ON DELETE CASCADE"
        for t in tenant:
            if "company_id" not in {c["name"] for c in insp.get_columns(t.name)}:
                conn.execute(text(f'ALTER TABLE "{t.name}" ADD COLUMN company_id INTEGER NOT NULL DEFAULT {int(first)}{fk}'))
                if not IS_SQLITE:  # daqui em diante a empresa vem sempre do sistema
                    conn.execute(text(f'ALTER TABLE "{t.name}" ALTER COLUMN company_id DROP DEFAULT'))
        ucols = {c["name"] for c in insp.get_columns("users")}
        if "is_superadmin" not in ucols:
            conn.execute(text("ALTER TABLE users ADD COLUMN is_superadmin BOOLEAN NOT NULL DEFAULT FALSE"))
            conn.execute(text("UPDATE users SET is_superadmin = is_admin"))
        if "company_id" not in {c["name"] for c in insp.get_columns("user_sessions")}:
            conn.execute(text("ALTER TABLE user_sessions ADD COLUMN company_id INTEGER"
                              + ("" if IS_SQLITE else " REFERENCES companies(id) ON DELETE SET NULL")))
        # usuários sem empresa (versão anterior): acesso à primeira; administrador do sistema = administrador dela
        conn.execute(text("INSERT INTO user_companies (user_id, company_id, is_admin, created_at, updated_at) "
                          "SELECT id, :c, is_admin, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP FROM users u WHERE NOT EXISTS "
                          "(SELECT 1 FROM user_companies x WHERE x.user_id = u.id)"), {"c": first})
        # unicidade antiga (no sistema todo) sai; a por empresa entra abaixo
        rebuild = []
        for t, col in _PER_COMPANY_UNIQUE.items():
            for idx in insp.get_indexes(t):  # (no PostgreSQL, o índice de uma restrição sai com a restrição)
                if idx.get("unique") and idx.get("column_names") == [col] and not idx.get("duplicates_constraint"):
                    conn.execute(text(f'DROP INDEX IF EXISTS "{idx["name"]}"'))
            for uc in insp.get_unique_constraints(t):
                if uc.get("column_names") == [col]:
                    if IS_SQLITE:
                        rebuild.append(t)
                    else:
                        conn.execute(text(f'ALTER TABLE "{t}" DROP CONSTRAINT "{uc["name"]}"'))
        pk = insp.get_pk_constraint("app_settings")
        if "company_id" not in (pk.get("constrained_columns") or []):
            if IS_SQLITE:
                rebuild.append("app_settings")
            else:
                conn.execute(text(f'ALTER TABLE app_settings DROP CONSTRAINT "{pk["name"]}"'))
                conn.execute(text("ALTER TABLE app_settings ADD PRIMARY KEY (company_id, key)"))
    for name in dict.fromkeys(rebuild):
        _sqlite_rebuild(Base.metadata.tables[name])
    from sqlalchemy.schema import CreateIndex

    with engine.begin() as conn:
        for t in Base.metadata.sorted_tables:  # índices novos (create_all só cria os das tabelas novas)
            for idx in t.indexes:
                conn.execute(CreateIndex(idx, if_not_exists=True))


def init_db() -> None:
    import models  # noqa: F401  (registra os modelos no metadata)
    from sqlalchemy import text

    if not IS_SQLITE:
        with engine.begin() as conn:
            for ddl in _PG_FUNCTIONS:
                conn.execute(text(ddl))
    # Tabelas novas primeiro (a migração referencia shelf_levels); location_bins existente é mantida.
    Base.metadata.create_all(bind=engine)
    with engine.begin() as conn:
        _add_missing_columns(conn)
        _migrate_location_bins(conn)
        _migrate_product_cases(conn)
        # medida padrão sem apelido (versões anteriores: o apelido era um nome opcional) ganha um: M + id
        conn.execute(text("UPDATE standard_measures SET name = 'M' || CAST(id AS VARCHAR(20)) WHERE name = '' OR name IS NULL"))
    # O conceito de Vínculo Operacional foi removido: descarta a tabela de versões anteriores.
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS product_warehouse_locations"))
    with engine.begin() as conn:
        _migrate_stock_policies(conn)
    _migrate_multicompany()
    from sqlalchemy import select

    from models import Company
    from services import tenancy

    with SessionLocal() as db, tenancy.system():
        companies = db.scalars(select(Company.id).order_by(Company.id)).all()
    for cid in companies:  # manutenção dos dados, empresa por empresa
        with tenancy.use(cid):
            init_company(db_session=None)


def init_company(db_session=None) -> None:
    """Rotinas de manutenção dos dados da empresa ativa (inicialização e empresa nova)."""
    with (db_session or SessionLocal()) as db:
        from services.app_settings import load as load_settings

        load_settings(db)  # configurações (ordenação e equivalência dos endereços) antes de qualquer cálculo
        from services.structure_kinds import ensure_kinds

        ensure_kinds(db)  # tipos de estrutura e peças padrão; estruturas antigas ligadas ao tipo pelo nome
        from services.stock_service import refresh_occupancy

        refresh_occupancy(db, None)
        from services.stock_service import sync_default_locations

        sync_default_locations(db)  # endereço padrão = onde o produto está (dados antigos)
        from services.level_service import fit_structure

        from services.structure_service import recalc_capacities

        # capacidade dos níveis das estantes com estrutura: recalculada pelas medidas (dados antigos e mudanças)
        recalc_capacities(db, drop_redundant=_CAPS_MIGRATED)
        from services.level_service import spill_overflow

        spill_overflow(db)  # bins acima da capacidade do nível ocupam os níveis seguintes da estante
        from services.bin_content_service import refresh_contents

        refresh_contents(db)  # conteúdo por bin física (distribuição presumida onde não foi informado)
        fit_structure(db)  # vão menor que a bin (dados antigos): a estrutura acompanha a bin
        db.commit()
