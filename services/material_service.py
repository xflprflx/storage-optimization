"""Tipo de material do produto: normalização, opções para filtros e filtro reutilizável.

O produto tem um tipo geral (Product.material_type) e cada filial pode ter o seu (StockPolicy.material_type; vazio = o
geral). O que vale numa filial é `branch_material` (SQL) ou `branch_materials` (Python)."""
from __future__ import annotations

import re
from typing import Optional

from sqlalchemy import func, or_, select, union
from sqlalchemy.orm import Session, aliased

from models import MaterialTypeRule, Product, StockPolicy

NO_MATERIAL = "__none__"  # valor do filtro para "produtos sem tipo de material"
MAX_LEN = 60


def clean_material(raw) -> str:
    return re.sub(r"\s+", " ", str(raw or "")).strip()[:MAX_LEN]


class MaterialResolver:
    """Reaproveita a grafia já cadastrada (sem diferenciar maiúsculas/minúsculas):
    'eletronico' digitado vira 'Eletronico' se já existir assim."""

    def __init__(self, db: Session):
        self.known: dict[str, str] = {}
        for col in (Product.material_type, StockPolicy.material_type):
            for v in db.scalars(select(col).distinct().where(col != "").order_by(col)):
                self.known.setdefault(v.casefold(), v)

    def __call__(self, raw) -> str:
        v = clean_material(raw)
        if not v:
            return ""
        return self.known.setdefault(v.casefold(), v)


def branch_material(branch):
    """Expressão SQL do tipo de material de Product na filial (`branch` = id ou coluna com a filial da linha)."""
    P = aliased(StockPolicy)
    own = (select(P.material_type).where(P.product_id == Product.id, P.branch_id == branch, P.material_type != "")
           .correlate_except(P).scalar_subquery())
    return func.coalesce(own, Product.material_type)


def branch_materials(db: Session, product_ids) -> dict[int, dict[int, str]]:
    """{produto: {filial: tipo}} só das filiais com um tipo próprio, diferente do geral."""
    out: dict[int, dict[int, str]] = {}
    ids = list({i for i in product_ids if i})
    for i in range(0, len(ids), 900):
        for pid, bid, m in db.execute(select(StockPolicy.product_id, StockPolicy.branch_id, StockPolicy.material_type)
                                      .where(StockPolicy.product_id.in_(ids[i:i + 900]), StockPolicy.material_type != "")):
            out.setdefault(pid, {})[bid] = m
    return out


def own_material(value: str, general: Optional[str]) -> str:
    """O que gravar como tipo da filial: vazio quando é o mesmo do geral."""
    return "" if value.casefold() == (general or "").casefold() else value


def material_types(db: Session) -> list[tuple[str, int]]:
    """[(tipo, nº de produtos)] em ordem alfabética (inclui '' para os sem tipo geral, se houver). O produto conta no
    tipo geral e nos das filiais."""
    pairs = union(select(Product.id.label("pid"), Product.material_type.label("mat")),
                  select(StockPolicy.product_id, StockPolicy.material_type).where(StockPolicy.material_type != "")).subquery()
    rows = [tuple(r) for r in db.execute(select(pairs.c.mat, func.count()).group_by(pairs.c.mat))]
    return sorted(rows, key=lambda r: (r[0] == "", r[0].casefold(), r[0]))


def blocked_materials(db: Session) -> set[str]:
    """Tipos de material (em casefold; "" = sem tipo) que não permitem aumentar o max level."""
    return {n.casefold() for n in db.scalars(select(MaterialTypeRule.name).where(MaterialTypeRule.allow_increase.is_(False)))}


def material_rules(db: Session) -> list[dict]:
    """Tipos de material dos produtos e os bloqueados que ficaram sem produto: [{name, products, allow}], os sem tipo
    por último."""
    counts: dict[str, list] = {}
    for name, n in material_types(db):
        counts.setdefault(name.casefold(), [name, 0])[1] += n
    blocked = blocked_materials(db)
    for name in db.scalars(select(MaterialTypeRule.name).where(MaterialTypeRule.allow_increase.is_(False))
                           .order_by(MaterialTypeRule.id)):
        counts.setdefault(name.casefold(), [name, 0])
    return [{"name": name, "products": n, "allow": key not in blocked}
            for key, (name, n) in sorted(counts.items(), key=lambda kv: (kv[0] == "", kv[0]))]


def save_material_rules(db: Session, allow: dict[str, bool]) -> int:
    """Grava {tipo: permite aumentar o max level}; os tipos fora do dicionário não mudam. Retorna quantos mudaram."""
    rules: dict[str, list] = {}
    for r in db.scalars(select(MaterialTypeRule)):
        rules.setdefault(r.name.casefold(), []).append(r)
    n = 0
    for name, ok in allow.items():
        rows = rules.get(name.casefold(), [])
        if all(r.allow_increase for r in rows) == ok:
            continue
        if not rows:
            db.add(MaterialTypeRule(name=name, allow_increase=ok))
        for r in rows:
            r.allow_increase = ok
        n += 1
    db.flush()
    return n


def material_condition(value: Optional[str], branch=None):
    """Condição SQL sobre o tipo de material do produto para o valor do filtro (None = sem filtro). Com `branch` (id ou
    coluna), vale o tipo na filial; sem filial, o tipo geral ou o de qualquer filial."""
    value = (value or "").strip()
    if not value:
        return None
    want = "" if value == NO_MATERIAL else value
    if branch is not None:
        return branch_material(branch) == want
    if not want:
        return Product.material_type == ""
    P = aliased(StockPolicy)
    return or_(Product.material_type == want,
               select(P.id).where(P.product_id == Product.id, P.material_type == want).correlate_except(P).exists())


# --------------------------------------------------------------------------- #
# Filtro por tipo de embalagem (modelo de embalagem que o produto usa)
# --------------------------------------------------------------------------- #
NO_PACK = "__none__"  # valor do filtro para "produtos sem embalagem"
ANY_PACK = "__any__"  # valor do filtro para "produtos com alguma embalagem"


def pack_types(db: Session) -> list[tuple]:
    """[(id, código, nome, nº de produtos)] dos modelos de embalagem, em ordem de código, e por último (None, '', '', n)
    com os produtos sem embalagem."""
    from models import PackagingModel, ProductPackaging

    n = (select(func.count(func.distinct(ProductPackaging.product_id))).where(ProductPackaging.model_id == PackagingModel.id)
         .correlate(PackagingModel).scalar_subquery())
    rows = [tuple(r) for r in db.execute(select(PackagingModel.id, PackagingModel.code, PackagingModel.name, n)
                                         .order_by(func.lower(PackagingModel.code)))]
    none = db.scalar(select(func.count()).select_from(Product).where(~Product.packagings.any())) or 0
    return rows + [(None, "", "", none)]


def pack_condition(value: Optional[str]):
    """Condição SQL sobre as embalagens do produto para o valor do filtro (None = sem filtro): id do modelo, NO_PACK
    (sem embalagem) ou ANY_PACK (com alguma embalagem)."""
    from models import ProductPackaging

    value = str(value or "").strip()
    if value == NO_PACK:
        return ~Product.packagings.any()
    if value == ANY_PACK:
        return Product.packagings.any()
    if value.isdigit():
        return Product.packagings.any(ProductPackaging.model_id == int(value))
    return None


def product_conditions(material: Optional[str] = "", pack: Optional[str] = "", branch=None) -> list:
    """Condições dos filtros de produto (tipo de material e tipo de embalagem) que estão preenchidos."""
    return [c for c in (material_condition(material, branch), pack_condition(pack)) if c is not None]
