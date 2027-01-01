"""
Separação (caminhada, zona de ouro da pega e tempo) no motor exato do pool (services/or_engine.solve_pool).

`SlotCost` dá o peso de cada endereço para cada SKU. `improve_by_parts` melhora o plano da heurística por partes, cada uma
resolvida pelo solver: em escopos grandes o modelo completo não termina no tempo limite, e as partes já acham as trocas de
lugar que a heurística (um SKU por vez) não vê.
"""
from __future__ import annotations

import math
import random
import time

from services import solve_control
from services.bin_optimizer import CRITERIA

SLOT_KEYS = ("ease", "walk", "pick", "time")
PART_SKUS = (5, 8, 14, 24)  # SKUs por parte: começa com partes pequenas (rápidas) e cresce quando param de melhorar
PART_STALL = 25  # partes seguidas sem melhora em cada tamanho
PART_MORE = 40  # sem limite de tempo: um tamanho a mais, e mais partes sem melhora antes de crescer (1 a cada 8 SKUs)
PART_STALL_MAX = 300
MAIN_SHARE = 0.7  # com tolerância: parte do tempo para o critério principal; no resto, ele só não pode passar dela
PART_SECONDS = 2.0  # tempo máximo de cada parte
MAX_OBJECTIVE = 2 ** 50  # os critérios entram num objetivo só enquanto os pesos couberem aqui


class SlotCost:
    """Separação no modelo do pool: a procura de cada SKU × a nota do endereço de cada unidade dele.

    - "ease": a mesma nota que a heurística usa (caminhada + o que vale a pega fora da zona de ouro), que já segue o
      objetivo escolhido (ver routers/optimization._pool_run);
    - "walk", "pick" e "time": os desempates (metros, parcela fora da zona de ouro e segundos por saída).

    Endereço sem posição conhecida vale a pior nota do escopo. Os pares que saem juntos não entram (a distância entre
    dois SKUs depende da escolha dos dois)."""

    SCALE = 10 ** 7  # valor médio por saída -> inteiro

    def __init__(self, slotting: dict, skus: list):
        self.pop = {s: float(slotting["pop"].get(s) or 0) for s in skus}
        self.total = sum(self.pop.values())
        geo = slotting.get("geo") or {}
        v, gold_s = slotting.get("v", 1.0), slotting.get("gold_s", 5.0)
        out = lambda g: 1.0 if g.golden is False else 0.0  # noqa: E731
        self.cost = {"ease": {l: g.ease for l, g in geo.items()}, "walk": {l: g.walk_m for l, g in geo.items()},
                     "pick": {l: out(g) for l, g in geo.items()},
                     "time": {l: g.walk_m / v + gold_s * out(g) for l, g in geo.items()}}
        self.worst = {c: max(d.values(), default=0.0) for c, d in self.cost.items()}

    def at(self, c: str, l) -> float:
        return self.cost[c].get(l, self.worst[c])

    def coef(self, c: str, s_: str, l, need: int) -> int:
        """Peso inteiro de uma unidade do SKU no endereço."""
        return int(round(self.SCALE * self.pop[s_] / self.total / need * self.at(c, l)))

    def metrics(self, res) -> dict:
        """Valor médio por saída de cada critério num resultado (sobre as unidades planejadas); a pega, em %."""
        return {c: round((100 if c == "pick" else 1) * sum(self.pop.get(p.sku, 0.0) / p.needed * n * self.at(c, b.location_id)
                             for p in res.plans if p.needed for b, n in p.allocations) / self.total, 3) for c in SLOT_KEYS}


def slot_priority(prm, prio: list) -> list:
    """Ordem dos critérios com a posição pela saída: no objetivo de separação ela vem primeiro; nos outros, depois do
    objetivo e dos desempates escolhidos. Os desempates de separação ficam onde o usuário pôs."""
    from services.pool_optimizer import OBJ_TB, SLOT_CRITERIA, SLOT_OBJECTIVES

    main = "ease" if prm.objective in SLOT_OBJECTIVES else prio[0]
    own = OBJ_TB.get(prm.objective)
    chosen = [c for c in dict.fromkeys(prm.priority or []) if (c in CRITERIA or c in SLOT_CRITERIA) and c not in (main, own)]
    return list(dict.fromkeys([main] + chosen + ["ease"] + [c for c in ["changes", "bins", "volume", "width", "cost"]]))


def improve_by_parts(S, needs, caps, cap_of, groups, start, orig, prio, slot, unit_w, prm, scale, budget, tol: float = 0.0,
                     show=None, heur=None) -> bool:
    """A cada vez, escolhe alguns SKUs, libera as bins deles e as livres de alguns endereços, e o solver acha o melhor
    lugar para todos juntos; o resto do plano fica parado. Muda `start` ((sku, grupo) -> [unidades, bins]) só quando
    melhora os critérios na ordem de `prio`. `budget` = segundos (None = até parar de melhorar). Com `tol`, uma 2ª fase
    melhora os critérios seguintes deixando o principal piorar até essa fração. Retorna se melhorou."""
    ctl = solve_control.current()
    t0 = time.monotonic()
    t_end = t0 + budget if budget is not None else math.inf
    mix = prm.mix_skus
    at: dict[str, dict] = {d.sku: {} for d in S}
    for (s_, g), x in start.items():
        if s_ in at:
            at[s_][g] = tuple(x)
    free = list(at)
    lack = lambda s_: needs[s_] - sum(n for n, _k in at[s_].values())  # noqa: E731 (unidades sem bin)

    def load(s_, g, n, k) -> int:
        """Quanto n unidades em k bins ocupam do grupo: frações de bin (SKUs misturados) ou bins inteiras."""
        return n * (scale // cap_of(s_, g)) if mix else k
    size = {g: len(bs) * (scale if mix else 1) for g, bs in groups.items()}
    used = dict.fromkeys(groups, 0)
    for s_, now in at.items():
        for g, (n, k) in now.items():
            used[g] += load(s_, g, n, k)
    of_loc: dict = {}  # endereço -> grupos
    for g in groups:
        of_loc.setdefault(g[0], []).append(g)
    main = next(c for c in prio if c in SLOT_KEYS)
    locs = sorted(of_loc, key=lambda l: (slot.at(main, l), l))
    rank = {l: i for i, l in enumerate(locs)}
    rg = random.Random(0)
    # os mais procurados por unidade têm mais a ganhar: entram em mais partes
    heavy = [slot.pop[s_] ** 0.5 + 1e-9 for s_ in free]
    first = prio[1]  # o critério principal (o 0 é guardar tudo)
    whole = sum(needs[s_] for s_ in free)

    def total() -> int:
        """Valor do critério principal no plano inteiro, na unidade do modelo."""
        if first in SLOT_KEYS:
            return sum(slot.coef(first, s_, g[0], needs[s_]) * n for s_, now in at.items() for g, (n, _k) in now.items())
        if first == "changes":
            return -sum(int(min(n, orig.get((s_, g), 0))) for s_, now in at.items() for g, (n, _k) in now.items())
        return sum(unit_w[first](g) * (-(-v // scale) if mix else v) for g, v in used.items())

    if ctl is not None:
        ctl.begin([first], show or (lambda _c, v: v), heur or {}, "parts")
        ctl.start_stage(0, None)
        ctl.solution(total())
    sizes = PART_SKUS if budget is not None else (*PART_SKUS, PART_MORE)
    limit = PART_STALL if budget is not None else min(PART_STALL_MAX, max(PART_STALL, len(free) // 8))
    better = False
    phases = [(prio, t0 + budget * MAIN_SHARE if budget is not None and tol else t_end, False)]
    if tol:
        phases.append(([c for c in prio if c != first], t_end, True))
    for order_, end, loose in phases:
        top = None  # 2ª fase: até onde o critério principal pode ir
        if loose:
            best = total()
            top = best + int(tol * max(0, best + (whole if first == "changes" else 0)) + 1e-9)
        stall, level = 0, 0
        while time.monotonic() < end - 0.05:
            if ctl is not None:
                ctl.check()
                if ctl.finish:
                    break
            if stall >= limit:
                stall, level = 0, level + 1
                if level == len(sizes):
                    break
            n_sel = sizes[level]
            # os SKUs: vizinhos na ordem dos endereços e outros ao acaso; os endereços: os deles e alguns com bin livre
            order = sorted(free, key=lambda s_: min((rank[g[0]] for g in at[s_]), default=0))
            near = n_sel // 2 if rg.random() < 0.5 else max(1, n_sel // 6)
            lo = max(0, rg.randrange(len(order)) - near // 2)
            sel = sorted(set(order[lo: lo + near]) | set(rg.choices(free, heavy, k=n_sel - near)))
            out = [s_ for s_ in free if lack(s_)]
            if out and rg.random() < 0.7:  # quem está sem bin entra primeiro: guardar tudo vem antes de qualquer critério
                sel = sorted({*sel[:max(1, n_sel - 2)], *rg.sample(out, min(len(out), 2))})
            rest = dict(used)
            for s_ in sel:
                for g, (n, k) in at[s_].items():
                    rest[g] -= load(s_, g, n, k)
            open_l = [l for l in locs if any(used[g] < size[g] for g in of_loc[l])]
            ls = {g[0] for s_ in sel for g in at[s_]} | set(open_l[:12]) | set(rg.sample(open_l, min(len(open_l), 24)))
            new = _solve_part(sel, [g for l in sorted(ls) for g in of_loc[l]], at, rest, used, size, needs, caps, cap_of,
                              groups, orig, order_, slot, unit_w, prm, scale, min(PART_SECONDS, end - time.monotonic()),
                              (first, top - total()) if top is not None else None)
            if new is None:
                stall += 1
                continue
            stall, better = 0, True
            for s_, now in new.items():
                for g, (n, k) in at[s_].items():
                    used[g] -= load(s_, g, n, k)
                for g, (n, k) in now.items():
                    used[g] += load(s_, g, n, k)
                at[s_] = now
            if ctl is not None and top is None:
                ctl.solution(total())
    if better:
        for key in [key for key in start if key[0] in at]:
            del start[key]
        start.update({(s_, g): list(x) for s_, now in at.items() for g, x in now.items()})
    return better


def _solve_part(sel, gs, at, rest, used, size, needs, caps, cap_of, groups, orig, prio, slot, unit_w, prm, scale, seconds,
                room_for=None):
    """O melhor lugar para os SKUs `sel` nos grupos `gs`, com o resto do plano parado: {sku: {grupo: (unidades, bins)}},
    ou None se não achou nada melhor que o de hoje. `room_for` = (critério fora de `prio`, quanto ele ainda pode piorar)."""
    from ortools.sat.python import cp_model

    m = cp_model.CpModel()
    mix = prm.mix_skus
    prio_ = prio if room_for is None else [*prio, room_for[0]]
    terms: dict[str, list] = {c: [] for c in prio_}  # critério -> [(peso, variável, valor de hoje, máximo)]
    loads: dict = {}  # grupo -> [peso × variável]
    opts: dict[str, list] = {}  # SKU -> [(grupo, peso das unidades, peso das bins, variável das unidades, das bins)]

    def var(hi: int, hint: int):
        v = m.NewIntVar(0, hi, "")
        m.AddHint(v, hint)
        return v

    for s_ in sel:
        need, now = needs[s_], at[s_]
        by_loc: dict = {}
        for g in gs:
            # bins com saldo de outros produtos: só as que a heurística já deu ao SKU
            if g in now or (caps[s_].get(g[1]) and not g[2] and rest[g] < size[g]):
                by_loc.setdefault(g[0], []).append(g)
        mine = opts[s_] = []
        lacks = sum(n for n, _k in now.values()) < need  # sem bin (ou só parte guardada): pode continuar faltando
        places, kinds = [], {}
        for l, lgs in by_loc.items():
            room = {g: (size[g] - rest[g]) * cap_of(s_, g) // (scale if mix else 1) for g in lgs}
            here = None
            if not prm.allow_split:
                if sum(room.values()) < (1 if lacks else need):
                    continue
                here = var(1, int(any(g in now for g in lgs)))
                places.append(here)
            inside = []
            for g in lgs:
                c, (q0, k0) = cap_of(s_, g), now.get(g, (0, 0))
                top = min(need, room[g])
                if top <= 0:
                    continue
                if here is not None and len(lgs) == 1 and not lacks:  # tudo neste grupo: uma variável só
                    whole = max(-(-need // c), k0)
                    wq, q, wk, k, q0, k0, q_hi, k_hi = need, here, whole, here, int(g in now), int(g in now), 1, 1
                else:
                    wq, wk, q_hi, k_hi = 1, 1, top, max(k0, -(-top // c))
                    q, k = var(q_hi, q0), (None if mix else var(k_hi, k0))
                    if k is not None:
                        m.Add(q <= c * k)
                        m.Add(k <= q)
                    if here is not None:
                        m.Add(q <= top * here)
                inside.append(wq * q)
                mine.append((g, wq, wk, q, k))
                if prm.single_type:
                    if g[1] not in kinds:
                        kinds[g[1]] = var(1, int(any(x[1] == g[1] for x in now)))
                    m.Add(wq * q <= need * kinds[g[1]])
                loads.setdefault(g, []).append(wq * (scale // c) * q if mix else wk * k)
                was = int(min(orig.get((s_, g), 0), top))
                for c_ in prio_:
                    if c_ in SLOT_KEYS:
                        terms[c_].append((slot.coef(c_, s_, g[0], need) * wq, q, q0, q_hi))
                    elif c_ == "short":
                        if lacks:
                            terms[c_].append((-wq, q, q0, q_hi))
                    elif c_ == "changes":
                        if was and wq > 1:
                            terms[c_].append((-min(was, wq), q, q0, 1))
                        elif was:
                            kept = var(was, min(was, q0))
                            m.Add(kept <= q)
                            terms[c_].append((-1, kept, min(was, q0), was))
                    elif not mix:
                        terms[c_].append((unit_w[c_](g) * wk, k, k0, k_hi))
            if here is not None:
                m.Add(sum(inside) <= need * here)
                if not lacks:
                    m.Add(sum(inside) == need * here)
        if lacks:
            m.Add(sum(places) <= 1)
            m.Add(sum(wq * q for _g, wq, _wk, q, _k in mine) <= need)
        elif prm.allow_split:
            m.Add(sum(wq * q for _g, wq, _wk, q, _k in mine) == need)
        else:
            m.AddExactlyOne(places)
        if kinds:
            m.Add(sum(kinds.values()) <= 1)
        if prm.max_bins:
            if mix:
                m.Add(sum(wq * (scale // cap_of(s_, g)) * q for g, wq, _wk, q, _k in mine) <= prm.max_bins * scale)
            else:
                m.Add(sum(wk * k for _g, _wq, wk, _q, k in mine) <= prm.max_bins)
    for g, lst in loads.items():
        m.Add(sum(lst) <= size[g] - rest[g])
        if mix and any(c in unit_w for c in prio_):  # bins ocupadas do grupo
            u0 = -(-used[g] // scale)
            u = var(len(groups[g]), u0)
            m.Add(sum(lst) + rest[g] <= u * scale)
            for c in prio_:
                if c in unit_w:
                    terms[c].append((unit_w[c](g), u, u0, len(groups[g])))
    if room_for is not None:
        lst = terms[room_for[0]]
        m.Add(sum(w * v for w, v, _h, _hi in lst) <= sum(w * h for w, _v, h, _hi in lst) + max(0, room_for[1]))
    # os critérios na ordem, num objetivo só: cada um pesa mais que tudo o que vem depois dele
    obj: list = []
    span = 1
    for c in prio:
        width = sum(abs(w) * hi for w, _v, _h, hi in terms[c]) + 1
        if obj and span * width > MAX_OBJECTIVE:
            break
        obj = [(w * width, v, h) for w, v, h in obj] + [(w, v, h) for w, v, h, _hi in terms[c]]
        span *= width
    today = sum(w * h for w, _v, h in obj)
    m.Minimize(sum(w * v for w, v, _h in obj))
    solver = cp_model.CpSolver()
    solver.parameters.symmetry_level = 0
    solver.parameters.max_time_in_seconds = max(0.05, seconds)
    solver.parameters.num_workers = 1  # partes pequenas: abrir vários processos custa mais que resolver
    if solver.Solve(m) not in (cp_model.OPTIMAL, cp_model.FEASIBLE) or solver.ObjectiveValue() > today - 0.5:
        return None
    out = {}
    for s_, mine in opts.items():
        out[s_] = {g: (wq * solver.Value(q), wk * solver.Value(k) if k is not None else 1)
                   for g, wq, wk, q, k in mine if solver.Value(q)}
    return out
