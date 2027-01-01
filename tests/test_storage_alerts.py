"""Nenhum item com exigência de armazenagem fica em lugar que não atende sem aviso: a realocação dos itens sem saldo
respeita a condição do item, e a tela, o plano (Excel e PDF), o Aplicar e a filial fictícia avisam."""
import io
import re
from decimal import Decimal
from urllib.parse import unquote_plus, urlencode

import pytest

from tests.test_climate import _fence_bays, _set_fences, _site

Q = {"run": "1", "bins_mode": "existing", "objective": "min_bins", "engine": "heuristic", "geometry": "1",
     "rotation": "upright", "weight": "1", "fill_limit": "85", "growth": "0", "basis": "stock", "focus": "", "split": ""}


@pytest.fixture(autouse=True)
def _drop_bin_types(db):
    yield
    from models import BinType, LocationBin

    db.rollback()
    for bt in db.query(BinType).filter(BinType.code.like("SA%-BX")).all():
        db.query(LocationBin).filter_by(bin_type_id=bt.id).delete()
        db.delete(bt)
    db.commit()


def _cold_site(db, code, cold=("01",)):
    """A filial de test_climate com as estantes `cold` em estrutura refrigerada."""
    from models import BayStructure, StructureKind, StructureType

    br, bt, locs, _p, _d = _site(db, code)
    k = StructureKind(name=f"{code}-cam", condition="refrigerado")
    db.add(k)
    db.flush()
    st = StructureType(code=f"{code}-C", name="C", kind="x", width=Decimal(100), depth=Decimal(50), height=Decimal(200),
                       levels=4, level_height=Decimal(45), kind_id=k.id)
    db.add(st)
    db.flush()
    for b in db.query(BayStructure).filter_by(branch_id=br.id):
        if b.bay in cold:
            b.structure_type_id = st.id
    db.commit()
    return br, locs


def _prod(db, sku, cond="", loc=None, qty=0, default=None, br=None, **k):
    from models import Product, StockItem, StockPolicy
    from services.bin_content_service import refresh_contents

    p = Product(sku=sku, name=sku, height=Decimal(10), width=Decimal(10), length=Decimal(10), weight=Decimal("0.1"),
                storage_condition=cond, **k)
    db.add(p)
    db.flush()
    if default:
        db.add(StockPolicy(branch_id=br.id, product_id=p.id, default_location_id=default))
    if loc:
        db.add(StockItem(location_id=loc, product_id=p.id, quantity=Decimal(qty)))
    db.commit()
    if loc:
        refresh_contents(db, [loc])
        db.commit()
    return p


def _pool(db, ids, **k):
    from services.pool_optimizer import PoolParams
    from services.pool_service import run_pool
    from services.storage_check import pool_alerts

    out = run_pool(db, ids, PoolParams(**k))
    return out, pool_alerts(db, ids, out[0], "ESPERA")


def _one_bin(db, ids):
    from models import LocationBin

    for lb in db.query(LocationBin).filter(LocationBin.location_id.in_(ids)):
        lb.quantity = 1
    db.commit()


def test_zero_item_goes_to_an_address_that_serves_it(client, db):
    """O refrigerado sem saldo, com padrão no salão, vai para a câmara (e não para o salão vizinho)."""
    br, locs = _cold_site(db, "SAA")
    ids = [locs[("05", "1")], locs[("05", "2")], locs[("05", "3")], locs[("01", "1")]]
    _one_bin(db, ids)
    _prod(db, "SAA-Z", "refrigerado", default=ids[1], br=br)
    _prod(db, "SAA-A", loc=ids[0], qty=30)
    (results, *_x), alerts = _pool(db, ids, allow_split=True)
    x, = [x for r in results for x in r.rehomed]
    assert (x.sku, x.dst_loc) == ("SAA-Z", ids[3]) and alerts == []


def test_zero_item_without_a_fit_address_is_not_moved_and_warns(client, db):
    br, locs = _cold_site(db, "SAB")
    ids = [locs[("05", "1")], locs[("05", "2")], locs[("05", "3")]]
    _one_bin(db, ids)
    z = _prod(db, "SAB-Z", "refrigerado", default=ids[1], br=br)
    _prod(db, "SAB-A", loc=ids[0], qty=30)
    out, alerts = _pool(db, ids, allow_split=True)
    x, = [x for r in out[0] for x in r.rehomed]
    assert x.sku == "SAB-Z" and x.dst_loc is None
    assert [(a.sku, a.kind, a.need) for a in alerts] == [("SAB-Z", "lost", "Refrigerado")]
    assert z.id


def test_zero_item_respects_the_range_of_the_fences(client, db):
    br, _bt, locs, _p, _d = _site(db, "SAC")
    _set_fences(db, br, [{"kind": "fence", "name": "Câmara", **_fence_bays(db, br, {"01"}), "t_min": 2, "t_max": 8}])
    ids = [locs[("05", "1")], locs[("05", "2")], locs[("05", "3")], locs[("01", "1")]]
    _one_bin(db, ids)
    _prod(db, "SAC-Z", default=ids[1], br=br, temp_min=Decimal(2), temp_max=Decimal(8))
    _prod(db, "SAC-A", loc=ids[0], qty=30)
    out, alerts = _pool(db, ids, allow_split=True)
    x, = [x for r in out[0] for x in r.rehomed]
    assert x.dst_loc == ids[3] and alerts == []


@pytest.mark.parametrize("engine", ["heuristic", "or"])
def test_staging_short_and_untouched_items_warn(client, db, engine):
    """O que não cabe na câmara: sem bin com aviso, ou continua na bin do salão, também com aviso (o plano não dá essa bin
    a ninguém); o item sem medidas que fica no salão também avisa."""
    code = "SAD" + engine[0].upper()
    br, locs = _cold_site(db, code)
    ids = list(locs.values())
    _prod(db, f"{code}-G", "refrigerado", loc=locs[("06", "1")], qty=400)
    p = _prod(db, f"{code}-N", "refrigerado", loc=locs[("04", "1")], qty=5)
    p.height = None
    _prod(db, f"{code}-S", loc=locs[("03", "1")], qty=5)  # sem exigência: nunca avisa
    db.commit()
    got = lambda al: {(a.sku[-1], a.kind) for a in al}  # noqa: E731
    assert got(_pool(db, ids, engine=engine)[1]) == {("G", "short"), ("N", "stay")}
    alerts = _pool(db, ids, engine=engine, short_split=True, short_staging=True)[1]
    assert got(alerts) == {("G", "stay"), ("N", "stay")}
    stay = next(a for a in alerts if a.sku.endswith("N"))
    assert stay.address == f"{code}-S-04-1" and "exige estrutura Refrigerado" in stay.why


def test_range_without_fence_is_flagged_as_not_confirmed(client, db):
    br, _bt, locs, _p, _d = _site(db, "SAE")
    _prod(db, "SAE-F", loc=locs[("05", "1")], qty=5, temp_min=Decimal(2), temp_max=Decimal(8))
    a, = _pool(db, list(locs.values()))[1]
    assert a.sku == "SAE-F" and "não tem cerca" in a.why


def test_adjustable_fence_counts_what_is_outside_the_scope(client, db):
    """Cerca ajustável com um item de 5 a 7 °C fora do escopo: levar para lá um de 0 a 3 °C gera aviso."""
    br, _bt, locs, _p, _d = _site(db, "SAF")
    _set_fences(db, br, [{"kind": "fence", "name": "Câmara", **_fence_bays(db, br, {"01", "02"}), "t_min": 0, "t_max": 10,
                          "adj": True}])
    _prod(db, "SAF-A", loc=locs[("02", "1")], qty=5, temp_min=Decimal(5), temp_max=Decimal(7))
    _prod(db, "SAF-B", loc=locs[("05", "1")], qty=5, temp_min=Decimal(0), temp_max=Decimal(3))
    a, = _pool(db, [locs[("05", "1")], locs[("01", "1")]])[1]
    assert (a.sku, a.kind) == ("SAF-B", "move") and "sem sobreposição" in a.why


def _token(html):
    return re.search(r'name="rt" value="([^"]+)"', html).group(1)


def test_pool_page_plan_exports_fictitious_and_apply_warn(client, db):
    from openpyxl import load_workbook

    from services.storage_check import KINDS

    br, locs = _cold_site(db, "SAG")
    _prod(db, "SAG-G", "refrigerado", loc=locs[("06", "1")], qty=400)
    _prod(db, "SAG-F", loc=locs[("05", "1")], qty=5, temp_min=Decimal(2), temp_max=Decimal(8))
    q = {**Q, "branch_id": br.id, "short_staging": "1"}
    page = client.get("/optimization/pool?" + urlencode(q)).text
    assert 'id="storageAlerts"' in page and "ATENÇÃO: 2 SKU(s)" in page and KINDS["stay"] in page
    assert "const stWarn = \"ATEN" in page
    rt = _token(page)
    qs = urlencode({**q, "rt": rt})
    plan = client.get("/optimization/pool/plan?" + qs).text
    assert 'id="storageAlerts"' in plan and "ATENÇÃO: SAG-G exige Refrigerado" in plan
    wb = load_workbook(io.BytesIO(client.get("/optimization/pool/plan.xlsx?" + qs).content))
    assert "ATENÇÃO: 2 SKU(s)" in wb.worksheets[0]["A3"].value
    rows = list(wb["Condição de armazenagem"].iter_rows(values_only=True))
    assert {r[0] for r in rows[1:]} == {"SAG-G", "SAG-F"}
    assert any("ATENÇÃO: SAG-G" in str(r[6]) for r in wb["Passo a passo"].iter_rows(values_only=True))
    pdf = client.get("/optimization/pool/plan.pdf?" + qs)
    assert pdf.status_code == 200 and pdf.content[:4] == b"%PDF"
    form = {**{k: v for k, v in q.items() if k != "branch_id"}, "f_branch_id": br.id, "rt": rt, "scope": "all"}
    r = client.post("/optimization/fictitious/pool", data=form, follow_redirects=False)
    assert r.status_code == 303, r.text[:300]
    fic = client.get(r.headers["location"]).text
    assert 'id="storageAlerts"' in fic and "SAG-G" in fic
    r = client.post("/optimization/pool/apply", data=form, follow_redirects=False)
    where = unquote_plus(r.headers["location"])
    assert "msg_level=danger" in where and "ATENÇÃO: 2 SKU(s)" in where and "Lista de passos criada" in where


def test_address_page_and_plan_warn(client, db):
    br, locs = _cold_site(db, "SAH")
    _prod(db, "SAH-R", "refrigerado", loc=locs[("05", "1")], qty=5)
    _prod(db, "SAH-OK", "refrigerado", loc=locs[("01", "1")], qty=5)
    q = urlencode({"run": "1", "branch_id": br.id, "objective": "min_volume"})
    for url in ("/optimization?", "/optimization/plan?"):
        html = client.get(url + q).text
        box = html[html.index('id="storageAlerts"'):]
        rows = [re.sub(r"<[^>]+>", " ", r) for r in box[:box.index("</table>")].split("<tr>")]
        assert [r for r in rows if "SAH-R" in r and "Já está lá" in r and "SAH-S-05-1" in r]
        assert not [r for r in rows if "SAH-OK" in r and "Já está lá" in r]  # na câmara: só pode passar pela espera
    assert client.get("/optimization/plan.pdf?" + q).content[:4] == b"%PDF"


def test_plan_without_requirements_has_no_alert(client, db):
    br, _bt, locs, _p, _d = _site(db, "SAI")
    _prod(db, "SAI-A", loc=locs[("05", "1")], qty=5)
    assert 'id="storageAlerts"' not in client.get("/optimization/pool?" + urlencode({**Q, "branch_id": br.id})).text


def test_manual_move_checks_the_structure_condition(client, db):
    """Mover saldo e trocar o padrão à mão: a condição da estrutura também pede confirmação."""
    from services.climate import range_problems

    br, locs = _cold_site(db, "SAJ")
    p = _prod(db, "SAJ-R", "refrigerado", loc=locs[("01", "1")], qty=5)
    assert range_problems(db, p.id, locs[("01", "2")]) == []
    assert "exige estrutura Refrigerado" in range_problems(db, p.id, locs[("05", "1")])[0]
    r = client.post("/stock/move", data={"product_id": p.id, "from_id": locs[("01", "1")], "to_id": locs[("05", "1")],
                                         "move_stock": "1", "how": "all"}, follow_redirects=False)
    assert r.status_code == 200 and "exige estrutura Refrigerado" in r.text  # pergunta antes de gravar
