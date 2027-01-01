"""Motor exato do Pool com a posição pela saída (caminhada, zona de ouro e tempo): services/pool_parts e or_engine."""
import copy
import itertools
import random
from collections import Counter

import pytest

import services.or_engine as oe
from services.bin_optimizer import BinSpec, ProductUnit, capacity
from services.pool_optimizer import PoolBin, PoolParams, SkuDemand, optimize_pool
from services.pool_parts import SlotCost, slot_priority
from services.slotting import Geo, classify_abc

T = {1: BinSpec(1, "P", 20, 15, 20), 2: BinSpec(2, "G", 40, 30, 30)}


def _case(n_loc, n_sku, seed=1, most=0.9):
    """Endereços em fila (1 m entre eles, um terço fora do ouro) e um SKU por endereço, em ordem sorteada."""
    r = random.Random(seed)
    geo, bins, demands, pop = {}, [], [], {}
    for l in range(1, n_loc + 1):
        gold = l % 3 != 0
        geo[l] = Geo(0, float(l), 0.0, gold, float(l), l + (0 if gold else 10))
        for s in range(2):
            bins.append(PoolBin(len(bins) + 1, l, f"A-{l:03d}", 1 + l % 2, s + 1, type_code="PG"[l % 2]))
    locs = r.sample(range(1, n_loc + 1), n_sku)
    base = PoolParams(fill_limit=1.0).as_params()
    for i, l in enumerate(locs):
        u = ProductUnit(f"S{i:03d}", 0, r.uniform(5, 9), r.uniform(5, 9), r.uniform(5, 9), 0.1)
        mine = [b for b in bins if b.location_id == l]
        q = max(1, int(sum(capacity(u, T[b.type_id], base) for b in mine) * r.uniform(0.2, most)))
        rest = q
        for b in mine:
            m = min(rest, capacity(u, T[b.type_id], base))
            if m:
                b.orig[u.sku] = m
                rest -= m
        demands.append(SkuDemand(u.sku, i, u, q, {l: q}, l))
        pop[u.sku] = float(r.randint(1, 100))
    return bins, demands, {"geo": geo, "pop": pop, "abc": classify_abc(pop), "aff": {}, "v": 1.0, "gold_s": 5.0}


def _run(case, engine, **kw):
    bins, demands, slotting = case
    prm = PoolParams(**{"objective": "min_walk", "engine": engine, "time_limit": 3.0, "fill_limit": 1.0, **kw})
    prm.slotting = slotting
    return optimize_pool(copy.deepcopy(bins), demands, T, prm), prm


def _check(res, demands, prm):
    """O plano cabe nas bins e respeita as restrições."""
    used = Counter()
    for p in res.plans:
        unit = next(d.unit for d in demands if d.sku == p.sku)
        assert sum(n for _b, n in p.allocations) + p.shortage == p.needed
        for b, n in p.allocations:
            used[b.id] += n / capacity(unit, T[b.type_id], prm.as_params())
        if not prm.allow_split:
            assert len({b.location_id for b, _n in p.allocations}) <= 1
        if prm.single_type:
            assert len({b.type_id for b, _n in p.allocations}) <= 1
        if prm.max_bins and not {b.id for b, _n in p.allocations} <= {b.id for b, _n in p.orig_bins}:
            # (o saldo que não teria lugar fica nas bins de hoje, mesmo acima do máximo)
            assert len({b.id for b, _n in p.allocations}) <= prm.max_bins
    assert all(v <= 1 + 1e-6 for v in used.values())
    if not prm.mix_skus:
        assert all(len(b.contents) <= 1 for b in res.bins)


def test_small_scope_reaches_the_best_possible_assignment():
    """5 endereços iguais e 4 SKUs: o valor é o da melhor das 120 distribuições, e o solver prova."""
    geo = {l: Geo(0, float(l), 0.0, None, float(l), float(l)) for l in range(1, 6)}
    bins = [PoolBin(l, l, f"A-{l}", 1, 1, type_code="P") for l in geo]
    unit = lambda s: ProductUnit(s, 0, 20, 15, 20, 0.1)  # noqa: E731 (uma unidade por bin)
    pop = {"A": 5.0, "B": 40.0, "C": 10.0, "D": 30.0}
    demands = [SkuDemand(s, i, unit(s), 1, {5 - i: 1}, 5 - i) for i, s in enumerate(pop)]
    slotting = {"geo": geo, "pop": pop, "abc": {}, "aff": {}, "v": 1.0, "gold_s": 5.0}
    res, _prm = _run((bins, demands, slotting), "or")
    at = {p.sku: p.allocations[0][0].location_id for p in res.plans}
    best = min(sum(pop[s] * l for s, l in zip(pop, ls)) for ls in itertools.permutations(geo, 4))
    assert sum(pop[s] * l for s, l in at.items()) == best
    assert res.solver["status"] == "optimal"


@pytest.mark.parametrize("kw", [{}, {"objective": "max_pick"}, {"objective": "min_time", "mix_skus": True},
                                {"allow_split": True, "max_bins": 2}, {"single_type": True}, {"max_bins": 1},
                                {"objective": "min_bins", "priority": ["walk"]}, {"objective": "min_moves"},
                                {"mix_skus": True, "allow_split": True}, {"objective": "min_cost"}], ids=str)
def test_never_worse_than_the_heuristic_and_valid(kw):
    case = _case(40, 28)
    h, prm = _run(case, "heuristic", **kw)
    e, prm = _run(case, "or", **kw)
    _check(e, case[1], prm)
    cost = SlotCost(case[2], [d.sku for d in case[1]])
    val = lambda r: {**oe._pool_metrics(r, T), **cost.metrics(r)}  # noqa: E731
    order = ["short", *slot_priority(prm, oe.priority_list(prm.objective, prm.priority))]
    a, b = val(e), val(h)
    assert tuple(a[c] for c in order) <= tuple(b[c] for c in order)
    if not kw:
        assert a["ease"] < b["ease"]  # as trocas que a heurística não vê


def test_large_scope_improves_by_parts(monkeypatch):
    """Acima do tamanho do modelo completo, só as partes: o resultado melhora e não diz que é o ótimo."""
    monkeypatch.setattr(oe, "FULL_MODEL_MAX", 0)
    case = _case(60, 45)
    h, _p = _run(case, "heuristic")
    e, prm = _run(case, "or")
    _check(e, case[1], prm)
    assert e.solver["status"] == "feasible" and e.solver["final"]["ease"] < e.solver["heuristic"]["ease"]
    assert not any(st["optimal"] for st in e.solver["stages"])


def test_parts_find_room_for_a_sku_the_heuristic_left_out(monkeypatch):
    """A (só cabe na bin grande) fica sem lugar quando B, mais procurado, pega a única grande: o exato troca os dois."""
    monkeypatch.setattr(oe, "FULL_MODEL_MAX", 0)
    geo = {1: Geo(0, 1.0, 0.0, None, 1.0, 1.0), 2: Geo(0, 9.0, 0.0, None, 9.0, 9.0)}
    bins = [PoolBin(1, 1, "A-1", 2, 1, type_code="G"), PoolBin(2, 2, "A-2", 1, 1, type_code="P")]
    demands = [SkuDemand("A", 1, ProductUnit("A", 0, 35, 25, 25, 1), 1, {}),
               SkuDemand("B", 2, ProductUnit("B", 0, 5, 5, 5, 1), 1, {})]
    slotting = {"geo": geo, "pop": {"A": 1.0, "B": 90.0}, "abc": {"A": "C", "B": "A"}, "aff": {}, "v": 1.0, "gold_s": 5.0}
    h, _p = _run((bins, demands, slotting), "heuristic")
    assert sum(p.shortage for p in h.plans) == 1
    e, _p = _run((bins, demands, slotting), "or")
    assert {p.sku: p.allocations[0][0].location_id for p in e.plans} == {"A": 1, "B": 2}


def test_order_of_the_criteria():
    o = lambda obj, prio=None: slot_priority(PoolParams(objective=obj, priority=prio), oe.priority_list(obj, prio))  # noqa: E731
    assert o("min_walk")[:3] == ["ease", "changes", "bins"]
    assert o("min_walk", ["walk", "volume"])[:3] == ["ease", "volume", "changes"]  # o próprio objetivo não se repete
    assert o("min_bins", ["time"])[:3] == ["bins", "time", "ease"]


def test_pool_page_runs_the_exact_engine(client, seeded):
    q = {"branch_id": seeded["b"], "run": "1", "bins_mode": "existing", "basis": "stock", "objective": "min_walk",
         "engine": "or", "time_limit": "3", "slot_aff": "1", "geometry": "1", "fill_limit": "85", "growth": "0", "slot_aisle_m": "3",
         "slot_bay_m": "1", "slot_golden_m": "5", "slot_metric": "lines"}
    r = client.get("/optimization/pool", params=q)
    assert r.status_code == 200 and "alert-danger" not in r.text
    card = r.text[r.text.index('data-tour="opt-solver"'):][:3000]
    assert "Posição pela saída (m por saída" in card and "motor heurístico" not in r.text
    # com a Heurística escolhida, nada do solver
    assert 'data-tour="opt-solver"' not in client.get("/optimization/pool", params={**q, "engine": "heuristic"}).text


def test_engine_comes_right_after_the_objective(client, seeded):
    t = client.get("/optimization/pool", params={"branch_id": seeded["b"]}).text
    at = [t.index(f'data-tour="{k}"') for k in ("opt-objective", "opt-engine", "opt-prio")]
    assert at == sorted(at) and 'id="sepWarn"' in t and 'id="affWarn"' in t
    t = client.get("/optimization", params={"branch_id": seeded["b"]}).text  # Por endereço não tem objetivos de separação
    assert 'data-tour="opt-engine"' in t and 'id="sepWarn" ' not in t


def test_mixed_bins_plan_uses_the_bins_the_model_counted():
    """SKUs misturados e menos bins: o plano montado não pode ocupar mais bins que o modelo (cada SKU ficava espalhado nas
    bins em que já estava)."""
    bins, demands, _slot = _case(30, 22, most=0.6)
    res, prm = _run((bins, demands, None), "or", objective="min_bins", mix_skus=True, allow_split=True)
    _check(res, demands, prm)
    want = next(s["value"] for s in res.solver["stages"] if s["criterion"] == "bins")
    assert res.solver["final"]["bins"] <= want + 1  # (+1: as frações podem não fechar em bins inteiras)
