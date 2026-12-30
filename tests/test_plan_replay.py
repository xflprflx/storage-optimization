"""O plano de ação executado passo a passo, como o operador faria, chega ao mesmo resultado da filial fictícia (que grava
o plano pelo próprio Aplicar) e não tem retrabalho. As filiais são sorteadas com semente fixa."""
import copy
import random
import re
from decimal import Decimal

import pytest

LOOSE, STAGING = "fora de bin", ("ÁREA DE ESPERA", "")


@pytest.fixture(scope="module")
def world(client):
    """Tipos P (bin pai), H (meia P, pode fracionar), S e M; `make(seed)` cria uma filial de 12 endereços."""
    from database import SessionLocal
    from models import (BinContent, BinType, Branch, LocationBin, Product, StockItem, StockPolicy, StorageLocation)
    from services.bin_content_service import _caps

    with SessionLocal() as db:
        dims = lambda h, w, ln: dict(height=Decimal(h), width=Decimal(w), length=Decimal(ln))  # noqa: E731
        par = BinType(code="RPL-P", name="Pai", **dims(30, 40, 40))
        db.add(par)
        db.flush()
        half = BinType(code="RPL-H", name="Meia", parent_id=par.id, div_w=2, div_l=1, fraction_num=1, fraction_den=2,
                       split_axis="grid", allow_split=True, **dims(30, 20, 40))
        others = [BinType(code="RPL-S", name="Baixa", **dims(12, 20, 30)), BinType(code="RPL-M", name="Média", **dims(20, 30, 40))]
        db.add_all([half, *others])
        db.commit()
        types = [par.id, half.id, others[0].id, others[1].id]
    made = {"branches": [], "products": [], "locs": []}

    def make(db, seed: int, scarce: bool = False, loose: bool = False):
        r = random.Random(seed)
        code = f"RPL{len(made['branches'])}"
        br = Branch(code=code, name="Plano")
        prods = [Product(sku=f"{code}-{i:02d}", name="Peça", weight=Decimal("0.1"), **dims(*r.choice(
            [(5, 5, 5), (8, 8, 10), (10, 10, 10), (14, 18, 18), (25, 30, 30)]))) for i in range(r.randint(10, 16))]
        db.add_all([br, *prods])
        db.flush()
        locs = [StorageLocation(branch_id=br.id, aisle="R", bay=f"0{i // 4 + 1}", level=str(i % 4 + 1), position="1",
                                compartment="", address=f"R-0{i // 4 + 1}-{i % 4 + 1}-1") for i in range(8 if scarce else 12)]
        db.add_all(locs)
        db.flush()
        free = []
        for loc in locs:
            for t in ([types[0]] + ([types[1]] if r.random() < .3 else []) if scarce else r.sample(types, r.randint(1, 2))):
                n = r.choice([2, 4]) if t == types[1] else r.randint(1, 3)
                db.add(LocationBin(location_id=loc.id, bin_type_id=t, quantity=n))
                free += [(loc.id, t, s) for s in range(1, n + 1)]
        r.shuffle(free)
        stock: dict = {}
        for p in prods:
            for _x in range(r.choice([1, 1, 1, 2, 2, 3])):
                at = next((x for x in free if _caps(p, db.get(BinType, x[1]))), None)
                if at is None:
                    break
                free.remove(at)
                q = r.randint(1, min(_caps(p, db.get(BinType, at[1])), 60))
                db.add(BinContent(location_id=at[0], bin_type_id=at[1], seq=at[2], product_id=p.id, quantity=Decimal(q),
                                  presumed=False))
                stock[(p.id, at[0])] = stock.get((p.id, at[0]), 0) + q
        home = {}
        for pid, lid in stock:
            home.setdefault(pid, lid)
        if loose:
            for pid in list(home)[::4]:
                stock[(pid, home[pid])] += 3  # fora de bin
        for (pid, lid), q in stock.items():
            db.add(StockItem(product_id=pid, location_id=lid, quantity=Decimal(q)))
        for pid, lid in home.items():
            db.add(StockPolicy(branch_id=br.id, product_id=pid, default_location_id=lid,
                               max_level=Decimal(int(stock[(pid, lid)] * r.choice([1, 1.5, 2])) + 1)))
        db.commit()
        made["branches"].append(br.id)
        made["products"] += [p.id for p in prods]
        made["locs"] += [x.id for x in locs]
        return br.id, [x.id for x in locs]

    yield make, set(types)
    with SessionLocal() as db:  # os tipos de bin são globais: sem a limpeza, outros testes passariam a escolhê-los
        gone = lambda model, col, ids: db.query(model).filter(col.in_(ids)).delete(synchronize_session=False)  # noqa: E731
        for model in (BinContent, StockItem, LocationBin):
            gone(model, model.location_id, made["locs"])
        gone(StockPolicy, StockPolicy.branch_id, made["branches"])
        gone(StorageLocation, StorageLocation.id, made["locs"])
        gone(Product, Product.id, made["products"])
        gone(BinType, BinType.id, [t for t in types if t != types[0]])
        gone(BinType, BinType.id, [types[0]])
        gone(Branch, Branch.id, made["branches"])
        db.commit()


def _state(db, ids) -> dict:
    """{(endereço, bin): {SKU: unidades}}, com o que está fora de bin em (endereço, "fora de bin")."""
    from models import BinContent, BinType, Product, StockItem, StorageLocation

    out: dict = {}
    held: dict = {}
    for a, code, seq, sku, q in db.query(StorageLocation.address, BinType.code, BinContent.seq, Product.sku, BinContent.quantity).filter(
            BinContent.location_id.in_(ids), StorageLocation.id == BinContent.location_id, BinType.id == BinContent.bin_type_id,
            Product.id == BinContent.product_id):
        out.setdefault((a, f"{code} #{seq}"), {})[sku] = float(q)
        held[(a, sku)] = held.get((a, sku), 0) + float(q)
    for a, sku, q in db.query(StorageLocation.address, Product.sku, StockItem.quantity).filter(
            StockItem.location_id.in_(ids), StorageLocation.id == StockItem.location_id, Product.id == StockItem.product_id):
        if float(q) - held.get((a, sku), 0) > 1e-6:
            out.setdefault((a, LOOSE), {})[sku] = float(q) - held.get((a, sku), 0)
    return out


def _clean(st: dict) -> dict:
    out = {k: {s: round(q, 3) for s, q in v.items() if q > 1e-6} for k, v in st.items()}
    return {k: v for k, v in out.items() if v}


def _replay(plan, st: dict, bins: set) -> tuple[dict, dict]:
    """Executa os passos do Pool a partir de `st`; falha se um passo não puder ser feito na hora dele. Retorna o estado
    final, com os nºs de bin de depois, e {SKU: vezes que passou pela espera e voltou}."""
    st, back = copy.deepcopy(st), {}
    at = lambda text: tuple(text.split(" · ", 1)) if " · " in text else STAGING  # noqa: E731
    names: dict = {}
    come: dict = {}  # {(endereço, tipo): bins trazidas ou novas ainda sem uso} (o passo não diz o nº delas)
    for s in plan.steps:
        if s.action in ("Trazer bin", "Acrescentar bin"):
            n, kind = re.match(r"(\d+)× (\S+)", s.qty).groups()
            old = [at(x) for x in s.where.split(", ")] if s.action == "Trazer bin" else []
            assert len(old) in (0, int(n)) and set(old) <= bins, s
            assert not [k for b in old for k, v in st.get(b, {}).items() if v > 1e-6], f"{s}: a bin levada não está vazia"
            bins = bins - set(old)
            to = ((s.to or s.where).split(" · ")[0], kind)
            come[to] = come.get(to, 0) + int(n)
        if s.action in ("Fracionar", "Juntar"):
            old, new = ([(s.where, t) for t in side.split(" + ")] for side in
                        re.search(r"\(([^()]* → [^()]*)\)$", s.detail).group(1).split(" → "))
            assert set(old) <= bins and not set(new) & bins, s
            inside = [{k: v for k, v in st.pop(b, {}).items() if v > 1e-6} for b in old]
            assert len({k for d in inside for k in d}) <= 1, f"{s}: ainda há itens {inside}"
            for d in inside:
                for k, v in d.items():
                    st.setdefault(new[0], {})[k] = st.get(new[0], {}).get(k, 0) + v
            bins = (bins - set(old)) | set(new)
        elif s.action == "Numeração":
            names.update({(s.where, a): (s.where, b) for a, b in re.findall(r"(\S+ #\d+) passa a ser (\S+ #\d+)", s.detail)})
        elif s.action in ("Mover", "Trocar de bin", "Guardar", "Para a espera", "Da espera", "Deixar fora de bin"):
            sku, n = re.search(r"un\. de (\S+)", s.detail).group(1), float(re.match(r"[\d,]+", s.qty).group(0).replace(",", "."))
            src, dst = at(s.where), at(s.to)
            if dst not in bins and come.get((dst[0], dst[1].split(" #")[0])):
                come[(dst[0], dst[1].split(" #")[0])] -= 1
                bins = bins | {dst}
            for b in (src, dst):
                assert b == STAGING or b[1] == LOOSE or b in bins, f"{s}: a bin não existe neste passo"
            assert st.get(src, {}).get(sku, 0) >= n - 1e-6, f"{s}: a origem não tem as unidades"
            assert dst == STAGING or dst[1] == LOOSE or not [k for k, v in st.get(dst, {}).items() if k != sku and v > 1e-6], f"{s}: destino ocupado"
            st[src][sku] -= n
            st.setdefault(dst, {})[sku] = st.get(dst, {}).get(sku, 0) + n
            back[sku] = back.get(sku, 0) + (s.action == "Da espera")
    st = {k: v for k, v in st.items() if any(q > 1e-6 for q in v.values())}  # o nº de uma bin que saiu pode ser o de outra
    return {names.get(k, k): v for k, v in st.items()}, back


POOL = {
    "exato": dict(engine="or", time_limit=1.0),
    "heuristica": dict(),
    "varios enderecos": dict(allow_split=True, objective="min_volume"),
    "nivel maximo": dict(basis="max", short_staging=True),
    "alternativas": dict(basis="max", short_fill=True, short_split=True, short_staging=True),
}


@pytest.mark.parametrize("name", POOL)
def test_pool_steps_lead_to_the_fictitious_branch(db, world, name):
    from services import fictitious
    from services.action_plan import build_pool_plan
    from services.pool_optimizer import PoolParams
    from services.pool_service import apply_pool, run_pool

    make, types = world
    kw = dict(POOL[name])
    basis = kw.pop("basis", "stock")
    for seed in range(6):
        bid, ids = make(db, seed, scarce=seed % 2 == 1, loose=seed % 3 == 2)
        prm = PoolParams(allowed_types=types, **kw)
        results, locs, specs, _n = run_pool(db, ids, prm, basis)
        plan = build_pool_plan(results, locs, specs, [], [], False)
        gone = {(b.address, b.tag) for r in results for op in r.reshape or [] for b in op["removed"]}
        new = {c.id for r in results for op in r.reshape or [] for c in op["created"]}
        bins = {(b.address, b.tag) for r in results for b in r.bins if b.id not in new} | gone
        final, _back = _replay(plan, _state(db, ids), bins)
        got = {}

        def go(mem, res):
            apply_pool(mem, ids, prm, basis, results=res, partial=True)  # noqa: B023
            got.update(_state(mem, ids))  # noqa: B023
            return {}

        fictitious.close(fictitious.create(db, bid, go, results).token)
        assert not _clean({0: final.pop(STAGING, {})}), (name, seed)  # tudo o que vai para a espera volta
        assert _clean(final) == _clean(got), (name, seed)
        for r in results:  # uma bin não muda de forma duas vezes
            assert not new & {b.id for op in r.reshape or [] for b in op["removed"]}, (name, seed)


def test_equal_bins_do_not_swap_contents():
    """Duas bins iguais no mesmo endereço: o item fica na que já o guarda."""
    from services.pool_optimizer import PoolBin, PoolResult, SkuPlan, keep_in_place

    a, b = PoolBin(1, 1, "A", 1, 1, orig={}), PoolBin(2, 1, "A", 1, 2, orig={"X": 4})
    a.contents, a.used = {"X": 4}, 0.5
    p = SkuPlan("X", 1, 4, 4, {1: 4}, allocations=[(a, 4)], orig_bins=[(b, 4)])
    assert p.moves
    keep_in_place(PoolResult([p], [a, b], [], set()))
    assert not p.moves and p.allocations == [(b, 4)] and b.contents == {"X": 4} and not a.contents


def test_sequence_opens_the_parent_after_the_compartments_are_empty():
    """Juntar para quem faltou bin: tirar o que está nos compartimentos, juntar e só então guardar na bin pai."""
    from services.action_plan import sequence_moves
    from services.pool_optimizer import Move, PoolBin

    h1, h2, p, far = (PoolBin(i, loc, ad, t, 1) for i, loc, ad, t in ((1, 1, "A", 2), (2, 1, "A", 2), (3, 1, "A", 1), (4, 2, "B", 2)))
    op = {"kind": "join", "address": "A", "removed": [h1, h2], "created": [p]}
    seq = sequence_moves([Move("BIG", 1, 1, 2, None, 1, p), Move("X", 2, 3, 1, h1, 2, far)], lambda i: {1: "A", 2: "B"}[i], joins=[op])
    assert [s["move"].sku if s["move"] else s["leg"] for s in seq] == ["X", "join", "BIG"]
    assert seq[2]["after"] == [2]


def test_address_plan_keeps_what_stays_and_matches_the_copy(db, world):
    from services import fictitious
    from services.bin_content_service import content_changes
    from services.bin_optimizer import Params
    from services.optimization_service import apply, run

    make, types = world
    for seed in range(4):
        bid, ids = make(db, 100 + seed)
        prm = Params(objective="min_volume", limit_inventory=True, allowed_types=types)
        results, _s, _t = run(db, ids, prm)
        act = {r.id: r for r in results if r.applicable and r.status not in ("liberar", "orfao")}
        own = {i: r.own_level if r.own_level is not None else "own" for i, r in act.items()}
        ch = content_changes(db, {i: (r.placement or {own[i]: dict(r.suggested or {})}, own[i]) for i, r in act.items()}, prm)
        before = _state(db, ids)
        got = {}

        def go(mem, res):
            apply(mem, ids, prm, results=res)  # noqa: B023
            got.update(_state(mem, ids))  # noqa: B023
            return {}

        fictitious.close(fictitious.create(db, bid, go, results).token)
        for i, c in ch.items():
            a = act[i].address
            bins = {t: dict(v) for (x, t), v in before.items() if x == a and t != LOOSE}
            for tag, sku, q in c["empty"]:
                bins[tag][sku] -= float(q)
            after = {new: bins.pop(old) for old, new in c["keep"]}
            assert not _clean(bins), (seed, a, bins)  # as que não ficam foram esvaziadas
            for tag, items in c["store"]:
                for sku, q in items:
                    after.setdefault(tag, {})[sku] = after.get(tag, {}).get(sku, 0) + float(q)
            assert _clean(after) == _clean({t: v for (x, t), v in got.items() if x == a}), (seed, a)


def test_only_the_difference_leaves_a_bin_that_stays():
    from services.bin_content_service import PhysBin, _bin_changes

    b = [PhysBin(1, 7, s) for s in (1, 2, 3)]
    before = {(7, 1): [(10, Decimal(5))], (7, 3): [(20, Decimal(8))]}
    empty, store, keep = _bin_changes(b, before, b[:2], {(7, 1): [(20, Decimal(8))], (7, 2): [(10, Decimal(3))]})
    assert empty == [(b[0], 10, Decimal(2))] and store == []
    assert keep == [(b[0], b[1]), (b[2], b[0])]  # ficam no lugar; só o nº muda
