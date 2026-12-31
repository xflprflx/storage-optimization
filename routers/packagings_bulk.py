"""Embalagens dos produtos em lote: a lista de todas as embalagens (SKU × modelo) e o aplicar em massa — um modelo de
embalagem em vários SKUs (conteúdo = unidades) ou um nível acima de várias embalagens (conteúdo = a embalagem
marcada: caixa → master)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload
from starlette.datastructures import FormData

from database import get_db
from models import BinType, Branch, PackagingModel, Product, ProductPackaging
from routers.common import FormErrors, f_dec, f_int, f_str, form_data, paginate, redirect, render, to_int
from services import measure_filter
from services.i18n import N_, _
from services.material_service import product_conditions

router = APIRouter(prefix="/packagings", tags=[N_("Embalagens dos produtos")])


def _ids(form: FormData, key: str) -> list[int]:
    out = []
    for v in form.getlist(key):
        out += [i for i in (to_int(x) for x in str(v).split(",")) if i]
    return list(dict.fromkeys(out))


FILTERS = ("q", "model", "branch", "noqty", "material", "qty") + measure_filter.PARAMS


def _filters(params, prefix: str = "") -> dict:
    """Os filtros da lista, da URL ou dos campos ocultos f_* do formulário."""
    return {k: str(params.get(prefix + k) or "").strip() for k in FILTERS}


def _list_stmt(f: dict, measures: bool = True):
    """`measures` False: sem o filtro das medidas do produto."""
    stmt = select(ProductPackaging).join(Product, Product.id == ProductPackaging.product_id)
    if f["noqty"]:  # sem a quantidade de dentro: não entram na otimização
        stmt = stmt.where(ProductPackaging.inner_qty.is_(None))
    if f["q"]:
        like = f"%{f['q']}%"
        stmt = stmt.where(or_(Product.sku.ilike(like), Product.name.ilike(like)))
    if to_int(f["model"]):
        stmt = stmt.where(ProductPackaging.model_id == to_int(f["model"]))
    if f["branch"] == "none":
        stmt = stmt.where(~ProductPackaging.branches.any())
    elif f["branch"].isdigit():
        stmt = stmt.where(ProductPackaging.branches.any(Branch.id == int(f["branch"])))
    if f["qty"]:  # quantidade atual (número inválido não acha nada)
        stmt = stmt.where(ProductPackaging.inner_qty == (to_int(f["qty"]) or 0))
    stmt = stmt.where(*product_conditions(f["material"]), *(measure_filter.conditions(f) if measures else ()))
    return stmt.order_by(Product.sku, ProductPackaging.sort, ProductPackaging.id)


@router.get("")
def list_packagings(request: Request, page: int = 1, db: Session = Depends(get_db)):
    """Todas as embalagens dos produtos: marcar e corrigir, aplicar um nível acima ou remover."""
    f = _filters(request.query_params)
    stmt = _list_stmt(f).options(
        selectinload(ProductPackaging.product), selectinload(ProductPackaging.model),
        selectinload(ProductPackaging.inner).selectinload(ProductPackaging.model),
        selectinload(ProductPackaging.branches), selectinload(ProductPackaging.pallets))
    from services.packaging import qty_problem

    pg = paginate(db, stmt, page)
    missing = select(func.count()).select_from(ProductPackaging).where(ProductPackaging.inner_qty.is_(None))
    return render(request, "packagings/list.html", page=pg, f=f, q=f["q"], model=to_int(f["model"]), branch=f["branch"],
                  noqty=bool(f["noqty"]), current=f, picks=measure_filter.options(db, _list_stmt(f, False)),
                  other_order=0 if pg.total else measure_filter.in_other_order(db, _list_stmt(f, False), f),
                  why={k.id: qty_problem(k, k.product) for k in pg.items if not k.inner_qty},
                  missing=db.scalar(missing) or 0,
                  models=list(db.scalars(select(PackagingModel).order_by(PackagingModel.code))),
                  branches=list(db.scalars(select(Branch).order_by(Branch.code))))


def _targets(db: Session, form: FormData, load: tuple = ()):
    """(modo, alvos, ids, descrição): modo "skus" (produtos marcados ou filtrados) ou "level" (embalagens marcadas
    ou filtradas: o nível acima)."""
    mode = "level" if f_str(form, "mode") == "level" else "skus"
    if mode == "level":
        if f_str(form, "scope") == "filtered":
            ids = list(db.scalars(_list_stmt(_filters(form, "f_")).with_only_columns(ProductPackaging.id)))
        else:
            ids = _ids(form, "ids")
        ks = []
        for i in range(0, len(ids), 900):
            ks += list(db.scalars(select(ProductPackaging).where(ProductPackaging.id.in_(ids[i:i + 900])).options(*load)))
        return mode, [(k.product, k) for k in ks], ids
    if f_str(form, "scope") == "filtered":
        from routers.products import form_filter_ids

        ids = form_filter_ids(db, form)
    else:
        ids = _ids(form, "ids")
    prods = []
    for i in range(0, len(ids), 900):
        prods += list(db.scalars(select(Product).where(Product.id.in_(ids[i:i + 900]))))
    prods.sort(key=lambda p: p.sku)
    return mode, [(p, None) for p in prods], ids


def _form(request: Request, db: Session, mode: str, targets: list, ids: list, data: dict, errors, back: str,
          status_code: int = 200):
    from collections import Counter

    inner_models = Counter(k.model.code for _p, k in targets if k is not None and k.model is not None)
    return render(request, "packagings/apply.html", status_code=status_code, mode=mode, n=len(targets),
                  ids=",".join(str(i) for i in ids), data=data, errors=errors, back=back,
                  sample=[p.sku for p, _k in targets[:12]], inner_models=inner_models.most_common(),
                  models=list(db.scalars(select(PackagingModel).order_by(PackagingModel.code))),
                  branches=list(db.scalars(select(Branch).order_by(Branch.code))),
                  pallet_types=list(db.scalars(select(BinType).where(BinType.store_as == "pallet").order_by(BinType.code))))


@router.post("/apply")
def apply_form(request: Request, form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    """1ª etapa: os alvos (SKUs ou embalagens marcadas) e o formulário do que aplicar."""
    back = f_str(form, "back") or "/packagings"
    if not back.startswith(("/products", "/packagings")):
        back = "/packagings"
    mode, targets, ids = _targets(db, form)
    if not targets:
        return redirect(back, _("Nenhum produto ou embalagem selecionado."), "warning")
    data = {"branch_ids": [b.id for b in db.scalars(select(Branch).where(Branch.unitization != "off"))],
            "on_existing": "update", "pallets": []}
    return _form(request, db, mode, targets, [k.id if k is not None else p.id for p, k in targets], data, {}, back)


@router.post("/apply/confirm")
def apply_confirm(request: Request, form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    """2ª etapa: aplica o modelo de embalagem em todos os alvos."""
    from services.bin_content_service import refresh_products
    from services.packaging import apply_bulk

    back = f_str(form, "back") or "/packagings"
    if not back.startswith(("/products", "/packagings")):
        back = "/packagings"
    mode = "level" if f_str(form, "mode") == "level" else "skus"
    ids = _ids(form, "ids")
    if mode == "level":
        targets = [(k.product, k) for k in db.scalars(select(ProductPackaging).where(ProductPackaging.id.in_(ids)))]
    else:
        targets = [(p, None) for p in db.scalars(select(Product).where(Product.id.in_(ids)))]
    errors = FormErrors()
    model = db.get(PackagingModel, f_int(form, "model_id") or 0)
    if model is None:
        errors.add("model_id", _("Escolha o modelo de embalagem (Cadastros → Modelos de embalagem)."))
    raw = f_str(form, "inner_qty", 12)
    qty = to_int(raw)
    if raw and (qty is None or qty <= 0):
        errors.add("inner_qty", _("{label}: número inteiro maior que zero.", label=_("Quantidade")))
    weight = f_dec(form, "weight", errors, _("Peso cheia"))
    valid = {b.id: b for b in db.scalars(select(Branch))}
    branches = [valid[i] for i in _ids(form, "branch_ids") if i in valid]
    pallets = {b.id: b for b in db.scalars(select(BinType).where(BinType.store_as == "pallet"))}
    rows = []
    for i in form.getlist("pal_idx"):
        tid = f_int(form, f"pal_type_{i}")
        if not tid or form.get(f"pal_del_{i}") or tid not in pallets:
            continue
        a, b = to_int(form.get(f"pal_layer_{i}")), to_int(form.get(f"pal_layers_{i}"))
        rows.append((pallets[tid], a if a and a > 0 else None, b if b and b > 0 else None))
    on_existing = "skip" if f_str(form, "on_existing") == "skip" else "update"
    data = {"model_id": model.id if model else None, "inner_qty": qty, "weight": weight,
            "branch_ids": [b.id for b in branches], "on_existing": on_existing,
            "pallets": [{"idx": f"e{n}", "pallet_type_id": p.id, "layer": a, "layers": b} for n, (p, a, b) in enumerate(rows)]}
    if errors or not targets:
        return _form(request, db, mode, targets, ids, data, errors, back, 422)
    res = apply_bulk(db, targets, model, qty, weight, branches, rows, on_existing)
    refresh_products(db, {p.id for p, _k in targets})
    db.commit()
    msg = _("Embalagem {code}: {c} criada(s), {u} atualizada(s), {s} pulada(s); {n} valor(es) calculado(s) pelas medidas.",
            code=model.code, c=res["created"], u=res["updated"], s=res["skipped"], n=res["calculated"])
    warns = res["warnings"]
    if warns:
        msg += " " + _("Avisos:") + " " + " · ".join(warns[:5]) + (" …" if len(warns) > 5 else "")
    return redirect(f"/packagings?model={model.id}", msg, "warning" if warns else "success")


@router.post("/fix")
def fix_packagings(request: Request, form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    """Corrigir embalagens em massa: 1º o formulário (modelo e quantidade novos), depois a prévia (nada é gravado) e, com
    a confirmação, a gravação."""
    from services import packaging_fix as pf
    from services.bin_content_service import refresh_products

    back = f_str(form, "back") or "/packagings"
    if not back.startswith("/packagings"):
        back = "/packagings"
    step = f_str(form, "step")
    ids = _ids(form, "ids") if step else _targets(db, form)[2]
    packs = pf.load(db, ids)
    if not packs:
        return redirect(back, _("Nenhuma embalagem selecionada."), "warning")
    errors = FormErrors()
    model = db.get(PackagingModel, f_int(form, "model_id") or 0)
    mode = f_str(form, "qty_mode")
    mode = mode if mode in (pf.KEEP, pf.CALC, pf.SET) else pf.KEEP
    raw = f_str(form, "inner_qty", 12)
    qty = to_int(raw)
    if step:
        if mode == pf.SET and (qty is None or qty <= 0):
            errors.add("inner_qty", _("{label}: número inteiro maior que zero.", label=_("Quantidade")))
        if model is None and mode == pf.KEEP:
            errors.add("model_id", _("Escolha o modelo novo ou o que fazer com a quantidade."))
    if step == "apply" and not errors:
        res = pf.fix(db, packs, model, mode, qty)
        refresh_products(db, {r.product_id for r in res.rows})
        db.commit()
        msg = [_("{n} embalagem(ns) corrigida(s).", n=sum(not r.outer for r in res.rows))]
        outer = sum(r.outer for r in res.rows)
        if outer:
            msg.append(_("{n} que as contêm recalculada(s).", n=outer))
        if res.same:
            msg.append(_("{n} já estava(m) assim.", n=res.same))
        if res.skipped:
            msg.append(_("{n} não alterada(s): {why}.", n=len(res.skipped),
                         why=" · ".join(f"{s} ({w})" for _p, s, _k, w in res.skipped[:3]) + (" …" if len(res.skipped) > 3 else "")))
        return redirect(back, " ".join(msg), "warning" if res.skipped else "success")
    current: dict = {}
    for k in packs:
        key = (k.model.code if k.model else k.name, k.inner_qty)
        current[key] = current.get(key, 0) + 1
    data = {"model_id": model.id if model else None, "qty_mode": mode, "inner_qty": raw}
    n, sample = len(packs), list(dict.fromkeys(k.product.sku for k in packs))[:12]
    id_list = ",".join(str(k.id) for k in packs)
    res = None
    if step and not errors:
        res = pf.fix(db, packs, model, mode, qty)
        db.rollback()  # prévia: nada fica gravado
    return render(request, "packagings/fix.html", status_code=422 if errors else 200, n=n, sample=sample, ids=id_list,
                  back=back, data=data, errors=errors, res=res, shown=300,
                  current=sorted(current.items(), key=lambda x: (-x[1], x[0][0], x[0][1] or 0)),
                  models=list(db.scalars(select(PackagingModel).order_by(PackagingModel.code))))


@router.post("/branches")
def enable_branches(form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    """Aplicar Embalagem nas Filiais: habilita as embalagens marcadas (ou todas as filtradas) nas filiais escolhidas,
    sem mudar mais nada nelas nem tirar das filiais em que já estão."""
    from services.bin_content_service import refresh_products
    from services.packaging import enable_in_branches

    back = f_str(form, "back") or "/packagings"
    if not back.startswith("/packagings"):
        back = "/packagings"
    wanted = _ids(form, "branch_ids")
    branches = list(db.scalars(select(Branch).where(Branch.id.in_(wanted)).order_by(Branch.code))) if wanted else []
    if not branches:
        return redirect(back, _("Marque ao menos uma filial."), "warning")
    packs = selectinload(ProductPackaging.product).selectinload(Product.packagings)
    _mode, targets, _sel = _targets(db, form, (packs.selectinload(ProductPackaging.branches),
                                               packs.selectinload(ProductPackaging.inner)))
    if not targets:
        return redirect(back, _("Nenhum produto ou embalagem selecionado."), "warning")
    res = enable_in_branches(db, [k for _p, k in targets], branches)
    refresh_products(db, res["product_ids"])
    db.commit()
    msg = [_("{n} embalagem(ns) aplicada(s) em: {branches}.", n=res["changed"], branches=", ".join(b.code for b in branches))]
    if res["kept"]:
        msg.append(_("{n} já estava(m) habilitada(s).", n=res["kept"]))
    warns = []
    off = [b.code for b in branches if (b.unitization or "off") == "off"]
    if off:
        warns.append(_("Unitização desligada em {branches}: a otimização só usa embalagens depois de ligá-la no cadastro da "
                       "filial.", branches=", ".join(off)))
    if res["no_qty"]:
        warns.append(_("{n} sem quantidade: fora da otimização até ser(em) preenchida(s).", n=res["no_qty"]))
    if res["shadowed"]:
        warns.append(_("{n} fica(m) atrás de outra embalagem do mesmo SKU habilitada na filial: a otimização usa a 1ª da "
                       "ordem, a não ser com Embalagens diferentes por bin no produto.", n=res["shadowed"]))
    return redirect(back, " ".join(msg + warns), "warning" if warns else "success")


@router.post("/delete")
def delete_selected(form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    """Remove as embalagens marcadas (as que são usadas dentro de outra ficam)."""
    from services.bin_content_service import refresh_products

    ids = _ids(form, "ids")
    kept = removed = 0
    pids: set[int] = set()
    for k in list(db.scalars(select(ProductPackaging).where(ProductPackaging.id.in_(ids)))):
        if any(x.inner_id == k.id for x in k.product.packagings if x.id not in ids):
            kept += 1
            continue
        for x in k.product.packagings:  # quem a usa dentro também está saindo: solta a referência
            if x.inner_id == k.id:
                x.inner = None
        pids.add(k.product_id)
        k.product.packagings.remove(k)
        removed += 1
    db.flush()
    refresh_products(db, pids)
    db.commit()
    back = f_str(form, "back") or "/packagings"
    return redirect(back if back.startswith("/packagings") else "/packagings",
                    _("{n} embalagem(ns) removida(s).", n=removed)
                    + (" " + _("{n} mantida(s): usadas dentro de outra embalagem.", n=kept) if kept else ""),
                    "warning" if kept else "success")


# --------------------------------------------------------------------------- #
# Coleta de embalagens (como a coleta de medidas): endereço a endereço, apontar o modelo de embalagem de cada SKU
# --------------------------------------------------------------------------- #
def _model_dict(m: PackagingModel) -> dict:
    f = lambda v: float(v) if v is not None else None  # noqa: E731
    return {"id": m.id, "code": m.code, "name": m.name if m.name != m.code else "", "height": f(m.height),
            "width": f(m.width), "length": f(m.length)}


def _packs_of(prod: Product) -> list[dict]:
    """As embalagens do SKU, para a tela: modelo, quantidade de dentro (None = "?") e filiais."""
    return [{"id": k.id, "model_id": k.model_id, "code": k.model.code if k.model else k.name, "qty": k.inner_qty,
             "units": k.units(), "inner": (k.inner.model.code if k.inner and k.inner.model else ""),
             "branches": [b.code for b in k.branches]} for k in prod.packagings]


@router.get("/walk")
def packaging_walk(request: Request, q: str = "", material: str = "", field: str = "", mode: str = "contains",
                   branch_id: str = "", all: str = "", pack: str = "", balance: str = "with", db: Session = Depends(get_db)):
    """Coleta de embalagens: os SKUs na ordem dos endereços (por padrão, só os sem embalagem) e um toque no modelo."""
    from routers.products import BALANCES, SEARCH_FIELDS, SEARCH_MODES, _walk_hidden, _walk_items

    field = field if field in SEARCH_FIELDS else ""
    mode = mode if mode in SEARCH_MODES else "contains"
    bid = to_int(branch_id)
    branches = list(db.scalars(select(Branch).order_by(Branch.code)))
    if bid not in {b.id for b in branches}:
        bid = None
    balance = balance if balance in BALANCES else "with"
    items, total = _walk_items(db, bid, q, material, field, mode, bool(all), need="pack", pack=pack, balance=balance)
    prods = {}
    ids = [i["id"] for i in items]
    for i in range(0, len(ids), 900):
        for p in db.scalars(select(Product).where(Product.id.in_(ids[i:i + 900])).options(
                selectinload(Product.packagings).selectinload(ProductPackaging.model),
                selectinload(Product.packagings).selectinload(ProductPackaging.branches),
                selectinload(Product.packagings).selectinload(ProductPackaging.inner))):
            prods[p.id] = p
    for it in items:
        it["packs"] = _packs_of(prods[it["id"]]) if it["id"] in prods else []
    from routers.products import WALK_LIMIT

    return render(request, "packagings/walk.html", items=items, total=total, limit=WALK_LIMIT, q=q,
                  models=[_model_dict(m) for m in db.scalars(select(PackagingModel).order_by(PackagingModel.code))],
                  hidden=_walk_hidden(db, "pack_walk_hidden"), material=material, pack=pack, field=field, mode=mode,
                  branch_id=bid, branches=branches, show_all=bool(all), balance=balance, search_fields=SEARCH_FIELDS,
                  search_modes=SEARCH_MODES)


@router.post("/walk/models")
async def packaging_walk_models(request: Request, db: Session = Depends(get_db)):
    """Quais modelos ficam ocultos na coleta de embalagens (preferência do usuário, por empresa)."""
    from routers.products import save_walk_hidden

    return await save_walk_hidden(request, db, "pack_walk_hidden", PackagingModel)


def _json_body(raw) -> dict:
    return raw if isinstance(raw, dict) else {}


@router.post("/walk/set")
async def packaging_walk_set(request: Request, db: Session = Depends(get_db)):
    """Aponta o modelo de embalagem no SKU: cria a embalagem (ou atualiza, se ele já tem esse modelo) com a quantidade
    informada (vazia = calculada pelas medidas) e habilitada nas filiais escolhidas. Devolve o que é preciso para
    desfazer."""
    from fastapi.responses import JSONResponse

    from routers.products import _refresh_products
    from services.packaging import apply_bulk

    try:
        body = _json_body(await request.json())
        prod = db.get(Product, int(body.get("product_id")))
        model = db.get(PackagingModel, int(body.get("model_id")))
    except (ValueError, TypeError):
        prod = model = None
    if prod is None or model is None:
        return JSONResponse({"error": _("Produto ou modelo de embalagem não encontrado.")}, status_code=404)
    raw = body.get("qty")
    qty = None
    if raw not in (None, ""):
        qty = to_int(raw)
        if not qty or qty <= 0:
            return JSONResponse({"error": _("{label}: número inteiro maior que zero.", label=_("Unidades na embalagem"))},
                                status_code=422)
    branch_ids = [to_int(x) for x in body.get("branch_ids") or []]
    branches = list(db.scalars(select(Branch).where(Branch.id.in_([b for b in branch_ids if b])))) if branch_ids else []
    old = next((k for k in prod.packagings if k.model_id == model.id), None)
    prev = None
    if old is not None:  # para desfazer: como estava
        prev = {"id": old.id, "inner_qty": old.inner_qty, "weight": str(old.weight) if old.weight is not None else None,
                "branch_ids": sorted(old.branch_ids), "inner_id": old.inner_id}
    before = {k.id for k in prod.packagings}
    out = apply_bulk(db, [(prod, None)], model, qty, None, branches, [], "update")
    db.flush()
    created = sorted({k.id for k in prod.packagings} - before)
    _refresh_products(db, [prod.id])
    db.commit()
    db.refresh(prod)
    k = next((x for x in prod.packagings if x.model_id == model.id), None)
    return {"created": created, "prev": prev, "packs": _packs_of(prod), "warnings": out["warnings"],
            "qty": k.inner_qty if k else None, "units": k.units() if k else None, "code": model.code}


@router.post("/walk/undo")
async def packaging_walk_undo(request: Request, db: Session = Depends(get_db)):
    """Desfaz um apontamento: apaga as embalagens criadas e volta a que foi atualizada ao que era."""
    from decimal import Decimal

    from fastapi.responses import JSONResponse

    from routers.products import _refresh_products

    try:
        body = _json_body(await request.json())
        prod = db.get(Product, int(body.get("product_id")))
    except (ValueError, TypeError):
        prod = None
    if prod is None:
        return JSONResponse({"error": _("Produto não encontrado.")}, status_code=404)
    for kid in body.get("created") or []:
        k = db.get(ProductPackaging, to_int(kid) or 0)
        if k is not None and k.product_id == prod.id:
            prod.packagings.remove(k)
    prev = body.get("prev") or None
    if prev:
        k = db.get(ProductPackaging, to_int(prev.get("id")) or 0)
        if k is not None and k.product_id == prod.id:
            k.inner_qty = to_int(prev.get("inner_qty"))
            k.weight = Decimal(str(prev["weight"])) if prev.get("weight") not in (None, "") else None
            k.inner_id = to_int(prev.get("inner_id"))
            ids = [to_int(x) for x in prev.get("branch_ids") or []]
            k.branches = list(db.scalars(select(Branch).where(Branch.id.in_([i for i in ids if i])))) if ids else []
    db.flush()
    _refresh_products(db, [prod.id])
    db.commit()
    db.refresh(prod)
    return {"packs": _packs_of(prod)}


@router.post("/walk/model")
async def packaging_walk_model(request: Request, db: Session = Depends(get_db)):
    """Novo modelo de embalagem criado na coleta (código, nome e medidas externas), com as regras do cadastro."""
    from fastapi.responses import JSONResponse
    from starlette.datastructures import FormData as FD

    from routers.packaging_models import _refill, _save, _validate

    body = _json_body(await request.json())
    form = FD([(k, str(body.get(k) if body.get(k) is not None else "")) for k in ("code", "name", "height", "width",
                                                                                 "length", "tare")])
    errors, data = _validate(db, form, None)
    if errors:
        return JSONResponse({"error": " ".join(dict.fromkeys(errors.values()))}, status_code=422)
    m = PackagingModel(code=data["code"], name=data["name"])
    _save(db, m, data)
    db.add(m)
    db.flush()
    _refill(db)
    db.commit()
    return {"item": _model_dict(m)}
