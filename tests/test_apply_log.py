"""Aplicações da otimização (services/apply_log): o antes e depois medido no cadastro, o Desfazer (volta exatamente ao
estado anterior; recusa se os endereços mudaram depois ou se há aplicação mais recente) e o plano de movimentação de
volta."""
import re
from decimal import Decimal
from html import unescape
from urllib.parse import unquote_plus

import pytest

from tests.plan_helper import finish

ADDR_Q = {"warehouse_id": "", "run": "1", "bins_mode": "unlimited", "objective": "min_volume", "engine": "heuristic",
          "geometry": "1", "rotation": "upright", "weight": "1", "fill_limit": "85", "growth": "0", "basis": "stock",
          "levels": ""}
POOL_Q = {"warehouse_id": "", "run": "1", "bins_mode": "existing", "objective": "min_bins", "engine": "heuristic",
          "geometry": "1", "rotation": "upright", "weight": "1", "fill_limit": "85", "growth": "0", "basis": "stock",
          "focus": "", "split": ""}


def _make(code: str, stock: list[int]):
    """Filial `code`: um endereço por item de `stock`, cada um com 1 bin grande (60×80×40) e esse saldo de um SKU
    pequeno (5×5×5 cm = 0,125 L); a bin pequena (20×30×10) basta para ele."""
    from database import SessionLocal
    from models import BinType, Branch, LocationBin, Product, StockItem, StorageLocation

    with SessionLocal() as db:
        br = Branch(code=code, name="Desfazer " + code)
        big = BinType(code=f"{code}-G", name="Grande", height=Decimal(40), width=Decimal(60), length=Decimal(80))
        sml = BinType(code=f"{code}-P", name="Pequena", height=Decimal(10), width=Decimal(20), length=Decimal(30))
        db.add_all([br, big, sml])
        db.flush()
        p = Product(sku=f"{code}-SKU", name="Peça", height=Decimal(5), width=Decimal(5), length=Decimal(5),
                    weight=Decimal("0.1"))
        db.add(p)
        db.flush()
        ids = []
        for i, q in enumerate(stock, start=1):
            loc = StorageLocation(branch_id=br.id, aisle="R", bay="01", level=str(i), position="1", compartment="",
                                  address=f"R-01-{i}-1")
            db.add(loc)
            db.flush()
            db.add(LocationBin(location_id=loc.id, bin_type_id=big.id, quantity=1))
            db.add(StockItem(location_id=loc.id, product_id=p.id, quantity=Decimal(q)))
            ids.append(loc.id)
        db.commit()
        return {"b": br.id, "big": big.id, "small": sml.id, "p": p.id, "ids": ids}


def _drop(out):
    from database import SessionLocal
    from models import (BinContent, BinType, Branch, LocationBin, OptimizationApply, Product, StockItem, StockPolicy,
                        StorageLocation)

    with SessionLocal() as db:  # os tipos de bin são globais: sem a limpeza, outros testes passariam a escolhê-los
        db.query(OptimizationApply).filter_by(branch_id=out["b"]).delete()
        db.query(StockPolicy).filter_by(branch_id=out["b"]).delete()
        db.query(BinContent).filter(BinContent.location_id.in_(out["ids"])).delete(synchronize_session=False)
        db.query(StockItem).filter_by(product_id=out["p"]).delete()
        db.query(LocationBin).filter(LocationBin.location_id.in_(out["ids"])).delete(synchronize_session=False)
        db.query(StorageLocation).filter(StorageLocation.id.in_(out["ids"])).delete(synchronize_session=False)
        db.query(Product).filter_by(id=out["p"]).delete()
        db.query(BinType).filter(BinType.id.in_([out["big"], out["small"]])).delete(synchronize_session=False)
        db.query(Branch).filter_by(id=out["b"]).delete()
        db.commit()


@pytest.fixture()
def addr(client):
    out = _make("UA", [3, 3])
    yield out
    _drop(out)


@pytest.fixture()
def pool(client):
    out = _make("UP", [3, 3])
    yield out
    _drop(out)


def _form(html: str, action: str) -> dict:
    m = re.search(r'<form method="post" action="' + re.escape(action) + r'"(.*?)</form>', html, re.S)
    assert m, action
    data: dict = {}
    for name, value in re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', m.group(1)):
        data.setdefault(name, []).append(unescape(value))
    return data


def _apply(client, url: str, action: str, q: dict) -> str:
    data = {**_form(client.get(url, params=q).text, action), "scope": ["all"]}
    r = client.post(action, data=data, follow_redirects=False)
    loc = unquote_plus(r.headers["location"])
    assert r.status_code == 303 and "level=danger" not in loc and "level=warning" not in loc, loc
    if "/optimization/executions/" in loc:
        finish(client, r)
    return loc


def _last(db, b):
    from models import OptimizationApply

    db.expire_all()
    return db.query(OptimizationApply).filter_by(branch_id=b).order_by(OptimizationApply.id.desc()).first()


def test_address_apply_measures_and_undo_restores_everything(client, db, addr):
    from services.apply_log import capture

    page = client.get("/optimization", params={**ADDR_Q, "branch_id": addr["b"]}).text
    assert 'name="run_id" value="' in page
    before = capture(db, addr["b"])  # a tela não grava nada
    _apply(client, "/optimization", "/optimization/apply", {**ADDR_Q, "branch_id": addr["b"]})
    log = _last(db, addr["b"])
    assert log.kind == "address" and log.n_scope == 2 and log.n_locations == 2 and log.n_products == 0
    assert log.run_id is not None and log.planned and log.changes is not None and not log.undone
    mb, ma = log.measured["before"], log.measured["after"]
    # bins: 2× grande (60×80×40 = 192 L; frente 60 cm) -> 2× pequena (20×30×10 = 6 L; frente 20 cm)
    assert (mb["bins"], mb["volume"], mb["width"]) == (2, 384.0, 120.0)
    assert (ma["bins"], ma["volume"], ma["width"]) == (2, 12.0, 40.0)
    assert (mb["locs_stock"], ma["locs_stock"], mb["locs_bins"], ma["locs_bins"]) == (2, 2, 2, 2)
    # ocupação: 6 un. × 0,125 L = 0,75 L
    assert mb["fill"] == pytest.approx(0.75 / 384 * 100) and ma["fill"] == pytest.approx(0.75 / 12 * 100)
    assert ma["bins_used"] == 2 and ma["volume_used"] == 12.0
    after = capture(db, addr["b"])
    assert after != before
    # tela da aplicação, aviso na otimização e plano de volta
    html = client.get(f"/optimization/applies/{log.id}").text
    assert "Desfazer aplicação" in html and "R-01-1-1" in html and "384,0 L" in html and "12,0 L" in html
    assert f'href="/optimization/applies/{log.id}"' in client.get("/optimization", params={"branch_id": addr["b"]}).text
    plan = client.get(f"/optimization/applies/{log.id}/rollback").text
    assert plan.count("Trocar bins") == 2 and "Arrumar conteúdo" not in plan
    assert plan.count("Trocar bins") == 2 and "Deixar 1× UA-G (hoje: 1× UA-P)" in plan
    for ext, ctype in (("xlsx", "spreadsheet"), ("pdf", "pdf")):
        r = client.get(f"/optimization/applies/{log.id}/rollback.{ext}")
        assert r.status_code == 200 and ctype in r.headers["content-type"]
    # desfazer: o estado volta a ser exatamente o de antes
    r = client.post(f"/optimization/applies/{log.id}/undo", follow_redirects=False)
    assert "level=secondary" in r.headers["location"]
    assert capture(db, addr["b"]) == before
    log = _last(db, addr["b"])
    assert log.undone and log.undone_at is not None
    # de novo: recusa, nada muda
    r = client.post(f"/optimization/applies/{log.id}/undo", follow_redirects=False)
    assert "level=warning" in r.headers["location"] and capture(db, addr["b"]) == before


def test_undo_refuses_changes_made_after_and_newer_applies(client, db, addr):
    from models import StockItem
    from services.apply_log import capture

    _apply(client, "/optimization", "/optimization/apply", {**ADDR_Q, "branch_id": addr["b"]})
    log = _last(db, addr["b"])
    # alguém mudou o saldo de um endereço depois: não desfaz e diz qual
    si = db.query(StockItem).filter_by(product_id=addr["p"], location_id=addr["ids"][0]).one()
    si.quantity = Decimal(5)
    db.commit()
    now = capture(db, addr["b"])
    r = client.post(f"/optimization/applies/{log.id}/undo", follow_redirects=False)
    msg = unquote_plus(r.headers["location"])
    assert "level=warning" in msg and "R-01-1-1" in msg and "R-01-2-1" not in msg
    assert capture(db, addr["b"]) == now
    assert "Não dá para desfazer: 1 item(ns)" in client.get(f"/optimization/applies/{log.id}").text
    si.quantity = Decimal(3)
    db.commit()
    # outra aplicação depois (Pool, que junta o saldo): a anterior só depois de desfazer esta
    _apply(client, "/optimization/pool", "/optimization/pool/apply", {**POOL_Q, "branch_id": addr["b"]})
    newer = _last(db, addr["b"])
    assert newer.id > log.id
    r = client.post(f"/optimization/applies/{log.id}/undo", follow_redirects=False)
    assert f"nº {newer.id}" in unquote_plus(r.headers["location"])
    r = client.post(f"/optimization/applies/{newer.id}/undo", follow_redirects=False)
    assert "level=secondary" in r.headers["location"]
    r = client.post(f"/optimization/applies/{log.id}/undo", follow_redirects=False)
    assert "level=secondary" in r.headers["location"]
    db.expire_all()
    assert sorted((s.location_id, s.quantity) for s in db.query(StockItem).filter_by(product_id=addr["p"])) == \
        [(addr["ids"][0], Decimal(3)), (addr["ids"][1], Decimal(3))]


def test_pool_apply_measures_moves_and_rollback_plan(client, db, pool):
    from models import StockItem, StockPolicy
    from services.apply_log import capture

    before = capture(db, pool["b"])
    _apply(client, "/optimization/pool", "/optimization/pool/apply", {**POOL_Q, "branch_id": pool["b"]})
    log = _last(db, pool["b"])
    assert log.kind == "pool" and log.n_locations == 2 and log.n_products == 1
    mb, ma = log.measured["before"], log.measured["after"]
    assert (mb["locs_stock"], ma["locs_stock"]) == (2, 1)  # o saldo juntou num endereço
    assert (mb["bins"], ma["bins"]) == (2, 2)  # no Pool as bins não mudam
    assert ma["bins_used"] == 1 and ma["volume_used"] == 192.0
    db.expire_all()
    stock = {s.location_id: s.quantity for s in db.query(StockItem).filter_by(product_id=pool["p"])}
    assert list(stock.values()) == [Decimal(6)]
    dst = next(iter(stock))
    src = next(i for i in pool["ids"] if i != dst)
    addr = {pool["ids"][0]: "R-01-1-1", pool["ids"][1]: "R-01-2-1"}
    plan = client.get(f"/optimization/applies/{log.id}/rollback").text
    # volta: 3 un. saem do endereço que juntou e voltam direto para o outro (as bins dele não mudam)
    assert f"Mover 3 un. de UP-SKU de {addr[dst]} para {addr[src]}" in plan and "Trocar bins" not in plan
    assert "Para a espera" not in plan
    r = client.post(f"/optimization/applies/{log.id}/undo", follow_redirects=False)
    assert "level=secondary" in r.headers["location"]
    assert capture(db, pool["b"]) == before  # inclui o endereço padrão (a política criada pelo Pool sai)
    db.expire_all()
    assert before["pol"] == {} and db.query(StockPolicy).filter_by(branch_id=pool["b"]).count() == 0


def test_rollback_plan_goes_through_staging_when_destination_bins_change(client, db, addr):
    """Destino que troca de bins: o saldo vai antes para a área de espera, as bins são trocadas e o saldo volta."""
    from models import OptimizationApply
    from services.apply_log import rollback_plan

    a, b = (str(i) for i in addr["ids"])
    g, s_, p = addr["big"], addr["small"], addr["p"]
    log = OptimizationApply(kind="pool", branch_id=addr["b"], changes={
        "locs": {a: {"before": {"lb": [[g, 1, None]], "bc": [], "si": []},
                     "after": {"lb": [[g, 1, None]], "bc": [[g, 1, p, "5", False]], "si": [[p, "5"]]}},
                 b: {"before": {"lb": [[g, 1, None]], "bc": [[g, 1, p, "5", False]], "si": [[p, "5"]]},
                     "after": {"lb": [[s_, 1, None]], "bc": [], "si": []}}},
        "pol": {}, "lv": {}, "lv_new": []}, measured={"before": {"bins": 2}, "after": {"bins": 2}})
    plan = rollback_plan(db, log, "ESPERA X")
    steps = [(st.group, st.action, st.where, st.to, st.qty) for st in plan.steps]
    assert steps == [("Etapa 1 · Retirar", "Para a espera", "R-01-1-1", "ESPERA X", "5"),
                     ("Etapa 2 · Bins", "Trocar bins", "R-01-2-1", "", ""),
                     ("Etapa 3 · Colocar", "Da espera", "ESPERA X", "R-01-2-1", "5")]
    assert plan.steps[1].detail == "Deixar 1× UA-G (hoje: 1× UA-P)"
    assert "UA-G #1: 5" in plan.steps[2].detail
    assert plan.depara == [["UA-SKU", "R-01-1-1", "R-01-2-1", 5.0, "sim"]]
    assert plan.by_type == [("UA-G", 1, 2), ("UA-P", 1, 0)]


def test_only_the_last_applies_keep_the_state(client, db, addr, monkeypatch):
    from services import apply_log

    monkeypatch.setattr(apply_log, "KEEP", 1)
    _apply(client, "/optimization", "/optimization/apply", {**ADDR_Q, "branch_id": addr["b"]})
    first = _last(db, addr["b"])
    _apply(client, "/optimization/pool", "/optimization/pool/apply", {**POOL_Q, "branch_id": addr["b"]})
    second = _last(db, addr["b"])
    db.refresh(first)
    assert second.id > first.id and second.changes is not None
    assert first.changes is None and first.measured["after"]["bins"] == 2  # fica só o antes e depois
    html = client.get(f"/optimization/applies/{first.id}").text
    assert "não está mais guardado" in html and 'id="undoBtn"' not in html
    assert client.get("/optimization/applies", params={"branch_id": addr["b"]}).text.count("/rollback\"") == 1


def test_apply_without_changes_is_not_recorded(client, db, addr):
    """Nada mudou (o plano já é o atual): nada a mostrar nem a desfazer."""
    _apply(client, "/optimization", "/optimization/apply", {**ADDR_Q, "branch_id": addr["b"]})
    n = _last(db, addr["b"]).id
    loc = _apply(client, "/optimization", "/optimization/apply", {**ADDR_Q, "branch_id": addr["b"]})
    assert _last(db, addr["b"]).id == n and "Nada a executar" in loc


def test_undo_restores_level_heights_and_drops_created_levels(client, db, addr):
    """O Aplicar sobe o vão do nível (bin mais alta) e cria nível extra: desfazer volta o vão e tira o nível criado."""
    from models import LocationBin, ShelfLevel
    from services.apply_log import Recorder, capture, undo
    from services.level_service import ensure_level

    lv = ensure_level(db, (addr["b"], None, "R", "01", "1"))
    lv.height_cm = Decimal(30)
    db.commit()
    before = capture(db, addr["b"])
    rec = Recorder(db, "address", addr["b"], addr["ids"])
    rec.start()
    lv.height_cm = Decimal(45)
    extra = ensure_level(db, (addr["b"], None, "R", "01", "9"))
    db.flush()
    lb = db.query(LocationBin).filter_by(location_id=addr["ids"][0]).one()
    lb.shelf_level_id = extra.id  # a bin foi para o nível extra
    db.commit()
    log = rec.finish()
    assert log.changes["lv"] == {str(lv.id): ["30", "45"]} and log.changes["lv_new"] == [str(extra.id)]
    assert list(log.changes["locs"]) == [str(addr["ids"][0])]
    undo(db, log)
    db.expire_all()
    assert capture(db, addr["b"]) == before
    assert db.get(ShelfLevel, extra.id) is None and db.get(ShelfLevel, lv.id).height_cm == Decimal(30)
    db.delete(db.get(ShelfLevel, lv.id))
    db.commit()


def test_rollback_plan_says_where_what_stays_goes(client, db, addr):
    """Endereço que troca de bins e mantém o saldo: o passo diz em que bin de antes fica cada produto; endereço que só
    mudou o conteúdo das bins ganha o passo Arrumar conteúdo."""
    from models import OptimizationApply
    from services.apply_log import rollback_plan

    a, b = (str(i) for i in addr["ids"])
    g, s_, p = addr["big"], addr["small"], addr["p"]
    log = OptimizationApply(kind="address", branch_id=addr["b"], changes={
        "locs": {a: {"before": {"lb": [[g, 1, None]], "bc": [[g, 1, p, "3", False]], "si": [[p, "3"]]},
                     "after": {"lb": [[s_, 2, None]], "bc": [[s_, 1, p, "2", False], [s_, 2, p, "1", False]],
                               "si": [[p, "3"]]}},
                 b: {"before": {"lb": [[g, 2, None]], "bc": [[g, 1, p, "3", False]], "si": [[p, "3"]]},
                     "after": {"lb": [[g, 2, None]], "bc": [[g, 2, p, "3", True]], "si": [[p, "3"]]}}},
        "pol": {}, "lv": {}, "lv_new": []}, measured={})
    plan = rollback_plan(db, log)
    assert [(st.action, st.where, st.detail) for st in plan.steps] == [
        ("Trocar bins", "R-01-1-1", "Deixar 1× UA-G (hoje: 2× UA-P). O que fica no endereço vai para: UA-G #1: UA-SKU 3 un."),
        ("Arrumar conteúdo", "R-01-2-1", "Deixar o que fica no endereço nas bins de antes: UA-G #1: UA-SKU 3 un.")]
    assert plan.depara == [] and plan.by_type == [("UA-G", 2, 3), ("UA-P", 2, 0)]
