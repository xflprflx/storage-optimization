"""O mesmo SKU em dois armazéns, completo num e com falta de bin no outro: "Aplicar só os completos" aplica o armazém
completo, não toca no outro e só bloqueia quem depende mesmo da bin que o SKU com falta teria de deixar."""
from html import unescape
from urllib.parse import unquote_plus

import pytest

from tests.plan_helper import finish
from tests.test_apply_stored import _form
from tests.test_bug_sweep import _now, site  # noqa: F401

ENGINES = ["heuristic", "or"]
# endereços 0 a 2 num armazém e 3 a 5 no outro. A: no lado bom, 6 un. em 2 bins viram 1; no lado com falta, 15 un. e uma bin.
GOOD, BAD = [((0, 1), 3), ((1, 1), 3)], [((3, 1), 10)]


@pytest.fixture()
def two(db, site):  # noqa: F811
    from models import LocationBin, StorageLocation, Warehouse

    made = []

    def make(flip: bool, extra=None, loose=(), bad_bins=1):
        """`flip`: o armazém com falta vem primeiro no plano."""
        side = (lambda l: (l + 3) % 6) if flip else (lambda l: l)
        content = {(side(l), n): {"A": q} for (l, n), q in GOOD + BAD}
        for (l, n), c in (extra or {}).items():
            content[(side(l), n)] = c
        br, bt, ls, ps = site(6, content, bins=0, loose=[(side(3), "A", 5), *((side(l), s, q) for l, s, q in loose)])
        ws = [Warehouse(code=f"{br.code}-{k}", name=k) for k in ("W1", "W2")]
        db.add_all(ws)
        db.flush()
        for i, l in enumerate(ls):
            db.get(StorageLocation, l).warehouse_id = ws[i // 3].id
        db.add_all([LocationBin(location_id=ls[side(l)], bin_type_id=bt.id, quantity=1) for l in (0, 1, 2)[: 3]])
        db.add_all([LocationBin(location_id=ls[side(3 + k)], bin_type_id=bt.id, quantity=1) for k in range(bad_bins)])
        db.commit()
        made.append(([w.id for w in ws], ls))
        return br, bt, ls, ps, side, ws[1 if not flip else 0].code

    yield make
    from models import StorageLocation as SL

    db.rollback()
    for wids, ls in made:
        db.query(SL).filter(SL.id.in_(ls)).update({"warehouse_id": None}, synchronize_session=False)
        db.query(Warehouse).filter(Warehouse.id.in_(wids)).delete(synchronize_session=False)
    db.commit()


def _prm(bt, engine):
    from services.pool_optimizer import PoolParams

    return PoolParams(fill_limit=1.0, allowed_types={bt.id}, engine=engine, time_limit=2.0, allow_split=True)


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("flip", [False, True])
@pytest.mark.parametrize("how", ["complete", "selected"])
def test_the_complete_warehouse_is_applied(db, two, engine, flip, how):
    from services import fictitious
    from services.pool_service import apply_pool, plan_key, run_pool

    br, bt, ls, ps, side, bad = two(flip)
    prm = _prm(bt, engine)
    res = run_pool(db, ls, prm, "stock")[0]
    plans = [p for r in res for p in r.plans]
    assert sorted(p.shortage for p in plans) == [0, 5] and len({plan_key(res, p) for p in plans}) == 2
    kw = (dict(complete_only=True) if how == "complete" else
          dict(only_skus={plan_key(res, p) for p in plans if not p.shortage}))
    before, seen = _now(db, ls, ps), {}

    def go(mem, r):
        apply_pool(mem, ls, prm, "stock", results=r, **kw)
        seen["now"] = _now(mem, ls, ps)
        return {}

    fictitious.close(fictitious.create(db, br.id, go, res).token)
    with pytest.raises(ValueError, match="incompleto"):  # o plano inteiro continua recusado
        apply_pool(db, ls, prm, "stock", results=res)
    db.rollback()
    assert _now(db, ls, ps) == before
    _n, _l, applied, left = apply_pool(db, ls, prm, "stock", results=res, **kw)
    sku = f"{br.code}-A"
    assert applied == {sku} and left == ({f"{sku} ({bad})": ("short", None)} if how == "complete" else {})
    st, bc = now = _now(db, ls, ps)
    assert now == seen["now"]
    mine = {side(l) for l in (0, 1, 2)}
    assert [q for (l, _s), q in st.items() if l in mine] == [6] == [sum(c.values()) for (l, _n), c in bc.items() if l in mine]
    for old, new in zip(before, now):  # o armazém com falta: saldo e bins intactos
        assert {k: v for k, v in old.items() if k[0] not in mine} == {k: v for k, v in new.items() if k[0] not in mine}


@pytest.mark.parametrize("flip", [False, True])
def test_only_a_real_dependency_blocks(db, two, flip):
    """B precisa da bin de A no armazém com falta: fica de fora com ele. B do outro armazém e o próprio A de lá, não."""
    from services.pool_optimizer import PoolBin, PoolResult, SkuPlan
    from services.pool_service import blocked_plans, pool_blocked

    x, y, z = (PoolBin(i, i, f"E{i}", 1, 1, orig=o) for i, o in ((1, {"A": 5}), (2, {"A": 5}), (3, {})))
    good = PoolResult([SkuPlan("A", 1, 5, 5, {1: 5}, allocations=[(z, 5)], orig_bins=[(x, 5)]),
                       SkuPlan("B", 2, 2, 2, {1: 2}, allocations=[(x, 2)])], [x, z], [], set())
    bad = PoolResult([SkuPlan("A", 1, 5, 5, {2: 5}, shortage=5, orig_bins=[(y, 5)]),
                      SkuPlan("B", 2, 2, 2, {2: 2}, allocations=[(y, 2)])], [y], [], set())
    res = [bad, good] if flip else [good, bad]
    assert {id(p) for p in bad.plans} == set(blocked_plans(res))
    assert pool_blocked(res) == ({"A", "B"}, {"A": ("short", None), "B": ("dep", "A")})


@pytest.mark.parametrize("flip", [False, True])
def test_the_screen_applies_and_names_the_warehouse(client, db, two, flip):
    br, bt, ls, ps, side, bad = two(flip)
    q = {"branch_id": br.id, "run": "1", "bins_mode": "existing", "objective": "min_bins", "engine": "heuristic",
         "geometry": "1", "rotation": "upright", "weight": "1", "fill_limit": "100", "growth": "0", "basis": "stock",
         "types": [bt.id], "split": "1"}
    html = client.get("/optimization/pool", params=q).text
    sku = f"{br.code}-A"
    assert f'value="{sku}@0"' in html and f'value="{sku}@1"' in html and f"armazém {bad}" in html
    r = client.post("/optimization/pool/apply", data={**_form(html, "/optimization/pool/apply"), "scope": "complete"}, follow_redirects=False)
    msg = unescape(unquote_plus(r.headers["location"]))
    finish(client, r)
    assert "Lista de passos criada: 1 SKU(s)" in msg and f"{sku} ({bad})" in msg, msg
    st, _bc = _now(db, ls, ps)
    assert sorted(st.values()) == [6, 15]
