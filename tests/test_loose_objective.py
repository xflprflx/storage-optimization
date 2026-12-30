"""Objetivo "Reduzir excedente" e o resumo "O que mudou por SKU": quem está bem guardado não se mexe, o que está fora de
bin entra, e o resumo diz quem reduziu, quem deu lugar e a quem."""
import random

import pytest

from services.bin_optimizer import BinSpec, ProductUnit
from services.plan_summary import grouped, sku_changes, table_rows
from services.pool_optimizer import PoolBin, PoolParams, SkuDemand, optimize_pool
from tests.test_make_room import ENGINES, T, _crowd, _run
from tests.test_partial_bins import _limited
from tests.test_plan_replay import STAGING, _clean, _replay, _state, world  # noqa: F401

pytestmark = pytest.mark.usefixtures("client")
LOCS = {i: (f"L{i}",) for i in range(20)}


def _by(r):
    return {c.sku: c for c in sku_changes([r], LOCS, T)}


@ENGINES
def test_only_who_has_surplus_is_touched(engine):
    """B passa do enchimento da rodada (50%) mas cabe na bin; A tem 10 un. fora de bin."""
    bins = [(1, {"A": 5}), (2, {"B": 9}), (3, {}), (3, {}), (3, {}), (3, {})]
    kw = dict(engine=engine, fill_limit=0.5, short_reuse=False, short_add=False)
    stock, levels = {"A": {1: 15}, "B": {2: 9}}, {1: ("1", 1), 2: ("2", 1), 3: ("3", 4)}
    r, p = _run(bins, stock, levels, objective="min_loose", **kw)
    assert not p["B"].moves and p["B"].planned == {2: 9} and not r.shortage and p["A"].unplaced == 0
    _r, q = _run(bins, stock, levels, objective="min_bins", **kw)
    assert q["B"].unplaced == 4  # os outros objetivos respeitam o enchimento e tiram parte de B da bin
    c = _by(r)
    assert "B" not in c and "loose_down" in c["A"].groups and (c["A"].loose_before, c["A"].loose_after) == (10, 0)


@ENGINES
def test_registered_beyond_what_fits_is_surplus(engine):
    """30 un. registradas numa bin de 10: 20 não têm lugar, mesmo constando na bin."""
    r, p = _run([(1, {"A": 30}), (2, {}), (2, {}), (2, {})], {"A": {1: 30}}, {1: ("1", 1), 2: ("2", 3)}, engine=engine,
                objective="min_loose")
    assert p["A"].planned == {2: 30}
    c = _by(r)["A"]
    assert (c.loose_before, c.loose_after) == (20, 0) and c.groups == ["loose_down", "grew", "moved"]


@ENGINES
def test_who_makes_room_is_named_with_whom(engine):
    bins = [(1, {"A": 40}), (2, {"B": 10}), (2, {"B": 10}), (2, {"B": 10}), (3, {}), (3, {}), (3, {})]
    r, p = _run(bins, {"A": {1: 40}, "B": {2: 30}}, {1: ("1", 4), 2: ("1", 4), 3: ("2", 3)}, engine=engine, objective="min_loose")
    assert p["A"].planned == {1: 40} and p["B"].planned == {3: 30}
    c = _by(r)
    assert list(c["B"].gave) == ["A"] and c["B"].only_for == ["A"] and len(c["B"].gave["A"]) == 3
    assert c["A"].took == ["B"] and c["A"].brought == 3 and c["A"].bins_after == 4
    assert [g[0] for g in grouped(list(c.values()))] == ["loose_down", "gave", "grew"]
    assert "moved" not in c["B"].groups and len(table_rows(list(c.values()))) == 2


def test_nobody_loose_means_no_move():
    r, p = _run([(1, {"A": 9}), (2, {"B": 3})], {"A": {1: 9}, "B": {2: 3}}, {1: ("1", 1), 2: ("2", 1)}, objective="min_loose",
                fill_limit=0.5)
    assert not r.moves and not r.shortage and not _by(r)


def test_shared_bin_and_two_addresses_stay():
    bins = [PoolBin(1, 1, "L1", 1, 1, orig={"A": 4, "B": 4}), PoolBin(2, 2, "L2", 1, 1, orig={"A": 5}), PoolBin(3, 3, "L3", 1, 1)]
    dem = [SkuDemand("A", 1, ProductUnit("A", 0, 10, 10, 1, 0.1), 9, {1: 4, 2: 5}),
           SkuDemand("B", 2, ProductUnit("B", 0, 10, 10, 1, 0.1), 4, {1: 4})]
    r = optimize_pool(bins, dem, {1: BinSpec(1, "G", 10, 10, 10)}, PoolParams(objective="min_loose", fill_limit=1.0))
    assert not r.moves and not r.shortage


def test_random_floors():
    """O excedente nunca aumenta, quem está bem guardado só sai para abrir espaço, e o resumo fecha com o plano."""
    fell = 0
    for seed in range(300):
        rnd = random.Random(seed)
        n = rnd.randint(3, 8)
        bins, stock, levels = [], {}, {}
        for l in range(1, n + 1):
            k = rnd.randint(1, 3)
            levels[l] = (str((l - 1) // 2), 0)
            left = q = rnd.choice([0, 0, 5, 9, 10, 18, 30, 45])
            for _i in range(k):
                m = min(left, rnd.choice([4, 9, 10, 14]))
                bins.append((l, {f"S{l}": m} if m else {}))
                left -= m
            if q:
                stock[f"S{l}"] = {l: q}
        if not stock:
            continue
        cap: dict = {}
        for l, _o in bins:
            cap[levels[l][0]] = cap.get(levels[l][0], 0) + 1
        levels = {l: (k, cap[k] + seed % 2) for l, (k, _c) in levels.items()}
        fill = rnd.choice([0.5, 0.85, 1.0])
        on = rnd.random() < 0.6
        r, p = _run(bins, stock, levels, objective="min_loose", fill_limit=fill, short_fill=rnd.random() < 0.5,
                    short_rearrange=on, short_reuse=on, short_add=on)
        c = _by(r)
        named = {s for x in p.values() for y in x.rescue if y["kind"] == "room" for s in y["skus"]}
        good = {s for s, cur in stock.items() if sum(o.get(s, 0) for _l, o in bins) == sum(cur.values())
                and all(o.get(s, 0) <= 10 for _l, o in bins)}
        for s in good:
            assert not p[s].shortage, (seed, s)
            if not on:
                assert not p[s].moves, (seed, s)
            elif p[s].moves:
                assert c[s].gave or s in named, (seed, s)
        before = sum(x.loose_before for x in c.values())
        after = sum(x.loose_after for x in c.values())
        assert after <= before + 1e-6, seed
        for s, x in c.items():
            assert abs(x.loose_after - p[s].unplaced - p[s].over_after) < 1e-6
            for t in x.gave:
                assert s in c[t].took, (seed, s, t)
            if s not in good:  # e nenhum SKU fica com mais fora de bin do que tinha
                assert x.loose_after <= x.loose_before + 1e-6, (seed, s)
        fell += after < before
    assert fell > 60


@pytest.mark.parametrize("kw", [{}, dict(short_fill=True, short_reuse=True, short_add=True, short_rearrange=True)])
def test_steps_match_what_is_saved(db, world, monkeypatch, kw):  # noqa: F811
    from services import fictitious
    from services.action_plan import build_pool_plan
    from services.plan_export import to_pdf, to_xlsx
    from services.pool_service import apply_pool, run_pool

    _limited(monkeypatch, 0)
    make, types = world
    groups = set()
    for seed in range(40, 58):
        bid, ids = make(db, seed, scarce=seed % 2 == 0, loose=seed % 3 != 1)
        _crowd(db, ids, seed)
        prm = PoolParams(allowed_types=types, fill_limit=(0.3, 0.45, 0.7)[seed % 3], objective="min_loose", **kw)
        results, locs, specs, _n = run_pool(db, ids, prm, "stock")
        plan = build_pool_plan(results, locs, specs, [], [], False)
        assert all(c.loose_after <= c.loose_before + 1e-6 for c in plan.changes), seed
        groups |= {g for c in plan.changes for g in c.groups}
        new = {c.id for r in results for op in r.reshape or [] for c in op["created"]}
        gone = {(b.address, b.tag) for r in results for op in r.reshape or [] for b in op["removed"] if b.id not in new}
        bins = {(b.address, b.tag) for r in results for b in r.bins if b.id not in new} | gone
        bins |= {(c.address, c.tag) for r in results for op in r.reshape or [] if op["kind"] in ("move", "add") for c in op["created"]}
        final, _back = _replay(plan, _state(db, ids), bins)
        got = {}

        def go(mem, res):
            apply_pool(mem, ids, prm, "stock", results=res, partial=True)  # noqa: B023
            got.update(_state(mem, ids))  # noqa: B023
            return {}

        fictitious.close(fictitious.create(db, bid, go, results).token)
        assert not _clean({0: final.pop(STAGING, {})}), seed
        assert _clean(final) == _clean(got), seed
        if seed < 43:
            assert to_xlsx(plan)[:2] == b"PK" and to_pdf(plan)[:4] == b"%PDF"
    assert "loose_down" in groups, groups
