"""Bin aberta em cima com um "máximo acima da borda" alto: quem limita a carga é o vão do nível — também no plano de
ocupação, no Raio-X e nos desenhos do Por endereço, do Pool e da tela do caso (não só no conteúdo das bins)."""
import re
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from models import BinType, Branch, LocationBin, Product, ShelfLevel, StockItem, StockPolicy, StorageLocation


def _seed(db, code: str, vao):
    """O caso real: BIN G de 19 cm (20,2 por fora) com máximo de 20 cm, 9 bins no endereço, SKU de 1,3 × 9 × 6 cm."""
    br = Branch(code=code, name=code)
    bt = BinType(code=f"{code}-G", name="Bin G", height=D(19), width=D("29.5"), length=D("47.5"), ext_height=D("20.2"),
                 ext_width=D("30.2"), ext_length=D(50), open_top=True, over_cm=D(20), store_as="both")
    p = Product(sku=f"{code}-118", name="118", height=D("1.3"), width=D(9), length=D(6))
    db.add_all([br, bt, p])
    db.flush()
    loc = StorageLocation(branch_id=br.id, aisle="I", bay="01", level="04", position="", compartment="",
                          address=f"{code}-I.01.04")
    db.add_all([loc, ShelfLevel(branch_id=br.id, aisle="I", bay="01", level="04", notes="",
                                height_cm=D(str(vao)) if vao else None),
                ShelfLevel(branch_id=br.id, aisle="I", bay="01", level="05", notes="", height_cm=D(30))])
    db.flush()
    db.add_all([LocationBin(location_id=loc.id, bin_type_id=bt.id, quantity=9),
                StockItem(product_id=p.id, location_id=loc.id, quantity=D(1800)),
                StockPolicy(branch_id=br.id, product_id=p.id, min_level=2276, max_level=2423)])
    db.commit()
    return br, bt, p, loc


@pytest.mark.parametrize("code, vao, cap", [
    ("VE1", 21.5, 2970),  # 20,3 cm úteis: 15 camadas de 22 = 330 por bin
    ("VE2", None, 5940),  # nível sem vão cadastrado: só o máximo do tipo (39 cm úteis, 660 por bin)
])
def test_occupancy_plan_respects_the_level(db, code, vao, cap):
    from services.occupancy_plan import build

    br, _bt, _p, loc = _seed(db, code, vao)
    r = build(db, br.id, [loc.id], 100)["rows"][0]
    assert (r.bins, r.capacity, r.new_max) == (9, cap, cap)
    height = 20.3 if vao else 39
    assert r.fill_new == round(cap * 1.3 * 9 * 6 * 100 / (9 * 29.5 * 47.5 * height), 1)


def test_wrong_max_is_reduced_when_only_increase_is_off(db):
    from services.occupancy_plan import build

    br, _bt, p, loc = _seed(db, "VE3", 21.5)
    db.query(StockPolicy).filter_by(product_id=p.id).one().max_level = 4415
    db.commit()
    assert build(db, br.id, [loc.id], 100)["rows"][0].new_max == 4415  # Só aumentar: mantém
    assert build(db, br.id, [loc.id], 100, only_increase=False)["rows"][0].new_max == 2970


def test_branch_insights_fill_uses_the_level(db):
    from services.branch_insights import build

    br, *_x = _seed(db, "VE4", 21.5)
    assert build(db, br.id)["fill"]["avg"] == round(1800 * 1.3 * 9 * 6 * 100 / (9 * 29.5 * 47.5 * 20.3), 1)


def test_drawings_stop_at_the_level(client, db):
    from routers.optimization import _pool_vaos
    from routers.packing import NO_VAO, Arranger, bin_card, case_url
    from services.bin_content_service import refresh_contents

    _br, bt, p, loc = _seed(db, "VE5", 21.5)
    bins = [SimpleNamespace(id=1, location_id=loc.id, level=""), SimpleNamespace(id=2, location_id=loc.id, level="05"),
            SimpleNamespace(id=3, location_id=None, level="")]
    assert _pool_vaos(db, bins) == {1: 21.5, 2: 30.0}  # no nível extra vale o vão dele; bin nova: sem lugar

    def top(vao):
        arr = bin_card(Arranger(db, "upright"), bt.id, "G #1", [(p.sku, 500)], 1, vao)["arr"]
        return sum(i.per_bin for i in arr.items), arr.items[0].overflow
    assert top(21.5) == (330, 170)
    assert top(NO_VAO) == (660, 0)
    url = case_url("x", "upright", [("before", bt.id, "G #1", [(p.sku, 500)])], True, 21.5)
    assert "vao=21.5" in url and client.get(url).status_code == 200
    refresh_contents(db, [loc.id])
    db.commit()
    page = client.get(f"/locations/{loc.id}/edit")
    assert page.status_code == 200 and "vao=21.5" in page.text


def test_result_drawings_stop_at_the_level(client, db):
    """600 un. por bin: sem o vão de 30 cm, o desenho subiria a 36,4 cm; com ele, para em 22 camadas (28,6 cm)."""
    from services.bin_content_service import refresh_contents

    br, bt, p, loc = _seed(db, "VE6", 30)
    db.query(StockItem).filter_by(product_id=p.id).one().quantity = 5400
    db.flush()
    refresh_contents(db, [loc.id])
    db.commit()
    q = {"branch_id": br.id, "warehouse_id": "", "run": "1", "engine": "heuristic", "geometry": "1", "rotation": "upright",
         "weight": "1", "fill_limit": "100", "growth": "0", "basis": "stock", "split": "1",
         "types": str(bt.id)}  # só a BIN G: o banco de teste tem os tipos dos outros testes
    addr, pool = {**q, "bins_mode": "unlimited", "objective": "min_volume"}, {**q, "bins_mode": "existing", "objective": "min_bins"}
    # no Por endereço, a sugestão tem 12 bins de 450 un.: 21 camadas (27,3 cm)
    for extra, tops in (({**addr, "mode": "address", "key": loc.id}, {"28.6", "27.3"}),
                        ({**pool, "mode": "pool", "key": p.sku}, {"28.6"})):
        page = client.get("/optimization/case", params={**extra, "scf": "1", "sc": "stock"}).text
        assert set(re.findall(r'"load_h": ([\d.]+)', page.replace("&#34;", '"'))) == tops
    for url, params, tops in (("/optimization", addr, {"9,6", "8,3"}), ("/optimization/pool", pool, {"9,6"})):
        assert set(re.findall(r"a carga passa ([\d,]+) cm acima", client.get(url, params=params).text)) == tops
