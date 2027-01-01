"""Com "Permitir o mesmo SKU em mais de um endereço" desligado (e sem "Dividir o SKU entre endereços"), o plano nunca põe
um SKU num endereço a mais: quem não cabe inteiro num endereço fica onde está hoje."""
import pytest

from services.bin_optimizer import BinSpec, ProductUnit
from services.pool_optimizer import PoolBin, PoolParams, SkuDemand, optimize_pool
from tests.test_plan_replay import _clean, _replay, _state, world  # noqa: F401

pytestmark = pytest.mark.usefixtures("client")

T = {1: BinSpec(1, "G", 10, 10, 43), 2: BinSpec(2, "P", 10, 10, 10)}  # peças de 10 × 10 × 1 cm: 43 e 10 por bin


def _bin(i, loc, t=1, seq=1, **orig):
    return PoolBin(i, loc, f"B-0{loc}-01-01", t, seq, orig=dict(orig), type_code=T[t].code)


def _pool(bins, stock, default=None, **kw):
    dem = [SkuDemand(s, i, ProductUnit(s, 0, 10, 10, 1, 0.1), sum(cur.values()), dict(cur), (default or {}).get(s))
           for i, (s, cur) in enumerate(sorted(stock.items()), 1)]
    return optimize_pool(bins, dem, T, PoolParams(**{"fill_limit": 1.0, **kw}))


def _places(p) -> dict:
    """{endereço: unidades} do SKU depois do plano, em bin ou fora dela."""
    loc = {b.id: b.location_id for b, _q in [*p.orig_bins, *p.allocations]}
    out: dict = {}
    for i, q in p.physical_after.items():
        out[loc[i]] = out.get(loc[i], 0) + q
    for l, _b, q in p.left:
        out[l] = out.get(l, 0) + q
    return {l: q for l, q in out.items() if q > 1e-6}


@pytest.mark.parametrize("engine", ["heuristic", "or"])
@pytest.mark.parametrize("staging", [False, True])
def test_a_sku_that_fits_nowhere_stays_where_it_is(engine, staging):
    """81 un. em X, que comporta 10: antes, 43 iam para a bin maior de Y e o resto ficava em X."""
    r = _pool([_bin(1, 1, 2, A=81), _bin(2, 2)], {"A": {1: 81}}, engine=engine, time_limit=2.0, short_staging=staging)
    a, = r.plans
    assert _places(a) == {1: 81} and a.planned == {1: 10} and a.shortage == 71 and not a.moves
    assert a.staged == (71 if staging else 0) and r.shortage is not staging
    assert any("mais de um endereço não está permitido" in n and "A" in n for n in r.notes)


def test_the_options_that_allow_it_still_split():
    for kw in (dict(allow_split=True), dict(short_split=True)):
        a, = _pool([_bin(1, 1, A=81), _bin(2, 2)], {"A": {1: 81}}, **kw).plans
        assert set(a.planned) == {1, 2} and not a.shortage, kw


def test_empty_bins_of_the_same_address_take_what_is_left():
    a, = _pool([_bin(1, 1, A=81), _bin(2, 1, 2, 1), _bin(3, 1, 2, 2), _bin(4, 2)], {"A": {1: 81}}).plans
    assert _places(a) == {1: 81} and a.planned == {1: 63} and a.shortage == 18


def test_already_in_two_addresses_joins_in_the_one_that_holds_everything():
    """3 + 6 un., como o SKU do relato: a bin de um dos endereços comporta as 9, mesmo que o plano a quisesse para outro."""
    bins = [_bin(1, 1, 2, A=3), _bin(2, 2, 2, A=6), _bin(3, 3, 2, B=10), _bin(4, 4, 2, C=10)]
    r = _pool(bins, {"A": {1: 3, 2: 6}, "B": {3: 10}, "C": {4: 10}})
    for p in r.plans:
        assert len(_places(p)) == 1 and not p.shortage, p.sku


def test_already_in_two_addresses_never_gets_a_third():
    a, = _pool([_bin(1, 1, 2, A=10), _bin(2, 2, 2, A=10), _bin(3, 3, 2)], {"A": {1: 10, 2: 10}}).plans
    assert _places(a) == {1: 10, 2: 10} and not a.moves and not a.unplaced


@pytest.mark.parametrize("orphans", ["relocate", "leave"])
def test_focus_on_some_skus_follows_the_same_rule(orphans):
    """Foco em A, que tomaria a bin maior de Y (de B, fora do foco) sem caber inteiro nela: fica em X, e B não sai do lugar."""
    dem = {s: SkuDemand(s, i, ProductUnit(s, 0, 10, 10, 1, 0.1), q, {l: q}) for i, (s, l, q) in enumerate([("A", 1, 81), ("B", 2, 5)])}
    prm = PoolParams(fill_limit=1.0, bin_source="any", orphans=orphans)
    r = optimize_pool([_bin(1, 1, 2, A=81), _bin(2, 2, B=5)], [dem["A"]], T, prm, set(), [], [dem["B"]])
    for p in r.plans:
        assert _places(p) == p.current and not p.moves, p.sku
    assert not r.orphans and not r.displaced


VARIANTS = {
    "exato": dict(engine="or", time_limit=1.0, short_staging=True),
    "heuristica": dict(),
    "enchimento": dict(fill_limit=0.7, short_reuse=True, short_add=True, short_staging=True),
    "nivel maximo": dict(basis="max", short_fill=True, short_staging=True),
    "misturados": dict(mix_skus=True, short_staging=True),
    "minimo de movimentacoes": dict(objective="min_moves", short_staging=True),
    "limites por SKU": dict(max_bins=1, single_type=True, short_staging=True),
}


@pytest.mark.parametrize("name", VARIANTS)
def test_random_branches_never_gain_an_address(db, world, name):  # noqa: F811
    from services import fictitious
    from services.action_plan import build_pool_plan
    from services.pool_service import apply_pool, run_pool

    make, types = world
    kw = dict(VARIANTS[name])
    basis = kw.pop("basis", "stock")
    for seed in (3, 8, 11, 14, 20):
        bid, ids = make(db, seed, scarce=seed % 2 == 1, loose=seed % 3 == 2)
        prm = PoolParams(allowed_types=types, **{"fill_limit": 1.0, **kw})
        before = _state(db, ids)
        results, locs, specs, _n = run_pool(db, ids, prm, basis)
        for p in (p for r in results for p in r.plans):
            after = _places(p)
            assert sum(after.values()) == pytest.approx(sum(p.current.values())), (name, seed, p.sku)
            assert len(after) <= 1 or set(after) <= set(p.current), (name, seed, p.sku, p.current, after)
        for r in results:
            ids_ = [b.id for b in r.bins]
            assert len(ids_) == len(set(ids_)), (name, seed)
            for b in r.bins:
                held = {p.sku: sum(m for x, m in p.allocations if x is b) for p in r.plans if any(x is b for x, _m in p.allocations)}
                if b.extra:  # compartimento a mais: só o que já está nele e não achou outro lugar continua
                    assert set(held) <= set(b.orig)
                    held |= {p.sku: q for p in r.plans for _l, x, q in p.stays if x is b}
                assert held == b.contents, (name, seed, b.label)
                assert prm.mix_skus or len(held) <= 1, (name, seed, b.label)
        plan = build_pool_plan(results, locs, specs, [], [], False)
        got: dict = {}

        def go(mem, res):
            apply_pool(mem, ids, prm, basis, results=res, partial=True)  # noqa: B023
            got.update(_state(mem, ids))  # noqa: B023
            return {}

        fictitious.close(fictitious.create(db, bid, go, results).token)
        where = lambda st: {s: {a for (a, _b), v in _clean(st).items() if s in v} for v0 in _clean(st).values() for s in v0}  # noqa: E731
        was, now = where(before), where(got)
        for s, at in now.items():
            assert len(at) <= 1 or at <= was[s], (name, seed, s, was[s], at)
        if not prm.mix_skus:  # o passo a passo termina no que a cópia mostra
            forms = [op for r in results for op in r.reshape or []]
            gone = {(b.address, b.tag) for op in forms for b in op["removed"]}
            new = {c.id for op in forms for c in op["created"]}
            final, _back = _replay(plan, before, {(b.address, b.tag) for r in results for b in r.bins if b.id not in new} | gone)
            assert _clean(final) == _clean(got), (name, seed)
