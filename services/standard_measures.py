"""Medidas padrão da empresa (A x L x C + peso opcional) com um apelido curto e único ("Caixa P", "Fardo 12"), que
identifica a medida nos botões da coleta e nos atalhos das medidas em lote: validação, listagem e o formato usado pelas
telas. O apelido fica na coluna `name`."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Optional

import re

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from models import StandardMeasure
from services.i18n import N_, _

FIELDS = (("height", N_("Altura")), ("width", N_("Largura")), ("length", N_("Comprimento")), ("weight", N_("Peso")))
MAX = Decimal(100000)
ALIAS_MAX = 40
_AUTO = re.compile(r"^M(\d+)$", re.I)


def clean_alias(v) -> str:
    """Apelido sem espaços nas pontas nem repetidos (até 40 caracteres)."""
    return " ".join(str(v or "").split())[:ALIAS_MAX]


def alias_taken(db: Session, alias: str, mid: Optional[int] = None) -> bool:
    stmt = select(StandardMeasure.id).where(func.lower(StandardMeasure.name) == alias.lower())
    if mid:
        stmt = stmt.where(StandardMeasure.id != mid)
    return db.scalar(stmt.limit(1)) is not None


def next_alias(db: Session) -> str:
    """Apelido automático para a medida criada sem um (coleta, importação do aparelho): M1, M2…"""
    used = {int(m.group(1)) for n in db.scalars(select(StandardMeasure.name)) if (m := _AUTO.match(n or ""))}
    n = 1
    while n in used:
        n += 1
    return f"M{n}"


def to_dec(v) -> Optional[Decimal]:
    if v is None or v == "":
        return None
    try:
        return Decimal(str(v)).quantize(Decimal("0.001"))
    except (InvalidOperation, ValueError):
        raise ValueError


def validate(db: Session, vals: dict, mid: Optional[int] = None, alias: Optional[str] = None) -> dict[str, str]:
    """Erros por campo (vazio = ok). A, L e C são obrigatórios; o peso é opcional. Não repete a mesma medida.
    Com `alias` (texto, mesmo vazio): o apelido é obrigatório e único na empresa."""
    errors: dict[str, str] = {}
    if alias is not None:
        if not alias:
            errors["name"] = _("Informe o apelido da medida.")
        elif alias_taken(db, alias, mid):
            errors["name"] = _("O apelido {v} já está em uso em outra medida padrão.", v=alias)
    for k, label in FIELDS:
        v = vals.get(k)
        if v is None:
            if k != "weight":
                errors[k] = _("{label} é obrigatório(a).", label=_(label))
        elif v <= 0 or v > MAX:
            errors[k] = _("{label}: informe um valor maior que zero.", label=_(label))
    if any(k in errors for k, _l in FIELDS):
        return errors
    stmt = select(StandardMeasure).where(*[getattr(StandardMeasure, k) == vals[k] for k in ("height", "width", "length")])
    stmt = stmt.where(StandardMeasure.weight.is_(None) if vals.get("weight") is None else StandardMeasure.weight == vals["weight"])
    if mid:
        stmt = stmt.where(StandardMeasure.id != mid)
    if db.scalar(stmt.limit(1)) is not None:
        errors["height"] = _("Essa medida padrão já existe.")
    return errors


def usage(db: Session) -> dict[int, int]:
    """{medida: nº de SKUs que estão com ela agora} (mesma A × L × C e, se a medida tem peso, o mesmo peso). O produto
    não guarda vínculo com a medida padrão: é a contagem real, que acompanha a coleta, o lote, a edição do produto e o
    "aplicar para os itens que usam"."""
    from sqlalchemy import and_, or_

    from models import Product

    S = StandardMeasure
    on = and_(Product.height == S.height, Product.width == S.width, Product.length == S.length,
              or_(S.weight.is_(None), Product.weight == S.weight))
    return dict(db.execute(select(S.id, func.count(Product.id)).select_from(S).join(Product, on).group_by(S.id)).all())


def ordered(db: Session) -> list[StandardMeasure]:
    """As mais usadas (nº de SKUs com a medida) primeiro; depois das menores para as maiores. Cada medida sai com
    `uses` = essa contagem (só na memória: a coluna não é gravada)."""
    n = usage(db)
    items = list(db.scalars(select(StandardMeasure)))
    for m in items:
        m.live_uses = n.get(m.id, 0)
    return sorted(items, key=lambda m: (-m.live_uses, m.height, m.width, m.length, m.id))


def as_dict(m: StandardMeasure) -> dict:
    return {"id": m.id, "name": m.name or "", "uses": m.live_uses if hasattr(m, "live_uses") else usage_of(m),
            **{k: float(getattr(m, k)) if getattr(m, k) is not None else None for k, _l in FIELDS}}


DIMS = ("height", "width", "length")


def users_of(db: Session, m) -> list[int]:
    """Ids dos produtos que "usam" a medida: o produto não guarda vínculo com a medida padrão, então são os que estão com
    a mesma A × L × C (e o mesmo peso, quando a medida tem peso). `m` = a medida ou um dict com os valores."""
    from models import Product

    get = (lambda k: m.get(k)) if isinstance(m, dict) else (lambda k: getattr(m, k))
    if any(get(k) is None for k in DIMS):
        return []
    stmt = select(Product.id).where(*[getattr(Product, k) == get(k) for k in DIMS])
    if get("weight") is not None:
        stmt = stmt.where(Product.weight == get("weight"))
    return list(db.scalars(stmt.order_by(Product.sku)))


def usage_of(m) -> int:
    """Nº de SKUs com a medida (uma só)."""
    from sqlalchemy.orm import object_session

    db = object_session(m)
    return len(users_of(db, m)) if db is not None else 0
