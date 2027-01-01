"""O Aplicar da otimização (Por endereço e Pool) grava o plano da rodada mostrada na tela, sem rodar a otimização de
novo; com os dados mudados ou a rodada expirada, pede para otimizar de novo; depois de aplicar, volta sem rodar."""
import re
from decimal import Decimal
from html import unescape

import pytest

from tests.plan_helper import finish


@pytest.fixture(scope="module")
def small(client):
    """Filial AP: 2 endereços com uma bin grande (AP-G) e pouco saldo de um SKU pequeno; a bin pequena (AP-P) basta."""
    from database import SessionLocal
    from models import BinType, Branch, LocationBin, Product, StockItem, StorageLocation

    with SessionLocal() as db:
        br = Branch(code="AP", name="Aplicar")
        big = BinType(code="AP-G", name="Grande", height=Decimal(40), width=Decimal(60), length=Decimal(80))
        sml = BinType(code="AP-P", name="Pequena", height=Decimal(10), width=Decimal(20), length=Decimal(30))
        db.add_all([br, big, sml])
        db.flush()
        p = Product(sku="AP-SKU", name="Peça", height=Decimal(5), width=Decimal(5), length=Decimal(5), weight=Decimal("0.1"))
        db.add(p)
        db.flush()
        ids = []
        for i in (1, 2):
            loc = StorageLocation(branch_id=br.id, aisle="P", bay="01", level=str(i), position="1", compartment="",
                                  address=f"P-01-{i}-1")
            db.add(loc)
            db.flush()
            db.add(LocationBin(location_id=loc.id, bin_type_id=big.id, quantity=1))
            db.add(StockItem(location_id=loc.id, product_id=p.id, quantity=Decimal(3)))
            ids.append(loc.id)
        db.commit()
        out = {"b": br.id, "big": big.id, "small": sml.id, "p": p.id, "ids": ids}
    yield out
    # os tipos de bin são globais: sem a limpeza, outros testes (exemplo do CD) passariam a escolhê-los
    from models import BinContent

    with SessionLocal() as db:
        db.query(BinContent).filter(BinContent.location_id.in_(out["ids"])).delete(synchronize_session=False)
        db.query(StockItem).filter_by(product_id=out["p"]).delete()
        db.query(LocationBin).filter(LocationBin.location_id.in_(out["ids"])).delete(synchronize_session=False)
        db.query(StorageLocation).filter(StorageLocation.id.in_(out["ids"])).delete(synchronize_session=False)
        db.query(Product).filter_by(id=out["p"]).delete()
        db.query(BinType).filter(BinType.id.in_([out["big"], out["small"]])).delete(synchronize_session=False)
        db.query(Branch).filter_by(id=out["b"]).delete()
        db.commit()


def _form(html: str, action: str) -> dict:
    """Campos escondidos do formulário de Aplicar da tela (como o navegador enviaria)."""
    m = re.search(r'<form method="post" action="' + re.escape(action) + r'"(.*?)</form>', html, re.S)
    assert m, action
    data: dict = {}
    for name, value in re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', m.group(1)):
        data.setdefault(name, []).append(unescape(value))
    return data


def _bins(db, lid):
    from models import LocationBin

    db.expire_all()
    return sorted((lb.bin_type_id, lb.quantity) for lb in db.query(LocationBin).filter_by(location_id=lid))


def test_address_apply_uses_the_stored_run(client, db, small, monkeypatch):
    from services import optimization_service, run_store

    q = {"branch_id": small["b"], "warehouse_id": "", "run": "1", "bins_mode": "unlimited", "objective": "min_volume",
         "engine": "heuristic", "geometry": "1", "rotation": "upright", "weight": "1", "fill_limit": "85", "growth": "0",
         "basis": "stock", "levels": ""}
    page = client.get("/optimization", params=q).text
    data = _form(page, "/optimization/apply")
    assert data["rt"][0], "a tela guarda a rodada"
    data.update({"scope": ["all"]})
    # dados mudados depois da rodada: não aplica, pede para otimizar de novo
    from models import StockItem

    si = db.query(StockItem).filter_by(product_id=small["p"], location_id=small["ids"][0]).one()
    si.quantity = Decimal(4)
    db.commit()
    r = client.post("/optimization/apply", data=data, follow_redirects=False)
    assert "level=warning" in r.headers["location"] and _bins(db, small["ids"][0]) == [(small["big"], 1)]
    si.quantity = Decimal(3)
    db.commit()
    page = client.get("/optimization", params=q).text
    data = {**_form(page, "/optimization/apply"), "scope": ["all"]}

    def boom(*_a, **_k):
        raise AssertionError("o Aplicar não pode rodar a otimização de novo")

    monkeypatch.setattr(optimization_service, "run", boom)
    r = client.post("/optimization/apply", data=data, follow_redirects=False)
    loc = r.headers["location"]
    assert r.status_code == 303 and "level=danger" not in loc and "level=warning" not in loc
    assert _bins(db, small["ids"][0]) == [(small["big"], 1)]  # nada muda antes de o passo ser feito
    finish(client, r)
    assert _bins(db, small["ids"][0]) == [(small["small"], 1)]  # a bin grande virou a pequena
    # aplicada: a rodada não vale mais
    assert run_store.load(db, data["rt"][0], "address", small["ids"])[0] is None
    r = client.post("/optimization/apply", data=data, follow_redirects=False)
    assert "level=warning" in r.headers["location"]


def test_pool_apply_uses_the_stored_run(client, db, small, monkeypatch):
    from services import pool_service

    q = {"branch_id": small["b"], "warehouse_id": "", "run": "1", "bins_mode": "existing", "objective": "min_bins",
         "engine": "heuristic", "geometry": "1", "rotation": "upright", "weight": "1", "fill_limit": "85", "growth": "0",
         "basis": "stock", "focus": "", "split": ""}
    page = client.get("/optimization/pool", params=q)
    assert page.status_code == 200
    data = _form(page.text, "/optimization/pool/apply")
    assert data["rt"][0]

    def boom(*_a, **_k):
        raise AssertionError("o Aplicar não pode rodar o pool de novo")

    monkeypatch.setattr(pool_service, "run_pool", boom)
    r = client.post("/optimization/pool/apply", data={**data, "scope": ["all"]}, follow_redirects=False)
    loc = r.headers["location"]
    assert "level=danger" not in loc and "level=warning" not in loc
    finish(client, r)
    # token desconhecido (rodada expirada): pede para otimizar de novo, sem recalcular
    r = client.post("/optimization/pool/apply", data={**data, "rt": ["x"], "scope": ["all"]}, follow_redirects=False)
    assert "level=warning" in r.headers["location"]


def test_stored_run_is_valid_right_after_the_page(client, db, small):
    """A própria rodada (bins existentes, conteúdo das bins recalculado) não invalida o carimbo: dá para aplicar."""
    from services import run_store

    q = {"branch_id": small["b"], "warehouse_id": "", "run": "1", "bins_mode": "existing", "objective": "min_bins",
         "engine": "heuristic", "geometry": "1", "rotation": "upright", "weight": "1", "fill_limit": "85", "growth": "0",
         "basis": "stock", "levels": "", "bin_source": "any"}
    for url, kind, action in (("/optimization", "address", "/optimization/apply"),
                              ("/optimization/pool", "pool", "/optimization/pool/apply")):
        data = _form(client.get(url, params=q).text, action)
        e, why = run_store.load(db, data["rt"][0], kind, small["ids"])
        assert e is not None, why


def test_pool_unlimited_with_slotting_renders(client, seeded):
    """Pool com recurso infinito e posição pela saída: as bins novas não têm endereço, o "depois" fica vazio — a tela
    mostra "—" e o aviso, sem erro (antes: 500 ao formatar a zona de ouro)."""
    q = {"run": "1", "branch_id": seeded["b"], "warehouse_id": seeded["w"], "focus": "1", "bins_mode": "unlimited",
         "bin_source": "any", "basis": "max", "objective": "max_fill", "engine": "or", "tl_unlimited": "1", "slot": "1",
         "slot_metric": "lines", "slot_aisle_m": "3", "slot_bay_m": "1", "slot_golden_m": "5", "slot_v": "1",
         "slot_gold_s": "1", "slot_batch": "4", "slot_release": "1", "slot_bwait": "1", "slot_rows": "1", "slot_serp": "1",
         "slot_aff": "1", "slot_rearr": "1", "fill_limit": "85", "growth": "0", "geometry": "1", "rotation": "any",
         "single_type": "1", "recomp": "1", "recomp_pieces": "unlimited", "recomp_min": "1"}
    r = client.get("/optimization/pool", params=q)
    assert r.status_code == 200, r.text[-2000:]
    assert "Recurso infinito: as bins novas do plano ainda não têm endereço" in r.text
