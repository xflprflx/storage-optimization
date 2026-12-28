"""Unitização: as embalagens do produto (em hierarquia) e as paletizações, e a chave que liga/desliga o uso delas.

- embalagens: N por produto (ProductPackaging). Cada uma é feita de `inner_qty` unidades da embalagem de dentro
  (vazio = unidades do produto): display de 6 un. → caixa de 4 displays → master de 2 caixas. Medidas externas e peso
  da embalagem cheia; sem medidas, as do modelo de embalagem. Uma é a padrão (a primeira opção em toda bin);
- herança: a embalagem do SKU que vai dentro de outro modelo ("Contém" dos modelos) dá ao SKU também o modelo de fora,
  sem cadastro (`inherited`), a não ser que ele esteja nas exceções do SKU (Product.skip_models);
- paletizações: X por embalagem (PackagingPallet) — caixas por camada × camadas num tipo de palete (tipo de bin com
  Armazena em = palete). Palete sem paletização cadastrada: calculada pelo arranjo das caixas (e avisada);
- chave de unitização: filial ("off" desligada / "cases" só caixas / "full" caixas e paletes), rodada (só restringe)
  e SKU ("never" = sempre unidades soltas). Vale o mais restrito. Desligada = o cadastro de embalagens é ignorado.
"""
from __future__ import annotations

import math
from dataclasses import replace
from functools import lru_cache
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

PALLET_MAX_H = 150.0  # cm de carga acima da base do palete, quando o tipo não diz (máximo acima da borda)
MODES = ("off", "cases", "full")  # do mais restrito ao mais amplo
RUN_MODES = ("branch", "off", "cases", "full")  # rodada: conforme a filial (padrão) ou o modo escolhido na rodada


def _f(v) -> Optional[float]:
    return float(v) if v is not None else None


# --------------------------------------------------------------------------- #
# Chave de unitização
# --------------------------------------------------------------------------- #
def effective(*modes) -> str:
    """O mais restrito dos modos ("branch"/None = sem restrição)."""
    ms = [m for m in modes if m in MODES]
    return min(ms, key=MODES.index) if ms else "full"


def branch_modes(db: Session) -> dict:
    """{filial: modo de unitização}."""
    from models import Branch

    return {b.id: (b.unitization or "off") for b in db.scalars(select(Branch))}


def branch_mode(db: Session, branch_id) -> str:
    from models import Branch

    b = db.get(Branch, int(branch_id)) if str(branch_id or "").isdigit() else None
    return (b.unitization or "off") if b is not None else "off"


def run_mode(branch: str, run: Optional[str]) -> str:
    """Modo de unitização de uma rodada: o escolhido na rodada (desligada, só caixas ou caixas e paletes — simulação)
    ou, com "Conforme a filial" (padrão), o da filial."""
    return run if run in MODES else (branch if branch in MODES else "off")


def scope_mode(db: Session, branch_id, run: str = "branch") -> str:
    """Modo da rodada: o da filial do escopo (sem filial = o mais amplo entre as filiais) restringido pela rodada."""
    if str(branch_id or "").isdigit():
        base = branch_mode(db, branch_id)
    else:
        ms = set(branch_modes(db).values()) or {"off"}
        base = max(ms, key=MODES.index)
    return run_mode(base, run)


# --------------------------------------------------------------------------- #
# Medidas, peso e unidades de uma embalagem
# --------------------------------------------------------------------------- #
def dims_of(k) -> tuple:
    """(altura, largura, comprimento) externas: as do modelo de embalagem (uma embalagem "virtual" da planilha pode
    trazer medidas próprias)."""
    own = (_f(getattr(k, "height", None)), _f(getattr(k, "width", None)), _f(getattr(k, "length", None)))
    if all(own):
        return own
    m = getattr(k, "model", None)
    if m is not None and all(v is not None for v in (m.height, m.width, m.length)):
        return (_f(m.height), _f(m.width), _f(m.length))
    return own


def inside_of(m) -> tuple:
    """Espaço para o conteúdo de um modelo de embalagem: as medidas internas, se as três foram informadas; senão as
    externas."""
    inner = (_f(getattr(m, "in_height", None)), _f(getattr(m, "in_width", None)), _f(getattr(m, "in_length", None)))
    if all(inner):
        return inner
    return (_f(m.height), _f(m.width), _f(m.length))


def space_of(k) -> tuple:
    """Espaço para o conteúdo da embalagem do produto: as medidas internas do modelo (se informadas) ou as externas."""
    m = getattr(k, "model", None)
    own = (_f(getattr(k, "height", None)), _f(getattr(k, "width", None)), _f(getattr(k, "length", None)))
    if m is not None and not all(own):
        sp = inside_of(m)
        if all(sp):
            return sp
    return dims_of(k)


def weight_of(k, product, _depth: int = 0) -> Optional[float]:
    """Peso da embalagem cheia: o informado, ou o conteúdo (unidades × peso, ou as embalagens de dentro) + a tara."""
    if k.weight is not None:
        return float(k.weight)
    if not k.inner_qty or _depth > 10:
        return None
    inner = (weight_of(k.inner, product, _depth + 1) if k.inner is not None
             else (_f(getattr(product, "weight", None)) if product is not None else None))
    if inner is None:
        return None
    m = getattr(k, "model", None)
    return inner * int(k.inner_qty) + ((_f(m.tare) or 0.0) if m is not None else 0.0)


def inner_dims(k, product) -> tuple:
    """Medidas do que vai dentro da embalagem: a embalagem de dentro ou a unidade do produto."""
    if k.inner is not None:
        return dims_of(k.inner)
    return (_f(product.height), _f(product.width), _f(product.length)) if product is not None else (None,) * 3


def pack_from(k, product):
    """Pack do otimizador a partir da embalagem (com as paletizações por tipo de palete)."""
    from services.bin_optimizer import Pack

    units = k.units()
    if not units:
        return None
    h, w, ln = dims_of(k)
    pallets: dict = {}
    for pp in getattr(k, "pallets", None) or []:
        pallets.setdefault(pp.pallet_type_id, []).append((pp.layer, pp.layers))
    return Pack(units, h, w, ln, weight_of(k, product), None, None,
                getattr(product, "store_pref", None) or "auto", k.name or "", pallets)


ANY = "any"  # embalagem habilitada em alguma filial
ALL = "all"  # todas as embalagens do produto


def enabled_in(k, branch=ANY) -> bool:
    """A embalagem entra na otimização da filial (`branch` = id), em alguma filial (ANY) ou sempre (ALL)."""
    if branch == ALL:
        return True
    if hasattr(k, "branches"):
        ids = {b.id for b in k.branches}
        return bool(ids) if branch == ANY else branch in ids
    return bool(getattr(k, "enabled", True))  # embalagem "virtual" (planilha do projeto)


def ordered(product, branch=ANY) -> list:
    """Embalagens do produto na ordem do cadastro, só as habilitadas na filial (`branch` = id; ANY = em alguma
    filial; ALL = todas)."""
    ks = [k for k in (getattr(product, "packagings", None) or []) if enabled_in(k, branch)]
    return sorted(ks, key=lambda k: (k.sort or 0, k.id or 0))


def default_of(product):
    """A primeira embalagem habilitada (sem nenhuma habilitada, a primeira do cadastro)."""
    ks = ordered(product) or ordered(product, ALL)
    return ks[0] if ks else None


def product_packs(product, mode: str, branch=ANY) -> tuple:
    """(1ª embalagem habilitada, as outras habilitadas) do otimizador para o modo de unitização; "off", SKU "never" ou
    nenhuma habilitada = (None, ()). Sem embalagens diferentes por bin, só a 1ª habilitada vale. As herdadas da
    hierarquia dos modelos entram depois das cadastradas, nunca como a 1ª."""
    if product is None or mode == "off" or getattr(product, "unitization", "branch") == "never":
        return None, ()
    packs = [pk for pk in (pack_from(k, product) for k in ordered(product, branch)) if pk is not None and pk.ok]
    if not packs:
        return None, ()
    if getattr(product, "mixed_packs", False):
        packs += [pk for pk in (pack_from(k, product) for k in inherited(product, branch)) if pk is not None and pk.ok]
    if mode == "cases":
        packs = [replace(pk, no_pallet=True) for pk in packs]
    alts = tuple(packs[1:]) if getattr(product, "mixed_packs", False) else ()
    return packs[0], alts


def _fit_model(inner, outer) -> Optional[int]:
    """Quantos modelos `inner` cabem no `outer` pelas medidas (None = não cabe ou falta medida)."""
    return _fit_dims((_f(inner.height), _f(inner.width), _f(inner.length)), inside_of(outer)) or None


@lru_cache(maxsize=2048)
def _fit_dims(inner: tuple, space: tuple) -> int:
    return fit_in_case(inner, None, space)


def inherited(product, branch=ALL, skipped: bool = False) -> list:
    """Embalagens que o SKU herda da hierarquia dos modelos, sem cadastro: se ele tem a embalagem X e o modelo Y contém
    X, ele tem Y (e o que contém Y). Quantidade do "Contém" (vazia = quantas cabem), peso = conteúdo + tara, nas mesmas
    filiais da embalagem de dentro; da menor para a maior. A embalagem cadastrada no SKU vale no lugar da herdada, e os
    modelos de `skip_models` ficam de fora (com o que só chega por meio deles). `skipped=True`: devolve só esses, para
    a tela."""
    own = {k.model_id: k for k in product.packagings if k.model is not None}
    skip = {m.id for m in product.skip_models} - set(own)
    reach, out = {mid: k.model for mid, k in own.items()}, {}
    todo = list(reach.values())
    while todo:
        for c in todo.pop().used_in:
            if c.model_id in skip:
                out[c.model_id] = c.model
            elif c.model_id not in reach:
                reach[c.model_id] = c.model
                todo.append(c.model)
    made: dict = dict(own)

    def make(m, seen=()):
        if m.id in made:
            return made[m.id]
        c = next((c for c in m.contents if c.inner_model_id in reach and c.inner_model_id not in seen), None)
        inner = make(c.inner_model, (*seen, m.id)) if c is not None else None
        if inner is None:  # hierarquia em círculo (importação): não há de onde herdar
            return None
        k = _K(name=m.code, model=m, model_id=m.id, inner=inner, inner_qty=c.qty or _fit_model(c.inner_model, m),
               weight=None, branches=list(inner.branches), skipped=m.id in skip)
        if m.id not in skip:
            made[m.id] = k
        return k

    ks = [make(m) for mid, m in (out if skipped else reach).items() if mid not in own]
    size = lambda k: math.prod(d or 0.0 for d in dims_of(k))  # noqa: E731
    return sorted((k for k in ks if k is not None and enabled_in(k, branch)), key=lambda k: (size(k), k.name))


def _links(db: Session) -> dict[int, set[int]]:
    """{modelo: modelos que ele contém}."""
    from models import PackagingModelContent

    out: dict[int, set[int]] = {}
    for mid, iid in db.execute(select(PackagingModelContent.model_id, PackagingModelContent.inner_model_id)).all():
        out.setdefault(mid, set()).add(iid)
    return out


def inheriting_ids(db: Session, model_ids) -> set[int]:
    """Produtos cujo resultado pode mudar com a hierarquia destes modelos: os que têm um modelo que vai dentro deles
    (direta ou indiretamente) e usam embalagens diferentes por bin (sem isso, as herdadas não entram na conta)."""
    from models import PackagingModel, Product, ProductPackaging

    for x in db.identity_map.values():  # o "vai dentro de" já lido pode ser o de antes da mudança
        if isinstance(x, PackagingModel):
            db.expire(x, ["used_in"])
    links, seen, todo = _links(db), set(), list(model_ids)
    while todo:
        new = links.get(todo.pop(), set()) - seen
        seen |= new
        todo += new
    if not seen:
        return set()
    return set(db.scalars(select(ProductPackaging.product_id).join(Product, Product.id == ProductPackaging.product_id)
                          .where(ProductPackaging.model_id.in_(seen), Product.mixed_packs.is_(True))))


def outer_models(db: Session, m) -> list[dict]:
    """Os modelos que contêm `m`, para a tela dele: {model, qty, heirs, skipped, own} — dos SKUs que têm `m`, quantos
    herdam o de fora, quantos o deixaram de fora e quantos o têm no próprio cadastro."""
    from models import ProductPackaging
    from models.entities import product_packaging_skips as S

    rows = list(m.used_in)
    if not rows:
        return []
    links, own, skip = _links(db), {}, {}

    def ids(cache, stmt, mid):
        if mid not in cache:
            cache[mid] = set(db.scalars(stmt(mid)))
        return cache[mid]

    def own_of(mid):
        return ids(own, lambda i: select(ProductPackaging.product_id).where(ProductPackaging.model_id == i), mid)

    def skip_of(mid):  # só dos produtos da empresa: o modelo já é dela
        return ids(skip, lambda i: select(S.c.product_id).where(S.c.model_id == i), mid) - own_of(mid)

    def reach(mid, seen=()):
        got = set(own_of(mid))
        for iid in links.get(mid, ()):
            if iid not in seen:
                got |= reach(iid, (*seen, mid)) - skip_of(mid)
        return got

    have = reach(m.id)
    out = []
    for c in rows:
        o, s = own_of(c.model_id) & have, skip_of(c.model_id) & have
        out.append({"model": c.model, "qty": c.qty or _fit_model(m, c.model), "heirs": len(have - o - s),
                    "skipped": len(s), "own": len(o)})
    return sorted(out, key=lambda r: r["model"].code)


def load_products(db: Session, product_ids) -> dict:
    """{id: produto} com as embalagens, modelos e paletizações carregados (só os que têm embalagem)."""
    from models import PackagingModel, PackagingModelContent, Product, ProductPackaging

    ids = list({i for i in product_ids if i})
    out = {}
    opts = selectinload(Product.packagings).options(
        selectinload(ProductPackaging.pallets),
        selectinload(ProductPackaging.model).selectinload(PackagingModel.used_in)
        .selectinload(PackagingModelContent.model).selectinload(PackagingModel.contents),
        selectinload(ProductPackaging.inner), selectinload(ProductPackaging.branches))
    skips = selectinload(Product.skip_models)
    for i in range(0, len(ids), 900):
        q = (select(Product).where(Product.id.in_(ids[i:i + 900]), Product.packagings.any()).options(opts, skips))
        for p in db.scalars(q):
            out[p.id] = p
    return out


def load_packs(db: Session, product_ids, mode: str = "full") -> dict:
    """{produto: (1ª embalagem habilitada, outras)} dos produtos com embalagem, no modo de unitização."""
    if mode == "off":
        return {}
    out = {}
    for pid, p in load_products(db, product_ids).items():
        pk, alts = product_packs(p, mode)
        if pk is not None:
            out[pid] = (pk, alts)
    return out


def unit_of(p, qty: float = 0, mode: str = "full", branch=ANY):
    """ProductUnit do otimizador com as embalagens do produto habilitadas na filial, no modo de unitização."""
    from services.bin_optimizer import ProductUnit

    pk, alts = product_packs(p, mode, branch)
    return ProductUnit(p.sku, qty, _f(p.height), _f(p.width), _f(p.length), _f(p.weight), pk, alts)


def pallet_notes(units, types, mode: str = "full") -> list[str]:
    """Aviso: SKUs que vão para palete fechado sem paletização cadastrada para aquele palete (calculada)."""
    from services.i18n import _

    if mode != "full":
        return []
    pals = [t for t in types if getattr(t, "store_as", "") == "pallet"]
    if not pals:
        return []
    out = []
    for t in pals:
        n = sum(1 for u in units if u.pack is not None and not u.pack.no_pallet and not u.pack.pallets.get(t.id)
                and not (u.pack.layer and u.pack.layers))
        if n:
            out.append(_("{n} SKU(s) sem paletização cadastrada para o palete {code}: calculada pelas medidas.",
                         n=n, code=t.code))
    return out


# --------------------------------------------------------------------------- #
# Sugestões pelas medidas e conferências
# --------------------------------------------------------------------------- #
def fit_in_case(unit_dims: tuple, unit_weight: Optional[float], case: tuple) -> int:
    """Quantas unidades (ou embalagens de dentro) cabem na embalagem (arranjo geométrico, em qualquer orientação)."""
    from services.bin_optimizer import BinSpec, Params, ProductUnit, _cap_units

    if not all(unit_dims) or not all(case):
        return 0
    b = BinSpec(0, "caixa", *case)
    return _cap_units(ProductUnit("", 0, *unit_dims, None), b, Params(fill_limit=1.0, rotation="any",
                                                                        enforce_weight=False))


def layer_fit(case: tuple, pallet) -> int:
    """Caixas em pé que cabem numa camada na base do palete (arranjo geométrico, orientações combinadas)."""
    from services.bin_optimizer import BinSpec, Params, ProductUnit, _cap_units

    h, w, ln = case
    if not (h and w and ln) or pallet is None or not (pallet.width and pallet.length):
        return 0
    base = BinSpec(0, "palete", h, float(pallet.width), float(pallet.length))
    return _cap_units(ProductUnit("", 0, h, w, ln, None), base, Params(fill_limit=1.0, rotation="upright",
                                                                       enforce_weight=False))


def suggest_pallet(case: tuple, weight: Optional[float], pallet) -> tuple[int, int]:
    """(caixas por camada, camadas) sugeridos para o palete (tipo de bin): o arranjo das caixas em pé na base do
    palete; camadas pela altura máxima de carga (máximo acima da borda do tipo ou 150 cm) e pelo peso máximo."""
    h, w, ln = case
    layer = layer_fit(case, pallet)
    if not layer:
        return 0, 0
    max_h = _f(pallet.over_cm) or PALLET_MAX_H
    by_h = int(math.floor(max_h / h + 1e-9))

    def layers_of(n: int) -> int:
        if weight and pallet.max_weight and n:
            return min(by_h, int(math.floor(float(pallet.max_weight) / (weight * n) + 1e-9)))
        return by_h

    # com limite de peso, menos caixas por camada pode dar mais camadas (e mais caixas no palete): vale o maior total;
    # no empate, a camada mais cheia (palete mais baixo)
    best = max(range(max(layer, 0), 0, -1), key=lambda n: (n * max(layers_of(n), 0), n), default=0)
    return max(0, best), max(0, layers_of(best)) if best else 0


def model_contents(m) -> list:
    """[(modelo de dentro, quantidade)] do "contém" do modelo, na ordem de preferência."""
    return [(c.inner_model, c.qty) for c in (getattr(m, "contents", None) or []) if c.inner_model is not None]


def pick_content(m, have_codes) -> tuple:
    """O conteúdo do modelo a usar: o 1º da lista que o produto já tem (`have_codes`); senão o 1º da lista."""
    items = model_contents(m)
    if not items:
        return None, None
    return next(((im, q) for im, q in items if im.code in have_codes), items[0])


def ensure_chain(prod, k, _depth: int = 0) -> list:
    """Hierarquia do modelo (independe dos produtos): se o modelo da embalagem contém outro(s) modelo(s) e a embalagem
    ainda não tem a de dentro, liga a embalagem do produto com o 1º conteúdo que ele já tem — ou cria o 1º da lista,
    nas mesmas filiais — e a quantidade vem do modelo. Vale para a cadeia inteira (master → caixa → display).
    Retorna as embalagens criadas."""
    from models import ProductPackaging

    m = getattr(k, "model", None)
    if m is None or _depth > 8:
        return []
    have = {x.model.code: x for x in prod.packagings if x.model is not None and x is not k}
    im, qty = pick_content(m, have)
    if im is None:
        return []
    created = []
    if k.inner is None:
        inner = have.get(im.code)
        if inner is None:
            inner = ProductPackaging(model=im, model_id=im.id, name=im.code[:40], sort=k.sort or 1)
            inner.branches = list(getattr(k, "branches", None) or [])
            k.sort = (k.sort or 1) + 1  # a de dentro antes (1ª opção nas bins menores)
            prod.packagings.append(inner)
            created.append(inner)
        k.inner = inner
        if qty and not k.inner_qty:  # a quantidade informada vale; vazia = a do modelo
            k.inner_qty = qty
    if k.inner is not None:
        created += ensure_chain(prod, k.inner, _depth + 1)
    return created


def virtual_chain(k, _depth: int = 0, have=None):
    """O mesmo que ensure_chain para uma embalagem "virtual" (cálculo e planilha do projeto): a de dentro vem do modelo
    (o 1º conteúdo que está em `have` — {código: embalagem} —, senão o 1º da lista)."""
    m = getattr(k, "model", None)
    if m is None or _depth > 8:
        return k
    have = have or {}
    im, qty = pick_content(m, have)
    if im is None:
        return k
    if k.inner is None:
        k.inner = have.get(im.code) or _K(name=im.code, inner=None, inner_qty=None, model=im, weight=None)
        if qty and not k.inner_qty:
            k.inner_qty = qty
    if k.inner is not have.get(getattr(k.inner.model, "code", None)):
        virtual_chain(k.inner, _depth + 1, have)
    return k


def fill_chain(k, product) -> list[str]:
    """fill da embalagem e das de dentro (de dentro para fora: quantidade e peso dependem delas)."""
    out = fill_chain(k.inner, product) if getattr(k, "inner", None) is not None else []
    return out + fill(k, product)


def fill(k, product) -> list[str]:
    """Completa o que ficou vazio pelas medidas (quantidade de dentro; caixas por camada e camadas de cada palete) e
    devolve as notas do que foi calculado."""
    from services.i18n import _

    notes = []
    case = dims_of(k)
    if not k.inner_qty and all(space_of(k)):
        n = fit_in_case(inner_dims(k, product), None, space_of(k))
        if n:
            k.inner_qty = n
            notes.append(_("{name}: quantidade calculada pelas medidas: {n}.", name=k.name, n=n))
    if k.weight is None:  # peso cheia: o conteúdo + a tara do modelo (gravado: aparece no cadastro e no Calcular)
        from decimal import Decimal

        w = weight_of(k, product)
        if w is not None:
            k.weight = Decimal(str(round(w, 3)))
            notes.append(_("{name}: peso cheia calculado: {w} kg.", name=k.name,
                           w=f"{w:.3f}".rstrip("0").rstrip(".").replace(".", ",")))
    for pp in getattr(k, "pallets", None) or []:
        if pp.layer and pp.layers:
            continue
        pal = pp.pallet_type
        layer, layers = suggest_pallet(case, weight_of(k, product), pal) if all(case) else (0, 0)
        if layer and layers:
            pp.layer, pp.layers = pp.layer or layer, pp.layers or layers
            notes.append(_("{name} no palete {code}: {a} por camada × {b} camadas (calculado pelas medidas).",
                           name=k.name, code=pal.code if pal is not None else "", a=pp.layer, b=pp.layers))
    return notes


def qty_problem(k, product) -> Optional[str]:
    """Por que a quantidade de dentro da embalagem não pode ser calculada pelas medidas (None = está informada ou dá
    para calcular)."""
    from services.i18n import _

    if k.inner_qty:
        return None
    m = getattr(k, "model", None)
    code = m.code if m is not None else (k.name or "")
    if not all(space_of(k)):
        return _("o modelo de embalagem {code} não tem medidas", code=code)
    inner = getattr(k, "inner", None)
    d = inner_dims(k, product)
    if not all(d):
        if inner is not None:
            return _("a embalagem de dentro {name} não tem medidas", name=inner.name)
        return _("o produto não tem altura, largura e comprimento")
    if not fit_in_case(d, None, space_of(k)):
        what = inner.name if inner is not None else _("a peça")
        return _("{what} não cabe no modelo {code} em nenhuma posição", what=what, code=code)
    return None


def loose_reason(product, store_as: str, mode: str, branch=ANY) -> Optional[str]:
    """Por que um SKU que tem embalagem fica em unidades soltas na bin (None = sem embalagem, ou nada impede). O que
    depende do encaixe (a embalagem não cabe na bin) fica com quem chama."""
    from services.i18n import _

    if product is None or not (getattr(product, "packagings", None) or []):
        return None
    if (store_as or "units") == "units":
        return _("o tipo de bin guarda só unidades soltas (Armazena em)")
    if mode == "off":
        return _("a unitização da filial está desligada")
    if getattr(product, "unitization", "branch") == "never":
        return _("o SKU está para nunca unitizar")
    if getattr(product, "store_pref", "auto") == "units":
        return _("o SKU está em \"Sempre em unidades soltas\"")
    on = ordered(product, branch)
    if not on:
        return _("nenhuma embalagem do SKU está habilitada na filial")
    if not any(k.units() for k in on):
        k = on[0]
        why = qty_problem(k, product)
        return (_("a embalagem {name} está sem quantidade: {why}", name=k.name, why=why) if why
                else _("a embalagem {name} está sem quantidade", name=k.name))
    if not any(all(dims_of(k)) for k in on if k.units()):
        return _("a embalagem {name} não tem medidas", name=on[0].name)
    return None


def refill_missing(db: Session, product_ids=None) -> tuple[list[str], set]:
    """Calcula pelas medidas as quantidades de dentro que ficaram vazias (as medidas do produto ou do modelo podem ter
    chegado depois): dos produtos `product_ids` ou de todos. Devolve (notas do que foi calculado, produtos)."""
    from models import ProductPackaging

    base = select(ProductPackaging).where(ProductPackaging.inner_qty.is_(None))
    if product_ids is None:
        found = list(db.scalars(base))
    else:
        ids, found = list(product_ids), []
        for i in range(0, len(ids), 900):
            found += list(db.scalars(base.where(ProductPackaging.product_id.in_(ids[i:i + 900]))))
    notes, pids = [], set()
    for k in sorted(found, key=lambda k: (k.product_id, k.sort or 0, k.id)):
        if k.inner_qty:  # já calculada como embalagem de dentro de outra
            continue
        got = fill_chain(k, k.product)
        if k.inner_qty:
            notes += [f"{k.product.sku}: {n}" for n in got]
            pids.add(k.product_id)
    if pids:
        db.flush()
    return notes, pids


def check(k, product) -> list[str]:
    """Avisos de uma embalagem: sem medidas, conteúdo que não cabe, lastro que não cabe na base do palete."""
    from services.i18n import _

    out = []
    case = dims_of(k)
    if not all(case):
        out.append(_("{name}: sem medidas — informe altura, largura e comprimento (ou um modelo de embalagem).",
                     name=k.name))
        return out
    why = qty_problem(k, product)
    if why:
        out.append(_("{name}: quantidade não calculada: {why}. Sem ela, a embalagem não entra na otimização nem no "
                     "arranjo (o SKU fica em unidades soltas).", name=k.name, why=why))
    if k.inner_qty:
        fit = fit_in_case(inner_dims(k, product), None, space_of(k))
        if fit and k.inner_qty > fit:
            out.append(_("{name}: {qty} não cabem pelas medidas; cabem até {fit}.", name=k.name, qty=k.inner_qty,
                         fit=fit))
    for pp in getattr(k, "pallets", None) or []:
        pal = pp.pallet_type
        if pal is None or not pp.layer:
            continue
        layer = layer_fit(case, pal)  # o máximo pela base (a sugestão pode usar menos, pelo peso)
        if layer and pp.layer > layer:
            out.append(_("{name}: {n} por camada não cabem na base do palete {code}: cabem até {fit}.",
                         name=k.name, n=pp.layer, code=pal.code, fit=layer))
    return out


# --------------------------------------------------------------------------- #
# Embalagem padrão por colunas (importação de produtos e planilha do projeto)
# --------------------------------------------------------------------------- #
ITEM_PACK_KEYS = ("case_qty", "case_model", "case_h", "case_w", "case_l", "case_wt", "pallet", "pallet_layer",
                  "pallet_layers", "store_pref")


def item_has_pack(it: dict) -> bool:
    return any(it.get(k) not in (None, "") for k in ITEM_PACK_KEYS if k != "store_pref")


def catalogs(db: Session) -> tuple[dict, dict]:
    """({código: modelo de embalagem}, {código: tipo de bin de palete})."""
    from models import BinType, PackagingModel

    return ({m.code: m for m in db.scalars(select(PackagingModel))},
            {b.code: b for b in db.scalars(select(BinType).where(BinType.store_as == "pallet"))})


def model_for_dims(db: Session, models: dict, h, w, ln):
    """Modelo de embalagem com essas medidas (cm): o existente ou um novo "EMB-AxLxC" (colunas de medidas da caixa das
    importações, sem código de modelo)."""
    from decimal import Decimal

    from models import PackagingModel

    if not (h and w and ln):
        return None
    dims = (Decimal(str(h)), Decimal(str(w)), Decimal(str(ln)))
    for m in models.values():
        if (m.height, m.width, m.length) == dims:
            return m
    fmt = lambda v: f"{float(v):g}".replace(".", ",")  # noqa: E731
    m = PackagingModel(code=f"EMB-{fmt(h)}X{fmt(w)}X{fmt(ln)}"[:30], name=f"Caixa {fmt(h)} × {fmt(w)} × {fmt(ln)}",
                       height=dims[0], width=dims[1], length=dims[2], notes="")
    db.add(m)
    db.flush()
    models[m.code] = m
    return m


class _K:
    """Embalagem "virtual" (não gravada), com a mesma interface de ProductPackaging."""

    def __init__(self, **kw):
        self.inner, self.pallets, self.enabled, self.sort, self.id = None, [], True, 0, 0
        self.__dict__.update(kw)

    def units(self, _depth: int = 0):
        """Unidades numa embalagem cheia; None se algum nível da hierarquia não tem a quantidade (como em
        ProductPackaging.units)."""
        if not self.inner_qty or _depth > 10:
            return None
        if self.inner is None:
            return int(self.inner_qty)
        inner = self.inner.units(_depth + 1)
        return int(self.inner_qty) * inner if inner else None


def _virtual_model(models: dict, code: str, h, w, ln):
    """O modelo pelo código; sem ele, as medidas informadas (embalagem com medidas próprias, só para o cálculo)."""
    from types import SimpleNamespace

    m = models.get(code or "")
    if m is not None:
        return m
    if h and w and ln:
        return SimpleNamespace(code="", name="", height=h, width=w, length=ln, tare=None)
    return None


def item_packaging(it: dict, product, models: dict, pallets: dict):
    """A embalagem do SKU do projeto pelas colunas da aba SKUs, sobre a 1ª habilitada do cadastro do produto.
    Retorna (embalagem, produto, sugeridos) — sugeridos ⊂ {"case_qty", "pallet"} (calculados pelas medidas)."""
    from types import SimpleNamespace

    base = default_of(product) if product is not None else None
    model = _virtual_model(models, it.get("case_model"), it.get("case_h"), it.get("case_w"), it.get("case_l")) or (
        base.model if base is not None else None)
    qty = it.get("case_qty") if it.get("case_qty") not in (None, "") else (base.inner_qty if base is not None else None)
    wt = it.get("case_wt") if it.get("case_wt") not in (None, "") else (base.weight if base is not None else None)
    k = _K(name=(getattr(model, "code", "") or "Caixa"), inner=base.inner if base is not None else None, inner_qty=qty,
           model=model, weight=wt)
    k.pallets = list(base.pallets) if base is not None else []
    pal = pallets.get(it.get("pallet") or "")
    if pal is not None:
        k.pallets = [pp for pp in k.pallets if pp.pallet_type_id != pal.id] + [SimpleNamespace(
            pallet_type_id=pal.id, pallet_type=pal, layer=it.get("pallet_layer"), layers=it.get("pallet_layers"))]
    prod = SimpleNamespace(height=it.get("h") if it.get("h") is not None else _f(getattr(product, "height", None)),
                           width=it.get("w") if it.get("w") is not None else _f(getattr(product, "width", None)),
                           length=it.get("l") if it.get("l") is not None else _f(getattr(product, "length", None)),
                           weight=it.get("wt") if it.get("wt") is not None else _f(getattr(product, "weight", None)))
    sug = set()
    if base is None:
        virtual_chain(k)  # o modelo contém outro: a de dentro vem do modelo
    before_q, before_p = k.inner_qty, [(pp.layer, pp.layers) for pp in k.pallets]
    fill_chain(k, prod)
    if k.inner_qty and not before_q:
        sug.add("case_qty")
    if [(pp.layer, pp.layers) for pp in k.pallets] != before_p:
        sug.add("pallet")
    return k, prod, sug


def sheet_packagings(rows: list[dict], models: dict, pallets: dict) -> list:
    """Embalagens do SKU vindas da aba "Embalagens dos SKUs" do projeto: uma por modelo de embalagem, na ordem; "Feita
    de" é o código de outro modelo da lista do SKU."""
    from types import SimpleNamespace

    out, by_code = [], {}
    for r in sorted(rows, key=lambda r: (r.get("sort") or 0)):
        m = models.get(r["model"])
        if m is None:
            continue
        k = _K(name=m.code, inner=None, inner_qty=r.get("qty"), model=m, weight=r.get("wt"))
        k.enabled, k.sort, k._inner = r.get("enabled", True), r.get("sort") or 0, (r.get("inner") or "")
        k.pallets = [SimpleNamespace(pallet_type_id=pallets[c].id, pallet_type=pallets[c], layer=a, layers=b)
                     for c, a, b in r.get("pallets") or [] if c in pallets]
        out.append(k)
        by_code[m.code] = k
    for k in out:
        if k._inner:  # "feita de" informado na planilha
            inner = by_code.get(k._inner)
            k.inner = inner if inner is not k else None
        if k.inner is None:  # hierarquia do modelo: o 1º conteúdo que está na lista do SKU, senão o 1º do modelo
            virtual_chain(k, 0, {c: x for c, x in by_code.items() if x is not k})
    return out


def item_packs(it: dict, product, models: dict, pallets: dict, mode: str, sheet: Optional[list] = None,
               branch=ALL):
    """(1ª embalagem, outras habilitadas, sugeridos) do SKU do projeto para o otimizador. Prioridade: a lista da aba
    Embalagens dos SKUs (`sheet`), depois as colunas de embalagem da aba SKUs, depois as embalagens do cadastro do
    produto habilitadas na filial de referência (`branch`; ALL = todas)."""
    from types import SimpleNamespace

    if mode == "off":
        return None, (), set()
    pref = it.get("store_pref") or (getattr(product, "store_pref", None) if product is not None else None) or "auto"
    unitization = it.get("unitization") or (getattr(product, "unitization", "branch") if product is not None else "branch")
    mixed = it.get("mixed_packs") if it.get("mixed_packs") is not None else (
        getattr(product, "mixed_packs", False) if product is not None else False)
    sug: set = set()
    heirs: list = []  # herdadas da hierarquia dos modelos: só depois das do SKU
    if sheet:
        prod = SimpleNamespace(height=it.get("h"), width=it.get("w"), length=it.get("l"), weight=it.get("wt"),
                               store_pref=pref)
        ks = sheet_packagings(sheet, models, pallets)
        for k in ks:
            before = (k.inner_qty, [(pp.layer, pp.layers) for pp in k.pallets])
            fill_chain(k, prod)  # também a de dentro que vem do modelo e não está na lista do SKU
            if k.inner_qty and not before[0]:
                sug.add("case_qty")
            if [(pp.layer, pp.layers) for pp in k.pallets] != before[1]:
                sug.add("pallet")
        ks = [k for k in ks if k.enabled]
    elif item_has_pack(it):
        k, prod, sug = item_packaging(it, product, models, pallets)
        first = default_of(product) if product is not None else None
        ks = [k] + [x for x in ordered(product, branch) if x is not first] if product is not None else [k]
        if product is not None and mixed:
            heirs = [x for x in inherited(product, branch) if x.model is not k.model]
    elif product is not None and product.packagings:
        prod, ks = product, ordered(product, branch)
        heirs = inherited(product, branch) if mixed else []
    else:
        return None, (), set()
    unit = SimpleNamespace(weight=_f(getattr(prod, "weight", None)), store_pref=pref)
    packs = [pk for pk in (pack_from(k, unit) for k in ks) if pk is not None and pk.ok]
    if not packs or unitization == "never":
        return None, (), sug
    packs += [pk for pk in (pack_from(k, unit) for k in heirs) if pk is not None and pk.ok]
    if mode == "cases":
        packs = [replace(pk, no_pallet=True) for pk in packs]
    return packs[0], (tuple(packs[1:]) if mixed else ()), sug


def _all_branches(db: Session) -> list:
    from models import Branch

    return list(db.scalars(select(Branch)))


def apply_sheet_packs(db: Session, pr, rows: list[dict], models: dict, pallets: dict, branch=None) -> bool:
    """Grava no cadastro do produto a lista da aba Embalagens dos SKUs (cria/atualiza pelo modelo; as paletizações
    ficam iguais às da aba). As habilitadas na aba ficam habilitadas na filial `branch` (a criada pelo projeto)."""
    from decimal import Decimal

    from models import PackagingPallet, ProductPackaging

    by_model = {k.model_id: k for k in pr.packagings if k.model_id}
    for r in sorted(rows, key=lambda r: (r.get("sort") or 0)):
        m = models.get(r["model"])
        if m is None:
            continue
        k = by_model.get(m.id)
        if k is None:
            k = ProductPackaging(model=m, model_id=m.id, name=m.code[:40])
            pr.packagings.append(k)
            by_model[m.id] = k
        k.inner_qty, k.sort = r.get("qty"), r.get("sort") or 0
        k.weight = Decimal(str(r["wt"])) if r.get("wt") not in (None, "") else None
        k.pallets[:] = [PackagingPallet(pallet_type_id=pallets[c].id, pallet_type=pallets[c], layer=a, layers=b)
                        for c, a, b in r.get("pallets") or [] if c in pallets]
        if branch is not None:
            if r.get("enabled", True) and branch not in k.branches:
                k.branches.append(branch)
            elif not r.get("enabled", True) and branch in k.branches:
                k.branches.remove(branch)
    for r in rows:
        m, inner = models.get(r["model"]), models.get(r.get("inner") or "")
        if m is not None:
            k = by_model[m.id]
            k.inner = by_model.get(inner.id) if inner is not None and inner.id != m.id else None
    for k in list(pr.packagings):
        if k.inner is None:
            ensure_chain(pr, k)  # hierarquia do modelo
    for k in pr.packagings:
        fill(k, pr)
    return bool(rows)


def apply_item_pack(db: Session, pr, it: dict, models: dict, pallets: dict, branches=None) -> bool:
    """Grava a embalagem das colunas (importação de produtos e planilha do projeto) no cadastro do produto: a do modelo
    informado (ou do modelo com as medidas da caixa, criado se preciso); nova = habilitada em `branches` (vazio =
    todas as filiais); só os campos preenchidos; a paletização do palete informado."""
    from decimal import Decimal

    from models import PackagingPallet, ProductPackaging

    changed = False
    if it.get("store_pref") and pr.store_pref != it["store_pref"]:
        pr.store_pref = it["store_pref"]
        changed = True
    if not item_has_pack(it):
        return changed
    m = models.get(it.get("case_model") or "") or model_for_dims(db, models, it.get("case_h"), it.get("case_w"),
                                                                  it.get("case_l"))
    k = next((x for x in pr.packagings if m is not None and x.model_id == m.id), None) if m is not None else None
    if k is None and m is None:
        k = default_of(pr)
    if k is None:
        if m is None:
            return changed  # sem modelo nem medidas: não há embalagem para gravar
        k = ProductPackaging(model=m, model_id=m.id, name=m.code[:40], sort=len(pr.packagings) + 1)
        k.branches = list(branches) if branches is not None else _all_branches(db)
        pr.packagings.append(k)
        changed = True
    for attr, key in (("inner_qty", "case_qty"), ("weight", "case_wt")):
        v = it.get(key)
        if v in (None, ""):
            continue
        v = int(v) if attr == "inner_qty" else Decimal(str(v))
        if getattr(k, attr) != v:
            setattr(k, attr, v)
            changed = True
    pal = pallets.get(it.get("pallet") or "")
    if pal is not None:
        pp = next((x for x in k.pallets if x.pallet_type_id == pal.id), None)
        if pp is None:
            pp = PackagingPallet(pallet_type_id=pal.id, pallet_type=pal)
            k.pallets.append(pp)
            changed = True
        for attr, key in (("layer", "pallet_layer"), ("layers", "pallet_layers")):
            v = it.get(key)
            if v not in (None, "") and getattr(pp, attr) != int(v):
                setattr(pp, attr, int(v))
                changed = True
    if k.inner is None and ensure_chain(pr, k):  # o modelo contém outro: a cadeia é criada no produto
        changed = True
    return changed


# --------------------------------------------------------------------------- #
# Aplicar embalagem em lote (vários SKUs, ou um nível acima de várias embalagens)
# --------------------------------------------------------------------------- #
def apply_bulk(db: Session, targets: list, model, qty: Optional[int], weight, branches: list,
               pallet_rows: list, on_existing: str = "update") -> dict:
    """Aplica o modelo de embalagem em cada alvo (produto, embalagem de dentro ou None = unidades): cria a embalagem
    do produto (ou atualiza, se ele já tem esse modelo e on_existing = "update"); quantidade vazia e paletização sem
    lastro/camadas = calculadas pelas medidas de cada SKU; filiais habilitadas e paletizações iguais para todos.
    `pallet_rows` = [(tipo de palete, lastro, camadas)]. Retorna o resumo (criadas, atualizadas, puladas, avisos)."""
    from decimal import Decimal

    from models import PackagingPallet, ProductPackaging

    out = {"created": 0, "updated": 0, "skipped": 0, "calculated": 0, "warnings": []}
    for prod, inner in targets:
        if inner is not None and inner.model_id == model.id:
            out["skipped"] += 1  # a embalagem não pode ser feita dela mesma
            continue
        k = next((x for x in prod.packagings if x.model_id == model.id), None)
        if k is not None and on_existing != "update":
            out["skipped"] += 1
            continue
        if k is None:
            k = ProductPackaging(model=model, model_id=model.id, name=model.code[:40],
                                 sort=max((x.sort or 0 for x in prod.packagings), default=0) + 1)
            prod.packagings.append(k)
            out["created"] += 1
        else:
            out["updated"] += 1
        k.inner = inner
        k.inner_qty = qty  # vazia: calculada pelo que cabe (fill)
        k.weight = Decimal(str(weight)) if weight not in (None, "") else None
        k.branches = list(branches)
        keep = [pp for pp in k.pallets if pp.pallet_type_id not in {p.id for p, _a, _b in pallet_rows}]
        k.pallets[:] = keep + [PackagingPallet(pallet_type_id=p.id, pallet_type=p, layer=a, layers=b)
                               for p, a, b in pallet_rows]
        if inner is None:
            created = ensure_chain(prod, k)  # o modelo contém outro: a cadeia é criada no produto
            out["created"] += len(created)
        notes = fill_chain(k, prod)
        out["calculated"] += len(notes)
        out["warnings"].extend(f"{prod.sku}: {w}" for w in check(k, prod))
    db.flush()
    return out


def enable_in_branches(db: Session, packs: list, branches: list) -> dict:
    """Habilita as embalagens (já cadastradas) nas filiais dadas, sem tirar das outras em que já estão. Retorna
    {changed: embalagens habilitadas em alguma filial nova, kept: as que já estavam em todas, product_ids: produtos
    alterados, no_qty: as sem quantidade de dentro (não entram na otimização), shadowed: as que ficam atrás de outra
    embalagem do SKU na filial (só a 1ª habilitada vale sem "Embalagens diferentes por bin")}."""
    out = {"changed": 0, "kept": 0, "product_ids": set(), "no_qty": 0, "shadowed": 0}
    for k in packs:
        have = k.branch_ids
        new = [b for b in branches if b.id not in have]
        if new:
            k.branches.extend(new)
            out["changed"] += 1
            out["product_ids"].add(k.product_id)
        else:
            out["kept"] += 1
    for k in packs:  # depois de habilitar todas: a ordem entre as embalagens do mesmo SKU já é a final
        if not k.units():
            out["no_qty"] += 1
        elif not k.product.mixed_packs and any(
                next(x for x in ordered(k.product, b.id) if x is k or x.units()) is not k for b in branches):
            out["shadowed"] += 1
    db.flush()
    return out


def parse_contents(text: str, qty=None) -> list[tuple[str, Optional[int]]]:
    """Coluna "Contém" das importações: um ou mais modelos separados por vírgula/ponto e vírgula, cada um "CÓDIGO",
    "CÓDIGO:QTD" ou "QTD × CÓDIGO" (ex.: "CX-P:4, CX-M:2"). Com um só código, a coluna Quantidade vale."""
    import re

    from services.addressing import normalize_code

    out = []
    parts = [p.strip() for p in re.split(r"[,;|/]+", text or "") if p.strip()]
    for p in parts:
        m = re.match(r"^(\d+)\s*[x×*]\s*(.+)$", p, re.I) or None
        if m:
            code, q = m.group(2), int(m.group(1))
        elif ":" in p:
            code, _s, raw = p.rpartition(":")
            q = int(raw) if raw.strip().isdigit() else None
        else:
            code, q = p, None
        out.append((normalize_code(code), q))
    if len(out) == 1 and out[0][1] is None and qty:
        out[0] = (out[0][0], int(qty))
    return out
