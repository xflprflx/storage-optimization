"""Corrigir embalagens em massa: troca o modelo e/ou a quantidade de dentro das embalagens escolhidas dos produtos.

A prévia e a gravação usam a mesma função (`fix`): a prévia desfaz a transação depois de montar as linhas. O peso cheia
e a paletização das embalagens que mudam, e das que as contêm (caixa → master), são refeitos pelas medidas.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from services.i18n import _

KEEP, CALC, SET = "keep", "calc", "set"  # quantidade: a atual, a calculada pelas medidas ou a informada


@dataclass
class Fixed:
    product_id: int
    sku: str
    name: str
    dims: tuple
    before: dict
    after: dict
    inner: str = ""
    warnings: list = field(default_factory=list)
    outer: bool = False  # não foi escolhida: mudou porque contém uma das escolhidas


@dataclass
class Result:
    rows: list = field(default_factory=list)
    skipped: list = field(default_factory=list)  # [(produto, SKU, embalagem, motivo)]
    same: int = 0  # já estavam assim


def load(db: Session, ids: list[int]) -> list:
    """As embalagens escolhidas, com o que o cálculo lê do produto."""
    from models import PackagingPallet, Product, ProductPackaging

    packs = selectinload(ProductPackaging.product).selectinload(Product.packagings)
    out = []
    for i in range(0, len(ids), 900):
        out += db.scalars(select(ProductPackaging).where(ProductPackaging.id.in_(ids[i:i + 900])).options(
            packs.selectinload(ProductPackaging.model), packs.selectinload(ProductPackaging.inner),
            packs.selectinload(ProductPackaging.pallets).selectinload(PackagingPallet.pallet_type)))
    return sorted(out, key=lambda k: (k.product.sku, k.sort or 0, k.id))


def _state(k) -> dict:
    return {"model": k.model.code if k.model else k.name, "qty": k.inner_qty, "weight": k.weight,
            "pallets": [(pp.pallet_type.code if pp.pallet_type else "", pp.layer, pp.layers) for pp in k.pallets]}


def _inside_first(prod) -> list:
    """As embalagens do produto, as de dentro antes das que as contêm."""
    def depth(k) -> int:
        n, x = 0, k.inner
        while x is not None and n <= 10:
            n, x = n + 1, x.inner
        return n
    return sorted(prod.packagings, key=lambda k: (depth(k), k.sort or 0, k.id))


def fix(db: Session, packs: list, model=None, mode: str = KEEP, qty: Optional[int] = None) -> Result:
    """Aplica nas embalagens (sem commit). `model` None = o modelo não muda."""
    from services.packaging import check, dims_of, fit_in_case, inner_dims, space_of, weight_of
    from services.packaging_recalc import pallet_layers

    res, memo = Result(), {}
    chosen = {k.id for k in packs}

    def fit(k, prod) -> int:
        a, b = inner_dims(k, prod), space_of(k)
        if not (all(a) and all(b)):
            return 0
        if (a, b) not in memo:
            memo[(a, b)] = fit_in_case(a, None, b)
        return memo[(a, b)]

    products = {k.product_id: k.product for k in packs}
    for prod in products.values():
        touched: dict[int, bool] = {}  # embalagem alterada -> mudou de tamanho
        for k in _inside_first(prod):
            before, sized, target = _state(k), False, k.id in chosen
            inner_changed = k.inner_id in touched
            if target:
                old_model, old_name, old_qty = k.model, k.name, k.inner_qty
                why = ""
                if model is not None and k.model_id != model.id:
                    if any(x is not k and x.model_id == model.id for x in prod.packagings):
                        why = _("o SKU já tem uma embalagem {code}", code=model.code)
                    else:
                        k.model, k.model_id, k.name, sized = model, model.id, model.code[:40], True
                if not why and mode == SET:
                    k.inner_qty = qty
                if not why and (sized or mode == CALC):
                    known = all(inner_dims(k, prod)) and all(space_of(k))
                    n = fit(k, prod)
                    if known and not n:
                        why = _("o conteúdo não cabe no modelo {code} em nenhuma posição", code=k.name)
                    elif not known and mode == CALC:
                        why = _("faltam medidas para calcular a quantidade")
                    elif mode == CALC:
                        k.inner_qty = n
                if why:
                    k.model, k.model_id, k.name, k.inner_qty = old_model, old_model.id if old_model else None, old_name, old_qty
                    res.skipped.append((prod.id, prod.sku, before["model"], why))
                    sized = target = False
            if not target and inner_changed and touched[k.inner_id] and mode == CALC:
                k.inner_qty = fit(k, prod) or k.inner_qty  # a de dentro mudou de tamanho
            changed = sized or k.inner_qty != before["qty"]
            if not changed and not inner_changed:
                res.same += target
                continue
            old = k.weight
            k.weight = None
            w = weight_of(k, prod)
            if w is not None:
                k.weight = Decimal(str(round(w, 3)))
            elif not inner_changed and k.inner_qty == before["qty"]:
                k.weight = old  # sem o peso do produto não dá para calcular, e o conteúdo é o mesmo
            for pp, a, b in pallet_layers(k, dims_of(k), k.weight, memo):
                pp.layer, pp.layers = a, b
            after = _state(k)
            if after == before:
                continue
            touched[k.id] = sized
            row = Fixed(prod.id, prod.sku, prod.name, (prod.height, prod.width, prod.length), before, after,
                        k.inner.name if k.inner is not None else "", check(k, prod), not target)
            res.rows.append(row)
    db.flush()
    return res


def too_many(db: Session, product_ids) -> int:
    """Quantos dos produtos têm embalagem com mais conteúdo do que cabe pelas medidas atuais (ex.: a medida do produto
    foi corrigida depois)."""
    from models import ProductPackaging
    from services.packaging import fit_in_case, inner_dims, space_of

    ids, memo, bad = sorted(set(product_ids)), {}, set()
    for i in range(0, len(ids), 900):
        for k in db.scalars(select(ProductPackaging).where(ProductPackaging.product_id.in_(ids[i:i + 900]),
                                                           ProductPackaging.inner_qty.is_not(None))
                            .options(selectinload(ProductPackaging.product), selectinload(ProductPackaging.model),
                                     selectinload(ProductPackaging.inner).selectinload(ProductPackaging.model))):
            a, b = inner_dims(k, k.product), space_of(k)
            if not (all(a) and all(b)):
                continue
            if (a, b) not in memo:
                memo[(a, b)] = fit_in_case(a, None, b)
            if k.inner_qty > memo[(a, b)]:
                bad.add(k.product_id)
    return len(bad)
