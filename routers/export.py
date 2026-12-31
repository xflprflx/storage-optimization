"""Exportar uma tabela que o navegador leu da tela (sem paginação, montada no JavaScript ou de um resultado de envio)."""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from services import table_export as tx
from services.i18n import N_, _

router = APIRouter(prefix="/export", tags=[N_("Exportar")])
MAX_ROWS, MAX_COLS, MAX_CELL = 100_000, 200, 32_000


@router.post("/table")
async def export_table(request: Request):
    try:
        body = await request.json()
        fmt = body.get("fmt")
        rows = body.get("rows") or []
        head = int(body.get("head") or 0)
        title = str(body.get("title") or "")[:120]
        if fmt not in tx.FORMATS or not isinstance(rows, list) or len(rows) > MAX_ROWS:
            raise ValueError
        kinds = body.get("kinds") or {}  # {"linha,coluna": "num" | "code"}: o que a tela diz da célula
        rows = [[tx.Cell(str(c)[:MAX_CELL], str(kinds.get(f"{i},{j}") or "")) for j, c in enumerate(r[:MAX_COLS])]
                for i, r in enumerate(rows) if isinstance(r, list)]
    except (ValueError, TypeError, AttributeError):
        return JSONResponse({"error": _("Tabela inválida para exportar.")}, status_code=422)
    rows = tx.clean(rows, head)
    if not rows:
        return JSONResponse({"error": _("A tabela está vazia.")}, status_code=422)
    return tx.response(rows, min(max(head, 0), len(rows)), fmt, title)
