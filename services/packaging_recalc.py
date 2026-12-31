"""Recalcular Capacidade de um modelo de embalagem: refaz pelas medidas atuais o que ficou gravado com as antigas.

A quantidade de dentro, o peso cheia e a paletização de cada embalagem são gravados no produto e valem até alguém
mudar (podem ter sido informados pelo usuário). Quando as medidas do modelo mudam, aqui se compara o gravado com o que
cabe hoje, em cada SKU que usa o modelo — nele e nas embalagens que o contêm (caixa → master) —, e o usuário escolhe o
que gravar. O "Contém" dos modelos (este e os que o contêm) entra na mesma conferência.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from types import SimpleNamespace
from typing import Iterable, Optional

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, selectinload

from services.i18n import _

SIZES = ("height", "width", "length", "in_height", "in_width", "in_length", "tare")


def measures(m) -> tuple:
    """Medidas do modelo que mudam o que cabe nele, onde ele cabe ou o peso cheia."""
    return tuple(getattr(m, k) for k in SIZES)


@dataclass
class Line:
    """Uma embalagem do produto: o gravado e o recalculado."""
    k: object
    qty: Optional[int]
    weight: Optional[Decimal]
    pallets: list = field(default_factory=list)  # [(paletização, camada, camadas)] recalculadas
    why: str = ""  # por que a quantidade não pode ser recalculada (fica a gravada)

    @property
    def qty_changed(self) -> bool:
        return self.qty != self.k.inner_qty

    @property
    def weight_changed(self) -> bool:
        a, b = self.k.weight, self.weight
        return (a is None) != (b is None) or (a is not None and abs(a - b) > Decimal("0.0005"))

    @property
    def pallets_changed(self) -> bool:
        return any((pp.layer, pp.layers) != (a, b) for pp, a, b in self.pallets)

    @property
    def changed(self) -> bool:
        return self.qty_changed or self.weight_changed or self.pallets_changed


@dataclass
class Row:
    product: object
    lines: list[Line]

    @property
    def changed(self) -> bool:
        return any(ln.changed for ln in self.lines)

    @property
    def only_weight(self) -> bool:
        """Só o peso cheia difere: pode ser um peso medido na balança, por isso não vem marcado."""
        return self.changed and not any(ln.qty_changed or ln.pallets_changed for ln in self.lines)

    @property
    def problems(self) -> list[str]:
        return [f"{ln.k.name}: {ln.why}" for ln in self.lines if ln.why]


@dataclass
class ContentRow:
    """Um item do "Contém": `qty` do modelo de dentro no modelo de fora; `fit` = quantos cabem hoje."""
    c: object
    fit: int

    @property
    def changed(self) -> bool:
        return bool(self.fit) and self.c.qty != self.fit


@dataclass
class Plan:
    rows: list[Row]  # SKUs com algo diferente do gravado
    contents: list[ContentRow]  # itens do "Contém" com quantidade diferente, ou que não cabem mais
    blocked: list[Row]  # SKUs com embalagem que não pode ser calculada (o gravado fica)
    total: int  # SKUs que usam o modelo

    @property
    def outdated(self) -> list[Row]:
        """SKUs com quantidade ou paletização diferente da calculada."""
        return [r for r in self.rows if not r.only_weight]


def product_ids(db: Session, model_ids: Iterable[int]) -> set[int]:
    from models import ProductPackaging

    ids = list(model_ids)
    return set(db.scalars(select(ProductPackaging.product_id).where(ProductPackaging.model_id.in_(ids)))) if ids else set()


def _chain(prod, mid: int) -> list:
    """As embalagens do produto que usam o modelo e as que as contêm, de dentro para fora."""
    out = [k for k in prod.packagings if k.model_id == mid]
    grew = True
    while grew:
        inside = {k.id for k in out}
        more = [k for k in prod.packagings if k.inner_id in inside and k.id not in inside]
        out += more
        grew = bool(more)
    return out


def pallet_layers(k, case: tuple, weight, memo: dict) -> list[tuple]:
    """[(paletização, por camada, camadas)] da embalagem, recalculadas pelas medidas (`case`) e pelo peso."""
    from services.packaging import suggest_pallet

    out = []
    kinds = [pp.pallet_type_id for pp in k.pallets]
    for pp in k.pallets:
        key = ("pal", case, weight, pp.pallet_type_id)
        if key not in memo:
            memo[key] = suggest_pallet(case, float(weight) if weight is not None else None,
                                       pp.pallet_type) if all(case) else (0, 0)
        a, b = memo[key]
        if not (a and b):  # não cabe no palete: fica a gravada
            a, b = pp.layer, pp.layers
        elif kinds.count(pp.pallet_type_id) > 1 and pp.layers:
            b = min(b, pp.layers)  # palete baixo e alto: as camadas escolhidas ficam, até o que cabe
        out.append((pp, a, b))
    return out


def _row(prod, mid: int, memo: dict) -> Row:
    from services.packaging import _K, dims_of, fit_in_case, inner_dims, qty_problem, space_of, weight_of

    new: dict[int, _K] = {}
    lines = []
    for k in _chain(prod, mid):
        c = _K(name=k.name, model=k.model, inner=new.get(k.inner_id, k.inner), inner_qty=None, weight=None)
        why = qty_problem(c, prod)
        if why:
            c.inner_qty = k.inner_qty
        else:
            key = (inner_dims(c, prod), space_of(c))
            if key not in memo:
                memo[key] = fit_in_case(key[0], None, key[1])
            c.inner_qty = memo[key]
        w = weight_of(c, prod)
        c.weight = Decimal(str(round(w, 3))) if w is not None else k.weight
        pallets = pallet_layers(k, dims_of(c), c.weight, memo)
        new[k.id] = c
        lines.append(Line(k, c.inner_qty, c.weight, pallets, why or ""))
    return Row(prod, lines)


def plan(db: Session, m, only: Optional[set[int]] = None) -> Plan:
    """O que mudaria recalculando pelas medidas atuais, nos SKUs que usam o modelo (`only`: só estes). Não grava."""
    from models import PackagingModelContent, PackagingPallet, Product, ProductPackaging
    from services.packaging import dims_of, fit_in_case, inside_of

    ids = sorted(product_ids(db, [m.id]) if only is None else product_ids(db, [m.id]) & only)
    prods = []
    packs = selectinload(Product.packagings)
    for i in range(0, len(ids), 900):
        prods += db.scalars(select(Product).where(Product.id.in_(ids[i:i + 900])).options(
            packs.selectinload(ProductPackaging.model), packs.selectinload(ProductPackaging.inner),
            packs.selectinload(ProductPackaging.pallets).selectinload(PackagingPallet.pallet_type)))
    memo: dict = {}
    rows = [_row(p, m.id, memo) for p in sorted(prods, key=lambda p: p.sku)]
    contents = []
    C = PackagingModelContent
    for c in db.scalars(select(C).where(or_(C.model_id == m.id, C.inner_model_id == m.id)).order_by(C.model_id, C.sort)):
        inner, space = dims_of(SimpleNamespace(model=c.inner_model)), inside_of(c.model)
        if all(inner) and all(space):
            contents.append(ContentRow(c, fit_in_case(inner, None, space)))
    return Plan([r for r in rows if r.changed], [c for c in contents if c.changed or not c.fit],
                [r for r in rows if r.problems], len(rows))


def apply(db: Session, m, pids: set[int], content_ids: set[int]) -> tuple[int, int]:
    """Grava o recálculo nos SKUs e nos itens do "Contém" escolhidos, e refaz a distribuição calculada das bins deles.
    Retorna (SKUs, itens do "Contém") gravados."""
    from services.bin_content_service import refresh_products

    p = plan(db, m, pids)
    for r in p.rows:
        for ln in r.lines:
            ln.k.inner_qty, ln.k.weight = ln.qty, ln.weight
            for pp, a, b in ln.pallets:
                pp.layer, pp.layers = a, b
    done = [c for c in p.contents if c.changed and c.c.id in content_ids]
    for c in done:
        c.c.qty = c.fit
    db.flush()
    refresh_products(db, {r.product.id for r in p.rows})
    return len(p.rows), len(done)


def after_import(db: Session, codes: set[str], linked: set[str] = frozenset()) -> list[str]:
    """Depois de importar medidas novas em modelos existentes: refaz a distribuição das bins dos SKUs que os usam e
    avisa os modelos com quantidade gravada diferente da calculada. `linked`: modelos com o "Contém" informado (os SKUs
    que usam o que vai dentro deles os herdam)."""
    from models import PackagingModel
    from services.bin_content_service import refresh_products
    from services.packaging import inheriting_ids, refill_missing

    if not codes and not linked:
        return []
    db.flush()
    found = list(db.scalars(select(PackagingModel).order_by(PackagingModel.code)))
    ms = [m for m in found if m.code in codes]
    pids = product_ids(db, [m.id for m in ms])
    refill_missing(db, pids)
    refresh_products(db, pids | inheriting_ids(db, [m.id for m in found if m.code in codes or m.code in linked]))
    notes = []
    for m in ms:
        n = len(plan(db, m).outdated)
        if n:
            notes.append(_("{code}: {n} SKU(s) com quantidade ou paletização diferente da calculada pelas medidas novas. "
                           "Abra o modelo de embalagem e use Recalcular Capacidade.", code=m.code, n=n))
    return notes
