"""Cadastro dos modelos de embalagem (caixa padrão usada por vários produtos: medidas e tara)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from starlette.datastructures import FormData

from database import get_db
from models import PackagingModel, ProductPackaging
from routers.common import (FormErrors, apply_sort, f_dec, f_str, form_data, paginate, redirect, render, text_search,
                            to_int)
from services.addressing import normalize_code
from services.i18n import N_, _

router = APIRouter(prefix="/packaging-models", tags=[N_("Modelos de embalagem")])
FIELDS = (("height", N_("Altura")), ("width", N_("Largura")), ("length", N_("Comprimento")), ("tare", N_("Tara")))
INSIDE = (("in_height", N_("Altura interna")), ("in_width", N_("Largura interna")), ("in_length", N_("Comprimento interno")))
SAVED = ("code", "name", "notes", "height", "width", "length", "tare", "in_height", "in_width", "in_length")


def _usage(db: Session) -> dict[int, int]:
    return dict(db.execute(select(ProductPackaging.model_id, func.count(func.distinct(ProductPackaging.product_id)))
                           .where(ProductPackaging.model_id.is_not(None)).group_by(ProductPackaging.model_id)).all())


def _validate(db: Session, form: FormData, mid: int | None):
    errors = FormErrors()
    data = {"code": normalize_code(f_str(form, "code")), "name": f_str(form, "name", 150), "notes": f_str(form, "notes", 200)}
    if not data["code"]:
        errors.add("code", _("Código é obrigatório."))
    elif len(data["code"]) > 30:
        errors.add("code", _("Código deve ter no máximo 30 caracteres."))
    else:
        stmt = select(PackagingModel.id).where(PackagingModel.code == data["code"])
        if mid:
            stmt = stmt.where(PackagingModel.id != mid)
        if db.scalar(stmt):
            errors.add("code", _("Já existe um modelo de embalagem com o código {code}.", code=data["code"]))
    if not data["name"]:
        data["name"] = data["code"]
    for k, label in FIELDS:
        data[k] = f_dec(form, k, errors, _(label))
        if k != "tare" and data[k] is not None and data[k] <= 0:
            errors.add(k, _("{label}: deve ser maior que zero.", label=_(label)))
    if not errors and not all(data[k] for k in ("height", "width", "length")):
        errors.add("height", _("Informe altura, largura e comprimento da caixa."))
    for k, label in INSIDE:  # opcionais: as três ou nenhuma, sem passar das externas
        data[k] = f_dec(form, k, errors, _(label))
        if data[k] is not None and data[k] <= 0:
            errors.add(k, _("{label}: deve ser maior que zero.", label=_(label)))
    given = [data[k] for k, _l in INSIDE]
    if not errors and any(given) and not all(given):
        errors.add("in_height", _("Medidas internas: informe as três (altura, largura e comprimento) ou deixe todas vazias."))
    elif not errors and all(given):
        for (k, label), ext in zip(INSIDE, ("height", "width", "length")):
            if data[k] > data[ext]:
                errors.add(k, _("{label}: não pode passar da medida externa.", label=_(label)))
    # hierarquia (independe dos produtos): a lista do que o modelo pode conter, na ordem de preferência
    rows = []
    for i in form.getlist("cont_idx"):
        iid = to_int(form.get(f"cont_model_{i}"))
        if not iid or form.get(f"cont_del_{i}"):
            continue
        raw = f_str(form, f"cont_qty_{i}", 12)
        q = to_int(raw)
        row = {"idx": i, "inner_model_id": iid, "qty": q if q and q > 0 else None}
        im = db.get(PackagingModel, iid)
        if im is None or iid == mid:
            errors.add("contents", _("Modelo de dentro inválido."))
        elif mid and _contains(db, iid, mid):
            errors.add("contents", _("Hierarquia circular: o modelo {code} já contém este.", code=im.code))
        elif any(r["inner_model_id"] == iid for r in rows):
            errors.add("contents", _("O modelo {code} está repetido na lista.", code=im.code))
        elif raw and not row["qty"]:
            errors.add("contents", _("{label}: número inteiro maior que zero.", label=_("Quantidade")))
        rows.append(row)
    data["contents"] = rows
    from services.appearance import form_values

    data.update(form_values(form, "pack", errors, (data.get("width"), data.get("height"), data.get("length"))))
    data["look_code"] = f_str(form, "look_code", 20000)
    if not errors:  # quantidade vazia = quantas cabem (no espaço interno); avisa o que não cabe
        keys = ("in_height", "in_width", "in_length") if all(given) else ("height", "width", "length")
        dims = tuple(float(data[k]) for k in keys)
        for r in rows:
            im = db.get(PackagingModel, r["inner_model_id"])
            fit = _fit(im, dims)
            if not fit:
                errors.add("contents", _("O modelo {code} não cabe neste pelas medidas.", code=im.code))
            elif not r["qty"]:
                r["qty"] = fit
            elif r["qty"] > fit:
                errors.add("contents", _("{qty} × {code} não cabem neste pelas medidas: cabem até {fit}.",
                                         qty=r["qty"], code=im.code, fit=fit))
    return errors, data


def _fit(im, dims: tuple) -> int:
    from services.packaging import fit_in_case

    if im is None or not all(v is not None for v in (im.height, im.width, im.length)) or not all(dims):
        return 0
    return fit_in_case((float(im.height), float(im.width), float(im.length)), None, dims)


def _contains(db: Session, mid: int, target: int, _depth: int = 0) -> bool:
    """O modelo `mid` contém (direta ou indiretamente) o `target`?"""
    if mid == target:
        return True
    m = db.get(PackagingModel, mid)
    if m is None or _depth > 10:
        return False
    return any(_contains(db, c.inner_model_id, target, _depth + 1) for c in m.contents)


def _save(db: Session, m: PackagingModel, data: dict) -> None:
    from models import PackagingModelContent

    for k in SAVED + ("look_model", "appearance"):
        setattr(m, k, data[k])
    m.contents[:] = [PackagingModelContent(inner_model_id=r["inner_model_id"], qty=r["qty"], sort=n)
                     for n, r in enumerate(data["contents"], start=1)]


@router.post("/calc")
def calc_model(form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    """Botão Calcular: quantas embalagens de cada modelo da lista cabem neste (sem salvar) e o que não cabe."""
    from services.file_reader import parse_decimal

    def num(k):
        try:
            v = parse_decimal(str(form.get(k) or ""))
            return float(v) if v is not None and v > 0 else None
        except ValueError:
            return None
    dims = (num("height"), num("width"), num("length"))
    inside = (num("in_height"), num("in_width"), num("in_length"))
    out = {"rows": {}, "info": [], "warnings": []}
    if not all(dims):
        out["warnings"].append(_("Informe altura, largura e comprimento da caixa."))
        return out
    if all(inside):  # o conteúdo vai no espaço interno
        dims = inside
    for i in form.getlist("cont_idx"):
        im = db.get(PackagingModel, to_int(form.get(f"cont_model_{i}")) or 0)
        if im is None or form.get(f"cont_del_{i}"):
            continue
        fit = _fit(im, dims)
        q = to_int(form.get(f"cont_qty_{i}"))
        out["rows"][i] = fit
        if not fit:
            out["warnings"].append(_("O modelo {code} não cabe neste pelas medidas.", code=im.code))
        elif q and q > fit:
            out["warnings"].append(_("{qty} × {code} não cabem neste pelas medidas: cabem até {fit}.", qty=q,
                                     code=im.code, fit=fit))
        else:
            out["info"].append(_("Cabem até {fit} × {code}.", fit=fit, code=im.code))
    return out


@router.get("")
def list_models(request: Request, q: str = "", sort: str = "", dir: str = "", page: int = 1, db: Session = Depends(get_db)):
    stmt = text_search(select(PackagingModel), q, PackagingModel.code, PackagingModel.name)
    stmt, srt = apply_sort(stmt, sort, dir, {"code": PackagingModel.code, "name": PackagingModel.name},
                           default="code", tiebreak=PackagingModel.id)
    return render(request, "packaging_models/list.html", page=paginate(db, stmt, page), q=q, sort=srt, usage=_usage(db))


def _form(request: Request, db: Session, m, data: dict, errors, status_code: int = 200, **extra):
    from services.packaging import outer_models

    others = [x for x in db.scalars(select(PackagingModel).order_by(PackagingModel.code))
              if m is None or (x.id != m.id and not _contains(db, x.id, m.id))]
    return render(request, "packaging_models/form.html", status_code=status_code, item=m, data=data, errors=errors,
                  fields=FIELDS, inside=INSIDE, others=others, outers=outer_models(db, m) if m is not None else [], **extra)


def _model_data(m: PackagingModel) -> dict:
    """Dados do formulário do modelo (editar e duplicar)."""
    from services.appearance import code_text

    data = {k: getattr(m, k) for k in SAVED + ("look_model",)}
    data["look_code"] = code_text(m.appearance)
    data["contents"] = [{"idx": f"e{n}", "inner_model_id": c.inner_model_id, "qty": c.qty}
                        for n, c in enumerate(m.contents)]
    return data


@router.get("/new")
def new_model(request: Request, copy: int = 0, db: Session = Depends(get_db)):
    src = db.get(PackagingModel, copy) if copy else None  # Duplicar: medidas e o que vai dentro vêm junto
    if src is not None:
        data = _model_data(src)
        data["code"] = ""
        return _form(request, db, None, data, {}, copy_of=src.code)
    return _form(request, db, None, {}, {})


def _refill(db: Session) -> list[str]:
    """Medidas do modelo novas: as embalagens dos produtos que estavam sem quantidade são calculadas, e o conteúdo das
    bins desses produtos é recalculado. Devolve um resumo para a mensagem."""
    from routers.products import _refresh_products
    from services.packaging import refill_missing

    notes, pids = refill_missing(db)
    if not pids:
        return []
    _refresh_products(db, pids)
    return [_("Quantidade de dentro calculada pelas medidas nas embalagens de {n} produto(s) que estavam sem.", n=len(pids))]


def _refresh_heirs(db: Session, pids: set[int]) -> None:
    """A hierarquia mudou: a divisão calculada do saldo nas bins dos SKUs que herdam o modelo é refeita."""
    from services.bin_content_service import refresh_products

    if pids:
        refresh_products(db, pids)


@router.post("/new")
def create_model(request: Request, form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    errors, data = _validate(db, form, None)
    if errors:
        return _form(request, db, None, data, errors, 422)
    from services.packaging import inheriting_ids

    m = PackagingModel(code=data["code"], name=data["name"])
    _save(db, m, data)
    db.add(m)
    db.flush()
    notes = _refill(db)
    _refresh_heirs(db, inheriting_ids(db, [m.id]))
    db.commit()
    back = str(form.get("back") or "")
    return redirect(back if back.startswith("/") and not back.startswith("//") else "/packaging-models",
                    " ".join([_("Modelo de embalagem {code} criado.", code=m.code)] + notes))


@router.get("/{mid}/edit")
def edit_model(mid: int, request: Request, db: Session = Depends(get_db)):
    m = db.get(PackagingModel, mid)
    if not m:
        return redirect("/packaging-models", _("Modelo de embalagem não encontrado."), "danger")
    return _form(request, db, m, _model_data(m), {})


@router.post("/{mid}/edit")
def update_model(mid: int, request: Request, form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    m = db.get(PackagingModel, mid)
    if not m:
        return redirect("/packaging-models", _("Modelo de embalagem não encontrado."), "danger")
    errors, data = _validate(db, form, mid)
    if errors:
        return _form(request, db, m, data, errors, 422)
    from services.bin_content_service import refresh_products
    from services.packaging import inheriting_ids
    from services.packaging_recalc import measures, plan, product_ids

    before, inside = measures(m), [(c.inner_model_id, c.qty) for c in m.contents]
    heirs = inheriting_ids(db, [m.id])  # os de antes: quem deixa de herdar também é recalculado
    _save(db, m, data)
    db.flush()
    notes = _refill(db)
    msg, level = [_("Modelo de embalagem {code} atualizado.", code=m.code)] + notes, "success"
    recalc = f_str(form, "then") == "recalc"  # botão Recalcular Capacidade: salva e abre a conferência
    if measures(m) != before or [(c.inner_model_id, c.qty) for c in m.contents] != inside:
        _refresh_heirs(db, heirs | inheriting_ids(db, [m.id]))
    if measures(m) != before:
        refresh_products(db, product_ids(db, [m.id]))  # a caixa ocupa outro espaço: refaz a divisão nas bins
        n = len(plan(db, m).outdated)
        if n:
            recalc, level = True, "warning"
            msg.append(_("{n} SKU(s) estão com quantidade ou paletização diferente da calculada pelas medidas novas: "
                         "confira abaixo e recalcule.", n=n))
    db.commit()
    return redirect(f"/packaging-models/{m.id}/recalc" if recalc else "/packaging-models", " ".join(msg), level)


@router.get("/{mid}/recalc")
def recalc_form(mid: int, request: Request, db: Session = Depends(get_db)):
    """Recalcular Capacidade: o gravado × o que cabe pelas medidas atuais, em cada SKU que usa o modelo."""
    from services.packaging_recalc import plan

    m = db.get(PackagingModel, mid)
    if not m:
        return redirect("/packaging-models", _("Modelo de embalagem não encontrado."), "danger")
    return render(request, "packaging_models/recalc.html", item=m, plan=plan(db, m))


@router.post("/{mid}/recalc")
def recalc_apply(mid: int, form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    """Grava o recálculo nos SKUs (e nos itens do "Contém") marcados."""
    from services.packaging_recalc import apply

    m = db.get(PackagingModel, mid)
    if not m:
        return redirect("/packaging-models", _("Modelo de embalagem não encontrado."), "danger")
    ids = lambda key: {i for i in (to_int(v) for v in form.getlist(key)) if i}  # noqa: E731
    pids, cids = ids("ids"), ids("cont_ids")
    if not pids and not cids:
        return redirect(f"/packaging-models/{mid}/recalc", _("Nada marcado para recalcular."), "warning")
    n, c = apply(db, m, pids, cids)
    db.commit()
    msg = [_("Capacidade recalculada em {n} SKU(s).", n=n)]
    if c:
        msg.append(_("{n} quantidade(s) do Contém atualizada(s).", n=c))
    return redirect(f"/packaging-models/{mid}/recalc", " ".join(msg))


@router.post("/{mid}/delete")
def delete_model(mid: int, db: Session = Depends(get_db)):
    m = db.get(PackagingModel, mid)
    if not m:
        return redirect("/packaging-models", _("Modelo de embalagem não encontrado."), "danger")
    n = _usage(db).get(m.id, 0)
    if n:
        return redirect("/packaging-models", _("O modelo {code} é usado por {n} produto(s): troque a embalagem deles antes de excluir.", code=m.code, n=n), "danger")
    from services.packaging import inheriting_ids

    code, heirs = m.code, inheriting_ids(db, [m.id])
    db.delete(m)
    db.flush()
    db.expire_all()  # os modelos de dentro e de fora ainda o tinham na hierarquia
    _refresh_heirs(db, heirs)
    db.commit()
    return redirect("/packaging-models", _("Modelo de embalagem {code} excluído.", code=code))
