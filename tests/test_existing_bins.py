"""Otimização por endereço com "Bins existentes": cada bin física entra no plano uma vez só — com melhorias desfeitas,
bins cedidas por outros endereços (doadores), bins pai divididas em compartimentos e aplicação só de alguns endereços."""
import copy
import random
from collections import Counter
from decimal import Decimal as D

import pytest

from services.bin_family import over_families
from services.bin_optimizer import (AddressIn, BinSpec, Donor, LevelLedger, LevelSlot, Params, ProductUnit, _after,
                                    optimize, plan_with_donors)
from services.optimization_service import inventory_closure

TYPES = {1: BinSpec(1, "P", 10, 20, 30), 2: BinSpec(2, "M", 20, 30, 40), 3: BinSpec(3, "G", 30, 40, 60),
         4: BinSpec(4, "X", 40, 60, 80), 5: BinSpec(5, "G/2", 30, 19, 60, front_w=20)}  # 5 = metade da G
CAPS = {1: 12, 2: 8, 3: 6, 4: 4, 5: 12}
ENGINES = [("heuristic", range(400)), ("or", range(25))]


def _world(seed: int, engine: str):
    """De 3 a 9 endereços com bins, saldos, níveis e opções sorteados. (endereços, parâmetros, uso dos níveis)"""
    r = random.Random(seed)
    family, levels = r.random() < 0.5, r.random() < 0.5
    kinds = [t for t in TYPES if family or t != 5]
    n, slots, usage, out = r.randint(3, 9), {}, {}, []
    for i in range(1, n + 1):
        cur = {t: r.randint(1, 4) for t in r.sample(kinds, r.randint(0, 2))}
        items = []
        for j in range(r.randint(1, 2) if r.random() < 0.85 else 0):
            s = r.choice([3, 5, 8, 10, 15])
            items.append(ProductUnit(f"S{i}{j}", r.choice([1, 5, 20, 60, 150] if s > 5 else [5, 50, 400]), s, s, s, 0.01))
        own, placed, bay = None, {}, []
        if levels:
            own, bay = (i + 1) // 2, list(range(1, (n + 3) // 2))
            placed = {own: dict(cur)} if cur else {}
            slots.setdefault(own, LevelSlot(own, str(own), {t: CAPS[t] for t in kinds}))
            use = usage.setdefault(own, {})
            for t, k in cur.items():
                use[t] = use.get(t, 0) + k
        out.append(AddressIn(i, f"A-{i:02d}", cur, items, False, own, placed, bay))
    prm = Params(objective=r.choice(["min_volume", "min_bins"]), limit_inventory=True, engine=engine, time_limit=3.0,
                 fill_limit=r.choice([0.7, 0.85, 1.0]), mix_skus=r.random() < 0.4,
                 allow_other_levels=levels and r.random() < 0.5, clear_empty=r.random() < 0.3,
                 splits={5: (3, 2)} if family and r.random() < 0.8 else None,
                 bin_source=r.choice(["free", "any"]), orphans=r.choice(["relocate", "leave"]))
    return out, prm, LevelLedger(slots, usage) if levels else None


def _invented(results, cfgs, prm) -> list:
    """Tipos (ou famílias, em bins pai) em que o plano usa mais bins do que existem."""
    have, use = Counter(), Counter()
    for r, cfg in zip(results, cfgs):
        have.update(r.current or {})
        use.update(cfg)
    fam = set(prm.splits or {}) | {p for p, _k in (prm.splits or {}).values()}
    return ([(t, use[t], have[t]) for t in use if t not in fam and use[t] > have[t]]
            + over_families([r.current or {} for r in results], cfgs, prm.splits))


def _overfull(results, ledger) -> list:
    """Níveis que o plano deixa acima da capacidade (ou mais cheios do que já estavam acima dela)."""
    if ledger is None:
        return []
    new = copy.deepcopy(ledger)
    for r in results:
        if r.status == "liberar":
            new.commit(r.current_placement, r.placement or {})
        elif r.applicable and r.status != "ok" and r.placement is not None:
            new.commit(r.current_placement, r.placement)
    full = lambda led, k: sum(n / CAPS[t] for t, n in led.usage.get(k, {}).items() if n > 0)  # noqa: E731
    return [k for k in ledger.slots if full(new, k) > max(1.0, full(ledger, k)) + 1e-6]


@pytest.mark.parametrize("engine,seeds", ENGINES)
@pytest.mark.parametrize("focus", [False, True])
def test_the_plan_never_uses_a_bin_twice(engine, seeds, focus):
    seen = Counter()
    for seed in seeds:
        world, prm, ledger = _world(seed, engine)
        if focus:  # só a primeira metade é otimizada; os outros endereços podem ceder bins
            mine = world[:max(1, len(world) // 2)]
            donors = [Donor(a, [(t, i + 1, {p.sku: float(i % 2) for p in a.items}) for t, n in a.current.items()
                                for i in range(n)]) for a in world[len(mine):] if a.current]
            res, _s, given, uncovered, _o, _e = plan_with_donors(mine, donors, TYPES, prm, copy.deepcopy(ledger))
            assert not uncovered, seed
            res = res + given
        else:
            res, _s = optimize(world, TYPES, prm, copy.deepcopy(ledger))
        seen.update(r.status for r in res)
        assert not _invented(res, [_after(r) for r in res], prm), seed
        assert not _overfull(res, ledger), seed
        for r0 in (r for r in res if r.applicable):  # aplicar só um endereço: vêm junto os que liberam as bins dele
            sel = inventory_closure(res, {r0.id}, prm.splits)
            cfgs = [_after(r) if r.id in sel else dict(r.current or {}) for r in res]
            assert r0.id in sel and not _invented(res, cfgs, prm), (seed, r0.id)
    assert seen["corrigir"] and seen["melhoria"] and seen["inviavel"]  # a amostra passa pelos caminhos da correção
    if focus:
        assert seen["realocar"] and seen["orfao"] and seen["liberar"]


def _branch(db, seed: int, tag: str):
    """Uma filial gravada com o mesmo sorteio, sem níveis cadastrados: endereços, bins e saldos."""
    from models import BinType, Branch, LocationBin, Product, StockItem, StorageLocation

    world, prm, _l = _world(seed, "heuristic")
    code = f"XB{seed}{tag}"
    br = Branch(code=code, name=code, unitization="off")
    db.add(br)
    types = {t: db.query(BinType).filter_by(code=f"XB-{t}").one_or_none() for t in TYPES}
    for t, b in TYPES.items():
        if types[t] is None:
            types[t] = BinType(code=f"XB-{t}", name=b.code, height=D(b.h), width=D(b.w), length=D(b.l))
            db.add(types[t])
    db.flush()
    ids = []
    for a in world:
        loc = StorageLocation(branch_id=br.id, aisle="X", bay="", level="", position=str(a.id), compartment="",
                              address=f"{code}-{a.id}")
        db.add(loc)
        db.flush()
        ids.append(loc.id)
        for t, n in a.current.items():
            db.add(LocationBin(location_id=loc.id, bin_type_id=types[t].id, quantity=n))
        for p in a.items:
            pr = Product(sku=f"{code}-{p.sku}", name=p.sku, height=D(p.h), width=D(p.w), length=D(p.l), weight=D("0.01"))
            db.add(pr)
            db.flush()
            db.add(StockItem(location_id=loc.id, product_id=pr.id, quantity=D(p.qty)))
    db.commit()
    return ids, prm, {t.id for t in types.values()}


def _total(db, ids) -> Counter:
    from models import LocationBin

    db.expire_all()
    out = Counter()
    for b in db.query(LocationBin).filter(LocationBin.location_id.in_(ids)):
        out[b.bin_type_id] += b.quantity
    return out


@pytest.mark.parametrize("engine", ["heuristic", "or"])
@pytest.mark.parametrize("how", ["all", "one", "focus"])
def test_applying_never_creates_a_bin(db, engine, how):
    """O estado gravado: depois de aplicar tudo, só um endereço ou o foco, nenhum tipo tem mais bins do que antes."""
    from services.optimization_service import apply, run

    changed = 0
    for seed in SEEDS_DB:
        ids, prm, allowed = _branch(db, seed, f"{how[0]}{engine[0]}")
        prm.engine, prm.allowed_types = engine, allowed
        before = _total(db, ids)
        mine, donors = (ids[:len(ids) // 2], ids[len(ids) // 2:]) if how == "focus" else (ids, None)
        res, _s, _t = run(db, mine, prm, donors)
        only = {next((r.id for r in res if r.applicable and r.status == "corrigir"), None)} if how == "one" else None
        changed += apply(db, mine, prm, only, donors, res)
        after = _total(db, ids)
        assert all(n <= before[t] for t, n in after.items()), (seed, before, after)
    assert changed


SEEDS_DB = (6, 16, 21, 33, 41, 57, 63, 78)
