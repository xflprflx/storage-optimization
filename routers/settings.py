"""Configurações do sistema (endereços e tempos padrão da simulação de separação)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session
from starlette.datastructures import FormData

from database import get_db
from routers.common import form_data, redirect, render
from services import app_settings
from services.i18n import N_, _

router = APIRouter(prefix="/settings", tags=[N_("Configurações")])


@router.get("")
def settings_page(request: Request, db: Session = Depends(get_db)):
    app_settings.load(db)
    from services.branch_layout import EQUIP_LABELS

    return render(request, "settings.html", s={k: app_settings.get(k) for k in app_settings.DEFAULTS},
                  equip_labels=EQUIP_LABELS)


@router.post("")
def settings_save(form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    from services.file_reader import parse_decimal

    values = {"addr_sort": "alpha" if form.get("addr_sort") == "alpha" else "natural",
              "addr_zero_eq": form.get("addr_zero_eq") == "1"}
    bad = []
    for k, (lo, hi) in app_settings.SIM_LIMITS.items():  # tempos padrão da simulação
        try:
            v = parse_decimal(form.get(k))
        except ValueError:
            v = None
        if v is None or not (lo <= float(v) <= hi):
            bad.append(k)
            continue
        values[k] = float(v)
    try:  # caminhada 3D: velocidade do vídeo e câmera iniciais
        video = int(form.get("sim_video") or 10)
    except ValueError:
        video = 10
    values["sim_video"] = video if video in app_settings.SIM_VIDEO else 10
    values["sim_camera"] = form.get("sim_camera") if form.get("sim_camera") in app_settings.SIM_CAMERAS else "follow"
    lo, hi = app_settings.AISLE_LIMITS  # largura mínima do corredor por equipamento
    for e in app_settings.EQUIPS:
        try:
            v = parse_decimal(form.get(f"aisle_{e}"))
        except ValueError:
            v = None
        if v is None or not (lo <= float(v) <= hi):
            bad.append(f"aisle_{e}")
            continue
        values[f"aisle_{e}"] = float(v)
    values["aisle_equip"] = form.get("aisle_equip") if form.get("aisle_equip") in app_settings.EQUIPS else "cart"
    app_settings.save(db, values)
    if bad:
        return redirect("/settings", _("Configurações salvas, exceto valores fora dos limites (tempos de simulação ou largura mínima dos corredores)."), "warning")
    return redirect("/settings", _("Configurações salvas."))
