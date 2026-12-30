"""Bugs achados na varredura de dezembro de 2026 que apagavam ou duplicavam saldo, ou deixavam o Pool errado: importação
com sincronização por usuário limitado, desfazer do mapa depois de mover o saldo, planilha com o tamanho errado e Pool com
item em condição errada, sem medidas, fora do filtro ou sem nenhuma bin."""
import io
import re
import zipfile
from decimal import Decimal

import pytest

D = Decimal
_n = iter(range(1, 1000))


def _dims(h, w, ln):
    return dict(height=D(h), width=D(w), length=D(ln))


@pytest.fixture()
def site(db):
    """`make(nº de endereços, {(endereço, nº da bin): {SKU: un.}})`: uma filial com 1 nível por endereço e `bins` bins iguais
    (10 peças cada) em cada um. Tudo sai no fim (os tipos de bin são globais)."""
    from models import (BinContent, BinType, Branch, LocationBin, Product, StockItem, StockPolicy, StorageLocation)

    made = []

    def make(n, content, bins=1, loose=(), cond=(), no_dims=()):
        code = f"BSW{next(_n)}"
        br = Branch(code=code, name="Varredura")
        bt = BinType(code=f"{code}-B", name="B", **_dims(10, 10, 10))
        db.add_all([br, bt])
        db.flush()
        locs = [StorageLocation(branch_id=br.id, aisle="V", bay=f"{i + 1:02d}", level="1", position="1", compartment="",
                                address=f"V-{i + 1:02d}-1-1") for i in range(n)]
        skus = sorted({s for c in content.values() for s in c} | {s for _l, s, _q in loose})
        prods = {s: Product(sku=f"{code}-{s}", name=s, weight=D("0.1"), storage_condition="refrigerado" if s in cond else "",
                            **({} if s in no_dims else _dims(10, 10, 1))) for s in skus}
        db.add_all([*locs, *prods.values()])
        db.flush()
        db.add_all([LocationBin(location_id=x.id, bin_type_id=bt.id, quantity=bins) for x in locs if bins])
        stock: dict = {}
        for (l, seq), c in content.items():
            for s, q in c.items():
                db.add(BinContent(location_id=locs[l].id, bin_type_id=bt.id, seq=seq, product_id=prods[s].id, quantity=D(q),
                                  presumed=False))
                stock[(l, s)] = stock.get((l, s), 0) + q
        for l, s, q in loose:
            stock[(l, s)] = stock.get((l, s), 0) + q
        db.add_all([StockItem(location_id=locs[l].id, product_id=prods[s].id, quantity=D(q)) for (l, s), q in stock.items()])
        db.commit()
        made.append((br.id, bt.id, [x.id for x in locs], [p.id for p in prods.values()]))
        return br, bt, [x.id for x in locs], {s: p.id for s, p in prods.items()}

    yield make
    from models import BayStructure, ShelfLevel, StructureKind, StructureType

    db.rollback()
    for bid, tid, lids, pids in made:
        for m in (BinContent, StockItem, LocationBin):
            db.query(m).filter(m.location_id.in_(lids)).delete(synchronize_session=False)
        for m in (StockPolicy, BayStructure, ShelfLevel, StorageLocation):
            db.query(m).filter(m.branch_id == bid).delete(synchronize_session=False)
        db.query(Product).filter(Product.id.in_(pids)).delete(synchronize_session=False)
        db.query(BinType).filter_by(id=tid).delete()
        db.query(Branch).filter_by(id=bid).delete()
    db.query(StructureType).filter(StructureType.code.like("BSW%")).delete(synchronize_session=False)
    db.query(StructureKind).filter(StructureKind.name.like("BSW%")).delete(synchronize_session=False)
    db.commit()


def _cold(db, br, bays):
    """Põe as estantes `bays` em estrutura refrigerada."""
    from models import BayStructure, StructureKind, StructureType

    k = StructureKind(name=f"{br.code}-frio", condition="refrigerado")
    db.add(k)
    db.flush()
    st = StructureType(code=f"{br.code}-F", name="F", kind=k.name, kind_id=k.id, width=D(100), depth=D(50), height=D(100),
                       levels=1, level_height=D(90))
    db.add(st)
    db.flush()
    db.add_all([BayStructure(branch_id=br.id, aisle="V", bay=b, structure_type_id=st.id) for b in bays])
    db.commit()


def _now(db, lids, pids):
    """({(endereço, SKU): saldo}, {(endereço, nº da bin): {SKU: un.}}), com o endereço pela ordem de criação."""
    from models import BinContent, StockItem

    db.expire_all()
    name, at = {i: s for s, i in pids.items()}, {l: i for i, l in enumerate(lids)}
    st = {(at[x.location_id], name[x.product_id]): float(x.quantity) for x in db.query(StockItem).filter(
        StockItem.location_id.in_(lids)) if x.quantity}
    bc: dict = {}
    for x in db.query(BinContent).filter(BinContent.location_id.in_(lids)):
        bc.setdefault((at[x.location_id], x.seq), {})[name[x.product_id]] = float(x.quantity)
    return st, bc


def _run(db, lids, focus=None, **k):
    from services.pool_optimizer import PoolParams
    from services.pool_service import run_pool

    prm = PoolParams(**{"fill_limit": 1.0, **k})
    return prm, run_pool(db, lids, prm, "stock", focus)


def _steps(out):
    from services.action_plan import build_pool_plan

    results, locs, types, _notes = out
    return build_pool_plan(results, locs, types, [], [], False).steps


# --------------------------------------------------------------------------- #
# 1) Importar produtos excluindo os que não estão no arquivo
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("held", ["stock", "policy", "unaddressed"])
def test_product_sync_keeps_what_hidden_branches_use(db, site, held):
    from models import Product, StockItem, StockPolicy, UnaddressedStock
    from services import branch_scope
    from services.import_sync import sync_products

    mine, _t, _l, pm = site(1, {(0, 1): {"M": 5}})
    other, _t, lo, po = site(1, {(0, 1): {"X": 7}})
    if held != "stock":
        db.query(StockItem).filter_by(location_id=lo[0]).delete()
        db.add(StockPolicy(branch_id=other.id, product_id=po["X"], min_level=D(1)) if held == "policy" else
               UnaddressedStock(branch_id=other.id, product_id=po["X"], quantity=D(7)))
        db.commit()
    free = Product(sku=f"{mine.code}-LIVRE", name="sem uso")
    db.add(free)
    db.commit()
    seen = {p for p, in db.query(Product.id)} - {po["X"], free.id}
    t = branch_scope.set_allowed([mine.id])
    try:
        n, notes = sync_products(db, seen)
        db.commit()
    finally:
        branch_scope.reset(t)
    assert n == 1 and db.query(Product).filter_by(id=free.id).count() == 0
    assert db.query(Product).filter_by(id=po["X"]).count() == 1
    assert any(f"{other.code}-X" in x and "não acessa" in x for x in notes)
    if held == "stock":
        assert db.query(StockItem).filter_by(product_id=po["X"]).one().quantity == 7


# --------------------------------------------------------------------------- #
# 2) Desfazer do mapa depois que o saldo mudou
# --------------------------------------------------------------------------- #
@pytest.fixture()
def undo_stack(client):
    from services import map_edit

    map_edit._UNDO.clear()
    yield map_edit
    map_edit._UNDO.clear()


def test_undo_is_refused_after_the_stock_moved(db, site, undo_stack):
    from services.stock_move import move_item

    _br, bt, ls, ps = site(2, {(0, 1): {"A": 10}})
    assert undo_stack.adjust_bins(db, ls[0], bt.id, "1", 1)[1] == "success"
    move_item(db, ps["A"], ls[0], ls[1], None, True, True)
    db.commit()
    before = _now(db, ls, ps)
    assert before[0] == {(1, "A"): 10}
    msg, level = undo_stack.undo(db)
    assert level == "danger" and "V-01" in msg
    assert _now(db, ls, ps) == before


def test_undo_is_refused_when_stock_entered_an_address_created_later(db, site, undo_stack):
    """O endereço criado depois da ação, na mesma estante, também seria apagado com o saldo."""
    from models import StockItem, StorageLocation

    br, bt, ls, ps = site(1, {(0, 1): {"A": 10}})
    undo_stack.adjust_bins(db, ls[0], bt.id, "1", 1)
    x = StorageLocation(branch_id=br.id, aisle="V", bay="01", level="1", position="2", compartment="", address="V-01-1-2")
    db.add(x)
    db.flush()
    db.add(StockItem(location_id=x.id, product_id=ps["A"], quantity=D(3)))
    db.commit()
    assert undo_stack.undo(db)[1] == "danger"
    assert _now(db, [ls[0], x.id], ps)[0] == {(0, "A"): 10, (1, "A"): 3}


def test_undo_warns_when_the_product_was_deleted(db, site, undo_stack):
    from models import Product, StockItem

    _br, bt, ls, ps = site(1, {(0, 1): {"A": 10}})
    db.query(StockItem).filter_by(product_id=ps["A"]).update({"quantity": D(0)})
    db.commit()
    undo_stack.adjust_bins(db, ls[0], bt.id, "1", 1)
    db.query(StockItem).filter_by(product_id=ps["A"]).delete()
    db.query(Product).filter_by(id=ps["A"]).delete()
    db.commit()
    msg, level = undo_stack.undo(db)
    assert level == "danger" and "excluído" in msg


def test_undo_still_walks_back_several_actions(db, site, undo_stack):
    """Sem mudança de saldo por fora, desfaz tudo em sequência, inclusive a exclusão de endereço com saldo."""
    from models import LocationBin

    _br, bt, ls, ps = site(2, {(0, 1): {"A": 10}})
    before = _now(db, ls, ps)
    undo_stack.adjust_bins(db, ls[0], bt.id, "1", 1)
    undo_stack.move_bins(db, ls[0], bt.id, "1", ls[1], "1", 1)
    undo_stack.delete_location(db, ls[0], keep_items=True)
    for _i in range(3):
        assert undo_stack.undo(db)[1] == "secondary"
    assert _now(db, ls, ps) == before
    assert [x.quantity for x in db.query(LocationBin).filter(LocationBin.location_id.in_(ls))] == [1, 1]


# --------------------------------------------------------------------------- #
# 3) Planilha com o tamanho gravado errado
# --------------------------------------------------------------------------- #
def _xlsx(tmp_path, ref):
    from openpyxl import Workbook

    wb = Workbook()
    for r in [["sku", "endereco", "qtd", "obs"], *[[f"S{i}", f"E{i}", i] for i in range(1, 6)], [], ["S9", "E9", 9, "fim"]]:
        wb.active.append(r)
    bio = io.BytesIO()
    wb.save(bio)
    p = tmp_path / "saldos.xlsx"
    with zipfile.ZipFile(bio) as zi, zipfile.ZipFile(p, "w") as zo:
        for n in zi.namelist():
            d = zi.read(n)
            if n.endswith("sheet1.xml"):
                d, k = re.subn(rb'<dimension ref="[^"]*"', b'<dimension ref="' + ref + b'"', d)
                assert k == 1
            zo.writestr(n, d)
    return p


@pytest.mark.parametrize("ref", [b"A1", b"A1:B2", b"A1:D8", b"A1:XFD1048576"])
def test_spreadsheet_is_read_to_the_end_whatever_size_it_declares(tmp_path, ref):
    from services.file_reader import iter_rows
    from services.site_import import read_sheets

    p = _xlsx(tmp_path, ref)
    rows = list(iter_rows(p))
    assert [r[0] for _n, r in rows] == ["S1", "S2", "S3", "S4", "S5", "S9"]
    assert rows[0] == (2, ["S1", "E1", "1", ""]) and rows[-1] == (8, ["S9", "E9", "9", "fim"])
    (sheet,) = read_sheets(p).values()
    assert [r[0] for r in sheet] == ["sku", "S1", "S2", "S3", "S4", "S5", "S9"]


# --------------------------------------------------------------------------- #
# 4 e 5) Pool e condição de armazenagem
# --------------------------------------------------------------------------- #
def test_pool_runs_when_a_condition_has_no_bin(db, site):
    """Refrigerado sem nenhuma bin refrigerada, com "mudar outros SKUs de endereço": falta de bin, não erro."""
    br, _t, ls, _p = site(2, {(0, 1): {"F": 5}, (1, 1): {"A": 5}}, cond="F")
    for bay in ("01", "02"):
        _level(db, br, bay)
    _prm, (results, *_x) = _run(db, ls, short_rearrange=True, short_add=True, short_reuse=True)
    plans = {p.sku[-1]: p for r in results for p in r.plans}
    assert plans["F"].shortage == 5 and not plans["A"].shortage
    assert not [op for r in results for op in r.reshape]  # nenhuma bin nova para o refrigerado no endereço comum


def _level(db, br, bay):
    from models import ShelfLevel

    sl = ShelfLevel(branch_id=br.id, aisle="V", bay=bay, level="1", height_cm=D(90), notes="")
    db.add(sl)
    db.commit()
    return sl.id


@pytest.mark.parametrize("engine", ["heuristic", "or"])
def test_misplaced_sku_leaves_its_bin_and_nobody_takes_it(db, site, engine):
    """F (refrigerado) está numa bin comum; a câmara tem lugar. O passo tira F da bin dele, e A não entra nela."""
    from services.pool_service import apply_pool

    br, _t, ls, ps = site(3, {(0, 1): {"F": 8}, (1, 1): {"A": 4}}, cond="F", loose=[(1, "A", 10)])
    _cold(db, br, ["03"])
    prm, out = _run(db, ls, engine=engine, time_limit=2.0, allow_split=True, short_staging=True)
    mv = [s for s in _steps(out) if s.action == "Mover"]
    assert [(s.where, s.to) for s in mv] == [(f"V-01-1-1 · {br.code}-B #1", f"V-03-1-1 · {br.code}-B #1")]
    assert not [s for s in _steps(out) if "-F" in s.detail and "fora de bin" in s.detail]
    assert any("outra condição" in n for n in out[3])
    apply_pool(db, ls, prm, results=out[0])
    st, bc = _now(db, ls, ps)
    assert st == {(2, "F"): 8, (1, "A"): 14} and bc == {(2, 1): {"F": 8}, (1, 1): {"A": 10}}


def test_misplaced_sku_without_room_stays_in_its_bin(db, site):
    """Sem lugar na câmara, F continua na bin de hoje (com aviso), também depois de aplicar."""
    from services.pool_service import apply_pool
    from services.storage_check import pool_alerts

    br, _t, ls, ps = site(3, {(0, 1): {"F": 8}, (1, 1): {"A": 4}, (2, 1): {"G": 10}}, cond="FG")
    _cold(db, br, ["03"])
    prm, out = _run(db, ls, short_staging=True)
    before = _now(db, ls, ps)
    s, = [s for s in _steps(out) if "-F" in s.detail]
    assert s.action == "Continua na bin" and s.kind == "info"
    assert [(a.sku[-1], a.kind) for a in pool_alerts(db, ls, out[0], "ESPERA")] == [("F", "stay")]
    apply_pool(db, ls, prm, results=out[0])
    assert _now(db, ls, ps) == before


def test_no_bin_is_added_where_the_condition_is_another(db, site):
    """A (comum) está na câmara e não cabe no salão, que está cheio: não ganha bins na câmara, onde haveria espaço."""
    from services.level_service import set_manual

    br, bt, ls, _p = site(2, {(0, 1): {"A": 10}, (1, 1): {"B": 10}}, loose=[(0, "A", 20)])
    _cold(db, br, ["01"])
    for bay, n in (("01", 5), ("02", 1)):
        set_manual(db, _level(db, br, bay), bt.id, n)
    db.commit()
    _prm, (results, *_x) = _run(db, ls, short_rearrange=True, short_add=True, short_reuse=True, short_split=True)
    assert not [op for r in results for op in r.reshape]
    assert not [p.sku for r in results for p in r.plans if ls[0] in p.planned]


# --------------------------------------------------------------------------- #
# 6) Endereço com item sem dimensões
# --------------------------------------------------------------------------- #
def test_bins_of_the_address_with_an_item_without_sizes_are_rewritten(db, site):
    from services.pool_service import apply_pool

    _br, _t, ls, ps = site(2, {(0, 1): {"A": 6}, (0, 2): {"N": 3}}, bins=2, no_dims="N")
    prm, out = _run(db, ls)
    apply_pool(db, ls, prm, results=out[0])
    st, bc = _now(db, ls, ps)
    assert st == {(1, "A"): 6, (0, "N"): 3}
    assert bc == {(1, 1): {"A": 6}, (0, 2): {"N": 3}}  # antes, A continuava registrado na bin de onde saiu


# --------------------------------------------------------------------------- #
# 7) Pool com filtro de SKU
# --------------------------------------------------------------------------- #
def test_pool_with_a_filter_leaves_the_other_items_as_they_are(db, site):
    """B e C não estão no filtro e C tem saldo fora de bin: continuam nas mesmas bins, com as mesmas quantidades."""
    from services.pool_service import apply_pool

    _br, _t, ls, ps = site(2, {(0, 1): {"A": 4}, (0, 2): {"B": 7}, (0, 3): {"C": 2}, (1, 1): {"A": 6}}, bins=3,
                           loose=[(0, "C", 5)])
    prm, out = _run(db, ls, focus={ps["A"]})
    assert [p.moved_units for r in out[0] for p in r.plans] != [0]
    apply_pool(db, ls, prm, focus={ps["A"]}, results=out[0])
    st, bc = _now(db, ls, ps)
    assert {k: v for k, v in st.items() if k[1] != "A"} == {(0, "B"): 7, (0, "C"): 7}
    assert bc[(0, 2)] == {"B": 7} and bc[(0, 3)] == {"C": 2}
    assert sum(q for (_l, s), q in st.items() if s == "A") == 10 and sum(c.get("A", 0) for c in bc.values()) == 10
