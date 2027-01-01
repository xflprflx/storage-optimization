"""Pool com SKUs sem bin: "Aplicar todos" não grava nada e diz o motivo de cada um; "Aplicar só os completos" grava o
resto, deixando de fora os sem bin e os que dependem deles (iriam para bins de onde eles teriam de sair)."""
import re
from decimal import Decimal
from html import unescape
from types import SimpleNamespace as NS
from urllib.parse import unquote_plus

import pytest

from tests.plan_helper import finish


def test_pool_blocked_follows_dependencies():
    from services.pool_service import pool_blocked, short_reasons

    bx, by = NS(id=1, orig={"X": 5}), NS(id=2, orig={"Y": 4})
    px = NS(sku="X", allocations=[], physical_after={}, shortage=3, note="Não cabe em nenhum tipo de bin do escopo.")
    pz = NS(sku="Z", allocations=[(bx, 2)], physical_after={}, shortage=0, note="")  # Z vai para a bin de X
    pw = NS(sku="W", allocations=[(NS(id=3, orig={"Z": 1}), 1)], physical_after={}, shortage=0, note="")  # W depende de Z
    py = NS(sku="Y", allocations=[(by, 4)], physical_after={2: 4}, shortage=0, note="")  # Y fica: ninguém depende
    res = [NS(plans=[px, pz, pw, py])]
    good, blocked = pool_blocked(res)
    assert good == {"Y"}
    assert blocked == {"X": ("short", None), "Z": ("dep", "X"), "W": ("dep", "Z")}
    assert short_reasons(res, ["X"]) == "Não cabe em nenhum tipo de bin do escopo: X"


@pytest.fixture(scope="module")
def shop(client):
    """Filial AC: SKU pequeno espalhado em 2 endereços (o pool junta numa bin) e um SKU grande demais para as bins."""
    from database import SessionLocal
    from models import BinType, Branch, LocationBin, Product, StockItem, StorageLocation

    with SessionLocal() as db:
        br = Branch(code="AC", name="Só completos")
        bt = BinType(code="AC-G", name="Grande", height=Decimal(40), width=Decimal(60), length=Decimal(80))
        db.add_all([br, bt])
        db.flush()
        small = Product(sku="AC-SMALL", name="Pequeno", height=Decimal(5), width=Decimal(5), length=Decimal(5),
                        weight=Decimal("0.1"))
        big = Product(sku="AC-BIG", name="Enorme", height=Decimal(200), width=Decimal(200), length=Decimal(200),
                      weight=Decimal(1))
        db.add_all([small, big])
        db.flush()
        locs = []
        for i, (p, q) in enumerate([(small, 3), (small, 3), (big, 1)], start=1):
            loc = StorageLocation(branch_id=br.id, aisle="C", bay="01", level=str(i), position="1", compartment="",
                                  address=f"C-01-{i}-1")
            db.add(loc)
            db.flush()
            db.add(LocationBin(location_id=loc.id, bin_type_id=bt.id, quantity=1))
            db.add(StockItem(location_id=loc.id, product_id=p.id, quantity=Decimal(q)))
            locs.append(loc.id)
        db.commit()
        out = {"b": br.id, "bt": bt.id, "small": small.id, "big": big.id, "locs": locs}
    yield out
    from models import BinContent

    with SessionLocal() as db:  # o tipo de bin é global: limpa para não afetar outros testes
        db.query(BinContent).filter(BinContent.location_id.in_(out["locs"])).delete(synchronize_session=False)
        db.query(StockItem).filter(StockItem.location_id.in_(out["locs"])).delete(synchronize_session=False)
        db.query(LocationBin).filter(LocationBin.location_id.in_(out["locs"])).delete(synchronize_session=False)
        db.query(StorageLocation).filter(StorageLocation.id.in_(out["locs"])).delete(synchronize_session=False)
        db.query(Product).filter(Product.id.in_([out["small"], out["big"]])).delete(synchronize_session=False)
        db.query(BinType).filter_by(id=out["bt"]).delete()
        db.query(Branch).filter_by(id=out["b"]).delete()
        db.commit()


def _form(html: str) -> dict:
    m = re.search(r'<form method="post" action="/optimization/pool/apply" id="applyForm">(.*?)</form>', html, re.S)
    data: dict = {}
    for name, value in re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', m.group(1)):
        data.setdefault(name, []).append(unescape(value))
    return data


def test_apply_only_complete_skus(client, db, shop):
    from models import StockItem

    q = {"branch_id": shop["b"], "warehouse_id": "", "run": "1", "bins_mode": "existing", "objective": "min_bins",
         "engine": "heuristic", "geometry": "1", "rotation": "upright", "weight": "1", "fill_limit": "85", "growth": "0",
         "basis": "stock", "focus": "", "split": ""}
    page = client.get("/optimization/pool", params=q).text
    assert "Aplicar só os completos (1)" in page and 'value="complete"' in page
    data = _form(page)
    # aplicar todos: nada é gravado e a mensagem diz o motivo de cada SKU sem bin
    r = client.post("/optimization/pool/apply", data={**data, "scope": ["all"]}, follow_redirects=False)
    msg = unquote_plus(r.headers["location"])
    assert "level=danger" in msg and "AC-BIG" in msg and "Não cabe em nenhum tipo de bin" in msg and "só os" in msg
    db.expire_all()
    assert sorted(float(s.quantity) for s in db.query(StockItem).filter_by(product_id=shop["small"])) == [3, 3]
    # só os completos: o pequeno junta numa bin; o grande fica como está e aparece na mensagem
    r = client.post("/optimization/pool/apply", data={**data, "scope": ["complete"]}, follow_redirects=False)
    msg = unquote_plus(r.headers["location"])
    assert "level=danger" not in msg and "level=warning" not in msg, msg
    assert "Ficaram de fora 1 SKU(s) sem bin (AC-BIG)" in msg
    finish(client, r)
    db.expire_all()
    assert sorted(float(s.quantity) for s in db.query(StockItem).filter_by(product_id=shop["small"])) == [6]
    assert [float(s.quantity) for s in db.query(StockItem).filter_by(product_id=shop["big"])] == [1]
