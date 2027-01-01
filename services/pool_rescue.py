"""Pool de bins: o que o sistema pode fazer quando falta bin para um SKU (opções do usuário, desligadas por padrão).

Roda sobre o resultado do Pool (depois de fracionar/juntar) e só mexe nos SKUs que ficaram sem bin; os outros SKUs
ficam como o plano decidiu. Em ordem, do que muda menos no depósito para o que muda mais:

1. encher até 100% (`short_fill`): o SKU pode passar do enchimento máximo da rodada;
2. dividir entre endereços (`short_split`): o SKU pode ficar em mais de um endereço;
3. mais bins no endereço do SKU, no espaço livre do nível (pela capacidade cadastrada ou calculada dos níveis):
   - trazer bins vazias de outros endereços do escopo (`short_reuse`) — não precisa comprar;
   - acrescentar bins novas (`short_add`) — bins a providenciar.
   As bins ficam no endereço onde o SKU já tem bins no plano (ou onde ele está hoje), no mesmo nível: juntas às bins
   dele. Viram operações em `PoolResult.reshape` ({"kind": "add"|"move", ...}), gravadas no Aplicar;
   Depois disso (com ou sem as opções), `keep_stock` garante que o saldo que cabe nas bins de hoje não sai delas para dar
   lugar a espaço reservado.
   Se as bins que cabem não resolvem o SKU inteiro, `add_what_fits` ainda põe as que couberem, no fim do plano.
   Com `short_rearrange`, antes disso `make_room` tenta mudar o SKU inteiro de endereço ou tirar vizinhos do nível.
4. área de espera (`short_staging`): o que ainda sobrar fica fora de bin (`SkuPlan.staged`) e o plano pode ser
   aplicado; essas unidades ficam no próprio endereço, fora de bin (`leave_leftover` deixa na bin de hoje o que puder).

Cada SKU ajudado guarda o que foi usado em `SkuPlan.rescue`: [{"kind": "fill"|"split"|"move"|"add"|"staging", ...}].
"""
from __future__ import annotations

import copy
import dataclasses
import itertools
import math
from types import SimpleNamespace
from typing import Optional

from services.bin_optimizer import capacity
from services.i18n import _

EPS = 1e-9
ROOM_TRIES = 25  # endereços (ou vizinhos) que `make_room` tenta por SKU


def rescue(res, demands: list, types: dict, prm, reserved: Optional[set], no_dims):
    from services.pool_optimizer import greedy_pool, rebuild_pool_result

    reserved = set(reserved or set())
    by_sku = {d.sku: d for d in demands}
    plans = {p.sku: p for p in res.plans}
    start = {s: p.shortage for s, p in plans.items() if p.shortage and s in by_sku and not getattr(p, "secondary", False)}
    if not start:
        return res
    bins = list(res.bins)
    split_ok = prm.allow_split or prm.short_split
    fill_of: dict[str, float] = {}  # enchimento com que o plano do SKU foi montado
    cap_memo: dict = {}

    def cap(sku: str, t: int, fill: float) -> int:
        k = (sku, t, fill)
        if k not in cap_memo:
            ok = t in types and (prm.allowed_types is None or t in prm.allowed_types)
            cap_memo[k] = capacity(by_sku[sku].unit, types[t], dataclasses.replace(prm.as_params(), fill_limit=fill)) if ok else 0
        return cap_memo[k]

    def fill_now(sku: str) -> float:
        return fill_of.get(sku, prm.fill_limit)

    def release(p) -> None:
        f = fill_now(p.sku)
        for b, m in p.allocations:
            left = b.contents.get(p.sku, 0) - m
            if left > EPS:
                b.contents[p.sku] = left
            else:
                b.contents.pop(p.sku, None)
            c = cap(p.sku, b.type_id, f) or cap(p.sku, b.type_id, 1.0) or 1
            b.used = 0.0 if not b.contents else max(0.0, b.used - m / c)

    def occupy(p) -> None:
        f = fill_now(p.sku)
        for b, m in p.allocations:
            b.contents[p.sku] = b.contents.get(p.sku, 0) + m
            c = cap(p.sku, b.type_id, f) or cap(p.sku, b.type_id, 1.0) or 1
            b.used += m / c

    def resolve(skus: list, fill: float, split: bool) -> list:
        """Refaz só estes SKUs (heurística), com as outras bins do plano como estão. Fica o melhor de cada SKU."""
        prm2 = dataclasses.replace(prm, engine="heuristic", fill_limit=fill, allow_split=split, splits=None,
                                   short_fill=False, short_split=False, short_reuse=False, short_add=False,
                                   short_staging=False)
        old = {s: plans[s] for s in skus}
        for s in skus:
            release(old[s])
        temp = []
        for b in bins:
            if not b.locked and b.contents and not prm.mix_skus:
                b.locked = True  # bin com outro SKU no plano: não entra
                temp.append(b)
        # as travadas não entram na escolha: só vão as que guardam hoje um destes SKUs (origem do saldo)
        mine = set(skus)
        r = greedy_pool([b for b in bins if not b.locked or not mine.isdisjoint(b.orig)], [by_sku[s] for s in skus],
                        types, prm2, reserved, [])
        for b in temp:
            b.locked = False
        # quem não melhorou volta para as bins de antes; se outro SKU ficou com uma delas, esse também volta (e é refeito
        # sozinho no fim): senão dois SKUs ficariam na mesma bin
        new = {np_.sku: np_ for np_ in r.plans}
        worse = {s for s, np_ in new.items() if not (np_.shortage < old[s].shortage or np_.shortage == old[s].shortage == 0)}
        again: list = []
        while True:
            back = {b.id for s in worse for b, _m in old[s].allocations}
            hit = [s for s in skus if s not in worse and any(b.id in back for b, _m in new[s].allocations)]
            if not hit:
                break
            worse |= set(hit)
            again += hit
        better = []
        for s in worse:
            prev = fill_of.get(s)
            fill_of[s] = fill
            release(new[s])
            if prev is None:
                fill_of.pop(s, None)
            else:
                fill_of[s] = prev
        for np_ in r.plans:
            o = old[np_.sku]
            if np_.sku in worse:
                occupy(o)
                continue
            np_.rescue = list(o.rescue)
            here = {b.id for b in bins}  # o que está hoje em compartimentos que o plano junta (fora de `bins`)
            np_.orig_bins += [(b, q) for b, q in o.orig_bins if b.id not in here]
            np_.reset()
            np_.note = np_.note if np_.shortage else ""
            plans[np_.sku] = np_
            fill_of[np_.sku] = fill
            better.append(np_.sku)
        for s in again:
            better += resolve([s], fill, split)
        return better

    def short_now() -> list:
        return sorted((s for s in start if plans[s].shortage), key=lambda s: (-plans[s].shortage, s))

    full = 1.0 if prm.short_fill else prm.fill_limit
    # 1) encher até 100%
    if prm.short_fill and short_now():
        resolve(short_now(), 1.0, prm.allow_split)
    # 2) dividir entre endereços
    if prm.short_split and not prm.allow_split and short_now():
        resolve(short_now(), full, True)
    # 3) mais bins no endereço do SKU
    ops: list = []
    if (prm.short_reuse or prm.short_add) and short_now():
        ops = _more_bins(bins, plans, by_sku, short_now(), types, prm, reserved, cap, full, split_ok, resolve,
                         list(res.reshape or []))
    # 4) área de espera
    for s in start:
        p = plans[s]
        if p.shortage and prm.short_staging:
            p.staged = p.shortage
            p.rescue.append({"kind": "staging", "units": p.shortage})
    # marcas do que cada SKU usou (encher acima do limite, mais de um endereço)
    for s in start:
        p = plans[s]
        if not p.allocations:
            continue
        tags = [x["kind"] for x in p.rescue]
        if prm.short_fill and "fill" not in tags and any(m > cap(s, b.type_id, prm.fill_limit) + EPS for b, m in p.allocations):
            p.rescue.insert(0, {"kind": "fill"})
        locs = {b.location_id for b, _m in p.allocations}
        if prm.short_split and not prm.allow_split and len(locs) > 1 and "split" not in tags:
            p.rescue.insert(1 if p.rescue and p.rescue[0]["kind"] == "fill" else 0, {"kind": "split", "n": len(locs)})
    # refazer o plano pode resolver o SKU sem usar nenhuma alternativa: o plano novo também vale (as bins já são as dele)
    if not any(plans[s].rescue for s in start) and not ops and all(plans[p.sku] is p for p in res.plans):
        return res
    dem = list(demands) + [SimpleNamespace(current=p.current, default_location_id=None)
                           for p in plans.values() if p.sku not in by_sku]
    out = rebuild_pool_result(bins, dem, list(plans.values()), types, prm, reserved, no_dims)
    for k_ in ("solver", "orphans", "displaced", "fixed_pids", "focus", "direct"):
        setattr(out, k_, getattr(res, k_))
    out.reshape = list(res.reshape or []) + ops
    out.notes = list(res.notes or [])  # o que foi feito por SKU aparece na tela (routers/optimization)
    return out


def keep_stock(res, demands: list, types: dict, prm, reserved: Optional[set], no_dims):
    """O saldo que hoje está em bin, dentro do enchimento da rodada, não sai dela para abrir espaço vazio a outro SKU. Com nível mín./máx., condição ou
    margem, o plano reserva bins para o que ainda não existe; se com isso falta bin para um saldo que existe, o SKU volta
    para as bins em que está hoje e quem o plano levava para elas é refeito nas que sobram (ou também fica onde está).
    O que passa a faltar é só reserva. Vale se mais saldo fica em bin; senão, o plano segue como estava."""
    from services.pool_optimizer import greedy_pool, rebuild_pool_result

    if not any(p.shortage and p.unplaced > EPS for p in res.plans):
        return res
    reserved = set(reserved or set())
    by_sku = {d.sku: d for d in demands}
    plans = {p.sku: dataclasses.replace(p, allocations=list(p.allocations), orig_bins=list(p.orig_bins), rescue=list(p.rescue))
             for p in res.plans}
    for p in plans.values():
        p.reset()
    bins = res.bins
    undo = [(b, dict(b.contents), b.used) for b in bins]
    before = sum(p.unplaced for p in plans.values())
    full = 1.0 if prm.short_fill else prm.fill_limit
    memo: dict = {}

    def cap(sku: str, t: int, fill: float) -> int:
        if (sku, t, fill) not in memo:
            memo[(sku, t, fill)] = (capacity(by_sku[sku].unit, types[t], dataclasses.replace(prm.as_params(), fill_limit=fill))
                                    if t in types else 0)
        return memo[(sku, t, fill)]

    def use(b) -> None:
        b.used = sum(m / (cap(s, b.type_id, full) or cap(s, b.type_id, 1.0) or max(m, 1)) for s, m in b.contents.items() if s in by_sku)

    def release(p) -> None:
        for b, _m in p.allocations:
            b.contents.pop(p.sku, None)
            use(b)

    def occupy(p) -> None:
        for b, m in p.allocations:
            b.contents[p.sku] = b.contents.get(p.sku, 0) + m
            use(b)

    here = {b.id: b for b in bins if b.location_id not in reserved and not b.locked}
    pinned: set = set()

    def room(sku: str, t: int) -> int:
        """Quanto cabe no enchimento da rodada (0 = tipo que ela não usa): a bin que hoje passa disso não fica como está."""
        return cap(sku, t, full) if prm.allowed_types is None or t in prm.allowed_types else 0

    def home(p) -> list:
        """[(bin, unidades hoje)] em que o SKU pode continuar: ainda existe, sem outro produto junto (a menos que a
        rodada misture) e sem outro SKU que já voltou para ela."""
        out: dict = {}
        for b, q in p.orig_bins:
            if b.id not in here or not all(s in plans for s in b.orig) or (len(b.orig) > 1 and not prm.mix_skus):
                continue
            if any(s in pinned and s not in b.orig for s in here[b.id].contents):
                continue
            out[b.id] = out.get(b.id, 0) + q
        fits = [(here[i], min(q, room(p.sku, here[i].type_id))) for i, q in out.items()]
        return [(b, q) for b, q in fits if q > EPS]

    def place(skus: list) -> None:
        """Refaz estes SKUs nas bins que sobram, sem mexer nas que já têm outro no plano."""
        prm2 = dataclasses.replace(prm, engine="heuristic", fill_limit=full, allow_split=prm.allow_split or prm.short_split,
                                   splits=None, short_fill=False, short_split=False, short_reuse=False, short_add=False,
                                   short_staging=False)
        held = [b for b in here.values() if b.contents]
        for b in held:
            b.locked = True
        r = greedy_pool(bins, [by_sku[s] for s in skus], types, prm2, reserved, [])
        for b in held:
            b.locked = False
        for np_ in r.plans:
            o = plans[np_.sku]
            np_.orig_bins, np_.rescue, np_.secondary = o.orig_bins, o.rescue, o.secondary
            np_.reset()
            plans[np_.sku] = np_

    todo = [p.sku for p in sorted(plans.values(), key=lambda p: (-p.unplaced, p.sku)) if p.shortage and p.unplaced > EPS]
    back: list = []
    while todo:
        p = plans[todo.pop(0)]
        if p.sku in pinned or p.sku not in by_sku or p.unplaced <= EPS:
            continue
        at = home(p)
        if sum(q for _b, q in at) <= sum(p.physical_after.values()) + EPS:
            continue  # nas bins de hoje caberia o mesmo ou menos
        pinned.add(p.sku)
        back.append(p.sku)
        release(p)
        out = sorted({s for b, _q in at for s in b.contents if s not in b.orig or s not in pinned})
        for s in out:
            release(plans[s])
        rest = p.needed - sum(q for _b, q in at)
        alloc = []
        for b, q in at:
            add = 0
            if rest > 0 and len(b.orig) == 1:
                add = max(0, min(rest, room(p.sku, b.type_id) - q))
            rest -= add
            alloc.append((b, q + add))
        p.allocations = [(b, int(m) if float(m).is_integer() else m) for b, m in alloc]
        p.shortage = max(0, math.ceil(p.needed - sum(m for _b, m in alloc) - EPS))
        p.reset()
        occupy(p)
        if out:
            place(out)
            todo += [s for s in out if plans[s].unplaced > EPS]
    if sum(p.unplaced for p in plans.values()) >= before - EPS:
        for b, c, u in undo:
            b.contents, b.used = c, u
        return res
    ops = []
    for op in res.reshape or []:  # bin trazida ou acrescentada para um SKU que não precisa mais dela
        if op["kind"] in ("move", "add") and not any(b.contents for b in op["created"]):
            gone = {b.id for b in op["created"]}
            bins = [b for b in bins if b.id not in gone] + list(op["removed"])
            _room_undo(prm.room, op)
            for p in plans.values():
                p.rescue = [x for x in p.rescue if not (x["kind"] == op["kind"] and p.sku == op.get("sku"))]
        else:
            ops.append(op)
    for p in plans.values():
        staged = p.shortage if p.shortage and prm.short_staging else 0
        if staged != p.staged:
            p.staged = staged
            p.rescue = [x for x in p.rescue if x["kind"] != "staging"] + ([{"kind": "staging", "units": staged}] if staged else [])
    dem = list(demands) + [SimpleNamespace(current=p.current, default_location_id=None)
                           for p in plans.values() if p.sku not in by_sku]
    out = rebuild_pool_result(bins, dem, list(plans.values()), types, prm, reserved, no_dims)
    for k_ in ("solver", "orphans", "displaced", "fixed_pids", "focus", "direct"):
        setattr(out, k_, getattr(res, k_))
    out.reshape = ops
    out.notes = list(res.notes or []) + [
        _("{n} SKU(s) continuam nas bins de hoje para o saldo não ir para fora de bin; falta bin só para a reserva: {v}.",
          n=len(back), v=", ".join(back[:8]) + ("…" if len(back) > 8 else ""))]
    return out


def one_address(res, demands: list, types: dict, prm, reserved: Optional[set], no_dims):
    """Com o SKU em mais de um endereço não permitido, o plano não divide quem não cabe inteiro num endereço: levar só uma
    parte deixaria o resto onde está. O SKU fica todo num endereço em que já está, se as bins dele ali comportam tudo;
    senão, não sai de onde está hoje. Quem o plano levava para essas bins é refeito nas que sobram (e, se também não
    couber inteiro, volta para as dele). `demands` inclui os produtos fora do foco que podem ser desalojados."""
    from services.pool_optimizer import greedy_pool, rebuild_pool_result

    if prm.allow_split or prm.short_split or prm.unlimited:
        return res
    reserved = set(reserved or set())
    by_sku = {d.sku: d for d in demands}
    full = 1.0 if prm.short_fill else prm.fill_limit
    memo: dict = {}

    def cap(sku: str, t: int, fill: float = full) -> int:
        if (sku, t, fill) not in memo:
            ok = t in types and (prm.allowed_types is None or t in prm.allowed_types)
            memo[(sku, t, fill)] = capacity(by_sku[sku].unit, types[t], dataclasses.replace(prm.as_params(), fill_limit=fill)) if ok else 0
        return memo[(sku, t, fill)]

    def places(p) -> set:
        """Endereços em que o saldo do SKU fica depois do plano."""
        out = {b.location_id for b, _m in p.allocations if p.physical_after.get(b.id, 0) > EPS}
        spare = 0.0  # a condição que considera menos que o saldo ainda completa as bins do SKU (pool_service._top_up)
        if p.excess and not p.shortage:
            got: dict = {}
            for b, m in p.allocations:
                got[b.id] = (b, got.get(b.id, (b, 0))[1] + m)
            spare = sum(max(0, cap(p.sku, b.type_id, prm.fill_limit) - m) for b, m in got.values() if not set(b.contents) - {p.sku})
        return out if p.unplaced <= spare + EPS else out | {l for l, _b, _q in p.left}

    def split(p) -> bool:
        return p.sku in by_sku and len(places(p)) > 1

    if not any(split(p) for p in res.plans):
        return res
    plans = {p.sku: p for p in res.plans}
    bins, ops = list(res.bins), list(res.reshape or [])
    home_locs = {s: {l for l, q in p.current.items() if q > EPS} for s, p in plans.items()}
    pinned: set = set()

    def fixed(b) -> bool:
        """Bin que a rodada não mexe (guarda produto que fica): o que já está nela pode continuar."""
        return b.locked or b.location_id in reserved

    def use(b) -> None:
        b.used = sum(m / (cap(s, b.type_id) or max(m, 1)) for s, m in b.contents.items() if s in by_sku)

    def release(p) -> None:
        for b, _m in p.allocations:
            b.contents.pop(p.sku, None)
            use(b)
        p.allocations = []

    def undo(op, out: set) -> bool:
        """Desfaz uma mudança de forma, com as que vieram depois sobre as mesmas bins (ex.: a bin juntada que foi levada
        a outro endereço). Não desfaz se um SKU já fixado depende dela."""
        nonlocal bins
        if not any(o is op for o in ops):
            return True  # já desfeita com outra
        made = {b.id for b in op["created"]}
        chain = [o for o in ops if o is not op and made & {b.id for b in o["removed"]}]
        guests = {s for b in op["created"] for s in b.contents}
        if guests & pinned or not all(undo(o, out) for o in chain):
            return False
        for s in guests:
            release(plans[s])
        out |= guests
        gone = made | {b.id for b in op["removed"]}
        for b in op["removed"]:
            b.contents, b.used = {}, 0.0
        bins = [b for b in bins if b.id not in gone] + list(op["removed"])
        for o in plans.values():
            if any(b.id in gone for b, _q in o.orig_bins):
                o.orig_bins = ([(b, q) for b, q in o.orig_bins if b.id not in gone]
                               + [(b, b.orig[o.sku]) for b in op["removed"] if b.orig.get(o.sku)])
                o.reset()
            if op["kind"] in ("move", "add") and op.get("sku") == o.sku:
                o.rescue = [x for x in o.rescue if x["kind"] != op["kind"]]
        ops.remove(op)
        _room_undo(prm.room, op)
        return True

    def restore(p, out: set) -> None:
        """A bin de hoje do SKU mudou de forma no plano: volta à forma de hoje."""
        for op in [o for o in ops if o["kind"] in ("join", "split") and any(b.orig.get(p.sku) for b in o["removed"])]:
            undo(op, out)

    def home(p) -> list:
        """[(bin, unidades que podem continuar nela)] das bins em que o SKU está hoje."""
        here = {b.id: b for b in bins}
        qty: dict = {}
        for b, q in p.orig_bins:
            if b.id in here and not any(s in pinned for s in here[b.id].contents):
                qty[b.id] = qty.get(b.id, 0) + q
        out = [(here[i], q if fixed(here[i]) else min(q, cap(p.sku, here[i].type_id))) for i, q in qty.items()]
        out = sorted((x for x in out if x[1] > EPS), key=lambda x: (-x[1], x[0].id))
        if prm.single_type and out:
            by_t: dict = {}
            for b, q in out:
                by_t[b.type_id] = by_t.get(b.type_id, 0) + q
            t = max(by_t, key=lambda t: (by_t[t], -t))
            out = [x for x in out if x[0].type_id == t]
        return out[:prm.max_bins] if prm.max_bins else out

    def pin(p) -> set:
        """Põe o SKU nas bins de hoje. Retorna quem sai delas."""
        out: set = set()
        release(p)
        restore(p, out)
        at = home(p)
        room = lambda b, q: q if fixed(b) else max(q, cap(p.sku, b.type_id) if len(b.orig) == 1 else 0)  # noqa: E731
        by_loc: dict = {}
        for b, q in at:
            by_loc.setdefault(b.location_id, []).append((b, q))
        need = max(p.needed, math.ceil(sum(p.current.values()) - EPS))
        whole = [l for l, bs in by_loc.items() if sum(room(b, q) for b, q in bs) >= need - EPS]
        if whole:  # cabe todo num endereço em que já está
            at = by_loc[max(whole, key=lambda l: (sum(q for _b, q in by_loc[l]), -l))]
        rest, alloc = p.needed, []
        for b, q in at:
            m = min(q, rest)
            rest -= m
            alloc.append([b, m])
        for x, (b, q) in zip(alloc, at):  # o que falta (saldo dos outros endereços ou reserva) completa as mesmas bins
            more = min(max(rest, 0), room(b, q) - x[1])
            x[1] += more
            rest -= more
        pinned.add(p.sku)
        for b, m in alloc:
            if m <= EPS:
                continue
            for s in [s for s in b.contents if s in plans]:
                out.add(s)
                release(plans[s])
            p.allocations.append((b, int(m) if float(m).is_integer() else m))
        for b, m in p.allocations:
            b.contents[p.sku] = b.contents.get(p.sku, 0) + m
            use(b)
        p.rescue = [x for x in p.rescue if x["kind"] not in ("fill", "split", "stay")]
        settle(p)
        return out

    def settle(p) -> None:
        p.shortage = max(0, math.ceil(p.needed - sum(m for _b, m in p.allocations) - EPS))
        p.note = (_("Nenhum endereço do escopo comporta todo o SKU (o mesmo SKU em mais de um endereço não está permitido).")
                  if p.shortage else "")
        p.reset()

    def place(skus: list) -> None:
        """Refaz estes SKUs nas bins que sobram, sem mexer nas que já têm outro no plano."""
        prm2 = dataclasses.replace(prm, engine="heuristic", fill_limit=full, splits=None, short_fill=False,
                                   short_reuse=False, short_add=False, short_staging=False)
        held = [b for b in bins if not b.locked and (b.contents or not set(b.orig) <= set(plans))]
        for b in held:
            b.locked = True
        r = greedy_pool(bins, [by_sku[s] for s in skus], types, prm2, reserved, [])
        for b in held:
            b.locked = False
        for np_ in r.plans:
            o = plans[np_.sku]
            np_.orig_bins, np_.secondary = o.orig_bins, o.secondary
            np_.rescue = [x for x in o.rescue if x["kind"] not in ("fill", "split", "stay")]
            np_.reset()
            plans[np_.sku] = np_

    while True:
        todo = [p for p in sorted(plans.values(), key=lambda p: (-sum(p.current.values()), p.sku))
                if p.sku not in pinned and split(p)]
        if not todo:
            break
        out: set = set()
        for p in todo:
            if p.sku in out:
                continue  # perdeu a bin para outro desta volta: é refeito primeiro
            out |= pin(p)
            out.discard(p.sku)
        out -= pinned
        if out:
            place(sorted(out))
    # o que ficou fora de bin no próprio endereço vai para as bins que sobraram vazias nele
    for s in sorted(pinned):
        p = plans[s]
        if not p.shortage or not p.unplaced:
            continue
        for l in sorted(home_locs[s]):
            loose = math.floor(sum(q for l2, _b, q in p.left if l2 == l) + EPS)
            for b in sorted((b for b in bins if b.location_id == l and not fixed(b) and not b.contents
                             and set(b.orig) <= set(plans)), key=lambda b: (-cap(s, b.type_id), b.seq, b.id)):
                used = {x.id: x for x, _m in p.allocations}
                if (prm.max_bins and len(used) >= prm.max_bins) or (
                        prm.single_type and any(x.type_id != b.type_id for x in used.values())):
                    continue
                m = min(loose, cap(s, b.type_id), p.shortage)
                if m > 0:
                    p.allocations.append((b, m))
                    b.contents[s] = m
                    use(b)
                    loose -= m
                    settle(p)
    kept_ops = []
    for op in ops:  # bin trazida ou acrescentada para um SKU que não precisa mais dela
        if op["kind"] in ("move", "add") and not any(b.contents for b in op["created"]):
            gone = {b.id for b in op["created"]}
            bins = [b for b in bins if b.id not in gone] + list(op["removed"])
            _room_undo(prm.room, op)
            if op.get("sku") in plans:
                q = plans[op["sku"]]
                q.rescue = [x for x in q.rescue if x["kind"] != op["kind"]]
        else:
            kept_ops.append(op)
    for p in plans.values():
        staged = p.shortage if p.shortage and prm.short_staging else 0
        if staged != p.staged or any(x["kind"] == "staging" and x["units"] != staged for x in p.rescue):
            p.staged = staged
            p.rescue = [x for x in p.rescue if x["kind"] != "staging"] + ([{"kind": "staging", "units": staged}] if staged else [])
    dem = list(demands) + [SimpleNamespace(current=p.current, default_location_id=None)
                           for p in plans.values() if p.sku not in by_sku]
    out_ = rebuild_pool_result(bins, [d for d in dem if getattr(d, "sku", None) is None or d.sku in plans],
                               list(plans.values()), types, prm, reserved, no_dims)
    for k_ in ("solver", "fixed_pids", "focus", "direct"):
        setattr(out_, k_, getattr(res, k_))
    out_.displaced = {s: q for s, q in (res.displaced or {}).items() if s not in plans or plans[s].moves or plans[s].unplaced > EPS}
    out_.orphans = [o for o in res.orphans or [] if o[2] is not None and o[2].contents] + [
        (p.sku, None, None, p.shortage) for p in plans.values() if p.secondary and p.shortage]
    out_.reshape = kept_ops
    names = sorted(s for s in pinned if plans[s].unplaced > EPS)
    out_.notes = list(res.notes or [])
    if names:
        out_.notes.append(_("{n} SKU(s) não cabem inteiros em nenhum endereço livre e ficam no endereço de hoje, porque o "
                            "mesmo SKU em mais de um endereço não está permitido: {v}.",
                            n=len(names), v=", ".join(names[:8]) + ("…" if len(names) > 8 else "")))
    return out_


def leave_leftover(res, demands: list, types: dict, prm, reserved: Optional[set], no_dims, whole: bool = False):
    """O que não coube no destino do SKU e hoje está numa bin que ninguém ocupa no plano continua nela, até o enchimento
    da rodada: tirá-lo só o deixaria fora de bin ao lado de uma bin vazia. Com isso o SKU fica em dois endereços; por isso
    vale quando a rodada aceita dividir ou deixar saldo fora de bin, ou quando o destino é o próprio endereço.
    `whole` (objetivo "Reduzir excedente"): fica tudo o que cabe de fato na bin, mesmo acima do enchimento."""
    from services.pool_optimizer import rebuild_pool_result

    by_sku = {d.sku: d for d in demands}
    reserved = set(reserved or set())
    known = {p.sku for p in res.plans}
    here = {b.id: b for b in res.bins if b.location_id not in reserved and not b.locked}
    full = 1.0 if prm.short_fill or whole else prm.fill_limit
    base = dataclasses.replace(prm.as_params(), fill_limit=full)
    done = False
    for p in sorted(res.plans, key=lambda p: p.sku):
        if p.sku not in by_sku or not p.shortage or p.excess or p.unplaced <= EPS:
            continue
        for lid, src, q in list(p.left):
            b = here.get(src.id) if src is not None else None
            if b is None or any(s != p.sku for s in b.contents) or not set(b.orig) <= known:
                continue
            if prm.allowed_types is not None and b.type_id not in prm.allowed_types:
                continue
            used = {x.id: x for x, _m in p.allocations}
            if (not (prm.allow_split or prm.short_split or prm.short_staging)
                    and any(x.location_id != lid and not p.current.get(x.location_id) for x in used.values())):
                continue
            if b.id not in used and ((prm.max_bins and len(used) >= prm.max_bins)
                                     or (prm.single_type and any(x.type_id != b.type_id for x in used.values()))):
                continue
            c = capacity(by_sku[p.sku].unit, types[b.type_id], base) if b.type_id in types else 0
            m = min(int(q + EPS), c - b.contents.get(p.sku, 0), p.shortage)
            if m <= 0:
                continue
            old = dict((x.id, n) for x, n in p.allocations).get(b.id, 0)
            p.allocations = [(x, n) for x, n in p.allocations if x.id != b.id] + [(b, old + m)]
            b.contents[p.sku] = b.contents.get(p.sku, 0) + m
            b.used = b.contents[p.sku] / c
            p.shortage -= m
            p.rescue = [x for x in p.rescue if x["kind"] != "staging"] + [{"kind": "stay", "units": m, "to": b.address}]
            if p.staged:
                p.staged = p.shortage
                p.rescue += [{"kind": "staging", "units": p.staged}] if p.staged else []
            p.reset()
            done = True
    if not done:
        return res
    dem = list(demands) + [SimpleNamespace(current=p.current, default_location_id=None) for p in res.plans if p.sku not in by_sku]
    out = rebuild_pool_result(res.bins, dem, res.plans, types, prm, reserved, no_dims)
    for k_ in ("solver", "orphans", "displaced", "fixed_pids", "focus", "direct", "reshape", "notes"):
        setattr(out, k_, getattr(res, k_))
    return out


def _room_undo(room: Optional[dict], op: dict, sign: int = 1) -> None:
    """Devolve ao controle de espaço dos níveis o que uma bin trazida ou acrescentada, agora desfeita, tinha ocupado
    (`sign` = -1: volta a ocupar). A bin que só troca de endereço no mesmo nível não muda o espaço dele."""
    ledger, slot_of = (room or {}).get("ledger"), (room or {}).get("slot") or {}
    if ledger is None or op["kind"] not in ("move", "add"):
        return

    def key(b):
        base = slot_of.get(b.location_id)
        return base[:4] + (b.level,) if base is not None and b.level else base

    if op["removed"] and key(op["removed"][0]) == key(op["created"][0]):
        return
    back = [] if op.get("partial") else op["removed"]
    for bs, n in ((op["created"], -1), (back, 1)):
        for b in bs:
            if key(b) is not None:
                ledger.commit({}, {key(b): {b.type_id: n * sign}})


def open_space(res, demands: list, types: dict, prm, reserved: Optional[set], no_dims):
    """`make_room` e depois `add_what_fits`. Remanejar pode gastar as bins que ajudariam vários SKUs em parte: só vale se,
    no fim, ficam menos unidades fora de bin do que sem remanejar (ou as mesmas, com menos SKUs em falta)."""
    args = (demands, types, prm, reserved, no_dims)
    lacking = lambda r: sum(p.unplaced for p in r.plans)  # noqa: E731
    if not prm.short_rearrange or not prm.room or lacking(res) <= EPS:
        return add_what_fits(res, *args)
    ledger = prm.room.get("ledger")
    usage = (lambda: {k: dict(v) for k, v in ledger.usage.items()}) if ledger is not None else dict
    before, plain = usage(), copy.deepcopy(res)
    moved = make_room(res, *args)
    if moved is res:
        return add_what_fits(res, *args)
    moved = add_what_fits(moved, *args)
    after = usage()
    if ledger is not None:
        ledger.usage = before
    plain = add_what_fits(plain, *args)
    score = lambda r: (round(lacking(r), 6), sum(1 for p in r.plans if p.unplaced > EPS))  # noqa: E731
    if score(moved) >= score(plain):
        return plain
    if ledger is not None:
        ledger.usage = after
    return moved


def add_what_fits(res, demands: list, types: dict, prm, reserved: Optional[set], no_dims):
    """Com as bins a mais ligadas, o saldo que ainda ficaria fora de bin ganha as que couberem, mesmo que não resolvam o
    SKU inteiro: no endereço em que ele fica no plano ou, se a rodada aceita dividir, também em outros. Roda por último,
    com as bins de hoje já aproveitadas, e só guarda o que sobrou: não refaz o plano de nenhum SKU. As operações saem
    marcadas com `partial` (se o SKU não for aplicado, a bin dele também não é: pool_service.apply_pool)."""
    from services.pool_optimizer import rebuild_pool_result

    if not (prm.short_reuse or prm.short_add):
        return res
    by_sku = {d.sku: d for d in demands}
    plans = {p.sku: p for p in res.plans}

    def lacking() -> list:
        return sorted((s for s, p in plans.items() if s in by_sku and not p.secondary and p.shortage and not p.excess
                       and p.unplaced > EPS), key=lambda s: (-plans[s].unplaced, s))

    if not lacking():
        return res
    split_ok = prm.allow_split or prm.short_split
    full = 1.0 if prm.short_fill else prm.fill_limit
    bins, ops, memo = list(res.bins), list(res.reshape or []), {}

    def cap(sku: str, t: int, fill: float) -> int:
        p = plans[sku]
        if prm.max_bins and len({b.id for b, _m in p.allocations}) >= prm.max_bins:
            return 0
        if prm.single_type and any(b.type_id != t for b, _m in p.allocations):
            return 0
        if (sku, t) not in memo:
            ok = t in types and (prm.allowed_types is None or t in prm.allowed_types)
            memo[(sku, t)] = capacity(by_sku[sku].unit, types[t], dataclasses.replace(prm.as_params(), fill_limit=fill)) if ok else 0
        return memo[(sku, t)]

    def fill_new(skus: list, fill: float, _split: bool, made: list) -> None:
        """Guarda nas bins que acabaram de chegar o que está fora de bin; as outras bins do SKU ficam como estão."""
        for s in skus:
            old = plans[s]
            p = dataclasses.replace(old, allocations=list(old.allocations), orig_bins=list(old.orig_bins), rescue=list(old.rescue))
            p.reset()
            for b in made:
                m = min(cap(s, b.type_id, fill), p.shortage, math.ceil(p.unplaced - EPS))
                if m <= 0:
                    break
                plans[s] = p  # o limite de bins por SKU conta as que já entraram
                p.allocations.append((b, m))
                b.contents[s] = m
                b.used = m / memo[(s, b.type_id)]
                p.shortage -= m
                p.reset()
            if p.staged:
                p.staged = p.shortage
                p.rescue = [x for x in p.rescue if x["kind"] != "staging"]

    done = False
    while True:
        todo = lacking()
        stay = None if split_ok else {
            s: [l for l, _q in sorted(((l, sum(q for l2, _b, q in plans[s].left if l2 == l))
                                       for l in {l for l, _b, _q in plans[s].left}), key=lambda x: (-x[1], x[0]))]
            for s in todo}
        new = _more_bins(bins, plans, by_sku, todo, types, prm, set(reserved or set()), cap, full, True, fill_new, ops,
                         partial=True, only=stay)
        if not new:
            break
        ops += new
        done = True
    if not done:
        return res
    for p in plans.values():
        if p.staged and not any(x["kind"] == "staging" for x in p.rescue):
            p.rescue.append({"kind": "staging", "units": p.staged})
    dem = list(demands) + [SimpleNamespace(current=p.current, default_location_id=None) for p in plans.values() if p.sku not in by_sku]
    out = rebuild_pool_result(bins, dem, list(plans.values()), types, prm, reserved, no_dims)
    for k_ in ("solver", "orphans", "displaced", "fixed_pids", "focus", "direct", "notes"):
        setattr(out, k_, getattr(res, k_))
    out.reshape = ops
    return out


def make_room(res, demands: list, types: dict, prm, reserved: Optional[set], no_dims):
    """Remanejar outros SKUs para abrir espaço (`short_rearrange`): só para o SKU que ainda ficaria com saldo fora de bin.
    Duas saídas, e fica a que move menos unidades:

    - o SKU vai inteiro para outro endereço, também um que só o comporta depois que os ocupantes saem ou depois de receber
      bins (inclusive um endereço sem nenhuma bin, `room["bare"]`);
    - o SKU fica onde está e recebe bins iguais do mesmo nível: as que o plano já desocupou e as dos vizinhos que saem. A
      bin troca de endereço no próprio nível, então o espaço dele não muda.

    Quem sai vai inteiro para um só endereço, em bins vazias hoje e no plano: nenhum SKU fica sem bin nem dividido por
    causa disso. Se o SKU não fica inteiro em bin, nada muda para ele."""
    from services.pool_optimizer import PoolBin, rebuild_pool_result

    room = prm.room or {}
    if not prm.short_rearrange or not room:
        return res
    reserved = set(reserved or set())
    by_sku = {d.sku: d for d in demands}
    plans = {p.sku: p for p in res.plans}
    todo = sorted((p.sku for p in res.plans if p.sku in by_sku and not p.secondary and p.shortage and not p.excess
                   and p.unplaced > EPS and p.current), key=lambda s: (-plans[s].unplaced, s))
    if not todo:
        return res
    full = 1.0 if prm.short_fill else prm.fill_limit
    bins, ops = list(res.bins), list(res.reshape or [])
    slot_of, addr_of = room.get("slot") or {}, room.get("addr") or {}
    made = {b.id for op in ops for b in op["created"]}
    memo: dict = {}

    def cap(sku: str, t: int, fill: float = full) -> int:
        if (sku, t) not in memo:
            ok = t in types and (prm.allowed_types is None or t in prm.allowed_types)
            memo[(sku, t)] = capacity(by_sku[sku].unit, types[t], dataclasses.replace(prm.as_params(), fill_limit=fill)) if ok else 0
        return memo[(sku, t)]

    def slot(lid, level):
        base = slot_of.get(lid)
        return base[:4] + (level,) if base is not None and level else base

    def goes(sku: str, b) -> bool:
        """O SKU deixa esta bin por completo no plano, e todo o saldo dele tem bin (nada fica para trás)."""
        p = plans.get(sku)
        return p is not None and p.unplaced <= EPS and p.physical_after.get(b.id, 0) <= EPS

    at: dict = {}
    for b in bins:
        if b.location_id is not None and b.location_id not in reserved and not b.locked:
            at.setdefault(b.location_id, []).append(b)

    def free(b) -> bool:
        """Sem nada no plano, e o que há nela hoje sai para outra bin."""
        return not b.contents and all(goes(s, b) for s in b.orig)

    def tenants(lid) -> dict:
        """{SKU: bins} dos que podem sair do endereço: só estão nele, com o saldo todo em bin e sozinhos nas bins."""
        out: dict = {}
        bad: set = set()
        for b in at.get(lid, ()):
            for s in b.contents:
                p = plans.get(s)
                if (len(b.contents) > 1 or s not in by_sku or p is None or p.secondary or p.shortage or p.excess
                        or any(x.location_id != lid for x, _m in p.allocations)):
                    bad.add(s)
                out.setdefault(s, []).append(b)
        return {s: v for s, v in out.items() if s not in bad}

    def fill_up(sku: str, need: int, cands: list, used: int = 0) -> list:
        """[(bin, unidades)] com as menos bins possíveis, na ordem de capacidade; [] se não couber tudo."""
        best: list = []
        groups = [[b for b in cands if b.type_id == t] for t in sorted({b.type_id for b in cands})] if prm.single_type else [cands]
        for g in groups:
            out, rest = [], need
            for b in sorted(g, key=lambda b: (-cap(sku, b.type_id), b.seq, b.id)):
                m = min(cap(sku, b.type_id), rest)
                if m <= 0 or (prm.max_bins and used + len(out) >= prm.max_bins):
                    break
                out.append((b, m))
                rest -= m
            if rest <= 0 and (not best or len(out) < len(best)):
                best = out
        return best

    def new_home(sku: str, avoid: set, taken: set) -> list:
        """O endereço que recebe inteiro quem sai, em bins vazias hoje e no plano: o que sobra menos."""
        best = None
        for l, bs in at.items():
            if l in avoid:
                continue
            clean = [b for b in bs if not b.contents and not b.orig and b.id not in taken]
            if not clean:
                continue
            got = fill_up(sku, plans[sku].needed, clean)
            if got:
                key = (len(got), sum(cap(sku, b.type_id) for b, _m in got), addr_of.get(l, ""), l)
                if best is None or key < best[0]:
                    best = (key, got)
        return best[1] if best else []

    log: list = []  # para desfazer a tentativa: (bin, conteúdo, uso)

    def put(p, alloc: list) -> None:
        for b, m in alloc:
            log.append((b, dict(b.contents), b.used))
            b.contents[p.sku] = b.contents.get(p.sku, 0) + m
            b.used = b.contents[p.sku] / (cap(p.sku, b.type_id) or b.contents[p.sku])
            p.allocations.append((b, m))
        p.shortage = max(0, math.ceil(p.needed - sum(m for _b, m in p.allocations) - EPS))
        p.reset()

    def clear(p) -> None:
        for b, _m in p.allocations:
            log.append((b, dict(b.contents), b.used))
            b.contents.pop(p.sku, None)
            b.used = 0.0
        p.allocations = []

    def edit(sku: str):
        old = plans[sku]
        p = dataclasses.replace(old, allocations=list(old.allocations), orig_bins=list(old.orig_bins), rescue=list(old.rescue))
        p.reset()
        plans[sku] = p
        return p

    def extra(sku: str, lid) -> list:
        """Bins vazias ou novas no espaço livre do nível, para o que ainda falta do SKU no endereço."""
        def store(skus, _fill, _split, new):
            for b in new:
                p = plans[skus[0]]
                m = min(cap(sku, b.type_id), p.shortage)
                if m <= 0 or (prm.max_bins and len({x.id for x, _m in p.allocations}) >= prm.max_bins) or (
                        prm.single_type and any(x.type_id != b.type_id for x, _m in p.allocations)):
                    break
                put(edit(sku), [(b, m)])
        if not (prm.short_reuse or prm.short_add):
            return []
        return _more_bins(bins, plans, by_sku, [sku], types, prm, reserved, lambda s, t, f: cap(s, t), full, True, store,
                          ops, partial=True, only={sku: [lid]}, also=(lid,))

    def move_out(names: list, avoid: set) -> bool:
        homes, taken = {}, set()
        for s in names:
            homes[s] = new_home(s, avoid, taken)
            if not homes[s]:
                return False
            taken |= {b.id for b, _m in homes[s]}
        for s in names:
            p = edit(s)
            clear(p)
            put(p, homes[s])
        return True

    def attempt(run) -> Optional[tuple]:
        """Faz uma tentativa e a desfaz: (custo, o que refaz). None se ela não resolve o SKU inteiro."""
        old_plans, old_bins = dict(plans), list(bins)
        log.clear()
        got = run()
        cost = None
        if got is not None:
            changed = [s for s in plans if plans[s] is not old_plans[s]]
            units = sum(sum(m.qty for m in plans[s].moves) - sum(m.qty for m in old_plans[s].moves) for s in changed)
            cost = (units, sum(1 for op in got if op["kind"] == "add"), len(got))
        state = ({b.id: (b, dict(b.contents), b.used) for b, _c, _u in log}, {s: plans[s] for s in plans if plans[s] is not old_plans[s]},
                 list(bins), got)
        for b, c, u in reversed(log):
            b.contents, b.used = c, u
        for op in got or pending:
            _room_undo(room, op)
        pending.clear()
        plans.update(old_plans)
        bins[:] = old_bins
        return (cost, state) if cost is not None else None

    pending: list = []  # operações de uma tentativa que não deu certo

    def leave(sku: str, lid, names: list):
        """O SKU vai inteiro para `lid`, de onde saem `names`."""
        if not move_out(names, {lid}):
            return None
        p = edit(sku)
        clear(p)
        p.shortage = p.needed
        got = sorted((b for b in at.get(lid, ()) if free(b)), key=lambda b: (-cap(sku, b.type_id), b.seq, b.id))
        if prm.single_type and got:
            got = [b for b in got if b.type_id == got[0].type_id]
        alloc, rest = [], p.needed
        for b in got[:prm.max_bins] if prm.max_bins else got:
            m = min(cap(sku, b.type_id), rest)
            if m > 0:
                alloc.append((b, m))
                rest -= m
        put(p, alloc)
        new = extra(sku, lid) if rest > 0 else []
        pending[:] = new
        return new if not plans[sku].shortage else None

    def stay(sku: str, lid, level: str, donors: list, names: list):
        """O SKU fica em `lid` e recebe as bins `donors`, do mesmo nível; `names` = os vizinhos que saem delas."""
        new = extra(sku, lid)
        pending[:] = new
        if not move_out(names, {lid} | {b.location_id for b in donors}):
            return None
        gone = [b for op in ops + new for b in op["removed"]]
        nid = max([b.id for b in bins + donors + gone] + [0]) + 1  # o grupo pode não ter nenhuma bin
        for b in donors:
            p = plans[sku]
            m = min(cap(sku, b.type_id), p.shortage)
            if m <= 0:
                break
            if b.type_id in (prm.fractions or ()) and any(x.location_id == lid and x.type_id in prm.fractions for x in bins):
                continue  # um compartimento por endereço
            if not free(b) or (prm.max_bins and len({x.id for x, _m in p.allocations}) >= prm.max_bins) or (
                    prm.single_type and any(x.type_id != b.type_id for x, _m in p.allocations)):
                continue
            seq = max([x.seq for x in bins + gone if x.location_id == lid and x.type_id == b.type_id] + [0]) + 1
            nb = PoolBin(nid, lid, addr_of.get(lid, ""), b.type_id, seq, level, type_code=b.type_code)
            nid += 1
            bins.remove(b)
            bins.append(nb)
            new = new + [{"kind": "move", "location_id": lid, "address": nb.address, "level": level, "parent": b.type_id,
                          "child": b.type_id, "k": 1, "removed": [b], "created": [nb], "sku": sku, "unknown_room": False,
                          "partial": True}]
            pending[:] = new
            put(edit(sku), [(nb, m)])
        return new if not plans[sku].shortage else None

    def trim(run, names: list, r) -> tuple:
        """Tira da saída encontrada quem não precisava mudar: (resultado, quem muda)."""
        for s in list(names):
            less = [x for x in names if x != s]
            r2 = attempt(lambda: run(less))  # noqa: B023
            if r2 is not None and r2[0] <= r[0]:
                r, names = r2, less
        return r, names

    moved_for: dict = {}
    for sku in todo:
        p = plans[sku]
        if p.unplaced <= EPS or not p.shortage:
            continue
        # onde ele caberia: o endereço com menos unidades de outros a tirar primeiro
        tries: list = []
        home = {l for l, q in p.current.items() if q > EPS} | {b.location_id for b, _m in p.allocations}
        for l in itertools.chain(at, room.get("bare") or ()):
            if l in home:
                continue
            bs = at.get(l, [])
            have = sum(cap(sku, b.type_id) for b in bs if free(b))
            who = sorted(tenants(l).items(), key=lambda kv: (plans[kv[0]].needed / max(1, sum(cap(sku, b.type_id) for b in kv[1])), kv[0]))
            more = 0
            sid, led = slot_of.get(l), room.get("ledger")
            if (prm.short_reuse or prm.short_add) and led is not None and sid is not None and (fr := led.free(sid)) is not None:
                more = max([int(fr * n + EPS) * cap(sku, t) for t, n in (led.slots[sid].caps or {}).items()] + [0])
            names: list = []
            while have + more < p.needed and who:
                s, sb = who.pop(0)
                names.append(s)
                have += sum(cap(sku, b.type_id) for b in sb)
            if have + more >= p.needed:
                tries.append((sum(plans[s].needed for s in names), 0 if have >= p.needed else 1, addr_of.get(l, ""), l, names))
        tries.sort(key=lambda x: x[:4])
        best = None
        for _u, _n, _a, l, names in tries[:ROOM_TRIES]:
            r = attempt(lambda: leave(sku, l, names))  # noqa: B023
            if r is not None and (best is None or r[0] < best[0]):
                r, names = trim(lambda ns: leave(sku, l, ns), names, r)  # noqa: B023
                best = (*r, names)
        # ficar onde está, com bins do mesmo nível
        for l in sorted({l for l, _b, _q in p.left}, key=lambda l: addr_of.get(l, "")):
            lv = [b.level for b, _m in p.allocations if b.location_id == l]
            level = max(sorted(set(lv)), key=lv.count) if lv else ""
            sid = slot(l, level)
            if sid is None or l in reserved or l in (room.get("away") or ()):
                continue  # endereço de outra condição ou faixa: o SKU sai dele, não ganha bins ali
            near = [m for m, bs in at.items() if m != l and any(slot(m, b.level) == sid for b in bs)]
            fits = lambda b: cap(sku, b.type_id) and b.id not in made and slot(b.location_id, b.level) == sid  # noqa: B023,E731
            donors = [b for m in near for b in at[m] if free(b) and b.orig and fits(b)]
            who = sorted(((s, sb) for m in near for s, sb in tenants(m).items() if all(fits(b) for b in sb)),
                         key=lambda x: (plans[x[0]].needed / sum(cap(sku, b.type_id) for b in x[1]), x[0]))
            names = []
            for _i in range(ROOM_TRIES):
                r = attempt(lambda: stay(sku, l, level, donors, names))  # noqa: B023
                if r is not None:
                    if best is None or r[0] < best[0]:
                        r, names = trim(lambda ns: stay(sku, l, level, donors, ns), names, r)  # noqa: B023
                        best = (*r, names)
                    break
                if not who:
                    break
                while who:  # só entra quem tem para onde ir
                    s, sb = who.pop(0)
                    if new_home(s, {l} | {b.location_id for b in donors + sb}, set()):
                        names = names + [s]
                        donors = donors + sb
                        break
        if best is None:
            continue
        _cost, (touched, new_plans, new_bins, new_ops), names = best
        for b, c, u in touched.values():
            b.contents, b.used = c, u
        plans.update(new_plans)
        bins[:] = new_bins
        ops += new_ops
        for op in new_ops:
            _room_undo(room, op, -1)
        made |= {b.id for op in new_ops for b in op["created"]}
        at.clear()
        for b in bins:
            if b.location_id is not None and b.location_id not in reserved and not b.locked:
                at.setdefault(b.location_id, []).append(b)
        p = plans[sku]
        p.staged, p.note = 0, ""
        moved_for[sku] = names
        p.rescue = [x for x in p.rescue if x["kind"] not in ("staging", "stay")]
        to = {b.address for b, _m in p.allocations}
        if not {b.location_id for b, _m in p.allocations} & home:
            p.rescue.append({"kind": "whole", "to": ", ".join(sorted(to))})
        names = [s for s in names if not set(plans[s].planned) <= {l for l, q in plans[s].current.items() if q > EPS}]
        if names:  # quem só trocou de destino no plano e continua no endereço de hoje não entra
            p.rescue.append({"kind": "room", "skus": names})
        for kind in ("move", "add"):
            mine = [op for op in new_ops if op["kind"] == kind]
            if mine:
                x = {"kind": kind, "n": len(mine), "type": types[mine[0]["child"]].code, "to": mine[0]["address"],
                     "level": mine[0]["level"], "unknown_room": any(op["unknown_room"] for op in mine)}
                if kind == "move":
                    x["from"] = sorted({b.address for op in mine for b in op["removed"]})
                p.rescue.append(x)
    if not moved_for:
        return res
    dem = list(demands) + [SimpleNamespace(current=p.current, default_location_id=None) for p in plans.values() if p.sku not in by_sku]
    out = rebuild_pool_result(bins, dem, list(plans.values()), types, prm, reserved, no_dims)
    for k_ in ("solver", "orphans", "displaced", "fixed_pids", "focus", "direct", "notes"):
        setattr(out, k_, getattr(res, k_))
    out.reshape = ops
    return out


def _more_bins(bins, plans, by_sku, skus, types, prm, reserved, cap, fill, split_ok, resolve, prev, partial=False,
               only: Optional[dict] = None, also: tuple = ()) -> list:
    """Bins a mais no endereço de cada SKU sem bin: vazias trazidas de outros endereços e/ou novas, no espaço livre do
    nível. Retorna as operações que ficaram (as bins que o SKU de fato usa). `partial`: para guardar o que couber, sem
    precisar resolver o SKU inteiro (`resolve` recebe as bins novas); `only` {SKU: endereços}: só nesses endereços (`also`: valem
    também estes, sem nenhuma bin hoje)."""
    room = prm.room or {}
    slot_of: dict = room.get("slot") or {}
    ledger = room.get("ledger")
    addr_of = dict(room.get("addr") or {})
    for b in bins:
        if b.location_id is not None:
            addr_of.setdefault(b.location_id, b.address)
    fractions = prm.fractions or set()
    pool_locs = sorted({b.location_id for b in bins if b.location_id is not None and b.location_id not in reserved},
                       key=lambda l: addr_of.get(l, ""))
    from services.pool_optimizer import PoolBin

    # nº interno que nenhuma bin teve no plano, nem as que já saíram dele
    nxt = [max([b.id for b in bins] + [b.id for op in prev for b in op["removed"] + op["created"]] + [0]) + 1]
    # bin pai que só existe depois de juntar compartimentos: não muda de endereço também (no plano, a divisória sai depois)
    joined = {b.id for op in prev if op["kind"] == "join" for b in op["created"]}
    kept: list = []

    def slot(lid, level):
        base = slot_of.get(lid)
        if base is None:
            return None
        return base[:4] + (level,) if level else base

    def free_of(sid):
        """Fração livre do nível. A bin que está ali sem capacidade cadastrada (não caberia) ocupa a largura dela."""
        fr = ledger.free(sid) if (ledger is not None and sid is not None) else None
        if fr is None:
            return None
        caps_ = ledger.slots[sid].caps
        odd = {t: n for t, n in (ledger.usage.get(sid) or {}).items() if n > 0 and not caps_.get(t)}
        if odd:
            width = max([n * types[t].fw for t, n in caps_.items() if t in types and types[t].fw] + [0.0])
            if not width or any(t not in types or not types[t].fw for t in odd):
                return 0.0
            fr -= sum(n * types[t].fw for t, n in odd.items()) / width
        return max(0.0, fr)

    def fits_level(L, sid, t) -> bool:
        """O tipo cabe no nível? Vale a capacidade e o vão cadastrados. Sem capacidade própria do tipo no nível, só o que
        não é maior (altura, largura e comprimento por fora) que as bins que já estão ali: é o que se sabe que cabe."""
        sl = ledger.slots.get(sid) if (ledger is not None and sid is not None) else None
        if t in (sl.blocked if sl is not None else (room.get("blocked") or {}).get(L, ())):
            return False
        if sl is not None and sl.caps:
            if not sl.caps.get(t):
                return False
            if t not in sl.derived:
                return True
        here = {b.type_id for b in at.get(L, ()) if sid is None or slot(L, b.level) == sid}
        if sl is not None:
            here |= {x for x, n in (ledger.usage.get(sid) or {}).items() if n > 0} | (set(sl.caps or ()) - sl.derived)
        if t in here:
            return True
        b, known = types[t], [types[x] for x in here if x in types and types[x].has_dims]
        if not known or not b.has_dims:
            return False
        return ((sl is not None and sl.height is not None or b.oh <= max(x.oh for x in known) + EPS)
                and b.ow <= max(x.ow for x in known) + EPS and b.ol <= max(x.ol for x in known) + EPS)

    # Índices das bins para procurar o endereço sem varrer todas elas a cada SKU × endereço × tipo. Valem enquanto nada
    # muda; são refeitos (`index`) depois de cada SKU que ganha bins.
    at: dict = {}  # endereço -> bins
    can_use: dict = {}  # endereço -> {tipo: nº de bins sem nada no plano}
    alone: dict[str, dict] = {}  # SKU -> endereço -> bins só com ele
    donors_t: dict[int, list] = {}  # tipo -> bins vazias que podem mudar de endereço, em ordem
    donors_s: dict[tuple, list] = {}  # (tipo, nível) -> idem, só as desse nível
    donors_at: dict[tuple, int] = {}  # (endereço, tipo) -> quantas delas estão no endereço
    donors_ls: dict[tuple, int] = {}  # (endereço, tipo, nível) -> idem, no nível
    space_memo: dict[tuple, tuple] = {}
    open_locs: list = []  # endereços do pool em que cabe ao menos uma bin a mais

    def index() -> None:
        for x in (at, can_use, alone, donors_t, donors_s, donors_at, donors_ls, space_memo):
            x.clear()
        for b in bins:
            at.setdefault(b.location_id, []).append(b)
            if b.locked and not (b.extra and not b.contents):
                continue
            if b.contents:
                if len(b.contents) == 1:
                    alone.setdefault(next(iter(b.contents)), {}).setdefault(b.location_id, []).append(b)
                continue
            if not b.extra:  # o compartimento a mais não recebe SKU ali, mas pode ir para outro endereço
                n_t = can_use.setdefault(b.location_id, {})
                n_t[b.type_id] = n_t.get(b.type_id, 0) + 1
            if prm.short_reuse and not b.orig and b.id not in joined and b.location_id is not None and b.location_id not in reserved:
                donors_t.setdefault(b.type_id, []).append(b)
        for t, lst in donors_t.items():
            lst.sort(key=lambda b: (b.address, b.seq, b.id))
            for b in lst:
                s_ = slot(b.location_id, b.level)
                donors_s.setdefault((t, s_), []).append(b)
                donors_at[(b.location_id, t)] = donors_at.get((b.location_id, t), 0) + 1
                donors_ls[(b.location_id, t, s_)] = donors_ls.get((b.location_id, t, s_), 0) + 1
        open_locs[:] = [] if only is not None else [l for l in pool_locs if space(l, slot(l, ""))[1]]

    def near(L, sid, t) -> int:
        """Bins vazias do tipo no mesmo nível, em outro endereço (trazê-las não ocupa espaço a mais)."""
        return len(donors_s.get((t, sid), ())) - donors_ls.get((L, t, sid), 0)

    def space(L, sid) -> tuple:
        """(nível sem capacidade conhecida?, {tipo: (quantas bins cabem a mais sem contar as do mesmo nível, vazias do
        mesmo nível, vazias de outros endereços)}) — só os tipos que cabem no nível e de que dá para levar ao menos uma."""
        if (L, sid) not in space_memo:
            fr = free_of(sid)
            out = {}
            for t in sorted(types):
                n = math.inf if fr is None else int(math.floor((fr + EPS) * (ledger.slots[sid].caps.get(t) or 0)))
                n_near = near(L, sid, t)
                if (n > 0 or n_near > 0) and fits_level(L, sid, t):
                    out[t] = (n, n_near, len(donors_t.get(t, ())) - donors_at.get((L, t), 0))
            space_memo[(L, sid)] = (fr is None, out)
        return space_memo[(L, sid)]

    def pick_donors(L, sid, t, n) -> list:
        """As `n` primeiras bins vazias do tipo em outros endereços: as do mesmo nível antes."""
        out = [b for b in donors_s.get((t, sid), ()) if b.location_id != L][:n]
        for b in donors_t.get(t, ()):
            if len(out) >= n:
                break
            if b.location_id != L and slot(b.location_id, b.level) != sid:
                out.append(b)
        return out

    in_pool = set(pool_locs) | set(also)
    index()
    # 1ª volta: só o que resolve o SKU inteiro; 2ª (com a área de espera): ajuda em parte quem ainda falta
    turns = [] if partial else [(s_, False) for s_ in skus]
    for sku, partial_ok in turns + ([(s_, True) for s_ in skus] if partial or prm.short_staging else []):
        p = plans[sku]
        if not p.shortage:
            continue
        need = p.needed
        alloc: dict = {}
        for b, m in p.allocations:
            alloc[b.location_id] = alloc.get(b.location_id, 0) + m
        d = by_sku[sku]
        cands = sorted(alloc, key=lambda l: (-alloc[l], addr_of.get(l, "")))
        cands += sorted((l for l in d.current if l not in cands), key=lambda l: (-d.current[l], addr_of.get(l, "")))
        if d.default_location_id and d.default_location_id not in cands:
            cands.append(d.default_location_id)
        cands = [l for l in cands if l in in_pool]
        first = set(cands)
        cap_t = {t: c for t in types if (c := cap(sku, t, fill)) > 0}
        best, first_part = None, None
        if only is not None:
            where = [l for l in only[sku] if l in in_pool]
        else:
            where = itertools.chain(cands, (l for l in open_locs if l not in first))
        for L in where:
            part = None
            lv = [b.level for b, _m in p.allocations if b.location_id == L] if L in alloc else []
            level = max(sorted(set(lv)), key=lv.count) if lv else ""
            sid = slot(L, level)
            unknown, room_t = space(L, sid)
            if not room_t:
                continue
            if split_ok:
                rest = p.shortage
            else:
                avail = (sum(cap_t.get(t, 0) * n for t, n in can_use.get(L, {}).items())
                         + sum(cap_t.get(b.type_id, 0) for b in alone.get(sku, {}).get(L, ())))
                rest = need - avail
            if rest <= 0:
                continue
            here_t = None
            opts = []
            for t, (n_room, n_near, n_far) in room_t.items():
                c = cap_t.get(t)
                if not c:
                    continue
                n = math.ceil(rest / c)
                n_don = min(n, n_far)
                n_new = n - n_don
                fit = n  # quantas bins a mais cabem (no nível e nas fontes permitidas)
                if n_new and not prm.short_add:
                    fit = n_don
                fit = min(fit, n_room + min(n, n_near))
                if t in fractions:  # um compartimento por endereço
                    fit = min(fit, 0 if any(b.type_id in fractions for b in at.get(L, ())) else 1)
                if fit <= 0:
                    continue
                if fit >= n:
                    if here_t is None:
                        here_t = {b.type_id for b in at.get(L, ())}
                    vol = (types[t].unit_volume_cm3 or 0.0) * n
                    # empate: o tipo das bins que já estão no endereço (as bins a mais ficam iguais às do lado)
                    opts.append(((n_new, n, 0 if t in here_t else 1, vol, t), t, n))
                elif part is None or fit * c > part[0]:
                    # não resolve tudo: com a área de espera ligada, ajuda em parte (o resto vai para a espera)
                    part = (fit * c, (L, level, sid, t, fit, unknown))
            if opts:
                _key, t, n = min(opts, key=lambda o: o[0])
                best = (L, level, sid, t, n, unknown)
                break
            if part is not None and first_part is None:
                first_part = part[1]  # o primeiro endereço da ordem (onde o SKU já está) com espaço
        if best is None and partial_ok and first_part is not None:
            best = first_part
        if best is None:
            continue
        L, level, sid, t, n, unknown = best
        donors = pick_donors(L, sid, t, n)
        ops = []
        gone = [b for op in list(prev) + kept for b in op["removed"]]  # não repete o nº de uma bin que saiu no plano
        seq0 = max([b.seq for b in bins + gone if b.location_id == L and b.type_id == t] + [0])
        for i in range(n):
            nb = PoolBin(nxt[0], L, addr_of.get(L, ""), t, seq0 + i + 1, level,
                         type_code=types[t].code if t in types else str(t))
            nxt[0] += 1
            src = donors[i] if i < len(donors) else None
            op = {"kind": "move" if src is not None else "add", "location_id": L, "address": addr_of.get(L, ""),
                  "level": level, "parent": t, "child": t, "k": 1, "removed": [src] if src is not None else [],
                  "created": [nb], "sku": sku, "unknown_room": unknown}
            if partial:
                op["partial"] = True
            if src is not None:
                bins.remove(src)
            bins.append(nb)
            ops.append(op)
        # em parte, a bin que só troca de endereço no mesmo nível não ocupa espaço a mais
        same_level = lambda op: partial and any(slot(b.location_id, b.level) == sid for b in op["removed"])  # noqa: B023,E731
        if ledger is not None:
            for op in ops:
                # numa ajuda em parte, a bin pode não sair de onde está (SKU que não é aplicado): o lugar dela não é dado a outra
                for b in [] if partial else op["removed"]:
                    s_ = slot(b.location_id, b.level)
                    if s_ is not None:
                        ledger.commit({s_: {t: 1}}, {})
                if sid is not None and not same_level(op):
                    ledger.commit({}, {sid: {t: 1}})
        if partial:
            resolve([sku], fill, split_ok, [op["created"][0] for op in ops])
        else:
            resolve([sku], fill, split_ok)
        for op in ops:
            nb = op["created"][0]
            if nb.contents:
                kept.append(op)
                continue
            bins.remove(nb)  # a bin a mais não foi usada: desfaz
            for b in op["removed"]:
                bins.append(b)
            if ledger is not None:
                for b in [] if partial else op["removed"]:
                    s_ = slot(b.location_id, b.level)
                    if s_ is not None:
                        ledger.commit({}, {s_: {t: 1}})
                if sid is not None and not same_level(op):
                    ledger.commit({sid: {t: 1}}, {})
        if plans[sku] is not p:  # sem melhora, tudo voltou a ser como era: os índices continuam valendo
            index()
        mine = [op for op in ops if any(op is k for k in kept)]
        moved = [op for op in mine if op["kind"] == "move"]
        added = [op for op in mine if op["kind"] == "add"]
        p2 = plans[sku]
        code = types[t].code if t in types else str(t)
        if moved:
            p2.rescue.append({"kind": "move", "n": len(moved), "type": code, "to": addr_of.get(L, ""), "level": level,
                              "from": sorted({b.address for op in moved for b in op["removed"]})})
        if added:
            p2.rescue.append({"kind": "add", "n": len(added), "type": code, "to": addr_of.get(L, ""), "level": level,
                              "unknown_room": unknown})
    return kept
