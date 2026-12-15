"""Medidas padrão da empresa (A x L x C + peso opcional): validação, listagem e o formato usado pelas telas."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from models import StandardMeasure
from services.i18n import N_, _

FIELDS = (("height", N_("Altura")), ("width", N_("Largura")), ("length", N_("Comprimento")), ("weight", N_("Peso")))
MAX = Decimal(100000)


def to_dec(v) -> Optional[Decimal]:
    if v is None or v == "":
        return None
    try:
        return Decimal(str(v)).quantize(Decimal("0.001"))
    except (InvalidOperation, ValueError):
        raise ValueError


def validate(db: Session, vals: dict, mid: Optional[int] = None) -> dict[str, str]:
    """Erros por campo (vazio = ok). A, L e C são obrigatórios; o peso é opcional. Não repete a mesma medida."""
    errors: dict[str, str] = {}
    for k, label in FIELDS:
        v = vals.get(k)
        if v is None:
            if k != "weight":
                errors[k] = _("{label} é obrigatório(a).", label=_(label))
        elif v <= 0 or v > MAX:
            errors[k] = _("{label}: informe um valor maior que zero.", label=_(label))
    if errors:
        return errors
    stmt = select(StandardMeasure).where(*[getattr(StandardMeasure, k) == vals[k] for k in ("height", "width", "length")])
    stmt = stmt.where(StandardMeasure.weight.is_(None) if vals.get("weight") is None else StandardMeasure.weight == vals["weight"])
    if mid:
        stmt = stmt.where(StandardMeasure.id != mid)
    if db.scalar(stmt.limit(1)) is not None:
        errors["height"] = _("Essa medida padrão já existe.")
    return errors


def ordered(db: Session) -> list[StandardMeasure]:
    """As mais usadas primeiro; depois das menores para as maiores."""
    return list(db.scalars(select(StandardMeasure).order_by(StandardMeasure.uses.desc(), StandardMeasure.height,
                                                            StandardMeasure.width, StandardMeasure.length,
                                                            StandardMeasure.id)))


def as_dict(m: StandardMeasure) -> dict:
    return {"id": m.id, "name": m.name or "", "uses": m.uses,
            **{k: float(getattr(m, k)) if getattr(m, k) is not None else None for k, _l in FIELDS}}
