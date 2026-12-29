"""Opção "Mudar outros SKUs de endereço para abrir espaço": o SKU que não cabe vai inteiro para outro endereço, com os
ocupantes de lá em outro lugar, ou recebe as bins dos vizinhos do nível. Ninguém fica sem bin nem dividido por isso."""
import random

import pytest

from services.bin_optimizer import BinSpec, LevelLedger, LevelSlot, ProductUnit
from services.pool_optimizer import PoolBin, PoolParams, SkuDemand, optimize_pool
from tests.test_partial_bins import _limited
from tests.test_plan_replay import STAGING, _clean, _replay, _state, world  # noqa: F401

pytestmark = pytest.mark.usefixtures("client")

T = {1: BinSpec(1, "G", 10, 10, 10)}  # peças de 10 × 10 × 1 cm: 10 por bin


def _key(n):
    return (1, 1, "J", n, "1")


def _run(bins, stock, levels, bare=(), **kw):
    """`bins` [(endereço, {SKU: un.})]; `levels` {endereço: (nível, bins que cabem nele)}."""
    seq: dict = {}
    bs = []
    for i, (l, orig) in enumerate(bins, 1):
        seq[l] = seq.get(l, 0) + 1
        bs.append(PoolBin(i, l, f"L{l}", 1, seq[l], orig=dict(orig), type_code="G"))
    slot = {l: _key(n) for l, (n, _c) in levels.items()}
    used: dict = {k: {1: 0} for k in slot.values()}
    for b in bs:
        used[slot[b.location_id]][1] += 1
    led = LevelLedger({_key(n): LevelSlot(_key(n), n, {1: c}) for n, c in levels.values()}, used)
    room = {"slot": slot, "ledger": led, "addr": {l: f"L{l}" for l in levels}, "blocked": {}, "bare": list(bare)}
    dem = [SkuDemand(s, i, ProductUnit(s, 0, 10, 10, 1, 0.1), sum(c.values()), dict(c)) for i, (s, c) in enumerate(sorted(stock.items()), 1)]
    r = optimize_pool(bs, dem, T, PoolParams(**{"fill_limit": 1.0, "room": room, "short_reuse": True, "short_add": True,
                                               "short_rearrange": True, "time_limit": 2.0, **kw}))
    assert not any(led.over(k) for k in led.slots)
    real: dict = {}
    for b in r.bins:
        real[slot[b.location_id]] = real.get(slot[b.location_id], 0) + 1
    assert all(real.get(k, 0) <= led.slots[k].caps[1] for k in led.slots)
    return r, {p.sku: p for p in r.plans}


ENGINES = pytest.mark.parametrize("engine", ["heuristic", "or"])


@ENGINES
def test_neighbours_leave_and_their_bins_come(engine):
    """A (40 un.) numa bin de L1; o nível está cheio com as 3 bins de B, que cabe em L3."""
    bins = [(1, {"A": 40}), (2, {"B": 10}), (2, {"B": 10}), (2, {"B": 10}), (3, {}), (3, {}), (3, {})]
    r, p = _run(bins, {"A": {1: 40}, "B": {2: 30}}, {1: ("1", 4), 2: ("1", 4), 3: ("2", 3)}, engine=engine)
    assert p["A"].planned == {1: 40} and p["B"].planned == {3: 30} and not r.shortage
    assert len([op for op in r.reshape if op["kind"] == "move"]) == 3


@ENGINES
def test_the_sku_moves_when_the_occupant_can_leave(engine):
    """L2 comporta 4 bins e tem 1, com B; B cabe em L3."""
    bins = [(1, {"A": 40}), (2, {"B": 10}), (3, {})]
    r, p = _run(bins, {"A": {1: 40}, "B": {2: 10}}, {1: ("1", 1), 2: ("2", 4), 3: ("3", 1)}, engine=engine)
    assert p["A"].planned == {2: 40} and p["B"].planned == {3: 10} and not r.shortage


@ENGINES
def test_an_address_without_bins_receives_the_first_ones(engine):
    r, p = _run([(1, {"A": 40})], {"A": {1: 40}}, {1: ("1", 1), 2: ("2", 4)}, bare=[2], engine=engine)
    assert p["A"].planned == {2: 40} and [op["kind"] for op in r.reshape] == ["add"] * 4


def test_nothing_changes_when_the_neighbour_has_nowhere_to_go():
    bins = [(1, {"A": 40}), (2, {"B": 10}), (2, {"B": 10})]
    r, p = _run(bins, {"A": {1: 40}, "B": {2: 20}}, {1: ("1", 3), 2: ("1", 3)})
    assert p["A"].shortage == 30 and p["B"].planned == {2: 20} and not r.reshape


def test_off_by_default():
    bins = [(1, {"A": 40}), (2, {"B": 10}), (3, {})]
    _r, p = _run(bins, {"A": {1: 40}, "B": {2: 10}}, {1: ("1", 1), 2: ("2", 4), 3: ("3", 1)}, short_rearrange=False)
    assert p["A"].shortage == 30


def _crowd(db, ids, seed) -> None:
    """Dois endereços por nível, um terço dos SKUs sem saldo (sobram bins vazias) e 3 com mais do que cabe no endereço."""
    from models import BinContent, StockItem, StorageLocation

    r = random.Random(seed)
    for i, l in enumerate(ids):
        loc = db.get(StorageLocation, l)
        loc.level, loc.position = str(i % 4 // 2 + 1), str(i % 2 + 1)
    items = db.query(StockItem).filter(StockItem.location_id.in_(ids)).order_by(StockItem.id).all()
    empty = set(r.sample(sorted({x.product_id for x in items}), len({x.product_id for x in items}) // 3))
    for x in items:
        if x.product_id in empty:
            db.query(BinContent).filter_by(location_id=x.location_id, product_id=x.product_id).delete()
            db.delete(x)
    for x in r.sample([x for x in items if x.product_id not in empty], 3):
        x.quantity = x.quantity * r.choice([2, 3, 5])
    db.commit()


KW = [dict(), dict(short_reuse=True, short_add=True), dict(short_reuse=True, short_add=True, short_staging=True),
      dict(short_add=True, max_bins=2), dict(short_reuse=True, single_type=True)]


def test_random_floors_keep_everyone_in_bins():
    """Andares aleatórios: a opção nunca deixa mais unidades fora de bin no total, nunca divide um SKU nem passa da capacidade de um nível."""
    helped = 0
    for seed in range(300):
        r = random.Random(seed)
        n = r.randint(4, 9)
        levels = {l: (str((l - 1) // r.choice([1, 2, 3])), 0) for l in range(1, n + 1)}
        bins, stock = [], {}
        for l in levels:
            k = r.randint(1, 4)
            if r.random() < 0.65:
                q = r.choice([5, 10, 20, 35, 60])
                s = f"S{l}"
                stock[s] = {l: q}
                for i in range(k):
                    m = min(q, 10) if i < k - 1 else q
                    bins.append((l, {s: m} if m else {}))
                    q -= m
            else:
                bins += [(l, {})] * k
        if not stock:
            continue
        cap: dict = {}
        for l, _o in bins:
            cap[levels[l][0]] = cap.get(levels[l][0], 0) + 1
        spare = {k: r.choice([0, 0, 1, 3]) for k in cap}
        levels = {l: (k, cap[k] + spare[k]) for l, (k, _c) in levels.items()}
        kw = r.choice([{}, {"max_bins": 4}, {"short_add": False}, {"short_reuse": False, "short_add": False}])
        _r, off = _run(bins, stock, levels, short_rearrange=False, **kw)
        res, on = _run(bins, stock, levels, **kw)
        assert sum(p.unplaced for p in on.values()) <= sum(p.unplaced for p in off.values()), seed
        for s, p in on.items():
            assert len(p.planned) <= 1, (seed, s)
            assert sum(p.physical_after.values()) + p.unplaced == sum(stock[s].values()), (seed, s)
        assert all(sum(b.contents.values()) <= 10 and len(b.contents) <= 1 for b in res.bins), seed
        helped += any(x["kind"] in ("room", "whole") for p in on.values() for x in p.rescue)
    assert helped > 10


@pytest.mark.parametrize("kw", KW)
def test_steps_match_what_is_saved(db, world, monkeypatch, kw):  # noqa: F811
    from services import fictitious
    from services.action_plan import build_pool_plan
    from services.pool_service import apply_pool, run_pool

    _limited(monkeypatch, 0)
    make, types = world
    used = 0
    for seed in (2, 9, 17, 18, 27, 45, 48, 50, 56):  # sementes em que algum SKU muda para abrir espaço
        bid, ids = make(db, seed, scarce=seed % 2 == 0, loose=seed % 3 == 2)
        _crowd(db, ids, seed)
        fill = (0.3, 0.45, 0.7)[seed % 3]
        off = run_pool(db, ids, PoolParams(allowed_types=types, fill_limit=fill, **kw), "stock")[0]
        prm = PoolParams(allowed_types=types, fill_limit=fill, short_rearrange=True, **kw)
        results, locs, specs, _n = run_pool(db, ids, prm, "stock")
        plans = {p.sku: p for r in results for p in r.plans}
        used += sum(1 for p in plans.values() for x in p.rescue if x["kind"] in ("whole", "room"))
        assert sum(p.unplaced for p in plans.values()) <= sum(p.unplaced for r in off for p in r.plans) + 1e-6, seed
        for p in (p for r in off for p in r.plans):  # ninguém ganha endereço
            here = {l for l, q in p.current.items() if q > 0}
            assert len(plans[p.sku].planned) <= 1 or set(plans[p.sku].planned) <= here, (seed, p.sku)
        plan = build_pool_plan(results, locs, specs, [], [], False)
        new = {c.id for r in results for op in r.reshape or [] for c in op["created"]}
        gone = {(b.address, b.tag) for r in results for op in r.reshape or [] for b in op["removed"] if b.id not in new}
        bins = {(b.address, b.tag) for r in results for b in r.bins if b.id not in new} | gone
        bins |= {(c.address, c.tag) for r in results for op in r.reshape or [] if op["kind"] in ("move", "add") for c in op["created"]}
        final, _back = _replay(plan, _state(db, ids), bins)
        order = [s for s in plan.steps if s.action in ("Trazer bin", "Mover", "Guardar", "Trocar de bin", "Para a espera", "Deixar fora de bin")]
        for i, s in enumerate(order):  # a bin sai do lugar depois de esvaziar, e antes de receber
            if s.action == "Trazer bin":
                assert not [x for x in order[i:] if x.action != "Trazer bin" and x.where in s.where.split(", ")], (seed, s)
        got = {}

        def go(mem, res):
            apply_pool(mem, ids, prm, "stock", results=res, partial=True)  # noqa: B023
            got.update(_state(mem, ids))  # noqa: B023
            return {}

        fictitious.close(fictitious.create(db, bid, go, results).token)
        assert not _clean({0: final.pop(STAGING, {})}), seed
        assert _clean(final) == _clean(got), seed
        led = prm.room["ledger"]
        assert not any(led.over(k) for k in led.slots), seed
        for r in results:  # cada bin no plano uma vez, com um SKU só
            assert len({b.id for b in r.bins}) == len(r.bins) and all(len(b.contents) <= 1 for b in r.bins), seed
    assert used, used


def test_apply_some_takes_who_makes_room_and_nothing_else(db, world, monkeypatch):  # noqa: F811
    from services.pool_service import apply_pool, run_pool

    _limited(monkeypatch, 0)
    make, types = world
    seen = 0
    for seed in (1, 38, 74, 79, 96, 124):
        _bid, ids = make(db, seed, scarce=seed % 2 == 0)
        _crowd(db, ids, seed)
        prm = PoolParams(allowed_types=types, fill_limit=0.45, short_rearrange=True)
        results = run_pool(db, ids, prm, "stock")[0]
        plans = {p.sku: p for r in results for p in r.plans}
        for sku, names in ((p.sku, x["skus"]) for p in plans.values() for x in p.rescue if x["kind"] == "room"):
            before = _state(db, ids)
            try:
                applied = apply_pool(db, ids, prm, "stock", {sku}, results=results)[2]
            except ValueError:
                break  # o SKU depende de outro com falta: recusado, nada gravado
            for b, _q in plans[sku].allocations:  # quem está hoje nas bins que ele usa vai junto
                assert set(b.orig) & set(names) <= applied
            assert sku in applied
            after = _state(db, ids)
            def rest(st) -> list:  # sem o nº da bin: a que sai do endereço muda a numeração das outras
                return sorted((k[0], k[1].split(" #")[0], s, q) for k, v in st.items() for s, q in v.items() if s not in applied and q > 1e-6)  # noqa: B023

            tot = lambda st: {s: sum(v.get(s, 0) for v in st.values()) for s in plans}  # noqa: B023,E731
            assert tot(before) == pytest.approx(tot(after)) and rest(before) == rest(after)
            assert not [k for k, v in after.items() if k[1] == "fora de bin" and sku in v]
            seen += 1
            break
    assert seen


def test_an_address_without_bins_is_used_and_saved(client, db):
    from decimal import Decimal

    from models import BinContent, BinType, Branch, LevelCapacity, LocationBin, Product, ShelfLevel, StockItem, StorageLocation
    from services.pool_service import apply_pool, run_pool

    br = Branch(code="MKR", name="Abrir")
    bt = BinType(code="MKR-B", name="B", height=Decimal(10), width=Decimal(10), length=Decimal(10))
    p = Product(sku="MKR-1", name="Peça", height=Decimal(1), width=Decimal(10), length=Decimal(10), weight=Decimal("0.1"))
    db.add_all([br, bt, p])
    db.flush()
    locs = [StorageLocation(branch_id=br.id, aisle="K", bay=f"0{i}", level="1", position="1", compartment="", address=f"K-0{i}-1-1")
            for i in (1, 2)]
    levels = [ShelfLevel(branch_id=br.id, aisle="K", bay=f"0{i}", level="1") for i in (1, 2)]
    db.add_all(locs + levels)
    db.flush()
    db.add_all([LevelCapacity(shelf_level_id=lv.id, bin_type_id=bt.id, max_bins=c) for lv, c in zip(levels, (1, 5))])
    db.add_all([LocationBin(location_id=locs[0].id, bin_type_id=bt.id, quantity=1),
                StockItem(product_id=p.id, location_id=locs[0].id, quantity=Decimal(35)),
                BinContent(location_id=locs[0].id, bin_type_id=bt.id, seq=1, product_id=p.id, quantity=Decimal(10), presumed=False)])
    db.commit()
    ids = [x.id for x in locs]
    prm = PoolParams(allowed_types={bt.id}, fill_limit=1.0, short_add=True, short_rearrange=True)
    results = run_pool(db, ids, prm, "stock")[0]
    plan, = [x for r in results for x in r.plans]
    assert plan.planned == {ids[1]: 35} and not plan.shortage
    apply_pool(db, ids, prm, "stock", results=results)
    assert _state(db, ids) == {("K-02-1-1", "MKR-B #1"): {"MKR-1": 10.0}, ("K-02-1-1", "MKR-B #2"): {"MKR-1": 10.0},
                               ("K-02-1-1", "MKR-B #3"): {"MKR-1": 10.0}, ("K-02-1-1", "MKR-B #4"): {"MKR-1": 5.0}}
    page = client.get(f"/optimization/pool?branch_id={br.id}").text
    assert 'name="short_rearrange"' in page
