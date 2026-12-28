"""Tela Demanda: ABC por unidades, PQR por frequência, a matriz das duas e as estatísticas por SKU."""
from decimal import Decimal
from io import BytesIO

from openpyxl import load_workbook

from models import Branch, PickHistory, Product, StockItem, StockPolicy, StorageLocation
from routers.layout import _branch_curve
from services.branch_insights import build as insights
from services.demand import build, curve, select_rows
from services.slotting import sku_report

# SKU: [linhas de pedido, unidades]
SKUS = {"VOL": [3, 800.0], "MIX": [80, 150.0], "FREQ": [15, 30.0], "RARO": [2, 20.0]}


def _seed(db, code: str, **data):
    br = Branch(code=code, name="Demanda")
    db.add(br)
    db.flush()
    loc = StorageLocation(branch_id=br.id, aisle="D", bay="01", level="1", position="1", compartment="", address=f"{code}-01-1-1")
    ps = {s: Product(sku=f"{code}-{s}", name=f"Produto {s}") for s in ("VOL", "MIX", "FREQ", "PARADO")}
    db.add_all([loc, *ps.values()])
    db.flush()
    db.add_all([StockItem(product_id=ps["VOL"].id, location_id=loc.id, quantity=Decimal(400)),
                StockItem(product_id=ps["PARADO"].id, location_id=loc.id, quantity=Decimal(7)),
                StockPolicy(branch_id=br.id, product_id=ps["VOL"].id, min_level=100, max_level=500)])
    db.add(PickHistory(branch_id=br.id, filename="pedidos.xlsx", data={
        "kind": "orders", "orders": 80, "lines": 100, "skus": {f"{code}-{s}": v for s, v in SKUS.items()},
        "dates": ["2026-11-01", "2026-11-10"], **data}))
    db.commit()
    return br


def test_classes_matrix_and_sku_numbers(db):
    br = _seed(db, "DM1")
    d = build(db, br.id)
    by = {r.sku[4:]: r for r in d["rows"]}
    assert {s: r.abc + r.pqr for s, r in by.items()} == {"VOL": "AR", "MIX": "BP", "FREQ": "CQ", "RARO": "CR"}
    assert [r.sku[4:] for r in d["rows"]] == ["VOL", "MIX", "FREQ", "RARO"]
    assert d["matrix"]["A"]["R"] == {"n": 1, "units": 80.0, "lines": 3.0}
    assert d["matrix"]["A"]["P"] == {"n": 0, "units": 0, "lines": 0}
    assert {c: v["n"] for c, v in d["abc"].items()} == {"A": 1, "B": 1, "C": 2}
    assert {c: v["n"] for c, v in d["pqr"].items()} == {"P": 1, "Q": 1, "R": 2}
    v = by["VOL"]
    # 800 unidades em 10 dias; saldo 400; lote 500 − 100
    assert (v.daily, v.stock, v.coverage, v.per_month) == (80.0, 400.0, 5.0, 6.0)
    assert (v.units_cum, v.lines_cum) == (80.0, 98.0) and by["MIX"].per_line == 1.875
    assert by["MIX"].per_month is None and by["MIX"].coverage == 0.0  # sem max level; sem saldo
    assert by["RARO"].coverage is None  # fora do cadastro
    assert (d["days"], d["orders_day"], d["units_day"], d["dead"], d["no_product"]) == (10, 8.0, 100.0, 1, 1)


def test_same_curve_on_the_other_screens(client, db):
    """Relatório de SKUs, Raio-X e 3D mostram a mesma PQR da Demanda; por unidades, a mesma ABC."""
    br = _seed(db, "DM7")
    rows = build(db, br.id)["rows"]
    abc, pqr = {r.sku: r.abc for r in rows}, {r.sku: r.pqr for r in rows}
    h = db.query(PickHistory).filter_by(branch_id=br.id).one()
    rep = sku_report(h.data)
    assert rep["curve"] == "PQR" and {r["sku"]: r["cls"] for r in rep["rows"]} == pqr
    assert rep["classes"] == {"P": 1, "Q": 1, "R": 2}
    units = sku_report(h.data, metric="units")
    assert units["curve"] == "ABC" and {r["sku"]: r["cls"] for r in units["rows"]} == abc
    assert _branch_curve(db, br.id) == ("PQR", pqr)
    x = insights(db, br.id)["history"]
    assert x["curve"] == "PQR" and x["classes"] == rep["classes"] and {t["sku"]: t["cls"] for t in x["top"]} == pqr

    url = f"/optimization/slotting/skus?branch_id={br.id}"
    page = client.get(url).text
    assert "<th>PQR</th>" in page and "Curva PQR" in page and "Curva ABC" not in page
    assert "<th>ABC</th>" in client.get(url + "&slot_metric=units").text
    ws = load_workbook(BytesIO(client.get(url.replace("skus?", "skus.xlsx?")).content)).worksheets[0]
    col = [c.value for c in ws[1]].index("Curva PQR")
    assert {r[0].value: r[col].value for r in ws.iter_rows(min_row=2)} == pqr
    assert "Curva P / Q / R" in client.get(f"/insights?branch_id={br.id}").text


def test_project_plan_uses_the_curve_of_its_source():
    from services.site_planner import Demand, classify_abc as classify_demands
    from services.site_service import slotting_spec

    orders = {"skus": {"X": [90, 1], "Y": [10, 99]}, "orders": 90}
    curve_for = lambda sl, **cfg: slotting_spec({"slotting": sl, **cfg}, [])[0]["curve"]  # noqa: E731
    assert curve_for({"metric": "lines"}, orders=orders) == "PQR" == curve_for({})
    assert curve_for({"metric": "units"}, orders=orders) == "ABC"
    assert curve_for({"metric": "lines"}, items=[{"sku": "X", "out": 5}]) == "ABC"  # coluna Saída
    ds = [Demand(sku=s, name="", material="", units=1, unit=None) for s in ("X", "Y", "Z")]
    ds[0].pop, ds[1].pop, ds[2].pop = 90.0, 10.0, 0.0
    classify_demands(ds, "PQR")
    assert [d.abc for d in ds] == ["P", "Q", "R"]


def test_filters_sort_and_curve(db):
    rows = build(db, _seed(db, "DM2").id)["rows"]
    names = lambda rs: [r.sku[4:] for r in rs]  # noqa: E731
    assert names(select_rows(rows, pqr="R")) == ["VOL", "RARO"]
    assert names(select_rows(rows, abc="C", pqr="Q")) == ["FREQ"]
    assert names(select_rows(rows, q="produto mix")) == ["MIX"]
    assert names(select_rows(rows, sort="lines")) == ["MIX", "FREQ", "VOL", "RARO"]
    assert names(select_rows(rows, sort="per_month", desc=False)) == ["VOL", "MIX", "FREQ", "RARO"]  # vazios no fim
    assert curve({"a": 1.0, "b": 3.0}) == [[0.0, 0.0], [50.0, 75.0], [100.0, 100.0]]
    big = curve({str(i): 1.0 for i in range(1001)})
    assert len(big) <= 202 and big[-1] == [100.0, 100.0]


def test_page_filter_and_export(client, db):
    br = _seed(db, "DM3")
    url = f"/demand?branch_id={br.id}"
    page = client.get(url).text
    assert "Matriz ABC × PQR" in page and "Nas outras telas" not in page
    assert "DM3-VOL" in page and "fora do cadastro" in page and 'name="days"' not in page
    only = client.get(url + "&abc=A&pqr=R").text
    assert "DM3-VOL" in only and "DM3-MIX" not in only
    assert "DM3-VOL" in client.get(url + "&abc=ZZ&pqr=1&sort=x&dir=y&page=99").text  # valores inválidos: ignorados
    ws = load_workbook(BytesIO(client.get(url + "&_export=xlsx&_t=1").content)).active
    rows = [[c.value for c in r] for r in ws.iter_rows()]
    assert rows[0][:4] == ["SKU", "Produto", "ABC", "PQR"] and len(rows) == 5
    assert rows[1][:5] == ["DM3-VOL", "Produto VOL", "A", "R", 800]
    assert f'href="/demand?branch_id={br.id}"' in client.get(f"/insights?branch_id={br.id}").text


def test_without_dates_asks_for_the_days(client, db):
    br = _seed(db, "DM4", dates=None)
    d = build(db, br.id)
    assert d["days"] is None and {r.daily for r in d["rows"]} == {None}
    page = client.get(f"/demand?branch_id={br.id}").text
    assert 'name="days"' in page and "Cobertura do saldo (dias)" not in page
    assert build(db, br.id, 20)["rows"][0].daily == 40.0
    assert "Cobertura do saldo (dias)" in client.get(f"/demand?branch_id={br.id}&days=20").text


def test_column_history_has_only_abc(client, db):
    br = _seed(db, "DM5", kind="column", orders=0, lines=0, dates=None,
               skus={"DM5-VOL": [90.0, 90.0], "DM5-MIX": [10.0, 10.0]})
    d = build(db, br.id)
    assert d["matrix"] is None and d["pqr"] is None and [r.abc + r.pqr for r in d["rows"]] == ["A", "B"]
    page = client.get(f"/demand?branch_id={br.id}&pqr=R").text
    assert "Matriz ABC × PQR" not in page and "um número só por SKU" in page and "DM5-VOL" in page
    # nas outras telas também é a ABC, como aqui
    assert _branch_curve(db, br.id) == ("ABC", {"DM5-VOL": "A", "DM5-MIX": "B"})
    assert "<th>ABC</th>" in client.get(f"/optimization/slotting/skus?branch_id={br.id}").text
    assert "Curva A / B / C" in client.get(f"/insights?branch_id={br.id}").text


def test_branch_without_history(client, db):
    br = Branch(code="DM6", name="Sem histórico")
    db.add(br)
    db.commit()
    page = client.get(f"/demand?branch_id={br.id}").text
    assert f"/imports/history?branch_id={br.id}" in page and "Matriz ABC × PQR" not in page
