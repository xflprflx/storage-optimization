"""Cadastros de Tipos de estrutura (composição de peças, furação, espessura do nível e aparência no 3D) e de Peças de
estrutura (código, nome e custo)."""
from __future__ import annotations

import re
from decimal import Decimal

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload
from starlette.datastructures import FormData

from database import get_db
from models import StructureKind, StructureKindPiece, StructurePiece, StructureType
from routers.common import (FormErrors, apply_sort, f_dec, f_str, form_data, paginate, redirect, render,
                            text_search)
from services.addressing import normalize_code
from services.i18n import N_, _
from services.structure_kinds import PER, refresh_floor

router = APIRouter(tags=[N_("Tipos e peças de estrutura")])


# --------------------------------------------------------------------------- #
# Peças
# --------------------------------------------------------------------------- #
def _piece_usage(db: Session) -> dict[int, int]:
    return dict(db.execute(select(StructureKindPiece.piece_id, func.count(func.distinct(StructureKindPiece.kind_id)))
                           .group_by(StructureKindPiece.piece_id)).all())


def _piece_validate(db: Session, form: FormData, pid: int | None):
    errors = FormErrors()
    data = {"code": normalize_code(f_str(form, "code")), "name": f_str(form, "name", 150), "notes": f_str(form, "notes", 200)}
    if not data["code"]:
        errors.add("code", _("Código é obrigatório."))
    elif len(data["code"]) > 30:
        errors.add("code", _("Código deve ter no máximo 30 caracteres."))
    else:
        stmt = select(StructurePiece.id).where(StructurePiece.code == data["code"])
        if pid:
            stmt = stmt.where(StructurePiece.id != pid)
        if db.scalar(stmt):
            errors.add("code", _("Já existe uma peça com o código {code}.", code=data["code"]))
    if not data["name"]:
        errors.add("name", _("Nome é obrigatório."))
    data["cost"] = f_dec(form, "cost", errors, _("Custo por peça"))
    return errors, data


@router.get("/structure-pieces")
def list_pieces(request: Request, q: str = "", sort: str = "", dir: str = "", page: int = 1, db: Session = Depends(get_db)):
    stmt = text_search(select(StructurePiece), q, StructurePiece.code, StructurePiece.name)
    stmt, srt = apply_sort(stmt, sort, dir, {"code": StructurePiece.code, "name": StructurePiece.name,
                                             "cost": StructurePiece.cost}, default="code", tiebreak=StructurePiece.id)
    return render(request, "structure_kinds/pieces.html", page=paginate(db, stmt, page), q=q, sort=srt, usage=_piece_usage(db))


@router.get("/structure-pieces/new")
def new_piece(request: Request, copy: int = 0, db: Session = Depends(get_db)):
    src = db.get(StructurePiece, copy) if copy else None  # Duplicar: o código fica para a pessoa preencher
    if src is not None:
        data = {k: getattr(src, k) for k in ("code", "name", "cost", "notes")}
        data["code"] = ""
        return render(request, "structure_kinds/piece_form.html", item=None, data=data, errors={}, copy_of=src.code)
    return render(request, "structure_kinds/piece_form.html", item=None, data={}, errors={})


@router.post("/structure-pieces/new")
def create_piece(request: Request, form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    errors, data = _piece_validate(db, form, None)
    if errors:
        return render(request, "structure_kinds/piece_form.html", status_code=422, item=None, data=data, errors=errors)
    pc = StructurePiece(**data)
    db.add(pc)
    db.commit()
    back = str(form.get("back") or "")
    return redirect(back if back.startswith("/structure-") else "/structure-pieces", _("Peça {code} criada.", code=pc.code))


@router.get("/structure-pieces/{pid}/edit")
def edit_piece(pid: int, request: Request, db: Session = Depends(get_db)):
    pc = db.get(StructurePiece, pid)
    if not pc:
        return redirect("/structure-pieces", _("Peça não encontrada."), "danger")
    return render(request, "structure_kinds/piece_form.html", item=pc,
                  data={k: getattr(pc, k) for k in ("code", "name", "cost", "notes")}, errors={})


@router.post("/structure-pieces/{pid}/edit")
def update_piece(pid: int, request: Request, form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    pc = db.get(StructurePiece, pid)
    if not pc:
        return redirect("/structure-pieces", _("Peça não encontrada."), "danger")
    errors, data = _piece_validate(db, form, pid)
    if errors:
        return render(request, "structure_kinds/piece_form.html", status_code=422, item=pc, data=data, errors=errors)
    for k, v in data.items():
        setattr(pc, k, v)
    db.commit()
    return redirect("/structure-pieces", _("Peça {code} atualizada.", code=pc.code))


@router.post("/structure-pieces/{pid}/delete")
def delete_piece(pid: int, db: Session = Depends(get_db)):
    pc = db.get(StructurePiece, pid)
    if not pc:
        return redirect("/structure-pieces", _("Peça não encontrada."), "danger")
    n = _piece_usage(db).get(pc.id, 0)
    if n:
        return redirect("/structure-pieces", _("A peça {code} está na composição de {n} tipo(s) de estrutura: tire-a da composição antes de excluir.", code=pc.code, n=n), "danger")
    code = pc.code
    db.delete(pc)
    db.commit()
    return redirect("/structure-pieces", _("Peça {code} excluída.", code=code))


# --------------------------------------------------------------------------- #
# Tipos de estrutura
# --------------------------------------------------------------------------- #
def _kind_usage(db: Session) -> dict[int, int]:
    return dict(db.execute(select(StructureType.kind_id, func.count()).where(StructureType.kind_id.is_not(None))
                           .group_by(StructureType.kind_id)).all())


def _kind_validate(db: Session, form: FormData, kid: int | None):
    from services.appearance import code_text, form_values

    errors = FormErrors()
    data = {"name": f_str(form, "name", 40), "notes": f_str(form, "notes", 200),
            "floor": str(form.get("floor") or "") in ("1", "on", "true"),
            "shared_sides": str(form.get("shared_sides") or "") in ("1", "on", "true")}
    if not data["name"]:
        errors.add("name", _("Nome é obrigatório."))
    else:
        stmt = select(StructureKind.id).where(func.lower(StructureKind.name) == data["name"].lower())
        if kid:
            stmt = stmt.where(StructureKind.id != kid)
        if db.scalar(stmt):
            errors.add("name", _("Já existe um tipo de estrutura chamado {name}.", name=data["name"]))
    from services.structure_kinds import CONDITIONS, DOOR_TYPES, HINGES

    cond, dt, hg = str(form.get("condition") or ""), str(form.get("door_type") or ""), str(form.get("door_hinge") or "left")
    data["condition"] = cond if cond in CONDITIONS else ""
    data["door_type"] = dt if dt in DOOR_TYPES else ""
    data["door_hinge"] = hg if hg in HINGES else "left"
    data["door_leaves"] = 2 if str(form.get("door_leaves")) == "2" else 1
    data["door_angle"] = 180 if str(form.get("door_angle")) == "180" else 90
    data["door_time_s"] = f_dec(form, "door_time_s", errors, _("Tempo da porta"))
    data["pitch_cm"] = f_dec(form, "pitch_cm", errors, _("Passo da furação"))
    data["beam_cm"] = f_dec(form, "beam_cm", errors, _("Espessura do nível"))
    data["column_cm"] = f_dec(form, "column_cm", errors, _("Largura da coluna"))
    um = str(form.get("unit_modules") or "").strip()
    data["unit_modules"] = int(um) if um.isdigit() and 2 <= int(um) <= 20 else None
    if um and data["unit_modules"] is None and um != "1":
        errors.add("unit_modules", _("Módulos por equipamento: um número inteiro de 2 a 20 (ou deixe vazio)."))
    for k, lbl in (("pitch_cm", _("Passo da furação")), ("beam_cm", _("Espessura do nível")),
                   ("column_cm", _("Largura da coluna"))):
        if data[k] is not None and data[k] <= 0 and not errors.get(k):
            errors.add(k, _("{label}: deve ser maior que zero (ou deixe vazio).", label=lbl))
    if kid and not errors.get("beam_cm"):
        _check_beam(db, kid, float(data["beam_cm"] or 0), errors)
    rows = []
    pieces = form.getlist("cp_piece") if hasattr(form, "getlist") else []
    qtys = form.getlist("cp_qty") if hasattr(form, "getlist") else []
    pers = form.getlist("cp_per") if hasattr(form, "getlist") else []
    colors = form.getlist("cp_color") if hasattr(form, "getlist") else []
    colors = list(colors) + [""] * (len(pieces) - len(colors))
    valid = {p.id for p in db.scalars(select(StructurePiece))}
    for i, (pid, q, per, col) in enumerate(zip(pieces, qtys, pers, colors), 1):
        if not str(pid).strip() and not str(q).strip():
            continue  # linha vazia
        try:
            qv = Decimal(str(q).replace(",", ".").strip())
        except Exception:  # noqa: BLE001
            qv = None
        if not str(pid).isdigit() or int(pid) not in valid:
            errors.add("composition", _("Linha {i} da composição: escolha a peça.", i=i))
        elif qv is None or qv <= 0:
            errors.add("composition", _("Linha {i} da composição: a quantidade deve ser maior que zero.", i=i))
        else:
            col = str(col or "").strip().lower()
            if col and not re.fullmatch(r"#[0-9a-f]{6}", col):
                errors.add("composition", _("Linha {i} da composição: cor inválida (use #rrggbb).", i=i))
                continue
            rows.append((int(pid), qv, per if per in PER else "module", col or None))
    data["composition"] = rows
    data.update(form_values(form, "struct", errors))
    data["look_code"] = f_str(form, "look_code", 20000) or code_text(data.get("appearance"))
    return errors, data


def _check_beam(db: Session, kid: int, beam: float, errors: FormErrors) -> None:
    """A espessura do nível não pode fazer as estruturas do tipo passarem da altura total (1º nível + vãos + espessuras
    entre os níveis): bloqueia com a conta da primeira que passa."""
    from services.site_planner import level_top

    bad = []
    for st in db.scalars(select(StructureType).where(StructureType.kind_id == kid).order_by(StructureType.code)):
        base, vs, H = float(st.first_level_cm or 0), st.vaos(), float(st.height)
        top = level_top(base, vs, beam)
        if top > H + 1e-6:
            bad.append(_("{code}: 1º nível {base} + vãos {sum} + {n} × {beam} = {top} cm, altura total {height} cm",
                         code=st.code, base=f"{base:g}", sum=f"{sum(vs):g}", n=len(vs) - 1, beam=f"{beam:g}",
                         top=f"{top:g}", height=f"{H:g}"))
    if bad:
        errors.add("beam_cm", _("Com esta espessura, {n} estrutura(s) do tipo passam da altura total — corrija as medidas delas antes: {list}.",
                                n=len(bad), list="; ".join(bad[:5]) + (" …" if len(bad) > 5 else "")))


def _kind_ctx(db: Session) -> dict:
    from services.structure_kinds import CONDITIONS, DOOR_TYPES, HINGES

    return {"pieces": list(db.scalars(select(StructurePiece).order_by(StructurePiece.code))), "PER": PER,
            "CONDITIONS": CONDITIONS, "DOOR_TYPES": DOOR_TYPES, "HINGES": HINGES}


def _save_kind(db: Session, k: StructureKind, data: dict) -> None:
    comp = data.pop("composition")
    data.pop("look_code", None)
    for key, v in data.items():
        setattr(k, key, v)
    k.pieces = [StructureKindPiece(piece_id=pid, qty=q, per=per, color=col) for pid, q, per, col in comp]
    db.flush()
    # estruturas do tipo: o nome do tipo acompanha (o cálculo e o 3D leem o nome)
    for st in db.scalars(select(StructureType).where(StructureType.kind_id == k.id)):
        st.kind = k.name
    db.commit()
    refresh_floor(db)


@router.get("/structure-kinds")
def list_kinds(request: Request, q: str = "", sort: str = "", dir: str = "", page: int = 1, db: Session = Depends(get_db)):
    stmt = text_search(select(StructureKind).options(
        selectinload(StructureKind.pieces).selectinload(StructureKindPiece.piece)), q, StructureKind.name)
    stmt, srt = apply_sort(stmt, sort, dir, {"name": StructureKind.name}, default="name", tiebreak=StructureKind.id)
    from services.appearance import model_choices

    from services.structure_kinds import CONDITIONS, DOOR_TYPES

    return render(request, "structure_kinds/list.html", page=paginate(db, stmt, page), q=q, sort=srt,
                  usage=_kind_usage(db), models=dict(model_choices("struct")), PER=PER, CONDITIONS=CONDITIONS,
                  DOOR_TYPES=DOOR_TYPES)


def _kind_data(k: StructureKind) -> dict:
    """Dados do formulário do tipo (editar e duplicar)."""
    from services.appearance import code_text

    data = {key: getattr(k, key) for key in ("name", "floor", "shared_sides", "unit_modules", "pitch_cm", "beam_cm", "column_cm", "notes", "look_model", "condition",
                                              "door_type", "door_leaves", "door_hinge", "door_angle", "door_time_s")}
    data["composition"] = [(p.piece_id, p.qty, p.per, p.color) for p in k.pieces]
    data["look_code"] = code_text(k.appearance)
    return data


@router.get("/structure-kinds/new")
def new_kind(request: Request, copy: int = 0, db: Session = Depends(get_db)):
    from routers.common import copy_name

    src = db.get(StructureKind, copy) if copy else None  # Duplicar: composição, porta e aparência vêm junto
    if src is not None:
        data = _kind_data(src)
        data["name"] = copy_name(src.name, 40)
        return render(request, "structure_kinds/form.html", item=None, data=data, errors={}, copy_of=src.name,
                      **_kind_ctx(db))
    return render(request, "structure_kinds/form.html", item=None, data={"composition": []}, errors={}, **_kind_ctx(db))


@router.post("/structure-kinds/new")
def create_kind(request: Request, form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    errors, data = _kind_validate(db, form, None)
    if errors:
        return render(request, "structure_kinds/form.html", status_code=422, item=None, data=data, errors=errors, **_kind_ctx(db))
    k = StructureKind(name=data["name"])
    db.add(k)
    _save_kind(db, k, data)
    back = str(form.get("back") or "")
    return redirect(back if back.startswith("/structure") else "/structure-kinds", _("Tipo de estrutura {name} criado.", name=k.name))


@router.get("/structure-kinds/{kid}/edit")
def edit_kind(kid: int, request: Request, db: Session = Depends(get_db)):
    k = db.get(StructureKind, kid)
    if not k:
        return redirect("/structure-kinds", _("Tipo de estrutura não encontrado."), "danger")
    data = _kind_data(k)
    return render(request, "structure_kinds/form.html", item=k, data=data, errors={}, usage=_kind_usage(db).get(k.id, 0), affected=_kind_affected(db, k.id),
                  **_kind_ctx(db))


@router.post("/structure-kinds/{kid}/edit")
def update_kind(kid: int, request: Request, form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    k = db.get(StructureKind, kid)
    if not k:
        return redirect("/structure-kinds", _("Tipo de estrutura não encontrado."), "danger")
    errors, data = _kind_validate(db, form, kid)
    if errors:
        return render(request, "structure_kinds/form.html", status_code=422, item=k, data=data, errors=errors,
                      usage=_kind_usage(db).get(k.id, 0), affected=_kind_affected(db, k.id), **_kind_ctx(db))
    _save_kind(db, k, data)
    msg = _("Tipo de estrutura {name} atualizado.", name=k.name)
    n = sum(len(g["bays"]) for g in _kind_affected(db, k.id))
    if n:  # espessura, coluna, desenho e porta são lidos do tipo: a planta e o 3D já mostram o novo
        msg += " " + _("{n} módulo(s) com este tipo atualizados na planta e no 3D.", n=n)
    return redirect("/structure-kinds", msg)


def _kind_affected(db: Session, kid: int) -> list[dict]:
    """Módulos das estruturas deste tipo (structure_service.affected_bays)."""
    from services.structure_service import affected_bays

    return affected_bays(db, list(db.scalars(select(StructureType.id).where(StructureType.kind_id == kid))))


@router.post("/structure-kinds/{kid}/delete")
def delete_kind(kid: int, db: Session = Depends(get_db)):
    k = db.get(StructureKind, kid)
    if not k:
        return redirect("/structure-kinds", _("Tipo de estrutura não encontrado."), "danger")
    n = _kind_usage(db).get(k.id, 0)
    if n:
        return redirect("/structure-kinds", _("{n} estrutura(s) são do tipo {name}: troque o tipo delas antes de excluir.", n=n, name=k.name), "danger")
    name = k.name
    db.delete(k)
    db.commit()
    refresh_floor(db)
    return redirect("/structure-kinds", _("Tipo de estrutura {name} excluído.", name=name))
