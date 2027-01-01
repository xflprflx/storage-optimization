"""Cálculo do motor exato em segundo plano: tela de andamento, comandos (avançar etapa, terminar agora, cancelar) e o
indicador do topo. Quem inicia o cálculo são as telas da otimização (routers/optimization)."""
from __future__ import annotations

from urllib.parse import parse_qsl, urlencode, urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from routers.common import redirect, render, to_int
from services import calc_jobs
from services.i18n import N_, _, fmt_num, tr

router = APIRouter(prefix="/optimization/calc", tags=[N_("Otimização de bins")])
PLACES = {"short": 0, "bins": 0, "changes": 0, "displaced": 0, "levels": 0, "splits": 0, "cost": 2}


def _query(url: str, drop: tuple, **add) -> str:
    u = urlsplit(url)
    q = [(k, v) for k, v in parse_qsl(u.query, keep_blank_values=True) if k not in drop] + list(add.items())
    return f"{u.path}?{urlencode(q)}"


def result_url(job) -> str:
    return _query(job.url, ("job", "msg", "msg_level"), job=job.token)


def form_url(url: str) -> str:
    """A tela com os mesmos filtros e parâmetros, sem calcular."""
    return _query(url, ("job", "run", "msg", "msg_level"))


def _gone() -> str:
    return _("O cálculo não está mais disponível: foi cancelado, substituído por outro ou o servidor foi reiniciado.")


def view(job) -> dict:
    """O andamento pronto para a tela (textos e números no idioma)."""
    from routers.optimization import CRIT_LABELS

    st = job.control.status()
    num = lambda c, v: None if v is None else fmt_num(v, PLACES.get(c, 1))  # noqa: E731
    stages = [{"name": tr(CRIT_LABELS.get(s["criterion"], s["criterion"])), "state": s["state"],
               "value": num(s["criterion"], s["value"]), "heur": num(s["criterion"], s["heur"]),
               # o limite provado só interessa enquanto é melhor que nada (o solver começa de um limite qualquer)
               "bound": num(s["criterion"], s["bound"]) if s["bound"] is not None and s["bound"] > 0 else None}
              for s in st["stages"]]
    return {**st, "stages": stages, "done": not job.running, "cancelled": job.cancelled, "elapsed": round(job.elapsed),
            "url": result_url(job) if job.ready else form_url(job.url)}


@router.get("/status.json")
def badge_status():
    return JSONResponse(calc_jobs.badge() or {})


@router.get("/{token}")
def progress_page(token: str, request: Request):
    job = calc_jobs.get(token)
    if job is None or job.cancelled:
        return redirect(form_url(job.url) if job else "/optimization", _("Cálculo cancelado.") if job else _gone(), "warning")
    if job.ready:
        return redirect(result_url(job))
    nxt = request.query_params.get("next") or ""
    u = urlsplit(nxt)
    if u.scheme or u.netloc or u.path not in ("/optimization", "/optimization/pool"):
        nxt = ""
    return render(request, "optimization/calc.html", job=job, state=view(job), other=nxt, back=form_url(job.url))


@router.get("/{token}/status.json")
def progress(token: str):
    job = calc_jobs.get(token)
    if job is None:
        return JSONResponse({"error": _gone()}, status_code=404)
    return JSONResponse(view(job))


@router.post("/{token}/{action}")
def command(token: str, action: str, seq: str = ""):
    job = calc_jobs.get(token)
    if job is None:
        return JSONResponse({"error": _gone()}, status_code=404)
    if action not in ("skip", "finish", "cancel"):
        return JSONResponse({"error": "?"}, status_code=400)
    if job.running:
        job.control.press(action, to_int(seq))
    return JSONResponse(view(job))
