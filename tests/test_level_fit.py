"""O plano não leva para um nível uma bin que não cabe nele: bins trazidas e novas do Pool, compartimentos juntados e troca
de bins por endereço."""
from decimal import Decimal

import pytest

from services.bin_optimizer import BinSpec, LevelLedger, LevelSlot, ProductUnit, place_in_levels
from services.pool_optimizer import PoolBin, PoolParams, SkuDemand, optimize_pool

P, G = 1, 2
T = {P: BinSpec(P, "P", 10, 10, 10), G: BinSpec(G, "G", 30, 20, 20)}
LOW, H1, H2 = 201, 202, 203
ADDR = {LOW: "A-01-2-1", H1: "A-01-1-1", H2: "A-02-1-1"}
K_LOW, K_H1, K_H2 = (1, None, "A", "01", "2"), (1, None, "A", "01", "1"), (1, None, "A", "02", "1")


def _pool(low: LevelSlot, used_low=None, **prm):
    """X (120 un.) está no nível baixo e precisa de 2 G; há uma G vazia em cada um de dois outros endereços,
    cujos níveis estão cheios: o único lugar para juntá-las seria o nível baixo."""
    bins = [PoolBin(1, LOW, ADDR[LOW], P, 1, orig={"X": 120}, type_code="P"),
            PoolBin(2, H1, ADDR[H1], G, 1, type_code="G"), PoolBin(3, H2, ADDR[H2], G, 1, type_code="G")]
    dem = [SkuDemand("X", 1, ProductUnit("X", 0, 5, 5, 5, 0.1), 120, {LOW: 120})]
    slots = {K_LOW: low, K_H1: LevelSlot(K_H1, "A-01-1", {P: 3, G: 1}, 40.0),
             K_H2: LevelSlot(K_H2, "A-02-1", {P: 3, G: 1}, 40.0)}
    room = {"slot": {LOW: K_LOW, H1: K_H1, H2: K_H2}, "addr": ADDR,
            "ledger": LevelLedger(slots, {K_LOW: used_low or {P: 1}, K_H1: {G: 1}, K_H2: {G: 1}})}
    return optimize_pool(bins, dem, T, PoolParams(room=room, short_reuse=True, short_staging=True, **prm))


def _brought(res):
    return [(c.type_id, op["location_id"]) for op in res.reshape or [] for c in op["created"]]


@pytest.mark.parametrize("low", [
    LevelSlot(K_LOW, "A-01-2", None, 15.0, set(), {G}),  # vão de 15 cm, sem capacidade cadastrada
    LevelSlot(K_LOW, "A-01-2", {P: 6}, 15.0, set(), {G}),
    LevelSlot(K_LOW, "A-01-2", None, None),  # sem cadastro: a G é maior que tudo o que está no nível
    LevelSlot(K_LOW, "A-01-2", {P: 6, G: 3}, None, {G}),  # G só estimada pela largura
])
def test_pool_does_not_bring_a_bin_that_does_not_fit(low):
    res = _pool(low)
    assert not _brought(res) and res.plans[0].staged > 0


def test_pool_brings_the_bins_when_the_level_takes_them():
    assert (G, LOW) in _brought(_pool(LevelSlot(K_LOW, "A-01-2", {P: 6, G: 3}, 40.0)))
    # sem cadastro, mas já há uma G no nível: sabe-se que cabe
    assert (G, LOW) in _brought(_pool(LevelSlot(K_LOW, "A-01-2"), {P: 1, G: 1}))


def test_bin_without_capacity_takes_room_in_the_level():
    """3 G num nível que só tem capacidade para P (6 × 10 cm) ocupam a frente toda: nenhuma P a mais cabe."""
    low = LevelSlot(K_LOW, "A-01-2", {P: 6}, 15.0, set(), {G})
    assert (P, LOW) in _brought(_pool(low, short_add=True, allowed_types={P}))
    assert (P, LOW) not in _brought(_pool(low, {G: 3}, short_add=True, allowed_types={P}))


def test_compartments_are_not_joined_where_the_parent_does_not_fit():
    from services.pool_family import _fits

    grp = [PoolBin(1, LOW, ADDR[LOW], 9, 1)]
    prm = lambda s: PoolParams(room={"slot": {LOW: K_LOW}, "ledger": LevelLedger({K_LOW: s}, {})})  # noqa: E731
    assert not _fits(grp, G, prm(LevelSlot(K_LOW, "A-01-2", None, 15.0, set(), {G})))
    assert _fits(grp, G, prm(LevelSlot(K_LOW, "A-01-2"))) and _fits(grp, G, PoolParams())


def test_place_in_levels_skips_types_that_do_not_fit():
    low, high = ("low", None, None, 15.0, {G}), ("high", {G: 2}, 1.0, 40.0, set())
    assert place_in_levels({G: 2}, [low, high]) == ({"high": {G: 2}}, {})
    assert place_in_levels({G: 1}, [low]) == ({}, {G: 1})


@pytest.fixture()
def shelf(db):
    """Estante com estrutura: nível 1 com vão 45 e nível 2 com vão 12 (nem a LF-P, de 10 + 5 de folga, cabe pela conta),
    e um endereço sem estrutura com vão 15."""
    from models import (BayStructure, BinType, Branch, LevelCapacity, LocationBin, ShelfLevel, StorageLocation,
                        StructureKind, StructureType)
    from services.level_service import ensure_level
    from services.structure_service import apply_structure

    br = Branch(code="LF", name="Cabe no nível")
    kind = db.query(StructureKind).order_by(StructureKind.id).first()
    st = StructureType(code="LF-E", name="LF-E", kind=kind.name, kind_id=kind.id, width=Decimal(100), depth=Decimal(60),
                       height=Decimal(200), levels=2, level_height=Decimal(45))
    p = BinType(code="LF-P", name="P", height=Decimal(10), width=Decimal(10), length=Decimal(10))
    g = BinType(code="LF-G", name="G", height=Decimal(30), width=Decimal(20), length=Decimal(20))
    db.add_all([br, st, p, g])
    db.flush()
    locs = [StorageLocation(branch_id=br.id, aisle="C", bay=bay, level=lv, position="1", compartment="", address=f"C-{bay}-{lv}-1")
            for bay, lv in (("01", "1"), ("01", "2"), ("02", "1"))]
    db.add_all(locs)
    db.flush()
    db.add_all([LocationBin(location_id=loc.id, bin_type_id=p.id, quantity=1) for loc in locs])
    apply_structure(db, [(br.id, None, "C", "01")], st)
    ensure_level(db, (br.id, None, "C", "01", "2")).height_cm = Decimal(12)
    ensure_level(db, (br.id, None, "C", "02", "1")).height_cm = Decimal(15)
    db.commit()
    ids = [loc.id for loc in locs]
    yield br.id, ids, p.id, g.id
    db.rollback()
    lv = [i for (i,) in db.query(ShelfLevel.id).filter_by(branch_id=br.id)]
    tids = [i for (i,) in db.query(BinType.id).filter(BinType.code.like("LF-%"))]
    db.query(LocationBin).filter(LocationBin.location_id.in_(ids)).delete(synchronize_session=False)
    db.query(LevelCapacity).filter(LevelCapacity.shelf_level_id.in_(lv) | LevelCapacity.bin_type_id.in_(tids)).delete(
        synchronize_session=False)
    for m in (ShelfLevel, BayStructure, StorageLocation):
        db.query(m).filter_by(branch_id=br.id).delete()
    db.query(StructureType).filter_by(id=st.id).delete()
    db.query(BinType).filter(BinType.id.in_(tids)).delete(synchronize_session=False)
    db.query(Branch).filter_by(id=br.id).delete()
    db.commit()


def test_level_where_nothing_fits_is_not_an_unlimited_level(db, shelf):
    """Antes, o nível com estrutura em que nenhum tipo cabe virava "sem cadastro", e aceitava qualquer bin."""
    from services.optimization_service import load_addresses, load_types
    from services.pool_service import load_room

    bid, ids, p, g = shelf
    types = load_types(db)
    room = load_room(db, ids, types, [])
    _a, by_address = load_addresses(db, ids, types=types)
    for ledger in (room["ledger"], by_address):
        high, low, plain = (ledger.slots[(bid, None, "C", *k)] for k in (("01", "1"), ("01", "2"), ("02", "1")))
        assert high.caps[g] and high.caps[p] and not {p, g} & high.blocked
        assert {p, g} <= low.blocked and not low.caps
        assert g in plain.blocked and p not in plain.blocked and plain.caps is None  # vão de 15, sem estrutura
