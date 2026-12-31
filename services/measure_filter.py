"""Filtro pelas medidas atuais do produto (altura, largura e comprimento), para achar os SKUs que estão com uma medida
errada e corrigi-la de uma vez (Medidas em lote e Embalagens dos produtos)."""
from __future__ import annotations

from decimal import Decimal
from itertools import permutations
from typing import Mapping

from sqlalchemy import and_, case, false, func, literal, or_, select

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


PICK_LIMIT = 300  # medidas na lista de escolha (as mais comuns)


def options(db, stmt) -> list[tuple]:
    """[(altura, largura, comprimento, quantos)] das medidas que existem hoje no resultado de `stmt` (com os outros
    filtros da tela, sem o de medidas), das mais comuns para as menos: a lista de escolha do filtro."""
    dims = (Product.height, Product.width, Product.length)
    n = func.count()
    return [tuple(r) for r in db.execute(
        stmt.where(*[c > 0 for c in dims]).with_only_columns(*dims, n).order_by(None).group_by(*dims)
        .order_by(n.desc(), *dims).limit(PICK_LIMIT))]


def in_other_order(db, stmt, f: Mapping) -> int:
    """Nada tem as medidas do filtro nesta ordem: quantos têm as mesmas em outra ordem (0 = nenhum)."""
    if f.get("mperm") or not any(f.get(k) for k in KEYS):
        return 0
    found = stmt.where(*conditions({**f, "mperm": "1"})).order_by(None).subquery()
    return db.scalar(select(func.count()).select_from(found)) or 0


def nearest(db, stmt, f: Mapping, limit: int = 5) -> list[tuple]:
    """Nada tem as medidas do filtro: as mais próximas que existem, só nos campos preenchidos (vazio = None):
    [(altura, largura, comprimento, quantos)]."""
    try:
        vals = values(f)
    except ValueError:
        return []
    used = [(c, v) for c, v in zip((Product.height, Product.width, Product.length), vals) if v is not None]
    if not used:
        return []
    n, cols = func.count(), [c for c, _v in used]
    # a diferença é somada no banco, na escala em que as medidas são gravadas (inteiro)
    far = sum(case((c >= v, c - literal(v, c.type)), else_=literal(v, c.type) - c) for c, v in used)
    out = []
    for r in db.execute(stmt.where(*[c > 0 for c in cols]).with_only_columns(*cols, n).order_by(None).group_by(*cols)
                        .order_by(func.min(far), n.desc(), *cols).limit(limit)):
        got = iter(r)
        out.append((*[next(got) if v is not None else None for v in vals], r[-1]))
    return out


def status(db, stmt, f: Mapping, total: int) -> dict:
    """O que a tela diz ao lado do filtro de medidas: quantos achou ou, sem nenhum, onde procurar. `stmt` = os outros
    filtros, sem o de medidas."""
    if not any(f.get(k) for k in KEYS):
        return {}
    if total:
        return {"total": total}
    other = in_other_order(db, stmt, f)
    return {"total": 0, "other": other, "near": [] if other else nearest(db, stmt, f)}
