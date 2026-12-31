"""CRUD de Produtos (com dimensões físicas embutidas)."""
from __future__ import annotations

from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session, aliased, joinedload, selectinload
from starlette.datastructures import FormData

from database import get_db
from models import Product, StockItem, StorageLocation
from routers.common import (
    SEARCH_MODES,
    address_terms_filter,
    has_address_terms,
    FormErrors,
    apply_sort,
    f_dec,
    f_int,
    f_str,
    form_data,
    paginate,
    redirect,
    render,
    text_search,
)
from services.addressing import normalize_code
from services.material_service import MaterialResolver, own_material, product_conditions
from services.stock_service import refresh_occupancy, sync_default_locations
from services.i18n import N_, _, seps

router = APIRouter(prefix="/products", tags=[N_("Produtos")])

DIM_FIELDS = (("height", N_("Altura")), ("width", N_("Largura")), ("length", N_("Comprimento")), ("weight", N_("Peso")))


def _validate(db: Session, form: FormData, product_id: int | None):
    """Cadastro do produto (compartilhado por todas as filiais) + políticas de estoque por filial (linhas pol_*)."""
    errors = FormErrors()
    data = {
        "sku": normalize_code(f_str(form, "sku")),
        "name": f_str(form, "name", 255),
        "material_type": MaterialResolver(db)(f_str(form, "material_type")),
    }
    from services.structure_kinds import CONDITIONS

    cond = str(form.get("storage_condition") or "")
    data["storage_condition"] = cond if cond in CONDITIONS else ""
    if not data["sku"]:
        errors.add("sku", _("SKU é obrigatório."))
    elif len(data["sku"]) > 60:
        errors.add("sku", _("SKU deve ter no máximo 60 caracteres."))
    else:
        stmt = select(Product.id).where(Product.sku == data["sku"])
        if product_id:
            stmt = stmt.where(Product.id != product_id)
        if db.scalar(stmt):
            errors.add("sku", _("SKU {sku} já cadastrado.", sku=data['sku']))
    if not data["name"]:
        errors.add("name", _("Nome é obrigatório."))
    for key, label in DIM_FIELDS:
        data[key] = f_dec(form, key, errors, label)
    _pack_fields(db, form, errors, data)
    data["policies"] = _policy_rows(db, form, errors, data["material_type"])
    return errors, data


HANDLING = {"any": N_("Em bin ou direto na estrutura"), "bin": N_("Exige bin"),
            "direct": N_("Só direto na estrutura (sem bin)")}


def _pack_fields(db: Session, form: FormData, errors: FormErrors, data: dict) -> None:
    """Unitização do SKU: conforme a filial ou nunca; embalagens diferentes por bin; como guardar nas bins de
    unidades ou caixas. As embalagens ficam na tela Embalagens do produto."""
    pref = str(form.get("store_pref") or "auto")
    data["store_pref"] = pref if pref in ("auto", "units", "cases") else "auto"
    unit = str(form.get("unitization") or "branch")
    data["unitization"] = unit if unit in ("branch", "never") else "branch"
    data["mixed_packs"] = str(form.get("mixed_packs") or "") in ("1", "on", "true")
    hd = str(form.get("handling") or "any")
    data["handling"] = hd if hd in HANDLING else "any"
    _climate_fields(form, errors, data)


def _climate_fields(form: FormData, errors: FormErrors, data: dict) -> None:
    """Faixa que o produto exige (conformidade com as cercas de condição da planta): vazios = sem exigência."""
    data["temp_min"] = f_dec(form, "temp_min", errors, _("Temperatura mínima"), allow_negative=True)
    data["temp_max"] = f_dec(form, "temp_max", errors, _("Temperatura máxima"), allow_negative=True)
    if data["temp_min"] is not None and data["temp_max"] is not None and data["temp_min"] > data["temp_max"]:
        errors.add("temp_max", _("Temperatura: a máxima deve ser maior ou igual à mínima."))
    data["rh_max"] = f_dec(form, "rh_max", errors, _("Umidade máxima"))
    if data["rh_max"] is not None and data["rh_max"] > 100:
        errors.add("rh_max", _("Umidade máxima: de 0 a 100%."))
    data["light_protect"] = str(form.get("light_protect") or "") in ("1", "on", "true")
    data["hazard_class"] = f_str(form, "hazard_class", 20).upper()


def _policy_rows(db: Session, form: FormData, errors: FormErrors, general: str) -> list[dict]:
    """Linhas da tabela "Política de estoque por filial": filial, tipo de material (vazio = o geral, `general`),
    endereço padrão, min e max level."""
    from models import Branch

    materials = MaterialResolver(db)

    rows, seen = [], set()
    for i in form.getlist("pol_idx"):
        bid = f_int(form, f"pol_branch_{i}")
        row = {"idx": i, "branch_id": bid, "location_id": f_int(form, f"pol_loc_{i}"),
               "location_label": f_str(form, f"pol_loc_label_{i}"), "delete": bool(form.get(f"pol_del_{i}"))}
        row["min_level"] = f_dec(form, f"pol_min_{i}", errors, _("Nível mínimo"))
        row["max_level"] = f_dec(form, f"pol_max_{i}", errors, _("Nível máximo"))
        row["material_type"] = own_material(materials(f_str(form, f"pol_mat_{i}")), general)
        empty = (not row["location_id"] and row["min_level"] is None and row["max_level"] is None
                 and not row["material_type"])
        if not bid:
            if not empty:
                errors.add("policies", _("Escolha a filial de cada política de estoque."))
            continue
        br = db.get(Branch, bid)
        if br is None:
            errors.add("policies", _("Filial inválida."))
            continue
        if bid in seen:
            errors.add("policies", _("Filial {code} aparece mais de uma vez: uma política por filial.", code=br.code))
            continue
        seen.add(bid)
        if row["location_label"] and not row["location_id"]:
            errors.add("policies", _("{code}: escolha o endereço padrão na lista (ou deixe vazio).", code=br.code))
        if row["location_id"]:
            loc = db.get(StorageLocation, row["location_id"])
            if loc is None or loc.branch_id != bid:
                errors.add("policies", _("{code}: o endereço padrão precisa ser da própria filial.", code=br.code))
        if row["min_level"] is not None and row["max_level"] is not None and row["min_level"] > row["max_level"]:
            errors.add("policies", _("{code}: nível máximo deve ser maior ou igual ao mínimo.", code=br.code))
        row["empty"] = empty
        rows.append(row)
    return rows


def _save_policies(db: Session, prod: Product, rows: list[dict]) -> set:
    """Grava as políticas (linha vazia ou marcada para remover = remove a da filial). Retorna os endereços
    padrão antigos e novos (para recalcular a ocupação)."""
    from models import StockPolicy

    current = {p.branch_id: p for p in db.scalars(select(StockPolicy).where(StockPolicy.product_id == prod.id))}
    touched = {p.default_location_id for p in current.values()}
    keep = set()
    for r in rows:
        pol = current.get(r["branch_id"])
        if r["delete"] or r["empty"]:
            continue
        if pol is None:
            pol = StockPolicy(branch_id=r["branch_id"], product_id=prod.id)
            db.add(pol)
        pol.default_location_id = r["location_id"] or None
        pol.min_level, pol.max_level, pol.material_type = r["min_level"], r["max_level"], r["material_type"]
        touched.add(pol.default_location_id)
        keep.add(r["branch_id"])
    for bid, pol in current.items():
        if bid not in keep:
            db.delete(pol)
    db.flush()
    return touched


def _range_check(db: Session, prod: Optional[Product], data: dict, rows: list[dict]) -> tuple[list[dict], str]:
    """Endereço padrão novo (ou exigência nova do produto) num endereço que não atende a faixa de armazenagem:
    ([{endereço, motivos}], chave da confirmação). Só confere as filiais em que o padrão ou a exigência mudou."""
    from models import StockPolicy
    from services.climate import range_problems, req_of

    req = req_of(data.get("temp_min"), data.get("temp_max"), data.get("rh_max"), data.get("light_protect"),
                 data.get("hazard_class"))
    old_req = req_of(prod.temp_min, prod.temp_max, prod.rh_max, prod.light_protect, prod.hazard_class) if prod else None
    cond = data.get("storage_condition") or ""
    same = prod is not None and old_req == req and (prod.storage_condition or "") == cond
    cur = {p.branch_id: p.default_location_id
           for p in db.scalars(select(StockPolicy).where(StockPolicy.product_id == prod.id))} if prod else {}
    out = []
    for r in rows:
        lid = r["location_id"]
        if not lid or r["delete"] or r["empty"] or (same and cur.get(r["branch_id"]) == lid):
            continue
        why = range_problems(db, prod.id if prod else None, lid, req, use_req=True, cond=cond)
        if why:
            out.append({"address": db.get(StorageLocation, lid).address, "why": why})
    return out, ",".join(str(r["location_id"]) for r in rows if r["location_id"])


def _range_note(sku: str, bad: list[dict]) -> str:
    from services.climate import range_warning

    return " ".join(range_warning(sku, b["address"], b["why"]) for b in bad)


def _policy_form_rows(db: Session, prod: Optional[Product]) -> list[dict]:
    """Políticas atuais do produto para o formulário (+ uma linha vazia para outra filial)."""
    from models import StockPolicy

    rows = []
    if prod is not None:
        for i, pol in enumerate(db.scalars(select(StockPolicy).where(StockPolicy.product_id == prod.id)
                                           .options(joinedload(StockPolicy.default_location),
                                                    joinedload(StockPolicy.branch)))):
            rows.append({"idx": str(i), "branch_id": pol.branch_id, "location_id": pol.default_location_id,
                         "location_label": pol.default_location.full_label if pol.default_location else "",
                         "min_level": pol.min_level, "max_level": pol.max_level, "material_type": pol.material_type})
    rows.sort(key=lambda r: r["branch_id"])
    return rows


SEARCH_FIELDS = {"": N_("Tudo"), "sku": "SKU", "name": N_("Nome"), "material": N_("Tipo de material"), "address": N_("Endereço")}


def _search_fields(default_addresses, stock_addresses) -> dict:
    return {"sku": ((Product.sku,), ()), "name": ((Product.name,), ()), "material": ((Product.material_type, _branch_material_names()), ()),
            "address": ((default_addresses, stock_addresses), (default_addresses, stock_addresses))}


def _branch_material_names():
    """Tipos de material próprios das filiais do produto, para a busca."""
    from models import StockPolicy

    P = aliased(StockPolicy)
    return (select(func.aggregate_strings(P.material_type, " ")).where(P.product_id == Product.id, P.material_type != "")
            .correlate_except(P).scalar_subquery())


def _default_addresses(first: bool = False):
    """Endereços padrão do produto nas filiais (políticas de estoque), para busca (todos) ou ordenação (o 1º)."""
    from models import StockPolicy

    DL = aliased(StorageLocation)
    col = func.min(DL.address) if first else func.aggregate_strings(DL.address, " ")
    return (select(col).select_from(StockPolicy).join(DL, DL.id == StockPolicy.default_location_id)
            .where(StockPolicy.product_id == Product.id).correlate(Product).scalar_subquery())


def _filtered(q: str, material: str, field: str = "", mode: str = "contains", pack: str = ""):
    """Produtos que a busca da lista mostra (mesma regra da tela)."""
    DefLoc = aliased(StorageLocation)
    SL = aliased(StorageLocation)
    stock_addresses = (select(func.aggregate_strings(SL.address, " ")).select_from(StockItem)
                       .join(SL, SL.id == StockItem.location_id)
                       .where(StockItem.product_id == Product.id).correlate(Product).scalar_subquery())
    default_addresses = _default_addresses()
    stmt = select(Product.id)
    stmt = text_search(stmt, q, Product.sku, Product.name, Product.material_type, _branch_material_names(), default_addresses, stock_addresses,
                       address_columns=(default_addresses, stock_addresses), mode=mode, only=field or None,
                       fields=_search_fields(default_addresses, stock_addresses))
    return stmt.where(*product_conditions(material, pack))


@router.post("/bulk-dims")
def bulk_dims(form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    """Mesmas dimensões e peso para vários produtos (campo vazio = não muda)."""
    from routers.common import to_int

    back = f_str(form, "back") or "/products"
    if not back.startswith("/products"):
        back = "/products"
    errors = FormErrors()
    vals = {k: f_dec(form, k, errors, label) for k, label in DIM_FIELDS}
    model_sku = normalize_code(f_str(form, "copy_sku"))
    if model_sku:
        src = db.scalar(select(Product).where(Product.sku == model_sku))
        if src is None:
            return redirect(back, _("Produto modelo {model_sku} não encontrado.", model_sku=model_sku), "danger")
        for k, _l in DIM_FIELDS:
            if vals[k] is None:
                vals[k] = getattr(src, k)
    if errors:
        return redirect(back, " ".join(m for ms in errors.values() for m in (ms if isinstance(ms, list) else [ms])), "danger")
    for k, label in DIM_FIELDS:
        if vals[k] is not None and vals[k] == 0:
            return redirect(back, _("{label}: informe um valor maior que zero (vazio = não muda).", label=label), "danger")
    vals = {k: v for k, v in vals.items() if v is not None}
    if not vals:
        return redirect(back, _("Informe ao menos uma medida (altura, largura, comprimento ou peso) ou um produto modelo."), "warning")
    if f_str(form, "scope") == "filtered":
        ids = list(db.scalars(_filtered(f_str(form, "f_q"), f_str(form, "f_material"), f_str(form, "f_field"),
                                        f_str(form, "f_mode") or "contains", pack=f_str(form, "f_pack"))))
    else:
        ids = [i for i in (to_int(v) for v in form.getlist("ids")) if i]
    if not ids:
        return redirect(back, _("Nenhum produto selecionado."), "warning")
    n = _apply_dims(db, ids, vals)
    return redirect(back, _dims_message(n, len(ids), vals))


def _apply_dims(db: Session, ids: list[int], vals: dict) -> int:
    """Grava as medidas (só as informadas) nos produtos e recalcula a distribuição nas bins. Retorna quantos mudaram."""
    n = 0
    for i in range(0, len(ids), 900):
        for prod in db.scalars(select(Product).where(Product.id.in_(ids[i:i + 900]))):
            if any(getattr(prod, k) != v for k, v in vals.items()):
                for k, v in vals.items():
                    setattr(prod, k, v)
                n += 1
    db.flush()
    from services.packaging import refill_missing

    refill_missing(db, ids)  # embalagens sem quantidade: agora com as medidas do produto, calcula
    _refresh_products(db, ids)
    db.commit()
    return n


def _refresh_products(db: Session, ids) -> None:
    from services.bin_content_service import refresh_products

    refresh_products(db, ids)


def _dims_message(n: int, total: int, vals: dict) -> str:
    labels = dict(DIM_FIELDS)
    unit = {"weight": " kg"}
    what = ", ".join(f"{_(labels[k]).lower()} {float(v):g}{unit.get(k, ' cm')}".replace(".", seps()[0]) for k, v in vals.items())
    return _("{n} produto(s) atualizado(s) ({what}).", n=n, what=what) + \
        (_(" {v} já tinham essas medidas.", v=total - n) if total > n else "")


MISSING_FILTERS = {"": N_("Todos"), "missing": N_("Falta alguma medida ou o peso"), "none": N_("Sem nenhuma medida"),
                   "filled": N_("Com todas as medidas")}
PER_PAGE = (50, 100, 200)


def measures_stmt(q: str, material: str, field: str, mode: str, missing: str, pack: str = "", current: Optional[dict] = None):
    """Produtos do filtro das medidas em lote. `current`: as medidas atuais procuradas (services/measure_filter.py)."""
    from sqlalchemy import and_, or_

    from services.measure_filter import conditions

    stmt = filtered_products(q, material, field, mode, pack=pack).where(*conditions(current or {}))
    cols = [getattr(Product, k) for k, _l in DIM_FIELDS]
    empty = [or_(c.is_(None), c == 0) for c in cols]
    if missing == "missing":
        stmt = stmt.where(or_(*empty))
    elif missing == "none":
        stmt = stmt.where(and_(*empty))
    elif missing == "filled":
        stmt = stmt.where(and_(*[c > 0 for c in cols]))
    return stmt.order_by(Product.sku, Product.id)


@router.get("/measures")
def measures_page(request: Request, q: str = "", material: str = "", field: str = "", mode: str = "contains",
                  missing: str = "", pack: str = "", page: int = 1, per_page: int = 50, db: Session = Depends(get_db)):
    """Medidas e peso em lote: filtra os SKUs, marca as linhas e aplica as medidas do formulário (com confirmação em 3D)."""
    field = field if field in SEARCH_FIELDS else ""
    mode = mode if mode in SEARCH_MODES else "contains"
    missing = missing if missing in MISSING_FILTERS else ""
    per_page = per_page if per_page in PER_PAGE else 50
    from models import ProductPackaging
    from services import measure_filter
    from services.standard_measures import ordered

    current = measure_filter.from_params(request.query_params)
    base = measures_stmt(q, material, field, mode, missing, pack)  # sem o filtro de medidas: as que dá para escolher
    stmt = base.where(*measure_filter.conditions(current))
    pg = paginate(db, stmt.options(selectinload(Product.packagings).selectinload(ProductPackaging.model)), page, per_page)
    # menor e maior medida do filtro inteiro, para a confirmação de "todos do filtro" mostrar o que vai mudar
    cols = [getattr(Product, k) for k, _l in DIM_FIELDS]
    span = db.execute(stmt.with_only_columns(*[x for c in cols for x in (func.min(c), func.max(c), func.count(c))])
                      .order_by(None)).one()
    today = {k: [float(v) if v is not None else None for v in span[n * 3:n * 3 + 2]] + [span[n * 3 + 2] < pg.total]
             for n, (k, _l) in enumerate(DIM_FIELDS)}

    return render(request, "products/measures.html", page=pg, measures=ordered(db), q=q, material=material, pack=pack, field=field, mode=mode,
                  current=current, today=today, picks=measure_filter.options(db, base),
                  other_order=0 if pg.total else measure_filter.in_other_order(db, base, current), missing=missing, per_page=per_page, per_pages=PER_PAGE, missing_filters=MISSING_FILTERS,
                  search_fields=SEARCH_FIELDS, search_modes=SEARCH_MODES, dim_fields=DIM_FIELDS)


@router.post("/measures")
def measures_apply(form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    from routers.common import to_int

    back = f_str(form, "back") or "/products/measures"
    if not back.startswith("/products/measures"):
        back = "/products/measures"
    errors = FormErrors()
    vals = {k: f_dec(form, k, errors, _(label)) for k, label in DIM_FIELDS}
    if errors:
        return redirect(back, " ".join(m for ms in errors.values() for m in (ms if isinstance(ms, list) else [ms])), "danger")
    for k, label in DIM_FIELDS:
        if vals[k] is not None and vals[k] == 0:
            return redirect(back, _("{label}: informe um valor maior que zero (vazio = não muda).", label=_(label)), "danger")
    vals = {k: v for k, v in vals.items() if v is not None}
    if not vals:
        return redirect(back, _("Informe ao menos uma medida (altura, largura, comprimento ou peso)."), "warning")
    if f_str(form, "scope") == "filtered":
        ids = form_filter_ids(db, form)
    else:
        ids = sorted({i for i in (to_int(v) for v in form.getlist("ids")) if i})
    if not ids:
        return redirect(back, _("Nenhum produto selecionado."), "warning")
    n = _apply_dims(db, ids, vals)
    from services.packaging_fix import too_many

    msg, bad = _dims_message(n, len(ids), vals), too_many(db, ids) if n and set(vals) != {"weight"} else 0
    if bad:
        msg += " " + _("{n} SKU(s) têm embalagem com mais conteúdo do que cabe pelas medidas: confira em Corrigir embalagens.",
                       n=bad)
    return redirect(back, msg, "warning" if bad else "success")


def form_filter_ids(db: Session, form: FormData) -> list[int]:
    """Ids dos produtos do filtro que o formulário de aplicar leva nos campos f_* ("todos do filtro")."""
    from services.measure_filter import from_params

    return list(db.scalars(measures_stmt(
        f_str(form, "f_q"), f_str(form, "f_material"), f_str(form, "f_field"), f_str(form, "f_mode") or "contains",
        f_str(form, "f_missing"), f_str(form, "f_pack"), from_params(form, "f_")).with_only_columns(Product.id)))


# --------------------------------------------------------------------------- #
# Coleta de medidas (como uma lista de separação): endereço a endereço
# --------------------------------------------------------------------------- #
WALK_LIMIT = 1000
BALANCES = ("with", "without", "all")  # filtro de saldo das coletas: com saldo, sem saldo, todos
WALK_KEYS = ("height", "width", "length", "weight")


def _walk_items(db: Session, branch_id: Optional[int], q: str, material: str, field: str, mode: str,
                include_filled: bool, need: str = "dims", pack: str = "", balance: str = "with") -> tuple[list[dict], int]:
    """SKUs do filtro com o endereço onde estão (o padrão da filial primeiro, depois o de maior saldo), na ordem dos
    endereços, para percorrer o estoque. Por padrão, só os que faltam: sem altura, largura ou comprimento
    (`need` = "dims", coleta de medidas) ou sem embalagem ("pack", coleta de embalagens).
    `balance`: "with" = só SKUs com saldo, e só os endereços onde ele está (o padrão sem saldo não é visitado);
    "without" = só SKUs sem saldo; "all" = os dois. Conta o saldo da filial e dos endereços da busca."""
    from sqlalchemy import or_

    from models import Branch, StockPolicy

    stmt = filtered_products(q, material, field, mode, pack=pack, branch_id=branch_id)
    if not include_filled and need == "pack":
        stmt = stmt.where(~Product.packagings.any())
    elif not include_filled:
        stmt = stmt.where(or_(*[or_(c.is_(None), c == 0) for c in (Product.height, Product.width, Product.length)]))
    products = list(db.scalars(stmt.order_by(Product.sku)))
    by_address = has_address_terms(q, field or None)
    places: dict[int, list[tuple]] = {}
    has: set[int] = set()  # SKUs com saldo
    ids = [p.id for p in products]
    for i in range(0, len(ids), 900):
        part = ids[i:i + 900]
        st = (select(StockItem.product_id, StorageLocation.address, Branch.code, StockItem.quantity)
              .join(StorageLocation, StorageLocation.id == StockItem.location_id)
              .join(Branch, Branch.id == StorageLocation.branch_id)
              .where(StockItem.product_id.in_(part), StockItem.quantity > 0))
        pol = (select(StockPolicy.product_id, StorageLocation.address, Branch.code)
               .join(StorageLocation, StorageLocation.id == StockPolicy.default_location_id)
               .join(Branch, Branch.id == StorageLocation.branch_id)
               .where(StockPolicy.product_id.in_(part)))
        if branch_id:
            st = st.where(StorageLocation.branch_id == branch_id)
            pol = pol.where(StorageLocation.branch_id == branch_id)
        if by_address:  # a busca é por endereço: só os endereços que casam com ela (não outro onde o SKU também está)
            st = address_terms_filter(st, q, StorageLocation.address, mode, only=field or None)
            pol = address_terms_filter(pol, q, StorageLocation.address, mode, only=field or None)
        stocked = db.execute(st).all()
        has.update(pid for pid, *_r in stocked)
        there = {(pid, addr, code) for pid, addr, code, _q in stocked}
        for pid, addr, code in db.execute(pol):
            if balance != "with" or (pid, addr, code) in there:
                places.setdefault(pid, []).append((0, 0, addr, code))  # endereço padrão primeiro
        for pid, addr, code, qty in stocked:
            places.setdefault(pid, []).append((1, -float(qty), addr, code))
    items = []
    for p in products:
        if balance != "all" and (p.id in has) != (balance == "with"):
            continue
        pl = sorted(places.get(p.id, []))
        if (branch_id or by_address) and not pl:
            continue  # o SKU não está nesta filial (ou não num endereço da busca)
        seen, addrs = set(), []
        for _o, _q, addr, code in pl:
            if (code, addr) not in seen:
                seen.add((code, addr))
                addrs.append((code, addr))
        items.append({"id": p.id, "sku": p.sku, "name": p.name or "",
                      "address": addrs[0][1] if addrs else "", "branch": addrs[0][0] if addrs else "",
                      "others": [a for _c, a in addrs[1:4]],
                      **{k: float(getattr(p, k)) if getattr(p, k) else None for k in WALK_KEYS}})
    items.sort(key=lambda x: (not x["address"], x["branch"], x["address"], x["sku"]))
    return items[:WALK_LIMIT], len(items)


@router.get("/measures/walk")
def measures_walk(request: Request, q: str = "", material: str = "", field: str = "", mode: str = "contains",
                  branch_id: str = "", all: str = "", pack: str = "", balance: str = "with", db: Session = Depends(get_db)):
    from models import Branch
    from routers.common import to_int

    field = field if field in SEARCH_FIELDS else ""
    mode = mode if mode in SEARCH_MODES else "contains"
    bid = to_int(branch_id)
    branches = list(db.scalars(select(Branch).order_by(Branch.code)))
    if bid not in {b.id for b in branches}:
        bid = None
    from services.standard_measures import as_dict, ordered

    balance = balance if balance in BALANCES else "with"
    items, total = _walk_items(db, bid, q, material, field, mode, bool(all), pack=pack, balance=balance)
    return render(request, "products/measures_walk.html", items=items, total=total, limit=WALK_LIMIT, q=q,
                  measures=[as_dict(m) for m in ordered(db)], hidden=_walk_hidden(db),
                  material=material, pack=pack, field=field, mode=mode, branch_id=bid, branches=branches,
                  show_all=bool(all), balance=balance, search_fields=SEARCH_FIELDS, search_modes=SEARCH_MODES)


def _walk_user(db: Session):
    from models import User
    from services.auth import current_user

    u = current_user()
    return db.get(User, u["id"]) if u else None


def _walk_hidden(db: Session, key: str = "walk_hidden") -> list[int]:
    """Botões que o usuário escolheu não ver na coleta, nesta empresa (guarda os ocultos: um novo aparece por padrão).
    `key`: "walk_hidden" (medidas padrão, coleta de medidas) ou "pack_walk_hidden" (modelos, coleta de embalagens)."""
    from services import tenancy

    user = _walk_user(db)
    raw = ((user.prefs or {}).get(key) or {}).get(str(tenancy.current())) if user else None
    return [int(x) for x in raw or [] if str(x).isdigit()]


async def save_walk_hidden(request: Request, db: Session, key: str, model_cls):
    """Grava os botões ocultos da coleta (preferência do usuário, por empresa): só ids existentes de `model_cls`."""
    from fastapi.responses import JSONResponse

    from services import tenancy

    user = _walk_user(db)
    if user is None:
        return JSONResponse({"error": _("Usuário não encontrado.")}, status_code=404)
    try:
        body = await request.json()
        wanted = {int(x) for x in body.get("hidden") or []}
    except (ValueError, TypeError, AttributeError):
        return JSONResponse({"error": _("Lista inválida.")}, status_code=422)
    valid = set(db.scalars(select(model_cls.id).where(model_cls.id.in_(wanted)))) if wanted else set()
    prefs = dict(user.prefs or {})
    per = dict(prefs.get(key) or {})
    per[str(tenancy.current())] = sorted(valid)
    prefs[key] = per
    user.prefs = prefs
    db.commit()
    return {"hidden": sorted(valid)}


@router.post("/measures/walk/presets")
async def measures_walk_presets(request: Request, db: Session = Depends(get_db)):
    """Grava quais medidas padrão ficam ocultas na coleta (preferência do usuário, por empresa)."""
    from models import StandardMeasure

    return await save_walk_hidden(request, db, "walk_hidden", StandardMeasure)


def _count_use(db: Session, measure_id, delta: int) -> None:
    """Conta o uso da medida padrão aplicada (o desfazer desconta)."""
    from models import StandardMeasure

    try:
        m = db.get(StandardMeasure, int(measure_id)) if measure_id else None
    except (TypeError, ValueError):
        m = None
    if m is not None:
        m.uses = max(0, (m.uses or 0) + delta)


@router.post("/measures/walk/set")
async def measures_walk_set(request: Request, db: Session = Depends(get_db)):
    """Grava as medidas de um SKU na coleta. Só as chaves enviadas mudam; "restore" (desfazer) aceita vazio;
    "clear" remove as medidas (A, L e C; o peso também com "clear_weight")."""
    from fastapi.responses import JSONResponse

    try:
        body = await request.json()
        prod = db.get(Product, int(body.get("product_id")))
    except (ValueError, TypeError):
        prod = None
    if prod is None:
        return JSONResponse({"error": _("Produto não encontrado.")}, status_code=404)
    restore = bool(body.get("restore"))
    clear = bool(body.get("clear"))
    vals: dict = {}
    if clear:
        vals = {k: None for k in ("height", "width", "length")}
        if body.get("clear_weight"):
            vals["weight"] = None
    for k, label in ([] if clear else DIM_FIELDS):
        if k not in (body.get("vals") or {}):
            continue
        raw = body["vals"][k]
        if raw is None or raw == "":
            if not restore:
                continue
            vals[k] = None
            continue
        try:
            v = Decimal(str(raw)).quantize(Decimal("0.001"))
        except Exception:
            return JSONResponse({"error": _("{label}: número inválido.", label=_(label))}, status_code=422)
        if v <= 0 or v > 100000:
            return JSONResponse({"error": _("{label}: informe um valor maior que zero (vazio = não muda).", label=_(label))},
                                status_code=422)
        vals[k] = v
    if not restore and not clear and not all(vals.get(k) for k in ("height", "width", "length")):
        return JSONResponse({"error": _("Informe altura, largura e comprimento.")}, status_code=422)
    prev = {k: float(getattr(prod, k)) if getattr(prod, k) is not None else None for k in WALK_KEYS}
    if not clear:
        _count_use(db, body.get("measure_id"), -1 if restore else 1)
    _apply_dims(db, [prod.id], vals)
    db.refresh(prod)
    return {"prev": prev, "now": {k: float(getattr(prod, k)) if getattr(prod, k) is not None else None for k in WALK_KEYS}}

def filtered_products(q: str = "", material: str = "", field: str = "", mode: str = "contains", pack: str = "",
                      branch_id: Optional[int] = None):
    """select(Product) com a busca e os filtros de material e de embalagem da lista (também usado na exclusão de "todos do filtro").
    Com `branch_id`, o filtro de material é pelo tipo na filial."""
    field = field if field in SEARCH_FIELDS else ""
    mode = mode if mode in SEARCH_MODES else "contains"
    default_addresses = _default_addresses()
    # Endereços onde o produto está (saldo) — usados na busca
    SL = aliased(StorageLocation)
    stock_addresses = (select(func.aggregate_strings(SL.address, " ")).select_from(StockItem)
                       .join(SL, SL.id == StockItem.location_id)
                       .where(StockItem.product_id == Product.id).correlate(Product).scalar_subquery())
    stmt = text_search(select(Product), q, Product.sku, Product.name, Product.material_type, _branch_material_names(), default_addresses,
                       stock_addresses, address_columns=(default_addresses, stock_addresses), mode=mode, only=field or None,
                       fields=_search_fields(default_addresses, stock_addresses))
    return stmt.where(*product_conditions(material, pack, branch_id))


@router.get("")
def list_products(request: Request, q: str = "", material: str = "", sort: str = "", dir: str = "", page: int = 1,
                  field: str = "", mode: str = "contains", pack: str = "", db: Session = Depends(get_db)):
    field = field if field in SEARCH_FIELDS else ""
    mode = mode if mode in SEARCH_MODES else "contains"
    total_stock = (select(func.coalesce(func.sum(StockItem.quantity), Decimal("0")))
                   .where(StockItem.product_id == Product.id).correlate(Product).scalar_subquery())
    first_default = _default_addresses(first=True)
    SL = aliased(StorageLocation)
    first_stock_address = (select(func.min(SL.address)).select_from(StockItem)
                           .join(SL, SL.id == StockItem.location_id)
                           .where(StockItem.product_id == Product.id).correlate(Product).scalar_subquery())
    stmt = filtered_products(q, material, field, mode, pack=pack)
    stmt, srt = apply_sort(stmt, sort, dir, {
        "sku": Product.sku, "name": Product.name, "material": (func.nullif(Product.material_type, ""), Product.sku),
        "location": (func.coalesce(first_default, first_stock_address), Product.sku),
        "height": Product.height, "width": Product.width, "length": Product.length, "weight": Product.weight,
        "total": total_stock,
    }, default="sku", tiebreak=Product.id)
    pg = paginate(db, stmt, page)
    ids = [p.id for p in pg.items]
    totals = dict(
        db.execute(
            select(StockItem.product_id, func.sum(StockItem.quantity)).where(StockItem.product_id.in_(ids))
            .group_by(StockItem.product_id)
        ).all()
    ) if ids else {}
    return render(request, "products/list.html", page=pg, q=q, material=material, pack=pack, sort=srt, totals=totals,
                  field=field, mode=mode, search_fields=SEARCH_FIELDS, search_modes=SEARCH_MODES,
                  places=product_places(db, pg.items), policies=_policies_summary(db, ids))


def _policies_summary(db: Session, ids: list[int]) -> dict[int, list[dict]]:
    """Políticas de estoque (filial, min, max, tipo de material próprio) dos produtos da página."""
    from models import Branch, StockPolicy

    out: dict[int, list[dict]] = {}
    if not ids:
        return out
    for pid, code, mn, mx, mat in db.execute(select(StockPolicy.product_id, Branch.code, StockPolicy.min_level,
                                               StockPolicy.max_level, StockPolicy.material_type)
                                        .join(Branch, Branch.id == StockPolicy.branch_id)
                                        .where(StockPolicy.product_id.in_(ids)).order_by(Branch.code)):
        out.setdefault(pid, []).append({"branch": code, "min": mn, "max": mx, "material": mat})
    return out


def product_places(db: Session, products) -> dict[int, list[dict]]:
    """Endereços de cada produto: onde há saldo lançado (com a quantidade) + o endereço padrão.
    O endereço padrão que coincide com um endereço de saldo é marcado nele (não repete)."""
    from models import Branch, Warehouse

    ids = [p.id for p in products]
    out: dict[int, list[dict]] = {i: [] for i in ids}
    if not ids:
        return out
    for pid, lid, addr, b, w, qty in db.execute(
        select(StockItem.product_id, StorageLocation.id, StorageLocation.address, Branch.code, Warehouse.code,
               StockItem.quantity)
        .join(StorageLocation, StorageLocation.id == StockItem.location_id)
        .join(Branch, Branch.id == StorageLocation.branch_id)
        .outerjoin(Warehouse, Warehouse.id == StorageLocation.warehouse_id)
        .where(StockItem.product_id.in_(ids))
        .order_by(StockItem.product_id, StockItem.quantity.desc(), StorageLocation.address)
    ):
        out[pid].append({"id": lid, "address": addr, "scope": f"{b} / {w}" if w else b, "qty": qty, "default": False})
    from models import StockPolicy

    for pol in db.scalars(select(StockPolicy).where(StockPolicy.product_id.in_(ids),
                                                    StockPolicy.default_location_id.is_not(None))
                          .options(joinedload(StockPolicy.default_location).joinedload(StorageLocation.branch),
                                   joinedload(StockPolicy.default_location).joinedload(StorageLocation.warehouse))):
        loc = pol.default_location  # endereço padrão na filial (um por filial)
        hit = next((x for x in out[pol.product_id] if x["id"] == loc.id), None)
        if hit:
            hit["default"] = True
            out[pol.product_id].remove(hit)
            out[pol.product_id].insert(0, hit)
        else:
            out[pol.product_id].insert(0, {"id": loc.id, "address": loc.address, "scope": loc.scope_label, "qty": None,
                                           "default": True})
    return out


def _form(request: Request, db: Session, product, data, errors, status_code: int = 200, **extra):
    from models import Branch

    return render(request, "products/form.html", status_code=status_code, product=product, data=data, errors=errors,
                  dim_fields=DIM_FIELDS, branches=list(db.scalars(select(Branch).order_by(Branch.code))), **extra)


def _product_data(db: Session, prod: Product) -> dict:
    """Dados do formulário do produto (editar e duplicar)."""
    data = {k: getattr(prod, k) for k in ("sku", "name", "material_type", "storage_condition", "height", "width", "length",
                                          "weight", "store_pref", "unitization", "mixed_packs", "handling", "temp_min",
                                          "temp_max", "rh_max", "light_protect", "hazard_class")}
    data["policies"] = _policy_form_rows(db, prod)
    return data


@router.get("/new")
def new_product(request: Request, copy: int = 0, db: Session = Depends(get_db)):
    src = db.get(Product, copy) if copy else None
    if src is not None:  # Duplicar: o cadastro e a política por filial (sem o endereço padrão); o SKU, não
        data = _product_data(db, src)
        data["sku"] = ""
        data["policies"] = [{**r, "location_id": None, "location_label": ""} for r in data["policies"]]
        return _form(request, db, None, data, {}, copy_of=src.sku)
    return _form(request, db, None, {"policies": []}, {})


@router.post("/new")
def create_product(request: Request, form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    errors, data = _validate(db, form, None)
    if errors:
        return _form(request, db, None, data, errors, 422)
    bad, key = _range_check(db, None, data, data["policies"])
    if bad and f_str(form, "confirm_range") != key:  # endereço padrão fora da faixa: pergunta antes de gravar
        return _form(request, db, None, data, errors, range_confirm={"bad": bad, "key": key})
    rows = data.pop("policies")
    prod = Product(**data)
    db.add(prod)
    db.flush()
    refresh_occupancy(db, _save_policies(db, prod, rows))
    sync_default_locations(db, [prod.id])
    db.commit()
    if bad:
        return redirect(f"/products/{prod.id}", _("Produto {sku} criado.", sku=prod.sku) + " " + _range_note(prod.sku, bad),
                        "warning")
    return redirect(f"/products/{prod.id}", _("Produto {sku} criado.", sku=prod.sku))


@router.get("/{product_id}")
def product_detail(product_id: int, request: Request, db: Session = Depends(get_db)):
    from services.demand import branches_with

    prod = db.get(Product, product_id)
    if not prod:
        return redirect("/products", _("Produto não encontrado."), "danger")
    stock = list(db.scalars(
        select(StockItem).join(StorageLocation)
        .options(joinedload(StockItem.location).joinedload(StorageLocation.branch),
                 joinedload(StockItem.location).joinedload(StorageLocation.warehouse))
        .where(StockItem.product_id == product_id)
        .order_by(StorageLocation.branch_id, StorageLocation.warehouse_id, StorageLocation.address)
    ))
    total = sum((s.quantity for s in stock), Decimal("0"))
    from models import StockPolicy

    policies = list(db.scalars(select(StockPolicy).where(StockPolicy.product_id == product_id)
                               .options(joinedload(StockPolicy.branch),
                                        joinedload(StockPolicy.default_location).joinedload(StorageLocation.warehouse))))
    policies.sort(key=lambda p: p.branch.code)
    from services.packaging import inherited

    return render(request, "products/detail.html", product=prod, stock=stock, total=total, policies=policies,
                  demand_branches=branches_with(db, prod.sku), heirs=inherited(prod))


@router.get("/{product_id}/edit")
def edit_product(product_id: int, request: Request, db: Session = Depends(get_db)):
    prod = db.get(Product, product_id)
    if not prod:
        return redirect("/products", _("Produto não encontrado."), "danger")
    return _form(request, db, prod, _product_data(db, prod), {})


@router.post("/{product_id}/edit")
def update_product(product_id: int, request: Request, form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    prod = db.get(Product, product_id)
    if not prod:
        return redirect("/products", _("Produto não encontrado."), "danger")
    errors, data = _validate(db, form, product_id)
    if errors:
        return _form(request, db, prod, data, errors, 422)
    bad, key = _range_check(db, prod, data, data["policies"])
    if bad and f_str(form, "confirm_range") != key:  # endereço padrão fora da faixa: pergunta antes de gravar
        return _form(request, db, prod, data, errors, range_confirm={"bad": bad, "key": key})
    pack_notes_range = [_range_note(prod.sku, bad)] if bad else []
    rows = data.pop("policies")
    dims_before = tuple(getattr(prod, k) for k in WALK_KEYS)
    for k, v in data.items():
        setattr(prod, k, v)
    db.flush()
    pack_notes: list[str] = []
    if tuple(getattr(prod, k) for k in WALK_KEYS) != dims_before:  # medidas novas: embalagens e conteúdo das bins
        from services.packaging import refill_missing

        pack_notes = refill_missing(db, [prod.id])[0]
        _refresh_products(db, [prod.id])
    refresh_occupancy(db, _save_policies(db, prod, rows))
    if sync_default_locations(db, [prod.id]):
        db.commit()
        return redirect(f"/products/{prod.id}", " ".join([_("Produto {sku} atualizado. Em filial(is) onde ele tem saldo, o endereço padrão é o endereço onde o produto está (o de maior saldo, se o escolhido não tinha saldo).", sku=prod.sku)] + pack_notes + pack_notes_range), "warning")
    db.commit()
    return redirect(f"/products/{prod.id}", " ".join([_("Produto {sku} atualizado.", sku=prod.sku)] + pack_notes + pack_notes_range),
                    "warning" if pack_notes_range else "success")


@router.post("/{product_id}/delete")
def delete_product(product_id: int, db: Session = Depends(get_db)):
    prod = db.get(Product, product_id)
    if not prod:
        return redirect("/products", _("Produto não encontrado."), "danger")
    from models import StockPolicy
    from services.branch_scope import used_elsewhere

    if used_elsewhere(db, [product_id]):
        return redirect("/products", _("O produto {sku} tem saldo ou política em filial que você não acessa: só quem "
                                       "acessa todas as filiais pode excluí-lo.", sku=prod.sku), "warning")
    location_ids = list(db.scalars(select(StockItem.location_id).where(StockItem.product_id == product_id)))
    location_ids += list(db.scalars(select(StockPolicy.default_location_id).where(StockPolicy.product_id == product_id)))
    sku = prod.sku
    db.delete(prod)  # cascata: StockItems
    db.flush()
    refresh_occupancy(db, location_ids)
    db.commit()
    return redirect("/products", _("Produto {sku} excluído (saldos removidos).", sku=sku))
