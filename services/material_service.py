"""Tipo de material do produto: normalização, opções para filtros e filtro reutilizável."""
from __future__ import annotations

import re
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from models import Product

NO_MATERIAL = "__none__"  # valor do filtro para "produtos sem tipo de material"
MAX_LEN = 60


def clean_material(raw) -> str:
    return re.sub(r"\s+", " ", str(raw or "")).strip()[:MAX_LEN]


class MaterialResolver:
    """Reaproveita a grafia já cadastrada (sem diferenciar maiúsculas/minúsculas):
    'eletronico' digitado vira 'Eletronico' se já existir assim."""

    def __init__(self, db: Session):
        self.known: dict[str, str] = {}
        for (v,) in db.execute(select(Product.material_type).distinct().where(Product.material_type != "")):
            self.known.setdefault(v.casefold(), v)

    def __call__(self, raw) -> str:
        v = clean_material(raw)
        if not v:
            return ""
        return self.known.setdefault(v.casefold(), v)


def material_types(db: Session) -> list[tuple[str, int]]:
    """[(tipo, nº de produtos)] em ordem alfabética (inclui '' para os sem tipo, se houver)."""
    rows = db.execute(select(Product.material_type, func.count()).group_by(Product.material_type)).all()
    return sorted(rows, key=lambda r: (r[0] == "", r[0].casefold()))


def material_condition(value: Optional[str]):
    """Condição SQL sobre Product.material_type para o valor do filtro (None = sem filtro)."""
    value = (value or "").strip()
    if not value:
        return None
    if value == NO_MATERIAL:
        return Product.material_type == ""
    return Product.material_type == value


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


def product_conditions(material: Optional[str] = "", pack: Optional[str] = "") -> list:
    """Condições dos filtros de produto (tipo de material e tipo de embalagem) que estão preenchidos."""
    return [c for c in (material_condition(material), pack_condition(pack)) if c is not None]
