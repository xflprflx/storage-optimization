"""Filial fictícia: o plano da otimização aplicado numa cópia da filial em memória. As telas da cópia mostram o depois,
o banco do app não muda, e a cópia some ao fechar."""
import re
from decimal import Decimal

import pytest

from tests.plan_helper import finish
from tests.test_apply_stored import _bins, _form

BASE = "/optimization/fictitious"
Q = {"warehouse_id": "", "run": "1", "engine": "heuristic", "geometry": "1", "rotation": "upright", "weight": "1",
     "fill_limit": "85", "growth": "0", "basis": "stock"}


@pytest.fixture(scope="module")
def fb(client):
    """Filial FIC: endereço 1 com uma bin grande e 3 un., endereço 2 com uma bin pequena vazia, que basta para o SKU."""
    from database import SessionLocal
    from models import BinContent, BinType, Branch, LocationBin, Product, StockItem, StorageLocation

    with SessionLocal() as db:
        br = Branch(code="FIC", name="Origem")
        other = Branch(code="FIC-OUTRA", name="Outra")
        big = BinType(code="FIC-G", name="Grande", height=Decimal(40), width=Decimal(60), length=Decimal(80))
        sml = BinType(code="FIC-P", name="Pequena", height=Decimal(10), width=Decimal(20), length=Decimal(30))
        p = Product(sku="FIC-SKU", name="Peça", height=Decimal(5), width=Decimal(5), length=Decimal(5), weight=Decimal("0.1"))
        db.add_all([br, other, big, sml, p])
        db.flush()
        ids = []
        for i, t in ((1, big), (2, sml)):
            loc = StorageLocation(branch_id=br.id, aisle="F", bay="01", level=str(i), position="1", compartment="",
                                  address=f"F-01-{i}-1")
            db.add(loc)
            db.flush()
            db.add(LocationBin(location_id=loc.id, bin_type_id=t.id, quantity=1))
            ids.append(loc.id)
        db.add(StockItem(location_id=ids[0], product_id=p.id, quantity=Decimal(3)))
        db.commit()
        out = {"b": br.id, "other": other.id, "big": big.id, "small": sml.id, "p": p.id, "ids": ids}
    yield out
    with SessionLocal() as db:  # os tipos de bin são globais: sem a limpeza, outros testes passariam a escolhê-los
        for model in (BinContent, StockItem, LocationBin):
            db.query(model).filter(model.location_id.in_(out["ids"])).delete(synchronize_session=False)
        db.query(StorageLocation).filter(StorageLocation.id.in_(out["ids"])).delete(synchronize_session=False)
        db.query(Product).filter_by(id=out["p"]).delete()
        db.query(BinType).filter(BinType.id.in_([out["big"], out["small"]])).delete(synchronize_session=False)
        db.query(Branch).filter(Branch.id.in_([out["b"], out["other"]])).delete(synchronize_session=False)
        db.commit()


def _stock(db, pid):
    from models import StockItem

    db.expire_all()
    return {s.location_id: s.quantity for s in db.query(StockItem).filter_by(product_id=pid)}


def _open(client, fb, mode, **data):
    """Roda a otimização, clica em "Aplicar em Filial Fictícia" e devolve (formulário, endereço da tela)."""
    pool = mode == "pool"
    q = {**Q, "branch_id": fb["b"], "bins_mode": "existing" if pool else "unlimited", "objective": "min_volume",
         "types": [fb["big"], fb["small"]]}  # só as bins deste teste: outros testes deixam tipos no cadastro
    page = client.get("/optimization/pool" if pool else "/optimization", params=q).text
    assert f'formaction="{BASE}/{mode}" formtarget="_blank"' in page
    form = {**_form(page, "/optimization/pool/apply" if pool else "/optimization/apply"), "scope": ["all"], **data}
    r = client.post(f"{BASE}/{mode}", data=form, follow_redirects=False)
    assert r.status_code == 303, r.text
    return form, r.headers["location"]


def test_pool_plan_shows_in_the_copy_and_not_in_the_database(client, db, fb):
    from models import OptimizationApply

    form, url = _open(client, fb, "pool")
    page = client.get(url).text
    assert "FIC - Origem (fictícia)" in page and "1 SKU(s) movimentado(s)" in page
    v = f"{url}/v"
    data = client.get(f"{v}/layout/data", params={"branch_id": fb["b"], "warehouse_id": "none"}).text
    assert "FIC-SKU" in data
    # saldos: na cópia o SKU está no endereço 2; no banco, continua no 1
    copy, real = client.get(f"{v}/stock?branch_id={fb['b']}").text, client.get(f"/stock?branch_id={fb['b']}").text
    assert "F-01-2-1" in copy and "F-01-1-1" not in copy
    assert "F-01-1-1" in real and "F-01-2-1" not in real
    assert _stock(db, fb["p"]) == {fb["ids"][0]: Decimal(3)}
    assert db.query(OptimizationApply).filter_by(branch_id=fb["b"]).count() == 0
    # antes e depois medido na cópia
    log = re.search(rf"{re.escape(v)}/optimization/applies/\d+", page).group(0)
    assert "F-01-2-1" in client.get(log).text
    # a rodada da tela continua valendo: o Aplicar de verdade ainda grava o plano
    client.post(f"{url}/close")
    r = client.post("/optimization/pool/apply", data=form, follow_redirects=False)
    assert "level=warning" not in r.headers["location"] and "level=danger" not in r.headers["location"]
    finish(client, r)
    assert _stock(db, fb["p"]) == {fb["ids"][1]: Decimal(3)}
    from models import StockItem

    s = db.query(StockItem).filter_by(product_id=fb["p"]).one()  # volta para os outros testes
    s.location_id = fb["ids"][0]
    db.commit()


def test_address_plan_swaps_bins_only_in_the_copy(client, db, fb):
    from database import SessionLocal, use_engine
    from services import fictitious

    _f, url = _open(client, fb, "address")
    fic = fictitious._STORE[url.rsplit("/", 1)[1]]
    with use_engine(fic.engine), SessionLocal() as mem:
        assert _bins(mem, fb["ids"][0]) == [(fb["small"], 1)]
    assert _bins(db, fb["ids"][0]) == [(fb["big"], 1)]
    client.post(f"{url}/close")


def test_copy_has_only_this_branch(client, fb):
    from database import SessionLocal, use_engine
    from models import Branch, StorageLocation
    from services import fictitious

    _f, url = _open(client, fb, "address")
    with use_engine(fictitious._STORE[url.rsplit("/", 1)[1]].engine), SessionLocal() as mem:
        assert [b.id for b in mem.query(Branch)] == [fb["b"]]
        assert sorted(x.id for x in mem.query(StorageLocation)) == sorted(fb["ids"])
    client.post(f"{url}/close")


def test_view_is_read_only_and_stays_inside_the_copy(client, db, fb):
    from routers.fictitious import VIEWS

    _f, url = _open(client, fb, "address")
    v = f"{url}/v"
    for tab in re.findall(rf'href="({re.escape(v)}[^"]+)" target="fictView"', client.get(url).text):
        r = client.get(tab.replace("&amp;", "&"))
        assert r.status_code == 200, tab
        assert not re.search(r"""["'`]/(layout|locations|stock|insights|products|packing|optimization)\b(?!/fictitious)""", r.text), tab
        for link in re.findall(r'<a\b[^>]*?\shref="(/[^"]*)"', r.text):  # nenhum link leva para fora nem para tela bloqueada
            assert VIEWS.fullmatch(link.removeprefix(v).split("?")[0].split("#")[0]) and link.startswith(v), link
    assert client.post(f"{v}/layout/edit/bins", json={"location_id": fb["ids"][0]}).status_code == 403
    assert client.post(f"{v}/locations/{fb['ids'][0]}/delete").status_code == 403
    assert client.get(f"{v}/settings").status_code == 403
    assert client.post(f"{v}/packing/many", json={"bins": []}).json()["bins"] == []
    client.post(f"{url}/close")


def test_copy_is_gone_after_closing_or_expiring(client, fb, monkeypatch):
    from services import fictitious

    _f, url = _open(client, fb, "address")
    assert client.post(f"{url}/ping").status_code == 204
    assert client.post(f"{url}/close").status_code == 204
    assert url.rsplit("/", 1)[1] not in fictitious._STORE
    assert client.get(url).status_code == 410 and client.get(f"{url}/v/stock").status_code == 410
    assert client.post(f"{url}/ping").status_code == 410
    _f, url = _open(client, fb, "address")
    monkeypatch.setattr(fictitious, "TTL", -1)
    assert client.get(url).status_code == 410
    fictitious.purge()
    assert not fictitious._STORE


def test_limit_drops_the_idle_copy(client, fb, monkeypatch):
    from services import fictitious

    monkeypatch.setattr(fictitious, "MAX", 1)
    _f, first = _open(client, fb, "address")
    _f, second = _open(client, fb, "address")
    assert client.get(first).status_code == 410 and client.get(second).status_code == 200
    client.post(f"{second}/close")


def test_another_user_does_not_see_the_copy(client, fb):
    from services import auth, fictitious

    _f, url = _open(client, fb, "address")
    token = url.rsplit("/", 1)[1]
    t = auth.set_current({"id": -1})
    try:
        assert fictitious.get(token) is None
        fictitious.close(token)
    finally:
        auth.reset_current(t)
    assert client.get(url).status_code == 200
    client.post(f"{url}/close")


def test_changed_data_and_empty_selection_show_the_reason(client, db, fb):
    from models import StockItem

    form, url = _open(client, fb, "address")
    client.post(f"{url}/close")
    r = client.post(f"{BASE}/address", data={**form, "scope": ["selected"]})
    assert "Nenhum endereço selecionado." in r.text
    s = db.query(StockItem).filter_by(product_id=fb["p"]).one()
    s.quantity = Decimal(4)
    db.commit()
    assert "mudaram depois desta otimização" in client.post(f"{BASE}/address", data=form).text
    s.quantity = Decimal(3)
    db.commit()


def test_every_table_has_a_copy_rule():
    from database import Base
    from services.fictitious import SKIP, _rows_of

    for t in Base.metadata.sorted_tables:
        if t.name not in SKIP:
            _rows_of(t, 1, 1)


@pytest.mark.parametrize("extra", [{}, {"scope": ["selected"], "ids": ["FIC-SKU", "FIC-ENORME"]}])
def test_incomplete_pool_plan_applies_only_in_the_copy(client, db, fb, extra):
    """Um SKU que não cabe em nenhuma bin: o Aplicar recusa o plano; a filial fictícia aplica, deixa o SKU fora de bin no
    endereço de hoje e avisa."""
    from database import SessionLocal, use_engine
    from models import BinContent, Product, StockItem
    from services import fictitious

    big = Product(sku="FIC-ENORME", name="Enorme", height=Decimal(200), width=Decimal(200), length=Decimal(200))
    db.add(big)
    db.flush()
    db.add(StockItem(product_id=big.id, location_id=fb["ids"][0], quantity=Decimal(2)))
    db.commit()
    try:
        form, url = _open(client, fb, "pool", **extra)
        screen = client.get("/optimization/pool", params={**Q, "branch_id": fb["b"], "bins_mode": "existing"}).text
        assert "disabled" not in re.search(r'<button[^>]*id="fictAll"[^>]*>', screen).group(0)
        page = client.get(url).text
        assert "Plano incompleto: 1 SKU(s) sem bin suficiente." in page and "FIC-ENORME (2 un.)" in page
        with use_engine(fictitious._STORE[url.rsplit("/", 1)[1]].engine), SessionLocal() as mem:
            assert _stock(mem, fb["p"]) == {fb["ids"][1]: Decimal(3)}
            assert _stock(mem, big.id) == {fb["ids"][0]: Decimal(2)}
            assert mem.query(BinContent).filter_by(product_id=big.id).count() == 0
        r = client.post("/optimization/pool/apply", data={**form, "scope": ["all"]}, follow_redirects=False)
        assert "level=danger" in r.headers["location"]
        assert _stock(db, fb["p"]) == {fb["ids"][0]: Decimal(3)}
        client.post(f"{url}/close")
    finally:
        db.query(BinContent).filter_by(product_id=big.id).delete()
        db.query(StockItem).filter_by(product_id=big.id).delete()
        db.query(Product).filter_by(id=big.id).delete()
        db.commit()


def test_partial_apply_keeps_the_parent_whole_and_leaves_short_skus_loose(client, db, fb):
    """Falta bin e há uma bin pai: fracioná-la daria dois compartimentos no mesmo endereço, então ela fica inteira e a cópia
    deixa o resto fora de bin."""
    from database import SessionLocal, use_engine
    from models import BinContent, BinType, Branch, LocationBin, Product, StockItem, StorageLocation
    from services import fictitious

    parent = BinType(code="FIC-PAI", name="Pai", height=Decimal(10), width=Decimal(20), length=Decimal(20))
    db.add(parent)
    db.flush()
    child = BinType(code="FIC-MEIA", name="Meia", height=Decimal(10), width=Decimal(10), length=Decimal(20), parent_id=parent.id,
                    div_w=2, div_l=1, allow_split=True)
    br = Branch(code="FIC-FR", name="Fraciona")
    ps = [Product(sku=f"FIC-F{i}", name="x", height=Decimal(9), width=Decimal(9), length=Decimal(9)) for i in range(3)]
    db.add_all([child, br, *ps])
    db.flush()
    loc = StorageLocation(branch_id=br.id, aisle="R", bay="01", level="1", position="1", compartment="", address="R-01-1-1")
    db.add(loc)
    db.flush()
    db.add(LocationBin(location_id=loc.id, bin_type_id=parent.id, quantity=1))
    db.add_all([StockItem(product_id=p.id, location_id=loc.id, quantity=Decimal(1)) for p in ps])
    db.add(BinContent(location_id=loc.id, bin_type_id=parent.id, seq=1, product_id=ps[0].id, quantity=Decimal(1)))
    db.commit()
    try:
        types = {**fb, "b": br.id, "big": parent.id, "small": child.id}
        form, url = _open(client, types, "pool")
        page = client.get(url).text
        assert "Plano incompleto: 2 SKU(s) sem bin suficiente." in page and "FIC-F2 (1 un.)" in page
        with use_engine(fictitious._STORE[url.rsplit("/", 1)[1]].engine), SessionLocal() as mem:
            assert _bins(mem, loc.id) == [(parent.id, 1)]
            assert all(_stock(mem, p.id) == {loc.id: Decimal(1)} for p in ps)  # nada some
            assert {c.product_id for c in mem.query(BinContent).filter_by(location_id=loc.id)} == {ps[0].id}
        assert _bins(db, loc.id) == [(parent.id, 1)]
        client.post(f"{url}/close")
    finally:
        db.rollback()
        from models import StockPolicy

        db.query(StockPolicy).filter_by(branch_id=br.id).delete()
        for model in (BinContent, StockItem, LocationBin):
            db.query(model).filter_by(location_id=loc.id).delete()
        db.query(StorageLocation).filter_by(id=loc.id).delete()
        for p in ps:
            db.query(Product).filter_by(id=p.id).delete()
        db.query(Branch).filter_by(id=br.id).delete()
        db.query(BinType).filter_by(id=child.id).delete()
        db.query(BinType).filter_by(id=parent.id).delete()
        db.commit()


def test_heat_map_uses_the_scale_of_the_real_branch(client, db, fb):
    """O plano leva o SKU para outro endereço; a cópia mostra a movimentação lá, com a escala de antes do plano."""
    from datetime import date

    from models import BranchLayout, PickHistory
    from services.branch_layout import auto_layout, clean, scope_bays

    hist = PickHistory(branch_id=fb["b"], filename="h.xlsx", data={"kind": "orders", "orders": 9, "dates": ["2026-01-01", "2026-01-05"],
                                                                     "skus": {"FIC-SKU": [9, 27]}},
                       flow={"FIC-SKU": [[date(2026, 1, 1).toordinal(), 20, 5, 7], [date(2026, 1, 5).toordinal(), 7, 4, 2]]})
    lay = BranchLayout(branch_id=fb["b"], warehouse_id=None, data=clean(auto_layout(scope_bays(db, fb["b"], None))))
    db.add_all([hist, lay])
    db.commit()
    try:
        _f, url = _open(client, fb, "pool")
        q = f"branch_id={fb['b']}&warehouse_id=none"
        real = client.get(f"/layout/plan/plan3d.json?{q}").json()["heat"]
        copy = client.get(f"{url}/v/layout/plan/plan3d.json?{q}").json()["heat"]
        assert real["by"] == {"F-01-1-1": [9, 27]} and not real["shared"]
        assert copy["by"] == {"F-01-2-1": [9, 27]} and copy["shared"]
        assert copy["max"] == real["max"] == {"address": [9, 27], "bay": [9, 27]}
        part = client.get(f"{url}/v/layout/plan/heat3d.json?{q}&start=2026-01-04&end=2026-01-05").json()
        assert part["by"] == {"F-01-2-1": [2, 7]} and part["max"] == {"address": [2, 7], "bay": [2, 7]} and part["shared"]
        client.post(f"{url}/close")
    finally:
        db.delete(hist)
        db.delete(lay)
        db.commit()
