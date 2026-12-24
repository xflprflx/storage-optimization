"""Fuso horário nas importações: conversão do horário e correção da data do pedido."""
import io
import json

import pytest

from services.import_tz import ZONES, convert, example, label, note, options, parse_choice, zone
from services.site_import import ORDER_COLS, _map, _orders, _time_of_day

UTC_BR = {"from": "UTC", "to": "America/Sao_Paulo"}


def _h(h, m=0):
    return h * 3600 + m * 60


def _run(rows, tz=UTC_BR, header=("Pedido", "Data", "SKU", "Quantidade", "Liberação")):
    rows = [list(header), *rows]
    return _orders(rows, _map(rows[0], ORDER_COLS), False, tz)


def _by_order(res):
    return {e[0]: (e[3], e[4] if len(e) > 4 else None) for e in res["sample"]}


def test_convert_moves_the_date_both_ways():
    assert convert("2026-10-05", _h(1, 30), UTC_BR) == ("2026-10-04", _h(22, 30))
    assert convert("2026-10-05", _h(3), UTC_BR) == ("2026-10-05", 0)
    assert convert("2026-12-31", _h(22), {"from": "UTC-03:00", "to": "UTC"}) == ("2027-01-01", _h(1))
    assert convert("2026-03-01", _h(1), UTC_BR) == ("2026-02-28", _h(22))
    assert convert("2026-10-05", _h(2), {"from": "Asia/Kolkata", "to": "UTC"}) == ("2026-10-04", _h(20, 30))


def test_convert_follows_daylight_saving_of_each_date():
    tz = {"from": "America/New_York", "to": "America/Sao_Paulo"}
    assert convert("2026-01-15", _h(10), tz) == ("2026-01-15", _h(12))
    assert convert("2026-07-15", _h(10), tz) == ("2026-07-15", _h(11))


def test_basel_follows_each_date_and_the_clock_changes():
    tz = {"from": "Europe/Zurich", "to": "America/Sao_Paulo"}
    assert label("Europe/Zurich") == "Basileia, Zurique · UTC+1/+2"
    assert convert("2026-01-15", _h(10), tz) == ("2026-01-15", _h(6))  # inverno: 4 h
    assert convert("2026-07-15", _h(10), tz) == ("2026-07-15", _h(5))  # verão: 5 h
    assert convert("2026-01-15", _h(3, 30), tz) == ("2026-01-14", _h(23, 30))
    assert convert("2026-07-15", _h(4, 30), tz) == ("2026-07-14", _h(23, 30))
    # 29/03/2026: de 01:59 pula para 03:00; 02:30 não existe e usa a diferença de antes da virada
    assert convert("2026-03-29", _h(1, 30), tz) == ("2026-03-28", _h(21, 30))
    assert convert("2026-03-29", _h(2, 30), tz) == ("2026-03-28", _h(22, 30))
    assert convert("2026-03-29", _h(3, 30), tz) == ("2026-03-28", _h(22, 30))
    # 25/10/2026: 02:00–02:59 acontece duas vezes; vale a primeira (horário de verão)
    assert convert("2026-10-25", _h(2, 30), tz) == ("2026-10-24", _h(21, 30))
    assert convert("2026-10-25", _h(3), tz) == ("2026-10-24", _h(23))
    res = _run([["V", "15/07/2026", "A", "1", "04:30"], ["I", "15/01/2026", "A", "1", "04:30"]], tz)
    assert _by_order(res) == {"V": ("2026-07-14", _h(23, 30)), "I": ("2026-01-15", _h(0, 30))}  # no mesmo arquivo


def test_convert_without_a_valid_date_changes_only_the_time():
    assert convert("", _h(1), UTC_BR) == ("", _h(22))
    assert convert("2026-02-31", _h(12), UTC_BR) == ("2026-02-31", _h(9))


def test_every_zone_loads_and_choice_is_validated():
    ids = [z for _g, zs in options() for z, _l in zs]
    assert len(ids) == len(set(ids)) and set(ZONES) < set(ids)
    assert all(zone(z) is not None for z in ids)
    assert label("America/Sao_Paulo") == "Brasília · UTC−3" and label("UTC+05:30") == "UTC+5:30"
    assert label("America/New_York") == "Nova York (leste dos EUA) · UTC−5/−4"
    assert parse_choice("", "UTC") is None and parse_choice("UTC", "UTC") is None
    assert parse_choice("UTC", "America/Sao_Paulo") == UTC_BR
    for bad in (("UTC", ""), ("Marte", "UTC"), ("UTC", "../etc")):
        with pytest.raises(ValueError):
            parse_choice(*bad)


def test_date_and_time_in_separate_columns():
    res = _run([["P1", "05/10/2026", "A", "1", "01:30"], ["P2", "05/10/2026", "A", "1", "12:00"],
                ["P3", "05/10/2026", "A", "1", ""]])
    assert _by_order(res) == {"P1": ("2026-10-04", _h(22, 30)), "P2": ("2026-10-05", _h(9)), "P3": ("2026-10-05", None)}
    assert res["dates"] == ["2026-10-04", "2026-10-05"] and res["days"] == {"2026-10-04": 1, "2026-10-05": 2}
    assert res["tz"] == {**UTC_BR, "moved": 1, "converted": 2, "undated": 0}


def test_excel_date_cells_without_time_do_not_go_back_a_day():
    midnight = "2026-10-05T00:00:00"  # como o Excel entrega uma data sem horário
    assert _by_order(_run([["P1", midnight, "A", "1", ""]])) == {"P1": ("2026-10-05", None)}
    assert _by_order(_run([["P1", midnight, "A", "1", "12:00:00"]])) == {"P1": ("2026-10-05", _h(9))}
    assert _by_order(_run([["P1", midnight, "A", "1", midnight]])) == {"P1": ("2026-10-05", 0)}
    none = _run([["P1", midnight, "A", "1"]], header=("Pedido", "Data", "SKU", "Quantidade"))
    assert _by_order(none) == {"P1": ("2026-10-05", None)} and none["tz"]["converted"] == 0
    assert "nada foi convertido" in note(none)


def test_date_column_with_time_is_converted():
    res = _run([["P1", "2026-10-05T01:00:00", "A", "1"], ["P2", "2026-10-05T00:00:00", "A", "1"]],
               header=("Pedido", "Data", "SKU", "Quantidade"))
    assert _by_order(res) == {"P1": ("2026-10-04", None), "P2": ("2026-10-04", None)}  # 00:00 aqui é horário mesmo


def test_release_with_its_own_date():
    res = _run([["P1", "05/10/2026", "A", "1", "05/10/2026 01:30"],  # mesma data: as duas mudam
                ["P2", "04/10/2026", "A", "1", "05/10/2026 01:30"],  # pedido de outro dia: a Data sem horário fica
                ["P3", "", "A", "1", "05/10/2026 01:30"]])
    assert _by_order(res) == {k: ("2026-10-04", _h(22, 30)) for k in ("P1", "P2", "P3")}
    assert res["tz"]["moved"] == 2


def test_first_release_compares_date_and_time():
    # 02:30 e 03:30 UTC = 23:30 do dia 4 e 00:30 do dia 5: a primeira liberação é a do dia 4
    late = ["P1", "05/10/2026", "B", "1", "03:30"]
    early = ["P1", "05/10/2026", "A", "1", "02:30"]
    for rows in ([early, late], [late, early]):
        assert _by_order(_run(rows)) == {"P1": ("2026-10-04", _h(23, 30))}
    # a linha sem data usa a data do pedido em outra linha
    assert _by_order(_run([["P1", "", "A", "1", "01:00"], ["P1", "05/10/2026", "B", "1", ""]])) == {"P1": ("2026-10-04", _h(22))}


def test_time_without_any_date():
    res = _run([["P1", "", "A", "1", "01:00"]])
    assert _by_order(res) == {"P1": ("", _h(22))} and res["tz"]["undated"] == 1 and res["dates"] is None


def test_no_conversion_keeps_the_file_values():
    rows = [["P1", "05/10/2026", "A", "1", "01:30"], ["P2", "05/10/2026 23:00", "A", "1", "05/10/2026 23:30"]]
    res = _run(rows, None)
    assert _by_order(res) == {"P1": ("2026-10-05", _h(1, 30)), "P2": ("2026-10-05", _h(23, 30))}
    assert "tz" not in res and note(res) == ""


def test_twelve_hour_clock():
    assert _time_of_day("10/05/2026 8:30 PM") == _h(20, 30) and _time_of_day("8:30:00 a.m.") == _h(8, 30)
    assert _time_of_day("12:15 AM") == _h(0, 15) and _time_of_day("12:15 pm") == _h(12, 15)


def test_example_prefers_a_row_whose_date_changes():
    assert example([["05/10/2026", "12:00"], ["05/10/2026", "01:30"]], UTC_BR) == {
        "before": "05/10/2026 01:30", "after": "04/10/2026 22:30", "moved": True}
    assert example([["", "12:00"]], UTC_BR) == {"before": "12:00", "after": "09:00", "moved": False}
    assert example([["2026-10-05T00:00:00", ""]], UTC_BR) is None


CSV = "Pedido;Data;SKU;Quantidade;Liberação\nTZ1;05/10/2026;TZ-A;1;01:30\nTZ2;05/10/2026;TZ-A;2;12:00\n"


def _token(body):
    return body.split('name="token" value="', 1)[1].split('"', 1)[0]


def test_history_screen_converts(client, db):
    from models import Branch, PickHistory

    b = Branch(code="TZ-01", name="Fuso")
    db.add(b)
    db.commit()
    page = client.post("/imports/history/upload", data={"branch_id": b.id}, files={"file": ("h.csv", io.BytesIO(CSV.encode()))})
    assert page.status_code == 200 and 'name="tz_from"' in page.text and "Brasília · UTC−3" in page.text
    data = {"token": _token(page.text), "branch_id": b.id, "filename": "h.csv", "kind": "orders", "sheet": "CSV",
            "col_order": "0", "col_date": "1", "col_sku": "2", "col_qty": "3", "col_release": "4"}
    bad = client.post("/imports/history/confirm", data={**data, "tz_from": "Marte", "tz_to": "UTC"})
    assert bad.status_code == 422 and "Escolha o fuso do arquivo" in bad.text
    ok = client.post("/imports/history/confirm", data={**data, "tz_from": "UTC", "tz_to": "America/Sao_Paulo"})
    assert ok.status_code == 200 and "2 pedido(s), 1 com a data corrigida." in ok.text
    saved = db.query(PickHistory).filter_by(branch_id=b.id).one().data
    assert _by_order(saved) == {"TZ1": ("2026-10-04", _h(22, 30)), "TZ2": ("2026-10-05", _h(9))}


def test_project_screen_converts(client, db):
    from models import SiteProject

    p = SiteProject(name="Projeto fuso", config={})
    db.add(p)
    db.commit()
    page = client.post(f"/optimization/site/{p.id}/upload", files={"file": ("h.csv", io.BytesIO(CSV.encode()))})
    assert page.status_code == 200 and 'name="tz_from"' in page.text
    data = {"token": _token(page.text), "sheet_orders": "CSV", "col_orders_order": "0", "col_orders_date": "1",
            "col_orders_sku": "2", "col_orders_qty": "3", "col_orders_release": "4", "tz_from": "UTC",
            "tz_to": "America/Sao_Paulo", "action": "import"}
    ok = client.post(f"/optimization/site/{p.id}/upload/confirm", data=data)
    assert ok.status_code == 200 and "1 com a data corrigida" in ok.text
    db.refresh(p)
    assert _by_order(p.config["orders"]) == {"TZ1": ("2026-10-04", _h(22, 30)), "TZ2": ("2026-10-05", _h(9))}


def test_example_route(client):
    q = {"tz_from": "UTC", "tz_to": "America/Sao_Paulo", "rows": json.dumps([["05/10/2026", "01:30"]])}
    assert client.get("/imports/timezone-example", params=q).json()["example"]["after"] == "04/10/2026 22:30"
    assert client.get("/imports/timezone-example", params={**q, "rows": "x"}).status_code == 422
    assert client.get("/imports/timezone-example", params={**q, "tz_from": ""}).json() == {"example": None}
