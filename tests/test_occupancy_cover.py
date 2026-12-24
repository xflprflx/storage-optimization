"""Plano de ocupação com cobertura máxima: o max level sugerido é o menor entre o espaço e a saída de N dias."""
from decimal import Decimal
from io import BytesIO

import pytest
from openpyxl import load_workbook

from models import (BinType, Branch, LocationBin, PackagingModel, PickHistory, Product, ProductPackaging, StockItem,
                    StockPolicy, StorageLocation)
from services.occupancy_plan import build, cover_limit


@pytest.mark.parametrize("args, expected", [
    ((2.0, 5), (10, 10, "days")),
    ((0.1, 30), (3, 3, "days")),  # 0,1 × 30 sem erro de ponto flutuante
    ((0.5, 7), (3, 3, "days")),  # 3,5: arredonda para baixo, para não passar dos dias
    ((2.0, 6, None, 5), (12, 10, "days")),  # 12 → 2 embalagens de 5
    ((0.1, 10, None, 5), (1, 5, "pack")),  # 1 unidade → uma embalagem
    ((0.01, 10), (0, 1, "pack")),
    ((1.0, 5, 8), (5, 8, "min")),
    ((1.0, 5, 8, 5), (5, 10, "min")),  # min 8 → 2 embalagens de 5
])
def test_cover_limit(args, expected):
    assert cover_limit(*args) == expected


def _seed(db, code: str, history: bool = True):
    """Um SKU por endereço, cada um numa bin em que cabem 19 unidades a 80% (15 em embalagens de 5)."""
    br = Branch(code=code, name="Cobertura")
    bt = BinType(code=f"{code}-B", name="B", height=Decimal(20), width=Decimal(30), length=Decimal(40))
    m = PackagingModel(code=f"{code}-CX", name="CX", height=Decimal(10), width=Decimal(10), length=Decimal(50))
    db.add_all([br, bt, m])
    db.flush()
    # sku: (saldo, min, max, unidades que saíram em 30 dias, embalagem de 5)
    skus = {"DIAS": (3, 2, 5, 60, False), "ESPACO": (3, None, 5, 300, False), "SEM": (3, None, 5, 0, False),
            "SALDO": (12, None, None, 60, False), "MAX": (3, None, 15, 60, False), "MIN": (3, 13, 14, 60, False),
            "CX": (3, None, None, 75, True)}
    ids = []
    for n, (s, (qty, mn, mx, _out, pack)) in enumerate(skus.items(), 1):
        loc = StorageLocation(branch_id=br.id, aisle="C", bay="01", level="1", position=str(n), compartment="",
                              address=f"{code}-01-1-{n}")
        p = Product(sku=f"{code}-{s}", name=s, height=Decimal(10), width=Decimal(10), length=Decimal(10),
                    weight=Decimal("0.1"))
        db.add_all([loc, p])
        db.flush()
        if pack:
            k = ProductPackaging(model=m, name=m.code, inner_qty=5, sort=1)
            k.branches.append(br)
            p.packagings.append(k)
        db.add_all([LocationBin(location_id=loc.id, bin_type_id=bt.id, quantity=1),
                    StockItem(product_id=p.id, location_id=loc.id, quantity=Decimal(qty))])
        if mn or mx:
            db.add(StockPolicy(branch_id=br.id, product_id=p.id, min_level=mn, max_level=mx))
        ids.append(loc.id)
    if history:
        db.add(PickHistory(branch_id=br.id, filename="h", data={
            "skus": {f"{code}-{s}": [1, v[3]] for s, v in skus.items() if v[3]}, "dates": ["2026-01-01", "2026-01-30"]}))
    db.commit()
    return br, ids


def _by(plan, f):
    return {r.name: f(r) for r in plan["rows"]}


def test_cover_days_limits_max_level(db):
    br, ids = _seed(db, "CB1")
    free = build(db, br.id, ids, 80, only_increase=False)
    assert _by(free, lambda r: r.new_max) == {"DIAS": 19, "ESPACO": 19, "SEM": 19, "SALDO": 19, "MAX": 19, "MIN": 19,
                                               "CX": 15}
    assert free["summary"]["limited"] == 0 and {r.rule for r in free["rows"]} == {""}
    plan = build(db, br.id, ids, 80, only_increase=False, cover_days=5)
    assert _by(plan, lambda r: r.new_max) == {"DIAS": 10, "ESPACO": 19, "SEM": 19, "SALDO": 12, "MAX": 10, "MIN": 13,
                                               "CX": 10}
    assert _by(plan, lambda r: r.rule) == {
        "DIAS": "Limitado pela cobertura", "ESPACO": "Limitado pelo espaço",
        "SEM": "Sem saída no histórico: só pelo espaço", "SALDO": "Acima do limite: mantido o saldo",
        "MAX": "Limitado pela cobertura", "MIN": "Acima do limite: mantido o min level",
        "CX": "Limitado pela cobertura"}
    S = plan["summary"]
    assert (S["limited"], S["cover_kept"], S["no_history"], S["lowered"]) == (5, 2, 1, 2)
    assert {r.note for r in plan["rows"]} == {""}  # reduzir pela cobertura não é "não cabe nas bins"
    inc = build(db, br.id, ids, 80, only_increase=True, cover_days=5)
    assert _by(inc, lambda r: r.new_max)["MAX"] == 15 and _by(inc, lambda r: r.new_max)["MIN"] == 14
    assert _by(inc, lambda r: r.rule)["MAX"] == "Acima do limite: mantido o max atual (Só aumentar)"
    assert inc["summary"]["lowered"] == 0
    db.rollback()


def test_cover_days_page_export_and_apply(client, db):
    br, _ids = _seed(db, "CB2")
    base = f"branch_id={br.id}&target=80&round_packs=1&days=30&unitization=branch&run=1"
    url = "/optimization/occupancy"
    page = client.get(f"{url}?{base}&only_increase=1&cover_days=5").text
    assert "a saída de 5 dias" in page and "desmarque para reduzi-lo" in page
    assert "espaço: 19 · cobertura: 10" in page and 'name="p_cover_days" value="5"' in page
    assert "desmarque para reduzi-lo" not in client.get(f"{url}?{base}&cover_days=5").text
    assert "a saída de" not in client.get(f"{url}?{base}&cover_days=").text
    for bad in ("0", "-3", "abc", "nan", "inf"):
        text = client.get(f"{url}?{base}&cover_days={bad}").text
        assert "Cobertura máxima: informe um número de dias" in text and "Aplicar max levels" not in text
    ws = load_workbook(BytesIO(client.get(f"{url}/plan.xlsx?{base}&cover_days=5").content)).active
    head = [c.value for c in ws[2]]
    row = next(dict(zip(head, [c.value for c in r])) for r in ws.iter_rows(min_row=3) if r[0].value == "CB2-DIAS")
    assert (row["Max pelo espaço"], row["Max pela cobertura"], row["Max level sugerido"]) == (19, 10, 10)
    assert row["Regra aplicada"] == "Limitado pela cobertura"
    r = client.post(f"{url}/apply", data={"p_branch_id": str(br.id), "p_target": "80", "p_round_packs": "1",
                                          "p_days": "30", "p_cover_days": "5", "scope": "all"}, follow_redirects=False)
    assert r.status_code == 303 and "cover_days=5" in r.headers["location"]
    db.expire_all()
    got = {p.sku: float(q) for p, q in db.query(Product, StockPolicy.max_level).join(
        StockPolicy, StockPolicy.product_id == Product.id).filter(StockPolicy.branch_id == br.id)}
    assert got == {"CB2-DIAS": 10, "CB2-ESPACO": 19, "CB2-SEM": 19, "CB2-SALDO": 12, "CB2-MAX": 10, "CB2-MIN": 13,
                   "CB2-CX": 10}


def test_cover_days_without_branch_history(client, db):
    br, _ids = _seed(db, "CB3", history=False)
    page = client.get(f"/optimization/occupancy?branch_id={br.id}&target=80&cover_days=5&run=1").text
    assert "A cobertura máxima não foi aplicada" in page and "a saída de 5 dias" not in page
