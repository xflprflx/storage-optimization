"""CRUD dos Modelos de estrutura: a especificação (frente, profundidade, altura, níveis, vão) que várias estantes
físicas seguem — no projeto de filial nova e nas estantes dos depósitos existentes."""
from __future__ import annotations

from decimal import Decimal

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.datastructures import FormData

from database import get_db
from models import StructureType
from routers.common import FormErrors, apply_sort, f_dec, f_int, f_str, form_data, paginate, redirect, render, text_search
from services.addressing import normalize_code
from services.i18n import N_, _

router = APIRouter(prefix="/structures", tags=[N_("Modelos de estrutura")])

FLOOR_KIND = N_("Palete no chão")  # paletes direto no piso (empilhados por nível), sem montantes nem longarinas


def _kinds(db: Session):
    """Tipos de estrutura do cadastro (o dropdown do formulário)."""
    from services.structure_kinds import kinds

    return kinds(db)
NUM_FIELDS = (  # chave, rótulo, obrigatório
    ("width", N_("Frente do módulo"), True),
    ("depth", N_("Profundidade"), True),
    ("height", N_("Altura total"), True),
    ("level_height", N_("Vão útil por nível"), True),
    ("max_load", N_("Carga máxima por nível"), False),
    ("cost", N_("Custo por módulo"), False),
    ("golden_from", N_("Zona de ouro — início"), False),
    ("golden_to", N_("Zona de ouro — fim"), False),
    ("first_level_cm", N_("Altura do 1º nível"), False),
)


def _validate(db: Session, form: FormData, sid: int | None):
    errors = FormErrors()
    data = {"code": normalize_code(f_str(form, "code")), "name": f_str(form, "name", 150),
            "notes": f_str(form, "notes", 200)}
    from models import StructureKind

    kid = str(form.get("kind_id") or "")
    kind = db.get(StructureKind, int(kid)) if kid.isdigit() else None
    if kind is None:
        errors.add("kind_id", _("Escolha o tipo de estrutura (cadastre em Tipos de estrutura)."))
    data["kind_id"], data["kind"] = (kind.id, kind.name) if kind is not None else (None, "")
    if not data["code"]:
        errors.add("code", _("Código é obrigatório."))
    elif len(data["code"]) > 30:
        errors.add("code", _("Código deve ter no máximo 30 caracteres."))
    else:
        stmt = select(StructureType.id).where(StructureType.code == data["code"])
        if sid:
            stmt = stmt.where(StructureType.id != sid)
        if db.scalar(stmt):
            errors.add("code", _("Já existe um modelo com o código {code}.", code=data['code']))
    if not data["name"]:
        errors.add("name", _("Nome é obrigatório."))
    for key, label, req in NUM_FIELDS:
        val = f_dec(form, key, errors, label)
        if val is None and req and not errors.get(key):
            errors.add(key, _("{label}: obrigatório.", label=label))
        elif val is not None and val == 0 and key not in ("cost", "golden_from", "first_level_cm"):
            errors.add(key, _("{label}: deve ser maior que zero.", label=label))
        data[key] = val
    data["levels"] = f_int(form, "levels")
    if not data["levels"] or data["levels"] < 1:
        errors.add("levels", _("Nº de níveis: inteiro maior que zero."))
    gf, gt = data.get("golden_from"), data.get("golden_to")
    if (gf is None) != (gt is None):
        errors.add("golden_to", _("Zona de ouro: informe início e fim (ou deixe os dois vazios)."))
    elif gf is not None and gt <= gf:
        errors.add("golden_to", _("Zona de ouro: o fim deve ser maior que o início."))
    elif gf is not None and data.get("height") and gt > data["height"]:
        errors.add("golden_to", _("Zona de ouro: o fim passa da altura total ({height} cm).", height=data['height']))
    # vão de cada nível (opcional): "40; 40; 35" de baixo para cima; faltando, o vão útil vale para os de cima
    raw = f_str(form, "level_heights", 400)
    by = str(form.get("levels_by") or "")
    by_z = (by or ("z" if not raw.strip() else "vao")) == "z" and bool(f_str(form, "level_z", 600).strip())
    data["levels_by"] = by
    # pela altura de cada nível, os vãos são calculados na tela a partir delas: um vão inválido é erro das alturas
    vao_errors = FormErrors() if by_z else errors
    hs = []
    for part in [p_ for p_ in raw.replace(",", ".").replace("/", ";").replace(" ", ";").split(";") if p_.strip()]:
        try:
            v = float(part)
        except ValueError:
            vao_errors.add("level_heights", _("Vão por nível inválido: {part}.", part=f"{part!r}"))
            break
        if v <= 0:
            vao_errors.add("level_heights", _("Vão por nível: os valores devem ser maiores que zero."))
            break
        hs.append(round(v, 2))
    if not by_z and data["levels"] and len(hs) > data["levels"]:
        errors.add("level_heights", _("Foram informados {len} vãos para {levels} níveis.", len=len(hs), levels=data['levels']))
    data["level_heights"] = hs or None
    beam = float(kind.beam_cm) if kind is not None and kind.beam_cm else 0.0
    # o outro jeito de informar os níveis: a altura de cada um a partir do piso (medida na estrutura montada); vira o
    # 1º nível + o vão de cada um (a distância até o de cima − a espessura do nível do tipo)
    zs = _levels_z(form, errors)
    data["level_z"] = [f"{z:g}" for z in zs]
    if zs and by_z and not errors.get("level_z"):
        _from_z(data, zs, beam, errors)
        hs = data["level_heights"] or []
    base = float(data.get("first_level_cm") or 0)
    if not errors and data["levels"] and data.get("level_height") and data.get("height"):
        vs = [hs[i] if i < len(hs) else float(data["level_height"]) for i in range(data["levels"])]
        from services.site_planner import level_top

        top, H = level_top(base, vs, beam), float(data["height"])
        if top > H + 1e-6:
            what = _("os vãos por nível") if hs else _("{levels} níveis × vão {level_height} cm", levels=data['levels'], level_height=data['level_height'])
            calc = _("1º nível a {base} cm + {what} ({sum} cm) + {n} × espessura do nível {beam} cm = {v} cm: passa da altura total ({height} cm) em {over} cm. Confira as medidas na estrutura montada.",
                     base=f"{base:g}", what=what, sum=f"{sum(vs):g}", n=len(vs) - 1, beam=f"{beam:g}", v=f"{top:g}",
                     height=f"{H:g}", over=f"{top - H:g}")
            errors.add("level_z" if by_z and zs else "level_heights" if hs else "level_height", calc)
    return errors, data


def _levels_z(form: FormData, errors: FormErrors) -> list[float]:
    """Altura de cada nível a partir do piso ("6; 30; 54"), de baixo para cima."""
    raw = f_str(form, "level_z", 600)
    out: list[float] = []
    for part in [p_ for p_ in raw.replace(",", ".").replace("/", ";").replace(" ", ";").split(";") if p_.strip()]:
        try:
            v = float(part)
        except ValueError:
            errors.add("level_z", _("Altura do nível inválida: {part}.", part=f"{part!r}"))
            return []
        if v < 0 or (out and v <= out[-1]):
            errors.add("level_z", _("Altura dos níveis: de baixo para cima, cada uma maior que a de baixo."))
            return []
        out.append(round(v, 2))
    return out


def _from_z(data: dict, zs: list[float], beam: float, errors: FormErrors) -> None:
    """Níveis pela altura de cada um: 1º nível = a altura do primeiro; vão = a distância até o de cima − a espessura do
    nível; o de cima fica com o vão útil (ou, sem ele, até o topo da estrutura)."""
    vs = []
    for a, b in zip(zs, zs[1:]):
        v = round(b - a - beam, 2)
        if v <= 0:
            errors.add("level_z", _("Os níveis a {a} e {b} cm não têm vão: a distância entre eles ({d} cm) não passa da espessura do nível do tipo ({beam} cm).",
                                    a=f"{a:g}", b=f"{b:g}", d=f"{b - a:g}", beam=f"{beam:g}"))
            return
        vs.append(v)
    H = float(data.get("height") or 0)
    last = float(data["level_height"]) if data.get("level_height") else round(H - zs[-1], 2)
    if last <= 0:
        errors.add("level_z", _("O último nível ({z} cm) está no topo da estrutura ({height} cm) ou acima dele.", z=f"{zs[-1]:g}", height=f"{H:g}"))
        return
    vs.append(last)
    data["first_level_cm"] = Decimal(str(zs[0]))
    data["levels"] = len(zs)
    data["level_heights"] = vs
    if not data.get("level_height"):
        data["level_height"] = Decimal(str(last))
    for k in ("levels", "level_height", "level_heights"):
        errors.pop(k, None)


@router.get("")
def list_structures(request: Request, q: str = "", sort: str = "", dir: str = "", page: int = 1,
                    db: Session = Depends(get_db)):
    stmt = text_search(select(StructureType), q, StructureType.code, StructureType.name, StructureType.kind)
    stmt, srt = apply_sort(stmt, sort, dir, {
        "code": StructureType.code, "name": StructureType.name, "kind": StructureType.kind,
        "width": StructureType.width, "depth": StructureType.depth, "height": StructureType.height,
        "levels": StructureType.levels, "level_height": StructureType.level_height, "cost": StructureType.cost,
    }, default="code", tiebreak=StructureType.id)
    from services.structure_service import usage_counts

    return render(request, "structures/list.html", page=paginate(db, stmt, page), q=q, sort=srt, usage=usage_counts(db))


def _structure_data(db: Session, st: StructureType) -> dict:
    """Dados do formulário do modelo (editar e duplicar)."""
    data = {k: getattr(st, k) for k in ("code", "name", "kind", "kind_id", "notes", "levels", "level_heights")
            + tuple(f[0] for f in NUM_FIELDS)}
    from services.site_planner import level_bases
    from services.structure_kinds import beam_of

    data["level_z"] = [f"{z:g}" for z in level_bases(float(st.first_level_cm or 0), st.vaos(), beam_of(db, st))]
    return data


@router.get("/new")
def new_structure(request: Request, copy: int = 0, db: Session = Depends(get_db)):
    from services.structure_kinds import kinds

    ks = kinds(db)
    src = db.get(StructureType, copy) if copy else None  # Duplicar: medidas, níveis e tipo vêm junto; o código, não
    if src is not None:
        data = _structure_data(db, src)
        data["code"] = ""
        return render(request, "structures/form.html", item=None, data=data, errors={}, kinds=ks, copy_of=src.code)
    first = next((k for k in ks if k.name == _("Estante")), ks[0] if ks else None)
    return render(request, "structures/form.html", item=None, data={"kind_id": first.id if first else None}, errors={},
                  kinds=ks)


@router.post("/new")
def create_structure(request: Request, form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    errors, data = _validate(db, form, None)
    if errors:
        return render(request, "structures/form.html", status_code=422, item=None, data=data, errors=errors,
                      kinds=_kinds(db))
    st = StructureType(**{k: v for k, v in data.items() if k not in ("level_z", "levels_by")})
    db.add(st)
    db.commit()
    back = form.get("back") or "/structures"
    return redirect(back if back.startswith("/") else "/structures", _("Modelo {code} criado.", code=st.code))


@router.get("/{sid}/edit")
def edit_structure(sid: int, request: Request, db: Session = Depends(get_db)):
    st = db.get(StructureType, sid)
    if not st:
        return redirect("/structures", _("Estrutura não encontrada."), "danger")
    data = _structure_data(db, st)
    return render(request, "structures/form.html", item=st, data=data, errors={}, kinds=_kinds(db),
                  affected=_affected(db, st.id))


@router.post("/{sid}/edit")
def update_structure(sid: int, request: Request, form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    st = db.get(StructureType, sid)
    if not st:
        return redirect("/structures", _("Estrutura não encontrada."), "danger")
    errors, data = _validate(db, form, sid)
    if errors:
        return render(request, "structures/form.html", status_code=422, item=st, data=data, errors=errors,
                      kinds=_kinds(db), affected=_affected(db, st.id))
    old_vaos, old_depth = st.vaos(), float(st.depth)
    for k, v in data.items():
        if k not in ("level_z", "levels_by"):  # só no formulário: vira o 1º nível + os vãos
            setattr(st, k, v)
    db.flush()
    from services.structure_service import recalc_capacities, sync_structure

    # medidas novas: os níveis das estantes com este modelo acompanham (planta, 3D e capacidade)
    s = sync_structure(db, st, old_vaos, old_depth)
    n = s["caps"] + recalc_capacities(db, structure_ids=[st.id])
    db.commit()
    msg = _("Modelo {code} atualizado.", code=st.code)
    if s["bays"]:
        if s["updated"] or s["created"] or s["removed"]:
            msg += " " + _("{bays} módulo(s) com este modelo atualizados na planta e no 3D: {updated} nível(is) com o vão novo, {created} criado(s), {removed} removido(s).",
                           bays=s["bays"], updated=s["updated"], created=s["created"], removed=s["removed"])
        else:
            msg += " " + _("{n} módulo(s) com este modelo atualizados na planta e no 3D.", n=s["bays"])
        if s["kept"]:
            msg += " " + _("{n} nível(is) com vão próprio (ex.: recomposição) mantido(s).", n=s["kept"])
        if s.get("rows"):
            msg += " " + _("{n} fileira(s) da planta acompanharam a profundidade nova.", n=s["rows"])
        if s.get("rows_short"):
            msg += " " + _("{n} fileira(s) da planta estão mais rasas que a estrutura: ajuste a profundidade delas na planta.", n=s["rows_short"])
        if s["extra"]:
            msg += " " + _("{n} nível(is) acima dos níveis do modelo ficaram por ter endereços ou bins.", n=s["extra"])
    if n:
        msg += " " + _("Capacidade dos níveis recalculada nas estantes com este modelo ({n} alteração(ões)).", n=n)
    return redirect("/structures", msg)


def _affected(db: Session, sid: int) -> list[dict]:
    from services.structure_service import affected_bays

    return affected_bays(db, [sid])


@router.post("/{sid}/delete")
def delete_structure(sid: int, db: Session = Depends(get_db)):
    st = db.get(StructureType, sid)
    if not st:
        return redirect("/structures", _("Estrutura não encontrada."), "danger")
    from services.structure_service import usage_counts

    n = usage_counts(db).get(st.id, 0)
    if n:
        return redirect("/structures", _("O modelo {code} está em {n} estante(s). Remova-o das estantes em Capacidade dos níveis → Aplicar modelo → remover, antes de excluir.", code=st.code, n=n), "danger")
    from services.branch_scope import hidden_use

    if hidden_use(db, "structures", [st.id]):
        return redirect("/structures", _("O modelo {code} está em uso em filial que você não acessa e não foi excluído. Peça a um "
                                         "administrador da empresa.", code=st.code), "danger")
    code = st.code
    from services.structure_service import orphan_bay_structures

    for ln in orphan_bay_structures(db, [st.id]):  # estantes sem endereço que ainda apontavam para o modelo
        db.delete(ln)
    db.flush()
    db.delete(st)
    db.commit()
    return redirect("/structures", _("Modelo {code} excluído.", code=code))
