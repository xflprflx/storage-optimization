"""Parâmetros do Plano de ocupação salvos por filial, usados também na Demanda e na Análise do item."""
import re

import pytest
from sqlalchemy import delete, inspect, text

from models import Branch, PickHistory
from services.demand import build
from services.plan_params import DEFAULTS, mean_args, same, saved
from tests.test_demand_rate import _read

URL = "/optimization/occupancy"
FORM = {"target": "70", "cover_days": "45", "days": "30", "avg": "adj", "recent": "20", "peak": "3"}


@pytest.fixture()
def branches(db):
    data = _read([(d, "PP-X", 1 if d < 60 else 9) for d in range(120)])
    flow = data.pop("flow")
    brs = [Branch(code=c, name="Parâmetros") for c in ("PP1", "PP2")]
    db.add_all(brs)
    db.flush()
    db.add_all([PickHistory(branch_id=b.id, filename="h", data=data, flow=flow) for b in brs])
    db.commit()
    ids = [b.id for b in brs]
    yield ids
    db.rollback()
    db.execute(delete(PickHistory).where(PickHistory.branch_id.in_(ids)))
    db.execute(delete(Branch).where(Branch.id.in_(ids)))
    db.commit()


def _values(page):
    out = {k: re.search(rf'name="{k}"[^>]*? value="([^"]*)"', page)[1] for k in FORM if k != "avg"}
    return {**out, "avg": "simple" if re.search(r'value="simple" selected', page) else "adj"}


def _daily(db, bid):
    db.expire_all()
    return build(db, bid)["rows"][0].daily


def test_saved_values_fill_the_form_and_the_other_screens(client, db, branches):
    a, b = branches
    before = _daily(db, a)
    assert _values(client.get(f"{URL}?branch_id={a}").text) == DEFAULTS
    r = client.post(f"{URL}/params", data={"branch_id": a, **FORM}, follow_redirects=False)
    assert r.status_code == 303 and "run=1" not in r.headers["location"]
    page = client.get(f"{URL}?branch_id={a}").text
    assert _values(page) == FORM and "Valores salvos para a filial PP1" in page
    # trocar de filial leva os valores da outra, não os que estavam no formulário
    assert _values(client.get(f"{URL}?branch_id={b}&run=&target=70&recent=20").text) == DEFAULTS
    assert _values(client.get(f"{URL}?branch_id={a}&run=&target=85&recent=60").text) == FORM
    # Demanda e Análise do item: a mesma média, só na filial em que foi salva
    after = _daily(db, a)
    assert after > before and _daily(db, b) == before
    demand = client.get(f"/demand?branch_id={a}").text
    assert re.search(r"Saída vale metade após \(dias\): <b>20</b>", demand)
    item = "/demand/item"
    assert "metade 20 dias antes" in client.get(item, params={"branch_id": a, "sku": "PP-X"}).text
    assert "metade 60 dias antes" in client.get(item, params={"branch_id": b, "sku": "PP-X"}).text
    # aberta pelo plano, usa os do plano
    assert "metade 90 dias antes" in client.get(item, params={"branch_id": a, "sku": "PP-X", "recent": "90"}).text


def test_plan_with_other_values_is_a_simulation(client, db, branches):
    a = branches[0]
    client.post(f"{URL}/params", data={"branch_id": a, **FORM})
    kept = _daily(db, a)
    page = client.get(f"{URL}?branch_id={a}&run=1&target=90&recent=&peak=3&avg=simple").text
    assert _values(page) == {**FORM, "target": "90", "recent": "", "avg": "simple"}  # o que falta no endereço: o da filial
    assert re.search(r"<span data-same hidden>", page) and _daily(db, a) == kept
    # com o plano na tela, salvar volta para ele
    r = client.post(f"{URL}/params", data={"branch_id": a, **FORM, "recent": "", "cover_days": "", "has_plan": "1",
                                           "only_increase": "1"}, follow_redirects=False)
    assert "run=1" in r.headers["location"] and "only_increase=1&round_packs=&" in r.headers["location"]
    page = client.get(f"{URL}?branch_id={a}").text
    assert (_values(page)["recent"], _values(page)["cover_days"]) == ("", "")  # vazio também é salvo


def test_invalid_values_are_not_saved_and_reset(client, db, branches):
    a = branches[0]
    client.post(f"{URL}/params", data={"branch_id": a, **FORM})
    for bad in ({"target": "0"}, {"peak": "0,5"}, {"recent": "x"}, {"cover_days": "-1"}):
        r = client.post(f"{URL}/params", data={"branch_id": a, **FORM, **bad}, follow_redirects=False)
        assert "msg_level=danger" in r.headers["location"]
    db.expire_all()
    assert db.get(Branch, a).plan_params == FORM
    client.post(f"{URL}/params", data={"branch_id": a, **FORM, "action": "reset"})
    db.expire_all()
    assert db.get(Branch, a).plan_params is None and saved(db.get(Branch, a)) == DEFAULTS
    r = client.post(f"{URL}/params", data={"branch_id": 999999, **FORM}, follow_redirects=False)
    assert "msg_level=danger" in r.headers["location"]


def test_simple_mean_and_days_without_dates(client, db, branches):
    a = branches[0]
    client.post(f"{URL}/params", data={"branch_id": a, **FORM, "avg": "simple"})
    assert _daily(db, a) == pytest.approx(5.0)
    assert "média simples, unidades ÷ dias" in client.get(f"/demand?branch_id={a}").text
    h = db.query(PickHistory).filter_by(branch_id=a).one()
    h.data, h.flow = {**h.data, "dates": None, "days": {}}, None
    db.commit()
    assert build(db, a)["days"] == 30 and build(db, a, 60)["days"] == 60
    client.post(f"{URL}/params", data={"branch_id": a, "action": "reset"})
    db.expire_all()
    assert build(db, a)["days"] is None  # nada salvo: a tela pede os dias


def test_helpers_and_old_database(db):
    assert same({**DEFAULTS, "recent": "60,0"}, DEFAULTS) and not same({**DEFAULTS, "recent": ""}, DEFAULTS)
    assert mean_args({**DEFAULTS, "recent": "", "peak": "0,5"}) == {"adjusted": True, "half_life": None, "peak_times": 5.0}
    from database import _add_missing_columns, engine

    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE branches DROP COLUMN plan_params"))
        _add_missing_columns(conn)
        assert "plan_params" in {c["name"] for c in inspect(conn).get_columns("branches")}
