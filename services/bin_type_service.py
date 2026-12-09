"""Tipos de bin que são fração (compartimento) de uma bin inteira: ex. "1/2 P" = metade da bin P."""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from models import BinType
from services.i18n import _

MAX_CELLS = 48
Q = Decimal("0.0001")


def parse_grid(cols: str, rows: str, fraction: str = "", axis: str = "width") -> tuple[Optional[tuple[int, int]], str]:
    """Divisão da bin pai: colunas (na largura) × fileiras (no comprimento). Também aceita só a fração ("1/2"),
    dividida na direção `axis` (compatível com a versão anterior). Vazio -> (None, '')."""
    def num(v):
        v = (v or "").strip()
        if not v:
            return None
        if not v.isdigit() or int(v) < 1:
            raise ValueError
        return int(v)
    try:
        c, r = num(cols), num(rows)
    except ValueError:
        return None, _("Divisões: use números inteiros a partir de 1.")
    if c is None and r is None:
        f = (fraction or "").replace(" ", "")
        if not f:
            return None, ""
        m = re.fullmatch(r"1/(\d+)", f)
        if not m or int(m.group(1)) < 2:
            return None, _("Fração inválida: use 1/2, 1/3, 1/4… (ou informe as divisões).")
        n = int(m.group(1))
        c, r = (1, n) if axis == "length" else (n, 1)
    c, r = c or 1, r or 1
    if c * r < 2:
        return None, _("A divisão precisa ter ao menos 2 compartimentos (ex.: 2 × 1).")
    if c * r > MAX_CELLS:
        return None, _("No máximo {MAX_CELLS} compartimentos por bin.", MAX_CELLS=MAX_CELLS)
    return (c, r), ""


def derived_dims(parent: BinType, cols: int, rows: int, thick=None) -> dict:
    """Dimensões internas do compartimento a partir da bin pai (grade cols × rows). `thick` = espessura das
    divisórias (cm), nos dois sentidos: a largura desconta as cols − 1 divisórias e o comprimento as rows − 1. O volume
    informado na bin pai é rateado pela área que sobra para cada compartimento; o peso, pelo nº de compartimentos."""
    n = Decimal(cols * rows)
    t = Decimal(str(thick)) if thick else Decimal(0)
    q = lambda v, d: (v / Decimal(d)).quantize(Q) if v is not None else None  # noqa: E731

    def cell(v, k):  # medida de um compartimento: (pai − divisórias) ÷ partes
        return ((v - (k - 1) * t) / Decimal(k)).quantize(Q) if v is not None else None

    w, ln = cell(parent.width, cols), cell(parent.length, rows)
    vol = q(parent.max_volume, n)
    if vol is not None and t and parent.width and parent.length and w and ln:
        vol = (vol * (w * cols / parent.width) * (ln * rows / parent.length)).quantize(Q)
    return {"height": parent.height, "width": w, "length": ln, "max_weight": q(parent.max_weight, n), "max_volume": vol}


def thick_error(parent: Optional[BinType], cols: int, rows: int, thick) -> str:
    """Mensagem se as divisórias não deixam espaço no compartimento ('' = ok)."""
    if not thick or parent is None:
        return ""
    t = Decimal(str(thick))
    for v, k, lbl in ((parent.width, cols, _("largura")), (parent.length, rows, _("comprimento"))):
        if v is not None and k > 1 and v - (k - 1) * t <= 0:
            return _("Divisórias grossas demais: não sobra espaço na {lbl} da bin pai ({v} cm).", lbl=lbl, v=f"{float(v):g}")
    return ""


def refresh_children(db: Session, parent: BinType) -> int:
    """Atualiza as frações com dimensões automáticas quando a bin pai muda. Retorna quantas mudaram."""
    n = 0
    for c in db.scalars(select(BinType).where(BinType.parent_id == parent.id)):
        if c.dims_auto and c.is_fraction:
            for k, v in derived_dims(parent, *c.grid, c.div_thick).items():
                setattr(c, k, v)
            n += 1
    return n


def outer_kw(bt: BinType) -> dict:
    """Medidas externas do tipo para o BinSpec (ext_h/ext_w/ext_l; None = a interna)."""
    f = lambda v: float(v) if v is not None else None  # noqa: E731
    return {"ext_h": f(bt.out_height), "ext_w": f(bt.out_width), "ext_l": f(bt.out_length)}


def footprint_width(bt: BinType) -> Optional[float]:
    """Largura de frente "rateada" de um tipo (por fora): num compartimento, a fração da largura da bin pai."""
    if bt.is_fraction and bt.parent is not None and bt.parent.out_width is not None:
        return float(bt.parent.out_width) * bt.fraction
    return float(bt.out_width) if bt.out_width is not None else None


def physical_parents(qty: int, bt: BinType) -> int:
    """Quantas bins pai (inteiras) ocupam `qty` compartimentos deste tipo."""
    if not bt.is_fraction:
        return qty
    k = bt.per_parent
    return -(-qty // k)
