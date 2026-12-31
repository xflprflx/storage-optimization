"""Filtro pelas medidas atuais do produto (altura, largura e comprimento), para achar os SKUs que estão com uma medida
errada e corrigi-la de uma vez (Medidas em lote e Embalagens dos produtos)."""
from __future__ import annotations

from decimal import Decimal
from itertools import permutations
from typing import Mapping

from sqlalchemy import and_, false, or_

from models import Product

KEYS = ("mh", "mw", "ml")  # altura, largura e comprimento atuais
PARAMS = KEYS + ("mperm",)  # mperm: as mesmas medidas em qualquer ordem


def from_params(params: Mapping, prefix: str = "") -> dict:
    """Os campos do filtro na URL ou no formulário (`prefix` = "f_" nos campos ocultos do formulário de aplicar)."""
    return {k: str(params.get(prefix + k) or "").strip() for k in PARAMS}


def values(f: Mapping) -> list:
    """As três medidas do filtro (None = qualquer uma). Número inválido: ValueError."""
    from services.file_reader import parse_decimal

    return [parse_decimal(f.get(k)) for k in KEYS]


def conditions(f: Mapping) -> list:
    """Condições SQL do filtro. Um número inválido não acha nada: ignorá-lo aplicaria a correção em todos os SKUs."""
    from services.i18n import is_imperial

    try:
        vals = [v for v in values(f)]
    except ValueError:
        return [false()]
    if all(v is None for v in vals):
        return []
    # a tela arredonda (2 casas em cm; no imperial, 1 casa em polegadas): vale o que aparece igual nela
    tol = Decimal("0.13") if is_imperial() else Decimal("0.005")
    cols = (Product.height, Product.width, Product.length)

    def same(order) -> object:
        return and_(*[c.between(v - tol, v + tol) for c, v in zip(order, vals) if v is not None])

    if f.get("mperm"):
        return [or_(*[same(p) for p in permutations(cols)])]
    return [same(cols)]
