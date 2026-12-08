"""
Proposta de rearranjo da disposição das estruturas, medida pelo trajeto dos pedidos do histórico.

Projeto de filial nova (`propose_site`): o planejador já escolhe a disposição que COMPORTA MAIS. A proposta testa
variações da planta — orientação das fileiras e quantidade de corredores transversais (com zonas: a orientação e os
transversais de todas as zonas, e o sentido de uma zona só, as demais como estão) — rodando o projeto inteiro em cada uma (estruturas, bins e posição dos SKUs pela
saída) e mede, além da capacidade, o trajeto: os pedidos da aba Pedidos percorridos na planta (rota otimizada) ou,
sem pedidos, a caminhada média por saída ponderada pela popularidade.

Filial existente com planta desenhada (`propose_branch`): as estantes já existem, então as variações são obras
possíveis na planta atual, com as mesmas estantes:
  - passagem transversal: abre um vão de `gap` cm atravessando as fileiras paralelas (as estantes depois do vão
    andam para a frente) — só quando cabe no imóvel, sem bater em outra fileira, obstáculo ou na referência;
  - troca de corredores: os corredores com mais saídas vão para as posições mais perto da referência (só entre
    corredores de mesmo formato: mesma orientação, mesmo número de fileiras e mesmas medidas — as estantes mudam de
    lugar com o que está nelas);
  - as duas juntas;
  - largura dos corredores no mínimo do equipamento;
  - giro de bloco: um bloco de fileiras (as que dividem os corredores) é desmontado e remontado no outro sentido, os
    demais ficam como estão; a combinação gulosa dos giros que melhoram; e o melhor giro + a troca de corredores.
Cada variação é medida com os mesmos pedidos e os SKUs nas mesmas estantes (hoje ou na proposta do otimizador).
"""
from __future__ import annotations

import copy
import math
from typing import Callable, Optional

from services.i18n import _, fmt_num

MAX_ORDERS = 2000  # pedidos da amostra usados em cada variação (amostra espaçada, determinística)
PASSAGE_CM = 200.0  # largura padrão da passagem transversal aberta na planta existente
SITE_CROSS = (0, 1, 2, 3)  # corredores transversais testados no projeto de filial nova


def _subsample(sample: list, n: int = MAX_ORDERS) -> list:
    if len(sample) <= n:
        return list(sample)
    step = len(sample) / n
    return [sample[int(i * step)] for i in range(n)]


def _walk(sim: dict) -> dict:
    """Indicadores de trajeto de uma simulação (m por pedido)."""
    if not sim or not sim.get("orders"):
        return {}
    return {"orders": sim["orders"], "opt_avg": sim.get("opt_avg"), "list_avg": sim.get("list_avg"),
            "opt_total": sim.get("opt_total")}


def rank(variants: list[dict], key: str) -> None:
    """Ordena: sem falta de espaço primeiro (menos bins sem lugar), depois o menor trajeto; marca a melhor e a
    diferença de cada uma para a atual."""
    cur = next((v for v in variants if v.get("current")), None)
    base = (cur or {}).get(key)
    for v in variants:
        v["delta_pct"] = ((v[key] - base) / base * 100) if v.get(key) is not None and base else None
    variants.sort(key=lambda v: (bool(v.get("error")), v.get("shortage") or 0,
                                 v[key] if v.get(key) is not None else math.inf, not v.get("current")))
    ok = [v for v in variants if not v.get("error") and v.get(key) is not None]
    if ok:
        ok[0]["best"] = True


# --------------------------------------------------------------------------- #
# Projeto de filial nova
# --------------------------------------------------------------------------- #
def site_variants(cfg: dict) -> list[dict]:
    """Variações da planta do projeto: [{"label", "changes": {...}, "current"}]. A atual vai primeiro."""
    from services.site_planner import ORIENTATIONS, ZONE_ORIENTATIONS

    bc = cfg["building"]
    zones = bc.get("zones") or []
    out = [{"label": _("Disposição atual"), "changes": {}, "current": True}]
    if zones:
        positioned = any(str(z.get("x_m") or "").strip() and str(z.get("y_m") or "").strip() for z in zones)
        oris = sorted({z.get("orientation") or "along" for z in zones})
        cur_ori = oris[0] if len(oris) == 1 else None
        cur_cross = {str(z.get("cross_aisles") or "0").strip() or "0" for z in zones}
        cur_cross = int(next(iter(cur_cross))) if len(cur_cross) == 1 and next(iter(cur_cross)).isdigit() else None
        for ori in ZONE_ORIENTATIONS:
            for n in SITE_CROSS:
                if ori == cur_ori and n == cur_cross:
                    continue
                if positioned and ori != (cur_ori or ori):
                    continue  # zonas posicionadas por X/Y: só os transversais (a orientação muda o desenho da zona)
                out.append({"label": _("Zonas: {ori}, {n} transversal(is)", ori=_(ZONE_ORIENTATIONS[ori]).lower(), n=n),
                            "changes": {"zone_orientation": ori, "zone_cross": n}})
        if len(zones) >= 2 and not positioned:  # só uma zona muda de sentido, as demais ficam como estão
            for i, z in enumerate(zones):
                ori = "across" if (z.get("orientation") or "along") == "along" else "along"
                name = str(z.get("name") or "").strip() or _("zona {n}", n=i + 1)
                out.append({"label": _("Só a zona {name}: {ori}", name=name, ori=_(ZONE_ORIENTATIONS[ori]).lower()),
                            "changes": {"zone_one": [i, ori]}})
        return out
    cur_ori = bc.get("orientation") or "auto"
    try:
        cur_cross = int(float(str(bc.get("cross_aisles") or "0").replace(",", ".")))
    except ValueError:
        cur_cross = 0
    for ori in ("length", "width"):
        for n in SITE_CROSS:
            if ori == cur_ori and n == cur_cross:
                continue
            out.append({"label": _("{ori}, {n} transversal(is)", ori=_(ORIENTATIONS[ori]), n=n),
                        "changes": {"orientation": ori, "cross_aisles": n}})
    return out


def apply_site_changes(cfg: dict, changes: dict) -> dict:
    """Configuração do projeto com a variação aplicada (cópia)."""
    c2 = copy.deepcopy(cfg)
    b = c2["building"]
    if "orientation" in changes:
        b["orientation"] = changes["orientation"]
    if "cross_aisles" in changes:
        b["cross_aisles"] = str(changes["cross_aisles"])
    if "zone_one" in changes:
        i, ori = changes["zone_one"]
        zs = b.get("zones") or []
        if 0 <= i < len(zs):
            zs[i]["orientation"] = ori
    for z in b.get("zones") or []:
        if "zone_orientation" in changes:
            z["orientation"] = changes["zone_orientation"]
        if "zone_cross" in changes:
            z["cross_aisles"] = str(changes["zone_cross"])
    return c2


def _site_walk(plan, sample: Optional[list]) -> dict:
    """Trajeto do plano: pedidos da amostra (rota otimizada) ou a caminhada média por saída do slotting."""
    out = {"avg_dist": (plan.slotting or {}).get("avg_dist")}
    if sample and plan.modules:
        from services.route_sim import plan_nodes, ref_node, simulate
        from services.walk_net import plan_net

        nodes, ref = plan_nodes(plan)
        start = ref_node(ref)
        plan_net(plan, nodes, start)
        out.update(_walk(simulate(sample, nodes, start)))
    return out


def propose_site(db, cfg: dict, per_run_s: float = 6.0, progress: Optional[Callable] = None,
                 cancelled: Optional[Callable] = None) -> dict:
    """Roda o projeto em cada variação da planta e compara capacidade e trajeto. Os SKUs ficam pela saída (slotting
    ligado em todas, quando há dados de saída), para a comparação ser justa."""
    from services.site_planner import _slots
    from services.site_service import _probe_cfg, popularity, run_project

    prog = progress or (lambda *_a: None)
    stop = cancelled or (lambda: False)
    variants = site_variants(cfg)
    sample = _subsample((cfg.get("orders") or {}).get("sample") or [])
    has_pop = bool(popularity(cfg, [])[0]) or bool(sample)
    total = len(variants)
    chosen = None  # orientação "automática": a variação igual à que o planejador escolheu é a própria atual
    for i, v in enumerate(variants):
        if stop():
            break
        ch = v["changes"]
        if chosen and ch.get("orientation") == chosen[0] and ch.get("cross_aisles") == chosen[1]:
            total -= 1
            continue
        prog(i, total, _("Testando: {label}", label=v["label"]))
        c2 = apply_site_changes(cfg, v["changes"])
        if has_pop:
            c2["slotting"] = {**(c2.get("slotting") or {}), "on": "1"}
        plan, errors = run_project(db, _probe_cfg(c2, per_run_s))
        if errors or plan is None or plan.errors or not plan.modules:
            v["error"] = " ".join(errors or (plan.errors if plan else []) or [_("Nenhuma estrutura coube.")])
            v["done"] = True
            continue
        active = [s.struct for s in plan.structs]
        v.update(modules=plan.total_modules, shortage=plan.shortage, slots=_slots(plan.floor, active) if active else 0,
                 rows=len(plan.floor.rows), row_m=round(plan.floor.total_row_m, 1), cost=plan.total_cost,
                 done=True, **_site_walk(plan, sample))
        v["plan"] = plan
        if v.get("current") and (cfg["building"].get("orientation") or "auto") == "auto" and not cfg["building"].get("zones"):
            zs = getattr(plan.floor, "zones", None) or []
            try:
                cross = int(float(str(cfg["building"].get("cross_aisles") or "0").replace(",", ".")))
            except ValueError:
                cross = 0
            if zs and getattr(zs[0], "along", None) in ("length", "width"):
                chosen = (zs[0].along, cross)
    variants = [v for v in variants if v.get("done")]
    key = "opt_avg" if sample else "avg_dist"
    rank(variants, key)
    prog(total, total, _("Pronto"))
    return {"variants": variants, "key": key, "orders": len(sample), "partial": len(variants) < total,
            "slotting_forced": has_pop and not (cfg.get("slotting") or {}).get("on")}


# --------------------------------------------------------------------------- #
# Filial existente (planta desenhada)
# --------------------------------------------------------------------------- #
def moved_any(why: str) -> bool:
    """Motivo de recusa que vale mostrar (não cabe); "nenhuma fileira atravessa" é só uma posição sem fileiras."""
    return why != _("nenhuma fileira atravessa essa posição")


def _row_parts(g, ri: int) -> list:
    """Estantes da fileira `ri`, na ordem da planta (ao longo de X ou Y, crescente)."""
    r = g.data["rows"][ri]
    ps = [p for p in g.placed.values() if p.row == ri]
    return sorted(ps, key=lambda p: p.x if r["orient"] == "h" else p.y)


def _overlap(a, b, eps: float = 1.0) -> bool:
    return a[0] < b[0] + b[2] - eps and b[0] < a[0] + a[2] - eps and a[1] < b[1] + b[3] - eps and b[1] < a[1] + a[3] - eps


def add_passages(data: dict, g, orient: str, cuts: list[float], gap: float = PASSAGE_CM,
                 fixed: Optional[dict] = None) -> tuple[Optional[dict], str]:
    """Abre passagens transversais de `gap` cm nas posições `cuts` (cm, ao longo de X para fileiras "h", de Y para
    "v"), atravessando todas as fileiras dessa orientação. Cada fileira cortada vira duas (lista fixa de estantes);
    o que fica depois do corte anda para a frente. (nova planta, "") ou (None, motivo)."""
    rows = copy.deepcopy(data["rows"])
    L, W = data["L"], data["W"]
    along_max = L if orient == "h" else W
    nxt = max([r["id"] for r in rows] + [0]) + 1
    out_rows = []
    moved: set[int] = set()
    for ri, r in enumerate(rows):
        parts = _row_parts(g, ri) if r["orient"] == orient else []
        if not parts:
            out_rows.append(r)
            continue
        # cada estante com as suas colunas (por fora da frente útil; a compartilhada fica nas duas)
        starts = [(p.x if orient == "h" else p.y) - p.bay.col for p in parts]
        ends = [st + (p.w if orient == "h" else p.d) + 2 * p.bay.col for st, p in zip(starts, parts)]
        orig = list(starts)
        for k, cut in enumerate(sorted(cuts)):
            c = cut + k * gap  # posição da passagem já com as anteriores abertas
            idx = next((i for i, e in enumerate(ends) if e > c + 1e-6), None)
            if idx is None:
                break
            sh = max(0.0, c + gap - starts[idx])  # o que fica depois do corte começa no fim da passagem
            for i in range(idx, len(parts)):
                starts[i] += sh
                ends[i] += sh
        for i, p in enumerate(parts):  # estante com posição fixa não anda
            k_ = (p.bay.aisle, p.bay.bay)
            if fixed and k_ in fixed and abs(starts[i] - orig[i]) > 1e-6:
                why = f" ({fixed[k_]})" if fixed[k_] else ""
                return None, _("não cabe: a estante fixa {bay} teria de andar{why}", bay=f"{k_[0]}-{k_[1]}", why=why)
        breaks = [0] + [i for i in range(1, len(parts)) if starts[i] > ends[i - 1] + 1e-6] + [len(parts)]
        if len(breaks) == 2 and abs(starts[0] - orig[0]) < 1e-6:
            out_rows.append(r)  # a fileira não cruza nenhuma passagem
            continue
        for j in range(len(breaks) - 1):
            i0, i1 = breaks[j], breaks[j + 1]
            nr = {**r, "rev": False, "bays": [parts[i].bay.bay for i in range(i0, i1)]}
            # a fileira começa na 1ª estante (a profundidade da estante pode ser menor que a da fileira: só o eixo
            # ao longo muda)
            if orient == "h":
                nr["x"] = round(starts[i0], 1)
            else:
                nr["y"] = round(starts[i0], 1)
            if j:
                nr["id"], nxt = nxt, nxt + 1
                nr["pair"] = 0
            elif r.get("pair", 0) > 0:
                nr["pair"] = 0  # o vizinho escolhido à mão pode ter sido cortado: volta ao automático
            moved.add(nr["id"])
            out_rows.append(nr)
        if ends[-1] > along_max + 1e-6:
            return None, _("não cabe: as estantes passariam do fim do imóvel ({v} m a mais)",
                           v=f"{(ends[-1] - along_max) / 100:.1f}")
    if not moved:
        return None, _("nenhuma fileira atravessa essa posição")
    new = {**data, "rows": out_rows}
    from services.branch_layout import build

    g2 = build(new, g.bays)
    rects = g2.row_rects
    by_id = {r["id"]: i for i, r in enumerate(out_rows)}
    mv = {by_id[i] for i in moved}
    for a in rects:
        if a[4] not in mv:
            continue
        for b in rects:
            if b[4] != a[4] and _overlap(a, b):
                return None, _("não cabe: bateria na fileira {aisle}", aisle=out_rows[b[4]]["aisle"])
        for o in data.get("obstacles") or []:
            if _overlap(a, (o["x"], o["y"], o["w"], o["d"])):
                return None, _("não cabe: bateria no obstáculo {name}", name=o.get("name") or "")
        ref = data["ref"]
        if a[0] <= ref["x"] <= a[0] + a[2] and a[1] <= ref["y"] <= a[1] + a[3]:
            return None, _("não cabe: cobriria a referência")
    return new, ""


def _fits(data: dict, new_rows: list, moved: set, g) -> str:
    """"" se as fileiras que andaram (`moved`, índices) cabem no imóvel sem bater em outra fileira, em obstáculo nem
    na referência; senão o motivo."""
    from services.branch_layout import build

    new = {**data, "rows": new_rows}
    g2 = build(new, g.bays)
    L, W = data["L"], data["W"]
    for a in g2.row_rects:
        if a[4] not in moved:
            continue
        if a[0] < -1e-6 or a[1] < -1e-6 or a[0] + a[2] > L + 1e-6 or a[1] + a[3] > W + 1e-6:
            return _("não cabe: a fileira {aisle} passaria do limite do imóvel", aisle=new_rows[a[4]]["aisle"])
        for b in g2.row_rects:
            if b[4] != a[4] and _overlap(a, b):
                return _("não cabe: bateria na fileira {aisle}", aisle=new_rows[b[4]]["aisle"])
        for o in data.get("obstacles") or []:
            if _overlap(a, (o["x"], o["y"], o["w"], o["d"])):
                return _("não cabe: bateria no obstáculo {name}", name=o.get("name") or "")
        ref = data["ref"]
        if a[0] <= ref["x"] <= a[0] + a[2] and a[1] <= ref["y"] <= a[1] + a[3]:
            return _("não cabe: cobriria a referência")
    return ""


def resize_aisles(data: dict, g, mins: dict, dflt: str, fixed: Optional[dict] = None,
                  mode: str = "both") -> tuple[Optional[dict], object]:
    """Corredores na largura mínima do equipamento que anda neles: as fileiras andam na transversal para que o vão
    entre cada par de fileiras que se olham seja o mínimo do equipamento (Configurações; o maior entre as duas
    fileiras). `mode`: "both" (estreita os largos e alarga os estreitos) ou "widen" (só alarga os abaixo do
    mínimo). As fileiras de cada bloco (fileiras de mesma orientação que se sobrepõem ao longo) andam juntas; a
    ponta do bloco mais perto da referência fica no lugar (o espaço liberado fica contínuo na outra ponta) — ou a
    fileira que tem estante de posição fixa.
    Retorna (nova planta, {"changes", "rows", "bays", "freed"}) ou (None, motivo)."""
    rows = data["rows"]
    eq = lambda ri: rows[ri].get("equip") or dflt  # noqa: E731
    span = {}  # fileira -> (início, fim) ao longo
    for x, y, w, d, ri in g.row_rects:
        span[ri] = (x, x + w) if rows[ri]["orient"] == "h" else (y, y + d)
    ref = data["ref"]
    shift: dict[int, float] = {}
    changes = []
    gaps: list[float] = []
    fixed_rows = {ri for ri in range(len(rows)) if any((p.bay.aisle, p.bay.bay) in (fixed or {}) for p in _row_parts(g, ri))}
    for orient in ("h", "v"):
        k = "y" if orient == "h" else "x"
        ids = [ri for ri, r in enumerate(rows) if r["orient"] == orient]
        # blocos: fileiras que se sobrepõem ao longo (de forma transitiva)
        parent = {ri: ri for ri in ids}

        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        for a_ in ids:
            for b_ in ids:
                if a_ < b_ and min(span[a_][1], span[b_][1]) - max(span[a_][0], span[b_][0]) > 1.0:
                    parent[find(b_)] = find(a_)
        blocks: dict[int, list] = {}
        for ri in ids:
            blocks.setdefault(find(ri), []).append(ri)
        for members in blocks.values():
            mset = set(members)
            sh = {ri: 0.0 for ri in members}
            pairs = [(i, j, gap) for i, j, gap, _m in g.pairs if i in mset and j in mset and i != j]
            pairs.sort(key=lambda t: max(rows[t[0]][k], rows[t[1]][k]))
            for i, j, gap in pairs:
                need = max(mins[eq(i)], mins[eq(j)])
                target = need if mode == "both" else max(gap, need)
                delta = target - gap
                if abs(delta) < 1.0:
                    continue
                near, far = (i, j) if rows[i][k] < rows[j][k] else (j, i)
                thr = rows[far][k]
                for ri in members:
                    if ri != near and rows[ri][k] >= thr - 1.0:
                        sh[ri] += delta
                changes.append({"rows": (near, far), "from": gap, "to": target,
                                "equip": eq(i) if mins[eq(i)] >= mins[eq(j)] else eq(j)})
            if not any(abs(v) > 1e-6 for v in sh.values()):
                continue
            fx = [ri for ri in members if ri in fixed_rows]
            if fx:
                vals = {round(sh[ri], 1) for ri in fx}
                if len(vals) > 1:
                    return None, _("não cabe: estantes com posição fixa em fileiras que teriam de andar diferente")
                base = sh[fx[0]]
            else:  # a ponta do bloco mais perto da referência fica no lugar: tudo encosta nela e o espaço
                # liberado fica contínuo do outro lado
                rc = ref["y"] if orient == "h" else ref["x"]
                lo_r = min(members, key=lambda ri: rows[ri][k])
                hi_r = max(members, key=lambda ri: rows[ri][k] + rows[ri]["depth"])
                anchor = lo_r if abs(rows[lo_r][k] - rc) <= abs(rows[hi_r][k] + rows[hi_r]["depth"] - rc) else hi_r
                base = sh[anchor]
            for ri in members:
                shift[ri] = sh[ri] - base
            old_lo = min(rows[ri][k] for ri in members)
            old_hi = max(rows[ri][k] + rows[ri]["depth"] for ri in members)
            new_lo = min(rows[ri][k] + shift[ri] for ri in members)
            new_hi = max(rows[ri][k] + rows[ri]["depth"] + shift[ri] for ri in members)
            gaps.append(max(new_lo - old_lo, old_hi - new_hi, 0.0))  # trecho contínuo liberado numa ponta
    moved = {ri for ri, v in shift.items() if abs(v) > 1e-6}
    if not moved:
        return None, (_("todos os corredores já estão na largura mínima do equipamento") if mode == "both"
                      else _("nenhum corredor está abaixo da largura mínima do equipamento"))
    new_rows = copy.deepcopy(rows)
    for ri in moved:
        k = "y" if rows[ri]["orient"] == "h" else "x"
        new_rows[ri][k] = round(rows[ri][k] + shift[ri], 1)
    why = _fits(data, new_rows, moved, g)
    if why:
        return None, why
    # espaço liberado na transversal (soma dos vãos que diminuíram menos os que aumentaram) e fileiras a mais que caberiam
    nbays = sum(len(_row_parts(g, ri)) for ri in moved)
    return {**data, "rows": new_rows}, {"changes": changes, "rows": len(moved), "bays": nbays,
                                        "freed": sum(c["from"] - c["to"] for c in changes),  # soma dos corredores
                                        "freed_block": max(gaps or [0.0])}  # o maior trecho contínuo numa ponta


def extra_rows(data: dict, g, freed: float, mins: dict, dflt: str) -> Optional[dict]:
    """Estimativa do que cabe no espaço liberado (`freed` = o maior trecho de um bloco, que fica contínuo do lado
    oposto à fileira que não anda): fileiras duplas (costas com costas) com um corredor do equipamento padrão, da
    profundidade e do comprimento típicos da planta."""
    import statistics

    rows = data["rows"]
    if freed <= 0 or not rows:
        return None
    depth = statistics.median(r["depth"] for r in rows)
    unit = 2 * depth + mins[dflt]
    n = int(freed // unit)
    if n <= 0:
        return {"double": 0, "bays": 0, "unit": unit}
    per_row = statistics.median([len(_row_parts(g, ri)) for ri in range(len(rows))] or [0])
    return {"double": n, "bays": int(n * 2 * per_row), "unit": unit}


# --------------------------------------------------------------------------- #
# Giro de blocos de fileiras (mudar o sentido de parte das estruturas)
# --------------------------------------------------------------------------- #
ROT_MAX_BLOCKS = 8  # blocos testados (os de mais saídas)
ROT_BLOCK_GAP = 600.0  # cm: fileiras paralelas mais afastadas que isso na transversal são blocos diferentes


def axis_name(orient: str) -> str:
    """Sentido das fileiras em palavras: "h" (ao longo de X) = comprimento, "v" (ao longo de Y) = largura."""
    return _("do comprimento (X)") if orient == "h" else _("da largura (Y)")


def blocks(data: dict, g) -> list[list[int]]:
    """Blocos de fileiras: fileiras de mesma orientação que se sobrepõem ao longo e estão perto na transversal (até
    ROT_BLOCK_GAP), de forma transitiva — as que dividem os corredores. Cada bloco: índices das fileiras, na ordem
    transversal."""
    rows = data["rows"]
    rect = {ri: (x, y, w, d) for x, y, w, d, ri in g.row_rects}
    out = []
    for orient in ("h", "v"):
        ids = [ri for ri, r in enumerate(rows) if r["orient"] == orient and ri in rect]
        parent = {ri: ri for ri in ids}

        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        def along(ri):
            x, y, w, d = rect[ri]
            return (x, x + w) if orient == "h" else (y, y + d)

        def cross(ri):
            x, y, w, d = rect[ri]
            return (y, y + d) if orient == "h" else (x, x + w)

        for a in ids:
            for b in ids:
                if a < b:
                    (a0, a1), (b0, b1) = along(a), along(b)
                    (c0, c1), (e0, e1) = cross(a), cross(b)
                    gap = max(e0 - c1, c0 - e1)
                    if min(a1, b1) - max(a0, b0) > 1.0 and gap <= ROT_BLOCK_GAP:
                        parent[find(b)] = find(a)
        groups: dict[int, list] = {}
        for ri in ids:
            groups.setdefault(find(ri), []).append(ri)
        out += [sorted(m, key=lambda ri: cross(ri)[0]) for m in groups.values()]
    return out


def block_name(data: dict, members: list[int]) -> str:
    """"A–D" (os corredores do bloco, na ordem natural)."""
    names = sorted({data["rows"][ri]["aisle"] for ri in members}, key=_nat)
    return names[0] if len(names) == 1 else f"{names[0]}–{names[-1]}" if len(names) > 3 else ", ".join(names)


def _hit(rect: tuple, others: list) -> bool:
    return any(_overlap(rect, o) for o in others)


def _region(data: dict, g, members: set, base: tuple, along_o: str, clear: float) -> tuple:
    """A área do bloco aumentada até o que estiver em volta (outras fileiras e obstáculos a `clear` cm, para continuar
    havendo passagem; na transversal do sentido novo pode encostar na parede; ao longo, fica `clear` da parede para os
    corredores novos terem saída)."""
    L, W = data["L"], data["W"]
    others = [r[:4] for r in g.row_rects if r[4] not in members] + \
        [(o["x"], o["y"], o["w"], o["d"]) for o in data.get("obstacles") or []]
    x0, y0, x1, y1 = base[0], base[1], base[0] + base[2], base[1] + base[3]
    # eixo ao longo das fileiras NOVAS: X se along_o == "h"
    wall_x = clear if along_o == "h" else 0.0
    wall_y = clear if along_o == "v" else 0.0
    lim = {"x0": wall_x, "x1": L - wall_x, "y0": wall_y, "y1": W - wall_y}
    for ox, oy, ow, od in others:
        if oy < y1 - 1 and oy + od > y0 + 1:  # na faixa de Y: limita em X
            if ox + ow <= x0 + 1:
                lim["x0"] = max(lim["x0"], ox + ow + clear)
            elif ox >= x1 - 1:
                lim["x1"] = min(lim["x1"], ox - clear)
    nx0, nx1 = min(x0, lim["x0"]), max(x1, lim["x1"])  # (o que já está mais perto que `clear` não encolhe a área)
    for ox, oy, ow, od in others:
        if ox < nx1 - 1 and ox + ow > nx0 + 1:  # na faixa de X (já aumentada): limita em Y
            if oy + od <= y0 + 1:
                lim["y0"] = max(lim["y0"], oy + od + clear)
            elif oy >= y1 - 1:
                lim["y1"] = min(lim["y1"], oy - clear)
    ny0, ny1 = min(y0, lim["y0"]), max(y1, lim["y1"])
    return nx0, ny0, nx1 - nx0, ny1 - ny0


def _ends_open(g2, new_idx: set, data: dict) -> list:
    """Corredores novos sem nenhuma saída livre (as duas pontas dão em parede, fileira ou obstáculo)."""
    from services.branch_layout import MIN_PASSAGE

    L, W = data["L"], data["W"]
    blocks_ = [r[:4] for r in g2.row_rects] + [(o["x"], o["y"], o["w"], o["d"]) for o in data.get("obstacles") or []]
    shut = []
    for c in g2.corridors:
        if not set(c.rows) & new_idx:
            continue
        lo_c, hi_c = c.center - c.width / 2 + 1, c.center + c.width / 2 - 1
        ok = False
        for a0, a1 in ((c.lo - MIN_PASSAGE, c.lo), (c.hi, c.hi + MIN_PASSAGE)):
            box = (a0, lo_c, a1 - a0, hi_c - lo_c) if c.orient == "h" else (lo_c, a0, hi_c - lo_c, a1 - a0)
            inside = box[0] >= -1e-6 and box[1] >= -1e-6 and box[0] + box[2] <= L + 1e-6 and box[1] + box[3] <= W + 1e-6
            if inside and not _hit(box, blocks_):
                ok = True
                break
        if not ok:
            shut.append(c)
    return shut


def _pack(region: tuple, along_o: str, depth: float, aisle: float, back: float, seq: list) -> tuple:
    """Monta as fileiras no sentido `along_o` dentro de `region` (x, y, w, d): pares de fileiras frente a frente com um
    corredor de `aisle` (costas com costas a `back` uma da outra) e, se sobrar espaço, uma fileira sozinha com o seu
    corredor. As estantes (`seq` = [(Bay, largura, largura padrão da fileira)]) entram na ordem, uma fileira por vez;
    a primeira fileira fica do lado mais perto da referência. (linhas [(c0 local, face local, [(a0, a1, [itens])])],
    estantes que não couberam, comprimento livre por linha)."""
    rx, ry, rw, rd = region
    A, C = (rw, rd) if along_o == "h" else (rd, rw)
    lines = []
    c = 0.0
    while True:
        if c + 2 * depth + aisle <= C + 1e-6:
            lines += [(c, "+"), (c + depth + aisle, "-")]
            c += 2 * depth + aisle + back
        elif c + depth + aisle <= C + 1e-6:
            lines.append((c, "+"))
            break
        else:
            break
    out, k = [], 0
    for c0, face in lines:
        used, segs = 0.0, []
        while k < len(seq) and used + seq[k][1] <= A + 1e-6:
            b, w, bw = seq[k]
            if segs and segs[-1][2][-1][0].aisle == b.aisle and segs[-1][2][-1][2] == bw:
                segs[-1][2].append(seq[k])
                segs[-1][1] = used + w
            else:
                segs.append([used, used + w, [seq[k]]])
            used += w
            k += 1
        out.append((c0, face, segs, A - used))
    return out, seq[k:], A, C


def rotate_block(data: dict, g, members: list[int], aisle: float, fixed: Optional[dict] = None,
                 allow_loss: bool = False) -> tuple[Optional[dict], object]:
    """Gira o bloco de fileiras `members` para o outro sentido: a área do bloco (aumentada para o espaço livre em
    volta, se precisar) é montada de novo com fileiras no sentido oposto, corredores de `aisle` cm e a mesma
    profundidade; as estantes vão para as fileiras novas com o que está nelas (os endereços não mudam). Só serve se
    todas as estantes couberem — com `allow_loss`, as que não couberem saem (desmontadas).
    (nova planta, {"rotated", "lost", "extra", "rows", "region"}) ou (None, motivo)."""
    import statistics

    from services.branch_layout import build

    rows = data["rows"]
    mset = set(members)
    old_o = rows[members[0]]["orient"]
    new_o = "v" if old_o == "h" else "h"
    parts = [p for ri in members for p in _row_parts(g, ri)]
    if not parts:
        return None, _("o bloco não tem estantes")
    if any((p.bay.aisle, p.bay.bay) in (fixed or {}) for p in parts):
        return None, _("o bloco tem estante com posição fixa")
    rects = [g.row_rects[ri] for ri in members]
    x0, y0 = min(r[0] for r in rects), min(r[1] for r in rects)
    x1, y1 = max(r[0] + r[2] for r in rects), max(r[1] + r[3] for r in rects)
    depth = max(rows[ri]["depth"] for ri in members)
    k = "y" if old_o == "h" else "x"
    # costas com costas: o menor vão entre fileiras vizinhas do bloco que não formam corredor
    paired = {frozenset((i, j)) for i, j, _gp, _m in g.pairs}
    backs = []
    for a, b in zip(members, members[1:]):
        if frozenset((a, b)) not in paired:
            backs.append(max(0.0, rows[b][k] - (rows[a][k] + rows[a]["depth"])))
    back = min(backs) if backs else 0.0
    seq = []
    for ri in members:
        for p in _row_parts(g, ri):
            # com as duas colunas (a compartilhada sobra: a fileira montada fica um pouco mais curta)
            seq.append((p.bay, (p.bay.w or rows[ri]["bay_w"]) + 2 * p.bay.col, rows[ri]["bay_w"]))
    equips = [rows[ri].get("equip") for ri in members if rows[ri].get("equip")]
    equip = max(set(equips), key=equips.count) if equips else None
    ref = data["ref"]
    base = (x0, y0, x1 - x0, y1 - y0)
    tries = [base, _region(data, g, mset, base, new_o, aisle)]
    best = None
    for region in tries:
        lines, rest, A, C = _pack(region, new_o, depth, aisle, back, seq)
        if best is None or len(rest) < len(best[1]):
            best = (lines, rest, A, C, region)
        if not rest:
            break
    lines, rest, A, C, region = best
    if rest and not allow_loss:
        return None, _("não cabe: no outro sentido cabem {n} de {m} estantes do bloco", n=len(seq) - len(rest),
                       m=len(seq))
    if len(rest) == len(seq):
        return None, _("não cabe: nenhuma fileira no outro sentido")
    rx, ry, rw, rd = region
    # o lado mais perto da referência recebe as primeiras fileiras (transversal) e o início delas (ao longo)
    if new_o == "h":
        flip_c = abs(ref["y"] - (ry + rd)) < abs(ref["y"] - ry)
        flip_a = abs(ref["x"] - (rx + rw)) < abs(ref["x"] - rx)
    else:
        flip_c = abs(ref["x"] - (rx + rw)) < abs(ref["x"] - rx)
        flip_a = abs(ref["y"] - (ry + rd)) < abs(ref["y"] - ry)
    a_org, c_org = (rx, ry) if new_o == "h" else (ry, rx)
    nxt = max([r["id"] for r in rows] + [0]) + 1
    new_rows = [r for ri, r in enumerate(rows) if ri not in mset]
    first_new = len(new_rows)
    bw_all = statistics.median(rows[ri]["bay_w"] for ri in members)
    extra = 0
    for c0, face, segs, free in lines:
        extra += int(free // bw_all)
        if not segs:
            continue
        gc = (c_org + C - (c0 + depth)) if flip_c else (c_org + c0)
        gface = ("-" if face == "+" else "+") if flip_c else face
        for a0, a1, items in segs:
            ga = (a_org + A - a1) if flip_a else (a_org + a0)
            nr = {"id": nxt, "pair": 0, "flow": "", **({"equip": equip} if equip else {}),
                  "aisle": items[0][0].aisle, "side": "all", "bays": [it[0].bay for it in items],
                  "x": round(ga if new_o == "h" else gc, 1), "y": round(gc if new_o == "h" else ga, 1),
                  "orient": new_o, "rev": flip_a, "face": gface, "depth": round(depth, 1), "bay_w": items[0][2]}
            nxt += 1
            new_rows.append(nr)
    moved = set(range(first_new, len(new_rows)))
    why = _fits(data, new_rows, moved, g)
    if why:
        return None, why
    new = {**data, "rows": new_rows}
    g2 = build(new, g.bays)
    shut = _ends_open(g2, moved, data)
    if shut:
        return None, _("não serve: {n} corredor(es) novo(s) sem saída (as duas pontas dão em parede, fileira ou "
                       "obstáculo)", n=len(shut))
    lost = [(it[0].aisle, it[0].bay) for it in rest]
    rotated = [(b.aisle, b.bay) for b, _w, _bw in seq if (b.aisle, b.bay) not in set(lost)]
    if set(g2.placed) != set(g.placed) - set(lost) or g2.dup:
        return None, _("não cabe: as estantes não ficaram todas nas fileiras novas")
    return new, {"rotated": rotated, "lost": lost, "extra": extra if not rest else 0, "rows": len(moved),
                 "old_rows": len(members), "region": region, "orient": new_o}


def _nat(v: str):
    from services.layout_service import natural_key

    return natural_key(v)


def _unit_sig(data: dict, g, cor) -> tuple:
    rows = data["rows"]
    shapes = []
    for ri in sorted(set(cor.rows)):
        r = rows[ri]
        x, y, w, d, _ri = g.row_rects[ri]
        shapes.append((round(w if r["orient"] == "h" else d), round(r["depth"]), len(_row_parts(g, ri))))
    return (cor.orient, tuple(sorted(shapes)))


def swap_corridors(data: dict, g, demand: dict[int, float], dist_of: dict[int, float],
                   fixed: Optional[dict] = None) -> tuple[Optional[dict], list]:
    """Troca de corredores: dentro de cada grupo de corredores de mesmo formato, os de mais saídas (`demand`, por
    índice de corredor) vão para as posições mais perto da referência (`dist_of`). Uma fileira só pode estar num
    corredor. (nova planta ou None se nada muda, [(de, para)] em letras)."""
    rows = data["rows"]
    owner: dict[int, int] = {}
    for c in g.corridors:
        for ri in c.rows:
            owner.setdefault(ri, c.index)
    units = [c for c in g.corridors if c.rows and all(owner.get(ri) == c.index for ri in c.rows)
             and len(set(c.rows)) == len(c.rows)
             and not any((p.bay.aisle, p.bay.bay) in (fixed or {}) for ri in c.rows for p in _row_parts(g, ri))]
    # (corredor com estante de posição fixa não troca de lugar)
    groups: dict[tuple, list] = {}
    for c in units:
        groups.setdefault(_unit_sig(data, g, c), []).append(c)
    new_rows = copy.deepcopy(rows)
    moves = []
    label_keys = ("aisle", "side", "bays", "rev", "both")

    def ordered(c):  # fileiras do corredor na ordem transversal (para casar as fileiras de dois corredores)
        return sorted(set(c.rows), key=lambda ri: (rows[ri]["y"] if c.orient == "h" else rows[ri]["x"]))

    def name(c):  # as estantes do corredor: "A 01–19 | A 02–20"
        out = []
        for ri in ordered(c):
            ps = _row_parts(g, ri)
            if ps:
                bs = sorted((p.bay.bay for p in ps), key=_nat)
                out.append(f"{rows[ri]['aisle']} {bs[0]}–{bs[-1]}" if len(bs) > 1 else f"{rows[ri]['aisle']} {bs[0]}")
        return " | ".join(out)

    for cs in groups.values():
        if len(cs) < 2:
            continue
        spots = sorted(cs, key=lambda c: dist_of.get(c.index, math.inf))  # posições: da mais perto à mais longe
        busy = sorted(cs, key=lambda c: (-demand.get(c.index, 0.0), dist_of.get(c.index, math.inf)))
        for spot, src in zip(spots, busy):
            if spot is src:
                continue
            for ri_dst, ri_src in zip(ordered(spot), ordered(src)):
                sr = rows[ri_src]
                parts = _row_parts(g, ri_src)
                lab = {k: sr.get(k) for k in label_keys if k in sr}
                lab["bays"] = [p.bay.bay for p in parts]  # lista fixa, na ordem da planta
                lab["rev"] = False
                for k in label_keys:
                    new_rows[ri_dst].pop(k, None)
                new_rows[ri_dst].update({k: v for k, v in lab.items() if v not in (None, False) or k == "rev"})
            moves.append((name(src), name(spot)))
    if not moves:
        return None, []
    return {**data, "rows": new_rows}, moves


def _stock(db, branch_id: int, wid: Optional[int]) -> list:
    from sqlalchemy import select

    from models import Product, StockItem, StorageLocation
    from services.addressing import scope_filter

    return list(db.execute(scope_filter(select(Product.sku, StorageLocation.aisle, StorageLocation.bay,
                                               StorageLocation.address, StockItem.quantity, StorageLocation.id)
                                        .join(StockItem, StockItem.product_id == Product.id)
                                        .join(StorageLocation, StorageLocation.id == StockItem.location_id)
                                        .where(StockItem.quantity >= 0), branch_id, wid)))


def _nodes(db, g, branch_id: int, wid: Optional[int], stock: list, gold: dict, assign: Optional[dict]) -> dict:
    """SKU -> paradas na geometria `g`: onde o SKU está hoje (`stock`) ou na proposta (`assign`)."""
    import dataclasses

    from services.branch_layout import mark_back

    mark_back(db, g, branch_id, wid)
    if assign is not None:
        from routers.layout import assign_nodes

        return assign_nodes(db, g, branch_id, wid, assign)
    nodes: dict[str, list] = {}
    zero: dict[str, list] = {}
    for sku, a, bay, addr, qty, lid in stock:
        n = g.node(a, bay, addr)
        if n is not None:
            (nodes if qty and qty > 0 else zero).setdefault(sku, []).append(dataclasses.replace(n, key=addr, gold=gold.get(lid)))
    for sku, ns in zero.items():
        nodes.setdefault(sku, ns)
    return nodes


def _corridor_demand(g, nodes: dict, sample: list, start) -> tuple[dict, dict]:
    """Saídas por corredor (cada linha conta no corredor do endereço mais perto da referência) e a distância da
    referência até o meio de cada corredor."""
    from services.route_sim import dist

    best = {}
    for sku, ns in nodes.items():
        if ns:
            best[sku] = min(ns, key=lambda n: dist(start, n))
    demand: dict[int, float] = {}
    for o in sample:
        for sku in o[1]:
            n = best.get(sku)
            if n is not None and n.corridor is not None:
                demand[n.corridor] = demand.get(n.corridor, 0.0) + 1
    by_c: dict[int, list] = {}
    for n in g.nodes.values():
        by_c.setdefault(n.corridor, []).append(dist(start, n))
    dist_of = {c: sum(v) / len(v) for c, v in by_c.items() if v}
    return demand, dist_of


def _lateral_info(db, branch_id: int, wid: Optional[int]):
    """Para comparar as laterais: {(corredor, estante): (peças de UMA lateral, tipo que compartilha, profundidade)} e
    as peças (código, nome, custo)."""
    from sqlalchemy import select

    from models import BayStructure, StructureKind, StructurePiece, StructureType
    from services.structure_kinds import composition, side_pieces

    kinds = {k.id: k for k in db.scalars(select(StructureKind))}
    info = {}
    for link, st in db.execute(select(BayStructure, StructureType).join(StructureType, StructureType.id == BayStructure.structure_type_id)
                               .where(BayStructure.branch_id == branch_id,
                                      BayStructure.warehouse_id.is_(None) if wid is None else BayStructure.warehouse_id == wid)):
        k = kinds.get(st.kind_id)
        side = side_pieces(composition(k)) if k is not None else {}
        if k is not None and k.shared_sides and side:
            info[(link.aisle, link.bay)] = (side, k.id, float(st.depth))
    return info, {p.id: p for p in db.scalars(select(StructurePiece))}


def lateral_delta(db, branch_id: int, wid: Optional[int], g_before, g_after, info=None) -> Optional[dict]:
    """Laterais (colunas / quadros de montantes) a mais ou a menos na variação: estantes vizinhas que compartilhavam a
    lateral e deixam de ser vizinhas (passagem no meio) precisam de uma lateral a mais; as que passam a ser vizinhas
    devolvem uma. None = nada muda (ou nenhum tipo compartilha a lateral)."""
    from services.structure_service import bay_neighbors

    info, pieces = info or _lateral_info(db, branch_id, wid)
    if not info:
        return None

    def shared(pairs) -> set:
        out = set()
        for a, b in pairs:
            if a in info and b in info and info[a][1] == info[b][1] and abs(info[a][2] - info[b][2]) < 1.0:
                out.add(tuple(sorted((a, b))))
        return out

    before = shared(bay_neighbors(db, branch_id, wid, g_before)[0])
    after = shared(bay_neighbors(db, branch_id, wid, g_after)[0])
    lost, gained = before - after, after - before
    if not lost and not gained:
        return None
    qty: dict[int, float] = {}
    for pair, sign in [(p, 1) for p in lost] + [(p, -1) for p in gained]:
        for pid, q in info[pair[0]][0].items():
            qty[pid] = qty.get(pid, 0.0) + sign * q
    rows = [{"code": pieces[p].code if p in pieces else str(p), "name": pieces[p].name if p in pieces else "", "qty": q,
             "cost": q * float(pieces[p].cost) if p in pieces and pieces[p].cost is not None else None}
            for p, q in sorted(qty.items()) if abs(q) > 1e-9]
    costs = [r["cost"] for r in rows if r["cost"] is not None]

    def code(p):
        return pieces[p].code if p in pieces else str(p)

    def names(pairs):  # [{"a": "A-05", "b": "A-06", "pieces": "1× MT-300, …"}] na ordem natural (plano de obra)
        out = []
        for pr in pairs:
            a, b = sorted((f"{x}-{y}" for x, y in pr), key=_nat)
            out.append({"a": a, "b": b, "pieces": ", ".join(f"{fmt_num(q)}× {code(p)}"
                                                            for p, q in sorted(info[pr[0]][0].items()) if q)})
        return sorted(out, key=lambda x: (_nat(x["a"]), _nat(x["b"])))

    return {"sides": len(lost) - len(gained), "pieces": rows, "cost": sum(costs) if costs else None,
            "pairs": {"lost": names(lost), "gained": names(gained)}}


def _aisle_variants(data: dict, g, fixed, variants: list, measure, door_block) -> None:
    """Variações "corredores na largura mínima do equipamento" (estreitar e alargar) e "só alargar os abaixo do
    mínimo" — a 2ª só quando há corredor abaixo do mínimo e ela difere da 1ª."""
    from services import app_settings
    from services.branch_layout import EQUIP_LABELS

    mins, dflt = app_settings.aisle_mins(), app_settings.default_equip()
    rows = data["rows"]
    done = []
    for mode, label in (("both", _("Corredores na largura mínima do equipamento")),
                        ("widen", _("Alargar só os corredores abaixo do mínimo do equipamento"))):
        new, info = resize_aisles(data, g, mins, dflt, fixed, mode)
        if new is None:
            if mode == "both" or info != _("nenhum corredor está abaixo da largura mínima do equipamento"):
                variants.append({"label": label, "error": info})
            continue
        if any(new["rows"] == d["rows"] for d in done):
            continue  # igual à anterior (todos os ajustes eram para alargar)
        done.append(new)
        wv, g_new = measure(new)
        blocked = door_block(g_new)
        if blocked:
            variants.append({"label": label, "error": blocked})
            continue
        narrow = [c for c in info["changes"] if c["to"] < c["from"]]
        wide = [c for c in info["changes"] if c["to"] > c["from"]]
        what = [_("{n} corredor(es) estreitado(s) e {m} alargado(s); {r} fileira(s) com {b} estante(s) andam na "
                  "transversal (as estantes vão com o que está nelas).", n=len(narrow), m=len(wide), r=info["rows"],
                  b=info["bays"])]
        for c in sorted(info["changes"], key=lambda c: c["to"] - c["from"])[:12]:
            a, b = c["rows"]
            what.append(_("Corredor {a} | {b}: {f} m → {t} m ({e})", a=rows[a]["aisle"], b=rows[b]["aisle"],
                          f=fmt_num(c["from"] / 100, 2), t=fmt_num(c["to"] / 100, 2), e=_(EQUIP_LABELS[c["equip"]])))
        if len(info["changes"]) > 12:
            what.append(_("… e mais {n} corredor(es).", n=len(info["changes"]) - 12))
        extra = None
        if info["freed"] > 0:
            what.append(_("Libera {m} m na transversal (somando os corredores).", m=fmt_num(info["freed"] / 100, 1)))
            extra = extra_rows(data, g, info["freed_block"], mins, dflt)
            if extra and extra["double"]:
                what.append(_("Estimativa: no maior trecho liberado ({m} m) cabem {n} fileira(s) dupla(s) a mais com "
                              "corredor ({e}) — cerca de {b} estante(s) novas, da profundidade e do comprimento "
                              "típicos da planta.", m=fmt_num(info["freed_block"] / 100, 1), n=extra["double"],
                              e=_(EQUIP_LABELS[dflt]), b=extra["bays"]))
        elif info["freed"] < 0:
            what.append(_("Ocupa mais {m} m na transversal (alargar exige espaço).", m=fmt_num(-info["freed"] / 100, 1)))
        variants.append({"label": label, "data": new, **wv, "what": what, "aisles": {
            "narrowed": len(narrow), "widened": len(wide), "rows": info["rows"], "bays": info["bays"],
            "freed_m": round(info["freed"] / 100, 2), "extra": extra}})


def _rot_aisle(data: dict, g, members: list[int], mins: dict, dflt: str) -> float:
    """Largura dos corredores do bloco girado: a de hoje (a mediana dos corredores do bloco), nunca abaixo do mínimo do
    equipamento que anda nele."""
    import statistics

    rows = data["rows"]
    mset = set(members)
    gaps = [gp for i, j, gp, _m in g.pairs if i in mset and j in mset]
    eqs = {rows[ri].get("equip") or dflt for ri in members}
    need = max(mins.get(e, 0.0) for e in eqs)
    return max(statistics.median(gaps) if gaps else need, need)


def _rotate_variants(data: dict, g, fixed, variants: list, measure, door_block, demand: dict, base_walk: dict,
                     allow_loss: bool, addr_count: dict, stop: Callable) -> Optional[dict]:
    """Variações "girar o bloco X para o outro sentido" (um bloco por vez, os de mais saídas) e a combinação gulosa
    dos giros que melhoram o trajeto. Retorna a melhor variação de giro (para combinar com a troca de corredores)."""
    from services import app_settings
    from services.branch_layout import build

    mins, dflt = app_settings.aisle_mins(), app_settings.default_equip()
    rows = data["rows"]
    n_addr = lambda keys: sum(addr_count.get((app_settings.canon(a), app_settings.canon(b)), 0) for a, b in keys)  # noqa: E731
    corr_of = {}  # fileira -> corredores
    for c in g.corridors:
        for ri in c.rows:
            corr_of.setdefault(ri, set()).add(c.index)
    bl = [m for m in blocks(data, g) if any(_row_parts(g, ri) for ri in m)]
    score = lambda m: sum(demand.get(c, 0.0) for c in set().union(*(corr_of.get(ri, set()) for ri in m)))  # noqa: E731
    bl.sort(key=lambda m: (-score(m), -len(m)))
    base = base_walk.get("opt_avg")
    singles = []

    def describe(d0, members, info, label):
        n_rot, lost = len(info["rotated"]), info["lost"]
        what = [_("Desmontar as {b} estante(s) do bloco ({r} fileira(s) no sentido {a}) e remontá-las em {n} fileira(s) no "
                  "sentido {o}, com o que está nelas (os endereços não mudam).", b=n_rot + len(lost), r=info["old_rows"],
                  a=axis_name(d0["rows"][members[0]]["orient"]), n=info["rows"], o=axis_name(info["orient"]))]
        if lost:
            pos = n_addr(lost)
            what.append(_("Não cabem {n} estante(s) ({p} endereço(s)): saem da planta e o que está nelas precisa de outro "
                          "lugar — os SKUs delas ficam fora da medição do trajeto.", n=len(lost), p=pos))
        elif info["extra"]:
            what.append(_("Sobra espaço para cerca de {n} estante(s) a mais nas fileiras novas.", n=info["extra"]))
        return {"label": label, "what": what, "rotated": [list(k) for k in info["rotated"]],
                "lost": [list(k) for k in lost],
                "rotate": {"remount": n_rot, "lost": len(lost), "lost_addr": n_addr(lost),
                           "extra": info["extra"], "rows": info["rows"]}}

    def run(d0, g0, members, label):
        new, info = rotate_block(d0, g0, members, _rot_aisle(d0, g0, members, mins, dflt), fixed, allow_loss)
        if new is None:
            return {"label": label, "error": info}, None, None
        wv, g_new = measure(new)
        if not wv or wv.get("opt_avg") is None or math.isinf(wv["opt_avg"]):
            return {"label": label, "error": _("não serve: algum endereço ficaria sem acesso pelos corredores")}, None, None
        blocked = door_block(g_new)
        if blocked:
            return {"label": label, "error": blocked}, None, None
        v = {**describe(d0, members, info, label), "data": new, **wv}
        return v, new, info

    for members in bl[:ROT_MAX_BLOCKS]:
        if stop():
            break
        n_b = sum(len(_row_parts(g, ri)) for ri in members)
        label = _("Girar o bloco {name} ({r} fileira(s), {b} estante(s)) para o sentido {o}", name=block_name(data, members),
                  r=len(members), b=n_b, o=axis_name("v" if rows[members[0]]["orient"] == "h" else "h"))
        v, new, info = run(data, g, members, label)
        variants.append(v)
        if new is not None:
            singles.append((v, [rows[ri]["id"] for ri in members]))
    # combinação gulosa: os giros que melhoram, do melhor para o pior, enquanto continuarem melhorando e cabendo
    good = sorted([(v, ids) for v, ids in singles if base is not None and v["opt_avg"] < base and not v["lost"]],
                  key=lambda t: t[0]["opt_avg"])
    best = min((v for v, _ids in singles if not v["lost"]), key=lambda v: v["opt_avg"], default=None)
    if len(good) >= 2 and not stop():
        cur_v, cur_d = good[0][0], good[0][0]["data"]
        names = [block_name(data, [i for i, r in enumerate(rows) if r["id"] in set(good[0][1])])]
        rot_all = list(cur_v["rotated"])
        extra = cur_v["rotate"]["extra"]
        for v1, ids in good[1:]:
            if stop():
                break
            g_cur = build(cur_d, g.bays)
            members = [i for i, r in enumerate(cur_d["rows"]) if r["id"] in set(ids)]
            if len(members) != len(ids):
                continue
            v2, new, info = run(cur_d, g_cur, members, "")
            if new is None or v2["opt_avg"] >= cur_v["opt_avg"] or v2["lost"]:
                continue
            cur_v, cur_d = v2, new
            names.append(block_name(data, [i for i, r in enumerate(rows) if r["id"] in set(ids)]))
            rot_all += v2["rotated"]
            extra += v2["rotate"]["extra"]
        if len(names) >= 2:
            label = _("Girar os blocos {names} para o outro sentido", names=" + ".join(names))
            combo = {**cur_v, "label": label, "rotated": rot_all,
                     "rotate": {"remount": len(rot_all), "lost": 0, "lost_addr": 0, "extra": extra, "rows": None},
                     "what": [_("Girar {n} blocos de fileiras para o outro sentido ({names}); os demais ficam como estão. "
                                "{b} estante(s) a desmontar e remontar, com o que está nelas.", n=len(names),
                                names=", ".join(names), b=len(rot_all))]}
            variants.append(combo)
            if best is None or combo["opt_avg"] < best["opt_avg"]:
                best = combo
    return best


def propose_branch(db, branch_id: int, wid: Optional[int], assign: Optional[dict] = None, gap: float = PASSAGE_CM,
                   progress: Optional[Callable] = None, cancelled: Optional[Callable] = None,
                   allow_loss: bool = False) -> dict:
    """Variações da planta desenhada (passagens transversais, troca de corredores e as duas, largura dos corredores e
    giro de blocos de fileiras para o outro sentido) medidas pelos pedidos do histórico. `assign` (SKU -> [(endereço,
    un.)]) = os SKUs na proposta do otimizador; None = onde estão hoje. `allow_loss`: aceita giros em que nem todas as
    estantes do bloco cabem (as que sobram saem da planta, com o saldo)."""
    from sqlalchemy import select

    from models import PickHistory
    from services.branch_layout import address_golden, build, clean, get_layout, scope_bays
    from services.route_sim import simulate

    prog = progress or (lambda *_a: None)
    stop = cancelled or (lambda: False)
    lay = get_layout(db, branch_id, wid)
    if lay is None or not (lay.data or {}).get("rows"):
        return {"error": _("Esta filial ainda não tem planta desenhada.")}
    h = db.scalar(select(PickHistory).where(PickHistory.branch_id == branch_id))
    sample = _subsample((h.data or {}).get("sample") or []) if h else []
    if not sample:
        return {"error": _("A proposta usa a amostra de pedidos do histórico de saídas da filial (aba Pedidos). Envie o "
                           "histórico na etapa Posição pela saída.")}
    data = clean(lay.data)
    from services.bay_locks import fixed_bays

    fixed = fixed_bays(db, branch_id, wid)  # estantes com posição fixa não andam
    bays = scope_bays(db, branch_id, wid)
    stock = _stock(db, branch_id, wid)
    gold = address_golden(db, branch_id, wid)

    def measure(d: dict) -> tuple[dict, object]:
        g2 = build(d, bays, with_net=True)
        nodes = _nodes(db, g2, branch_id, wid, stock, gold, assign)
        return _walk(simulate(sample, nodes, g2.ref_node())), g2

    def door_block(g2) -> str:
        """Porta de giro que passaria a bater em algo na variação (a que já batia na planta atual não conta)."""
        new = [dr for dr in g2.doors if dr["hit"] and dr["bay"] not in base_hits]
        if not new:
            return ""
        more = _(" e mais {n}", n=len(new) - 1) if len(new) > 1 else ""
        return _("não serve: a porta de {bay} bateria em {what} ao abrir{more}", bay=new[0]["bay"], what=new[0]["hit"], more=more)

    steps = 8
    prog(0, steps, _("Medindo a planta atual"))
    w0, g = measure(data)
    base_hits = {dr["bay"] for dr in g.doors if dr["hit"]}
    if not w0:
        return {"error": _("Nenhum pedido da amostra tem SKUs em estantes da planta.")}
    variants = [{"label": _("Planta atual"), "current": True, "data": data, **w0, "what": []}]
    lat_info = _lateral_info(db, branch_id, wid)  # laterais compartilhadas entre estantes vizinhas (peças)
    tried: list[tuple] = []
    orients = sorted({r["orient"] for r in data["rows"]})
    for orient in orients:
        rr = [g.row_rects[i] for i, r in enumerate(data["rows"]) if r["orient"] == orient]
        lo = min((x if orient == "h" else y) for x, y, w, d, _i in rr)
        hi = max((x + w if orient == "h" else y + d) for x, y, w, d, _i in rr)
        if hi - lo < 4 * gap:
            continue
        for cuts in ([lo + (hi - lo) / 3], [lo + (hi - lo) / 2], [lo + 2 * (hi - lo) / 3],
                     [lo + (hi - lo) / 3, lo + 2 * (hi - lo) / 3]):
            tried.append((orient, cuts))
    best_pass = None
    for k, (orient, cuts) in enumerate(tried):
        if stop():
            break
        prog(1 + k * 3 // max(1, len(tried)), steps, _("Testando passagens transversais"))
        new, why = add_passages(data, g, orient, cuts, gap, fixed)
        where = ", ".join(f"{fmt_num(c / 100, 1)} m" for c in cuts)
        axis = "X" if orient == "h" else "Y"
        label = _("{n} passagem(ns) transversal(is) de {gap} m em {axis} = {where}", n=len(cuts), gap=fmt_num(gap / 100),
                  axis=axis, where=where)
        if new is None:
            if moved_any(why):
                variants.append({"label": label, "error": why})
            continue
        wv, g_new = measure(new)
        blocked = door_block(g_new)
        if blocked:
            variants.append({"label": label, "error": blocked})
            continue
        v = {"label": label, "data": new, **wv, "orient": orient, "cuts": cuts,
             "what": [_("Abrir {n} passagem(ns) de {gap} m atravessando as fileiras ao longo de {axis}, em {where}; as "
                        "estantes depois de cada passagem andam {gap} m.", n=len(cuts), gap=fmt_num(gap / 100), axis=axis,
                        where=where)]}
        variants.append(v)
        if v.get("opt_avg") is not None and (best_pass is None or v["opt_avg"] < best_pass["opt_avg"]):
            best_pass = v
    base_nodes = _nodes(db, g, branch_id, wid, stock, gold, assign)
    demand, dist_of = _corridor_demand(g, base_nodes, sample, g.ref_node())
    if not stop():
        prog(4, steps, _("Testando troca de corredores"))
        new, moves = swap_corridors(data, g, demand, dist_of, fixed)
        blocked = door_block(build(new, bays)) if new is not None else ""
        if new is not None and blocked:
            variants.append({"label": _("Troca de corredores ({n} mudança(s))", n=len(moves)), "error": blocked})
        elif new is not None:
            wv, _g = measure(new)
            what = [_("Trocar as estantes de lugar (com o que está nelas), os corredores com mais saídas mais perto da "
                      "referência.")]
            mv = [list(m) for m in moves]  # a tela mostra a lista recolhível: "A vai para o lugar de B"
            variants.append({"label": _("Troca de corredores ({n} mudança(s))", n=len(moves)), "data": new, **wv,
                             "what": what, "moves": mv, "swap": True})
            if best_pass is not None and not stop():
                prog(5, steps, _("Testando troca de corredores + passagem"))
                g_sw = build(new, bays)
                orient, cuts = best_pass["orient"], best_pass["cuts"]
                both, why = add_passages(new, g_sw, orient, cuts, gap, fixed)
                if both is not None and not door_block(build(both, bays)):
                    wb, _g = measure(both)
                    variants.append({"label": _("Troca de corredores + {label}", label=best_pass["label"]), "data": both,
                                     **wb, "what": what + best_pass["what"], "moves": mv})
        else:
            variants.append({"label": _("Troca de corredores"), "error": _("nenhuma troca ajuda: os corredores de mesmo "
                                                                           "formato já estão na ordem das saídas, ou não há "
                                                                           "corredores de mesmo formato (os corredores com "
                                                                           "estante de posição fixa ficam de fora)")})
    if not stop():
        prog(6, steps, _("Testando a largura dos corredores"))
        _aisle_variants(data, g, fixed, variants, measure, door_block)
    if not stop():
        prog(7, steps, _("Testando o giro de blocos de fileiras para o outro sentido"))
        best_rot = _rotate_variants(data, g, fixed, variants, measure, door_block, demand, w0, allow_loss,
                                    _addr_count(db, branch_id, wid), stop)
        if best_rot is not None and not stop():  # o melhor giro + a troca de corredores na planta girada
            g_rot = build(best_rot["data"], bays, with_net=True)
            d2, dist2 = _corridor_demand(g_rot, _nodes(db, g_rot, branch_id, wid, stock, gold, assign), sample,
                                         g_rot.ref_node())
            sw, mv2 = swap_corridors(best_rot["data"], g_rot, d2, dist2, fixed)
            if sw is not None and not door_block(build(sw, bays)):
                wsw, _g = measure(sw)
                variants.append({**best_rot, "label": _("{label} + troca de corredores", label=best_rot["label"]),
                                 "data": sw, **wsw, "moves": [list(m) for m in mv2],
                                 "what": best_rot["what"] + [_("Depois, trocar as estantes de lugar entre os corredores "
                                                               "de mesmo formato (os de mais saídas mais perto da "
                                                               "referência).")]})
    for v in variants:  # passagem no meio de estantes que compartilham a lateral: laterais a mais (peças)
        if v.get("data") is not None and not v.get("current") and not v.get("error"):
            v["laterals"] = lateral_delta(db, branch_id, wid, g, build(v["data"], bays), lat_info)
    rank(variants, "opt_avg")
    prog(steps, steps, _("Pronto"))
    return {"variants": variants, "key": "opt_avg", "orders": len(sample), "basis": "proposal" if assign else "stock",
            "branch_id": branch_id, "warehouse_id": wid, "partial": bool(stop()), "allow_loss": allow_loss}


def _addr_count(db, branch_id: int, wid: Optional[int]) -> dict:
    """Endereços por estante: {(corredor, estante): n}."""
    from sqlalchemy import func, select

    from models import StorageLocation
    from services.addressing import scope_filter
    from services.app_settings import canon

    out: dict[tuple, int] = {}
    for a, b, n in db.execute(scope_filter(
            select(StorageLocation.aisle, StorageLocation.bay, func.count(StorageLocation.id))
            .group_by(StorageLocation.aisle, StorageLocation.bay), branch_id, wid)):
        k = (canon(a or ""), canon(b or ""))
        out[k] = out.get(k, 0) + n
    return out
