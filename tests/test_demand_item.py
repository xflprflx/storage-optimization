"""Análise do item: tendência, época do ano, dia da semana, regularidade e a memória de cálculo da média e da confiança."""
import html
import math
import re
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO

import pytest
from openpyxl import load_workbook

from models import Branch, PickHistory, Product, StockItem, StockPolicy, StorageLocation
from services.demand import build as demand_build
from services.demand_item import analyse, build, chart, fit, readings, ticks, trust_rules
from services.demand_rate import rates


def _hist(start: date, days: int, **skus):
    """SKU -> função (posição do dia, data) -> unidades; um pedido por dia."""
    flow, tot = {}, {}
    for s, f in skus.items():
        es = [[(start + timedelta(days=i)).toordinal(), float(q), float(q)] for i in range(days)
              if (q := f(i, start + timedelta(days=i)))]
        flow[s], tot[s] = es, [len(es), sum(e[1] for e in es)]
    return {"kind": "orders", "orders": days, "lines": sum(v[0] for v in tot.values()), "skus": tot,
            "dates": [start.isoformat(), (start + timedelta(days=days - 1)).isoformat()]}, flow


def _run(start, days, half_life=60.0, adjusted=True, **skus):
    data, flow = _hist(start, days, **skus)
    rs = rates(data, flow, days, half_life, 5.0, adjusted)
    return {s: (analyse(data, flow, s, rs[s], half_life if adjusted else None), rs[s]) for s in skus}


def _head(a, r, title):
    return next(x for x in readings(a, r) if x["title"] == title)


def test_fit_and_ticks():
    slope, base, err = fit([1, 2, 3, 4], [3, 5, 7, 9])
    assert (slope, base) == (2.0, 1.0) and err == pytest.approx(0.0, abs=1e-9)
    # y = 0, 2, 1, 3: reta 0,3 + 0,8x; resíduos −0,3, 0,9, −0,9, 0,3; erro = raiz(1,8 ÷ 2 ÷ 5)
    slope, base, err = fit([0, 1, 2, 3], [0, 2, 1, 3])
    assert (slope, base, err) == pytest.approx((0.8, 0.3, math.sqrt(0.18)))
    assert ticks(37) == [0, 10, 20, 30, 40] and ticks(0) == [0.0, 1.0] and ticks(0.8) == pytest.approx([0, 0.2, 0.4, 0.6, 0.8])


def test_parts_add_up_to_the_mean_and_margin():
    for adjusted in (True, False):
        got = _run(date(2026, 1, 1), 150, adjusted=adjusted, BASE=lambda i, d: 1,
                   PICO=lambda i, d: 600 if i == 70 else 5 + i % 4 if i % 3 else 0, NOVO=lambda i, d: 8 + i % 5 if i >= 90 else 0)
        for s, (a, r) in got.items():
            assert sum(m["weighted"] for m in a["months"]) / sum(m["wdays"] for m in a["months"]) == pytest.approx(r.daily)
            assert sum(w["weighted"] for w in a["weeks"]) == pytest.approx(r.weighted)
            assert sum(e["weighted"] for e in a["rows"]) == pytest.approx(r.weighted)
            assert math.sqrt(a["weeks_square"]) / r.weight == pytest.approx(r.err_week, abs=1e-9)
            assert math.sqrt(a["sales_square"] + a["idle_square"]) / r.weight == pytest.approx(r.err_day, abs=1e-7)
            assert max(r.err_week, r.err_day) / a["avg"] == pytest.approx(r.margin, abs=1e-9)
            order = ("low", "mid", "high")
            assert min((x["level"] for x in trust_rules(a, r, adjusted)), key=order.index) == r.trust, (s, adjusted)
        assert got["NOVO"][0]["days"] == (60 if adjusted else 150) and got["NOVO"][0]["before"] == (0 if adjusted else 90)
        assert sum(w["cut"] for w in got["PICO"][0]["weeks"]) == (600 - got["PICO"][1].peak_limit if adjusted else 0)


def test_trend():
    got = _run(date(2026, 1, 1), 140, SOBE=lambda i, d: 10 + i // 7, CAI=lambda i, d: 30 - i // 7, IGUAL=lambda i, d: 4,
               SOLTO=lambda i, d: 40 if (i // 7) % 4 == 0 and i % 7 == 0 else 1 if i % 7 == 0 else 0)
    t = got["SOBE"][0]["trend"]
    assert (t["kind"], t["weeks"]) == ("up", 20) and t["slope"] == pytest.approx(7.0)
    assert (t["first"], t["last"]) == (pytest.approx(10.0), pytest.approx(29.0))
    assert got["CAI"][0]["trend"]["kind"] == "down" and got["IGUAL"][0]["trend"]["kind"] == "stable"
    assert got["SOLTO"][0]["trend"]["kind"] == "unclear"
    # sobe sempre, mas pouco: 20 → 22 por dia
    assert _run(date(2026, 1, 1), 140, A=lambda i, d: 20 + i / 70)["A"][0]["trend"]["kind"] == "stable"
    a, r = _run(date(2026, 1, 1), 50, A=lambda i, d: 4)["A"]
    assert a["trend"] == {"weeks": 7, "kind": "short"} and _head(a, r, "Tendência")["head"] == "Ainda não dá para dizer"


def test_one_year_never_confirms_a_season():
    a, r = _run(date(2026, 1, 1), 358, A=lambda i, d: 30 if d.month in (11, 12) else 10)["A"]  # até 24/12
    s = a["season"]
    assert (s["kind"], s["months"], s["when"]) == ("short", 11, (2027, 12))
    x = _head(a, r, "Época do ano")
    assert x["head"] == "Ainda não dá para confirmar"
    assert "Há 11 meses completos e seguidos; com 24, em 12/2027" in x["text"][0] and "o mês mais forte foi 11/2026" in x["text"][1]
    assert not a["months"][-1]["full"] and a["months"][-1]["days"] == 24
    assert "parte disso pode ser só uma época do ano" in " ".join(_head(a, r, "Tendência")["text"])


def test_season_needs_the_same_months_in_every_year():
    two = _run(date(2024, 1, 1), 731, NATAL=lambda i, d: 30 if d.month in (11, 12) else 10,
               MUDA=lambda i, d: 30 if (d.year, d.month) in ((2024, 3), (2025, 9)) else 10,
               CRESCE=lambda i, d: 5 + i // 30, DEGRAU=lambda i, d: 5 if i < 366 else 20, IGUAL=lambda i, d: 10)
    s = two["NATAL"][0]["season"]
    assert (s["kind"], s["years"], sorted(s["high"]), sorted(s["low"])) == ("repeats", 2, [11, 12], [])  # 10 ÷ 13,33 = 75%: no limite, não passa
    assert s["alike"] == pytest.approx(1.0, abs=0.01)
    # 10 e 30 por dia: média do ano = (10 × 305 + 30 × 61) ÷ 366 em 2024
    assert s["table"][11]["years"][0] == (2024, pytest.approx(30 / (4880 / 366)))
    assert {k: two[k][0]["season"]["kind"] for k in ("MUDA", "CRESCE", "DEGRAU", "IGUAL")} == dict.fromkeys(
        ("MUDA", "CRESCE", "DEGRAU", "IGUAL"), "differs")


def test_weekday_ignores_days_the_branch_is_closed():
    got = _run(date(2026, 1, 5), 140, SEG=lambda i, d: 50 if d.weekday() == 0 else 10 if d.weekday() < 5 else 0,
               UTIL=lambda i, d: 10 if d.weekday() < 5 else 0, RARO=lambda i, d: 5 if i % 35 == 0 or i == 3 or i == 60 else 0)
    k = got["SEG"][0]["weekday"]
    assert k["base"] == pytest.approx(18.0) and [x["mark"] for x in k["rows"]] == ["high", "", "", "", "", "", ""]
    assert [x["open"] for x in k["rows"]] == [True] * 5 + [False] * 2
    assert got["UTIL"][0]["weekday"]["kind"] == "even"  # sai igual nos dias em que a filial trabalha
    assert got["RARO"][0]["weekday"]["kind"] == "even"  # poucas saídas, todas em segundas: pode ser acaso


def test_regularity_and_stopped_item():
    got = _run(date(2026, 1, 1), 140, REG=lambda i, d: 3, ERR=lambda i, d: 50 if i % 28 == 0 else 1 if i % 7 == 0 else 0,
               ESP=lambda i, d: 9 if i % 21 == 0 else 0, PAROU=lambda i, d: 3 if i < 100 else 0)
    assert {s: a["regular"]["kind"] for s, (a, _r) in got.items()} == {"REG": "smooth", "ERR": "erratic", "ESP": "sparse", "PAROU": "sparse"}
    assert (got["ESP"][0]["regular"]["sold"], got["ESP"][0]["regular"]["weeks"]) == (7, 20)
    a, r = got["PAROU"]
    assert "Atenção: está há 40 dia(s) sem saída, mais do que qualquer intervalo anterior (1 dia(s))." in _head(a, r, "Regularidade")["text"]
    assert len(_head(*got["REG"], "Regularidade")["text"]) == 1


def test_chart_geometry():
    c = chart([{"value": 50, "label": "a", "tip": []}, {"value": 25, "extra": 75, "label": "b", "tip": [], "trend": 100}], 260, 226, line=50)
    a, b = c["bars"]
    assert (c["y0"], c["y1"]) == (200, 18) and (a["y"], a["h"], b["ey"], b["eh"], c["line"]) == (109.0, 91.0, 18.0, 136.5, 109.0)
    assert c["points"] == f"{b['cx']},18.0" and not c["broken"]
    # o pico que passa do dobro das outras é cortado no alto, com o total escrito
    c = chart([{"value": 80, "label": "a", "tip": []}, {"value": 100, "extra": 900, "label": "b", "tip": []}], 260, 226)
    a, b = c["bars"]
    assert c["broken"] and c["ticks"][-1][1] == 150 and (b["ey"], b["text"], a["cut"]) == (18.0, "1.000", False)


# --------------------------------------------------------------------------- #
# A tela
# --------------------------------------------------------------------------- #
def _seed(db, code, days=358, flow=True, **data):
    br = Branch(code=code, name="Análise")
    db.add(br)
    db.flush()
    loc = StorageLocation(branch_id=br.id, aisle="A", bay="01", level="1", position="1", compartment="", address=f"{code}-01-1-1")
    p = Product(sku=f"{code}-A/1 &", name="Produto <A>")
    db.add_all([loc, p])
    db.flush()
    db.add_all([StockItem(product_id=p.id, location_id=loc.id, quantity=Decimal(300)),
                StockPolicy(branch_id=br.id, product_id=p.id, min_level=100, max_level=600)])
    d, f = _hist(date(2026, 1, 1), days, **{p.sku: lambda i, d: 0 if d.weekday() > 4 else 900 if i == 98 else 8 + i // 30,
                                            f"{code}-FORA": lambda i, d: 5 if i % 40 == 0 else 0})
    db.add(PickHistory(branch_id=br.id, filename="p.xlsx", data={**d, **data}, flow=f if flow else None))
    db.commit()
    return br, p


def test_page_matches_the_demand_screen(client, db):
    br, p = _seed(db, "DI1")
    d = build(db, br.id, p.sku)
    row = next(x for x in demand_build(db, br.id)["rows"] if x.sku == p.sku)
    assert (d["rate"].daily, d["stock_days"], d["per_month"], d["abc"], d["pqr"]) == (row.daily, row.coverage, row.per_month, row.abc, row.pqr)
    page = client.get("/demand/item", params={"branch_id": br.id, "sku": p.sku})
    assert page.status_code == 200 and "Produto &lt;A&gt;" in page.text
    for t in ("Saídas por semana e tendência", "Saída por dia em cada mês", "Saída por dia da semana", "Memória de cálculo",
              "Subindo", "Ainda não dá para confirmar", "1 pedido(s) passaram"):
        assert t in page.text, t
    assert "Época do ano: os mesmos meses em anos diferentes" not in page.text
    # os atalhos da Demanda e do produto levam à tela
    for src in (f"/demand?branch_id={br.id}", f"/products/{p.id}"):
        href = next(html.unescape(h) for h in re.findall(r'href="(/demand/item\?[^"]+)"', client.get(src).text) if "FORA" not in h)
        assert "Memória de cálculo" in client.get(href).text
    fora = client.get("/demand/item", params={"branch_id": br.id, "sku": "DI1-FORA"}).text
    assert "fora do cadastro" in fora and "Memória de cálculo" in fora


def test_page_follows_the_plan_settings(client, db):
    br, p = _seed(db, "DI2")
    q = {"branch_id": br.id, "sku": p.sku}
    plain = client.get("/demand/item", params={**q, "avg": "adj", "recent": "", "peak": ""}).text
    assert "Todos os dias do histórico pesam igual." in plain and "Picos: sem tratamento." in plain
    simple = client.get("/demand/item", params={**q, "avg": "simple", "recent": "60", "peak": "5"}).text
    assert "Média ajustada" not in simple and "Dias antes da primeira saída (média simples)" in simple
    assert "metade 60 dias antes" in client.get("/demand/item", params={**q, "recent": "abc", "peak": "0,5"}).text  # inválidos: o padrão


def test_export_of_the_daily_table(client, db):
    br, p = _seed(db, "DI3")
    data = client.get("/demand/item", params={"branch_id": br.id, "sku": p.sku, "_export": "xlsx"}).content
    rows = [[c.value for c in r] for r in load_workbook(BytesIO(data)).active.iter_rows()]
    assert rows[0][:4] == ["Data", "Unidades", "Maior pedido", "Unidades contadas"]
    assert len(rows) == 1 + build(db, br.id, p.sku)["a"]["sales"]


def test_history_without_daily_flow_or_sku(client, db):
    br, p = _seed(db, "DI4", flow=False)
    q = {"branch_id": br.id, "sku": p.sku}
    page = client.get("/demand/item", params=q).text
    assert "reenvie o arquivo de pedidos" in page and "Memória de cálculo" not in page and "média simples" in page
    for code, kw, text in (("DI5", {"dates": None}, "não têm data"), ("DI6", {"dates": None, "kind": "column"}, "coluna Saída")):
        b2, p2 = _seed(db, code, flow=False, **kw)
        assert text in client.get("/demand/item", params={"branch_id": b2.id, "sku": p2.sku}).text
    for bad in ({**q, "sku": "NAO-EXISTE"}, {"branch_id": 999999, "sku": p.sku}, {}):
        r = client.get("/demand/item", params=bad, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/demand?")


def test_single_sale_and_short_history(client, db):
    br = Branch(code="DI7", name="Curto")
    db.add(br)
    db.flush()
    d, f = _hist(date(2026, 5, 31), 1, UM=lambda i, d: 3)
    db.add(PickHistory(branch_id=br.id, filename="p.xlsx", data=d, flow=f))
    db.commit()
    page = client.get(f"/demand/item?branch_id={br.id}&sku=UM")
    assert page.status_code == 200 and page.text.count("Ainda não dá para dizer") == 3
