"""Um compartimento (bin que é divisão de outra) por endereço: cadastro, mapa, importação, Pool e Por endereço."""
from decimal import Decimal

import pytest

from services.bin_optimizer import AddressIn, BinSpec, Params, ProductUnit, greedy_addresses

P = BinSpec(1, "P", 30, 40, 40)
H = BinSpec(2, "1/2 P", 30, 20, 40, front_w=20)


def _base(db, code, n_half, addresses=("A", "B")):
    """Filial com o tipo inteiro, a meia bin e um endereço por letra, cada um com `n_half` meias."""
    from models import BinType, Branch, LocationBin, StorageLocation

    br = Branch(code=code, name=code)
    par = BinType(code=f"{code}-P", name="Pai", height=Decimal(30), width=Decimal(40), length=Decimal(40))
    db.add_all([br, par])
    db.flush()
    half = BinType(code=f"{code}-H", name="Meia", height=Decimal(30), width=Decimal(20), length=Decimal(40), parent_id=par.id,
                   div_w=2, div_l=1, fraction_num=1, fraction_den=2, split_axis="grid", allow_split=True)
    db.add(half)
    db.flush()
    locs = []
    for c, n in zip(addresses, n_half):
        loc = StorageLocation(branch_id=br.id, aisle=code, bay="1", level="1", position="1", compartment=c,
                              address=f"{code}-1-1-1-{c}")
        db.add(loc)
        db.flush()
        if n:
            db.add(LocationBin(location_id=loc.id, bin_type_id=half.id, quantity=n))
        locs.append(loc)
    db.commit()
    return br, par, half, locs


def _stock(db, loc, *skus, qty=4):
    from models import Product, StockItem
    from services.bin_content_service import refresh_contents

    for s in skus:
        pr = Product(sku=s, name=s, height=Decimal(10), width=Decimal(10), length=Decimal(10))
        db.add(pr)
        db.flush()
        db.add(StockItem(product_id=pr.id, location_id=loc.id, quantity=Decimal(qty)))
    db.commit()
    refresh_contents(db, [loc.id], force=True)
    db.commit()


def _bins(db, loc):
    from models import LocationBin

    db.expire_all()
    return {lb.bin_type_id: lb.quantity for lb in db.query(LocationBin).filter_by(location_id=loc.id)}


@pytest.mark.parametrize("engine", ["heuristic", "or"])
@pytest.mark.parametrize("objective", ["min_bins", "min_moves", "min_loose"])
def test_pool_uses_one_compartment_per_address(db, engine, objective):
    from services.pool_optimizer import PoolParams
    from services.pool_service import run_pool

    code = f"RPA{engine[0]}{objective[4]}".upper()
    _br, _p, _h, locs = _base(db, code, (3, 1, 1), "ABC")
    _stock(db, locs[0], f"{code}-1", f"{code}-2", f"{code}-3")
    res = run_pool(db, [x.id for x in locs], PoolParams(objective=objective, fill_limit=1.0, engine=engine, time_limit=5))[0]
    at = [b.address for r in res for p in r.plans for b, _n in p.allocations]
    assert sorted(at) == [x.address for x in locs]  # cada SKU num endereço
    assert not any(p.shortage for r in res for p in r.plans)


def test_pool_leaves_what_has_no_room_and_counts_it(db):
    from services.pool_optimizer import PoolParams
    from services.pool_service import run_pool

    _br, _p, h, locs = _base(db, "RPB", (3, 1))
    _stock(db, locs[0], "RPB-1", "RPB-2", "RPB-3")
    res = run_pool(db, [x.id for x in locs], PoolParams(objective="min_bins", fill_limit=1.0))[0]
    plans = [p for r in res for p in r.plans]
    short = [p for p in plans if p.shortage]
    assert len(short) == 1 and [q for _l, _b, q in short[0].stays] == [4]  # sem outra bin: continua onde está
    assert res[0].bins_used_before == 3 and res[0].bins_used_after == 3
    assert res[0].by_type[h.id] == {"existing": 4, "needed": 3}


def test_pool_never_splits_a_parent_nor_adds_a_second_compartment(db):
    from models import LocationBin, ShelfLevel
    from services.pool_optimizer import PoolParams
    from services.pool_service import run_pool

    br, par, half, locs = _base(db, "RPC", (1,), "A")
    db.add(ShelfLevel(branch_id=br.id, aisle="RPC", bay="1", level="1", height_cm=Decimal(40), notes=""))
    db.commit()
    _stock(db, locs[0], "RPC-1", "RPC-2")
    on = dict(objective="min_bins", fill_limit=1.0, allow_split=True, short_split=True, short_add=True, short_reuse=True,
              short_rearrange=True)
    res = run_pool(db, [locs[0].id], PoolParams(allowed_types={half.id}, **on))[0]
    assert [b.type_id for b in res[0].bins] == [half.id] and not res[0].reshape
    assert sum(1 for p in res[0].plans if p.shortage) == 1
    db.query(LocationBin).filter_by(location_id=locs[0].id).update({"bin_type_id": par.id})
    db.commit()
    res = run_pool(db, [locs[0].id], PoolParams(objective="min_bins", fill_limit=1.0, allow_split=True))[0]
    assert not res[0].reshape  # dividir a bin pai daria dois compartimentos no mesmo endereço


@pytest.mark.parametrize("engine", ["heuristic", "or"])
def test_address_mode_gives_at_most_one_compartment(engine):
    a, b = ProductUnit("A", 4, 10, 10, 10), ProductUnit("B", 4, 10, 10, 10)
    addrs = [AddressIn(1, "X-A", {2: 2}, [a, b])]

    def run(fr):
        prm = Params(fill_limit=1.0, objective="min_volume", engine=engine, time_limit=5, fractions=fr)
        if engine == "or":
            from services.or_engine import solve_addresses

            return solve_addresses(addrs, {1: P, 2: H}, prm, None)[0][0]
        return greedy_addresses(addrs, {1: P, 2: H}, prm)[0]

    assert run(None).suggested == {2: 2}
    r = run({2})
    assert r.applicable and r.suggested == {1: 1, 2: 1}


def test_address_mode_with_many_skus_still_finds_whole_bins():
    items = [ProductUnit(f"S{i}", 4, 10, 10, 10) for i in range(12)]  # o corte de combinações deixa 1 ou 2 opções por SKU
    r = greedy_addresses([AddressIn(1, "X-A", {}, items)], {1: P, 2: H}, Params(fill_limit=1.0, fractions={2}))[0]
    assert r.suggested == {1: 11, 2: 1}


def test_form_bulk_and_map_refuse_a_second_compartment(client, db):
    from services.map_edit import adjust_bins, move_bins

    br, par, half, (a, b) = _base(db, "RPD", (1, 1))

    def save(loc, qty, t=half):
        return client.post(f"/locations/{loc.id}/edit", data={
            "branch_id": br.id, "aisle": "RPD", "bay": "1", "level": "1", "position": "1", "compartment": loc.compartment,
            "bin_type_id": [t.id], "bin_qty": [qty], "bin_level": [""]}, follow_redirects=False)
    r = save(a, 2)
    assert r.status_code == 422 and "RPD-1-1-1-A ficaria com 2" in r.text and _bins(db, a) == {half.id: 1}
    assert save(a, 3, par).status_code == 303 and _bins(db, a) == {par.id: 3}  # bin inteira pode repetir
    assert save(a, 1).status_code == 303
    client.post("/locations/bins", data={"ids": [a.id, b.id], "mode": "add", "bin_type_id": half.id, "bin_qty": 1})
    assert _bins(db, a) == _bins(db, b) == {half.id: 1}
    assert adjust_bins(db, a.id, half.id, "", 1)[1] == "danger"
    assert move_bins(db, a.id, half.id, "", b.id, "", 1)[1] == "danger"
    assert _bins(db, a) == _bins(db, b) == {half.id: 1}


def test_repeated_address_can_be_listed_kept_and_fixed(client, db):
    br, _p, half, (a, b) = _base(db, "RPE", (3, 1))
    form = {"branch_id": br.id, "aisle": "RPE", "bay": "1", "level": "1", "position": "1", "compartment": "A",
            "bin_type_id": [half.id], "bin_level": [""]}
    assert client.post(f"/locations/{a.id}/edit", data={**form, "bin_qty": [3]}, follow_redirects=False).status_code == 303
    assert client.post(f"/locations/{a.id}/edit", data={**form, "bin_qty": [4]}, follow_redirects=False).status_code == 422
    html = client.get(f"/locations?branch_id={br.id}&bin_type_id=repeated").text
    assert a.address in html and b.address not in html
    _stock(db, a, "RPE-1")
    q = f"branch_id={br.id}&run=1&engine=heuristic&bins_mode=existing&basis=stock&fill_limit=100&geometry=1&rotation=upright"
    for url in ("/optimization/pool?objective=min_bins&", "/optimization?objective=min_volume&"):
        html = client.get(url + q).text
        assert 'id="repeated"' in html and f"{a.address} (3)" in html
    client.post("/locations/bins", data={"ids": [a.id], "mode": "set", "bin_type_id": half.id, "bin_qty": 1})
    assert _bins(db, a) == {half.id: 1}
    assert 'id="repeated"' not in client.get("/optimization/pool?objective=min_bins&" + q).text


def test_import_and_batch_refuse_repeated_compartments(client, db, tmp_path):
    from models import StorageLocation
    from services.master_importer import MASTER_KINDS, MasterOptions
    from tests.test_structure_import import _map

    br, _p, half, (a, _b) = _base(db, "RPF", (3, 1))
    k = MASTER_KINDS["locations"]
    text = ("Filial;Endereco;Tipo de bin;Qtd bins\nRPF;RPF-1-1-1-A;RPF-H;3\nRPF;RPF-1-1-1-C;RPF-H;2\nRPF;RPF-1-1-1-D;RPF-H;1\n"
            "RPF;RPF-1-1-1-D;RPF-H;1\nRPF;RPF-1-1-2-A;RPF-P;2\n")
    p = tmp_path / "e.csv"
    p.write_text(text, encoding="utf-8")
    res = k["run"](db, p, _map(text.splitlines()[0], k["fields"]), MasterOptions())
    assert len(res.errors) == 2, res.errors  # a C com 2 e a 2ª linha da D
    got = {x.address: sum(_bins(db, x).values()) for x in db.query(StorageLocation).filter_by(branch_id=br.id).all()}
    assert got == {"RPF-1-1-1-A": 3, "RPF-1-1-1-B": 1, "RPF-1-1-1-D": 1, "RPF-1-1-2-A": 2}  # a A já estava repetida


from tests.test_plan_replay import world  # noqa: E402,F401

OPTIONS = {
    "simples": {},
    "alternativas": dict(short_fill=True, short_split=True, short_reuse=True, short_add=True, short_rearrange=True, short_staging=True),
    "reduzir excedente": dict(objective="min_loose", short_reuse=True, short_add=True),
}


@pytest.mark.parametrize("name", OPTIONS)
def test_random_branches_never_gain_a_second_compartment(db, world, name):  # noqa: F811
    """Filiais sorteadas, muitas já com endereços repetidos: nas duas otimizações, nenhum endereço passa a ter mais
    compartimentos do que um (ou do que já tinha), e no Pool nenhum SKU entra num segundo."""
    from services.bin_optimizer import _after
    from services.bin_repeats import count, fraction_ids
    from services.optimization_service import run
    from services.pool_optimizer import PoolParams
    from services.pool_service import run_pool

    make, types = world
    fr, repeated = fraction_ids(db), 0
    for seed in range(60, 72):
        _bid, ids = make(db, seed, scarce=seed % 2 == 1, loose=seed % 3 == 2)
        for basis in ("stock", "max"):
            for r in run_pool(db, ids, PoolParams(allowed_types=types, fill_limit=1.0, **OPTIONS[name]), basis)[0]:
                new = {c.id for op in r.reshape or [] for c in op["created"]}
                gone = [b for op in r.reshape or [] for b in op["removed"]]
                before, after, used = {}, {}, {}
                for b in [b for b in r.bins if b.id not in new] + gone:
                    before[b.location_id] = before.get(b.location_id, 0) + (b.type_id in fr)
                for b in r.bins:
                    after[b.location_id] = after.get(b.location_id, 0) + (b.type_id in fr)
                    if b.type_id in fr and set(b.contents) - set(b.orig):
                        assert not b.extra
                        used[b.location_id] = used.get(b.location_id, 0) + 1
                assert all(n <= max(1, before.get(l, 0)) for l, n in after.items()), (seed, basis)
                assert all(n == 1 for n in used.values()), (seed, basis)
                repeated += sum(1 for n in before.values() if n > 1)
        for r in run(db, ids, Params(allowed_types=types, fill_limit=1.0, limit_inventory=seed % 2 == 0))[0] if name == "simples" else ():
            n = count(_after(r), fr)
            assert n <= 1 or _after(r) == r.current, (seed, r.address)
    assert repeated
