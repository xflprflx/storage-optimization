"""Consulta e ajuste manual de saldos físicos (StockItem)."""
from __future__ import annotations

from decimal import Decimal

from urllib.parse import quote

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload
from starlette.datastructures import FormData

from database import get_db
from models import Branch, Product, StockItem, StorageLocation, Warehouse
from routers.common import (
    FormErrors,
    apply_sort,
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
from services.addressing import normalize_code
from services.material_service import branch_material, branch_materials, product_conditions
from services.bin_content_service import refresh_contents
from services.stock_service import refresh_occupancy, sync_default_locations
from services.i18n import N_, _

router = APIRouter(prefix="/stock", tags=[N_("Estoque")])


def _lookups(db: Session) -> dict:
    return {
        "branches": list(db.scalars(select(Branch).order_by(Branch.code))),
        "warehouses": list(db.scalars(select(Warehouse).order_by(Warehouse.code))),
    }


def filtered_stock(p):
    """select(StockItem) com os filtros da lista de saldos (também usado na exclusão de "todos do filtro")."""
    L = StorageLocation
    base = (
        select(StockItem)
        .join(Product, Product.id == StockItem.product_id)
        .join(L, L.id == StockItem.location_id)
        .join(Branch, Branch.id == L.branch_id)
        .outerjoin(Warehouse, Warehouse.id == L.warehouse_id)
    )
    bid, wid = to_int(p.get("branch_id")), to_int(p.get("warehouse_id"))
    if bid:
        base = base.where(L.branch_id == bid)
    if wid:
        base = base.where(L.warehouse_id == wid)
    base = text_search(base, p.get("sku") or "", Product.sku, Product.name, fields=sku_name_fields(Product))
    base = base.where(*product_conditions(p.get("material") or "", p.get("pack") or "", L.branch_id))
    base = text_search(base, p.get("address") or "", L.address, address_columns=(L.address,))
    only = p.get("only_positive") if p.get("only_positive") is not None else "1"  # 1 = com saldo, 0 = todos, zero = só zerados
    if only == "1":
        base = base.where(StockItem.quantity != Decimal("0"))
    elif only == "zero":
        base = base.where(StockItem.quantity == Decimal("0"))
    return base


@router.get("")
def list_stock(
    request: Request,
    branch_id: str = "",
    warehouse_id: str = "",
    sku: str = "",
    material: str = "",
    pack: str = "",
    address: str = "",
    only_positive: str = "1",
    sort: str = "",
    dir: str = "",
    page: int = 1,
    db: Session = Depends(get_db),
):
    L = StorageLocation
    base = filtered_stock({"branch_id": branch_id, "warehouse_id": warehouse_id, "sku": sku, "material": material,
                           "pack": pack, "address": address, "only_positive": only_positive})
    physical = (L.aisle, L.bay, L.level, L.position, L.compartment)
    stmt = base.options(
        joinedload(StockItem.product),
        joinedload(StockItem.location).joinedload(L.branch),
        joinedload(StockItem.location).joinedload(L.warehouse),
    )
    stmt, srt = apply_sort(stmt, sort, dir, {
        "sku": (Product.sku, *physical), "name": (Product.name, Product.sku),
        "material": (func.nullif(branch_material(L.branch_id), ""), Product.sku, *physical),
        "branch": (Branch.code, Warehouse.code, *physical), "warehouse": (Warehouse.code, Branch.code, *physical),
        "address": (*physical, Product.sku),
        "quantity": StockItem.quantity, "updated": StockItem.updated_at,
    }, default="sku", tiebreak=StockItem.id)
    pg = paginate(db, stmt, page)
    total_qty = db.scalar(base.with_only_columns(func.coalesce(func.sum(StockItem.quantity), Decimal("0"))))
    from models import UnaddressedStock

    n_pending = db.scalar(select(func.count()).select_from(UnaddressedStock)) or 0
    own = branch_materials(db, [s.product_id for s in pg.items])
    materials = {s.id: own.get(s.product_id, {}).get(s.location.branch_id) or s.product.material_type for s in pg.items}
    return render(request, "stock/list.html", page=pg, materials=materials, n_pending=n_pending, branch_id=to_int(branch_id), warehouse_id=to_int(warehouse_id), sku=sku, material=material, pack=pack, address=address,
                  only_positive=only_positive, total_qty=total_qty, sort=srt, **_lookups(db))


# --------------------------------------------------------------------------- #
# Saldos sem endereço (endereço excluído com saldo): endereçar de novo ou descartar
# --------------------------------------------------------------------------- #
@router.get("/pending")
def pending_stock(request: Request, branch_id: str = "", db: Session = Depends(get_db)):
    from models import UnaddressedStock

    stmt = select(UnaddressedStock).options(joinedload(UnaddressedStock.product), joinedload(UnaddressedStock.branch),
                                            joinedload(UnaddressedStock.warehouse)).order_by(UnaddressedStock.created_at.desc())
    if to_int(branch_id):
        stmt = stmt.where(UnaddressedStock.branch_id == to_int(branch_id))
    rows = list(db.scalars(stmt))
    return render(request, "stock/pending.html", rows=rows, branch_id=to_int(branch_id), **_lookups(db))


@router.post("/pending/{pid}/assign")
def pending_assign(pid: int, form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    """Endereça o saldo pendente: soma no saldo do produto no endereço informado (da mesma filial/armazém)."""
    from models import UnaddressedStock

    u = db.get(UnaddressedStock, pid)
    back = "/stock/pending"
    if u is None:
        return redirect(back, _("Saldo pendente não encontrado."), "warning")
    code = normalize_code(f_str(form, "address"))
    try:  # aceita o código com qualquer separador (A-01-02 = A.01.02)
        from services.addressing import build_address, parse_address

        code = build_address(*parse_address(code))
    except ValueError:
        pass
    q = select(StorageLocation).where(StorageLocation.branch_id == u.branch_id, StorageLocation.address == code)
    q = q.where(StorageLocation.warehouse_id.is_(None) if u.warehouse_id is None else StorageLocation.warehouse_id == u.warehouse_id)
    loc = db.scalar(q)
    if loc is None:
        return redirect(back, _("Endereço {a} não encontrado na filial/armazém do saldo.", a=code or "—"), "danger")
    errors = FormErrors()
    qty = f_dec(form, "quantity", errors, N_("Quantidade"))
    if qty is None:
        qty = u.quantity
    if errors or qty <= 0 or qty > u.quantity:
        return redirect(back, _("Quantidade inválida (de 0 a {max}).", max=u.quantity), "danger")
    si = db.scalar(select(StockItem).where(StockItem.product_id == u.product_id, StockItem.location_id == loc.id))
    if si is None:
        db.add(StockItem(product_id=u.product_id, location_id=loc.id, quantity=qty))
    else:
        si.quantity = si.quantity + qty
    sku, u_pid = u.product.sku, u.product_id
    u.quantity = u.quantity - qty
    if u.quantity <= 0:
        db.delete(u)
    db.flush()
    refresh_occupancy(db, [loc.id])
    sync_default_locations(db, [u.product_id])
    refresh_contents(db, [loc.id])
    db.commit()
    msg = _("{q} un. de {sku} endereçada(s) em {a}.", q=qty, sku=sku, a=loc.address)
    from services.climate import range_problems, range_warning

    why = range_problems(db, u_pid, loc.id)
    if why:  # endereçar o pendente não pergunta (é a conferência do recebimento), mas avisa
        return redirect(back, msg + " " + range_warning(sku, loc.address, why), "warning")
    return redirect(back, msg)


@router.post("/pending/{pid}/discard")
def pending_discard(pid: int, db: Session = Depends(get_db)):
    from models import UnaddressedStock

    u = db.get(UnaddressedStock, pid)
    if u is None:
        return redirect("/stock/pending", _("Saldo pendente não encontrado."), "warning")
    msg = _("Saldo pendente de {sku} ({q} un., antes em {a}) descartado.", sku=u.product.sku, q=u.quantity, a=u.former_address)
    db.delete(u)
    db.commit()
    return redirect("/stock/pending", msg, "secondary")


def _safe_back(back: str, default: str = "/stock") -> str:
    return back if back.startswith("/") and not back.startswith("//") else default


@router.get("/move")
def move_form(request: Request, product_id: int = 0, src: int = Query(0, alias="from"), back: str = "",
              db: Session = Depends(get_db)):
    """Mudar um item de endereço: o saldo e/ou o endereço padrão, juntos ou separados."""
    from services.stock_move import places

    prod = db.get(Product, product_id)
    loc = db.get(StorageLocation, src)
    if prod is None or loc is None:
        return redirect(_safe_back(back), _("Item não encontrado."), "danger")
    pl = places(db, prod.id, loc.branch_id)
    return render(request, "stock/move.html", product=prod, loc=loc, places=pl, back=_safe_back(back),
                  here=next((p for p in pl if p["id"] == loc.id), None))


@router.post("/move")
def move_run(request: Request, form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    from services.stock_move import move_item

    back = _safe_back(f_str(form, "back"))
    pid, src, dst = f_int(form, "product_id"), f_int(form, "from_id"), f_int(form, "to_id")
    qty = None
    if f_str(form, "how") == "part":
        errors = FormErrors()
        qty = f_dec(form, "quantity", errors, N_("Quantidade"))
        if errors or qty is None:
            return redirect(f"/stock/move?product_id={pid}&from={src}", _("Informe a quantidade a mover."), "danger")
    move_stock, set_default = bool(f_str(form, "move_stock")), bool(f_str(form, "set_default"))
    from services.climate import range_problems, range_warning

    why = range_problems(db, pid or 0, dst or 0) if (move_stock or set_default) and dst else []
    if why and f_str(form, "confirm_range") != str(dst):  # destino fora da faixa: pergunta antes de gravar
        prod, loc = db.get(Product, pid or 0), db.get(StorageLocation, src or 0)
        to = db.get(StorageLocation, dst)
        if prod is not None and loc is not None and to is not None and to.branch_id == loc.branch_id:
            from services.stock_move import places

            pl = places(db, prod.id, loc.branch_id)
            return render(request, "stock/move.html", product=prod, loc=loc, places=pl, back=back,
                          here=next((p for p in pl if p["id"] == loc.id), None),
                          confirm={"address": to.address, "why": why},
                          prefill={"to_id": to.id, "to_label": to.full_label, "move_stock": move_stock,
                                   "set_default": set_default, "how": f_str(form, "how") or "all",
                                   "quantity": f_str(form, "quantity")})
    msg, level = move_item(db, pid or 0, src or 0, dst or 0, qty, move_stock, set_default)
    if level == "danger":
        return redirect(f"/stock/move?product_id={pid}&from={src}&back={quote(back)}", msg, level)
    if why:  # confirmado: grava e avisa mesmo assim
        prod, to = db.get(Product, pid), db.get(StorageLocation, dst)
        msg, level = msg + " " + range_warning(prod.sku, to.address, why), "warning"
    return redirect(back, msg, level)


@router.get("/new")
def new_stock(request: Request):
    return render(request, "stock/form.html", item=None, data={}, errors={})


@router.post("/new")
def create_stock(request: Request, form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    errors = FormErrors()
    sku = normalize_code(f_str(form, "sku"))
    data = {"sku": sku, "location_id": f_int(form, "location_id"), "location_label": f_str(form, "location_label")}
    product = db.scalar(select(Product).where(Product.sku == sku)) if sku else None
    if not product:
        errors.add("sku", _("SKU não encontrado."))
    loc = db.get(StorageLocation, data["location_id"]) if data["location_id"] else None
    if not loc:
        errors.add("location_id", _("Selecione um endereço válido."))
    qty = f_dec(form, "quantity", errors, N_("Quantidade"))
    data["quantity"] = qty
    if qty is None and "quantity" not in errors:
        errors.add("quantity", _("Quantidade é obrigatória."))
    if not errors and db.scalar(select(StockItem.id).where(StockItem.product_id == product.id, StockItem.location_id == loc.id)):
        errors.add("__all__", _("Já existe saldo deste produto neste endereço. Edite o registro existente."))
    if errors:
        return render(request, "stock/form.html", status_code=422, item=None, data=data, errors=errors)
    from services.climate import range_problems, range_warning

    why = range_problems(db, product.id, loc.id)
    if why and f_str(form, "confirm_range") != str(loc.id):  # endereço fora da faixa: pergunta antes de gravar
        return render(request, "stock/form.html", item=None, data=data, errors=errors,
                      confirm={"address": loc.address, "sku": sku, "why": why, "key": loc.id})
    db.add(StockItem(product_id=product.id, location_id=loc.id, quantity=qty))
    db.flush()
    refresh_occupancy(db, [loc.id])
    sync_default_locations(db, [product.id])
    refresh_contents(db, [loc.id])
    db.commit()
    msg = _("Saldo de {sku} em {address} registrado.", sku=sku, address=loc.address)
    if why:  # confirmado: grava e avisa mesmo assim
        return redirect("/stock", msg + " " + range_warning(sku, loc.address, why), "warning")
    return redirect("/stock", msg)


@router.get("/{item_id}/edit")
def edit_stock(item_id: int, request: Request, db: Session = Depends(get_db)):
    item = db.get(StockItem, item_id)
    if not item:
        return redirect("/stock", _("Saldo não encontrado."), "danger")
    return render(request, "stock/form.html", item=item, data={"quantity": item.quantity}, errors={})


@router.post("/{item_id}/edit")
def update_stock(item_id: int, request: Request, form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    item = db.get(StockItem, item_id)
    if not item:
        return redirect("/stock", _("Saldo não encontrado."), "danger")
    errors = FormErrors()
    qty = f_dec(form, "quantity", errors, N_("Quantidade"))
    if qty is None and "quantity" not in errors:
        errors.add("quantity", _("Quantidade é obrigatória."))
    if errors:
        return render(request, "stock/form.html", status_code=422, item=item, data={"quantity": form.get("quantity")}, errors=errors)
    item.quantity = qty
    db.flush()
    refresh_occupancy(db, [item.location_id])
    sync_default_locations(db, [item.product_id])
    refresh_contents(db, [item.location_id])
    db.commit()
    return redirect("/stock", _("Saldo de {sku} em {address} atualizado.", sku=item.product.sku, address=item.location.address))


@router.post("/{item_id}/delete")
def delete_stock(item_id: int, db: Session = Depends(get_db)):
    item = db.get(StockItem, item_id)
    if not item:
        return redirect("/stock", _("Saldo não encontrado."), "danger")
    loc_id, pid = item.location_id, item.product_id
    db.delete(item)
    db.flush()
    refresh_occupancy(db, [loc_id])
    sync_default_locations(db, [pid])
    refresh_contents(db, [loc_id])
    db.commit()
    return redirect("/stock", _("Registro de saldo excluído."))
