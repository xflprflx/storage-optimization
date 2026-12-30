"""O passo "Liberado: endereço fica vazio" e o aviso da tela só saem quando o endereço fica mesmo sem saldo: contam o que
está em bins, fora delas, fora do filtro e o que outro pool da mesma rodada leva para lá."""
import pytest

from tests.test_bug_sweep import _cold, _now, site  # noqa: F401

ENGINES = ["heuristic", "or"]


def _go(db, bt, ls, engine, focus=None):
    """(endereços que o plano diz ficar vazios, os que ficaram sem saldo depois de aplicar), pela ordem de criação."""
    from models import StockItem, StorageLocation
    from services.action_plan import build_pool_plan
    from services.pool_optimizer import PoolParams
    from services.pool_service import apply_pool, run_pool

    prm = PoolParams(fill_limit=1.0, allowed_types={bt.id}, engine=engine, time_limit=2.0)
    res, locs, specs, _n = run_pool(db, ls, prm, "stock", focus)
    at = {locs[l][0]: i for i, l in enumerate(ls)}
    says = {at[s.where] for s in build_pool_plan(res, locs, specs, [], [], False).steps if s.action == "Liberado"}
    had = {l for (l,) in db.query(StockItem.location_id).filter(StockItem.location_id.in_(ls), StockItem.quantity > 0)}
    apply_pool(db, ls, prm, "stock", None, focus, results=res)
    db.expire_all()
    has = {l for (l,) in db.query(StockItem.location_id).filter(StockItem.location_id.in_(ls), StockItem.quantity > 0)}
    assert db.query(StorageLocation).filter(StorageLocation.id.in_(ls)).count() == len(ls)
    return says, {ls.index(l) for l in had - has}


@pytest.mark.parametrize("engine", ENGINES)
def test_loose_stock_outside_the_filter_counts(db, site, engine):  # noqa: F811
    """A sai do endereço 0 (ou do 1); X, fora do filtro e fora de bin, continua nos dois."""
    br, bt, ls, ps = site(3, {(0, 1): {"A": 3}, (1, 1): {"A": 3}}, loose=[(0, "X", 4), (1, "X", 4)])
    says, freed = _go(db, bt, ls, engine, {ps["A"]})
    assert says == freed == set()


@pytest.mark.parametrize("engine", ENGINES)
def test_an_address_that_is_really_empty_is_reported(db, site, engine):  # noqa: F811
    br, bt, ls, ps = site(2, {(0, 1): {"A": 3}, (1, 1): {"A": 3}}, loose=[])
    says, freed = _go(db, bt, ls, engine)
    assert says == freed and len(says) == 1


@pytest.mark.parametrize("engine", ENGINES)
def test_an_address_that_receives_from_another_pool(db, site, engine):  # noqa: F811
    """O item comum sai da estante refrigerada e o refrigerado entra nela: o endereço não fica vazio."""
    br, bt, ls, ps = site(2, {(0, 1): {"F": 5}, (1, 1): {"A": 5}}, bins=2, cond="F")
    _cold(db, br, ["02"])
    says, freed = _go(db, bt, ls, engine)
    assert _now(db, ls, ps)[0] == {(0, "A"): 5, (1, "F"): 5}
    assert says == freed == set()


def test_the_screen_counts_the_same(client, db, site):  # noqa: F811
    br, bt, ls, ps = site(3, {(0, 1): {"A": 3}, (1, 1): {"A": 3}}, loose=[(0, "X", 4), (1, "X", 4)])
    q = {"branch_id": br.id, "run": "1", "bins_mode": "existing", "objective": "min_bins", "engine": "heuristic",
         "geometry": "1", "rotation": "upright", "weight": "1", "fill_limit": "100", "growth": "0", "basis": "stock",
         "types": [bt.id], "sku": f"{br.code}-A", "focus": "1"}
    html = client.get("/optimization/pool", params=q).text
    assert "Movimentações" in html and "ficam vazios" not in html


def test_a_donor_that_keeps_bins_is_not_emptied():
    """Por endereço: quem cede só parte das bins não aparece como "retirar todas as bins"."""
    from types import SimpleNamespace as NS

    from services.action_plan import build_address_plan
    from services.bin_optimizer import AddressResult, BinSpec, Metrics

    types = {1: BinSpec(1, "P", 10, 20, 30)}
    s = NS(bins_before=3, bins_after=2, volume_before=1, volume_after=1, width_before=1, width_after=1, fill_before=1,
           fill_after=1, splits=None, by_status={})
    for kept, action, qty in (({1: 2}, "Retirar", "1× P"), ({}, "Liberar", "3× P")):
        r = AddressResult(1, "A-01-1-1", "liberar", {1: 3}, Metrics(), suggested=kept, suggested_metrics=Metrics())
        step = build_address_plan([r], s, types, [], []).steps[0]
        assert (step.action, step.qty) == (action, qty)
