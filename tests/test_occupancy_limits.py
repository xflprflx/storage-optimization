"""Plano de ocupação: o max level é da filial inteira (o filtro só escolhe os SKUs) e nunca fica abaixo do saldo nem do min
level. Sem max válido, o conflito aparece na tela e nada é gravado."""
from decimal import Decimal as D
from html import unescape
from urllib.parse import unquote_plus

import pytest

from services.occupancy_plan import build
from tests.test_bug_sweep import site  # noqa: F401


def _policy(db, br, pid, mn=None, mx=None):
    from models import StockPolicy

    db.add(StockPolicy(branch_id=br.id, product_id=pid, min_level=mn, max_level=mx))
    db.commit()


def _levels(db, br):
    from models import StockPolicy

    db.expire_all()
    return {p.product_id: (p.min_level, p.max_level) for p in db.query(StockPolicy).filter_by(branch_id=br.id)}


def _row(db, br, ids, target=80, **kw):
    (r,) = build(db, br.id, ids, target, **kw)["rows"]
    return r


@pytest.mark.parametrize("extra,capacity", [(dict(content={(1, 1): {"A": 7}}, loose=[]), 16),  # em bin, em outro endereço
                                            (dict(content={}, loose=[(2, "A", 7)]), 16)])  # em outro endereço, com bin livre
def test_the_filter_does_not_hide_stock(db, site, extra, capacity):  # noqa: F811
    """3 un. no endereço filtrado e 7 fora dele: o max sugerido não pode ser os 8 que cabem só na bin do filtro."""
    br, bt, ls, ps = site(3, {(0, 1): {"A": 3}, **extra["content"]}, loose=extra["loose"])
    whole, part = _row(db, br, ls), _row(db, br, ls[:1])
    assert (part.stock, part.outside, whole.outside) == (10, 7, 0)
    assert part.new_max == whole.new_max == capacity and part.bins == whole.bins == 2


def test_the_filter_still_chooses_the_skus(db, site):  # noqa: F811
    br, bt, ls, ps = site(3, {(0, 1): {"A": 3}, (1, 1): {"A": 3, "B": 2}, (2, 1): {"C": 1}})
    plan = build(db, br.id, ls[:1], 80)
    assert [r.name for r in plan["rows"]] == ["A"]
    # a bin dividida com B conta a parte de A (3 de 5): 8 + 4
    assert plan["rows"][0].new_max == 12 == next(r for r in build(db, br.id, ls, 80)["rows"] if r.name == "A").new_max


def test_a_minimum_above_the_space_is_a_conflict(client, db, site):  # noqa: F811
    """Min 20 com espaço para 8: nada de max 8. A tela mostra o conflito, e nem "todos os SKUs" grava."""
    br, bt, ls, ps = site(2, {(0, 1): {"A": 3}, (1, 1): {"B": 3}})
    _policy(db, br, ps["A"], 20)
    q = {"branch_id": br.id, "run": "1", "target": "80", "only_increase": "1"}
    html = unescape(client.get("/optimization/occupancy", params=q).text)
    assert "Conflito: o min level (20 un.) passa do que cabe nas bins com 80% (8 un.)" in html
    assert f'name="ids" value="{ps["A"]}"' not in html and f'name="ids" value="{ps["B"]}"' in html
    for scope in ({"scope": "all"}, {"ids": [ps["A"]]}):
        r = client.post("/optimization/occupancy/apply", data={**{f"p_{k}": v for k, v in q.items()}, **scope},
                        follow_redirects=False)
        msg = unquote_plus(r.headers["location"])
        assert f"1 SKU(s) não foram gravados: o min level passa do que cabe nas bins ({br.code}-A)" in msg
        assert _levels(db, br)[ps["A"]] == (20, None)
    assert _levels(db, br)[ps["B"]] == (None, 8)


@pytest.mark.parametrize("only_increase", [True, False])
@pytest.mark.parametrize("cover", [None, 2])
def test_every_suggestion_is_a_valid_maximum(db, site, only_increase, cover):  # noqa: F811
    """Qualquer combinação de saldo, min e max: o sugerido cobre os dois, ou não há sugestão."""
    from models import PickHistory
    from services.occupancy_plan import apply

    cases = [(s, mn, mx) for s in (3, 14) for mn in (None, 5, 20) for mx in (None, 4, 30)]
    names = [f"S{i:02d}" for i in range(len(cases))]
    br, bt, ls, ps = site(len(cases), {(i, 1): {n: min(c[0], 10)} for i, (n, c) in enumerate(zip(names, cases))},
                          loose=[(i, n, 4) for i, (n, c) in enumerate(zip(names, cases)) if c[0] == 14])
    for n, (_s, mn, mx) in zip(names, cases):
        _policy(db, br, ps[n], mn, mx)
    db.add(PickHistory(branch_id=br.id, filename="h", data={
        "skus": {f"{br.code}-{n}": [1, 30] for n in names}, "dates": ["2026-01-01", "2026-01-30"]}))
    db.commit()
    try:
        before = _levels(db, br)
        plan = build(db, br.id, ls, 80, only_increase=only_increase, cover_days=cover)
        apply(db, br.id, plan["rows"])
        db.commit()
        now = _levels(db, br)
        seen = set()
        for n, (s, mn, mx) in zip(names, cases):
            r = next(r for r in plan["rows"] if r.name == n)
            seen.add(r.conflict)
            if r.conflict:
                assert r.new_max is None and now[ps[n]] == before[ps[n]] and "Conflito" in r.note
                assert mn == 20 and not (only_increase and mx == 30)
            else:
                assert now[ps[n]][1] == r.new_max >= max(s, mn or 0)
                assert ("o saldo (14 un.) passa" in r.note) == (r.new_max == 14)
        assert seen == {True, False}
        assert plan["summary"]["conflicts"] == sum(r.conflict for r in plan["rows"])
    finally:
        db.query(PickHistory).filter_by(branch_id=br.id).delete()
        db.commit()


def test_a_locked_material_shows_the_problem(db, site):  # noqa: F811
    from models import MaterialTypeRule, StockPolicy

    br, bt, ls, ps = site(1, {(0, 1): {"A": 9}})
    mt = MaterialTypeRule(name=f"{br.code}-OBS", allow_increase=False)
    db.add_all([mt, StockPolicy(branch_id=br.id, product_id=ps["A"], max_level=D(4), material_type=mt.name)])
    db.commit()
    try:
        r = _row(db, br, ls)
        assert r.new_max == 4 and r.blocked and "abaixo do saldo" in r.note
    finally:
        db.delete(mt)
        db.commit()
