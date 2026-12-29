"""O tempo limite vale para a rodada inteira do Pool, e a busca de bins para os SKUs sem bin (que roda depois do motor)
não cresce com SKUs × endereços × bins."""
import time

import services.or_engine as oe
from services.bin_optimizer import BinSpec, LevelLedger, LevelSlot, ProductUnit
from services.pool_optimizer import PoolBin, PoolParams, SkuDemand, greedy_pool, optimize_pool

T = {1: BinSpec(1, "PAI", 10, 20, 10), 2: BinSpec(2, "MEIA", 10, 10, 10)}


def _unit(sku):
    return ProductUnit(sku, 0, 5, 5, 5, 0.1)


def test_solver_runs_share_one_time_limit(monkeypatch):
    """Fracionar bins roda o solver de novo: a segunda vez usa só o que sobrou do limite."""
    now, limits = [1000.0], []

    class Clock:
        monotonic = staticmethod(lambda: now[0])

    def solver(bins, demands, types, prm, reserved=None, no_dims=None):
        limits.append(prm.time_limit)
        now[0] += prm.time_limit  # gasta tudo o que recebeu
        return greedy_pool(bins, demands, types, prm, reserved, no_dims)

    monkeypatch.setattr("services.pool_optimizer.time", Clock)
    monkeypatch.setattr(oe, "solve_pool", solver)
    bins = [PoolBin(i, i, f"A-{i}", 1, 1, type_code="PAI") for i in (1, 2)]
    demands = [SkuDemand(s, i, _unit(s), 4, {}) for i, s in enumerate("ABC")]
    prm = PoolParams(engine="or", time_limit=15.0, fill_limit=1.0, splits={2: (1, 2)})
    res = optimize_pool(bins, demands, T, prm)
    assert [op["kind"] for op in res.reshape] == ["split"] and not res.shortage
    assert len(limits) == 2 and sum(limits) <= 15.0
    assert prm.time_limit == 15.0  # o limite escolhido pelo usuário não muda

    limits.clear()
    prm.time_limit = None  # "Sem limite de tempo" continua sem limite
    monkeypatch.setattr(oe, "solve_pool", lambda b, d, t, p, r=None, n=None: (limits.append(p.time_limit),
                                                                              greedy_pool(b, d, t, p, r, n))[1])
    optimize_pool([PoolBin(i, i, f"A-{i}", 1, 1, type_code="PAI") for i in (1, 2)], demands, T, prm)
    assert limits == [None, None]


def test_search_for_more_bins_scales():
    """600 endereços cheios de níveis sem espaço e 150 SKUs sem bin: antes levava minutos."""
    types = {t: BinSpec(t, f"T{t}", 10, 10 * t, 10) for t in range(1, 5)}
    bins, slot, slots, usage = [], {}, {}, {}
    for l in range(1, 601):
        t, k = l % 4 + 1, (1, 1, "A", str(l // 5), str(l % 5))
        slot[l] = k
        slots[k] = LevelSlot(k, str(l), {x: 6 for x in types}, 30.0)
        usage[k] = {t: 6}
        bins += [PoolBin(l * 10 + i, l, f"A-{l:04d}", t, i + 1, type_code=f"T{t}") for i in range(6)]
    demands = [SkuDemand(f"S{i:03d}", i, _unit(f"S{i:03d}"), 5000, {}, i + 1) for i in range(150)]
    room = {"slot": slot, "ledger": LevelLedger(slots, usage), "addr": {b.location_id: b.address for b in bins}, "blocked": {}}
    t0 = time.monotonic()
    res = optimize_pool(bins, demands, types, PoolParams(fill_limit=1.0, short_fill=True, short_reuse=True,
                                                         short_staging=True, room=room))
    assert time.monotonic() - t0 < 20
    assert all(p.shortage == p.staged > 0 for p in res.plans)
