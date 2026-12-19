"""
Arranjo de unidades iguais numa bin, com orientações combinadas.

Usado pela capacidade da otimização (`bin_optimizer._grid`) e pelo arranjo das unidades (`packing.arrange`), para os
dois darem sempre o mesmo número.

Base (2D, largura W × comprimento L, peça a × b, que pode girar no plano):
  1. grade simples nas duas orientações;
  2. blocos por faixas (guilhotina): uma faixa de peças numa orientação e o resto preenchido de novo, recursivamente
     (as sobras de uma grade ganham peças giradas);
  3. "catavento" (cinco blocos, não guilhotina): quatro blocos nos cantos, alternando a orientação, e um bloco no meio
     — o arranjo clássico de paletização, que a guilhotina não alcança.
Altura (3D): camadas; com rotação "qualquer", cada camada escolhe que medida fica na vertical, e a combinação de
camadas que mais guarda na altura da bin vence (ex.: camadas em pé e, no espaço que sobra em cima, uma deitada).

Eixos das caixas devolvidas (os de services/packing.py): x = largura, y = altura, z = comprimento.
"""
from __future__ import annotations

import math
from functools import lru_cache

EPS = 1e-6
GUILLOTINE_DEPTH = 3  # faixas encadeadas (faixa, faixa, grade)
SMALL = 400  # peças por camada a partir das quais as peças são miúdas: só grade + uma faixa (o ganho é pequeno)
FIVE_MAX = 14  # catavento: até quantas peças por lado (o custo cresce com a 4ª potência)
STACK_TRIES = 40  # camadas: quantas quantidades da opção de camada testar, a partir do máximo


def _f(v: float) -> int:
    return int(math.floor(v + EPS)) if v > 0 else 0


def _k(v: float) -> float:
    return round(float(v), 4)


# --------------------------------------------------------------------------- base (2D)
# plano: ("g", a, b) grade | ("v", k, a, b, resto) faixa de k colunas de largura a | ("h", k, a, b, resto) faixa de
# k fileiras de comprimento b | ("5", blocos) catavento: [(x, y, a, b, nx, ny), ...]

def _grid(W: float, L: float, a: float, b: float) -> int:
    return _f(W / a) * _f(L / b)


@lru_cache(maxsize=100_000)
def _guillotine(W: float, L: float, a: float, b: float, depth: int) -> tuple:
    """(quantidade, plano) da melhor composição em faixas."""
    best = max(((_grid(W, L, a, b), ("g", a, b)), (_grid(W, L, b, a), ("g", b, a))), key=lambda t: t[0])
    if depth <= 0 or W < min(a, b) - EPS or L < min(a, b) - EPS:
        return best
    for p, q in ((a, b), (b, a)):
        per_col = _f(L / q)
        if per_col:
            for k in range(1, _f(W / p)):  # k colunas (orientação p × q) encostadas à esquerda; o resto, de novo
                rest = _guillotine(_k(W - k * p), L, a, b, depth - 1)
                n = k * per_col + rest[0]
                if n > best[0]:
                    best = (n, ("v", k, p, q, rest[1]))
        per_row = _f(W / p)
        if per_row:
            for k in range(1, _f(L / q)):  # k fileiras na frente; o resto, de novo
                rest = _guillotine(W, _k(L - k * q), a, b, depth - 1)
                n = k * per_row + rest[0]
                if n > best[0]:
                    best = (n, ("h", k, p, q, rest[1]))
    return best


@lru_cache(maxsize=20_000)
def _five_block(W: float, L: float, a: float, b: float) -> tuple:
    """Catavento: B1 (embaixo à esquerda, a × b), B2 (embaixo à direita, girado), B3 (em cima à direita, a × b), B4 (em
    cima à esquerda, girado) e, no meio, a sobra em grade. (quantidade, plano)."""
    best = (0, None)
    for A, B in ((a, b), (b, a)):
        nW, nL = _f(W / A), _f(L / B)
        for i1 in range(1, nW + 1):
            w1 = i1 * A
            c2 = _f((W - w1) / B)  # colunas do B2 (girado)
            for j1 in range(1, nL + 1):
                h1 = j1 * B
                r4 = _f((L - h1) / A)  # fileiras do B4 (girado)
                for j2 in range(1 if c2 else 0, _f(L / A) + 1):
                    h2 = j2 * A
                    if h2 > h1 + EPS:  # catavento neste sentido: B1 mais alto que B2
                        continue
                    r3 = _f((L - h2) / B)
                    for i3 in range(1, nW + 1):
                        w3 = W - i3 * A
                        if w3 < w1 - EPS:  # B3 não pode invadir a coluna do B1
                            continue
                        c4 = _f(w3 / B)
                        if c4 * B > w1 + EPS and h1 < h2 - EPS:
                            continue
                        mid = max(_grid(w3 - w1, h1 - h2, A, B), _grid(w3 - w1, h1 - h2, B, A)) if w3 > w1 + EPS and h1 > h2 + EPS else 0
                        n = i1 * j1 + c2 * j2 + i3 * r3 + c4 * r4 + mid
                        if n > best[0]:
                            blocks = [(0.0, 0.0, A, B, i1, j1), (w1, 0.0, B, A, c2, j2), (w3, h2, A, B, i3, r3),
                                      (0.0, h1, B, A, c4, r4)]
                            if mid:
                                ma, mb = (A, B) if _grid(w3 - w1, h1 - h2, A, B) >= _grid(w3 - w1, h1 - h2, B, A) else (B, A)
                                blocks.append((w1, h2, ma, mb, _f((w3 - w1) / ma), _f((h1 - h2) / mb)))
                            best = (n, ("5", tuple(blocks)))
    return best


@lru_cache(maxsize=100_000)
def base_layout(W: float, L: float, a: float, b: float) -> tuple:
    """(quantidade, plano) da melhor base: grade, faixas ou catavento."""
    W, L, a, b = _k(W), _k(L), _k(a), _k(b)
    if a <= 0 or b <= 0 or W < min(a, b) - EPS or L < min(a, b) - EPS:
        return (0, ("g", a, b))
    simple = max(_grid(W, L, a, b), _grid(W, L, b, a))
    small = simple > SMALL
    best = _guillotine(W, L, a, b, 1 if small else GUILLOTINE_DEPTH)
    bound = _f(W * L / (a * b))
    if best[0] < bound and not small and max(_f(W / min(a, b)), _f(L / min(a, b))) <= FIVE_MAX:
        five = _five_block(W, L, a, b)
        if five[0] > best[0]:
            best = five
    return best


def _base(W: float, L: float, a: float, b: float, combine: bool = True) -> tuple:
    """Base da camada: a combinada (base_layout) ou, no modo padrão, a grade simples na melhor das duas orientações."""
    if combine:
        return base_layout(W, L, a, b)
    W, L, a, b = _k(W), _k(L), _k(a), _k(b)
    if a <= 0 or b <= 0:
        return (0, ("g", a, b))
    g1, g2 = _grid(W, L, a, b), _grid(W, L, b, a)
    return (g1, ("g", a, b)) if g1 >= g2 else (g2, ("g", b, a))


def base_rects(plan: tuple, x0: float = 0.0, y0: float = 0.0, W: float = 0.0, L: float = 0.0):
    """Retângulos (x, y, largura, comprimento) do plano, a partir de (x0, y0); W × L = a área do plano. Gerador: quem
    precisa de só uma parte (peças miúdas, milhares por camada) para de ler antes."""
    kind = plan[0]
    if kind == "g":
        _k_, a, b = plan
        for j in range(_f(L / b)):
            for i in range(_f(W / a)):
                yield (x0 + i * a, y0 + j * b, a, b)
    elif kind == "v":
        _k_, k, p, q, rest = plan
        for i in range(k):
            for j in range(_f(L / q)):
                yield (x0 + i * p, y0 + j * q, p, q)
        yield from base_rects(rest, x0 + k * p, y0, W - k * p, L)
    elif kind == "h":
        _k_, k, p, q, rest = plan
        for j in range(k):
            for i in range(_f(W / p)):
                yield (x0 + i * p, y0 + j * q, p, q)
        yield from base_rects(rest, x0, y0 + k * q, W, L - k * q)
    elif kind == "5":
        for bx, by, a, b, nx, ny in plan[1]:
            for j in range(ny):
                for i in range(nx):
                    yield (x0 + bx + i * a, y0 + by + j * b, a, b)


# --------------------------------------------------------------------------- altura (3D)
def _verticals(dims: tuple, rotation: str) -> list[tuple[float, float, float, int]]:
    """(medida na vertical, base a, base b, índice da medida vertical em (altura, largura, comprimento))."""
    h, w, ln = (_k(v) for v in dims)
    if rotation != "any":
        return [(h, w, ln, 0)]
    out, seen = [], set()
    for v, a, b, i in ((h, w, ln, 0), (w, h, ln, 1), (ln, h, w, 2)):
        key = (v, tuple(sorted((a, b))))
        if key not in seen:
            seen.add(key)
            out.append((v, a, b, i))
    return out


@lru_cache(maxsize=100_000)
def _stack(H: float, W: float, L: float, dims: tuple, rotation: str, combine: bool = True) -> tuple:
    """(quantidade, [(vertical, índice, quantas camadas)]) — a combinação de camadas que mais guarda na altura H.
    Modo padrão (`combine` falso): uma orientação só, em grade, na bin inteira."""
    opts = []
    for v, a, b, i in _verticals(dims, rotation):
        n = _base(W, L, a, b, combine)[0]
        if n and v <= H + EPS:
            opts.append((v, i, n))
    if not opts:
        return (0, ())
    if not combine:
        v, i, n = max(opts, key=lambda o: (_f(H / o[0]) * o[2], -o[1]))
        m = _f(H / v)
        return (m * n, ((v, i, m),))
    opts.sort(key=lambda o: (-o[2] / o[0], -o[2]))  # mais peças por cm de altura primeiro
    best = (0, ())

    def rec(k: int, room: float, total: int, used: tuple):
        nonlocal best
        if k == len(opts) - 1:
            v, i, n = opts[k]
            m = _f(room / v)
            cand = (total + m * n, used + (((v, i, m),) if m else ()))
            if cand[0] > best[0]:
                best = cand
            return
        v, i, n = opts[k]
        top = _f(room / v)
        # muitas camadas possíveis (peças miúdas): só as combinações perto do máximo da melhor opção, e nenhuma
        for m in sorted(set(range(top, max(top - STACK_TRIES, -1), -1)) | {0}, reverse=True):
            rec(k + 1, room - m * v, total + m * n, used + (((v, i, m),) if m else ()))

    rec(0, H, 0, ())
    return best


def _orients(plan: tuple, v: float) -> set:
    """Orientações (vertical, medida ao longo da largura) usadas no plano, sem gerar as peças."""
    if plan[0] == "g":
        return {(v, plan[1])}
    if plan[0] in ("v", "h"):
        return {(v, plan[2])} | _orients(plan[4], v)
    return {(v, blk[2]) for blk in plan[1] if blk[4] and blk[5]}


def height_for(want: int, W: float, L: float, dims: tuple, rotation: str = "upright", combine: bool = True) -> float | None:
    """Bin aberta em cima, sem limite: a menor altura de carga que guarda `want` peças (camadas da melhor base,
    com as orientações combinadas). None quando a peça não cabe na base em nenhuma orientação."""
    best = None
    for v, a, b, _i in _verticals(tuple(_k(x) for x in dims), rotation):
        n = _base(W, L, a, b, combine)[0]
        if n:
            h = math.ceil(max(want, 1) / n) * v
            if best is None or h < best - EPS:
                best = h
    return best


def capacity(H: float, W: float, L: float, dims: tuple, rotation: str = "upright", combine: bool = True) -> int:
    """Unidades iguais (altura, largura, comprimento) que cabem num espaço H × W × L (cm). `combine` falso = modo
    padrão (grade simples, uma orientação)."""
    if not all(dims) or not (H and W and L):
        return 0
    return _stack(_k(H), _k(W), _k(L), tuple(_k(v) for v in dims), rotation, bool(combine))[0]


def layout(H: float, W: float, L: float, dims: tuple, rotation: str = "upright", limit: int | None = None,
           combine: bool = True) -> dict:
    """Arranjo completo: {"total", "boxes": [(x, y, z, dx, dy, dz)] de baixo para cima (só as `limit` primeiras, se
    informado), "layers": [(vertical, índice, camadas, por camada)], "mixed": orientações diferentes?}. As camadas que
    mais guardam por cm ficam embaixo."""
    if not all(dims) or not (H and W and L):
        return {"total": 0, "boxes": [], "layers": [], "mixed": False}
    H, W, L = _k(H), _k(W), _k(L)
    dims = tuple(_k(v) for v in dims)
    total, used = _stack(H, W, L, dims, rotation, bool(combine))
    cap = total if limit is None else max(0, min(total, int(limit)))
    boxes, layers, kinds = [], [], set()
    y = 0.0
    for v, i, m in used:
        a, b = next((a, b) for vv, a, b, ii in _verticals(dims, rotation) if ii == i)
        n, plan = _base(W, L, a, b, combine)
        kinds |= _orients(plan, v)
        layers.append((v, i, m, n))
        for _m in range(m):
            if len(boxes) >= cap:
                break
            for x, z, dx, dz in base_rects(plan, 0.0, 0.0, W, L):
                if len(boxes) >= cap:
                    break
                boxes.append((round(x, 3), round(y, 3), round(z, 3), dx, v, dz))
            y += v
    return {"total": total, "boxes": boxes, "layers": layers, "mixed": len(kinds) > 1}


# --------------------------------------------------------------------------- caixas + peças soltas (misto)
def _extent(plan: tuple, W: float, L: float) -> tuple:
    """Até onde as caixas da camada chegam na largura e no comprimento (as sobras dentro do arranjo, como o miolo do
    catavento, ficam de fora)."""
    X = Z = 0.0
    for x, z, dx, dz in base_rects(plan, 0.0, 0.0, W, L):
        X, Z = max(X, x + dx), max(Z, z + dz)
    return X, Z


@lru_cache(maxsize=50_000)
def _leftover(H: float, W: float, L: float, case: tuple, unit: tuple, rotation: str, combine: bool) -> tuple:
    """(peças soltas, [(x, y, z, altura, largura, comprimento)]) — os espaços que sobram com as caixas inteiras no
    arranjo da capacidade e quantas peças cabem neles. Para cada grupo de camadas de caixas, as faixas ao lado (na
    largura e no comprimento, a divisão que guarda mais); em cima das caixas, o que sobra da altura."""
    total, used = _stack(H, W, L, case, rotation, combine)
    if not total:
        return (0, ())
    fit = lambda h, w, ln: capacity(h, w, ln, unit, rotation, combine) if min(h, w, ln) > EPS else 0  # noqa: E731
    n, spaces, y = 0, [], 0.0
    for v, i, m in used:
        a, b = next((a, b) for vv, a, b, ii in _verticals(case, rotation) if ii == i)
        X, Z = _extent(_base(W, L, a, b, combine)[1], W, L)
        h = v * m
        # faixa na largura (comprimento inteiro) + faixa no comprimento (só a largura das caixas), ou o contrário
        splits = [((X, 0.0, W - X, L), (0.0, Z, X, L - Z)), ((0.0, Z, W, L - Z), (X, 0.0, W - X, Z))]
        best = max(splits, key=lambda s: sum(fit(h, w, ln) for _x, _z, w, ln in s))
        for x, z, w, ln in best:
            k = fit(h, w, ln)
            if k:
                n += k
                spaces.append((x, y, z, h, w, ln))
        y += h
    if H - y > EPS:
        k = fit(H - y, W, L)
        if k:
            n += k
            spaces.append((0.0, y, 0.0, H - y, W, L))
    return (n, tuple(spaces))


def loose_capacity(H: float, W: float, L: float, case: tuple, unit: tuple, rotation: str = "upright",
                   combine: bool = True) -> int:
    """Peças soltas que cabem no espaço que sobra com o máximo de caixas inteiras (bin "unidades ou caixas")."""
    if not all(case) or not all(unit) or not (H and W and L):
        return 0
    return _leftover(_k(H), _k(W), _k(L), tuple(_k(v) for v in case), tuple(_k(v) for v in unit), rotation,
                     bool(combine))[0]


def loose_layout(H: float, W: float, L: float, case: tuple, unit: tuple, rotation: str = "upright",
                 limit: int | None = None, combine: bool = True) -> list:
    """As posições das peças soltas nas sobras: [(x, y, z, dx, dy, dz)], as `limit` primeiras."""
    if not all(case) or not all(unit) or not (H and W and L):
        return []
    _n, spaces = _leftover(_k(H), _k(W), _k(L), tuple(_k(v) for v in case), tuple(_k(v) for v in unit), rotation,
                           bool(combine))
    out = []
    for x0, y0, z0, h, w, ln in spaces:
        room = None if limit is None else limit - len(out)
        if room is not None and room <= 0:
            break
        for x, y, z, dx, dy, dz in layout(h, w, ln, unit, rotation, limit=room, combine=combine)["boxes"]:
            out.append((round(x0 + x, 3), round(y0 + y, 3), round(z0 + z, 3), dx, dy, dz))
    return out


# --------------------------------------------------------------------------- caixas + peças soltas: a melhor divisão
MIX_CUTS = 40  # divisões da bin testadas em cada eixo (largura, comprimento, altura)
MIX_REGROUP = 4  # desenho: quantas das melhores divisões testar com as filas de peças soltas viradas embalagem


def _cuts(D: float, sizes: set) -> list[float]:
    """Medidas até D que são somas de i × a + j × b (as medidas da caixa naquele eixo): onde a região das caixas pode
    terminar sem desperdiçar uma fração de caixa."""
    vals = {0.0}
    sizes = sorted(s for s in sizes if s > EPS)
    for s in sizes:
        for v in list(vals):
            t = v + s
            while t <= D + EPS and len(vals) < MIX_CUTS * 4:
                vals.add(_k(t))
                t += s
    return sorted(v for v in vals if EPS < v < D - EPS)[-MIX_CUTS:]


@lru_cache(maxsize=20_000)
def _mix_cands(H: float, W: float, L: float, case: tuple, unit: tuple, k: int, rotation: str, combine: bool) -> tuple:
    """[(peças, caixas, peças soltas, região das caixas (altura, largura, comprimento) no canto da bin, espaços das
    soltas)] — as divisões candidatas da bin. Bin "unidades ou caixas": o arranjo que guarda mais peças no total (caixas × k + soltas). Testa a bin cheia de
    caixas (com as soltas nas sobras), menos camadas de caixas (soltas em cima) e a região das caixas cortada na
    largura ou no comprimento (soltas ao lado, na altura inteira). Empate: mais caixas. Caixa com folga (ver
    `_tight`): sempre o máximo de caixas, e a divisão só escolhe onde ficam as soltas."""
    fit = lambda h, w, ln: capacity(h, w, ln, unit, rotation, combine) if min(h, w, ln) > EPS else 0  # noqa: E731
    cands = []

    def add(h: float, w: float, ln: float, extra: tuple):
        cs = capacity(h, w, ln, case, rotation, combine) if min(h, w, ln) > EPS else 0
        if cs:
            n, sp = _leftover(h, w, ln, case, unit, rotation, combine)
        else:
            n, sp = 0, ()
        sp = list(sp)
        for (x, y, z, hh, ww, ll) in extra:
            m = fit(hh, ww, ll)
            if m:
                n += m
                sp.append((x, y, z, hh, ww, ll))
        cands.append((cs * k + n, cs, n, (h, w, ln) if cs else (0.0, 0.0, 0.0), tuple(sp)))

    verts = _verticals(case, rotation)
    add(H, W, L, ())  # caixas na bin inteira, soltas nas sobras
    add(0.0, 0.0, 0.0, ((0.0, 0.0, 0.0, H, W, L),))  # só soltas
    for h in _cuts(H, {v for v, _a, _b, _i in verts}):  # caixas embaixo, soltas em cima
        add(h, W, L, ((0.0, h, 0.0, H - h, W, L),))
    base = {s for _v, a, b, _i in verts for s in (a, b)}
    for w in _cuts(W, base):  # caixas num lado da largura, soltas no outro
        add(H, w, L, ((w, 0.0, 0.0, H, W - w, L),))
    for ln in _cuts(L, base):  # caixas num lado do comprimento, soltas no outro
        add(H, W, ln, ((0.0, 0.0, ln, H, W, L - ln),))
    if not _tight(case, unit, k):  # caixa com folga (berço, enchimento): abrir não vale; o máximo de caixas primeiro
        most = max(c[1] for c in cands)
        cands = [c for c in cands if c[1] == most]
    return tuple(cands)


def _pick(cands: tuple, k: int, want: int | None) -> tuple:
    """A divisão a usar. Sem `want` (capacidade): a que guarda mais peças; empate, mais caixas. Com `want` (o saldo a
    desenhar): a que guarda as `want` peças com mais caixas inteiras — 7 peças em cintas de 5 = 1 cinta + 2 soltas,
    não 7 soltas, mesmo que a bin cheia guarde mais só com peças soltas."""
    return max(cands, key=lambda c: _score(c, k, want))  # o resto vai solto ou numa caixa aberta


TIGHT = 0.95  # caixa "justa": as peças ocupam ao menos 95% dela (peças cintadas, filmadas, sem enchimento)


def _tight(case: tuple, unit: tuple, k: int) -> bool:
    """A embalagem é só as peças juntas (cinta, filme)? Então trocar caixas por peças soltas não abre nada de verdade,
    e o arranjo pode usar menos caixas quando isso guarda mais peças."""
    cv, uv = case[0] * case[1] * case[2], unit[0] * unit[1] * unit[2]
    return cv > 0 and k * uv >= TIGHT * cv - EPS


def mix_plan(H: float, W: float, L: float, case: tuple, unit: tuple, k: int, rotation: str = "upright",
             combine: bool = True, want: int | None = None) -> tuple:
    """(caixas, peças soltas, região das caixas (altura, largura, comprimento), espaços das soltas) — ver
    `_mix_cands` e `_pick` (`want` = o saldo a desenhar, em peças)."""
    if not all(case) or not all(unit) or not (H and W and L) or not k:
        return (0, 0, (0.0, 0.0, 0.0), ())
    cands = _mix_cands(_k(H), _k(W), _k(L), tuple(_k(v) for v in case), tuple(_k(v) for v in unit), int(k), rotation,
                       bool(combine))
    return _pick(cands, int(k), None if want is None else max(int(want), 0))[1:]


def mix_loose_layout(spaces: tuple, unit: tuple, rotation: str = "upright", limit: int | None = None,
                     combine: bool = True) -> list:
    """As posições das peças soltas nos espaços de um `mix_plan`: [(x, y, z, dx, dy, dz)], as `limit` primeiras."""
    out = []
    for x0, y0, z0, h, w, ln in spaces:
        room = None if limit is None else limit - len(out)
        if room is not None and room <= 0:
            break
        for x, y, z, dx, dy, dz in layout(h, w, ln, unit, rotation, limit=room, combine=combine)["boxes"]:
            out.append((round(x0 + x, 3), round(y0 + y, 3), round(z0 + z, 3), dx, dy, dz))
    return out


# --------------------------------------------------------------------------- embalagem = peças enfileiradas
def _row_dim(case: tuple, unit: tuple, k: int) -> float | None:
    """A medida da peça que se repete `k` vezes na embalagem, quando a embalagem é só `k` peças enfileiradas (ex.:
    cinta de 5 peças de 5 × 2,1 × 16 = 5 × 10,5 × 16 → 2,1). None quando a embalagem não tem esse formato."""
    cs = sorted(case)
    for i, s in enumerate(unit):
        dims = list(unit)
        dims[i] = s * k
        if all(abs(a - b) <= 0.02 * max(a, b, 1.0) for a, b in zip(sorted(dims), cs)):
            return s
    return None


def regroup(boxes: list, s: float, k: int) -> tuple[list, list]:
    """(embalagens, peças soltas): as peças soltas enfileiradas de `k` em `k` no mesmo sentido (a medida `s` ao longo
    da fila, encostadas, mesma posição nos outros dois eixos) viram uma embalagem; o resto continua solto."""
    tol = 1e-3
    groups: dict = {}
    rest = []
    for bx in boxes:
        size = bx[3:]
        a = next((i for i in range(3) if abs(size[i] - s) <= tol), None)
        if a is None:
            rest.append(bx)
            continue
        key = (a, tuple(round(v, 3) for v in size), tuple(round(bx[i], 3) for i in range(3) if i != a))
        groups.setdefault(key, []).append(bx)
    cases = []
    for (a, size, _o), row in groups.items():
        row.sort(key=lambda b: b[a])
        runs, cur = [], [row[0]]
        for bx in row[1:]:
            if abs(bx[a] - (cur[-1][a] + s)) <= tol:
                cur.append(bx)
            else:
                runs.append(cur)
                cur = [bx]
        runs.append(cur)
        for run in runs:
            n = len(run) // k * k
            for j in range(0, n, k):
                b0 = run[j]
                dims = list(size)
                dims[a] = round(s * k, 4)
                cases.append((b0[0], b0[1], b0[2], *dims))
            rest.extend(run[n:])
    order = lambda b: (round(b[1], 3), round(b[2], 3), round(b[0], 3))  # noqa: E731  de baixo para cima
    return sorted(cases, key=order), sorted(rest, key=order)


def mix_slots(H: float, W: float, L: float, case: tuple, unit: tuple, k: int, rotation: str = "upright",
              combine: bool = True, want: int | None = None) -> tuple[list, list]:
    """(posições das embalagens, posições das peças soltas) da bin "unidades ou caixas" cheia, para o desenho: a divisão
    de `mix_plan` e, quando a embalagem é só peças enfileiradas (cinta, filme), as soltas que ficam enfileiradas de
    `k` em `k` no mesmo sentido contadas como embalagens (a mesma ocupação, mais embalagens inteiras)."""
    if not all(case) or not all(unit) or not (H and W and L) or not k:
        return [], []
    Hk, Wk, Lk = _k(H), _k(W), _k(L)
    case, unit, k = tuple(_k(v) for v in case), tuple(_k(v) for v in unit), int(k)
    cands = _mix_cands(Hk, Wk, Lk, case, unit, k, rotation, bool(combine))
    s = _row_dim(case, unit, k)
    if s is None:
        _t, _cs, _lo, region, spaces = _pick(cands, k, want)
        cb = layout(*region, case, rotation, combine=combine)["boxes"] if min(region) > EPS else []
        return cb, mix_loose_layout(spaces, unit, rotation, combine=combine)
    # as divisões mais promissoras (o reagrupamento gera todas as peças: caro com peças miúdas) e a só de soltas
    top = sorted(cands, key=lambda c: _score(c, k, want), reverse=True)[:MIX_REGROUP]
    top += [c for c in cands if not c[1] and c not in top][:1]
    best, best_key = None, None
    for _t, _cs, _lo, region, spaces in top:
        cb0 = layout(*region, case, rotation, combine=combine)["boxes"] if min(region) > EPS else []
        # as soltas no encaixe da tela e também em grade simples (filas retas: mais filas de k viram embalagem)
        for comb in {bool(combine), False}:
            extra, loose = regroup(mix_loose_layout(spaces, unit, rotation, combine=comb), s, k)
            cb = list(cb0) + extra
            c2 = (len(cb) * k + len(loose), len(cb), len(loose))
            key = _score(c2, k, want)
            if best_key is None or key > best_key:
                best, best_key = (cb, loose), key
    return best


def _score(c: tuple, k: int, want: int | None) -> tuple:
    """A ordem de `_pick` para uma divisão (maior = melhor)."""
    t, cs, lo = c[0], c[1], c[2]
    if want is None:
        return (t, cs)
    full = min(want // k, cs)
    rest = want - full * k
    return (rest <= lo or full < cs, full, rest <= lo, t)
