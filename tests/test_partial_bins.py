"""Bins a mais quando não dá para resolver o SKU inteiro: o plano ainda traz ou acrescenta as que couberem no endereço em
que ele fica. No Raio-X, o que está fora de bin não conta na ocupação das bins e aparece num insight próprio."""
from decimal import Decimal

import pytest

from services.bin_optimizer import BinSpec, LevelLedger, LevelSlot, ProductUnit
from services.pool_optimizer import PoolBin, PoolParams, SkuDemand, optimize_pool
from tests.test_plan_replay import STAGING, _clean, _replay, _state, world  # noqa: F401

pytestmark = pytest.mark.usefixtures("client")

T = {1: BinSpec(1, "G", 10, 10, 10)}  # peças de 10 × 10 × 1 cm: 10 por bin
K1, K2 = (1, 1, "J", "03", "01"), (1, 1, "J", "04", "01")
BOTH = dict(short_reuse=True, short_add=True)


def _run(cap1, empty2=0, qty=62, **kw):
    """`qty` un. de A em 2 bins de X, cujo nível comporta `cap1` bins; Y tem `empty2` bins vazias e está cheio."""
    bins = [PoolBin(1, 1, "X", 1, 1, orig={"A": qty}, type_code="G"), PoolBin(2, 1, "X", 1, 2, type_code="G")]
    bins += [PoolBin(10 + i, 2, "Y", 1, i + 1, type_code="G") for i in range(empty2)]
    ledger = LevelLedger({K1: LevelSlot(K1, "J-03-01", {1: cap1}), K2: LevelSlot(K2, "J-04-01", {1: max(empty2, 1)})},
                         {K1: {1: 2}, K2: {1: empty2}})
    room = {"slot": {1: K1, 2: K2}, "ledger": ledger, "addr": {1: "X", 2: "Y"}, "blocked": {}}
    r = optimize_pool(bins, [SkuDemand("A", 1, ProductUnit("A", 0, 10, 10, 1, 0.1), qty, {1: qty})], T,
                      PoolParams(**{"fill_limit": 1.0, "room": room, **kw}))
    return r, r.plans[0], ledger


@pytest.mark.parametrize("staging", [False, True])
@pytest.mark.parametrize("empty2", [0, 4])
def test_adds_the_bins_that_fit(staging, empty2):
    r, a, ledger = _run(4, empty2, **BOTH, short_staging=staging)
    assert a.planned == {1: 40} and a.shortage == 22 and a.unplaced == 22 and a.staged == (22 if staging else 0)
    assert [op["kind"] for op in r.reshape] == ["move" if empty2 else "add"] * 2
    assert ledger.usage[K1][1] == 4  # o nível fica cheio, nunca além


def test_full_level_or_options_off_add_nothing():
    for r, a, _l in (_run(2, 4, **BOTH), _run(4), _run(4, short_reuse=True)):
        assert a.planned == {1: 20} and not r.reshape


def test_solves_everything_when_there_is_room():
    r, a, ledger = _run(12, 4, **BOTH)
    assert not a.shortage and ledger.usage[K1][1] <= 12 and not any(op.get("partial") for op in r.reshape)


def test_respects_the_limit_of_bins_per_sku():
    r, a, _l = _run(12, **BOTH, max_bins=3)
    assert a.planned == {1: 30} and len(r.reshape) == 1


def test_other_addresses_only_when_the_sku_may_be_split():
    r, a, _l = _run(2, 3, **BOTH, allow_split=True)
    assert set(a.planned) == {1, 2}
    r, a, _l = _run(2, 3, **BOTH)
    assert set(a.planned) == {1}


def _limited(monkeypatch, extra):
    """Os níveis da filial de teste comportam só `extra` bins a mais de cada tipo."""
    from services import pool_service

    real = pool_service.load_room

    def load(db, ids, types, bins):
        room = real(db, ids, types, bins)
        led = room["ledger"]
        for k, s in led.slots.items():
            n = sum(led.usage.get(k, {}).values()) + extra
            s.caps = {t: n for t in types}
            s.derived, s.blocked = set(), set()
        return room
    monkeypatch.setattr(pool_service, "load_room", load)


@pytest.mark.parametrize("kw", [BOTH, dict(BOTH, short_staging=True), dict(BOTH, allow_split=True), dict(short_reuse=True)])
def test_plan_steps_match_the_fictitious_branch(db, world, monkeypatch, kw):  # noqa: F811
    """Com espaço para poucas bins a mais: os passos do plano levam ao que é gravado, nenhum nível passa da capacidade e,
    sem permitir dividir, nenhum SKU ganha endereço."""
    from services import fictitious
    from services.action_plan import build_pool_plan
    from services.pool_service import apply_pool, run_pool

    _limited(monkeypatch, 1)
    make, types = world
    partial = 0
    for seed in range(12):
        bid, ids = make(db, seed, scarce=True, loose=seed % 3 == 2)
        prm = PoolParams(allowed_types=types, fill_limit=0.4, **kw)
        results, locs, specs, _n = run_pool(db, ids, prm, "stock")
        partial += sum(1 for r in results for op in r.reshape or [] if op.get("partial"))
        plan = build_pool_plan(results, locs, specs, [], [], False)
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
        joined = {c.id for r in results for op in r.reshape or [] if op["kind"] == "join" for c in op["created"]}
        assert not joined & {b.id for r in results for op in r.reshape or [] for b in op["removed"]}, seed
        led = prm.room["ledger"]
        assert not any(led.over(k) for k in led.slots), seed
        for p in (p for r in results for p in r.plans):
            if not kw.get("allow_split"):
                here = {l for l, q in p.current.items() if q > 0}
                assert len(set(p.planned)) <= 1 or set(p.planned) <= here, (seed, p.sku)
    if len(kw) > 1 and not kw.get("allow_split"):
        assert partial  # o cenário chega mesmo a pôr bins em parte


def test_a_bin_split_for_a_shortage_is_not_joined_again(db, world):  # noqa: F811
    """Antes, a bin fracionada numa volta e juntada na seguinte aparecia duas vezes no plano (a de hoje e a juntada)."""
    from services.pool_service import run_pool

    make, types = world
    for seed in (39, *range(20)):
        _bid, ids = make(db, seed, scarce=True)
        results, _l, specs, _n = run_pool(db, ids, PoolParams(allowed_types=types, fill_limit=0.3, max_bins=2), "stock")
        for r in results:
            ops = [op for op in r.reshape or [] if op["kind"] in ("split", "join")]
            size = {t: v.unit_volume_cm3 for t, v in specs.items()}
            grown = sum(sum(size[b.type_id] for b in op["created"]) - sum(size[b.type_id] for b in op["removed"]) for op in ops)
            assert sum(size[b.type_id] for b in r.bins) == pytest.approx(_volume(db, ids, size) + grown), seed


def _volume(db, ids, size) -> float:
    from models import LocationBin

    return sum(size[x.bin_type_id] * x.quantity for x in db.query(LocationBin).filter(LocationBin.location_id.in_(ids)))


def test_apply_complete_only_leaves_the_partial_bins_out(db, world, monkeypatch):  # noqa: F811
    from sqlalchemy import func, select

    from models import LocationBin
    from services.pool_service import apply_pool, pool_blocked, run_pool

    _limited(monkeypatch, 1)
    make, types = world
    seen = 0
    for seed in range(12):
        _bid, ids = make(db, seed, scarce=True)
        prm = PoolParams(allowed_types=types, fill_limit=0.4, **BOTH)
        results = run_pool(db, ids, prm, "stock")[0]
        ops = [op for r in results for op in r.reshape or []]
        good, _left = pool_blocked(results)
        stay = [op for op in ops if op.get("partial") and op["sku"] not in good]
        if not good or not stay or any(op["kind"] in ("join", "split") for op in ops):
            continue
        if any(op["sku"] not in good for op in ops if op not in stay):
            continue
        seen += 1
        before = _state(db, ids)
        count = lambda: dict(db.execute(select(LocationBin.location_id, func.sum(LocationBin.quantity))  # noqa: E731
                                        .where(LocationBin.location_id.in_(ids)).group_by(LocationBin.location_id)).all())
        n = count()
        applied = apply_pool(db, ids, prm, "stock", results=results, complete_only=True)[2]
        after = _state(db, ids)
        want = dict(n)
        for op in (op for op in ops if op not in stay):  # só as bins a mais de quem foi aplicado
            for bs, d in ((op["removed"], -1), (op["created"], 1)):
                for b in bs:
                    want[b.location_id] = want.get(b.location_id, 0) + d
        assert count() == {l: q for l, q in want.items() if q} and applied <= good
        only = lambda st: {k: {s: q for s, q in v.items() if s not in good} for k, v in st.items()}  # noqa: E731
        assert _clean(only(before)) == _clean(only(after)), seed
    assert seen


def test_insight_separates_what_is_outside_the_bins(client, db):
    from models import BinContent, BinType, Branch, LocationBin, Product, StockItem, StorageLocation
    from services.branch_insights import build

    br = Branch(code="FDB", name="Fora de bin")
    bt = BinType(code="FDB-B", name="B", height=Decimal(10), width=Decimal(10), length=Decimal(10))
    p = Product(sku="FDB-1", name="Peça", height=Decimal(1), width=Decimal(10), length=Decimal(10), weight=Decimal("0.1"))
    db.add_all([br, bt, p])
    db.flush()
    locs = [StorageLocation(branch_id=br.id, aisle="F", bay="01", level="1", position=str(i), compartment="",
                            address=f"F-01-1-{i}") for i in (1, 2)]
    db.add_all(locs)
    db.flush()
    for l, inside in zip(locs, (10, 25)):  # 25 un. nos dois: no 1º, 15 estão fora de bin; no 2º, a bin registra as 25
        db.add_all([LocationBin(location_id=l.id, bin_type_id=bt.id, quantity=1),
                    StockItem(product_id=p.id, location_id=l.id, quantity=Decimal(25)),
                    BinContent(location_id=l.id, bin_type_id=bt.id, seq=1, product_id=p.id, quantity=Decimal(inside), presumed=False)])
    db.commit()
    d = build(db, br.id)
    assert d["fill"]["loose_n"] == 1 and [x[:2] for x in d["fill"]["over"]] == [["F-01-1-2", 250.0]]
    row, = d["cases"]["loose"]["rows"]
    assert row[0].text == "F-01-1-1" and row[2:5] == [15.0, 25.0, 1.5]
    page = client.get(f"/insights?branch_id={br.id}").text
    assert "com saldo fora de bin" in page
    assert "F-01-1-1" in client.get(f"/insights/cases?kind=loose&branch_id={br.id}").text
