"""
Arranjo 3D do projeto de filial nova: a geometria do plano (imóvel, zonas, obstáculos, estruturas com os níveis e
cada bin no lugar) num formato simples para o visualizador (`templates/site/view3d.html`, Three.js).

Coordenadas em cm, como na planta: X ao longo do comprimento do imóvel, Y ao longo da largura (a partir da parede de
cima), Z para cima a partir do piso.

Posição das bins num nível: as colunas correm ao longo da frente do módulo (largura da bin + folga lateral) e, se a
bin couber mais de uma vez na profundidade, as linhas vão da frente (lado do corredor) para o fundo. Cada endereço
ocupa as vagas seguintes do nível, na ordem das posições. Compartimentos são desenhados como fatias da bin pai; cada
posição tem as suas bins pai.
"""
from __future__ import annotations

import math
from typing import Optional

from services.site_planner import SitePlan, aisle_labels, is_floor, struct_colors

PALLET_H = 14.0  # altura do palete de madeira (cm): no "Palete no chão" as bins ficam em cima dele

EPS = 1e-6
TYPE_PALETTE = ["#4e79a7", "#f28e2b", "#59a14f", "#b07aa1", "#edc948", "#76b7b2", "#ff9da7", "#9c755f", "#e15759",
                "#bab0ac", "#86bcb6", "#d37295"]
OBSTACLE_H = 300.0  # altura de desenho dos obstáculos (cm), limitada ao pé-direito


def _r(v: float) -> float:
    return round(v, 1)


MAX_LOADS = 30000  # caixas desenhadas nos paletes fechados (limite do desenho)


def _unitization(unit, spec, upb: float, bwx: float, bdy: float):
    """Como o SKU fica nesta bin (unitização): ("u"|"c"|"p", texto, caixas do palete para desenhar)."""
    from services.bin_optimizer import choose, mixes
    from services.i18n import _

    if unit is None or spec is None:
        return "u", "", None
    ch = choose(unit, spec)
    if ch.how in ("units", "none") or ch.pack is None:
        return "u", _("unidades soltas"), None
    pk = ch.pack
    code = pk.name or _("caixa")
    n = int(math.ceil(upb / pk.qty - 1e-9)) if pk.qty else 0
    if ch.how == "cases" and mixes(unit, spec) and pk.qty and upb % pk.qty:
        full = int(upb // pk.qty)
        return "c", _("{n} × {code} de {k} un. + {r} un. soltas no espaço que sobra", n=full, code=code, k=pk.qty,
                      r=_r(upb - full * pk.qty)), None
    if ch.how == "cases":
        return "c", _("{n} × {code} de {k} un. (embalagens inteiras)", n=n, code=code, k=pk.qty), None
    # palete fechado: o arranjo das caixas na base (o que mais cabe, em pé) e as camadas
    best = max(((int(bwx // pk.w), int(bdy // pk.l), pk.w, pk.l), (int(bwx // pk.l), int(bdy // pk.w), pk.l, pk.w)),
               key=lambda g: g[0] * g[1])
    grid = best[0] * best[1]
    layer = ch.layer or grid
    layers = int(math.ceil(n / layer)) if layer else 0
    src = _("paletização cadastrada") if ch.layer else _("paletização calculada pelas medidas")
    text = _("palete fechado: {n} × {code} de {k} un. — {a} por camada × {b} camada(s) ({src})", n=n, code=code,
             k=pk.qty, a=layer, b=layers, src=src)
    return "p", text, (best, pk.h, min(layer, grid) if grid else 0, n)


def pbin_entry(c0: int, cxy: tuple, box: tuple, ti: int, cols: int, rows: int, thick) -> list:
    """Bin pai dos compartimentos para o 3D: desenhada uma vez, com a aparência do tipo pai e as divisórias da grade,
    e os compartimentos (as bins de `data["bins"]`) nas células. A posição é relativa à 1ª célula (c0), que pode andar
    com o módulo (appearance.share_sides/fit_bins): [c0, dx, dy, largura em x, profundidade em y, altura, índice do
    tipo pai, colunas, fileiras, espessura da divisória (cm), [células]]."""
    x, y, w, d, h = box
    return [c0, _r(x - cxy[0]), _r(y - cxy[1]), _r(w), _r(d), _r(h), ti, int(cols), int(rows),
            _r(float(thick or 0)), []]


def plan_3d(plan: SitePlan) -> dict:
    b, fl = plan.building, plan.floor
    specs, parents, prm = plan.specs or {}, plan.parents or {}, plan.params
    grids = getattr(plan, "grids", None) or {}
    side_gap = prm.side_gap_cm if prm else 0.0
    clear_h = b.clear_height_m * 100.0
    out: dict = {
        "building": {"L": fl.length_cm, "W": fl.width_cm, "H": clear_h, "name": ""},
        "areas": [], "obstacles": [], "sectors": [], "zones": [], "structs": [], "types": [], "modules": [], "bins": [],
        "aisles": [], "loads": [],
    }
    units = {d.sku: d.unit for d in plan.demands or []}
    for kind, X, Y, w, d, label in fl.shapes():
        if kind == "obstacle":
            out["obstacles"].append({"x": _r(X), "y": _r(Y), "w": _r(w), "d": _r(d), "h": min(OBSTACLE_H, clear_h),
                                     "name": label})
        elif kind == "sector":
            out["sectors"].append({"x": _r(X), "y": _r(Y), "w": _r(w), "d": _r(d), "name": label})
        elif kind == "zone":
            out["zones"].append({"x": _r(X), "y": _r(Y), "w": _r(w), "d": _r(d), "name": label})
        elif kind in ("reserved", "avenue", "aisle", "cross"):
            out["areas"].append({"kind": kind, "x": _r(X), "y": _r(Y), "w": _r(w), "d": _r(d)})

    out["aisles"] = [{"label": t, "x": _r(X), "y": _r(Y)} for t, X, Y, _v in aisle_labels(plan)]
    scol = struct_colors(plan)
    for sl in plan.structs:
        if sl.qty:
            s = sl.struct
            out["structs"].append({"id": s.id, "code": s.code, "name": s.name, "qty": sl.qty, "color": scol[s.id],
                                   "w": s.width, "d": s.depth, "h": s.height, "levels": s.levels,
                                   "kind": s.kind, "floor": is_floor(s.kind),
                                   "golden": [s.golden_from, s.golden_to] if s.golden_from is not None else None,
                                   "golden_levels": s.golden_levels})
    tidx: dict[int, int] = {}
    for i, tl in enumerate(t for t in plan.types if t.placed or t.needed):
        tidx[tl.spec.id] = i
        out["types"].append({"id": tl.spec.id, "code": tl.spec.code, "color": TYPE_PALETTE[i % len(TYPE_PALETTE)],
                             "placed": tl.placed, "fill": tl.bin_fill,
                             "dims": {"in": [tl.spec.w, tl.spec.l, tl.spec.h], "out": [tl.spec.ow, tl.spec.ol, tl.spec.oh]}})
    for tid in list(tidx):  # compartimentos: o tipo da bin pai (desenhada com a aparência dela) entra na lista
        par = parents.get(tid)
        if par and par[0].id not in tidx:
            ps = par[0]
            tidx[ps.id] = len(out["types"])
            out["types"].append({"id": ps.id, "code": ps.code, "color": TYPE_PALETTE[tidx[ps.id] % len(TYPE_PALETTE)],
                                 "placed": 0, "fill": None, "shell": True,
                                 "dims": {"in": [ps.w, ps.l, ps.h], "out": [ps.ow, ps.ol, ps.oh]}})
    out["pbins"] = []
    skus = {}
    abc = {d.sku: d.abc for d in plan.demands}
    out["ref"] = (plan.slotting or {}).get("ref")
    out["curve"] = (plan.slotting or {}).get("curve")

    for mi, m in enumerate(plan.modules):
        s = m.struct
        X, Y, gw, gd = m.grect
        zrot = bool(m.zone.rot) if m.zone is not None else False
        front_x = (not m.rotated) != zrot  # a frente do módulo corre ao longo de X na planta?
        # lado do corredor (frente): fileira "L" fica antes do corredor (corredor em y local maior)
        front_far = (m.row.side == "L") if not m.rotated else False
        mod = {"x": _r(X), "y": _r(Y), "w": _r(gw), "d": _r(gd), "h": s.height, "s": s.id, "code": f"{m.aisle}-{m.bay}",
               "fx": front_x, "ff": bool(front_far), "levels": [], "cap": bool(m.rotated)}
        for lv in sorted(m.levels, key=lambda v: v.n):
            z0 = s.z(lv.n)  # 1º nível a partir da altura cadastrada, com o vão de cada nível
            mod["levels"].append({"n": lv.n, "z": _r(z0), "h": _r(s.vao(lv.n)), "t": tidx.get(lv.type_id) if lv.type_id is not None else None,
                                  "used": lv.used, "cap": lv.cap, "g": s.is_golden(lv.n)})
            if lv.type_id is None or not lv.positions:
                continue
            spec = specs.get(lv.type_id)
            par = parents.get(lv.type_id)
            body = par[0] if par else spec
            per = par[1] if par else 1
            if body is None or not body.has_dims:
                continue
            bw, bl, bh = body.ow, body.ol, body.oh  # a bin por fora (medidas externas)
            deep = max(1, int(math.floor(s.depth / bl + EPS)))
            # compartimento: célula da bin pai (colunas ao longo da frente × fileiras da frente para o fundo)
            cols, rows, thick = grids.get(lv.type_id) or (per, 1, 0.0)
            if cols * rows != per:
                cols, rows = per, 1
            cw, cd = bw / cols, bl / rows
            pb = None
            k = 0
            golden = s.is_golden(lv.n)
            for pos in lv.positions:
                k = -(-k // per) * per  # posição nova: bin pai nova (compartimentos de posições diferentes não se misturam)
                skus.setdefault(pos.sku, pos.name)
                upb = pos.units / pos.bins if pos.bins else 0
                for _ in range(pos.bins):
                    slot, part = divmod(k, per)
                    col, row = divmod(slot, deep)
                    pc, pr = part % cols, part // cols
                    along = col * (bw + side_gap) + pc * cw  # ao longo da frente
                    across = row * bl + pr * cd  # da frente para o fundo
                    across = (s.depth - across - cd) if front_far else across
                    if front_x:
                        bx, by, bwx, bdy = X + along, Y + across, cw, cd
                    else:
                        bx, by, bwx, bdy = X + across, Y + along, cd, cw
                    bz = z0 + (PALLET_H if is_floor(s.kind) else 2.0)
                    how, text, load = _unitization(units.get(pos.sku), spec, upb, bwx, bdy)
                    bi = len(out["bins"])
                    if par:  # a bin pai: uma por grupo de `per` compartimentos
                        if part == 0:
                            a0, p0 = col * (bw + side_gap), (s.depth - row * bl - bl) if front_far else row * bl
                            box = (X + a0, Y + p0, bw, bl) if front_x else (X + p0, Y + a0, bl, bw)
                            pb = pbin_entry(bi, (bx, by), (*box, bh), tidx[par[0].id], cols, rows, thick)
                            out["pbins"].append(pb)
                        pb[10].append(bi)
                    out["bins"].append([_r(bx), _r(by), _r(bz), _r(bwx), _r(bdy), _r(bh), tidx.get(lv.type_id, 0),
                                        None if pos.fill is None else round(pos.fill, 1), mi, pos.address, pos.sku,
                                        golden, abc.get(pos.sku, ""), bool(pos.walk_golden), how, text])
                    if load and load[2] and len(out["loads"]) < MAX_LOADS:  # as caixas empilhadas no palete
                        (gx, gy, gw, gl), case_h, per_layer, n_cases = load
                        ox, oy = bx + (bwx - gx * gw) / 2, by + (bdy - gy * gl) / 2
                        for c in range(min(n_cases, MAX_LOADS - len(out["loads"]))):
                            lay, j = divmod(c, per_layer)
                            ix, iy = divmod(j, gy) if gy else (0, 0)
                            out["loads"].append([_r(ox + ix * gw), _r(oy + iy * gl), _r(bz + bh + lay * case_h),
                                                 _r(gw), _r(gl), _r(case_h), bi, lay % 2])
                    k += 1
        out["modules"].append(mod)
    out["skus"] = skus
    out["kpis"] = {"modules": len(plan.modules), "bins": plan.bins_placed, "bin_fill": plan.bin_fill,
                   "level_fill": plan.fill}
    return out
