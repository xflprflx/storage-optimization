"""O saldo que não coube no destino do SKU: continua na bin de hoje, se ninguém a ocupa no plano; senão, sai dela e fica no
próprio endereço, fora de bin. Os passos, o de-para e o que o Aplicar grava dizem a mesma coisa."""
import pytest

from services.action_plan import build_pool_plan
from services.bin_optimizer import BinSpec, ProductUnit
from services.pool_optimizer import PoolBin, PoolParams, SkuDemand, SkuPlan, rebuild_pool_result
from services.pool_rescue import leave_leftover

pytestmark = pytest.mark.usefixtures("client")

T = {1: BinSpec(1, "G", 10, 10, 43)}  # peças de 10 × 10 × 1 cm: 43 por bin
X, Y = 1, 2
LOCS = {X: ("B-01-01-05", 1, None), Y: ("B-02-01-05", 1, None)}


def _res(taken: bool, prm):
    """81 un. numa bin de X (acima dos 100%); o plano leva 43 para Y e deixa 38 sem bin. `taken`: outro SKU vai para X."""
    bx = PoolBin(1, X, LOCS[X][0], 1, 1, orig={"A": 81}, type_code="G")
    by = PoolBin(2, Y, LOCS[Y][0], 1, 1, contents={"A": 43}, used=1.0, orig={"B": 5} if taken else {}, type_code="G")
    u = lambda s: ProductUnit(s, 0, 10, 10, 1, 0.1)  # noqa: E731
    dem = [SkuDemand("A", 1, u("A"), 81, {X: 81})]
    plans = [SkuPlan("A", 1, 81, 81, {X: 81}, [(by, 43)], 38, orig_bins=[(bx, 81)], staged=38 if prm.short_staging else 0)]
    if taken:
        bx.contents, bx.used = {"B": 5}, 5 / 43
        dem.append(SkuDemand("B", 2, u("B"), 5, {Y: 5}))
        plans.append(SkuPlan("B", 2, 5, 5, {Y: 5}, [(bx, 5)], orig_bins=[(by, 5)]))
    return rebuild_pool_result([bx, by], dem, plans, T, prm, set(), []), dem


def _steps(res):
    return [(s.action, s.where, s.to, s.qty) for s in build_pool_plan([res], LOCS, T, [], [], False).steps]


def test_leftover_stays_in_todays_bin_when_nobody_takes_it():
    prm = PoolParams(fill_limit=1.0, short_staging=True)
    res, dem = _res(False, prm)
    res = leave_leftover(res, dem, T, prm, set(), [])
    a, = res.plans
    assert {b.location_id: m for b, m in a.allocations} == {X: 38, Y: 43}
    assert not a.shortage and not a.staged and not a.unplaced and [x["kind"] for x in a.rescue] == ["stay"]
    assert [s[1:] for s in _steps(res)] == [("B-01-01-05 · G #1", "B-02-01-05 · G #1", "43")]


def test_leftover_leaves_the_bin_that_another_sku_takes():
    prm = PoolParams(fill_limit=1.0, short_staging=True)
    res, dem = _res(True, prm)
    res = leave_leftover(res, dem, T, prm, set(), [])
    a = next(p for p in res.plans if p.sku == "A")
    assert a.staged == 38 and a.unplaced == 38
    first = _steps(res)[0]
    assert first == ("Deixar fora de bin", "B-01-01-05 · G #1", "B-01-01-05 · fora de bin", "38 un.")
    assert sum(s[0] == "Para a espera" for s in _steps(res)) == sum(s[0] == "Da espera" for s in _steps(res))


@pytest.mark.parametrize("kw,left", [(dict(), 38), (dict(allow_split=True), 0), (dict(allow_split=True, max_bins=1), 38),
                                     (dict(short_staging=True, fill_limit=0.5), 17)])
def test_leftover_respects_the_options_of_the_run(kw, left):
    prm = PoolParams(**{"fill_limit": 1.0, **kw})
    res, dem = _res(False, prm)
    assert leave_leftover(res, dem, T, prm, set(), []).plans[0].shortage == left
