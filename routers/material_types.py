"""Tipos de material dos produtos e quais permitem aumentar o max level no plano de ocupação."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session
from starlette.datastructures import FormData

from database import get_db
from routers.common import form_data, redirect, render
from services.i18n import N_, _
from services.material_service import clean_material, material_rules, save_material_rules

router = APIRouter(prefix="/material-types", tags=[N_("Tipos de material")])


@router.get("")
def list_material_types(request: Request, db: Session = Depends(get_db)):
    return render(request, "material_types/list.html", rows=material_rules(db))


@router.post("")
def save_material_types(form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    """`names`: os tipos mostrados na tela; `allow`: os marcados (o que não estava na tela não muda)."""
    allowed = {clean_material(v) for v in form.getlist("allow")}
    n = save_material_rules(db, {name: name in allowed for name in map(clean_material, form.getlist("names"))})
    db.commit()
    return redirect("/material-types", _("{n} tipo(s) de material atualizado(s).", n=n))
