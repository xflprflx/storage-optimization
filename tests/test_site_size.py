"""Projeto de filial nova sem o imóvel: o sistema sugere o tamanho (o menor em que toda a demanda cabe). Com "Já tenho
o imóvel" marcado (o padrão, e o de todo projeto antigo), nada muda."""
import copy
import re

import pytest

from models import SiteProject
from services.site_service import has_building, merged, parse_config, run_project, suggest_size
from tests.test_form_roundtrip import _Forms, _post
from tests.test_objectives import NO_LIMIT, project, steady_solver  # noqa: F401  (fixtures)
from tests.test_rearrange import _wait_job


@pytest.fixture(autouse=True)
def _same_config(db, project):  # noqa: F811
    """O projeto é um só no arquivo: cada teste devolve a configuração como a encontrou."""
    start = copy.deepcopy(db.get(SiteProject, project).config)
    yield
    db.expire_all()
    db.get(SiteProject, project).config = start
    db.commit()


def _cfg(db, pid, time_limit=10, **building):
    cfg = merged(copy.deepcopy(db.get(SiteProject, pid).config))
    cfg["params"]["time_limit"] = str(time_limit)
    cfg["building"].update(building)
    return cfg


def _form(client, pid):
    p = _Forms()
    p.feed(client.get(f"/optimization/site/{pid}").text)
    form = max((f for f in p.forms if f["method"] == "post" and f["action"] in ("", f"/optimization/site/{pid}")),
               key=lambda f: len(f["fields"]))
    return list(form["fields"])


def test_old_projects_keep_the_building(db, project):
    raw = copy.deepcopy(db.get(SiteProject, project).config)
    raw["building"].pop("have_building", None)  # projeto de antes da opção
    cfg = merged(raw)
    assert has_building(cfg["building"])
    b, _m, _p, errs = parse_config(cfg)
    assert not errs and (b.length_m, b.width_m) == (48.0, 30.0)  # as medidas informadas, como sempre
    cfg["building"]["suggested"] = {"length_m": 10, "width_m": 5}  # um tamanho sugerido guardado não interfere
    b, _m, _p, errs = parse_config(cfg)
    assert (b.length_m, b.width_m) == (48.0, 30.0)


def test_without_the_building_the_size_is_required_from_the_search(db, project):
    cfg = _cfg(db, project, have_building="", length_m="", width_m="")
    _b, _m, _p, errs = parse_config(cfg)
    assert any("sugerir o tamanho" in e for e in errs)
    cfg["building"]["suggested"] = {"length_m": 40, "width_m": 20}
    b, _m, _p, errs = parse_config(cfg)
    assert not errs and (b.length_m, b.width_m) == (40.0, 20.0)


def test_suggest_size_finds_the_smallest_building_that_fits(db, project, steady_solver):  # noqa: F811
    cfg = _cfg(db, project, NO_LIMIT, have_building="", length_m="", width_m="", ratio="2")
    r = suggest_size(db, cfg, per_run_s=NO_LIMIT)
    assert r["fits"] and r["mode"] == "ratio", r
    L, W = r["length_m"], r["width_m"]
    assert abs(L / W - 2) < 0.25 and L * W < 48 * 30  # bem menor que o galpão do exemplo
    assert any(not t["fits"] for t in r["tried"])  # achou o limite: um tamanho menor não coube
    plan, errs = run_project(db, {**cfg, "building": {**cfg["building"], "suggested": {"length_m": L, "width_m": W}}})
    assert not errs and plan.shortage == 0  # e no tamanho sugerido a demanda inteira cabe
    # uma medida fixa: a outra é buscada
    r2 = suggest_size(db, _cfg(db, project, NO_LIMIT, have_building="", length_m="", width_m="30"), per_run_s=NO_LIMIT)
    assert r2["mode"] == "width" and r2["width_m"] == 30 and r2["length_m"] < 48
    # as duas: o limite do terreno; pequeno demais, avisa que não cabe
    r3 = suggest_size(db, _cfg(db, project, NO_LIMIT, have_building="", length_m="48", width_m="30"), per_run_s=NO_LIMIT)
    assert r3["mode"] == "limit" and r3["fits"] and r3["length_m"] <= 48 and r3["width_m"] <= 30
    r4 = suggest_size(db, _cfg(db, project, NO_LIMIT, have_building="", length_m="10", width_m="8"), per_run_s=NO_LIMIT)
    assert r4["fits"] is False and (r4["length_m"], r4["width_m"]) == (10, 8)


def test_save_and_run_without_the_building_suggests_and_applies(client, db, project):
    fields = [(k, v) for k, v in _form(client, project) if k != "b_have_building"]
    fields = [(k, "" if k in ("b_length_m", "b_width_m") else v) for k, v in fields] + [("action", "run")]
    r = _post(client, f"/optimization/site/{project}", fields)
    assert r.status_code == 200 and "menor imóvel" in r.text  # tela de espera da busca
    base = re.search(r"const base = '([^']+)'", r.text).group(1)
    st = _wait_job(client, base)
    assert st["done"] and not st["error"], st
    r = client.get(base + "/result", follow_redirects=False)
    assert r.status_code == 303 and "run=1" in r.headers["location"] and "level=danger" not in r.headers["location"]
    db.expire_all()
    sg = db.get(SiteProject, project).config["building"]["suggested"]
    assert sg["fits"] and sg["length_m"] * sg["width_m"] < 48 * 30
    page = client.get(f"/optimization/site/{project}?run=1").text
    assert "Imóvel sugerido" in page and "Usar como o imóvel" in page
    # "Só salvar" mantém o tamanho sugerido (não vem no formulário)
    r = _post(client, f"/optimization/site/{project}", _form(client, project) + [("action", "save")])
    db.expire_all()
    assert db.get(SiteProject, project).config["building"]["suggested"] == sg
    # usar como o imóvel: volta a "Já tenho o imóvel" com essas medidas
    client.post(f"/optimization/site/{project}/size-apply")
    db.expire_all()
    b = db.get(SiteProject, project).config["building"]
    assert b["have_building"] == "1" and float(b["length_m"].replace(",", ".")) == sg["length_m"]
    # com o imóvel, Salvar e otimizar roda direto, como sempre
    r = _post(client, f"/optimization/site/{project}", _form(client, project) + [("action", "run")])
    assert r.status_code == 303 and "run=1" in r.headers["location"]
