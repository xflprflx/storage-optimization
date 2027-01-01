"""CRUD de Locais de Armazenamento (endereços) + Geração em Lote."""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, Request
from sqlalchemy import and_, case, delete, exists, func, or_, select, union
from sqlalchemy.orm import Session, joinedload
from starlette.datastructures import FormData

from database import get_db
from models import (
    BinType,
    Branch,
    LocationBin,
    Product,
    ShelfLevel,
    StockItem,
    StockPolicy,
    StorageLocation,
    Warehouse,
    branch_warehouse,
)
from routers.common import (
    FormErrors,
    apply_sort,
    f_bool,
    f_dec,
    f_int,
    f_str,
    form_data,
    paginate,
    redirect,
    render,
    sku_name_fields,
    text_search,
    to_int,
)
from services.file_reader import parse_decimal
from services.addressing import build_address, check_location_conflict, join_parts, normalize_code
from services.batch_generator import (
    LEVEL_LABELS,
    LEVELS,
    MAX_COMBINATIONS,
    SHORT_LABELS,
    BatchException,
    BatchRequest,
    LevelRule,
    RangeType,
    run_batch,
)
from services.material_service import branch_material, product_conditions
from services.bin_repeats import problem as bin_problem, repeated_ids
from services.bin_service import BULK_MODES, bulk_assign, capacity_of, parse_bin_rows, set_location_bins, validate_types
from services.level_service import (
    capacity_warnings,
    bay_levels,
    bays_of_locations,
    fit_structure,
    spill_message,
    spill_overflow,
    structure_message,
    ensure_level,
    drop_unused_levels,
    level_key_of,
    location_level_options,
    usage_for,
    validate_bin_levels,
)
from services.stock_service import has_items_expr, location_has_items, refresh_occupancy
from services.structure_service import MAX_PALLETS, bay_form, layers_error, same_value, save_bay_form
from services.i18n import N_, _

router = APIRouter(prefix="/locations", tags=[N_("Endereços")])


def _lookups(db: Session) -> dict:
    branches = list(db.scalars(select(Branch).order_by(Branch.code)))
    warehouses = list(db.scalars(select(Warehouse).order_by(Warehouse.code)))
    links = db.execute(select(branch_warehouse.c.branch_id, branch_warehouse.c.warehouse_id)).all()
    wh_branches: dict[int, list[int]] = {}
    for b, w in links:
        wh_branches.setdefault(w, []).append(b)
    bin_types = list(db.scalars(select(BinType).order_by(BinType.code)))
    from models import StructureType
    from services.site_planner import is_floor

    structures = list(db.scalars(select(StructureType).order_by(StructureType.code)))
    return {"branches": branches, "warehouses": warehouses, "wh_branches": wh_branches, "bin_types": bin_types,
            "structures": structures, "max_pallets": MAX_PALLETS,
            "floor_structs": {st.id for st in structures if is_floor(st.kind)}}


def _parse_bay_form(db: Session, form: FormData, errors: FormErrors, bay: str, cur: Optional[dict] = None) -> Optional[dict]:
    """Modelo de estrutura e paletes da estante no cadastro do endereço. None = o formulário não trouxe o campo.
    `cur` = como a estante está: sem mudança, a altura das camadas não é conferida de novo."""
    from models import StructureType
    from services.site_planner import is_floor

    if "structure_type_id" not in form:
        return None
    out = {"structure_type_id": f_int(form, "structure_type_id"), "pallets_wide": 1, "pallet_layers": None, "layer_cm": None}
    if not out["structure_type_id"]:
        return out
    st = db.get(StructureType, out["structure_type_id"])
    if st is None:
        errors.add("structure_type_id", _("Escolha o modelo de estrutura."))
        return out
    if not bay:
        errors.add("structure_type_id", _("O modelo de estrutura vale para a estante: informe a Estante."))
    if not is_floor(st.kind):
        return out
    for key, label in (("pallets_wide", _("Paletes lado a lado")), ("pallet_layers", _("Camadas empilhadas"))):
        raw = f_str(form, key)
        val = to_int(raw)
        if raw and (val is None or not 1 <= val <= MAX_PALLETS):
            errors.add(key, _("{label}: informe um número de 1 a {max}.", label=label, max=MAX_PALLETS))
        out[key] = val or (1 if key == "pallets_wide" else st.levels)
    h = f_dec(form, "layer_cm", errors, _("Altura de cada camada"))
    if h is not None and h == 0:
        errors.add("layer_cm", _("{label}: deve ser maior que zero.", label=_("Altura de cada camada")))
    out["layer_cm"] = float(h) if h else None
    if cur is not None and all(same_value(out[k], cur[k]) for k in ("structure_type_id", "pallet_layers", "layer_cm")):
        return out
    err = "" if errors.get("pallet_layers") else layers_error(st, out["pallet_layers"], out["layer_cm"])
    if err:
        errors.add("layer_cm", err)
    return out


def _apply_bay_form(db: Session, loc, new: Optional[dict], cur: dict) -> str:
    """Grava o modelo e os paletes da estante do endereço; devolve o texto para a mensagem."""
    if new is None or not loc.bay:
        return ""
    bk = (loc.branch_id, loc.warehouse_id, loc.aisle, loc.bay)
    res = save_bay_form(db, bk, cur, new)
    if res is None:
        return ""
    name = join_parts(bk[2:])
    if "removed" in res:
        return " " + _("Modelo de estrutura removido da estante {bay}.", bay=name)
    from models import StructureType

    st = db.get(StructureType, new["structure_type_id"])
    msg = " " + _("Modelo {code} aplicado à estante {bay} ({levels} nível(is)).", code=st.code, bay=name, levels=res["levels"])
    if res["extra_levels"]:
        msg += " " + _("Atenção: {n} nível(is) além dos do modelo ficaram, por terem endereços ou bins.", n=res["extra_levels"])
    for extra in (structure_message(res["fit"]), spill_message(db, res["spill"])):
        if extra:
            msg += " " + extra
    return msg


def _affected_levels(db: Session, loc, bin_items) -> set:
    """Níveis físicos tocados pelas bins de um endereço (o próprio + os extras usados)."""
    keys = set()
    own = level_key_of(loc)
    if own:
        keys.add(own)
    extra_ids = {it[2] for it in bin_items if len(it) > 2 and it[2]}
    if extra_ids:
        for sl in db.scalars(select(ShelfLevel).where(ShelfLevel.id.in_(extra_ids))):
            keys.add((sl.branch_id, sl.warehouse_id, sl.aisle, sl.bay, sl.level))
    return keys


def _with_capacity_warnings(db: Session, msg: str, keys) -> tuple[str, str]:
    codes = dict(db.execute(select(BinType.id, BinType.code)).all())
    keys = set(keys)
    bays = {k[:4] for k in keys}
    spilled = spill_message(db, spill_overflow(db, bays))
    if spilled:
        db.commit()
        msg += " " + spilled
        for bk in bays:
            keys |= {lv["key"] for lv in bay_levels(db, *bk)}
    adj = structure_message(fit_structure(db, keys))
    if adj:
        db.commit()
        msg += " " + adj
    warns = capacity_warnings(db, keys, codes)
    if warns:
        return msg + _(" ATENÇÃO: ") + " ".join(warns), "warning"
    return msg, "success"


def _level_context(db: Session, loc) -> dict:
    """Opções de nível extra (mesma estante) e uso atual dos níveis para o formulário do endereço."""
    options = location_level_options(db, loc)
    # Nível precisa existir na tabela para ser escolhido: cria os que só existem via endereços
    for opt in options:
        if opt["shelf_level_id"] is None:
            opt["shelf_level_id"] = ensure_level(db, opt["key"]).id
    db.commit()
    keys = [o["key"] for o in options]
    own = level_key_of(loc)
    if own:
        keys.append(own)
    usage = usage_for(db, keys)
    codes = dict(db.execute(select(BinType.id, BinType.code)).all())

    def describe(k):
        u = usage.get(k)
        if not u or not u.has_capacity:
            return _("sem capacidade cadastrada")
        caps = " ou ".join(f"{m}× {codes.get(t, t)}" for t, m in u.capacity.items())
        f = u.fraction
        return f"cabem {caps} · uso {'?' if f is None else f'{f * 100:.0f}%'}"

    for o in options:
        o["info"] = describe(o["key"])
    generic = _("§Sem nível — preenche a estante de baixo para cima") if loc.bay and (loc.is_generic or not loc.level) else None
    return {"level_options": options, "own_level_info": generic or (describe(own) if own else None)}


def _has_positive_stock(db: Session, location_id: int) -> bool:
    return bool(db.scalar(select(exists().where(StockItem.location_id == location_id, StockItem.quantity > Decimal("0")))))


def _validate(db: Session, form: FormData, location_id: int | None):
    errors = FormErrors()
    data = {
        "branch_id": f_int(form, "branch_id"),
        "warehouse_id": f_int(form, "warehouse_id"),
        "aisle": normalize_code(f_str(form, "aisle")),
        "bay": normalize_code(f_str(form, "bay")),
        "level": normalize_code(f_str(form, "level")),
        "position": normalize_code(f_str(form, "position")),
        "compartment": normalize_code(f_str(form, "compartment")),
        "is_generic": f_bool(form, "is_generic"),
    }
    if not data["branch_id"] or not db.get(Branch, data["branch_id"]):
        errors.add("branch_id", _("Filial é obrigatória."))
    if data["warehouse_id"]:
        if not db.get(Warehouse, data["warehouse_id"]):
            errors.add("warehouse_id", _("Armazém inválido."))
        elif data["branch_id"] and not db.scalar(
            select(exists().where(branch_warehouse.c.branch_id == data["branch_id"],
                                  branch_warehouse.c.warehouse_id == data["warehouse_id"]))
        ):
            errors.add("warehouse_id", _("Este armazém não está vinculado à filial selecionada."))
    if not data["aisle"]:
        errors.add("aisle", _("Corredor é obrigatório."))
    # Hierarquia estrita: um nível só pode ser preenchido se o anterior estiver preenchido.
    chain = ["aisle", "bay", "level", "position", "compartment"]
    for prev, cur in zip(chain, chain[1:]):
        if data[cur] and not data[prev]:
            errors.add(cur, f"{LEVEL_LABELS[cur]} exige {LEVEL_LABELS[prev]} preenchido (hierarquia estrita).")
    for k in chain:
        if len(data[k]) > 20:
            errors.add(k, _("Máximo de 20 caracteres."))
    bin_items, bin_err = parse_bin_rows(form.getlist("bin_type_id"), form.getlist("bin_qty"), form.getlist("bin_level"))
    bin_err = bin_err or validate_types(db, [t for t, _x, _x in bin_items])
    if not bin_err:
        bin_err, bin_items = validate_bin_levels(db, data, bin_items)
    if bin_err:
        errors.add("bins", bin_err)
    elif repeated := bin_problem(db, build_address(*(data[k] for k in chain)), bin_items, location_id):
        errors.add("bins", repeated)
    data["bins"] = bin_items
    data["bay_form"] = _parse_bay_form(db, form, errors, data["bay"],
                                       bay_form(db, data["branch_id"], data["warehouse_id"], data["aisle"], data["bay"]))
    if not errors:
        seg = (data["aisle"], data["bay"], data["level"], data["position"], data["compartment"])
        old = db.get(StorageLocation, location_id) if location_id else None
        same = old is not None and old.branch_id == data["branch_id"] and old.warehouse_id == data["warehouse_id"] and \
            tuple(getattr(old, k) or "" for k in ("aisle", "bay", "level", "position", "compartment")) == seg
        # mesmo código: só confere a duplicidade (um genérico e os sub-endereços dele, criados juntos pela
        # importação com a opção, continuam editáveis)
        conflict = check_location_conflict(db, data["branch_id"], data["warehouse_id"], seg, exclude_id=location_id,
                                           hierarchy=not same)
        if conflict:
            errors.add("__all__", conflict)
    return errors, data


FILTER_KEYS = ("branch_id", "warehouse_id", "q", "sku", "material", "pack", "occupied", "bin_type_id")


def location_contents(db: Session, ids: list[int]) -> dict[int, list[dict]]:
    """Itens atrelados a cada endereço: saldo (qualquer quantidade) e endereço padrão do produto."""
    merged: dict[tuple[int, int], dict] = {}

    def item(lid, pid, psku, pname, pmat=""):
        return merged.setdefault((lid, pid), {"id": pid, "sku": psku, "name": pname, "material": pmat or "",
                                              "quantity": None, "tags": set()})

    for r in db.execute(
        select(StockItem.location_id, Product.id, Product.sku, Product.name, branch_material(StorageLocation.branch_id),
               StockItem.quantity)
        .join(Product, Product.id == StockItem.product_id)
        .join(StorageLocation, StorageLocation.id == StockItem.location_id).where(StockItem.location_id.in_(ids))
    ):
        item(r[0], r[1], r[2], r[3], r[4])["quantity"] = r[5]
    for r in db.execute(select(StockPolicy.default_location_id, Product.id, Product.sku, Product.name,
                               branch_material(StockPolicy.branch_id))
                        .join(Product, Product.id == StockPolicy.product_id)
                        .where(StockPolicy.default_location_id.in_(ids))):
        item(*r)["tags"].add(_("padrão"))
    out: dict[int, list[dict]] = {}
    for (lid, _x), it in sorted(merged.items(), key=lambda kv: (kv[0][0], kv[1]["sku"])):
        out.setdefault(lid, []).append(it)
    return out


def linked_location_ids(sku_query: str = "", material: str = "", pack: str = "", product=None):
    """Subconsulta com os endereços ligados (saldo ou endereço padrão) a produtos que correspondem
    à busca por SKU/nome (vírgula = qualquer um deles), ao tipo de material, ao tipo de embalagem e/ou à condição
    `product` sobre Product (as curvas ABC e PQR do escopo)."""
    via_stock = text_search(
        select(StockItem.location_id.label("lid")).join(Product, Product.id == StockItem.product_id),
        sku_query, Product.sku, Product.name, fields=sku_name_fields(Product), comma=True)
    via_default = text_search(
        select(StockPolicy.default_location_id.label("lid")).join(Product, Product.id == StockPolicy.product_id)
        .where(StockPolicy.default_location_id.is_not(None)),
        sku_query, Product.sku, Product.name, fields=sku_name_fields(Product), comma=True)
    if material or pack:  # o tipo de material é o da filial do endereço
        via_stock = (via_stock.join(StorageLocation, StorageLocation.id == StockItem.location_id)
                     .where(*product_conditions(material, pack, StorageLocation.branch_id)))
        via_default = via_default.where(*product_conditions(material, pack, StockPolicy.branch_id))
    if product is not None:
        via_stock, via_default = via_stock.where(product), via_default.where(product)
    return union(via_stock, via_default)


def _apply_filters(stmt, f: dict, product=None):
    """Filtros da lista de endereços (reutilizados pela atribuição em massa 'todos os filtrados'). `product`: condição a mais
    sobre os produtos do endereço."""
    L = StorageLocation
    bid = to_int(f.get("branch_id"))
    if bid:
        stmt = stmt.where(L.branch_id == bid)
    wh = f.get("warehouse_id") or ""
    if wh == "none":
        stmt = stmt.where(L.warehouse_id.is_(None))
    elif to_int(wh):
        stmt = stmt.where(L.warehouse_id == to_int(wh))
    stmt = text_search(stmt, f.get("q") or "", L.address, address_columns=(L.address,))
    sku = (f.get("sku") or "").strip()
    material = (f.get("material") or "").strip()
    pack = (f.get("pack") or "").strip()
    if sku or material or pack or product is not None:
        # Endereços ligados a um produto que corresponda (SKU/nome, material, embalagem): saldo ou endereço padrão
        stmt = stmt.where(L.id.in_(linked_location_ids(sku, material, pack, product)))
    occ = f.get("occupied") or ""
    if occ == "1":
        stmt = stmt.where(L.is_occupied.is_(True))
    elif occ == "0":
        stmt = stmt.where(L.is_occupied.is_(False))
    bt = f.get("bin_type_id") or ""
    if bt == "none":
        stmt = stmt.where(~exists().where(LocationBin.location_id == L.id))
    elif bt == "any":
        stmt = stmt.where(exists().where(LocationBin.location_id == L.id))
    elif bt == "repeated":  # mais de um compartimento no mesmo endereço (services/bin_repeats)
        stmt = stmt.where(L.id.in_(repeated_ids()))
    elif to_int(bt):
        stmt = stmt.where(exists().where(LocationBin.location_id == L.id, LocationBin.bin_type_id == to_int(bt)))
    return stmt


@router.get("")
def list_locations(
    request: Request,
    branch_id: str = "",
    warehouse_id: str = "",
    q: str = "",
    sku: str = "",
    material: str = "",
    pack: str = "",
    occupied: str = "",
    bin_type_id: str = "",
    sort: str = "",
    dir: str = "",
    page: int = 1,
    per_page: int = 100,
    db: Session = Depends(get_db),
):
    L = StorageLocation
    stmt = (
        select(L)
        .join(Branch, Branch.id == L.branch_id)
        .outerjoin(Warehouse, Warehouse.id == L.warehouse_id)
        .options(joinedload(L.branch), joinedload(L.warehouse))
    )
    has_qty = and_(StockItem.location_id == L.id, StockItem.quantity != Decimal("0"))
    sku_count = select(func.count()).select_from(StockItem).where(has_qty).correlate(L).scalar_subquery()
    first_stock_sku = (select(func.min(Product.sku)).select_from(StockItem)
                       .join(Product, Product.id == StockItem.product_id)
                       .where(StockItem.location_id == L.id).correlate(L).scalar_subquery())
    first_default_sku = (select(func.min(Product.sku)).select_from(StockPolicy)
                         .join(Product, Product.id == StockPolicy.product_id)
                         .where(StockPolicy.default_location_id == L.id).correlate(L).scalar_subquery())

    def first_of(a, b):  # o menor dos dois, ignorando nulo (min(a, b) só existe no SQLite; least, só no Postgres)
        return case((or_(b.is_(None), a <= b), a), else_=b)

    first_sku = first_of(first_stock_sku, first_default_sku)
    total_qty = select(func.sum(StockItem.quantity)).where(has_qty).correlate(L).scalar_subquery()
    mat_stock = (select(func.min(func.nullif(branch_material(L.branch_id), ""))).select_from(StockItem)
                 .join(Product, Product.id == StockItem.product_id)
                 .where(StockItem.location_id == L.id).correlate(L).scalar_subquery())
    mat_default = (select(func.min(func.nullif(branch_material(L.branch_id), ""))).select_from(StockPolicy)
                   .join(Product, Product.id == StockPolicy.product_id)
                   .where(StockPolicy.default_location_id == L.id).correlate(L).scalar_subquery())
    first_material = first_of(mat_stock, mat_default)
    first_bin = (select(func.min(BinType.code)).select_from(LocationBin)
                 .join(BinType, BinType.id == LocationBin.bin_type_id)
                 .where(LocationBin.location_id == L.id).correlate(L).scalar_subquery())
    bin_total = (select(func.sum(LocationBin.quantity)).where(LocationBin.location_id == L.id)
                 .correlate(L).scalar_subquery())
    physical = (L.aisle, L.bay, L.level, L.position, L.compartment)
    filters = {"branch_id": branch_id, "warehouse_id": warehouse_id, "q": q, "sku": sku, "material": material,
               "pack": pack, "occupied": occupied, "bin_type_id": bin_type_id}
    stmt = _apply_filters(stmt, filters)
    stmt, srt = apply_sort(stmt, sort, dir, {
        "branch": (Branch.code, Warehouse.code, *physical),
        "warehouse": (Warehouse.code, Branch.code, *physical),
        "address": (*physical, Branch.code, Warehouse.code),
        "aisle": L.aisle, "bay": L.bay, "level": L.level, "position": L.position, "compartment": L.compartment,
        "occupied": L.is_occupied,
        "bins": (first_bin, bin_total),
        "sku": (first_sku, sku_count),
        "material": (first_material, first_sku),
        "quantity": total_qty,
    }, default="branch", tiebreak=L.id)
    per_page = min(max(per_page, 10), 500)
    pg = paginate(db, stmt, page, per_page)

    # SKUs/quantidades e bins de cada endereço da página (uma consulta cada, para a página inteira)
    ids = [l.id for l in pg.items]
    contents: dict[int, list] = {}
    bins: dict[int, list[LocationBin]] = {}
    if ids:
        contents = location_contents(db, ids)
        for lb in db.scalars(
            select(LocationBin).join(BinType, BinType.id == LocationBin.bin_type_id)
            .options(joinedload(LocationBin.bin_type), joinedload(LocationBin.shelf_level))
            .where(LocationBin.location_id.in_(ids)).order_by(LocationBin.location_id, BinType.code)
        ):
            bins.setdefault(lb.location_id, []).append(lb)
    totals = {lid: sum((r["quantity"] or Decimal("0") for r in items), Decimal("0")) for lid, items in contents.items()}
    capacities = {lid: capacity_of(items) for lid, items in bins.items()}
    total_filtered = pg.total
    return render(request, "locations/list.html", page=pg, q=q, sku=sku, material=material, pack=pack, branch_id=to_int(branch_id),
                  warehouse_id=warehouse_id, occupied=occupied, bin_type_id=bin_type_id, per_page=per_page,
                  contents=contents, totals=totals, bins=bins, capacities=capacities, sort=srt,
                  filters=filters, total_filtered=total_filtered, bulk_modes=BULK_MODES, **_lookups(db))


@router.post("/bins")
def assign_bins(form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    """Atribuição de bins em massa: endereços selecionados ou todos os que atendem aos filtros."""
    back = f_str(form, "back") or "/locations"
    if not back.startswith("/locations"):
        back = "/locations"
    scope = f_str(form, "scope") or "selected"
    mode = f_str(form, "mode") or "add"
    bin_type_id = f_int(form, "bin_type_id")
    qty = f_int(form, "bin_qty") or 1
    if scope == "filtered":
        filters = {k: f_str(form, f"f_{k}") for k in FILTER_KEYS}
        ids = list(db.scalars(_apply_filters(select(StorageLocation.id), filters)))
    else:
        ids = [i for i in (to_int(v) for v in form.getlist("ids")) if i]
    if not ids:
        return redirect(back, _("Nenhum endereço selecionado."), "warning")
    if mode != "clear":
        err = validate_types(db, [bin_type_id] if bin_type_id else [])
        if err or not bin_type_id:
            return redirect(back, err or _("Selecione o tipo de bin."), "danger")
    try:
        res = bulk_assign(db, ids, mode, bin_type_id, qty)
        db.flush()
        spilled = spill_message(db, spill_overflow(db, bays_of_locations(db, ids)))
        adj = (spilled + " " + structure_message(fit_structure(db))).strip()
        db.commit()
    except ValueError as exc:
        db.rollback()
        return redirect(back, str(exc), "danger")
    bt = db.get(BinType, bin_type_id) if bin_type_id else None
    label = bt.code if bt else ""
    msgs = {
        "add": _("{qty} bin(s) {label} adicionada(s) a {locations} endereço(s).", qty=qty, label=label, locations=res.locations),
        "set": _("{locations} endereço(s) agora com {qty} bin(s) {label}.", locations=res.locations, qty=qty, label=label),
        "replace": _("{locations} endereço(s) agora somente com {qty} bin(s) {label}.", locations=res.locations, qty=qty, label=label),
        "remove": _("Tipo {label} removido de {rows_removed} endereço(s).", label=label, rows_removed=res.rows_removed),
        "clear": _("Bins removidas de {locations} endereço(s).", locations=res.locations),
    }
    return redirect(back, (msgs[mode] + " " + adj).strip())


@router.post("/structure")
def assign_structure(form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    """Modelo de estrutura (e paletes) nas estantes dos endereços selecionados ou de todos os do filtro."""
    from models import StructureType
    from services.structure_service import apply_structure, remove_structure

    back = f_str(form, "back") or "/locations"
    if not back.startswith("/locations"):
        back = "/locations"
    if f_str(form, "st_scope") == "filtered":
        filters = {k: f_str(form, f"f_{k}") for k in FILTER_KEYS}
        ids = list(db.scalars(_apply_filters(select(StorageLocation.id), filters)))
    else:
        ids = [i for i in (to_int(v) for v in form.getlist("ids")) if i]
    if not ids:
        return redirect(back, _("Nenhum endereço selecionado."), "warning")
    L, found = StorageLocation, set()
    for i in range(0, len(ids), 900):  # inclusive os endereços sem nível
        found |= {tuple(r) for r in db.execute(select(L.branch_id, L.warehouse_id, L.aisle, L.bay)
                                               .where(L.id.in_(ids[i:i + 900]), L.bay != "").distinct())}
    bays = sorted(found, key=lambda b: (b[0], b[1] or 0, b[2], b[3]))
    if not bays:
        return redirect(back, _("Os endereços escolhidos não têm Estante: o modelo de estrutura vale para a estante."), "warning")
    sid = f_str(form, "structure_type_id")
    if sid == "remove":
        n = remove_structure(db, bays)
        db.commit()
        return redirect(back, _("Modelo removido de {n} estante(s). Vão e capacidades dos níveis foram mantidos (as capacidades passam a ser limites manuais).", n=n))
    errors = FormErrors()
    new = _parse_bay_form(db, form, errors, "*")
    if errors or not new or not new["structure_type_id"]:
        return redirect(back, " ".join(errors.values()) or _("Escolha o modelo de estrutura."), "danger")
    st = db.get(StructureType, new["structure_type_id"])
    # campos de paletes em branco: cada estante fica com a quantidade que já tem
    keep_wide, keep_layers = not f_str(form, "pallets_wide"), not f_str(form, "pallet_layers")
    alpha = {bk for bk in bays if not all(str(lv["level"]).isdigit() for lv in bay_levels(db, *bk))}
    total = {"levels": 0, "extra_levels": 0, "fit": [], "spill": []}
    for group, create in (([b for b in bays if b not in alpha], True), (sorted(alpha, key=str), False)):
        if group:
            s = apply_structure(db, group, st, create_levels=create, wide=None if keep_wide else new["pallets_wide"],
                                layers="keep" if keep_layers else new["pallet_layers"])
            for k in total:
                total[k] += s[k]
    msg = _("Modelo {code} aplicado a {len} estante(s).", code=st.code, len=len(bays))
    if total["extra_levels"]:
        msg += " " + _("Atenção: {n} nível(is) além dos do modelo ficaram, por terem endereços ou bins.", n=total["extra_levels"])
    for extra in (structure_message(total["fit"]), spill_message(db, total["spill"])):
        if extra:
            msg += " " + extra
    db.commit()
    return redirect(back, msg, "warning" if total["extra_levels"] or total["spill"] else "success")


@router.get("/new")
def new_location(request: Request, copy: int = 0, db: Session = Depends(get_db)):
    src = db.get(StorageLocation, copy) if copy else None
    if src is not None:  # Duplicar: escopo, código e bins (no nível do endereço novo); o saldo não vem
        data = {k: getattr(src, k) for k in ("branch_id", "warehouse_id", "aisle", "bay", "level", "position",
                                             "compartment", "is_generic")}
        data["bins"] = [(lb.bin_type_id, lb.quantity, None) for lb in src.bins]
        data["bay_form"] = bay_form(db, src.branch_id, src.warehouse_id, src.aisle, src.bay)
        return render(request, "locations/form.html", location=None, data=data, errors={}, level_options=[],
                      copy_of=src.address, **_lookups(db))
    return render(request, "locations/form.html", location=None, data={"bins": []}, errors={}, level_options=[],
                  **_lookups(db))


@router.post("/new")
def create_location(request: Request, form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    errors, data = _validate(db, form, None)
    if errors:
        return render(request, "locations/form.html", status_code=422, location=None, data=data, errors=errors,
                      level_options=[], **_lookups(db))
    bin_items, new_bay = data.pop("bins"), data.pop("bay_form")
    loc = StorageLocation(**data, address=build_address(data["aisle"], data["bay"], data["level"], data["position"], data["compartment"]))
    db.add(loc)
    db.flush()
    set_location_bins(db, loc.id, bin_items)
    if new_bay is not None and new_bay["structure_type_id"]:  # vazio num endereço novo: a estante fica como está
        extra = _apply_bay_form(db, loc, new_bay, bay_form(db, loc.branch_id, loc.warehouse_id, loc.aisle, loc.bay))
    else:
        extra = ""
    db.commit()
    msg, lvl = _with_capacity_warnings(db, _("Endereço {address} criado.", address=loc.address) + extra, _affected_levels(db, loc, bin_items))
    if f_bool(form, "add_another"):
        return redirect("/locations/new", msg, lvl)
    return redirect("/locations", msg, lvl)


@router.get("/batch")
def batch_form(request: Request, db: Session = Depends(get_db)):
    defaults = {
        "aisle": {"type": "ALPHABETIC", "start": "A", "end": "C", "value": ""},
        "bay": {"type": "NUMERIC", "start": "01", "end": "05", "value": ""},
        "level": {"type": "NUMERIC", "start": "01", "end": "04", "value": ""},
        "position": {"type": "NUMERIC", "start": "01", "end": "03", "value": ""},
        "compartment": {"type": "NONE", "start": "", "end": "", "value": ""},
    }
    return render(request, "locations/batch.html", rules=defaults, exceptions=[], data={"bins": []}, result=None, error=None,
                  levels=LEVELS, level_labels=LEVEL_LABELS, short_labels=SHORT_LABELS,
                  max_combinations=MAX_COMBINATIONS, **_lookups(db))


_EXC_RE = re.compile(r"^exc_target_(\d+)$")


def _parse_exceptions(form: FormData) -> tuple[list[dict], list[BatchException], Optional[str]]:
    """Lê as exceções do formulário (campos exc_<campo>_<n>), na ordem em que aparecem na tela."""
    indices = sorted({int(m.group(1)) for k in form.keys() if (m := _EXC_RE.match(k))})
    raw_list: list[dict] = []
    parsed: list[BatchException] = []
    error = None
    for n in indices:
        raw = {
            "target": f_str(form, f"exc_target_{n}"),
            "type": f_str(form, f"exc_type_{n}") or "NUMERIC",
            "start": f_str(form, f"exc_start_{n}"),
            "end": f_str(form, f"exc_end_{n}"),
            "value": f_str(form, f"exc_value_{n}"),
            "padding": f_str(form, f"exc_padding_{n}"),
            "cond": {lvl: f_str(form, f"exc_cond_{lvl}_{n}") for lvl in LEVELS[:-1]},
        }
        raw_list.append(raw)
        if raw["target"] not in LEVELS[1:]:
            error = error or _("Exceção {len}: escolha o nível afetado.", len=len(raw_list))
            continue
        try:
            rt = RangeType(raw["type"])
        except ValueError:
            error = error or _("Exceção {len}: tipo inválido.", len=len(raw_list))
            continue
        parents = LEVELS[: LEVELS.index(raw["target"])]
        conds = {lvl: raw["cond"][lvl] for lvl in parents}
        parsed.append(BatchException(
            target=raw["target"], conditions=conds,
            rule=LevelRule(raw["target"], rt, raw["start"], raw["end"], raw["value"], to_int(raw["padding"])),
        ))
    return raw_list, parsed, error


@router.post("/batch")
def batch_run(request: Request, form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    action = f_str(form, "action") or "preview"
    data = {
        "branch_id": f_int(form, "branch_id"),
        "warehouse_id": f_int(form, "warehouse_id"),
        "replace_unoccupied": f_bool(form, "replace_unoccupied"),
        "structure_type_id": f_int(form, "structure_type_id"),
    }
    rules_raw: dict[str, dict] = {}
    rules: dict[str, LevelRule] = {}
    error = None
    for name in LEVELS:
        r = {
            "type": f_str(form, f"{name}_type") or ("EXACT" if name == "aisle" else "NONE"),
            "start": f_str(form, f"{name}_start"),
            "end": f_str(form, f"{name}_end"),
            "value": f_str(form, f"{name}_value"),
            "padding": f_str(form, f"{name}_padding"),
        }
        rules_raw[name] = r
        try:
            rt = RangeType(r["type"])
        except ValueError:
            error = _("Tipo inválido para {v}.", v=LEVEL_LABELS[name])
            continue
        rules[name] = LevelRule(name, rt, r["start"], r["end"], r["value"], to_int(r["padding"]))

    exceptions_raw, exceptions, exc_error = _parse_exceptions(form)
    error = error or exc_error
    bin_items, bin_err = parse_bin_rows(form.getlist("bin_type_id"), form.getlist("bin_qty"))
    bin_items = [(t, q) for t, q, _x in bin_items]  # na geração em lote as bins ficam no nível do endereço
    error = error or bin_err or validate_types(db, [t for t, _x in bin_items]) or bin_problem(db, "", bin_items)
    data["bins"] = bin_items

    if not error:
        if not data["branch_id"] or not db.get(Branch, data["branch_id"]):
            error = _("Selecione a filial.")
        elif data["warehouse_id"] and not db.scalar(
            select(exists().where(branch_warehouse.c.branch_id == data["branch_id"],
                                  branch_warehouse.c.warehouse_id == data["warehouse_id"]))
        ):
            error = _("O armazém selecionado não está vinculado à filial.")

    result = None
    if not error:
        try:
            req = BatchRequest(data["branch_id"], data["warehouse_id"], rules, data["replace_unoccupied"], exceptions,
                               bin_items)
            result = run_batch(db, req, execute=(action == "execute"))
            # níveis numéricos (1, 2, 3…): as estantes ficam com todos os níveis do modelo; os que o lote não
            # endereçou viram níveis reservados (sem endereço), para ajustar depois no mapa
            lv_vals = result.values_per_level.get("level") or []
            all_levels = bool(lv_vals) and all(str(v).isdigit() for v in lv_vals)
            if action == "execute" and data["structure_type_id"] and result.new_paths:
                # estantes geradas recebem a estrutura: vão dos níveis e capacidade de cada tipo de bin
                from models import StructureType
                from services.structure_service import apply_structure

                st = db.get(StructureType, data["structure_type_id"])
                bays = sorted({(data["branch_id"], data["warehouse_id"], seg[0], seg[1])
                               for seg, _x in result.new_paths if len(seg) >= 2})
                if st is not None and bays:
                    stats = apply_structure(db, bays, st, create_levels=all_levels)
                    result.structure_note = _("Modelo {code} aplicado a {len} estante(s).", code=st.code, len=len(bays))
                    if stats.get("levels_created"):
                        result.structure_note += " " + _("{n} nível(is) do modelo sem endereço ficaram reservados, "
                                                         "para ajustar no mapa do estoque.", n=stats["levels_created"])
                db.commit()
            if action == "execute" and bin_items:
                spill_overflow(db, None)
                fit_structure(db)
                db.commit()
        except ValueError as exc:
            error = str(exc)
        except Exception as exc:  # integridade / falhas inesperadas
            error = _("Falha ao gravar o lote (nenhuma alteração foi aplicada): {exc}", exc=exc)

    preview_url = None
    if result is not None and not result.executed and (result.new_paths or result.conflict_addresses):
        from urllib.parse import urlencode

        from models import StructureType
        from services.layout_service import store_preview

        pv_st = db.get(StructureType, data["structure_type_id"]) if data["structure_type_id"] and all_levels else None
        token = store_preview(data["branch_id"], data["warehouse_id"], result.new_paths, result.removed_ids,
                              result.conflict_addresses, bin_items, levels=pv_st.levels if pv_st is not None else 0)
        q = {"branch_id": data["branch_id"], "warehouse_id": data["warehouse_id"] or "none", "preview": token, "embed": 1}
        # abre no corredor do lote (o primeiro, se forem vários; o filtro do mapa troca de corredor)
        aisles = result.values_per_level.get("aisle") or sorted({seg[0] for seg, _x in result.new_paths})
        if aisles:
            q["aisle"] = aisles[0]
        preview_url = "/layout?" + urlencode(q)
    return render(request, "locations/batch.html", status_code=422 if error else 200, rules=rules_raw, preview_url=preview_url,
                  exceptions=exceptions_raw, data=data, result=result, error=error, action=action, levels=LEVELS,
                  level_labels=LEVEL_LABELS, short_labels=SHORT_LABELS, max_combinations=MAX_COMBINATIONS,
                  **_lookups(db))


@router.post("/recalculate-occupancy")
def recalc_occupancy(db: Session = Depends(get_db)):
    refresh_occupancy(db, None)
    db.commit()
    return redirect("/locations", _("Ocupação de todos os endereços recalculada a partir dos saldos."))


@router.get("/arrange-walk")
def arrange_walk(request: Request, branch_id: str = "", warehouse_id: str = "", q: str = "", sku: str = "",
                 status: str = "pending", balance: str = "with", db: Session = Depends(get_db)):
    """Ajuste do arranjo nas bins: percorrer os endereços e arrumar as bins como o sistema definiu."""
    from routers.products import BALANCES
    from services.arrange_walk import STATUSES, WALK_LIMIT, walk_items

    status = status if status in STATUSES else "pending"
    filters = {"branch_id": branch_id, "warehouse_id": warehouse_id, "q": q, "sku": sku}
    ids = list(db.scalars(_apply_filters(select(StorageLocation.id), filters)))
    balance = balance if balance in BALANCES else "with"
    stocked = None
    if sku.strip():  # com busca de SKU, o saldo que conta é o dele (o endereço pode ter só outros SKUs)
        stocked = set(db.scalars(text_search(
            select(StockItem.location_id).join(Product, Product.id == StockItem.product_id).where(StockItem.quantity > 0),
            sku.strip(), Product.sku, Product.name, fields=sku_name_fields(Product), comma=True)))
    items, total = walk_items(db, ids, status, balance, stocked)
    return render(request, "locations/arrange_walk.html", items=items, total=total, limit=WALK_LIMIT, status=status, balance=balance,
                  branch_id=to_int(branch_id), warehouse_id=warehouse_id, q=q, sku=sku, **_lookups(db))


@router.post("/arrange-walk/set")
async def arrange_walk_set(request: Request, db: Session = Depends(get_db)):
    """{location_id, sig} marca o endereço como arranjado (conteúdo conferido); {location_id, restore: [...]} desfaz."""
    from fastapi.responses import JSONResponse

    from services.arrange_walk import confirm, restore

    try:
        body = await request.json()
        loc = db.get(StorageLocation, int(body.get("location_id")))
    except (ValueError, TypeError):
        loc = None
    if loc is None:
        return JSONResponse({"error": _("Endereço não encontrado.")}, status_code=404)
    if "restore" in body:
        restore(db, loc.id, body.get("restore") or [])
        return {"ok": True}
    prev, err = confirm(db, loc.id, str(body.get("sig") or ""))
    if err:
        return JSONResponse({"error": err}, status_code=409)
    return {"ok": True, "prev": prev}


@router.post("/rearrange")
def rearrange_bins(form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    """Refaz em lote o conteúdo das bins (distribuição dos saldos) com a capacidade atual: nos endereços do filtro
    ou em todos. O conteúdo informado (manual ou de plano aplicado) só é refeito com `informed`."""
    from services import app_settings
    from services.bin_content_service import rearrange_contents

    back = f_str(form, "back") or "/locations"
    if not back.startswith("/locations"):
        back = "/locations"
    if f_str(form, "scope_rearr") == "filtered":
        filters = {k: f_str(form, f"f_{k}") for k in FILTER_KEYS}
        ids = list(db.scalars(_apply_filters(select(StorageLocation.id), filters)))
    else:
        ids = list(db.scalars(select(StorageLocation.id)))
    # rotação, encaixe e excedente: ficam salvos e valem também para os próximos cálculos automáticos do conteúdo
    app_settings.save(db, {"arr_rotation": "any" if f_str(form, "arr_rotation") == "any" else "upright",
                           "arr_combine": f_str(form, "arr_combine") != "0",
                           "arr_overflow": "out" if f_str(form, "arr_overflow") == "out" else "in"})
    res = rearrange_contents(db, ids, include_informed=bool(f_str(form, "informed")))
    db.commit()
    msg = _("Arranjo refeito: {changed} de {total} endereço(s) com bins mudaram.", changed=res["changed"], total=res["total"])
    if res["kept"]:
        msg += " " + _("{kept} endereço(s) com conteúdo informado ficaram como estavam.", kept=res["kept"])
    return redirect(back, msg)


@router.post("/bulk-delete")
def bulk_delete(form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    """Exclui os endereços marcados (ou, com scope_del=filtered, todos os do filtro). Com `cascade`, os ocupados também
    saem, com os saldos (os produtos têm o endereço padrão recalculado); sem, eles são ignorados."""
    from services.stock_service import sync_default_locations

    back = f_str(form, "back") or "/locations"
    if not back.startswith("/locations"):
        back = "/locations"
    if f_str(form, "scope_del") == "filtered":  # (o "scope" do formulário é o da atribuição de bins)
        filters = {k: f_str(form, f"f_{k}") for k in FILTER_KEYS}
        ids = list(db.scalars(_apply_filters(select(StorageLocation.id), filters)))
    else:
        ids = [i for i in (to_int(v) for v in form.getlist("ids")) if i]
    if not ids:
        return redirect(back, _("Nenhum endereço selecionado."), "warning")
    cascade = bool(f_str(form, "cascade"))
    deletable: list[int] = []
    for i in range(0, len(ids), 800):
        ch = ids[i:i + 800]
        q = select(StorageLocation.id).where(StorageLocation.id.in_(ch))
        if not cascade:
            q = q.where(StorageLocation.is_occupied.is_(False), ~has_items_expr(StorageLocation.id, correlate=StorageLocation))
        deletable += list(db.scalars(q))
    lv_msg = ""
    if deletable:
        keys, prods = [], set()
        for i in range(0, len(deletable), 800):
            ch = deletable[i:i + 800]
            keys += [level_key_of(l) for l in db.scalars(select(StorageLocation).where(StorageLocation.id.in_(ch)))]
            prods |= set(db.scalars(select(StockItem.product_id).where(StockItem.location_id.in_(ch))))
            db.execute(delete(StorageLocation).where(StorageLocation.id.in_(ch)))  # saldos e bins: ON DELETE CASCADE
        if f_str(form, "drop_levels"):
            lv_msg = _levels_msg(*drop_unused_levels(db, keys))
        if prods:
            db.flush()
            sync_default_locations(db, sorted(prods))
        db.commit()
    skipped = len(ids) - len(deletable)
    msg = _("{len} endereço(s) excluído(s)", len=len(deletable)) + (" (com os saldos dos ocupados)." if cascade else ".") + lv_msg
    if skipped:
        msg += f" {skipped} ignorado(s) por estarem ocupados (com item atrelado)."
    return redirect(back, msg, "warning" if skipped else "success")


def _levels_msg(dropped: list[str], kept: list[str]) -> str:
    def few(xs):
        return ", ".join(xs[:8]) + ("…" if len(xs) > 8 else "")
    out = _(" {len} posição(ões) física(s) (nível) excluída(s): {few}.", len=len(dropped), few=few(dropped)) if dropped else ""
    if kept:
        out += f" Mantida(s): {few(kept)}."
    return out


@router.get("/{location_id}/edit")
def edit_location(location_id: int, request: Request, db: Session = Depends(get_db)):
    loc = db.get(StorageLocation, location_id)
    if not loc:
        return redirect("/locations", _("Endereço não encontrado."), "danger")
    data = {k: getattr(loc, k) for k in ("branch_id", "warehouse_id", "aisle", "bay", "level", "position", "compartment",
                                         "is_generic")}
    data["bins"] = [(lb.bin_type_id, lb.quantity, lb.shelf_level_id) for lb in loc.bins]
    data["bay_form"] = bay_form(db, loc.branch_id, loc.warehouse_id, loc.aisle, loc.bay)
    items = location_contents(db, [location_id]).get(location_id, [])
    return render(request, "locations/form.html", location=loc, data=data, errors={}, items=items,
                  **_bin_context(db, loc), **_level_context(db, loc), **_lookups(db))


def _bin_context(db: Session, loc, error: str | None = None) -> dict:
    from services.bin_content_service import contents_view

    stock_items = list(db.scalars(select(StockItem).options(joinedload(StockItem.product))
                                  .where(StockItem.location_id == loc.id, StockItem.quantity > 0)))
    from routers.packing import Arranger

    from routers.packing import case_url

    view = contents_view(db, loc.id)
    from services.app_settings import arr_options

    rot, comb, _o = arr_options()
    arranger = Arranger(db, rot, comb)
    tags = [f"{v['type'].code if v['type'] else '?'} #{v['bin'].seq}" + (f" ↳{v['bin'].level}" if v['bin'].level else "") for v in view]
    from services.bin_content_service import location_vaos

    vao = location_vaos(db, [loc.id]).get(loc.id)  # bins abertas em cima: a carga sobe até o vão do nível
    case = case_url(_("endereço {address}", address=loc.address), rot,
                    [("before", v["bin"].type_id, tags[i], [(c.product.sku, c.quantity) for c in v["contents"]])
                     for i, v in enumerate(view)], comb, vao)
    for i, v in enumerate(view):
        items = [(c.product.sku, c.quantity) for c in v["contents"]]
        v["pack"] = arranger.view(v["bin"].type_id, items, f"{loc.address} · {tags[i]}", 60, seq=v["bin"].seq,
                                  vao=vao, branch=loc.branch_id) if items else None
        if v["pack"]:
            v["pack"]["url"] = f"{case}#b-before-{i}"
    in_bins: dict[int, float] = {}
    for v in view:
        for c in v["contents"]:
            in_bins[c.product_id] = in_bins.get(c.product_id, 0) + float(c.quantity)
    loose = [(si.product.sku, float(si.quantity) - in_bins.get(si.product_id, 0)) for si in stock_items
             if float(si.quantity) - in_bins.get(si.product_id, 0) > 1e-9]
    direct = None
    if not view:  # nível direto na estrutura: o espaço do endereço faz o papel da bin
        from services.direct_store import direct_cards

        direct = direct_cards(db, [loc.id], arranger).get(loc.id)
        if direct:
            loose = []  # solto no nível de propósito, não é órfão de bin
    return {"bin_view": view, "stock_items": stock_items, "content_error": error, "loose": loose, "direct_view": direct}


@router.post("/{location_id}/contents")
def save_contents(location_id: int, request: Request, form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    from services.bin_content_service import refresh_contents, set_contents

    loc = db.get(StorageLocation, location_id)
    if not loc:
        return redirect("/locations", _("Endereço não encontrado."), "danger")
    back = f"/locations/{location_id}/edit"
    if form.get("auto"):
        refresh_contents(db, [location_id], force=True)
        db.commit()
        return redirect(back + "#conteudo", _("Conteúdo das bins recalculado automaticamente."))
    rows = []
    for b, p, q in zip(form.getlist("c_bin"), form.getlist("c_product"), form.getlist("c_qty")):
        try:
            t, seq = (int(x) for x in str(b).split(":"))
            qty = parse_decimal(q)
        except ValueError:
            return redirect(back + "#conteudo", _("Linha de conteúdo inválida."), "danger")
        if qty:
            rows.append((t, seq, to_int(p), qty))
    err = set_contents(db, location_id, rows)
    if err:
        db.rollback()
        data = {k: getattr(loc, k) for k in ("branch_id", "warehouse_id", "aisle", "bay", "level", "position", "compartment")}
        data["bins"] = [(lb.bin_type_id, lb.quantity, lb.shelf_level_id) for lb in loc.bins]
        items = location_contents(db, [location_id]).get(location_id, [])
        return render(request, "locations/form.html", status_code=422, location=loc, data=data, errors={}, items=items,
                      **_bin_context(db, loc, err), **_level_context(db, loc), **_lookups(db))
    db.commit()
    return redirect(back + "#conteudo", _("Conteúdo das bins salvo."))


@router.post("/{location_id}/edit")
def update_location(location_id: int, request: Request, form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    loc = db.get(StorageLocation, location_id)
    if not loc:
        return redirect("/locations", _("Endereço não encontrado."), "danger")
    errors, data = _validate(db, form, location_id)
    physical_change = any(data[k] != getattr(loc, k) for k in ("branch_id", "warehouse_id", "aisle", "bay", "level", "position", "compartment"))
    if not errors and physical_change and _has_positive_stock(db, location_id):
        errors.add("__all__", _("Endereço com saldo não pode ter filial/armazém/coordenadas alterados. Transfira o saldo antes."))
    if errors:
        items = location_contents(db, [location_id]).get(location_id, [])
        return render(request, "locations/form.html", status_code=422, location=loc, data=data, errors=errors, items=items,
                      **_bin_context(db, loc), **_level_context(db, loc), **_lookups(db))
    bin_items, new_bay = data.pop("bins"), data.pop("bay_form")
    moved = any(data[k] != getattr(loc, k) for k in ("branch_id", "warehouse_id", "aisle", "bay"))
    for k, v in data.items():
        setattr(loc, k, v)
    loc.address = build_address(loc.aisle, loc.bay, loc.level, loc.position, loc.compartment)
    set_location_bins(db, loc.id, bin_items)
    refresh_occupancy(db, [loc.id])
    extra = ""
    if not (moved and new_bay is not None and not new_bay["structure_type_id"]):  # outra estante, sem modelo: não mexe nela
        extra = _apply_bay_form(db, loc, new_bay, bay_form(db, loc.branch_id, loc.warehouse_id, loc.aisle, loc.bay))
    db.commit()
    msg, lvl = _with_capacity_warnings(db, _("Endereço {address} atualizado.", address=loc.address) + extra, _affected_levels(db, loc, bin_items))
    return redirect("/locations", msg, lvl)


@router.get("/{location_id}/delete")
def delete_location_form(location_id: int, request: Request, back: str = "", db: Session = Depends(get_db)):
    """Excluir um endereço com itens: o que fazer com o saldo e com o endereço padrão de quem está nele."""
    from services.stock_move import location_items

    loc = db.get(StorageLocation, location_id)
    if not loc:
        return redirect("/locations", _("Endereço não encontrado."), "danger")
    back = back if back.startswith("/locations") else "/locations"
    return render(request, "locations/delete.html", location=loc, items=location_items(db, loc.id), back=back)


@router.post("/{location_id}/delete")
def delete_location(location_id: int, form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    """Exclui o endereço. Com itens: `items` = "move" (tudo para `to_id`, inclusive o endereço padrão), "pending"
    (o saldo vai para Saldos sem endereço e os produtos ficam sem endereço padrão) ou "drop" (o saldo é apagado)."""
    from models import UnaddressedStock
    from services.bin_content_service import refresh_contents
    from services.stock_move import location_items, move_location_items
    from services.stock_service import sync_default_locations

    loc = db.get(StorageLocation, location_id)
    back = f_str(form, "back") or "/locations"
    back = back if back.startswith("/locations") and not back.startswith(f"/locations/{location_id}/") else "/locations"
    if not loc:
        return redirect(back, _("Endereço não encontrado."), "danger")
    items = location_items(db, loc.id) if (loc.is_occupied or location_has_items(db, location_id)) else []
    how = f_str(form, "items")
    if items and how not in ("move", "pending", "drop"):
        return redirect(f"/locations/{location_id}/delete?back={back}",
                        _("O endereço {address} tem itens: escolha o que fazer com eles.", address=loc.address), "warning")
    address, key = loc.address, level_key_of(loc)
    pids = [it["product_id"] for it in items]
    extra, dst = "", None
    if items and how == "move":
        dst = db.get(StorageLocation, f_int(form, "to_id") or 0)
        if dst is None or dst.id == loc.id or dst.branch_id != loc.branch_id:
            return redirect(f"/locations/{location_id}/delete?back={back}",
                            _("Escolha um endereço de destino da mesma filial."), "danger")
        n = move_location_items(db, loc, dst)
        extra = " " + _("{n} SKU(s) levado(s) para {address}.", n=n, address=dst.address)
    elif items and how == "pending":
        n = 0
        for si in db.scalars(select(StockItem).where(StockItem.location_id == loc.id, StockItem.quantity > 0)):
            db.add(UnaddressedStock(branch_id=loc.branch_id, warehouse_id=loc.warehouse_id, product_id=si.product_id,
                                    quantity=si.quantity, former_address=loc.address, note=_("endereço excluído")))
            n += 1
        if n:
            extra = " " + _("{n} SKU(s) com saldo ficaram em Saldos sem endereço.", n=n)
    elif items:
        extra = " " + _("Os saldos do endereço foram apagados.")
    db.flush()
    db.execute(delete(StorageLocation).where(StorageLocation.id == location_id))  # saldos: ON DELETE CASCADE
    db.flush()
    lv_msg = _levels_msg(*drop_unused_levels(db, [key])) if f_str(form, "drop_levels") else ""
    if dst is not None:
        refresh_occupancy(db, [dst.id])
        refresh_contents(db, [dst.id])
    if pids:
        sync_default_locations(db, pids)
    db.commit()
    return redirect(back, _("Endereço {address} excluído.", address=address) + extra + lv_msg, "warning" if how == "drop" else "success")