"""Tipos de material que não permitem aumentar o max level (ex.: obsoletos) no plano de ocupação."""
from decimal import Decimal
from io import BytesIO

import pytest
from openpyxl import load_workbook
from sqlalchemy import delete

from models import BinType, Branch, LocationBin, MaterialTypeRule, Product, StockItem, StockPolicy, StorageLocation
from services.material_service import blocked_materials, material_rules, save_material_rules
from services.occupancy_plan import build


@pytest.fixture(autouse=True)
def _clean(db):
    yield
    db.rollback()
    db.execute(delete(MaterialTypeRule))
    db.commit()


def _seed(db, code: str):
    """Um SKU por endereço, cada um numa bin em que cabem 19 unidades a 80%."""
    br = Branch(code=code, name="Material")
    bt = BinType(code=f"{code}-B", name="B", height=Decimal(20), width=Decimal(30), length=Decimal(40))
    db.add_all([br, bt])
    db.flush()
    # nome: (tipo de material, saldo, max level)
    skus = {"NORMAL": (f"{code} Ativo", 3, 5), "OBS": (f"{code} Obsoleto", 3, 5), "SALDO": (f"{code} Obsoleto", 12, 5),
            "ZERO": (f"{code} Obsoleto", 3, 0), "FRACAO": (f"{code} Obsoleto", 3, Decimal("5.5")),
            "ACIMA": (f"{code} Obsoleto", 3, 30), "SEMMAX": (f"{code} OBSOLETO", 3, None)}
    ids = []
    for n, (s, (mat, qty, mx)) in enumerate(skus.items(), 1):
        loc = StorageLocation(branch_id=br.id, aisle="M", bay="01", level="1", position=str(n), compartment="",
                              address=f"{code}-01-1-{n}")
        p = Product(sku=f"{code}-{s}", name=s, material_type=mat, height=Decimal(10), width=Decimal(10),
                    length=Decimal(10), weight=Decimal("0.1"))
        db.add_all([loc, p])
        db.flush()
        db.add_all([LocationBin(location_id=loc.id, bin_type_id=bt.id, quantity=1),
                    StockItem(product_id=p.id, location_id=loc.id, quantity=Decimal(qty))])
        if mx is not None:
            db.add(StockPolicy(branch_id=br.id, product_id=p.id, max_level=mx))
        ids.append(loc.id)
    db.commit()
    return br, ids


def _max(plan):
    return {r.name: r.new_max for r in plan["rows"]}


def test_blocked_material_never_raises_max(db):
    br, ids = _seed(db, "MT1")
    assert _max(build(db, br.id, ids, 80)) == {"NORMAL": 19, "OBS": 19, "SALDO": 19, "ZERO": 19, "FRACAO": 19,
                                               "ACIMA": 30, "SEMMAX": 19}
    assert save_material_rules(db, {"MT1 Obsoleto": False, "MT1 Ativo": True}) == 1
    plan = build(db, br.id, ids, 80)
    assert _max(plan) == {"NORMAL": 19, "OBS": 5, "SALDO": 5, "ZERO": 0, "FRACAO": 5.5, "ACIMA": 30, "SEMMAX": None}
    rows = {r.name: r for r in plan["rows"]}
    assert {n for n, r in rows.items() if r.blocked} == {"OBS", "SALDO", "ZERO", "FRACAO", "SEMMAX"}
    assert rows["OBS"].rule == "Tipo de material não permite aumentar: mantido o max atual" and rows["ACIMA"].rule == ""
    assert rows["SEMMAX"].note == "Sem max level e o tipo de material não permite aumentar: fica de fora."
    S = plan["summary"]
    assert (S["blocked"], S["raised"], S["planned"], S["skipped"], S["limited"]) == (5, 1, 6, 1, 0)
    # sem "só aumentar", o plano ainda pode reduzir
    assert _max(build(db, br.id, ids, 80, only_increase=False))["ACIMA"] == 19


def test_save_rules_keeps_types_not_shown(db):
    _seed(db, "MT2")
    save_material_rules(db, {"MT2 Obsoleto": False, "": False, "MT2 Antigo": False})
    assert blocked_materials(db) == {"mt2 obsoleto", "", "mt2 antigo"}
    rows = {r["name"]: r for r in material_rules(db) if r["name"].startswith("MT2") or not r["name"]}
    assert rows["MT2 Antigo"] == {"name": "MT2 Antigo", "products": 0, "allow": False}  # sem produto: dá para liberar
    assert rows["MT2 Ativo"]["allow"] is True
    assert sum(r["products"] for n, r in rows.items() if n.casefold() == "mt2 obsoleto") == 6
    assert save_material_rules(db, {"MT2 OBSOLETO": True}) == 1
    assert blocked_materials(db) == {"", "mt2 antigo"}
    assert save_material_rules(db, {"MT2 OBSOLETO": True}) == 0


def test_page_saves_and_plan_respects_it(client, db):
    br, _ids = _seed(db, "MT3")
    page = client.get("/material-types").text
    assert 'name="allow" value="MT3 Ativo"' in page
    r = client.post("/material-types", data={"names": ["MT3 Ativo", "MT3 Obsoleto"], "allow": ["MT3 Ativo"]},
                    follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    assert blocked_materials(db) == {"mt3 obsoleto"}
    ws = load_workbook(BytesIO(client.get("/material-types?_export=xlsx&_t=0").content)).active
    exported = {r[0].value: r[2].value for r in ws.iter_rows()}
    assert (exported["MT3 Ativo"], exported["MT3 OBSOLETO"]) == ("Sim", "Não")
    q = f"branch_id={br.id}&target=80&only_increase=1&days=30&unitization=branch&run=1"
    page = client.get(f"/optimization/occupancy?{q}").text
    assert "Sem aumento pelo tipo de material: <b>5</b>" in page
    ws = load_workbook(BytesIO(client.get(f"/optimization/occupancy/plan.xlsx?{q}").content)).active
    head = [c.value for c in ws[2]]
    row = next(dict(zip(head, [c.value for c in r])) for r in ws.iter_rows(min_row=3) if r[0].value == "MT3-OBS")
    assert (row["Max level sugerido"], row["Regra aplicada"]) == (
        5, "Tipo de material não permite aumentar: mantido o max atual")
    client.post("/optimization/occupancy/apply", data={"p_branch_id": str(br.id), "p_target": "80", "p_only_increase": "1",
                                                      "p_days": "30", "scope": "all"}, follow_redirects=False)
    db.expire_all()
    got = {p.name: float(q) for p, q in db.query(Product, StockPolicy.max_level).join(
        StockPolicy, StockPolicy.product_id == Product.id).filter(StockPolicy.branch_id == br.id)}
    assert got == {"NORMAL": 19, "OBS": 5, "SALDO": 5, "ZERO": 0, "FRACAO": 5.5, "ACIMA": 30}


def test_spelling_does_not_depend_on_the_row_order():
    """O mesmo tipo com grafias diferentes: a lista mostra sempre a mesma, na ordem que o banco devolver."""
    from types import SimpleNamespace as NS

    from services.material_service import material_types

    rows = [("Ativo", 1), ("Obsoleto", 1), ("OBSOLETO", 1), ("", 2)]
    lists = [material_types(NS(execute=lambda _q, rs=rs: rs)) for rs in (rows, rows[::-1])]
    assert lists[0] == lists[1] == [("Ativo", 1), ("OBSOLETO", 1), ("Obsoleto", 1), ("", 2)]
