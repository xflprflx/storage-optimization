"""Edição visual no mapa do estoque (JSON): bins do endereço, mover bins, excluir endereço, nível, lote e desfazer.
As regras ficam em services/map_edit.py; cada resposta traz a mensagem, o nível da mensagem e o desfazer disponível."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from database import get_db
from services import map_edit
from services.i18n import N_, _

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
    return _out(map_edit.update_level(db, d.get("sl_id"), caps, d.get("height", "__keep__"), d.get("notes"),
                                      d["direct"] if isinstance(d.get("direct"), bool) else None))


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


def _bays(db: Session, d: dict) -> list[tuple]:
    bays = d.get("bays") if isinstance(d.get("bays"), list) else [[d.get("aisle"), d.get("bay")]]
    return map_edit.parse_bays(db, d.get("branch_id"), d.get("warehouse_id"), bays)


@router.get("/bay")
def edit_bay_info(branch_id: str = "", warehouse_id: str = "", aisle: str = "", bay: str = "",
                  db: Session = Depends(get_db)):
    bays = map_edit.parse_bays(db, branch_id, warehouse_id, [[aisle, bay]])
    if not bays:
        return JSONResponse({"msg": _("Estante não encontrada."), "level": "danger", "ok": False}, status_code=404)
    return JSONResponse(map_edit.bay_info(db, bays[0]))


@router.post("/bay/structure")
async def edit_bay_structure(request: Request, db: Session = Depends(get_db)):
    d = await _body(request)
    return _out(map_edit.bay_structure(
        db, _bays(db, d), d.get("structure_id"), first_level=d.get("first_level"), top_gap=d.get("top_gap"),
        set_heights=bool(d.get("set_heights", True)), create_levels=bool(d.get("create_levels")),
        clear_manual=bool(d.get("clear_manual")), confirm_spill=bool(d.get("confirm_spill"))))


@router.post("/bay/locks")
async def edit_bay_locks(request: Request, db: Session = Depends(get_db)):
    d = await _body(request)
    return _out(map_edit.bay_locks(db, _bays(db, d), bool(d.get("fixed")), bool(d.get("no_recompose")),
                                   d.get("reason_id")))


@router.post("/bay/level")
async def edit_bay_level(request: Request, db: Session = Depends(get_db)):
    d = await _body(request)
    bays = _bays(db, d)
    if not bays:
        return _out((_("Estante não encontrada."), "danger"))
    return _out(map_edit.add_level(db, bays[0], str(d.get("code") or ""), d.get("height"), str(d.get("notes") or "")))


@router.post("/bay/product")
async def edit_bay_product(request: Request, db: Session = Depends(get_db)):
    d = await _body(request)
    bays = _bays(db, d)
    if not bays:
        return _out((_("Estante não encontrada."), "danger"))
    return _out(map_edit.add_product(db, bays[0], str(d.get("sku") or ""), d.get("items"), bool(d.get("confirm_range"))))


@router.get("/direct-level")
def edit_direct_level_info(location_id: str = "", db: Session = Depends(get_db)):
    return JSONResponse(map_edit.direct_levels_info(db, location_id))


@router.post("/direct-level")
async def edit_direct_level(request: Request, db: Session = Depends(get_db)):
    d = await _body(request)
    return _out(map_edit.set_direct_level(db, d.get("location_id"), str(d.get("level") or ""), bool(d.get("on", True))))


@router.post("/bay/save-model")
async def edit_bay_save_model(request: Request, db: Session = Depends(get_db)):
    d = await _body(request)
    bays = _bays(db, d)
    if not bays:
        return _out((_("Estante não encontrada."), "danger"))
    return _out(map_edit.save_as_structure(db, bays[0], str(d.get("code") or ""), str(d.get("name") or "")))


@router.post("/undo")
async def edit_undo(db: Session = Depends(get_db)):
    return _out(map_edit.undo(db))


@router.get("/undo")
def edit_undo_info():
    return JSONResponse(map_edit.undo_info())
