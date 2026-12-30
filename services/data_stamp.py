"""Carimbo do CONTEÚDO dos dados que uma otimização lê: muda quando qualquer valor muda.

Serve para saber se uma rodada guardada (services/run_store, services/or_engine.cached, plano do projeto) ainda vale, e
se uma execução do histórico é a mesma de antes (services/run_history). Lê todas as tabelas da empresa, menos as de
`SKIP`: uma tabela nova entra sozinha, para ninguém precisar lembrar de incluí-la. Compara os valores, não a data da
última alteração (que tem resolução de 1 segundo) nem totais (que não mudam quando dois valores trocam de lugar).
"""
from __future__ import annotations

from hashlib import blake2b

from sqlalchemy import text

# tabelas que não entram: o que o sistema registra sobre as otimizações e cadastros que nenhuma otimização lê
SKIP = {"optimization_runs", "optimization_applies", "recomposition_logs",  # resultados e histórico
        "site_projects",  # a configuração do projeto já está na chave do plano dele
        "standard_measures",  # atalhos de digitação das medidas
        "user_companies"}  # acesso dos usuários
# colunas que não mudam o resultado: datas, desenho no 3D e a marca de ocupado (sai do saldo e das bins)
SKIP_COLS = {"created_at", "updated_at", "company_id", "appearance", "look_model", "is_occupied", "flow"}
# gravadas pela própria rodada (capacidade recalculada e distribuição presumida do saldo nas bins)
DERIVED = {"level_capacities", "bin_contents"}
# tabelas de ligação, sem empresa própria: (colunas, junção com a tabela da empresa)
LINKS = {"packaging_branches": "JOIN product_packagings o ON o.id = t.packaging_id",
         "product_packaging_skips": "JOIN products o ON o.id = t.product_id",
         "branch_warehouse": "JOIN branches o ON o.id = t.branch_id"}


def _tables() -> dict:
    """{tabela: [colunas]} dos dados da empresa. O id entra só nas tabelas a que outras se referem: nas demais ele muda
    quando o mesmo conteúdo é gravado de novo."""
    from database import Base
    from models.entities import TenantMixin
    from services.tenancy import _tenant_tables

    meta = Base.metadata.tables
    referred = {fk.column.table.name for t in meta.values() for fk in t.foreign_keys}
    out = {}
    for t in _tenant_tables(TenantMixin):
        if t.name not in SKIP:
            out[t.name] = [c.name for c in t.columns
                           if c.name not in SKIP_COLS and (c.name != "id" or t.name in referred)]
    for name in LINKS:
        out[name] = [c.name for c in meta[name].columns]
    return dict(sorted(out.items()))


_COLS: dict = {}


def digest(db, derived: bool = True) -> tuple:
    """((tabela, linhas, resumo do conteúdo), …) da empresa ativa. `derived=False`: sem o que a própria rodada grava."""
    from services import tenancy

    cols = _COLS or _COLS.update(_tables()) or _COLS
    cid = tenancy.current()
    sqlite = db.get_bind().dialect.name == "sqlite"  # a filial fictícia é SQLite mesmo com o app em PostgreSQL
    out: list = [("company", cid, 0)]
    for name, cs in cols.items():
        if name in DERIVED and not derived:
            continue
        lst = ", ".join(f't."{c}"' for c in cs)
        src = f"FROM {name} t {LINKS.get(name, '')} WHERE {'o' if name in LINKS else 't'}.company_id = :c"
        if sqlite:
            n = total = 0
            for row in db.execute(text(f"SELECT {lst} {src}"), {"c": cid}):
                n += 1
                total += int.from_bytes(blake2b(repr(tuple(row)).encode(), digest_size=8).digest(), "big")
        else:
            n, total = db.execute(text(f"SELECT COUNT(*), COALESCE(SUM(hashtextextended(ROW({lst})::text, 0)), 0) {src}"),
                                  {"c": cid}).one()
        out.append((name, int(n), str(total)))  # a soma não depende da ordem das linhas
    return tuple(out)


def informed(db) -> dict:
    """O que as pessoas informaram nas tabelas que a própria rodada também grava (`DERIVED`), valor a valor:
    "limits" = {(nível, tipo): limite manual} e "contents" = {endereço: {(tipo, nº, produto, quantidade)}}."""
    from sqlalchemy import select

    from models import BinContent, LevelCapacity

    limits = {(lv, t): n for lv, t, n in db.execute(
        select(LevelCapacity.shelf_level_id, LevelCapacity.bin_type_id, LevelCapacity.manual_bins)
        .where(LevelCapacity.manual_bins.is_not(None)))}
    contents: dict[int, set] = {}
    for lid, *row in db.execute(select(BinContent.location_id, BinContent.bin_type_id, BinContent.seq,
                                       BinContent.product_id, BinContent.quantity).where(BinContent.presumed.is_(False))):
        contents.setdefault(lid, set()).add(tuple(row))
    return {"limits": limits, "contents": contents}


def same_informed(db, before: dict) -> bool:
    """O que foi informado continua como em `before`? Não conta o que a própria rodada descarta: o limite de um tipo que
    não cabe no nível (structure_service.recalc_capacities) e o conteúdo que não bate com as bins e o saldo do endereço
    (bin_content_service.refresh_contents)."""
    now = informed(db)
    if any(before["limits"].get(k) != n for k, n in now["limits"].items()) or any(
            before["contents"].get(k) != v for k, v in now["contents"].items()):
        return False
    lost = [k for k in before["limits"] if k not in now["limits"]]
    if lost and not _dropped_limits(db, lost):
        return False
    gone = {k: v for k, v in before["contents"].items() if k not in now["contents"]}
    if gone:
        from services.bin_content_service import coherent, physical_bins, stock_by_location

        phys, stock = physical_bins(db, list(gone)), stock_by_location(db, list(gone))
        return not any(coherent([(t, seq, pid, q) for t, seq, pid, q in rows], phys.get(lid, []), stock.get(lid, {}))
                       for lid, rows in gone.items())
    return True


def _dropped_limits(db, keys: list[tuple]) -> bool:
    """Todos os limites de `keys` = [(nível, tipo)] saíram pelo recálculo: nível de estante com estrutura, tipo inteiro
    com medidas e sem capacidade no nível (se coubesse, o recálculo teria deixado a capacidade gravada)."""
    from sqlalchemy import select

    from models import BayStructure, BinType, LevelCapacity, ShelfLevel
    from services.app_settings import canon

    bay = lambda r: (r.branch_id, r.warehouse_id, canon(r.aisle), canon(r.bay))  # noqa: E731
    built = {bay(r) for r in db.scalars(select(BayStructure))}
    types = {t.id for t in db.scalars(select(BinType))
             if not t.is_fraction and None not in (t.height, t.width, t.length)}
    for lv, t in keys:
        sl = db.get(ShelfLevel, lv)
        if sl is None or bay(sl) not in built or t not in types or db.scalar(select(LevelCapacity.id).where(
                LevelCapacity.shelf_level_id == lv, LevelCapacity.bin_type_id == t)) is not None:
            return False
    return True
