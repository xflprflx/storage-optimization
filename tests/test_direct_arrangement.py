"""Arranjo das unidades dos itens direto na estrutura (sem bin) nas telas: endereço, otimização por endereço, Pool e
3D da filial. Nível de 100 cm × 50 × 45, 3 endereços; peças de 10 cm: 4 de altura × 5 de fundo = 20 por coluna."""
import re
from decimal import Decimal
from html import unescape

import pytest

from tests.test_direct_store import _drop_bin_types, _site  # noqa: F401


def _stock(db, code: str, space: str = "fixed"):
    from models import ShelfLevel, StockItem

    br, locs, prods = _site(db, code)
    db.query(ShelfLevel).filter_by(branch_id=br.id, level="2").one().direct_space = space
    db.add_all([StockItem(location_id=locs[("2", "1")], product_id=prods["any"].id, quantity=Decimal(30)),
                StockItem(location_id=locs[("1", "1")], product_id=prods["d1"].id, quantity=Decimal(40))])
    db.commit()
    return br, locs


def _boxes(client, url: str) -> dict:
    d = client.get(url.replace("/packing/3d?", "/packing/data?")).json()
    return {"space": (d["w"], d["l"], d["h"]), "n": sum(len(i["boxes"]) for i in d["items"]),
            "real": sum(i.get("real", len(i["boxes"])) for i in d["items"])}


def _urls(html: str) -> list[str]:
    return [unescape(u) for u in re.findall(r'href="(/packing/3d\?[^"]+)"', html)]


def test_address_page_draws_the_direct_arrangement(client, db):
    br, locs = _stock(db, "DS1")
    html = client.get(f"/locations/{locs[('2', '1')]}/edit").text
    assert 'id="directView"' in html and "Este endereço não tem bins" not in html and "(órfão)" not in html
    (url,) = _urls(html)
    assert _boxes(client, url) == {"space": (33.3, 50, 45), "n": 30, "real": 30}
    # endereço direto vazio e endereço com bins: como antes
    empty = client.get(f"/locations/{locs[('2', '2')]}/edit").text
    assert 'id="directView"' not in empty and "Este endereço não tem bins" in empty
    assert 'id="directView"' not in client.get(f"/locations/{locs[('1', '1')]}/edit").text


def test_address_optimization_draws_the_direct_arrangement_of_today(client, db):
    br, _l = _stock(db, "DS2")
    html = client.get(f"/optimization?run=1&branch_id={br.id}").text
    (url,) = _urls(html)
    assert _boxes(client, url) == {"space": (33.3, 50, 45), "n": 30, "real": 30}


@pytest.mark.parametrize("code, space, widths", [("DS3", "fixed", [33.3, 33.3, 33.3]), ("DS4", "free", [20, 20, 21])])
def test_pool_draws_today_and_the_planned_address(client, db, code, space, widths):
    """"any" fica (hoje e plano: 30 peças = 2 colunas = 20 cm); d1 vem de um endereço com bins (só o plano: 40 peças: no
    espaço livre, 21 cm, que é 40 L ÷ (50 × 45) com o enchimento máximo padrão de 85%)."""
    br, _l = _stock(db, code, space)
    html = client.get(f"/optimization/pool?run=1&branch_id={br.id}").text
    card = html[html.index('id="direct"'):]
    got = [_boxes(client, u) for u in _urls(card)]
    assert sorted(g["n"] for g in got) == [30, 30, 40] and [g["space"] for g in got] == [(w, 50, 45) for w in widths]


def test_plan_view_draws_the_reserve_when_the_plan_is_above_the_stock(client, db):
    from routers.packing import Arranger
    from services.direct_store import DirectPlan, plan_view

    br, locs = _stock(db, "DS5")
    p = DirectPlan("DS5-any", 1, 50, {locs[("2", "1")]: 30.0}, width=30, dst=1, dst_address="x", level_width=33.3,
                   space=(33.3, 50, 45), front=100, branch_id=br.id)
    assert _boxes(client, plan_view(Arranger(db), p)["url"]) == {"space": (33.3, 50, 45), "n": 50, "real": 30}
    p.space = None  # sem endereço: sem desenho
    assert plan_view(Arranger(db), p) is None


@pytest.mark.parametrize("code, space, width", [("DS6", "fixed", 33.3), ("DS7", "free", 20.0)])
def test_layout_3d_has_the_space_of_the_direct_address(client, db, code, space, width):
    from services.branch_layout import auto_layout, build, clean, layout_3d, scope_bays

    br, _l = _stock(db, code, space)
    bays = scope_bays(db, br.id, None)
    raw = layout_3d(db, build(clean(auto_layout(bays)), bays, with_net=True), br.id, None)
    addr = f"{code}-S-01-2-1"
    (b,) = [b for b in raw["bins"] if b[9] == addr]
    mod, dv = raw["modules"][b[8]], raw["stock"][addr]["direct"]
    assert mod["fx"] and b[3] == 20.0 and dv["space"] == [width, 50.0, 45.0]
    assert dv["box"] == [mod["x"], mod["y"], width, 50.0]
    assert "direct" not in raw["stock"][f"{code}-S-01-1-1"]
    # as unidades na estante, sob demanda
    req = {"rot": raw["arr"][0], "mix": 1, "br": br.id,
           "bins": [{"bt": 0, "space": dv["space"], "i": [[f"{code}-any", 30]]}, {"bt": 0, "space": [0, 1, 1], "i": [["x", 1]]}]}
    r = client.post("/packing/many", json=req).json()
    assert r["boxes"] == 30 and r["bins"][0]["w"] == width and r["bins"][1] is None


def test_3d_has_the_volume_of_the_direct_stock_and_tells_the_units_that_do_not_fit(client, db):
    """O bloco sólido do saldo usa os litros do saldo; no arranjo, a peça mais alta que o vão volta sem caixas e com o
    excedente (o 3D mantém o bloco e avisa)."""
    from models import Product, StockItem
    from services.branch_layout import auto_layout, build, clean, layout_3d, scope_bays

    br, locs = _stock(db, "DS8")
    big = Product(sku="DS8-big", name="big", height=Decimal(80), width=Decimal(10), length=Decimal(10), handling="direct")
    db.add(big)
    db.flush()
    db.add(StockItem(location_id=locs[("2", "3")], product_id=big.id, quantity=Decimal(2)))
    db.commit()
    bays = scope_bays(db, br.id, None)
    raw = layout_3d(db, build(clean(auto_layout(bays)), bays, with_net=True), br.id, None)
    assert raw["stock"]["DS8-S-01-2-1"]["items"] == [["DS8-any", 30.0, 30.0]]
    e = raw["stock"]["DS8-S-01-2-3"]
    assert e["items"] == [["DS8-big", 2.0, 16.0]] and [b[9] for b in raw["bins"] if b[9] == "DS8-S-01-2-3"]
    r = client.post("/packing/many", json={"br": br.id, "bins": [{"bt": 0, "space": e["direct"]["space"],
                                                                "i": [["DS8-big", 2]]}]}).json()
    (item,) = r["bins"][0]["items"]
    assert item["boxes"] == [] and item["overflow"] == 2


def _pair(db, code: str):
    """O caso do endereço com 43,1 cm de frente × 32,5 de fundo × vão 27,5 e dois SKUs quase iguais."""
    from models import Product

    db.add_all([Product(sku=f"{code}-A", name="a", height=Decimal("7.4"), width=Decimal("13.5"), length=Decimal("23.5")),
                Product(sku=f"{code}-B", name="b", height=Decimal("7.4"), width=Decimal("13.6"), length=Decimal("23.5"))])
    db.commit()
    return f"{code}-A", f"{code}-B", (43.1, 32.5, 27.5)


def _lanes(arr) -> list[tuple]:
    """(SKU, unidades, início da faixa, fim da faixa, unidades que não cabem) de cada item."""
    return [(i.sku, len(i.boxes), min(b[0] for b in i.boxes), round(max(b[0] + b[3] for b in i.boxes), 1), i.overflow)
            for i in arr.items]


def test_two_skus_in_a_direct_address_are_side_by_side(client, db):
    """Dois SKUs no mesmo endereço direto: cada um na sua faixa da frente, nenhum atrás do outro."""
    from routers.packing import Arranger, bin_arrangement

    a, b, space = _pair(db, "DL1")
    arr = bin_arrangement(db, 0, [(a, 8), (b, 4)], "any", space=space)
    assert _lanes(arr) == [(a, 8, 0, 23.5, 0), (b, 4, 23.5, 37.1, 0)]
    # 1 unidade a mais do que cabe lado a lado: fica apontada, sem ir para a frente ou para trás do outro
    arr = bin_arrangement(db, 0, [(a, 8), (b, 5)], "any", space=space)
    assert _lanes(arr) == [(a, 8, 0, 23.5, 0), (b, 4, 23.5, 38.3, 1)]
    # lotação máxima: as duas faixas cheias, sem sobra apontada
    arr = bin_arrangement(db, 0, [(a, 8), (b, 5)], "any", space=space, full=True)
    assert _lanes(arr) == [(a, 8, 0, 23.5, 0), (b, 4, 23.5, 37.1, 0)]
    view = Arranger(db, "any").view(0, [(a, 8), (b, 5)], space=space)
    assert view["overflow"] and "1 un. não cabem" in view["texts"][b] and "não cabem" not in view["texts"][a]
    assert not Arranger(db, "any").view(0, [(a, 8), (b, 5)], space=space, full=True)["overflow"]


def test_direct_lanes_without_measures_or_room(client, db):
    """SKU sem medidas não impede o desenho dos outros; quando as faixas não cabem, todos ficam
    com uma parte da frente (nenhum some do desenho)."""
    from models import Product
    from routers.packing import bin_arrangement

    a, b, space = _pair(db, "DL2")
    db.add(Product(sku="DL2-X", name="x"))
    db.commit()
    arr = bin_arrangement(db, 0, [(a, 8), ("DL2-X", 3)], "any", space=space)
    assert [(i.sku, len(i.boxes)) for i in arr.items] == [(a, 8), ("DL2-X", 0)] and not arr.ok
    arr = bin_arrangement(db, 0, [(a, 8), (b, 5)], "upright", space=space)
    assert [(i.sku, len(i.boxes), i.overflow) for i in arr.items] == [(a, 6, 2), (b, 3, 2)]


@pytest.mark.parametrize("code, space, width", [("DL3", "fixed", 33.3), ("DL4", "free", 30)])
def test_the_lanes_drawn_are_the_occupied_front(client, db, code, space, width):
    """A tela do endereço: 21 + 9 peças = 20 + 10 cm, a mesma faixa da ocupação, uma ao lado da outra."""
    from models import StockItem

    br, locs = _stock(db, code, space)
    from models import Product

    d1 = db.query(Product).filter_by(sku=f"{code}-d1").one()
    db.add(StockItem(location_id=locs[("2", "1")], product_id=d1.id, quantity=Decimal(9)))
    db.commit()
    (url,) = _urls(client.get(f"/locations/{locs[('2', '1')]}/edit").text)
    d = client.get(url.replace("/packing/3d?", "/packing/data?")).json()
    assert d["w"] == width
    assert [(i["sku"][4:], len(i["boxes"]), min(b[0] for b in i["boxes"]), max(b[0] + b[3] for b in i["boxes"]))
            for i in d["items"]] == [("any", 30, 0, 20), ("d1", 9, 20, 30)]
