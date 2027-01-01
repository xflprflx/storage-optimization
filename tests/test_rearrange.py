"""Proposta de rearranjo: passagens transversais e troca de corredores na planta desenhada (filial existente) e as
variações de disposição do projeto de filial nova."""
import re
import time
from urllib.parse import urlencode

import pytest

from tests.plan_helper import finish
from services.branch_layout import Bay, auto_layout, build, clean
from services.rearrange import _corridor_demand, add_passages, swap_corridors
from services.route_sim import dist


def _bays(aisles=("A", "B", "C"), n=10, w=100.0):
    return {a: [Bay(a, f"{i:02d}", w, 60.0, 200.0, 4) for i in range(1, n + 1)] for a in aisles}


def _rows_h(g):
    return [(x, x + w) for x, y, w, d, ri in g.row_rects if g.data["rows"][ri]["orient"] == "h"]


def test_passage_splits_rows_and_keeps_every_bay():
    bays = _bays()
    data = clean(auto_layout(bays))  # fileiras horizontais a partir de x = 400 (5 estantes de 100 por lado)
    data["L"] += 400  # espaço no fundo para as estantes andarem
    g = build(data, bays)
    cut = 400 + 250  # no meio da 3ª estante: ela vai junto para depois da passagem
    new, why = add_passages(data, g, "h", [cut], gap=200)
    assert new is not None, why
    g2 = build(new, bays)
    assert set(g2.placed) == set(g.placed) and not g2.dup  # nenhuma estante some nem se repete
    assert len(new["rows"]) == 2 * len(data["rows"])  # cada fileira virou duas
    for a, b in _rows_h(g2):  # o vão [cut, cut + 200] fica livre em todas as fileiras
        assert b <= cut + 1e-6 or a >= cut + 200 - 1e-6
    assert any(abs(a - (cut + 200)) < 1e-6 for a, b in _rows_h(g2))  # o que vem depois começa no fim da passagem
    # sem espaço no fundo do imóvel: recusada com o motivo
    tight = clean(auto_layout(bays))
    tight["L"] = 400 + 500 + 50
    none, why = add_passages(tight, build(tight, bays), "h", [cut], gap=200)
    assert none is None and "não cabe" in why
    # nenhuma fileira atravessa a posição
    none, why = add_passages(data, g, "h", [100], gap=200)
    assert none is None


def test_swap_moves_the_busiest_corridor_next_to_the_reference():
    bays = _bays()
    data = clean(auto_layout(bays))
    data["ref"] = {"x": 100.0, "y": 100.0, "label": "expedição"}  # referência no canto de cima: perto do corredor A
    g = build(data, bays, with_net=True)
    node_c = g.nodes[("C", "01")]
    sample = [[f"P{i}", ["SKU-C"], [1]] for i in range(5)]
    demand, dist_of = _corridor_demand(g, {"SKU-C": [node_c]}, sample, g.ref_node())
    assert demand == {node_c.corridor: 5.0}
    new, moves = swap_corridors(data, g, demand, dist_of)
    assert new is not None and moves
    g2 = build(new, bays, with_net=True)
    assert set(g2.placed) == set(g.placed)
    before = dist(g.ref_node(), node_c)
    after = dist(g2.ref_node(), g2.nodes[("C", "01")])
    assert after < before  # o corredor C (o único com saídas) ficou mais perto da referência
    _d2, dist2 = _corridor_demand(g2, {}, [], g2.ref_node())
    assert g2.nodes[("C", "01")].corridor == min(dist2, key=dist2.get)  # foi para o corredor mais perto
    # demanda já na ordem: nada a trocar
    same, none = swap_corridors(data, g, {min(dist_of, key=dist_of.get): 9.0}, dist_of)
    assert same is None and none == []


def _wait_job(client, base):
    for _i in range(240):
        st = client.get(base + "/status").json()
        if st.get("done") or st.get("error"):
            return st
        time.sleep(0.25)
    raise AssertionError("a busca não terminou")


def test_branch_rearrange_flow_apply_and_undo(client, db, seeded):
    from models import BranchLayout

    b, w = seeded["b"], seeded["w"]
    lay = db.query(BranchLayout).filter_by(branch_id=b, warehouse_id=w).one()
    original = dict(lay.data)
    page = client.get(f"/layout/plan?branch_id={b}&warehouse_id={w}").text
    assert "/layout/plan/rearrange" in page and "Desfazer rearranjo" not in page
    r = client.post("/layout/plan/rearrange", data={"branch_id": b, "warehouse_id": w})
    assert r.status_code == 200
    base = re.search(r"const base = '([^']+)'", r.text).group(1)
    assert base.startswith("/layout/plan/rearrange/job/")
    st = _wait_job(client, base)
    assert st["done"] and not st["error"], st
    res = client.get(base + "/result")
    assert res.status_code == 200 and "Planta atual" in res.text
    token = base.rsplit("/", 1)[1]
    from services import jobs

    variants = jobs.get(token, jobs.owner_of(token))["res"]["variants"]
    idx = next((i for i, v in enumerate(variants) if not v.get("current") and not v.get("error")), None)
    if idx is not None:  # aplica e desfaz
        r = client.post("/layout/plan/rearrange/apply", data={"token": token, "idx": idx}, follow_redirects=False)
        assert r.status_code == 303 and "level=danger" not in r.headers["location"]
        finish(client, r)
        db.expire_all()
        lay = db.query(BranchLayout).filter_by(branch_id=b, warehouse_id=w).one()
        assert lay.data.get("_prev") and lay.data["rows"] != original["rows"]
        assert "Desfazer rearranjo" in client.get(f"/layout/plan?branch_id={b}&warehouse_id={w}").text
        client.post("/layout/plan/rearrange/undo", data={"branch_id": b, "warehouse_id": w})
        db.expire_all()
        lay = db.query(BranchLayout).filter_by(branch_id=b, warehouse_id=w).one()
        assert lay.data["rows"] == original["rows"] and not lay.data.get("_prev")
    # a planta atual não se aplica; token desconhecido: expirou
    cur = next(i for i, v in enumerate(variants) if v.get("current"))
    r = client.post("/layout/plan/rearrange/apply", data={"token": token, "idx": cur}, follow_redirects=False)
    assert "level=warning" in r.headers["location"]
    assert client.get("/layout/plan/rearrange/job/zzz/status").status_code == 404


def test_optimization_flag_offers_the_rearrange_proposal(client, seeded):
    b, w = seeded["b"], seeded["w"]
    page = client.get(f"/optimization?branch_id={b}&warehouse_id={w}").text
    assert 'name="slot_rearr"' in page
    form = dict(re.findall(r'<input[^>]*name="(slot_[a-z_]+)"[^>]*value="([^"]*)"', page))  # o formulário como a tela envia
    q = urlencode({**form, "branch_id": b, "warehouse_id": w, "run": 1, "objective": "min_volume", "slot": 1, "slot_rearr": 1})
    r = client.get(f"/optimization?{q}")
    assert r.status_code == 200 and 'id="rearrBox"' in r.text
    assert 'name="cmp"' in r.text  # com a planta e o histórico: o botão leva a distribuição da proposta
    off = client.get(f"/optimization?{q.replace('slot_rearr=1', 'slot_rearr=')}")
    assert 'id="rearrBox"' not in off.text


@pytest.fixture(scope="module")
def project(client):
    """Projeto de filial nova do exemplo "galpão médio" (com a aba Pedidos)."""
    from services.file_reader import token_path
    from services.site_import import auto_mapping, read_sheets

    r = client.post("/optimization/site/new", data={"sample": "galpao-medio", "name": "Rearranjo"})
    token = re.search(r'name="token" value="([^"]+)"', r.text).group(1)
    action = re.search(r'action="(/optimization/site/(\d+)/upload/confirm)"', r.text)
    fields = {"token": token, "orders_abs": "1"}
    for kind, v in auto_mapping(read_sheets(token_path(token))).items():
        fields[f"sheet_{kind}"] = v["sheet"]
        for fld, i in v["cols"].items():
            fields[f"col_{kind}_{fld}"] = "" if i is None else str(i)
    client.post(action.group(1), content=urlencode(fields), headers={"Content-Type": "application/x-www-form-urlencoded"})
    return int(action.group(2))


def test_site_layout_proposal_compares_orientations_and_cross_aisles(client, db, project):
    import copy

    from models import SiteProject
    from services.rearrange import propose_site, site_variants
    from services.site_service import merged

    cfg = merged(copy.deepcopy(db.get(SiteProject, project).config))
    labels = [v["changes"] for v in site_variants(cfg)]
    assert labels[0] == {} and {"orientation": "width", "cross_aisles": 2} in labels
    res = propose_site(db, cfg, per_run_s=2.0)
    vs = res["variants"]
    assert res["key"] == "opt_avg" and res["orders"] > 0
    cur = next(v for v in vs if v.get("current"))
    best = [v for v in vs if v.get("best")]
    assert len(best) == 1 and best[0]["opt_avg"] <= cur["opt_avg"]
    assert all(v.get("slots") for v in vs if not v.get("error"))  # capacidade do piso em todas
    assert len(vs) >= 6
    # a flag mostra o botão no resultado; aplicar grava a variação no projeto
    client.post(f"/optimization/site/{project}", data={})  # (sem efeito: só garante que a tela abre)
    pr = db.get(SiteProject, project)
    pr.config = {**pr.config, "building": {**pr.config.get("building", {}), "propose": "1"}}
    db.commit()
    assert "layoutForm" in client.get(f"/optimization/site/{project}").text
    ch = next(v["changes"] for v in vs if not v.get("current") and not v.get("error"))
    import json

    r = client.post(f"/optimization/site/{project}/layout-apply", data={"changes": json.dumps(ch)}, follow_redirects=False)
    assert r.status_code == 303 and "level=danger" not in r.headers["location"]
    db.expire_all()
    b = db.get(SiteProject, project).config["building"]
    assert all(str(b[k if k in b else k]) == str(v) for k, v in ch.items() if k in ("orientation", "cross_aisles"))
    bad = client.post(f"/optimization/site/{project}/layout-apply", data={"changes": '{"orientation": "x"}'}, follow_redirects=False)
    assert "level=danger" in bad.headers["location"]


def test_site_layout_job_runs_in_background_and_can_be_cancelled(client, project):
    r = client.post(f"/optimization/site/{project}/layout-suggestion")
    assert r.status_code == 200 and "Proposta de disposição" in r.text
    base = re.search(r"const base = '([^']+)'", r.text).group(1)
    client.post(base + "/cancel")
    st = _wait_job(client, base)
    assert st["done"]
    res = client.get(base + "/result", follow_redirects=False)
    assert res.status_code in (200, 303)


def test_resize_aisles_to_equipment_minimum():
    """Corredores na largura mínima do equipamento: os de 3 m viram 1,2 m (carrinho), a ponta perto da referência fica
    no lugar e o espaço liberado fica contínuo na outra ponta; só alargar abre apenas o da empilhadeira; estante fixa
    ancora o bloco; sem espaço, recusa com o motivo."""
    from services.rearrange import extra_rows, resize_aisles

    mins = {"foot": 90.0, "cart": 120.0, "jack": 180.0, "reach": 280.0, "forklift": 350.0}
    bays = _bays()
    data = clean(auto_layout(bays))
    g = build(data, bays)
    assert sorted(gp for _i, _j, gp, _m in g.pairs) == [300.0] * 3
    new, info = resize_aisles(data, g, mins, "cart")
    assert new is not None, info
    g2 = build(new, bays)
    assert set(g2.placed) == set(g.placed) and sorted(gp for _i, _j, gp, _m in g2.pairs) == [120.0] * 3
    assert info["freed"] == 540.0 and info["freed_block"] == 540.0 and len(info["changes"]) == 3
    lo = lambda d: min(r["y"] for r in d["rows"])  # noqa: E731
    hi = lambda d: max(r["y"] + r["depth"] for r in d["rows"])  # noqa: E731
    assert hi(new) == hi(data) and lo(new) == lo(data) + 540  # encostou na ponta de baixo (mais perto da referência)
    ex = extra_rows(data, g, info["freed_block"], mins, "cart")
    assert ex["double"] == 2 and ex["bays"] > 0  # 540 ÷ (2 × 60 + 120)
    # já na largura mínima: nada a fazer
    none, why = resize_aisles(new, g2, mins, "cart")
    assert none is None and "já estão" in why
    # só alargar: o corredor A com empilhadeira (3,5 m) abre; os outros ficam
    wide = clean({**data, "rows": [{**r, "equip": "forklift"} if r["aisle"] == "A" else r for r in data["rows"]]})
    new_w, info_w = resize_aisles(wide, build(wide, bays), mins, "cart", mode="widen")
    assert new_w is not None, info_w
    assert sorted(gp for _i, _j, gp, _m in build(new_w, bays).pairs) == [300.0, 300.0, 350.0]
    # estante com posição fixa no corredor C: o bloco é ancorado nela
    fixed = {("C", "01"): ""}
    new_f, info_f = resize_aisles(data, g, mins, "cart", fixed)
    assert new_f is not None, info_f
    yc = {(r["aisle"], r["side"]): r["y"] for r in data["rows"]}
    yf = {(r["aisle"], r["side"]): r["y"] for r in new_f["rows"]}
    assert yf[("C", "odd")] == yc[("C", "odd")]
    # sem espaço para alargar: recusa com o motivo
    tight = clean({**wide, "W": hi(wide) + 10})
    none, why = resize_aisles(tight, build(tight, bays), {**mins, "forklift": 600.0}, "forklift", mode="widen")
    assert none is None and "não cabe" in why


def test_branch_rearrange_offers_aisle_width_variant(client, db, seeded):
    """A proposta de rearranjo da filial traz a variação da largura dos corredores, com o plano de obra."""
    b, w = seeded["b"], seeded["w"]
    r = client.post("/layout/plan/rearrange", data={"branch_id": b, "warehouse_id": w})
    base = re.search(r"const base = '([^']+)'", r.text).group(1)
    assert not _wait_job(client, base)["error"]
    token = base.rsplit("/", 1)[1]
    from services import jobs

    variants = jobs.get(token, jobs.owner_of(token))["res"]["variants"]
    i, v = next((i, v) for i, v in enumerate(variants) if v["label"] == "Corredores na largura mínima do equipamento")
    assert not v.get("error") and v["aisles"]["narrowed"] >= 1 and v["aisles"]["freed_m"] > 0
    assert any("→ 1,20 m" in t for t in v["what"])
    assert "Corredores na largura mínima" in client.get(base + "/result").text
    plan = client.get(base + "/workplan", params={"idx": i})
    assert plan.status_code == 200 and "Planta" in plan.text
    # equipamento no editor e nas configurações
    page = client.get(f"/layout/plan?branch_id={b}&warehouse_id={w}").text
    assert 'id="pEquip"' in page and "Transpaleteira" in page
    assert 'name="aisle_forklift"' in client.get("/settings").text


def test_aisle_settings_save_and_equip_kept_in_plan(client, db):
    from services import app_settings

    form = {k: str(v) for k, v in app_settings.DEFAULTS.items() if not isinstance(v, bool)}
    form.update({"aisle_jack": "200", "aisle_equip": "jack", "aisle_reach": "999"})  # 999: fora do limite
    r = client.post("/settings", data=form, follow_redirects=False)
    assert "level=warning" in r.headers["location"]
    assert app_settings.aisle_mins()["jack"] == 200.0 and app_settings.default_equip() == "jack"
    assert app_settings.aisle_mins()["reach"] == 280.0  # inválido: fica o anterior
    form.update({"aisle_jack": "180", "aisle_equip": "cart", "aisle_reach": "280"})
    client.post("/settings", data=form)
    assert app_settings.default_equip() == "cart"
    d = clean({"L": 1000, "W": 1000, "rows": [{"aisle": "A", "equip": "reach"}, {"aisle": "B", "equip": "x"}]})
    assert d["rows"][0]["equip"] == "reach" and "equip" not in d["rows"][1]


# --------------------------------------------------------------------------- #
# Giro de blocos de fileiras (parte das estruturas no outro sentido)
# --------------------------------------------------------------------------- #
def _two_blocks():
    """Corredores A e B em cima e C e D embaixo, a 10 m: dois blocos de fileiras horizontais."""
    bays = _bays(("A", "B", "C", "D"))
    data = clean(auto_layout(bays))
    for r in data["rows"]:
        if r["aisle"] in ("C", "D"):
            r["y"] += 1000
    data["W"] += 1000
    return bays, data


def test_blocks_are_the_rows_that_share_corridors():
    from services.rearrange import blocks

    bays, data = _two_blocks()
    g = build(data, bays)
    bl = blocks(data, g)
    assert sorted(sorted({data["rows"][ri]["aisle"] for ri in m}) for m in bl) == [["A", "B"], ["C", "D"]]


def test_rotate_one_block_keeps_every_bay_and_the_other_block():
    from services.rearrange import blocks, rotate_block

    bays, data = _two_blocks()
    g = build(data, bays)
    top = next(m for m in blocks(data, g) if data["rows"][m[0]]["aisle"] == "A")
    new, info = rotate_block(data, g, top, 120.0)
    assert new is not None, info
    g2 = build(new, bays)
    assert set(g2.placed) == set(g.placed) and not g2.dup  # nenhuma estante some nem se repete
    for r in new["rows"]:  # A e B no outro sentido; C e D como estavam
        assert r["orient"] == ("v" if r["aisle"] in ("A", "B") else "h")
    assert [r for r in new["rows"] if r["aisle"] in ("C", "D")] == [r for r in data["rows"] if r["aisle"] in ("C", "D")]
    assert sorted(info["rotated"]) == sorted(k for k in g.placed if k[0] in ("A", "B")) and info["lost"] == []
    assert any(c.orient == "v" for c in g2.corridors)  # as fileiras novas formam corredores entre si
    # estante com posição fixa no bloco: não gira
    none, why = rotate_block(data, g, top, 120.0, fixed={("A", "01"): ""})
    assert none is None and "posição fixa" in why


def test_rotate_block_that_does_not_fit_only_with_loss():
    from services.rearrange import blocks, rotate_block

    bays = _bays(("A",), n=40)  # 20 estantes por lado: um bloco comprido e baixo
    data = clean(auto_layout(bays))
    data["obstacles"] = [{"x": 0, "y": 0, "w": 390, "d": data["W"], "name": "doca"},  # nada de espaço em volta
                         {"x": 2410, "y": 0, "w": data["L"] - 2410, "d": data["W"], "name": "mezanino"}]
    g = build(data, bays)
    (members,) = blocks(data, g)
    none, why = rotate_block(data, g, members, 300.0)
    assert none is None and "cabem 32 de 40" in why
    new, info = rotate_block(data, g, members, 300.0, allow_loss=True)
    assert new is not None, info
    g2 = build(new, bays)
    assert len(info["lost"]) == 8 and len(g2.placed) == 32
    assert not set(map(tuple, info["lost"])) & set(g2.placed)


def test_site_variants_change_one_zone_only():
    from services.rearrange import apply_site_changes, site_variants

    cfg = {"building": {"zones": [{"name": "Leves", "orientation": "along"}, {"name": "Pesados", "orientation": "along"}]}}
    one = [v for v in site_variants(cfg) if "zone_one" in v["changes"]]
    assert [v["changes"]["zone_one"] for v in one] == [[0, "across"], [1, "across"]]
    assert "Pesados" in one[1]["label"]
    c2 = apply_site_changes(cfg, one[1]["changes"])
    assert [z["orientation"] for z in c2["building"]["zones"]] == ["along", "across"]
    assert cfg["building"]["zones"][1]["orientation"] == "along"  # a configuração original não muda


def test_work_plan_lists_rotated_and_removed_bays_and_laterals(db, seeded):
    from services.work_plan import build_plan, times_from

    b, w = seeded["b"], seeded["w"]
    lat = {"pairs": {"lost": [{"a": "A-01", "b": "A-03", "pieces": "1× MT"}], "gained": [{"a": "B-02", "b": "B-04", "pieces": "1× MT"}]}}
    plan = build_plan(db, b, w, set(), [], times_from({}), rotated={("A", "01")}, lost={("A", "03")}, laterals=lat)
    acts = {(s["stage"], s["bay"]): s["action"] for s in plan["steps"]}
    assert "outro sentido" in acts[("Planta", "A-01")]
    assert "não cabe" in acts[("Planta", "A-03")]
    assert "montar uma lateral" in acts[("Laterais", "A-01 | A-03")]
    assert "sobra uma lateral" in acts[("Laterais", "B-02 | B-04")]
    assert plan["summary"]["rotated"] == 1 and plan["summary"]["lost"] == 1


def test_branch_rearrange_offers_the_block_rotation_and_its_work_plan(client, seeded):
    b, w = seeded["b"], seeded["w"]
    r = client.post("/layout/plan/rearrange", data={"branch_id": b, "warehouse_id": w, "allow_loss": "1"})
    base = re.search(r"const base = '([^']+)'", r.text).group(1)
    st = _wait_job(client, base)
    assert st["done"] and not st["error"], st
    token = base.rsplit("/", 1)[1]
    from services import jobs

    res = jobs.get(token, jobs.owner_of(token))["res"]
    assert res["allow_loss"] is True
    rot = [i for i, v in enumerate(res["variants"]) if v.get("rotate") and not v.get("error")]
    assert rot, [(v["label"], v.get("error")) for v in res["variants"]]
    page = client.get(base + "/result").text
    assert "gira para o outro sentido" in page and "a desmontar e remontar no outro sentido" in page
    wp = client.get(f"{base}/workplan?idx={rot[0]}").text
    assert "remontar no outro sentido" in wp
