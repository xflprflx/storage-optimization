"""Média da saída por dia: demanda recente, picos isolados, itens novos e a confiança da média."""
import io
import re
from datetime import date, timedelta
from decimal import Decimal

import pytest
from openpyxl import load_workbook
from sqlalchemy import delete, inspect, select, text

from models import BinContent, BinType, Branch, LocationBin, PickHistory, Product, StockItem, StorageLocation
from services.demand_rate import merge_flow, rates
from services.occupancy_plan import build
from services.site_import import ORDER_COLS, _map, _orders
from services.slotting import known_days, merge_history

START = date(2026, 1, 1)


def _day(i):
    return (START + timedelta(days=i)).isoformat()


def _read(orders, known=None):
    """[(dia, SKU, quantidade)] -> resumo; cada item é um pedido."""
    rows = [["Pedido", "Data", "SKU", "Quantidade"]] + [[f"P{i}-{d}-{s}", _day(d), s, str(q)] for i, (d, s, q) in enumerate(orders)]
    return _orders(rows, _map(rows[0], ORDER_COLS), False, known=known)


def _rates(orders, days, **kw):
    data = _read([*orders, (0, "BASE", 1), (days - 1, "BASE", 1)])  # BASE fixa o período
    return rates(data, data["flow"], days, **kw)


EQUAL = {"half_life": None, "peak_times": None}


def test_constant_demand_is_the_simple_mean():
    r = _rates([(d, "A", 3) for d in range(90)], 90)["A"]
    assert r.daily == pytest.approx(3.0) and r.simple == 3.0
    assert (r.new_days, r.peaks, r.trust, r.why) == (None, 0, "high", "") and r.margin == pytest.approx(0.0, abs=1e-6)


def test_recent_demand_weighs_more():
    orders = [(d, "SOBE", 2 if d < 60 else 8) for d in range(120)] + [(d, "CAI", 8 if d < 60 else 2) for d in range(120)]
    got = _rates(orders, 120, half_life=60.0)
    # os 60 dias recentes pesam o dobro dos 60 anteriores: (2 × 1 + 8 × 2) ÷ 3
    assert got["SOBE"].simple == 5.0 and got["SOBE"].daily == pytest.approx(6.0)
    assert got["CAI"].simple == 5.0 and got["CAI"].daily == pytest.approx(4.0)
    assert _rates(orders, 120, **EQUAL)["SOBE"].daily == pytest.approx(5.0)


def test_isolated_peak_counts_up_to_the_limit():
    orders = [(d, "A", 10) for d in range(30)] + [(15, "A", 400)]
    r = _rates(orders, 30, half_life=None)["A"]
    assert (r.peaks, r.peak_limit) == (1, 50.0)
    assert r.daily == pytest.approx((300 + 50) / 30) and r.simple == pytest.approx(700 / 30)
    assert _rates(orders, 30, **EQUAL)["A"].daily == pytest.approx(700 / 30)
    # pedidos grandes frequentes (1 em cada 3) são a demanda normal
    often = _rates([(d, "A", 400 if d % 3 == 0 else 10) for d in range(30)], 30, half_life=None)["A"]
    assert often.peaks == 0 and often.daily == pytest.approx(often.simple)
    # menos de 5 dias com saída: não dá para dizer o que é típico
    assert _rates([(0, "A", 1), (9, "A", 1), (18, "A", 1), (27, "A", 90)], 30)["A"].peaks == 0


def test_new_item_counts_from_the_first_sale():
    r = _rates([(d, "N", 10) for d in range(70, 90)], 90, half_life=None)["N"]
    assert r.new_days == 20 and r.daily == pytest.approx(10.0) and r.simple == pytest.approx(200 / 90)
    # novo há 5 dias: conta no mínimo 14
    r = _rates([(d, "N", 14) for d in range(85, 90)], 90, half_life=None)["N"]
    assert r.new_days == 14 and r.daily == pytest.approx(5.0)
    # saída única ou de giro baixo não é item novo
    got = _rates([(80, "UM", 9), (20, "RARO", 3), (50, "RARO", 3), (80, "RARO", 3), (30, "PAROU", 5), (31, "PAROU", 5)], 90, **EQUAL)
    assert {s: got[s].new_days for s in ("UM", "RARO", "PAROU")} == {"UM": None, "RARO": None, "PAROU": None}
    assert got["UM"].daily == pytest.approx(0.1)


def test_trust_of_the_mean():
    orders = ([(d, "UTIL", 5) for d in range(180) if d % 7 < 5] + [(d, "MES", 5) for d in range(0, 180, 30)]
              + [(d, "POUCO", 5) for d in (10, 70, 130)] + [(d, "NOVO", 5) for d in range(160, 180)]
              + [(d, "SEM", 5) for d in range(0, 180, 16)])
    got = _rates(orders, 180, **EQUAL)
    assert {s: (r.trust, r.why) for s, r in got.items() if s != "BASE"} == {
        "UTIL": ("high", ""), "MES": ("mid", "saídas irregulares"), "POUCO": ("low", "só 3 dia(s) com saída"),
        "NOVO": ("mid", "só 20 dia(s) de histórico"), "SEM": ("mid", "saídas irregulares")}
    # 6 saídas iguais em 180 dias: por dia, raiz((1 − p) ÷ (p × 180)), p = 6 ÷ 180; por semana, quase o mesmo
    assert (174 / 180 / 6) ** 0.5 <= got["MES"].margin < 0.41
    # irregular: a maior parte do volume num pedido só
    r = _rates([(d, "I", 1) for d in range(0, 90, 10)] + [(45, "I", 100)], 90, **EQUAL)["I"]
    assert (r.trust, r.why) == ("low", "saídas muito irregulares ou raras")
    assert _rates([(d, "C", 2) for d in range(10)], 10)["C"].why == "só 10 dia(s) de histórico"
    # a média simples também tem confiança
    r = _rates([(d, "N", 10) for d in range(70, 90)], 90, adjusted=False)["N"]
    assert r.daily == pytest.approx(r.simple) and r.new_days is None
    assert (r.trust, r.why) == ("low", "item novo: a média simples conta dias sem ele")
    r = _rates([(d, "N", 10) for d in range(6, 90)], 90, adjusted=False)["N"]
    assert r.trust == "high"  # começou pouco depois do início do histórico: quase não muda a média
    # 10 dias seguidos com saída no meio de 180: pelos dias pareceria razoável, pelas semanas não
    r = _rates([(d, "OBRA", 50) for d in range(80, 90)], 180, **EQUAL)["OBRA"]
    assert (r.trust, r.why) == ("low", "saídas muito irregulares ou raras")


def test_trust_falls_when_demand_changes():
    got = _rates([(d, "SOBE", 1 if d < 120 else 7) for d in range(180)] + [(d, "PAROU", 5) for d in range(140)]
                 + [(d, "LEVE", 10 if d < 120 else 14) for d in range(180)], 180)
    assert (got["SOBE"].trust, got["SOBE"].why) == ("low", "a demanda mudou: 7 por dia nas últimas 4 semanas")
    assert (got["PAROU"].trust, got["PAROU"].why) == ("low", "a demanda mudou: 0 por dia nas últimas 4 semanas")
    assert got["LEVE"].trust == "high"  # 14 para uma média de 12: menos de 25%


def test_flow_of_two_files_is_the_same_as_one():
    p1 = [(d, s, 1 + d % 4) for d in range(20) for s in "AB"]
    p2 = [(d, s, 2 + d % 3) for d in range(19, 40) for s in "BC"]  # o dia 19 está nos dois, com pedidos diferentes
    ids = {}
    def read(part, known=None):  # noqa: E306
        rows = [["Pedido", "Data", "SKU", "Quantidade"]]
        for p, k in part:
            rows += [[ids.setdefault((k, i), f"{k}{i}"), _day(d), s, str(q)] for i, (d, s, q) in enumerate(p)]
        return _orders(rows, _map(rows[0], ORDER_COLS), False, known=known)
    whole = read([(p1, "a"), (p2, "b")])
    for first, second in (((p1, "a"), (p2, "b")), ((p2, "b"), (p1, "a"))):
        old = read([first])
        new = read([(p1, "a"), (p2, "b")], known_days(old))  # o segundo arquivo repete o primeiro
        assert merge_flow(old["flow"], new["flow"]) == whole["flow"]
        assert merge_history(old, new)["skus"] == whole["skus"]
    lines = {s: sum(e[3] for e in v) for s, v in whole["flow"].items()}  # as linhas por dia somam as da base
    assert lines == {s: v[0] for s, v in whole["skus"].items()}
    short = {s: [e[:3] for e in v] for s, v in whole["flow"].items()}  # salvo antes das linhas por dia: a soma fica sem elas
    assert merge_flow(short, {"A": [[1, 2, 2, 1]]})["B"] == short["B"]
    assert all(len(e) == 3 for v in merge_flow(short, whole["flow"]).values() for e in v)
    assert merge_flow(None, whole["flow"]) is None and merge_flow(whole["flow"], None) is None


def test_gap_between_files_does_not_count():
    old = _read([(d, "A", 4) for d in range(20)])
    new = _read([(d, "A", 4) for d in range(200, 220)], known_days(old))
    data, flow = merge_history(old, new), merge_flow(old["flow"], new["flow"])
    r = rates(data, flow, 40, **EQUAL)["A"]
    assert r.daily == pytest.approx(4.0) and r.new_days is None


def test_undated_orders_and_impossible_dates():
    rows = [["Pedido", "Data", "SKU", "Quantidade"], ["1", "2026-01-01", "A", "10"], ["2", "", "A", "10"],
            ["3", "2026-01-10", "A", "10"], ["4", "", "B", "20"]]
    d = _orders(rows, _map(rows[0], ORDER_COLS), False)
    got = rates(d, d["flow"], 10, **EQUAL)
    assert got["A"].daily == pytest.approx(3.0) and got["B"].daily == 2.0 and got["B"].trust == ""
    rows.append(["5", "2026-02-31", "A", "10"])
    d = _orders(rows, _map(rows[0], ORDER_COLS), False)
    assert rates(d, d["flow"], 30)["A"].daily == pytest.approx(40 / 30)  # período inválido: média simples
    no_date = _orders([r[:1] + r[2:] for r in rows], {"order": 0, "sku": 1, "qty": 2}, False)
    assert no_date["flow"] is None


@pytest.fixture()
def branch(db):
    """Filial com a própria bin, apagadas no fim: o banco é o mesmo na suíte, e um projeto sem tipos de bin escolhidos usa
    todos os do cadastro."""
    br = _seed(db, "MD1")
    yield br
    db.rollback()
    ids = select(StorageLocation.id).where(StorageLocation.branch_id == br.id)
    for model in (BinContent, LocationBin, StockItem):
        db.execute(delete(model).where(model.location_id.in_(ids)))
    db.execute(delete(PickHistory).where(PickHistory.branch_id == br.id))
    db.execute(delete(StorageLocation).where(StorageLocation.branch_id == br.id))
    db.execute(delete(Product).where(Product.sku.like("MD1-%")))
    db.execute(delete(BinType).where(BinType.code == "MD1-B"))
    db.execute(delete(Branch).where(Branch.id == br.id))
    db.commit()


def _seed(db, code):
    br = Branch(code=code, name="Média")
    bt = BinType(code=f"{code}-B", name="B", height=Decimal(20), width=Decimal(30), length=Decimal(40))
    db.add_all([br, bt])
    db.flush()
    for n, s in enumerate(("NOVO", "PICO", "RARO"), 1):
        loc = StorageLocation(branch_id=br.id, aisle="M", bay="01", level="1", position=str(n), compartment="", address=f"{code}-01-1-{n}")
        p = Product(sku=f"{code}-{s}", name=s, height=Decimal(10), width=Decimal(10), length=Decimal(10), weight=Decimal("0.1"))
        db.add_all([loc, p])
        db.flush()
        db.add_all([LocationBin(location_id=loc.id, bin_type_id=bt.id, quantity=1),
                    StockItem(product_id=p.id, location_id=loc.id, quantity=Decimal(1))])
    db.commit()
    return br


def _send(client, bid, rows, mode=None):
    csv = "\n".join(";".join(r) for r in rows).encode()
    page = client.post("/imports/history/upload", data={"branch_id": str(bid), "back": "/imports/history"},
                       files={"file": ("h.csv", io.BytesIO(csv), "text/csv")})
    data = {"token": re.search(r'name="token" value="([^"]+)"', page.text)[1], "branch_id": str(bid), "kind": "orders",
            "sheet": "CSV", "filename": "h.csv", "back": "/imports/history", "col_order": "0", "col_date": "1", "col_sku": "2",
            "col_qty": "3", **({"mode": mode} if mode else {})}
    r = client.post("/imports/history/confirm", data=data, follow_redirects=False)
    assert r.status_code == 303
    return client.get(r.headers["location"]).text


def test_import_plan_page_and_export(client, db, branch):
    br = branch
    orders = ([(d, "NOVO", 4) for d in range(70, 90)] + [(d, "PICO", 2) for d in range(90)] + [(45, "PICO", 300)]
              + [(0, "RARO", 3), (89, "RARO", 3)])
    rows = [["Pedido", "Data", "SKU", "Quantidade"]] + [[f"P{i}", _day(d), f"MD1-{s}", str(q)] for i, (d, s, q) in enumerate(orders)]
    _send(client, br.id, rows[:1] + rows[1:])
    url = f"/optimization/occupancy?branch_id={br.id}&target=85&cover_days=2&run=1&recent="
    page = client.get(url).text
    assert "contado desde a 1ª saída: 20 dias" in page and "1 pico(s) limitado(s) a 10 un." in page and "confiança baixa" in page
    assert f"/demand/item?branch_id={br.id}&amp;sku=" in page and "avg=adj&amp;recent=&amp;peak=" in page  # a análise com os ajustes do plano
    assert "1 SKU(s) estão com a média pouco confiável" in page and "Todos os dias do histórico pesam igual" in page
    ws = load_workbook(io.BytesIO(client.get(url.replace("occupancy?", "occupancy/plan.xlsx?")).content)).active
    head = [c.value for c in ws[2]]
    got = {r[0].value: dict(zip(head, [c.value for c in r])) for r in ws.iter_rows(min_row=3)}
    assert got["MD1-NOVO"]["Saída por dia"] == 4 and got["MD1-NOVO"]["Item novo: dias contados"] == 20
    assert got["MD1-NOVO"]["Max pela cobertura"] == 8 and got["MD1-RARO"]["Confiança da média"] == "baixa"
    assert got["MD1-RARO"]["Motivo da confiança"] == "só 2 dia(s) com saída"
    simple = client.get(url + "&avg=simple").text
    assert "contado desde a 1ª saída: 20 dias" not in simple and "confiança" in simple
    # endereço salvo antes destes campos: valem os padrões
    assert 'name="recent" inputmode="decimal" value="60"' in client.get(url.replace("&recent=", "")).text
    for bad in ("recent=0", "recent=x", "peak=0,5", "peak=nan"):
        assert "Aplicar max levels" not in client.get(url.replace("&recent=", "") + "&" + bad).text
    # a tela Demanda usa a mesma média, com os valores padrão
    demand = client.get(f"/demand?branch_id={br.id}").text
    assert "média ajustada (demanda recente" in demand

    # histórico salvo antes desta versão: média simples, com aviso, também depois de somar outro período
    db.expire_all()
    h = db.query(PickHistory).filter_by(branch_id=br.id).one()
    h.flow = None
    db.commit()
    page = client.get(url).text
    assert "não tem as saídas de cada dia" in page and "confiança baixa" not in page
    more = [rows[0], ["X1", _day(95), "MD1-RARO", "1"]]
    assert "continua pela média simples" in _send(client, br.id, more, "add")
    db.expire_all()
    assert db.query(PickHistory).filter_by(branch_id=br.id).one().flow is None
    _send(client, br.id, rows, "replace")
    db.expire_all()
    ids = [i for (i,) in db.query(StorageLocation.id).filter_by(branch_id=br.id)]
    S = build(db, br.id, ids, 85)["summary"]
    db.rollback()
    assert S["adjusted"] and (S["new_items"], S["peaks"]) == (1, 1) and S["trust"]["low"] == 1


def test_old_database_gets_the_column(db):
    from database import _add_missing_columns, engine

    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE pick_histories DROP COLUMN flow"))
        _add_missing_columns(conn)
        assert "flow" in {c["name"] for c in inspect(conn).get_columns("pick_histories")}
