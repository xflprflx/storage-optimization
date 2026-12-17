"""Cadastro das medidas padrão da empresa (A x L x C + peso opcional) e a API usada pelas telas de medidas."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.datastructures import FormData

from database import get_db
from models import StandardMeasure
from routers.common import FormErrors, f_dec, f_str, form_data, redirect, render
from services.i18n import N_, _
from services.standard_measures import DIMS, FIELDS, as_dict, clean_alias, next_alias, ordered, to_dec, users_of, validate

router = APIRouter(prefix="/standard-measures", tags=[N_("Medidas padrão")])
BACK = "/standard-measures"


def _label(m: StandardMeasure) -> str:
    from routers.common import fmt_dec

    txt = " × ".join(fmt_dec(getattr(m, k)) for k in ("height", "width", "length")) + " cm"
    if m.weight:
        txt += f" · {fmt_dec(m.weight)} kg"
    return f"{m.name} ({txt})" if m.name else txt


def _read(form: FormData):
    errors = FormErrors()
    vals = {k: f_dec(form, k, errors, _(label)) for k, label in FIELDS}
    return errors, vals, clean_alias(f_str(form, "name", 100))


def _back(form: FormData) -> str:
    back = str(form.get("back") or "")
    return back if back.startswith("/") and not back.startswith("//") else BACK


@router.get("")
def list_measures(request: Request, db: Session = Depends(get_db)):
    return render(request, "standard_measures/list.html", items=ordered(db))


@router.get("/new")
def new_measure(request: Request, copy: int = 0, db: Session = Depends(get_db)):
    src = db.get(StandardMeasure, copy) if copy else None  # Duplicar
    data = {k: getattr(src, k) for k in ("height", "width", "length", "weight")} if src else {}  # o apelido é único
    return render(request, "standard_measures/form.html", item=None, data=data, errors={},
                  copy_of=_label(src) if src else None)


@router.post("/new")
def create_measure(request: Request, form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    errors, vals, name = _read(form)
    if not errors:
        for k, msg in validate(db, vals, alias=name).items():
            errors.add(k, msg)
    if errors:
        return render(request, "standard_measures/form.html", status_code=422, item=None,
                      data={**vals, "name": name}, errors=errors)
    m = StandardMeasure(name=name, **vals)
    db.add(m)
    db.commit()
    return redirect(_back(form), _("Medida padrão {v} criada.", v=_label(m)))


@router.get("/{mid}/edit")
def edit_measure(mid: int, request: Request, db: Session = Depends(get_db)):
    m = db.get(StandardMeasure, mid)
    if not m:
        return redirect(BACK, _("Medida padrão não encontrada."), "danger")
    data = {k: getattr(m, k) for k in ("name", "height", "width", "length", "weight")}
    return render(request, "standard_measures/form.html", item=m, data=data, errors={}, n_users=len(users_of(db, m)))


def _ask(db: Session, ids: list[int]) -> dict:
    """A pergunta "aplicar para todos os itens que usam": a relação dos SKUs (para marcar quais recebem a medida)."""
    from models import Product

    items = [p for k in range(0, len(ids), 900) for p in db.scalars(select(Product).where(Product.id.in_(ids[k:k + 900])))]
    return {"n": len(ids), "rows": sorted(items, key=lambda p: p.sku)}


def _apply_to_users(db: Session, old: dict, vals: dict, ids: list[int]) -> tuple[int, dict]:
    """Grava a medida nova nos produtos que estavam com a antiga. O peso só muda se a medida tem peso: nos que estavam
    com o peso antigo (medida com peso) ou, se a medida não tinha peso, só nos SKUs ainda sem peso."""
    from models import Product
    from routers.products import _apply_dims

    dims = {k: vals[k] for k in DIMS}
    if vals.get("weight") is None:
        return _apply_dims(db, ids, dims), dims
    with_w = ids if old.get("weight") is not None else \
        [i for k in range(0, len(ids), 900) for i in db.scalars(select(Product.id).where(
            Product.id.in_(ids[k:k + 900]), Product.weight.is_(None)))]
    rest = sorted(set(ids) - set(with_w))
    n = _apply_dims(db, with_w, {**dims, "weight": vals["weight"]}) if with_w else 0
    n += _apply_dims(db, rest, dims) if rest else 0
    return n, {**dims, "weight": vals["weight"]}


@router.post("/{mid}/edit")
def update_measure(mid: int, request: Request, form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    m = db.get(StandardMeasure, mid)
    if not m:
        return redirect(BACK, _("Medida padrão não encontrada."), "danger")
    errors, vals, name = _read(form)
    if not errors:
        for k, msg in validate(db, vals, mid, alias=name).items():
            errors.add(k, msg)
    if errors:
        return render(request, "standard_measures/form.html", status_code=422, item=m,
                      data={**vals, "name": name}, errors=errors, n_users=len(users_of(db, m)))
    old = {k: getattr(m, k) for k, _l in FIELDS}
    changed = any(old[k] != vals[k] for k, _l in FIELDS)
    ids = users_of(db, old) if changed else []
    decision = str(form.get("apply") or "")
    if ids and decision not in ("yes", "no"):  # pergunta antes de salvar
        return render(request, "standard_measures/form.html", item=m, data={**vals, "name": name}, errors={},
                      n_users=len(ids), ask=_ask(db, ids))
    m.name = name
    for k, v in vals.items():
        setattr(m, k, v)
    db.commit()
    msg = _("Medida padrão {v} atualizada.", v=_label(m))
    from routers.common import to_int

    chosen = sorted(set(ids) & {to_int(v) for v in form.getlist("apply_ids")}) if decision == "yes" else []
    if chosen:
        from routers.products import _dims_message

        n, applied = _apply_to_users(db, old, vals, chosen)
        msg += " " + _dims_message(n, len(chosen), applied)
    if len(ids) > len(chosen):
        msg += " " + _("Os {n} SKU(s) com a medida anterior continuam como estavam.", n=len(ids) - len(chosen))
    return redirect(_back(form), msg)


@router.post("/{mid}/delete")
def delete_measure(mid: int, db: Session = Depends(get_db)):
    m = db.get(StandardMeasure, mid)
    if not m:
        return redirect(BACK, _("Medida padrão não encontrada."), "danger")
    label = _label(m)
    db.delete(m)
    db.commit()
    return redirect(BACK, _("Medida padrão {v} excluída. Os SKUs que a receberam continuam com as medidas.", v=label))


# --------------------------------------------------------------------------- #
# API (coleta de medidas e medidas em lote)
# --------------------------------------------------------------------------- #
@router.get("/api")
def api_list(db: Session = Depends(get_db)):
    return {"items": [as_dict(m) for m in ordered(db)]}


@router.post("/api")
async def api_create(request: Request, db: Session = Depends(get_db)):
    """Cria (ou devolve a que já existe com a mesma medida, para importar as que estavam só no aparelho). Sem
    apelido, ganha um automático (M1, M2…)."""
    try:
        body = await request.json()
        vals = {k: to_dec(body.get(k)) for k, _l in FIELDS}
        alias = clean_alias(body.get("name"))
    except (ValueError, AttributeError):
        return JSONResponse({"error": _("Medida inválida.")}, status_code=422)
    errors = validate(db, vals)
    if errors == {"height": _("Essa medida padrão já existe.")}:
        stmt = select(StandardMeasure).where(*[getattr(StandardMeasure, k) == vals[k] for k in ("height", "width", "length")])
        stmt = stmt.where(StandardMeasure.weight.is_(None) if vals["weight"] is None else StandardMeasure.weight == vals["weight"])
        return {"item": as_dict(db.scalar(stmt.limit(1))), "existed": True}
    if not errors and alias:
        errors = validate(db, vals, alias=alias)
    if errors:
        return JSONResponse({"error": " ".join(errors.values())}, status_code=422)
    m = StandardMeasure(name=alias or next_alias(db), **vals)
    db.add(m)
    db.commit()
    return {"item": as_dict(m), "existed": False}


@router.post("/api/{mid}/delete")
def api_delete(mid: int, db: Session = Depends(get_db)):
    m = db.get(StandardMeasure, mid)
    if m is None:
        return JSONResponse({"error": _("Medida padrão não encontrada.")}, status_code=404)
    db.delete(m)
    db.commit()
    return {"ok": True}
