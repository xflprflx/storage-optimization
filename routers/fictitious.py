"""Filial fictícia: "Aplicar em Filial Fictícia" das otimizações (Por endereço e Pool).

- POST /optimization/fictitious/{address|pool}: aplica a rodada da tela numa cópia da filial em memória.
- GET  /optimization/fictitious/{token}: a tela, com as visões da cópia num quadro (mapa, 3D, antes e depois…).
- /optimization/fictitious/{token}/v/<tela>: a própria tela do sistema lendo a cópia (FictitiousMiddleware).
- POST /optimization/fictitious/{token}/close: descarta (a tela chama ao sair); /ping: a tela continua aberta.
"""
from __future__ import annotations

import re

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.datastructures import FormData

from database import get_db, use_engine
from routers.common import form_data, render, to_int
from services import fictitious
from services.i18n import N_, _

BASE = "/optimization/fictitious"
router = APIRouter(prefix=BASE, tags=[N_("Filial fictícia")])

# telas que a filial fictícia mostra (só consulta); as demais respondem que não fazem parte dela
VIEWS = re.compile(
    r"/layout|/layout/data|/layout/plan/3d|/layout/plan/(plan3d|levels3d|heat3d|routes3d)\.json"
    r"|/locations|/locations/\d+/edit|/stock|/insights(/cases)?|/products/\d+|/packing/(3d|data)"
    r"|/optimization/applies/\d+|/api/.+")
READ_POSTS = {"/packing/many"}  # leitura que vai por POST pelo tamanho do pedido (embalagens no 3D)
# endereços do sistema dentro das páginas e do JSON: passam a apontar para a cópia
_LINK = re.compile(r"""(["'`]|&#34;|&#39;|&quot;)/(?=(?:layout|locations|levels|stock|insights|products|packing|optimization|api|"""
                   r"""conformity|demand|imports|branches|warehouses|bin-types|structures|structure-kinds|packaging-models|"""
                   r"""packagings|bulk|export|bulk-delete|simulator|settings|material-types|standard-measures|lock-reasons)\b)""")
_PATH = re.compile(re.escape(BASE) + r"/([0-9a-f]{32})/v(/.*)")
# menu, edição e os links para telas de fora (sem href, ver _off): os botões somem, os demais ficam só como texto
_HEAD = """<style>
header.nk-top, .nk-side, #planLink, #undoForm, #rearrBtn, div:has(> .form-check > #editMode),
form[method="post"] button:not([type="button"]), a.btn[data-fict-off], a[data-fict-off]:has(.bi-arrow-left) { display: none !important; }
a[data-fict-off] { color: inherit; text-decoration: none; }
</style>"""


# --------------------------------------------------------------------------- #
# Criação
# --------------------------------------------------------------------------- #
def _message(request: Request, text: str, status: int = 200):
    return render(request, "optimization/fictitious.html", status_code=status, fic=None, message=text, tabs=[])


@router.post("/address")
def create_address(request: Request, form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    from routers.optimization import SCOPE_KEYS, _address_changes, _staging, address_scope, parse_params
    from services.optimization_service import apply
    from services.storage_check import address_alerts

    prm, raw, errors = parse_params(form)
    filters = {k: form.get(f"f_{k}", "") for k in SCOPE_KEYS}
    if errors:
        return _message(request, " ".join(errors))
    try:
        ids, donors = address_scope(db, filters, raw) if to_int(filters["branch_id"]) else ([], None)
    except ValueError as exc:
        return _message(request, str(exc))
    only = None
    if form.get("scope") != "all":
        only = {i for i in (to_int(v) for v in form.getlist("ids")) if i}
        if not only:
            return _message(request, _("Nenhum endereço selecionado."))

    def go(mem: Session, results) -> dict:
        alerts = address_alerts(mem, results, lambda ch: _address_changes(mem, results, prm, ch), _staging(raw))
        n = apply(mem, ids, prm, only, donors, results=results)
        return {"alerts": alerts, "text": _("Plano aplicado na cópia: {n} endereço(s) com as bins trocadas.", n=n)}

    return _create(request, db, form, "address", filters, ids, sorted(set(ids) | set(donors or [])), go)


@router.post("/pool")
def create_pool(request: Request, form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    from routers.optimization import SCOPE_KEYS, _staging, parse_pool_params, pool_scope
    from services.pool_service import apply_pool
    from services.storage_check import applied_alerts, pool_alerts

    prm, basis, raw, errors = parse_pool_params(form)
    filters = {k: form.get(f"f_{k}", "") for k in SCOPE_KEYS}
    if errors:
        return _message(request, " ".join(errors))
    try:
        ids, focus = pool_scope(db, filters, raw)
    except ValueError as exc:
        return _message(request, str(exc))
    only = None
    if form.get("scope") == "selected":
        only = {s for s in form.getlist("ids") if s}
        if not only:
            return _message(request, _("Nenhum SKU selecionado."))

    def go(mem: Session, results) -> dict:
        complete = form.get("scope") == "complete"
        # antes de o plano ser aceito; o saldo que fica fora de bin (só reserva sem bin não aparece em nenhuma tela)
        lacking: dict = {}
        for p in (p for r in results for p in r.plans):
            if p.shortage > p.staged and p.unplaced > 1e-6:
                lacking[p.sku] = lacking.get(p.sku, 0) + p.unplaced
        alerts = pool_alerts(mem, ids, results, _staging(raw))
        n, nl, applied, left = apply_pool(mem, ids, prm, basis, only, focus, results=results, complete_only=complete,
                                          partial=not complete)
        alerts = applied_alerts(alerts, results, applied)
        text = _("Plano aplicado na cópia: {n} SKU(s) movimentado(s) em {nl} endereço(s).", n=n, nl=nl)
        if complete:
            if left:
                text += " " + _("{n} SKU(s) ficaram de fora por falta de bin.", n=len(left))
            return {"text": text, "alerts": alerts}
        # plano incompleto: aplicado mesmo assim, só aqui. `left`: sem espaço nos níveis direto na estrutura (não saem do lugar)
        short = [(sku, q) for sku, q in lacking.items() if sku in applied]
        short += [(dp.sku, dp.qty) for r in results for dp in (r.direct or []) if dp.sku in left]
        return {"text": text, "short": sorted(short), "alerts": alerts}

    return _create(request, db, form, "pool", filters, ids, ids, go)


def _create(request: Request, db: Session, form: FormData, kind: str, filters: dict, ids: list, scope: list, go):
    from models import BranchLayout
    from services import run_store
    from services.apply_log import Recorder

    bid = to_int(filters["branch_id"])
    if not bid or not ids:
        return _message(request, _("Nenhum endereço no escopo."))
    run, why = run_store.load(db, str(form.get("rt") or ""), kind, ids)  # sempre a rodada que está na tela
    if run is None:
        return _message(request, why)
    run_id = to_int(form.get("run_id"))

    def apply(mem: Session, results) -> dict:
        rec = Recorder(mem, kind, bid, scope)
        rec.start()
        info = go(mem, results)
        log = rec.finish(run_id)
        info["log_id"] = log.id if log is not None else None
        info["warehouse_id"] = filters.get("warehouse_id") or ""
        info["plan"] = mem.scalar(select(BranchLayout.id).limit(1)) is not None
        return info

    try:
        fic = fictitious.create(db, bid, apply, run["results"], run_id)
    except ValueError as exc:  # o mesmo motivo que o Aplicar daria
        return _message(request, str(exc))
    return RedirectResponse(f"{BASE}/{fic.token}", status_code=303)


# --------------------------------------------------------------------------- #
# Tela
# --------------------------------------------------------------------------- #
@router.get("/{token}")
def view(token: str, request: Request):
    from models import Branch
    from database import SessionLocal

    fic = fictitious.get(token)
    if fic is None:
        return _message(request, _gone(), 410)
    with use_engine(fic.engine), SessionLocal() as mem:
        branch_name = mem.get(Branch, fic.branch_id).label
    wh = fic.info["warehouse_id"]
    q = f"branch_id={fic.branch_id}"
    root = f"{BASE}/{token}/v"
    plan_q = f"{q}&warehouse_id={wh}"
    tabs = [("bi-bricks", _("Mapa do estoque"), f"{root}/layout?{plan_q}" if wh else _first_map(fic, root))]
    if fic.info["plan"]:
        tabs.append(("bi-box", "3D", f"{root}/layout/plan/3d?{plan_q}"))
    if fic.info["log_id"]:
        tabs.append(("bi-bar-chart-steps", _("Antes e depois"), f"{root}/optimization/applies/{fic.info['log_id']}"))
    tabs += [("bi-geo-alt", _("Endereços"), f"{root}/locations?{plan_q}"), ("bi-boxes", _("Saldos"), f"{root}/stock?{plan_q}"),
             ("bi-clipboard-data", _("Raio-X da filial"), f"{root}/insights?{q}")]
    return render(request, "optimization/fictitious.html", fic=fic, branch_name=branch_name, message="", tabs=tabs, base=f"{BASE}/{token}")


def _first_map(fic, root: str) -> str:
    """O mapa sem armazém no escopo: o primeiro armazém da filial que tem endereços."""
    from database import SessionLocal
    from models import StorageLocation

    with use_engine(fic.engine), SessionLocal() as mem:
        row = mem.execute(select(StorageLocation.warehouse_id).order_by(StorageLocation.warehouse_id).limit(1)).first()
    return f"{root}/layout?branch_id={fic.branch_id}&warehouse_id={row[0] if row and row[0] else 'none'}"


def _gone() -> str:
    return _("Esta filial fictícia não existe mais: ela some ao sair da tela. Volte à otimização e clique de novo em "
             "\"Aplicar em Filial Fictícia\".")


@router.post("/{token}/close")
def close(token: str):
    fictitious.close(token)
    return Response(status_code=204)


@router.post("/{token}/ping")
def ping(token: str):
    return Response(status_code=204 if fictitious.get(token) else 410)


# --------------------------------------------------------------------------- #
# As telas do sistema lendo a cópia
# --------------------------------------------------------------------------- #
class FictitiousMiddleware:
    """/optimization/fictitious/{token}/v/<tela>: atende <tela> com as sessões do banco na cópia em memória, só para
    consulta, e troca os endereços da resposta para continuarem dentro da cópia. Roda depois do login (AuthMiddleware):
    a empresa, o usuário e as filiais permitidas valem do mesmo jeito."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        m = _PATH.fullmatch(scope.get("path") or "") if scope["type"] == "http" else None
        if m is None:
            return await self.inner(scope, receive, send)
        token, path = m.groups()
        request = Request(scope, receive)
        fic = fictitious.get(token)
        if fic is None:
            return await self._refuse(request, _gone(), 410)(scope, receive, send)
        method = scope["method"]
        if not (method in ("GET", "HEAD") and VIEWS.fullmatch(path)) and not (method == "POST" and path in READ_POSTS):
            text = (_("Esta tela não faz parte da filial fictícia.") if method in ("GET", "HEAD")
                    else _("A filial fictícia é só para visualização: nada pode ser alterado nela."))
            return await self._refuse(request, text, 403)(scope, receive, send)
        prefix = f"{BASE}/{token}/v"
        out: list[bytes] = []
        start: dict = {}

        async def capture(message):
            if message["type"] == "http.response.start":
                start.update(message)
            elif message["type"] == "http.response.body":
                out.append(message.get("body", b""))

        async with fic.lock:
            if fictitious.get(token) is None:  # fechada enquanto esperava a vez
                return await self._refuse(request, _gone(), 410)(scope, receive, send)
            with use_engine(fic.engine):
                await self.inner({**scope, "path": path, "raw_path": path.encode(), "fictitious": fic}, receive, capture)
        body, headers = b"".join(out), []
        ctype = dict(start["headers"]).get(b"content-type", b"")
        if ctype.startswith((b"text/html", b"application/json")):
            body = self._rewrite(body.decode("utf-8"), prefix, ctype.startswith(b"text/html")).encode("utf-8")
        for k, v in start["headers"]:
            if k.lower() == b"content-length":
                v = str(len(body)).encode()
            elif k.lower() == b"location" and v.startswith(b"/"):
                v = prefix.encode() + v
            headers.append((k, v))
        await send({**start, "headers": headers})
        await send({"type": "http.response.body", "body": body})

    @staticmethod
    def _rewrite(text: str, prefix: str, page: bool) -> str:
        text = _LINK.sub(lambda m: f"{m.group(1)}{prefix}/", text)
        if page:
            def off(m) -> str:
                path = m.group(2)[len(prefix):] if m.group(2).startswith(prefix) else m.group(2)
                return m.group(0) if VIEWS.fullmatch(path) else m.group(1) + "data-fict-off" + m.group(3)

            text = re.sub(r'(<a\b[^>]*?\s)href="(/[^"?#]*)[^"]*"([^>]*>)', off, text)
            text = re.sub(r'<script src="/static/onboarding\.js[^>]*></script>', "", text)  # sem os tours dentro do quadro
            text = text.replace("</head>", _HEAD + "</head>", 1)
        return text

    @staticmethod
    def _refuse(request: Request, text: str, status: int):
        from fastapi.responses import JSONResponse

        if request.method != "GET" or request.url.path.endswith((".json", "/data")):
            return JSONResponse({"ok": False, "error": text, "detail": text}, status_code=status)
        resp = render(request, "error.html", status_code=status, code=status, detail=text)
        resp.body = resp.body.replace(b"</head>", _HEAD.encode() + b"</head>", 1)
        resp.headers["content-length"] = str(len(resp.body))
        return resp
