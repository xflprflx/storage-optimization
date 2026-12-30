"""Saldo fracionado (2,5 un.): o plano, a filial fictícia e o Aplicar movem e guardam a quantidade exata, na heurística e no
CP-SAT; a fração ocupa espaço na bin e não é arredondada nem dividida em dízimas."""
import io
from decimal import Decimal as D

import pytest

from tests.test_bug_sweep import _now, site  # noqa: F401
from tests.test_plan_replay import STAGING, _clean, _replay, _state

ENGINES = ["heuristic", "or"]


def _prm(bt, engine, **kw):
    from services.pool_optimizer import PoolParams

    return PoolParams(**{**dict(fill_limit=1.0, allowed_types={bt.id}, engine=engine, time_limit=2.0), **kw})


def _run(db, br, bt, ls, prm):
    """Otimiza, confere passo a passo = filial fictícia = Aplicar, e devolve (plano de ação, resultado)."""
    from services import fictitious
    from services.action_plan import build_pool_plan
    from services.pool_service import apply_pool, run_pool

    res, locs, specs, _n = run_pool(db, ls, prm, "stock")
    plan = build_pool_plan(res, locs, specs, [], [], False)
    final = {}
    if not prm.mix_skus:  # o simulador dos passos só conhece bins de um SKU
        final, _back = _replay(plan, _state(db, ls), {(b.address, b.tag) for r in res for b in r.bins})
    assert not _clean({0: final.pop(STAGING, {})})
    seen = {}

    def go(mem, r):
        apply_pool(mem, ls, prm, "stock", results=r)
        seen.update(_state(mem, ls))
        return {}

    fictitious.close(fictitious.create(db, br.id, go, res).token)
    apply_pool(db, ls, prm, "stock", results=res)
    assert _clean(_state(db, ls)) == _clean(seen)
    assert prm.mix_skus or _clean(seen) == _clean(final)
    return plan, res


@pytest.mark.parametrize("engine", ENGINES)
def test_the_step_moves_the_exact_quantity(db, site, engine):  # noqa: F811
    """2,5 un. fora de bin vão para a única bin: o passo diz 2,5, e o saldo gravado continua 2,5."""
    from models import LocationBin

    br, bt, ls, ps = site(2, {}, bins=0, loose=[(0, "A", 2.5)])
    db.add(LocationBin(location_id=ls[1], bin_type_id=bt.id, quantity=1))
    db.commit()
    plan, _res = _run(db, br, bt, ls, _prm(bt, engine))
    move = [s for s in plan.steps if s.kind == "move"]
    assert [s.qty for s in move] == ["2,5"] and "2,5 un." in move[0].detail
    assert _now(db, ls, ps) == ({(1, "A"): 2.5}, {(1, 1): {"A": 2.5}})


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("objective", ["min_moves", "min_loose", "min_bins"])
def test_two_fractions_keep_every_unit_in_a_bin(db, site, engine, objective):  # noqa: F811
    """Duas bins com 1,5: nada sai das bins, nem por arredondamento."""
    br, bt, ls, ps = site(2, {(0, 1): {"A": 1.5}, (1, 1): {"A": 1.5}})
    _run(db, br, bt, ls, _prm(bt, engine, objective=objective, allow_split=True))
    st, bc = _now(db, ls, ps)
    assert sum(st.values()) == 3 == sum(q for c in bc.values() for q in c.values())
    if objective != "min_bins":
        assert bc == {(0, 1): {"A": 1.5}, (1, 1): {"A": 1.5}}


@pytest.mark.parametrize("engine", ENGINES)
def test_a_fraction_takes_room(db, site, engine):  # noqa: F811
    """10,5 un. não cabem numa bin de 10: vão para duas, sem passar do limite e sem dízimas."""
    br, bt, ls, ps = site(3, {}, loose=[(0, "A", 10.5)])
    _run(db, br, bt, ls, _prm(bt, engine, allow_split=True))
    st, bc = _now(db, ls, ps)
    qs = [q for c in bc.values() for q in c.values()]
    assert sum(st.values()) == 10.5 == sum(qs) and len(qs) == 2 and max(qs) <= 10
    assert all((q * 2).is_integer() for q in qs)


@pytest.mark.parametrize("engine", ENGINES)
def test_fractions_of_two_skus_share_a_bin(db, site, engine):  # noqa: F811
    """Com SKUs misturados, 4,5 + 5,5 enchem a bin de 10; 4,5 + 5,75 não cabem juntos."""
    for other, bins in ((5.5, 1), (5.75, 2)):
        br, bt, ls, ps = site(2, {}, loose=[(0, "A", 4.5), (1, "B", other)])
        _run(db, br, bt, ls, _prm(bt, engine, mix_skus=True))
        st, bc = _now(db, ls, ps)
        assert len(bc) == bins and all(sum(c.values()) <= 10 for c in bc.values())
        assert sum(st.values()) == 4.5 + other == sum(q for c in bc.values() for q in c.values())


def test_splitting_the_stock_keeps_units_whole():
    from services.bin_content_service import split_units, split_whole

    assert sorted(split_whole(D("2.5"), [1, 1])) == [D(1), D("1.5")]
    for total in ("0.3", "2.5", "7.1234", "100"):
        for w in ([1, 1, 1], [3, 1], [0.7, 0.1, 5]):
            for f in (split_whole, split_units):
                parts = f(D(total), w)
                assert sum(parts) == D(total) and min(parts) >= 0
                assert all(p == round(p, 4) for p in parts)


def test_exported_plan_shows_the_fraction(db, site):  # noqa: F811
    from openpyxl import load_workbook

    from services.action_plan import _fmt, build_pool_plan
    from services.plan_export import to_xlsx
    from services.pool_service import run_pool

    br, bt, ls, _ps = site(2, {(0, 1): {"A": 7}}, loose=[(1, "A", 2.5)])
    res, locs, specs, _n = run_pool(db, ls, _prm(bt, "heuristic"), "stock")
    data = to_xlsx(build_pool_plan(res, locs, specs, [], [], False))
    cells = [c for ws in load_workbook(io.BytesIO(data)) for r in
             ws.iter_rows(values_only=True) for c in r]
    assert "2,5" in cells and 2.5 in cells
    assert [_fmt(v) for v in (2.5, 3.0, D("1200.2500"), None)] == ["2,5", "3", "1.200,25", "—"]
