"""Histórico de pedidos: somar um novo período ao salvo (sem contar duas vezes o que se repete) ou substituí-lo."""
import io
import re

import pytest

from models import Branch, PickHistory
from services.occupancy_plan import history_days
from services.site_import import ORDER_COLS, _map, _orders
from services.slotting import known_days, merge_history, popularity, summary_text


def _rows(*orders):
    """(pedido, data, {sku: quantidade}) -> linhas da planilha."""
    return [["Pedido", "Data", "SKU", "Quantidade"]] + [[o, d, s, str(q)] for o, d, sk in orders for s, q in sk.items()]


def _read(rows, known=None):
    return _orders(rows, _map(rows[0], ORDER_COLS), False, known=known)


def _day(prefix, date, n, skus=None):
    return [(f"{prefix}{i}", date, skus or {"A": 2, "B": 1}) for i in range(n)]


COUNTS = ("orders", "lines", "units", "skus", "pairs", "sample", "days", "dates")


def test_two_parts_are_the_same_as_one_file():
    p1 = _day("a", "2026-01-01", 3) + _day("b", "2026-03-31", 2)
    p2 = _day("c", "2026-04-01", 4, {"B": 3, "C": 1}) + _day("d", "2026-12-31", 2)
    whole = _read(_rows(*p1, *p2))
    for first, second in ((p1, p2), (p2, p1)):  # a ordem dos envios não importa
        old = _read(_rows(*first))
        got = merge_history(old, _read(_rows(*second), known_days(old)))
        for k in COUNTS:
            a, b = got[k], whole[k]
            assert (sorted(a) == sorted(b)) if k == "pairs" else a == b, k
        assert history_days(got) == 365


def test_repeated_period_is_not_counted_twice():
    p1 = _day("a", "2026-01-01", 3) + _day("m", "2026-02-10", 5) + _day("b", "2026-03-31", 2)
    extra = _day("c", "2026-04-02", 4)
    old = _read(_rows(*p1))
    new = _read(_rows(*p1, *extra), known_days(old))
    assert (new["orders"], new["repeated"]) == (4, 10)
    got, whole = merge_history(old, new), _read(_rows(*p1, *extra))
    assert {k: got[k] for k in COUNTS} == {k: whole[k] for k in COUNTS}
    assert "nada a somar" in _read(_rows(*p1), known_days(old))["error"]
    assert "nada a somar" in _read(_rows(*p1, *extra), known_days(got))["error"]


def test_day_split_between_files_keeps_every_order():
    """A emenda no meio do dia (inclusive pela conversão de fuso): vale o número do pedido, e o dia fica inteiro."""
    old = _read(_rows(*_day("a", "2026-03-30", 2), *_day("b", "2026-03-31", 3)))
    new = _read(_rows(("b2", "2026-03-31", {"A": 2, "B": 1}), *_day("z", "2026-03-31", 2), *_day("c", "2026-04-01", 1)),
                known_days(old))
    assert (new["orders"], new["repeated"]) == (3, 1)
    got = merge_history(old, new)
    assert got["days"] == {"2026-03-30": 2, "2026-03-31": 5, "2026-04-01": 1}
    assert sum(e[3] == "2026-03-31" for e in got["sample"]) == 5
    # histórico salvo antes desta versão, sem os pedidos da ponta: vêm da amostra
    legacy = {k: v for k, v in old.items() if k != "edge"}
    assert known_days(legacy) == known_days(old)


def test_sample_keeps_recent_whole_days(monkeypatch):
    import services.site_import as si

    monkeypatch.setattr(si, "MAX_SAMPLE", 5)
    old = _read(_rows(*_day("a", "2026-01-01", 2), *_day("b", "2026-01-02", 4)))
    got = merge_history(old, _read(_rows(*_day("c", "2026-02-01", 3)), known_days(old)))
    assert {e[3] for e in got["sample"]} == {"2026-02-01"} and len(got["sample"]) == 3
    # o mesmo número de pedido em dias diferentes são dois pedidos
    got = merge_history(old, _read(_rows(("b0", "2026-02-01", {"A": 1})), known_days(old)))
    assert got["orders"] == 7 and len({e[0] for e in got["sample"]}) == len(got["sample"]) == 5


def test_gap_between_periods_does_not_dilute_the_daily_average():
    old = _read(_rows(*_day("a", "2026-01-01", 1), *_day("b", "2026-01-10", 1)))
    got = merge_history(old, _read(_rows(*_day("c", "2026-06-01", 1), *_day("d", "2026-06-10", 1)), known_days(old)))
    assert got["periods"] == [["2026-01-01", "2026-01-10"], ["2026-06-01", "2026-06-10"]]
    assert history_days(got) == 20 and "2026-01-10 + 2026-06-01" in summary_text(got)
    got = merge_history(got, _read(_rows(*_day("e", "2026-01-11", 1), *_day("f", "2026-05-31", 1)), known_days(got)))
    assert got["periods"] == [["2026-01-01", "2026-06-10"]] and got["orders"] == 6


def test_release_time_only_in_one_file():
    old = _read(_rows(*_day("a", "2026-01-01", 2)))
    rows = [["Pedido", "Data", "SKU", "Quantidade", "Liberacao"], ["r1", "2026-01-02", "A", "1", "08:30"]]
    new = _orders(rows, {"order": 0, "date": 1, "sku": 2, "qty": 3, "release": 4}, False, known=known_days(old))
    got = merge_history(old, new)
    assert got["has_release"] and got["release_missing"] == 2
    assert {e[0]: e[4] for e in got["sample"]} == {"a0": None, "a1": None, "r1": 30600}


@pytest.fixture()
def branch(db):
    from sqlalchemy import select

    from models import Company

    br = Branch(code="HMG", name="Soma", company_id=db.scalar(select(Company.id).order_by(Company.id)))
    db.add(br)
    db.commit()
    yield br.id
    db.delete(br)
    db.commit()


def _send(client, bid, rows, mode=None, date=True, kind="orders", name="h.csv"):
    csv = "\n".join(";".join(r) for r in rows).encode()
    page = client.post("/imports/history/upload", data={"branch_id": str(bid), "back": "/imports/history"},
                       files={"file": (name, io.BytesIO(csv), "text/csv")})
    data = {"token": re.search(r'name="token" value="([^"]+)"', page.text)[1], "branch_id": str(bid), "kind": kind,
            "sheet": "CSV", "filename": name, "back": "/imports/history", "col_order": "0", "col_sku": "2", "col_qty": "3",
            "col_out": "3"}
    if date:
        data["col_date"] = "1"
    if mode:
        data["mode"] = mode
    return page.text, client.post("/imports/history/confirm", data=data, follow_redirects=False)


def _saved(db, bid):
    db.expire_all()
    return db.query(PickHistory).filter_by(branch_id=bid).one()


def test_screen_asks_before_replacing(client, db, branch):
    p1, p2 = _rows(*_day("a", "2026-01-01", 3)), _rows(*_day("b", "2026-04-01", 2))
    page, r = _send(client, branch, p1, name="p1.csv")
    assert 'name="mode"' not in page and r.status_code == 303  # 1º envio: nada a escolher

    page, r = _send(client, branch, p2)
    assert 'id="modeAdd"' in page and 'id="modeReplace"' in page
    assert r.status_code == 422 and _saved(db, branch).data["orders"] == 3  # sem escolher, nada muda

    _page, r = _send(client, branch, p2, "add", date=False)
    assert r.status_code == 422 and "coluna Data" in r.text and _saved(db, branch).data["orders"] == 3
    _page, r = _send(client, branch, p2, "add", kind="column")
    assert r.status_code == 422 and _saved(db, branch).data["orders"] == 3

    _page, r = _send(client, branch, p1[:1] + p1[1:] + p2[1:], "add", name="p2.csv")
    assert r.status_code == 303
    h = _saved(db, branch)
    assert h.data["orders"] == 5 and h.filename == "p1.csv + p2.csv" and popularity(h.data) == {"A": 5, "B": 5}

    _page, r = _send(client, branch, p2, "replace", date=False)
    assert r.status_code == 303 and _saved(db, branch).data["orders"] == 2
    page, r = _send(client, branch, p1, "add")  # o salvo ficou sem datas: só dá para substituir
    assert re.search(r'id="modeAdd"[^>]*disabled', page) and r.status_code == 422
    assert _saved(db, branch).data["orders"] == 2


def test_two_parts_with_timezone_are_the_same_as_one_file():
    """Arquivos em UTC divididos à meia-noite de UTC: os pedidos que voltam para 31/03 não se perdem nem se repetem."""
    tz = {"from": "UTC", "to": "America/Sao_Paulo"}
    p1 = _day("a", "2026-03-30 15:00", 2) + _day("b", "2026-03-31 15:00", 3)
    p2 = _day("c", "2026-04-01 01:00", 2) + _day("d", "2026-04-01 15:00", 4)  # c: 22:00 de 31/03 no Brasil

    def read(orders, known=None):
        rows = _rows(*orders)
        return _orders(rows, _map(rows[0], ORDER_COLS), False, tz, known)

    whole = read(p1 + p2)
    assert whole["days"] == {"2026-03-30": 2, "2026-03-31": 5, "2026-04-01": 4}
    old = read(p1)
    for second, repeated in ((p2, 0), (p1 + p2, 5)):  # sem e com o 1º período repetido
        new = read(second, known_days(old))
        assert new["repeated"] == repeated
        got = merge_history(old, new)
        assert {k: got[k] for k in COUNTS} == {k: whole[k] for k in COUNTS}
