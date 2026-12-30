"""Plano de ocupação X%: max level de cada SKU para que as bins que ele ocupa fiquem com X% do volume
(services/occupancy_plan.py)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.datastructures import FormData

from database import get_db
from models import Branch
from routers.common import form_data, redirect, render, to_int
from services.demand_rate import NEW_MIN_DAYS
from services.i18n import N_, _
from services.plan_params import DEFAULTS, errors_of, mean_args, positive, same, saved

router = APIRouter(prefix="/optimization/occupancy", tags=[N_("Plano de ocupação")])
KEYS = ("branch_id", "warehouse_id", "q", "sku", "material", "abc", "pqr", "idle")
OPTIONS = {"only_increase": "1", "round_packs": "1", "unitization": "branch"}  # só deste plano: não são salvos na filial
CHECKS = ("only_increase", "round_packs")


def _params(src, branch) -> tuple[dict, dict, list[str]]:
    """Filtros, valores do formulário e erros. Antes de gerar o plano (ou ao trocar de filial), valem os da filial."""
    filters = {k: str(src.get(k) or "") for k in KEYS}
    run = bool(src.get("run"))
    given = lambda k: src.get(k) if run or k in OPTIONS else None  # noqa: E731
    # caixa desmarcada não vem no formulário; os outros campos só faltam em endereços salvos antes de eles existirem
    raw = {k: str(given(k) if given(k) is not None else ("" if run and k in CHECKS else v))
           for k, v in {**saved(branch), **OPTIONS}.items()}
    if raw["avg"] not in ("adj", "simple"):
        raw["avg"] = "adj"
    if raw["unitization"] not in ("branch", "off", "cases", "full"):
        raw["unitization"] = "branch"
    return filters, raw, errors_of(raw)


def _branch(db: Session, value) -> Branch | None:
    return db.scalar(select(Branch).where(Branch.id == (to_int(value) or 0)))


def _plan(db: Session, filters: dict, raw: dict):
    from routers.optimization import _scope_ids, scope_products
    from services.occupancy_plan import build

    ids = _scope_ids(db, {**{k: "" for k in ("occupied", "bin_type_id")}, **filters})
    on = lambda k: raw.get(k) in ("1", "on", "true")  # noqa: E731
    return build(db, int(filters["branch_id"]), ids, float(raw["target"].replace(",", ".")),
                 only_increase=on("only_increase"), round_packs=on("round_packs"), days=to_int(raw["days"]) or 30,
                 unit_run=raw["unitization"], cover_days=positive(raw["cover_days"]),
                 products=scope_products(db, filters), **mean_args(raw))


@router.get("")
def occupancy_page(request: Request, db: Session = Depends(get_db)):
    qp = request.query_params
    branches = list(db.scalars(select(Branch).order_by(Branch.code)))
    br = _branch(db, qp.get("branch_id")) if qp.get("branch_id") else next(iter(branches), None)
    filters, raw, errors = _params(qp, br)
    if br is not None:
        filters["branch_id"] = str(br.id)
    plan = None
    if qp.get("run") and not errors and to_int(filters["branch_id"]):
        try:
            plan = _plan(db, filters, raw)
        except ValueError as exc:  # curvas sem histórico
            errors.append(str(exc))
        db.rollback()  # o cálculo não grava nada (o conteúdo presumido é refeito quando preciso)
    from services.branch_insights import unit_label
    from services.occupancy_plan import TRUST

    stored = saved(br)
    return render(request, "occupancy/plan.html", stored=stored, is_saved=same(raw, stored),
                  is_default=br is None or not br.plan_params, defaults=DEFAULTS, filters=filters, raw=raw, errors=errors, plan=plan,
                  branches=branches, warehouses=list(br.warehouses) if br is not None else [], branch=br,
                  unit_label=unit_label, new_min_days=NEW_MIN_DAYS, trust=TRUST)


@router.get("/plan.xlsx")
def occupancy_xlsx(request: Request, db: Session = Depends(get_db)):
    from services.occupancy_plan import to_xlsx

    filters, raw, errors = _params(request.query_params, _branch(db, request.query_params.get("branch_id")))
    if errors or not to_int(filters["branch_id"]):
        return redirect("/optimization/occupancy", " ".join(errors) or _("Escolha a filial."), "danger")
    try:
        plan = _plan(db, filters, raw)
    except ValueError as exc:
        return redirect("/optimization/occupancy", str(exc), "danger")
    db.rollback()
    br = db.get(Branch, int(filters["branch_id"]))
    title = _("Plano de ocupação {p}% — {branch}", p=raw["target"], branch=br.code if br else "")
    return Response(to_xlsx(plan, title), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="plano_ocupacao_{raw["target"]}.xlsx"'})


@router.post("/params")
def occupancy_params(form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    """Salva na filial os parâmetros do formulário (ou volta aos padrões, com action = reset)."""
    from urllib.parse import urlencode

    br = _branch(db, form.get("branch_id"))
    if br is None:
        return redirect("/optimization/occupancy", _("Escolha a filial."), "danger")
    filters, raw, errors = _params({**form, "run": "1"}, br)
    home = f"/optimization/occupancy?branch_id={br.id}"
    if form.get("action") == "reset":
        br.plan_params = None
        db.commit()
        return redirect(home, _("Parâmetros da filial {code} de volta aos padrões.", code=br.code))
    back = "/optimization/occupancy?" + urlencode({**filters, **raw, "run": "1"})
    if errors:
        return redirect(back, " ".join(errors), "danger")
    br.plan_params = {k: raw[k].strip() for k in DEFAULTS}
    db.commit()
    # com um plano na tela, ele continua nela
    return redirect(back if form.get("has_plan") else home + "&" + urlencode({k: v for k, v in filters.items() if k != "branch_id"}),
                    _("Parâmetros salvos para a filial {code}. A Demanda e a Análise do item usam a mesma média.", code=br.code))


@router.post("/apply")
def occupancy_apply(form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    """Grava os max levels sugeridos (dos SKUs marcados, ou de todos) na política de estoque da filial."""
    from urllib.parse import urlencode

    from services.occupancy_plan import apply

    src = {k[2:]: v for k, v in form.items() if k.startswith("p_")}
    filters, raw, errors = _params({**src, "run": "1"}, _branch(db, src.get("branch_id")))
    back = "/optimization/occupancy?" + urlencode({**filters, **raw, "run": "1"})
    if errors or not to_int(filters["branch_id"]):
        return redirect(back, " ".join(errors) or _("Escolha a filial."), "danger")
    try:
        plan = _plan(db, filters, raw)
    except ValueError as exc:
        db.rollback()
        return redirect(back, str(exc), "danger")
    only = None if form.get("scope") == "all" else {i for i in (to_int(v) for v in form.getlist("ids")) if i}
    if only is not None and not only:
        db.rollback()
        return redirect(back, _("Marque ao menos um SKU (ou escolha aplicar em todos)."), "warning")
    n = apply(db, int(filters["branch_id"]), plan["rows"], only)
    db.commit()
    bad = sorted(r.sku for r in plan["rows"] if r.conflict and (only is None or r.product_id in only))
    msg = _("Max level atualizado em {n} SKU(s) na política de estoque da filial.", n=n)
    if bad:
        msg += " " + _("{n} SKU(s) não foram gravados: o min level passa do que cabe nas bins ({v}).", n=len(bad),
                       v=", ".join(bad[:8]) + ("…" if len(bad) > 8 else ""))
    return redirect(back, msg, "warning" if bad else "success")
