"""Edição visual no mapa do estoque (JSON): bins do endereço, mover bins, excluir endereço, nível, lote e desfazer.
As regras ficam em services/map_edit.py; cada resposta traz a mensagem, o nível da mensagem e o desfazer disponível."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from database import get_db
from services import map_edit
from services.i18n import N_

router = APIRouter(prefix="/layout/edit", tags=[N_("Mapa do estoque")])


async def _body(request: Request) -> dict:
    try:
        d = await request.json()
    except Exception:  # noqa: BLE001 — corpo vazio ou inválido
        d = {}
    return d if isinstance(d, dict) else {}


def _out(res: tuple[str, str]) -> JSONResponse:
    """level "confirm": nada foi feito; a tela pergunta e reenvia com a confirmação (409)."""
    msg, level = res
    status = 400 if level == "danger" else 409 if level == "confirm" else 200
    return JSONResponse({"msg": msg, "level": level, "ok": level not in ("danger", "confirm"),
                         "confirm": level == "confirm", "undo": map_edit.undo_info()}, status_code=status)


@router.post("/bins")
async def edit_bins(request: Request, db: Session = Depends(get_db)):
    d = await _body(request)
    return _out(map_edit.adjust_bins(db, d.get("location_id"), d.get("type_id"), d.get("level") or "",
                                     int(d.get("delta") or 0)))


@router.post("/move")
async def edit_move(request: Request, db: Session = Depends(get_db)):
    d = await _body(request)
    return _out(map_edit.move_bins(db, d.get("location_id"), d.get("type_id"), d.get("from_level") or "",
                                   d.get("to_location_id"), d.get("to_level") or "", int(d.get("qty") or 0)))


@router.post("/location/delete")
async def edit_location_delete(request: Request, db: Session = Depends(get_db)):
    d = await _body(request)
    return _out(map_edit.delete_location(db, d.get("location_id"), bool(d.get("keep_items"))))


@router.post("/location/rename")
async def edit_location_rename(request: Request, db: Session = Depends(get_db)):
    d = await _body(request)
    fields = {k: d.get(k) for k in map_edit.SEG_KEYS if k in d}
    return _out(map_edit.rename_location(db, d.get("location_id"), fields, bool(d.get("confirm_stock"))))


@router.post("/level")
async def edit_level(request: Request, db: Session = Depends(get_db)):
    d = await _body(request)
    caps = d.get("caps") if isinstance(d.get("caps"), dict) else {}
    return _out(map_edit.update_level(db, d.get("sl_id"), caps, d.get("height", "__keep__"), d.get("notes")))


@router.post("/level/delete")
async def edit_level_delete(request: Request, db: Session = Depends(get_db)):
    d = await _body(request)
    return _out(map_edit.delete_level(db, d.get("sl_id")))


@router.post("/batch")
async def edit_batch(request: Request, db: Session = Depends(get_db)):
    d = await _body(request)
    ids = d.get("ids") if isinstance(d.get("ids"), list) else []
    return _out(map_edit.batch(db, ids, str(d.get("action") or ""), d.get("type_id"), int(d.get("qty") or 1),
                               bool(d.get("keep_items"))))


@router.post("/undo")
async def edit_undo(db: Session = Depends(get_db)):
    return _out(map_edit.undo(db))


@router.get("/undo")
def edit_undo_info():
    return JSONResponse(map_edit.undo_info())
