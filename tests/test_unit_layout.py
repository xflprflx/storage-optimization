"""Arranjo com orientações combinadas (services/unit_layout.py): sobras com peças giradas, catavento, camadas deitadas;
o otimizador e o arranjo das unidades dão o mesmo número; nenhum arranjo sobrepõe peças nem sai da bin."""
import itertools
import random

from services import unit_layout as U

E = 1e-6


def _valid(boxes, H, W, L):
    for x, y, z, dx, dy, dz in boxes:
        assert x >= -E and y >= -E and z >= -E and x + dx <= W + E and y + dy <= H + E and z + dz <= L + E
    for p, q in itertools.combinations(boxes, 2):
        apart = (p[0] + p[3] <= q[0] + E or q[0] + q[3] <= p[0] + E or p[1] + p[4] <= q[1] + E or q[1] + q[4] <= p[1] + E
                 or p[2] + p[5] <= q[2] + E or q[2] + q[5] <= p[2] + E)
        assert apart, (p, q)


def test_base_mixes_orientations():
    assert U.base_layout(50, 50, 20, 30)[0] == 4  # catavento (a grade dá 2)
    assert U.base_layout(120, 100, 40.5, 61)[0] == 3  # uma coluna girada na sobra (a grade dá 2)
    assert U.base_layout(120, 100, 40, 30)[0] == 10  # grade perfeita continua


def test_layers_lying_down_with_any_rotation():
    # bin 25 de altura, peça 8 × 10 × 15: em pé (8) cabem 3 camadas e sobra 1 cm; deitar uma camada ajuda
    assert U.capacity(25, 30, 40, (8, 10, 15), "any") > U.capacity(25, 30, 40, (8, 10, 15), "upright")
    lay = U.layout(25, 30, 40, (8, 10, 15), "any")
    assert lay["total"] == len(lay["boxes"])
    _valid(lay["boxes"], 25, 30, 40)


def test_random_layouts_are_valid_and_never_worse_than_the_grid():
    random.seed(7)
    for _i in range(60):
        H, W, L = random.choice([20, 30, 45]), random.choice([30, 40, 60]), random.choice([40, 50, 70])
        d = tuple(round(random.uniform(4, 25), 1) for _k in range(3))
        rot = random.choice(["upright", "any"])
        lay = U.layout(H, W, L, d, rot)
        _valid(lay["boxes"], H, W, L)
        assert lay["total"] == len(lay["boxes"]) == U.capacity(H, W, L, d, rot)
        orients = list(set(itertools.permutations(d))) if rot == "any" else [(d[0], d[1], d[2]), (d[0], d[2], d[1])]
        grid = max(int(H // a + E) * int(W // b + E) * int(L // c + E) for a, b, c in orients)
        assert lay["total"] >= grid


def test_optimizer_capacity_matches_the_arrangement():
    from services.bin_optimizer import BinSpec, Params, ProductUnit, capacity
    from services.packing import arrange

    b = BinSpec(1, "B", 30, 50, 50)
    p = ProductUnit("S", 0, 10, 20, 30, None)
    cap = capacity(p, b, Params(fill_limit=1.0))
    assert cap == 12  # 4 por camada (catavento) × 3 camadas
    arr = arrange("B", (30, 50, 50), [("S", 99, (10, 20, 30))])
    it = arr.items[0]
    assert it.per_bin == cap and it.placed == cap and it.overflow == 99 - cap and it.mixed
    assert "orientações combinadas" in it.text
    _valid(it.boxes, 30, 50, 50)


def test_tiny_pieces_stay_fast_and_draw_only_what_is_asked():
    import time

    from services.packing import arrange

    t = time.time()
    it = arrange("B", (25, 30, 40), [("S", 40, (0.05, 0.06, 0.07))], rotation="any").items[0]
    assert it.per_bin > 1_000_000 and it.placed == len(it.boxes) == 40
    assert time.time() - t < 5


def test_open_top_overflow_uses_combined_layout():
    """Bin aberta em cima com mais unidades do que cabem na borda: a carga sobe usando a mesma base combinada
    (40 por camada em vez da grade 9 × 4 = 36), então precisa de menos camadas."""
    from services.packing import arrange

    a = arrange("G", (19.5, 29.5, 47.5), [("P", 303, (5, 10.3, 3.2))], "upright", open_top=True)
    it = a.items[0]
    assert it.mixed and it.overflow == 0 and len(it.boxes) == 303
    assert it.ny == 8 and a.load_h == 40.0
    _valid(it.boxes, 40.0, 29.5, 47.5)
