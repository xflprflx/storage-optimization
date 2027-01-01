"""Ponte entre o banco e a otimização cega (pool de bins): carrega o escopo, executa e aplica o plano."""
from __future__ import annotations

import itertools
import time
from dataclasses import replace
from decimal import Decimal
from typing import Optional

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from models import Product, ShelfLevel, StockItem, StockPolicy, StorageLocation
from services import solve_control
from services.bin_optimizer import ProductUnit
from services.bin_repeats import fraction_ids, lock_extra
from services.optimization_service import MAX_SCOPE, load_types
from services.pool_optimizer import PoolBin, PoolParams, PoolResult, SkuDemand, optimize_pool
from services.stock_service import refresh_occupancy, sync_default_locations
from services.i18n import _


def _f(v) -> Optional[float]:
    return float(v) if v is not None else None


def _chunks(ids, n=900):
    ids = list(ids)
    for i in range(0, len(ids), n):
        yield ids[i:i + n]


def load_pool(db: Session, location_ids: list[int], basis: str = "stock", focus: Optional[set] = None,
              bin_source: str = "free", unit_run: str = "branch", rule=None):
    """Retorna {(filial, armazém): (bins, demandas, endereços reservados, SKUs sem dimensão)} e notas.
    `focus` = ids dos produtos a otimizar (filtro de SKU/material): os demais produtos do escopo ficam onde estão e as
    bins que eles ocupam ficam travadas (fora do pool); as bins livres do escopo inteiro ficam disponíveis.
    `rule` (services/qty_rule.QtyRule): condição por SKU sobre a base, no endereço padrão."""
    from services.qty_rule import over_note, quantity

    locs: dict[int, tuple] = {}
    for ch in _chunks(location_ids):
        for lid, addr, b, w in db.execute(select(StorageLocation.id, StorageLocation.address, StorageLocation.branch_id,
                                                 StorageLocation.warehouse_id).where(StorageLocation.id.in_(ch))
                                          .order_by(StorageLocation.id)):
            locs[lid] = (addr, b, w)
    groups: dict[tuple, dict] = {}

    def g(lid):
        _x, b, w = locs[lid]
        return groups.setdefault((b, w), {"bins": [], "demands": {}, "reserved": set(), "no_dims": [], "fixed": {}})

    # bins físicas (mesma numeração do conteúdo por bin) + o que cada uma guarda hoje
    from models import BinContent, BinType
    from services.bin_content_service import physical_bins

    codes = dict(db.execute(select(BinType.id, BinType.code)).all())
    by_key: dict[tuple, PoolBin] = {}
    nid = 0
    for lid, plist in physical_bins(db, locs).items():
        for pb in plist:
            nid += 1
            b = PoolBin(nid, lid, locs[lid][0], pb.type_id, pb.seq, pb.level, type_code=codes.get(pb.type_id, ""))
            g(lid)["bins"].append(b)
            by_key[(lid, pb.type_id, pb.seq)] = b
    for ch in _chunks(locs):
        for bc_loc, bc_t, bc_seq, sku, q in db.execute(
            select(BinContent.location_id, BinContent.bin_type_id, BinContent.seq, Product.sku, BinContent.quantity)
            .join(Product, Product.id == BinContent.product_id).where(BinContent.location_id.in_(ch))
            .order_by(BinContent.id)
        ):
            b = by_key.get((bc_loc, bc_t, bc_seq))
            if b is not None and q > 0:
                b.orig[sku] = b.orig.get(sku, 0) + float(q)

    # SKUs: saldo nos endereços do escopo + produtos cujo endereço padrão está no escopo
    # (em ordem fixa: na disputa por uma bin ou um endereço direto, a ordem dos SKUs muda o plano)
    prods: dict[int, Product] = {}
    stock: dict[tuple, dict[int, float]] = {}  # (grupo, produto) -> {endereço: saldo}
    for ch in _chunks(locs):
        for si in db.scalars(select(StockItem).where(StockItem.location_id.in_(ch), StockItem.quantity > 0).order_by(StockItem.id)):
            gk = (locs[si.location_id][1], locs[si.location_id][2])
            stock.setdefault((gk, si.product_id), {})[si.location_id] = float(si.quantity)
            prods[si.product_id] = None
        # produtos cujo endereço padrão (política de estoque da filial) está no escopo
        for pol in db.scalars(select(StockPolicy).where(StockPolicy.default_location_id.in_(ch)).order_by(StockPolicy.id)):
            prods.setdefault(pol.product_id, None)
            gk = (locs[pol.default_location_id][1], locs[pol.default_location_id][2])
            stock.setdefault((gk, pol.product_id), {})
    missing = [pid for pid, p in prods.items() if p is None]
    for ch in _chunks(missing):
        for p in db.scalars(select(Product).where(Product.id.in_(ch))):
            prods[p.id] = p
    # política de estoque (endereço padrão, min/max) de cada produto nas filiais do escopo
    pols: dict[tuple, StockPolicy] = {}
    branch_ids = {b for _a, b, _w in locs.values()}
    for ch in _chunks(list(prods)):
        for pol in db.scalars(select(StockPolicy).where(StockPolicy.product_id.in_(ch),
                                                        StockPolicy.branch_id.in_(branch_ids))):
            pols[(pol.product_id, pol.branch_id)] = pol
    notes: list[str] = []
    no_level: dict[str, list[str]] = {}  # nível que faltou -> SKUs
    over: list[tuple] = []
    from services.packaging import branch_modes, load_products, product_packs, run_mode

    bmodes = branch_modes(db)  # unitização: o modo da filial do grupo, restringido pela rodada
    pprods = load_products(db, list(prods))
    pk_cache: dict = {}

    def packs_of(pid, gk):
        mode = run_mode(bmodes.get(gk[0], "off"), unit_run)
        if (pid, mode, gk[0]) not in pk_cache:  # só as embalagens habilitadas na filial do grupo
            pk_cache[(pid, mode, gk[0])] = product_packs(pprods.get(pid), mode, gk[0])
        return pk_cache[(pid, mode, gk[0])]

    def dflt_of(p, gk):
        pol = pols.get((p.id, gk[0]))
        d = pol.default_location_id if pol is not None else None
        return d if d in locs and (locs[d][1], locs[d][2]) == gk else None
    for (gk, pid), cur in stock.items():
        p = prods[pid]
        grp = groups.setdefault(gk, {"bins": [], "demands": {}, "reserved": set(), "no_dims": [], "fixed": {}})
        if focus is not None and pid not in focus:
            grp["fixed"][p.sku] = pid  # fora do foco: fica como está, nas bins de hoje
            u_ = ProductUnit(p.sku, 0, _f(p.height), _f(p.width), _f(p.length), _f(p.weight), *packs_of(pid, gk))
            if bin_source == "any" and u_.has_dims and sum(cur.values()) > 0:
                # pode ser desalojado se o foco usar a bin dele (realocado ou órfão, conforme a opção)
                grp.setdefault("secondary", []).append(SkuDemand(p.sku, pid, u_, sum(cur.values()), dict(cur), dflt_of(p, gk)))
            else:
                grp.setdefault("pinned", set()).add(p.sku)
            continue
        unit = ProductUnit(p.sku, 0, _f(p.height), _f(p.width), _f(p.length), _f(p.weight), *packs_of(pid, gk))
        dflt = dflt_of(p, gk)
        if not unit.has_dims:
            grp["no_dims"].append(p.sku)
            grp["reserved"] |= set(cur) | ({dflt} if dflt else set())
            continue
        qty = sum(cur.values())
        if dflt:
            pol = pols[(pid, gk[0])]
            here = float(cur.get(dflt, 0))
            q_, miss = quantity(basis, rule, here, pol.min_level, pol.max_level)
            qty = q_ + sum(q for l, q in cur.items() if l != dflt)
            if miss:
                no_level.setdefault(miss, []).append(p.sku)
            if q_ < here:
                over.append((p.sku, here, q_))
        if qty <= 0:
            continue
        grp["demands"][pid] = SkuDemand(p.sku, pid, unit, qty, dict(cur), dflt)
    if focus is not None:
        for grp in groups.values():
            # "só bins livres": toda bin com produto fora do foco fica travada; "qualquer bin": só as de produtos que
            # não podem ser desalojados (sem dimensões / sem saldo)
            fixed = set(grp.get("fixed", {})) if bin_source != "any" else set(grp.get("pinned", set()))
            for b in grp["bins"]:
                if fixed & set(b.orig):
                    b.locked = True  # guarda produto fora do foco: não entra no pool
    for miss, skus in sorted(no_level.items()):
        label = _("nível mínimo") if miss == "min" else _("nível máximo")
        notes.append(_("{len} SKU(s) sem {label} cadastrado usaram o saldo atual: ", len=len(skus), label=label)
                     + ", ".join(sorted(skus)[:10]) + ("…" if len(skus) > 10 else "") + ".")
    if over:
        notes.append(over_note(over))
    return groups, locs, notes


def load_room(db: Session, location_ids: list[int], types: dict, bins: list) -> dict:
    """Espaço dos níveis, para acrescentar bins a um endereço (alternativas para falta de bin, services/pool_rescue):
    {"slot": {endereço: chave do nível}, "ledger": LevelLedger, "addr": {endereço: código}, "blocked": {endereço sem
    nível: tipos que não cabem em nenhum nível da estante}}. A chave do nível é a da otimização por endereço: (filial,
    armazém, corredor, estante, nível)."""
    from services.bin_optimizer import LevelLedger
    from services.level_service import bay_levels, usage_for
    from services.optimization_service import level_slots
    from services.structure_service import recalc_capacities

    slot: dict[int, tuple] = {}
    addr: dict[int, str] = {}
    in_bay: dict[int, tuple] = {}  # endereço só com a estante (sem nível)
    for ch in _chunks(location_ids):
        for lid, a, b, w, aisle, bay, level in db.execute(
                select(StorageLocation.id, StorageLocation.address, StorageLocation.branch_id,
                       StorageLocation.warehouse_id, StorageLocation.aisle, StorageLocation.bay, StorageLocation.level)
                .where(StorageLocation.id.in_(ch))):
            addr[lid] = a
            if bay and level:
                slot[lid] = (b, w, aisle, bay, level)
            elif bay:
                in_bay[lid] = (b, w, aisle, bay)
    keys = set(slot.values())
    for b in bins:  # bins guardadas em outro nível da mesma estante
        if b.level and b.location_id in slot:
            keys.add(slot[b.location_id][:4] + (b.level,))
    of_bay = {y: [lv["key"] for lv in bay_levels(db, *y)] for y in set(in_bay.values())}
    keys |= {k for ks in of_bay.values() for k in ks}
    if not keys:
        return {"slot": slot, "ledger": None, "addr": addr, "blocked": {}}
    recalc_capacities(db, {k[:4] for k in keys})  # capacidade calculada em dia (como na otimização por endereço)
    usage = usage_for(db, keys)
    slots = level_slots(db, usage, types)
    blocked = {lid: set.intersection(*(slots[k].blocked for k in of_bay[y])) for lid, y in in_bay.items() if of_bay[y]}
    return {"slot": slot, "ledger": LevelLedger(slots, {k: dict(u.used) for k, u in usage.items()}), "addr": addr,
            "blocked": blocked}


def run_pool(db: Session, location_ids: list[int], prm: PoolParams, basis: str = "stock", focus: Optional[set] = None):
    from services.or_engine import cached

    from services.optimization_service import load_splits

    prm.splits = load_splits(db) if not prm.unlimited else None  # bin pai <-> compartimentos (pool_family)
    prm.fractions = fraction_ids(db) if not prm.unlimited else None  # um compartimento por endereço (bin_repeats)
    key = (basis, tuple(sorted(focus)) if focus is not None else None)
    out = cached(db, "pool", location_ids, prm, key, lambda: _run_pool(db, location_ids, prm, basis, focus))
    from services.pool_rehome import plan_rehome

    results, locs, types, _notes = out
    plan_rehome(db, results, locs, types, prm)  # fora do cache: depende dos endereços padrão, que não estão na chave
    return out


def _run_pool(db: Session, location_ids: list[int], prm: PoolParams, basis: str = "stock", focus: Optional[set] = None):
    if len(location_ids) > MAX_SCOPE:
        raise ValueError(_("O escopo tem {len} endereços (limite {MAX_SCOPE}). Filtre por armazém ou corredor.", len=f"{len(location_ids):,}", MAX_SCOPE=f"{MAX_SCOPE:,}"))
    types = load_types(db)
    groups, locs, notes = load_pool(db, location_ids, basis, focus, prm.bin_source, prm.unitization, prm.rule)
    from services.packaging import pallet_notes

    notes.extend(pallet_notes([d.unit for grp in groups.values() for d in grp["demands"].values()], types.values()))
    if prm.fractions:
        for grp in groups.values():
            lock_extra(grp["bins"], prm.fractions)
    results: list[PoolResult] = []
    _no_fence_notes(db, groups, notes)
    if (prm.short_add or prm.short_reuse or prm.short_rearrange or prm.splits) and not prm.unlimited:
        prm.room = load_room(db, location_ids, types, [b for grp in groups.values() for b in grp["bins"]])
    groups, direct = _split_direct(db, groups, prm, set(location_ids), notes)
    groups = _split_by_condition(db, groups, notes)
    groups = _split_by_climate(db, groups, notes)
    elsewhere = _lock_misplaced(groups, notes) if not prm.unlimited else {}
    # o tempo limite do motor exato é da rodada toda: cada pool (armazém, condição, faixa) usa uma parte do que resta,
    # na proporção dos SKUs dele
    end = time.monotonic() + prm.time_limit if prm.engine == "or" and prm.time_limit else None
    n_left = sum(len(g["demands"]) for g in groups.values())
    ids = itertools.count(max([b.id for g in groups.values() for b in g["bins"]] + [0]) + 1)
    by_group: dict[tuple, PoolResult] = {}
    ctl = solve_control.current()
    for n_g, (gk, grp) in enumerate(sorted(groups.items(), key=lambda kv: (kv[0][0], kv[0][1] or 0,
                                                                           kv[0][2:] if len(kv[0]) > 2 else ())), 1):
        if ctl is not None:
            ctl.prepare(n_g, len(groups))
        run_prm = prm
        if end is not None and grp["demands"]:
            run_prm = replace(prm, time_limit=max(1.0, (end - time.monotonic()) * len(grp["demands"]) / n_left))
            n_left -= len(grp["demands"])
        if prm.short_rearrange and run_prm.room and len(gk) == 2 and focus is None:
            run_prm = replace(run_prm, room={**run_prm.room, "bare": _bare_addresses(db, gk, location_ids)})
        if run_prm.room and grp.get("away"):
            run_prm = replace(run_prm, room={**run_prm.room, "away": grp["away"]})
        gtypes, open_note = _open_types(db, types, grp["bins"], prm.unlimited)
        if open_note and open_note not in notes:
            notes.append(open_note)
        solve_control.release(db)
        r = optimize_pool(grp["bins"], list(grp["demands"].values()), gtypes, run_prm, grp["reserved"], grp["no_dims"],
                          grp.get("secondary") if (focus is not None and prm.bin_source == "any") else None)
        r.fixed_pids = dict(grp.get("fixed", {}))
        if prm.rule is not None and not prm.unlimited:
            _top_up(r, {d.sku: d.unit for d in grp["demands"].values()}, gtypes, prm)
        for n_ in r.notes or []:
            if n_ not in notes:
                notes.append(n_)
        if focus is not None:
            avail = [b for b in grp["bins"] if b.location_id not in grp["reserved"]]
            r.focus = {"skus": len(grp["demands"]), "locked_bins": sum(1 for b in avail if b.locked and not b.extra),
                       "free_bins": sum(1 for b in avail if not b.locked and not b.orig),
                       "fixed_skus": len(grp.get("fixed", {}))}
        _own_ids(r, ids)
        results.append(r)
        by_group[gk] = r
    _attach_misplaced(by_group, elsewhere, types)
    _count_extra(results, {b.id for lst in elsewhere.values() for _s, b, _g in lst}, types)
    for r in results:
        gone = {b.id for op in r.reshape or [] for b in op["removed"]}  # compartimento a mais que voltou a ser bin pai
        for p in r.plans:
            p.held = {b.id for b, _q in p.orig_bins if b.id not in gone and (b.locked or b.location_id in r.reserved_locations)}
            p.reset()
    if direct:
        if not results:
            results.append(PoolResult([], [], [], set()))
        results[0].direct = direct
    if results:
        for ch in _chunks(locs):
            results[0].stock.update({l: float(q) for l, q in db.execute(
                select(StockItem.location_id, func.sum(StockItem.quantity))
                .where(StockItem.location_id.in_(ch), StockItem.quantity > 0).group_by(StockItem.location_id))})
    return results, locs, types, notes


def _top_up(r: PoolResult, units: dict, types: dict, prm: PoolParams) -> None:
    """Condição que considera menos que o saldo: antes de deixar o excesso fora de bin, completa as bins que o SKU já
    ocupa sozinho no plano, até o enchimento máximo da rodada (nenhuma bin a mais é usada)."""
    from services.bin_optimizer import capacity

    params = prm.as_params()
    for p in r.plans:
        rest = p.excess
        if rest <= 0 or p.shortage or p.sku not in units:
            continue
        got: dict[int, float] = {}
        for b, m in p.allocations:
            got[b.id] = got.get(b.id, 0) + m
        for b in {b.id: b for b, _m in p.allocations}.values():
            if rest <= 0:
                break
            if b.type_id not in types or set(b.contents) - {p.sku}:
                continue
            add = min(rest, capacity(units[p.sku], types[b.type_id], params) - got[b.id])
            if add > 0:
                p.top_up[b.id] = add
                rest -= add
        if p.top_up:
            p.reset()  # recalcula com as unidades a mais
            r.units_volume_after += p.unit_vol * sum(p.top_up.values()) / 1000.0


def _no_fence_notes(db: Session, groups: dict, notes: list) -> None:
    """Aviso: SKUs com faixa de armazenagem (temperatura, umidade, luz ou risco) num pool cuja planta não tem cerca —
    sem cerca as faixas não valem e o otimizador pode levá-los a qualquer endereço."""
    from models import Branch
    from services.climate import address_climate, product_reqs

    for gk, grp in groups.items():
        dem = list(grp["demands"].values())
        if not dem:
            continue
        reqs = product_reqs(db, [d.product_id for d in dem])
        need = sorted({d.sku for d in dem if reqs.get(d.product_id) is not None})
        if not need:
            continue
        lids = {b.location_id for b in grp["bins"]} | {l for d in dem for l in d.current}
        cl = address_climate(db, gk[0], gk[1], lids) if lids else None
        if cl is not None and cl.active:
            continue
        br = db.get(Branch, gk[0])
        n_ = _("Filial {b} sem cerca na planta: {n} SKU(s) exigem faixa de armazenagem (temperatura, umidade, luz ou "
               "classe de risco), mas sem cerca a faixa não é verificada e eles podem ir para qualquer endereço. Desenhe "
               "as cercas na planta da filial: {v}", b=br.code if br else gk[0], n=len(need),
               v=", ".join(need[:10]) + ("…" if len(need) > 10 else "")) + "."
        if n_ not in notes:
            notes.append(n_)


def _split_direct(db: Session, groups: dict, prm: PoolParams, scope: set, notes: list) -> tuple[dict, list]:
    """Direto na estrutura (services/direct_store.py): os SKUs "só direto na estrutura" e os "bin ou direto" que já
    estão num nível direto saem do pool de bins e são distribuídos nos níveis diretos do escopo (o vão do nível é o
    contêiner). Bins que estejam num nível direto não entram no pool. Retorna (grupos, planos diretos)."""
    from services.direct_store import blocked_widths, direct_levels, plan_direct, product_handling

    pids = [d.product_id for g in groups.values() for d in g["demands"].values()]
    hand = product_handling(db, pids) if pids else {}
    plans = []
    params = prm.as_params()
    for gk, grp in groups.items():
        levels, dn = direct_levels(db, gk[0], gk[1], scope)
        for n_ in dn:
            if n_ not in notes:
                notes.append(n_)
        dlocs = {lid for lv in levels for lid, _a in lv.locs}
        if dlocs:
            grp["bins"] = [b for b in grp["bins"] if b.location_id not in dlocs]
        mine = [d for d in grp["demands"].values()
                if hand.get(d.product_id) == "direct"
                or (hand.get(d.product_id) == "any" and any(q > 0 and l in dlocs for l, q in d.current.items()))]
        if not mine:
            continue
        for d in mine:  # o saldo vai inteiro para o nível direto: o espaço nunca é menor que o dele (nem pela condição)
            d.qty = max(d.qty, sum(d.current.values()))
        out_ids = {d.product_id for d in mine}
        grp["demands"] = {k: d for k, d in grp["demands"].items() if d.product_id not in out_ids}
        allowed = _direct_allowed(db, gk, dlocs, mine)
        blocked = blocked_widths(db, levels, {d.product_id for d in mine}, params)
        plans += plan_direct(levels, mine, params, blocked, allowed)
    return groups, plans


def _direct_allowed(db: Session, gk: tuple, dlocs: set, demands: list):
    """O endereço do nível direto serve ao SKU: a mesma condição de armazenagem (tipo de estrutura) e, com cercas na
    planta, a faixa do endereço atende a exigida pelo produto."""
    from services.climate import address_climate, fits, product_reqs
    from services.structure_kinds import location_conditions, product_conditions

    lc = location_conditions(db, list(dlocs)) if dlocs else {}
    pc = product_conditions(db, [d.product_id for d in demands])
    cl = address_climate(db, gk[0], gk[1], dlocs) if dlocs else None
    reqs = product_reqs(db, [d.product_id for d in demands]) if cl is not None and cl.active else {}

    def ok(d, lid) -> bool:
        if lc.get(lid, "") != pc.get(d.product_id, ""):
            return False
        if cl is None or not cl.active:
            return True
        return fits(cl.key(lid), reqs.get(d.product_id))
    return ok


def _open_types(db: Session, types: dict, bins: list, unlimited: bool) -> tuple[dict, str]:
    """Bins abertas em cima no Pool: a carga pode passar da borda. Os SKUs mudam de endereço, então cada tipo usa a
    MENOR altura útil entre os níveis onde as bins dele estão neste pool (cabe em qualquer uma). Com bins
    ilimitadas (sem lugar definido), só o máximo acima da borda do tipo. Retorna (tipos, observação)."""
    from dataclasses import replace

    from services.bin_optimizer import EPS, open_height
    from services.level_service import usage_for

    opened = [t for t, b in types.items() if b.open_top and b.has_dims]
    if not opened:
        return types, ""
    vao_of: dict[int, Optional[float]] = {}
    if not unlimited:
        loc = {lid: (b, w, a, bay, lv) for lid, b, w, a, bay, lv in db.execute(
            select(StorageLocation.id, StorageLocation.branch_id, StorageLocation.warehouse_id, StorageLocation.aisle,
                   StorageLocation.bay, StorageLocation.level)
            .where(StorageLocation.id.in_({x.location_id for x in bins if x.type_id in opened})))}
        keys = {x.id: loc[x.location_id][:4] + (x.level or loc[x.location_id][4],) for x in bins
                if x.type_id in opened and x.location_id in loc and (x.level or loc[x.location_id][4])}
        usage = usage_for(db, set(keys.values())) if keys else {}
        vao_of = {bid: usage[k].height for bid, k in keys.items() if k in usage}
    out, used = dict(types), []
    for t in opened:
        b = types[t]
        hs = ([open_height(b, vao_of.get(x.id)) or b.h for x in bins if x.type_id == t]
              if not unlimited else [])
        uh = min(hs) if hs else (open_height(b, None) or b.h)
        if uh > b.h + EPS:
            out[t] = replace(b, unit_h=uh)
            used.append(b.code)
    note = (_("Bins abertas em cima ({codes}): a carga passa da borda até a menor altura livre entre os níveis onde as bins do tipo estão.",
              codes=", ".join(sorted(used))) if used else "")
    return out, note


def _split_by_condition(db: Session, groups: dict, notes: Optional[list] = None) -> dict:
    """Condição de armazenagem: cada pool (filial + armazém) vira um pool por condição — as bins das estruturas
    refrigeradas só recebem SKUs refrigerados, e vice-versa. Sem condição cadastrada, nada muda."""
    from services.structure_kinds import CONDITIONS, location_conditions, product_conditions

    loc_ids = {b.location_id for g in groups.values() for b in g["bins"]} | {
        l for g in groups.values() for d in g["demands"].values() for l in d.current}
    pids = [d.product_id for g in groups.values() for d in g["demands"].values()] + \
        [d.product_id for g in groups.values() for d in (g.get("secondary") or [])]
    lc, pcnd = location_conditions(db, loc_ids), product_conditions(db, pids)
    if not any(lc.values()) and not any(pcnd.values()):
        return groups
    out = {}
    for gk, grp in groups.items():
        conds = sorted({lc.get(b.location_id, "") for b in grp["bins"]} | {pcnd.get(d.product_id, "") for d in grp["demands"].values()})
        for c in conds:
            sub = dict(grp)
            sub["bins"] = [b for b in grp["bins"] if lc.get(b.location_id, "") == c]
            sub["demands"] = {k: d for k, d in grp["demands"].items() if pcnd.get(d.product_id, "") == c}
            sub["away"] = {l for d in sub["demands"].values() for l in d.current if lc.get(l, "") != c}
            if grp.get("secondary"):
                sub["secondary"] = [d for d in grp["secondary"] if pcnd.get(d.product_id, "") == c]
            if sub["bins"] or sub["demands"]:
                out[tuple(gk) + ((c,) if c else ())] = sub
            if c and sub["demands"] and not sub["bins"] and notes is not None:
                skus = sorted(d.sku for d in sub["demands"].values())
                n_ = _("{n} SKU(s) com condição de armazenagem {c}, mas nenhuma bin em estrutura dessa condição neste "
                       "escopo (ficam com falta de bin; confira a condição do produto e a do tipo de estrutura): {v}",
                       n=len(skus), c=_(CONDITIONS.get(c, c)), v=", ".join(skus[:10]) + ("…" if len(skus) > 10 else "")) + "."
                if n_ not in notes:
                    notes.append(n_)
    return out


def _lock_misplaced(groups: dict, notes: list) -> dict:
    """SKU guardado hoje numa bin de outra condição ou faixa: ele é planejado num pool, e a bin dele está em outro. A bin
    fica travada (não é dada a outro SKU nesta rodada) e volta para o plano do SKU em `_attach_misplaced`, com o passo de
    esvaziá-la. Retorna {grupo do SKU: [(SKU, bin, grupo da bin)]}."""
    owner: dict[tuple, dict] = {}  # (filial, armazém) -> {SKU: grupo}
    for gk, grp in groups.items():
        for d in list(grp["demands"].values()) + list(grp.get("secondary") or []):
            owner.setdefault(gk[:2], {})[d.sku] = gk
    out: dict[tuple, list] = {}
    for gk, grp in groups.items():
        own = owner.get(gk[:2], {})
        for b in grp["bins"]:
            for sku in b.orig:
                if own.get(sku, gk) != gk:
                    b.locked = True
                    out.setdefault(own[sku], []).append((sku, b, gk))
    skus = sorted({sku for lst in out.values() for sku, _b, _gk in lst})
    if skus:
        notes.append(_("{n} SKU(s) estão hoje em bin de estrutura com outra condição ou faixa de armazenagem. O plano os tira "
                       "dela quando há lugar certo, e essas bins só recebem outro SKU na próxima rodada: {v}", n=len(skus),
                       v=", ".join(skus[:10]) + ("…" if len(skus) > 10 else "")) + ".")
    return out


def _own_ids(r: PoolResult, ids) -> None:
    """As bins criadas no plano (fracionadas, juntadas, trazidas ou novas) são numeradas dentro de cada pool: aqui ganham
    um nº que nenhuma bin dos outros pools tem."""
    new = {b.id: next(ids) for op in r.reshape or [] for b in op["created"]}
    if not new:
        return
    seen: dict[int, PoolBin] = {id(b): b for b in r.bins}
    for op in r.reshape:
        seen.update((id(b), b) for b in op["created"] + op["removed"])
    for p in r.plans:
        seen.update((id(b), b) for b, _q in p.allocations + p.orig_bins)
        p.top_up = {new.get(i, i): q for i, q in p.top_up.items()}
        p.reset()
    seen.update((id(o[2]), o[2]) for o in r.orphans or [] if o[2] is not None)
    for b in seen.values():
        b.id = new.get(b.id, b.id)


def _attach_misplaced(by_group: dict, elsewhere: dict, types: dict) -> None:
    """Devolve a cada SKU as bins de outra condição em que ele está hoje (`_lock_misplaced`): as movimentações saem delas,
    e o que não tem bin no plano continua nelas. Elas entram nos indicadores do pool a que pertencem."""
    if not elsewhere:
        return
    # o cálculo trabalha com cópias das bins: valem as do resultado (as que o Aplicar numera de novo)
    now = {gk: {b.id: b for b in r.bins} for gk, r in by_group.items()}
    elsewhere = {gk: [(sku, now.get(bgk, {}).get(b.id, b), bgk) for sku, b, bgk in lst] for gk, lst in elsewhere.items()}
    seen: dict[int, tuple] = {}
    for gk, lst in elsewhere.items():
        plans = {p.sku: p for p in by_group[gk].plans} if gk in by_group else {}
        for sku, b, bgk in lst:
            seen[b.id] = (b, bgk)
            p = plans.get(sku)
            if p is None:
                continue
            if not any(x.id == b.id for x, _q in p.orig_bins):
                p.orig_bins = list(p.orig_bins) + [(b, b.orig[sku])]
                p.reset()
    for p in (p for r in by_group.values() for p in r.plans):  # o que continua nelas, inclusive de quem é do pool delas
        for _l, b, q in p.left:
            if b is not None and seen.get(b.id, (None,))[0] is b:
                b.contents[p.sku] = q
    for gk, lst in elsewhere.items():
        planned = {p.sku for p in by_group[gk].plans} if gk in by_group else set()
        for sku, b, _bgk in lst:
            if sku not in planned:
                b.contents[sku] = b.orig[sku]
    for b, bgk in seen.values():
        r = by_group.get(bgk)
        if r is not None and b.location_id not in r.reserved_locations:
            _count_locked(r, b, types)


def _count_locked(r: PoolResult, b: PoolBin, types: dict) -> None:
    """Soma nos indicadores uma bin travada (o motor só conta as que podem receber SKU)."""
    t = types.get(b.type_id)
    vol, wid = ((t.unit_volume_cm3 or 0.0) / 1000.0, t.fw or 0.0) if t is not None else (0.0, 0.0)
    cnt = r.by_type.setdefault(b.type_id, {"existing": 0, "needed": 0})
    cnt["existing"] += 1
    if b.orig:
        r.bins_used_before += 1
        r.volume_before += vol
        r.width_before += wid
    if b.contents:
        cnt["needed"] += 1
        r.bins_used_after += 1
        r.volume_after += vol
        r.width_after += wid


def _count_extra(results: list, counted: set, types: dict) -> None:
    """Compartimentos a mais do endereço (bin_repeats.lock_extra): o que não achou lugar continua neles, e eles entram nos
    indicadores. `counted` = os que `_attach_misplaced` já contou."""
    for r in results:
        extra = {b.id: b for b in r.bins if b.extra and b.id not in counted and b.location_id not in r.reserved_locations}
        for p in r.plans if extra else ():
            for _l, b, q in p.left:
                if b is not None and b.id in extra:
                    extra[b.id].contents[p.sku] = q
        for b in extra.values():
            _count_locked(r, b, types)



def _bare_addresses(db: Session, gk: tuple, location_ids: list[int]) -> list[int]:
    """Endereços do escopo sem nenhuma bin e sem saldo, num nível cadastrado, que podem receber as primeiras bins
    (pool_rescue.make_room). Só os sem condição: refrigerado, nível direto e planta com cercas de faixa ficam de fora."""
    from models import LocationBin
    from services.climate import address_climate
    from services.direct_store import direct_levels
    from services.structure_kinds import location_conditions

    out: list[int] = []
    for ch in _chunks(location_ids):
        out += db.scalars(select(StorageLocation.id).where(
            StorageLocation.id.in_(ch), StorageLocation.branch_id == gk[0], StorageLocation.warehouse_id == gk[1],
            StorageLocation.bay != "", StorageLocation.level != "", StorageLocation.is_generic.is_(False),
            ~select(LocationBin.id).where(LocationBin.location_id == StorageLocation.id, LocationBin.quantity > 0).exists(),
            ~select(StockItem.id).where(StockItem.location_id == StorageLocation.id, StockItem.quantity > 0).exists(),
            ~select(StockPolicy.id).where(StockPolicy.default_location_id == StorageLocation.id).exists()))
    if not out:
        return []
    cl = address_climate(db, gk[0], gk[1], set(out))
    if cl is not None and cl.active:
        return []
    direct = {lid for lv in direct_levels(db, gk[0], gk[1], set(location_ids))[0] for lid, _a in lv.locs}
    cond = location_conditions(db, out)
    return sorted(l for l in out if l not in direct and not cond.get(l))


def _split_by_climate(db: Session, groups: dict, notes: list) -> dict:
    """Faixa de armazenagem (cercas da planta): só vale quando a planta do pool tem cerca. Cada pool vira um pool por
    faixa de endereço; cada SKU vai para UMA faixa que atende a exigência dele — a dos endereços onde ele já está, se
    servir, senão a com mais bins. SKU sem faixa compatível fica num pool sem bins (falta de bin, com aviso e o motivo).
    Cerca ajustável: o SKU entra se a faixa dele tem algo em comum com a da cerca E com a dos SKUs que já foram para
    ela; o plano avisa em que faixa manter a cerca."""
    from services.climate import address_climate, check, fits, overlap, product_reqs, temp_text

    out = {}
    for gk, grp in groups.items():
        lids = {b.location_id for b in grp["bins"]} | {l for d in grp["demands"].values() for l in d.current}
        cl = address_climate(db, gk[0], gk[1], lids) if lids else None
        if cl is None or not cl.active:
            out[gk] = grp
            continue
        dem = list(grp["demands"].values()) + list(grp.get("secondary") or [])
        reqs = product_reqs(db, [d.product_id for d in dem])
        n_bins: dict = {}
        names: dict = {}
        for b in grp["bins"]:
            k = cl.key(b.location_id)
            n_bins[k] = n_bins.get(k, 0) + 1
            if k is not None and k.adj:
                names.setdefault(k, {}).update(dict.fromkeys(cl.by_loc[b.location_id][2]))
        order = sorted(n_bins, key=lambda k: -n_bins[k])
        sp: dict = {k: (k.t_min, k.t_max) for k in order if k is not None and k.adj}  # cerca ajustável -> faixa comum
        used_sp: set = set()

        def temp(req):
            return (req.t_min, req.t_max) if req is not None and (req.t_min is not None or req.t_max is not None) else None

        def can(k, req) -> bool:
            if not fits(k, req):
                return False
            t = temp(req)
            return not (k is not None and k.adj and t is not None and overlap(sp[k], t) is None)

        def pick(d):
            req = reqs.get(d.product_id)
            ok = [k for k in order if can(k, req)]
            if not ok:
                return ("!", req)
            here: dict = {}
            for lid, q in d.current.items():
                k = cl.key(lid)
                if k in ok:
                    here[k] = here.get(k, 0) + float(q or 0)
            k = max(here, key=lambda k: here[k]) if here else ok[0]
            t = temp(req)
            if k is not None and k.adj and t is not None:
                sp[k] = overlap(sp[k], t)
                used_sp.add(k)
            return k

        # quem já está numa cerca ajustável escolhe primeiro (a faixa comum parte do que já está guardado lá)
        first = sorted(dem, key=lambda d: not any((k := cl.key(l)) is not None and k.adj for l in d.current))
        cls = {d.product_id: pick(d) for d in first}
        # sem nenhuma bin no pool (ex.: condição de armazenagem sem estrutura) o motivo não é a faixa: já tem aviso próprio
        miss = [d for d in grp["demands"].values() if isinstance(cls[d.product_id], tuple)] if order else []
        if miss:
            def why(d):
                req = reqs.get(d.product_id)
                best = min(order, key=lambda k: len(check(k, req)[1]) if check(k, req)[0] is not None else 99)
                res, w = check(best, req)
                if res is True:  # cabia na cerca ajustável, mas a faixa dela já ficou com outros SKUs
                    return _("a cerca ajustável já ficou em {t} para outros SKUs, sem sobreposição com a faixa dele",
                             t=temp_text(*sp[best]))
                return "; ".join(w) if w else _("endereço sem faixa definida")
            skus = sorted(miss, key=lambda d: d.sku)
            v = ", ".join(f"{d.sku} ({why(d)})" for d in skus[:10]) + ("…" if len(skus) > 10 else "")
            notes.append(_("{n} SKU(s) sem endereço com a faixa de armazenagem exigida neste escopo (ficam com falta "
                           "de bin): {v}", n=len(skus), v=v) + ".")
        for k in [k for k in order if k in used_sp]:
            lo, hi = sp[k]
            n_ = _("Cerca ajustável {f} (ajuste possível {r}): manter a temperatura na faixa {t} para os SKUs deste plano.",
                   f=", ".join(names.get(k, {})) or "-", r=temp_text(k.t_min, k.t_max) if k.t_min is not None or
                   k.t_max is not None else "-", t=temp_text(lo, hi))
            if n_ not in notes:
                notes.append(n_)
        keys = list(dict.fromkeys(order + list(cls.values())))
        for k in keys:
            sub = dict(grp)
            sub["bins"] = [b for b in grp["bins"] if not isinstance(k, tuple) and cl.key(b.location_id) == k]
            sub["demands"] = {pk: d for pk, d in grp["demands"].items() if cls[d.product_id] == k}
            sub["away"] = set(grp.get("away") or ()) | {l for d in sub["demands"].values() for l in d.current
                                                        if isinstance(k, tuple) or cl.key(l) != k}
            if grp.get("secondary"):
                sub["secondary"] = [d for d in grp["secondary"] if cls[d.product_id] == k]
            if sub["bins"] or sub["demands"]:
                lbl = ("!" + (k[1].text() if k[1] else "")) if isinstance(k, tuple) else (k.text() if k else "-")
                out[tuple(gk) + (lbl,)] = sub
    return out


def _leavers(results):
    """Função (nº do resultado, bin, plano) -> planos dos OUTROS SKUs que precisam sair daquela bin. O mesmo SKU pode ter
    um plano por armazém: conta o do pool da bin ou, com faixas de armazenagem, o que tem saldo no endereço dela."""
    by_sku: dict[str, list] = {}
    for i, r in enumerate(results):
        for p in r.plans:
            by_sku.setdefault(p.sku, []).append((i, p))

    def out(i, b, plan) -> list:
        res = []
        for o, q in b.orig.items():
            if o == plan.sku:
                continue
            ps = by_sku.get(o, ())
            same = [p for k, p in ps if k == i] or [p for _k, p in ps if getattr(p, "current", {}).get(b.location_id, 0) > 0]
            res += [p for p in same if p.physical_after.get(b.id, 0) < q - 1e-9]
        return res
    return out


def _closure(results, chosen: list) -> dict:
    """{id(plano): plano} dos planos que precisam ir juntos: se um escolhido vai para uma bin de onde outro SKU precisa
    sair, o plano desse outro entra também (e assim por diante)."""
    leavers = _leavers(results)
    at = {id(p): i for i, r in enumerate(results) for p in r.plans}
    need, todo = {id(p): p for p in chosen}, list(chosen)
    while todo:
        p = todo.pop()
        for b, _n in p.allocations:
            for o in leavers(at[id(p)], b, p):
                if id(o) not in need:
                    need[id(o)] = o
                    todo.append(o)
    return need


def blocked_plans(results) -> dict:
    """{id(plano): (plano, motivo, SKU de que depende)} do que não pode ser aplicado: os planos com falta de bin ("short")
    e os que dependem deles ("dep": vão para uma bin de onde um bloqueado precisaria sair, a mesma regra de _closure).
    A falta de um SKU num armazém não bloqueia o plano dele em outro."""
    leavers = _leavers(results)
    rev: dict[int, dict] = {}  # plano -> planos que precisam que ele saia das bins
    for i, r in enumerate(results):
        for p in r.plans:
            for b, _n in p.allocations:
                for o in leavers(i, b, p):
                    rev.setdefault(id(o), {})[id(p)] = p
    stack = [p for r in results for p in r.plans if p.shortage > getattr(p, "staged", 0)]
    blocked = {id(p): (p, "short", None) for p in stack}
    while stack:
        o = stack.pop()
        for p in sorted(rev.get(id(o), {}).values(), key=lambda p: p.sku):
            if id(p) not in blocked:
                blocked[id(p)] = (p, "dep", o.sku)
                stack.append(p)
    return blocked


def pool_blocked(results) -> tuple[set, dict]:
    """(SKUs aplicáveis, {SKU bloqueado: (motivo, SKU de que depende)}), ver blocked_plans. Os aplicáveis não dependem de
    nenhum bloqueado. O SKU completo num armazém e com falta em outro está nos dois."""
    blocked = blocked_plans(results)
    good = {p.sku for r in results for p in r.plans if id(p) not in blocked}
    out: dict = {}
    for p, why, dep in blocked.values():
        if p.sku not in out or why == "short":
            out[p.sku] = (why, dep)
    return good, out


def plan_key(results, plan) -> str:
    """Valor da caixa de seleção de um plano na tela: o SKU ou, se ele tem plano em mais de um armazém, "SKU@nº"."""
    at = [i for i, r in enumerate(results) for p in r.plans if p.sku == plan.sku]
    return plan.sku if len(at) < 2 else f"{plan.sku}@{next(i for i, r in enumerate(results) for p in r.plans if p is plan)}"


def plan_place(db: Session, plan) -> str:
    """Armazém de um plano (de onde está o saldo ou, sem saldo, para onde vai)."""
    from models import Warehouse

    lid = next(iter([*plan.current, *plan.planned]), None)
    return (db.scalar(select(Warehouse.code).join(StorageLocation, StorageLocation.warehouse_id == Warehouse.id)
                      .where(StorageLocation.id == lid)) if lid else None) or _("sem armazém")


def short_reasons(results, skus) -> str:
    """Os SKUs com falta agrupados pelo motivo (a observação do plano): "motivo: A, B, C; outro: D"."""
    plans = {p.sku: p for r in results for p in r.plans}
    plans.update({p.sku: p for r in results for p in r.plans if p.shortage > getattr(p, "staged", 0)})
    by: dict[str, list] = {}
    for s_ in sorted(skus):
        p = plans.get(s_)
        by.setdefault((p.note if p is not None and p.note else _("faltam bins no escopo")).rstrip("."), []).append(s_)
    return "; ".join(f"{k}: " + ", ".join(v[:8]) + ("…" if len(v) > 8 else "") for k, v in by.items())


def _reshape_bins(db: Session, results) -> set:
    """Grava as bins que mudam de forma (bin pai <-> compartimentos) e renumera as bins dos endereços tocados como o
    cadastro numera. Retorna os endereços tocados."""
    from models import LocationBin
    from services.pool_family import renumber

    touched = set()
    for r in results:
        ops = r.reshape or []
        if not ops:
            continue
        cache: dict[tuple, list] = {}  # (endereço, nível) -> linhas de LocationBin desse nível do endereço
        loaded: set = set()

        def rows_at(lid, lv):
            if lid not in loaded:
                loaded.add(lid)
                rows = list(db.scalars(select(LocationBin).where(LocationBin.location_id == lid)))
                sl_code = {}
                if any(x.shelf_level_id for x in rows):
                    sl_code = dict(db.execute(select(ShelfLevel.id, ShelfLevel.level).where(
                        ShelfLevel.id.in_({x.shelf_level_id for x in rows if x.shelf_level_id}))).all())
                for x in rows:
                    k = (lid, sl_code.get(x.shelf_level_id, "") if x.shelf_level_id else "")
                    cache.setdefault(k, []).append(x)
            return cache.setdefault((lid, lv), [])

        def row_of(lid, lv, t):
            same = rows_at(lid, lv)
            x = next((x for x in same if x.bin_type_id == t), None)
            if x is None:
                sid = next((x.shelf_level_id for x in same), None)
                x = LocationBin(location_id=lid, bin_type_id=t, quantity=0, shelf_level_id=sid)
                db.add(x)
                same.append(x)
            return x
        for op in ops:
            # bins trazidas de outro endereço (alternativas para falta de bin) saem do endereço delas
            for b in op["removed"]:
                x = row_of(b.location_id, b.level or "", b.type_id)
                x.quantity = max(0, (x.quantity or 0) - 1)
                touched.add(b.location_id)
            for c in op["created"]:
                x = row_of(op["location_id"], op["level"] or "", c.type_id)
                x.quantity = (x.quantity or 0) + 1
            touched.add(op["location_id"])
        for same in cache.values():
            for x in same:
                if not x.quantity:
                    if x in db.new:
                        db.expunge(x)
                    else:
                        db.delete(x)
        renumber([b for b in r.bins if b.location_id in touched])
    db.flush()
    return touched


def _selected_ops(results, chosen: list) -> tuple[list, dict]:
    """Aplicar só alguns planos (um SKU num armazém): (resultados sem as bins trazidas ou acrescentadas para quem fica de
    fora, {id(plano): plano} dos que vão juntos). A bin que sai de um endereço leva junto quem estava nela; fracionar e
    juntar valem para o plano todo."""
    need = _closure(results, chosen)
    users: dict[int, dict] = {}
    for r in results:
        for p in r.plans:
            for b, _n in p.allocations:
                users.setdefault(b.id, {})[id(p)] = p
    ops = [(op, {p.sku: p for p in r.plans}) for r in results for op in r.reshape or []]
    keep: set = set()
    while True:
        keep = {id(op) for op, _p in ops if op["kind"] not in ("move", "add")
                or any(users.get(c.id, {}).keys() & need.keys() for c in op["created"])}
        kept = [(op, here) for op, here in ops if id(op) in keep]
        more = [here[s] for op, here in kept for b in op["removed"] for s in b.orig if s in here]
        more += [p for op, _h in kept for c in op["created"] for p in users.get(c.id, {}).values()]
        if all(id(p) in need for p in more):
            break
        need = _closure(results, [*need.values(), *more])
    out = []
    for r in results:
        drop = [op for op in r.reshape or [] if id(op) not in keep]
        if drop:
            gone = {b.id for op in drop for b in op["created"]}
            r = replace(r, reshape=[op for op in r.reshape if id(op) in keep],
                        bins=[b for b in r.bins if b.id not in gone] + [b for op in drop for b in op["removed"]])
        out.append(r)
    return out, need


def apply_pool(db: Session, location_ids: list[int], prm: PoolParams, basis: str = "stock",
               only_skus: Optional[set] = None, focus: Optional[set] = None,
               results: Optional[list] = None, complete_only: bool = False,
               partial: bool = False, commit: bool = True, trace: Optional[dict] = None) -> tuple[int, int, set, dict]:
    """Executa o plano: move os saldos entre endereços e grava o conteúdo de cada bin física. As bins não mudam de
    lugar. `only_skus` = aplicar só esses SKUs (mais os que dependem deles; ver plan_key). `results` = os da rodada mostrada na
    tela (services/run_store); sem eles, recalcula o plano. `complete_only`: aplica só os SKUs completos (deixa de fora
    os com falta de bin e os que dependem deles). `partial` (só na filial fictícia): aplica também o plano incompleto; o
    que não tem bin fica fora de bin, como na opção da área de espera. Retorna (SKUs alterados, endereços tocados, SKUs aplicados,
    {SKU deixado de fora: (motivo, SKU de que depende)}). O SKU que ficou de fora só num dos armazéns aparece nos dois, com
    o armazém no nome: "SKU (armazém)". Com `commit` False nada é gravado (quem chama desfaz) e `trace` recebe o que foi
    escolhido, para montar os passos da execução (services/plan_steps)."""
    from services.bin_content_service import refresh_contents, set_contents
    from services.pool_rehome import apply_rehome, move_zero_rows

    if results is None:
        results, _locs, _x, _x = run_pool(db, location_ids, prm, basis, focus)
    if prm.unlimited:
        raise ValueError(_("Com bins como recurso infinito o plano é só um dimensionamento e não pode ser aplicado."))
    chosen = [p for r in results for p in r.plans]
    dplans = [dp for r in results for dp in (r.direct or [])]  # direto na estrutura
    if partial:
        for r in results:
            for p in r.plans:
                p.staged = p.shortage
    sel = only_skus  # a seleção da tela (antes de "só os completos")
    if sel is not None:
        chosen = [p for p in chosen if p.sku in sel or plan_key(results, p) in sel]
    left_out: dict = {}
    if complete_only:
        blocked = blocked_plans(results)
        good = {p.sku for r in results for p in r.plans if id(p) not in blocked}
        for p, why, dep in blocked.values():
            left_out[f"{p.sku} ({plan_place(db, p)})" if p.sku in good else p.sku] = (why, dep)
        if not blocked:
            only_skus = None  # nada com falta: é o plano inteiro
            chosen = [p for r in results for p in r.plans]
        elif not good and not any(not dp.short for dp in dplans):
            raise ValueError(_("Nenhum SKU completo para aplicar: todos têm falta de bin ou dependem de um que tem ({why}).",
                               why=short_reasons(results, [p.sku for p, why, _d in blocked.values() if why == "short"])))
        else:
            chosen = [p for p in chosen if id(p) not in blocked]
            only_skus = {p.sku for p in chosen}
    going = {id(p): p for p in chosen}
    if only_skus is not None:
        results, going = _selected_ops(results, chosen)
    applied = {p.sku for p in going.values()}
    d_apply = [dp for dp in dplans if sel is None or dp.sku in sel]
    d_short = sorted(dp.sku for dp in d_apply if dp.short)
    if d_short and not complete_only and not partial:
        raise ValueError(_("O plano está incompleto — nada foi alterado. {n} SKU(s) sem espaço nos níveis direto na "
                           "estrutura: {v}. Use \"Aplicar só os completos\" para aplicar o resto.", n=len(d_short),
                           v=", ".join(d_short[:8]) + ("…" if len(d_short) > 8 else "")))
    for s_ in d_short:
        left_out[s_] = ("short", None)
    d_apply = [dp for dp in d_apply if not dp.short]
    if not applied and not d_apply:
        raise ValueError(_("Nenhum SKU selecionado."))
    short = sorted({p.sku for p in going.values() if p.shortage > p.staged})
    if short and complete_only:  # só pela mudança de forma das bins (fracionar/juntar), que vale para o plano todo
        raise ValueError(_("Não dá para aplicar só os completos: a mudança de forma das bins (fracionar/juntar) envolve "
                           "SKUs sem bin ({skus}). Nada foi alterado.", skus=", ".join(short[:8])))
    if short:
        raise ValueError(_("O plano está incompleto — nada foi alterado. {n} SKU(s) sem bin: {why}. Use \"Aplicar só os "
                           "completos\" para aplicar o resto, ligue as alternativas em \"Quando faltar bin\", ou amplie o escopo, mude o "
                           "objetivo ou cadastre mais bins.",
                           n=len(short), why=short_reasons(results, short)))
    pid_of = {p.sku: p.product_id for r in results for p in r.plans}
    orphan_keys = {(sku, b.id) for r in results for sku, _l, b, _q in (r.orphans or []) if b is not None}
    for r in results:  # produtos fora do foco: continuam nas bins de hoje
        for sku, pid in (r.fixed_pids or {}).items():
            pid_of.setdefault(sku, pid)
    for dp in dplans:  # direto na estrutura: o que não sai do lugar continua registrado nas bins de hoje
        pid_of.setdefault(dp.sku, dp.product_id)
    # (SKU, endereço) que o plano aplicado grava; o mesmo SKU em outro armazém pode ter ficado de fora
    done_at = {(p.sku, l) for p in going.values() for l in (*p.current, *p.planned)}
    moved_at = {(dp.sku, l) for dp in d_apply if dp.moves for l in (dp.dst, *(l for l, _q in dp.moves))}
    if trace is not None:  # antes de as bins serem renumeradas
        trace.update(results=results, going=going, direct=d_apply,
                     seqs={b.id: b.seq for r in results for b in [*r.bins, *(x for op in r.reshape or [] for x in op["removed"])]})
    reshaped = _reshape_bins(db, results)  # bins pai fracionadas / compartimentos juntados (LocationBin)
    changed, touched_locs, touched_prods = 0, set(), set()
    applied_entries: dict[int, list] = {}  # endereço -> [(tipo, nº, produto, qtd)] dos SKUs aplicados
    affected: set[int] = set()
    staged_locs: set[int] = set()  # endereços com unidades fora de bin por irem para a área de espera
    left_locs: set[int] = set()  # endereços de onde sai saldo
    pool_bins: dict[int, list] = {}
    kept_bins: dict[int, list] = {}  # dos endereços reservados (têm item sem dimensões): regravados só se algo sai deles
    for r in results:
        for b in r.bins:
            (kept_bins if b.location_id in r.reserved_locations else pool_bins).setdefault(b.location_id, []).append(b)
        for plan in r.plans:
            if id(plan) not in going:
                # fica como está hoje, também o que ele já tem fora de bin
                kept: dict[int, float] = {}
                for b, q in plan.orig_bins:
                    kept[b.location_id] = kept.get(b.location_id, 0) + q
                staged_locs |= {l for l, q in plan.current.items() if q - kept.get(l, 0) > 1e-6}
                continue
            for l, b, q in plan.stays:  # sem bin no plano, na bin de hoje que ninguém mais usa: continua nela
                applied_entries.setdefault(l, []).append((b.type_id, b.seq, plan.product_id, Decimal(str(round(q, 4)))))
            left_locs |= {mv.src_loc for mv in plan.moves}
            planned = plan.planned
            if plan.loose:  # o que não coube (ou passa do considerado) fica fora de bin (área de espera): as bins do endereço são regravadas
                affected |= set(plan.current)
                staged_locs |= set(plan.current)
            if not planned:
                continue
            cur = {l: q for l, q in plan.current.items()}
            total = sum(cur.values())
            if total <= 0:
                # sem saldo (min/max level): o produto passa a ficar no endereço planejado
                best = max(planned, key=lambda l: planned[l])
                from services.policy_service import get_policy

                pol = get_policy(db, db.get(StorageLocation, best).branch_id, plan.product_id, create=True)
                if pol.default_location_id != best:
                    touched_locs |= {pol.default_location_id, best}
                    move_zero_rows(db, plan.product_id, pol.branch_id, pol.default_location_id, best)
                    pol.default_location_id = best
                    changed += 1
                continue
            affected |= set(cur) | set(planned)
            # saldo físico por bin depois das movimentações (o resto do planejado é espaço reservado)
            phys = plan.physical_after
            new: dict[int, float] = {}
            for b in {b.id: b for b, _n in plan.allocations}.values():  # cada bin uma vez
                q = phys.get(b.id, 0)
                if q > 1e-9:
                    new[b.location_id] = new.get(b.location_id, 0) + q
                    applied_entries.setdefault(b.location_id, []).append(
                        (b.type_id, b.seq, plan.product_id, Decimal(str(round(q, 4)))))
            rest = total - sum(new.values())
            if rest > 1e-9 and plan.loose:
                # área de espera: o que não foi para bin continua no saldo do endereço de onde não saiu (fora de bin);
                # o plano de ação manda levar para a área de espera
                after = dict(cur)
                for mv in plan.moves:
                    if mv.src_loc != mv.dst_loc:
                        after[mv.src_loc] = after.get(mv.src_loc, 0) - mv.qty
                        after[mv.dst_loc] = after.get(mv.dst_loc, 0) + mv.qty
                new = {l: q for l, q in after.items() if q > 1e-9}
                staged_locs |= set(new)
            elif rest > 1e-9:  # não deveria ocorrer (o plano cobre o saldo): fica no 1º endereço planejado
                l0 = plan.allocations[0][0].location_id
                new[l0] = new.get(l0, 0) + rest
            if plan.moves:
                changed += 1
                touched_prods.add(plan.product_id)
            if {l: round(q, 4) for l, q in new.items()} == {l: round(q, 4) for l, q in cur.items()}:
                continue
            for l in cur:
                if l not in new:
                    db.execute(delete(StockItem).where(StockItem.product_id == plan.product_id, StockItem.location_id == l))
            for l, q in new.items():
                si = db.scalar(select(StockItem).where(StockItem.product_id == plan.product_id, StockItem.location_id == l))
                if si is None:
                    db.add(StockItem(product_id=plan.product_id, location_id=l, quantity=Decimal(str(round(q, 4)))))
                else:
                    si.quantity = Decimal(str(round(q, 4)))
            touched_locs |= set(cur) | set(new)
    for dp in d_apply:  # direto na estrutura: o saldo vai todo para o endereço do nível direto
        if not dp.moves:
            continue
        dst = db.scalar(select(StockItem).where(StockItem.product_id == dp.product_id, StockItem.location_id == dp.dst))
        add = Decimal(str(round(sum(q for _l, q in dp.moves), 4)))
        if dst is None:
            db.add(StockItem(product_id=dp.product_id, location_id=dp.dst, quantity=add))
        else:
            dst.quantity = (dst.quantity or 0) + add
        for l, _q in dp.moves:
            db.execute(delete(StockItem).where(StockItem.product_id == dp.product_id, StockItem.location_id == l))
            affected.add(l)
            left_locs.add(l)
        touched_locs |= {dp.dst} | {l for l, _q in dp.moves}
        touched_prods.add(dp.product_id)
        changed += 1
    # itens sem saldo que perderam o endereço padrão para um SKU aplicado
    touched_locs |= apply_rehome(db, results, done_at | moved_at | {(dp.sku, dp.dst) for dp in d_apply})
    db.flush()
    refresh_occupancy(db, touched_locs)
    sync_default_locations(db, touched_prods)
    # conteúdo de cada bin: SKUs aplicados conforme o plano; os demais continuam como estavam
    # endereços a regravar: todos do pool; com seleção ou foco, só os que o plano toca
    # (o endereço que ficou sem nenhuma bin não está em pool_bins, mas o conteúdo de antes precisa sair)
    targets = (set(pool_bins) if (only_skus is None and focus is None) else affected & set(pool_bins)) | reshaped
    targets |= left_locs & set(kept_bins)
    if only_skus is None:  # o órfão sai da bin também quando ela só foi reservada (SKU sem saldo)
        targets |= {b.location_id for r in results for _s, _l, b, _q in (r.orphans or []) if b is not None} & set(pool_bins)
    bins_at = {l: pool_bins.get(l, []) + kept_bins.get(l, []) for l in targets}
    # quem está nas bins e não faz parte do plano (ex.: item sem dimensões) continua nelas
    others = {s_ for bs in bins_at.values() for b in bs for s_ in b.orig} - set(pid_of)
    for ch in _chunks(others):
        pid_of.update(db.execute(select(Product.sku, Product.id).where(Product.sku.in_(ch))).all())
    applied_pids = {(pid_of[s_], l) for s_, l in done_at | moved_at | {(dp.sku, l) for dp in d_apply for l in dp.current}}
    if trace is not None:
        trace["orphans"] = [(pid_of[sku], sku, l, b, q) for r in results for sku, l, b, q in (r.orphans or [])
                            if b is not None and l in targets and sku in pid_of]
    stock_at: dict[int, dict] = {}
    for ch in _chunks(targets):
        for l, pid, q in db.execute(select(StockItem.location_id, StockItem.product_id, StockItem.quantity)
                                    .where(StockItem.location_id.in_(ch), StockItem.quantity > 0)):
            stock_at.setdefault(l, {})[pid] = float(q)
    for l in targets:
        entries = list(applied_entries.get(l, []))
        for b in bins_at[l]:
            for sku, q in b.orig.items():
                if ((sku, l) not in done_at and (sku, l) not in moved_at and sku in pid_of and (sku, b.id) not in orphan_keys
                        and pid_of[sku] in stock_at.get(l, {})):
                    entries.append((b.type_id, b.seq, pid_of[sku], Decimal(str(round(q, 4)))))
        in_bin: dict[int, float] = {}
        for _t, _s, pid, q in entries:
            in_bin[pid] = in_bin.get(pid, 0) + float(q)
        # quem está fora do plano pode ter saldo fora de bin: fica como está
        loose = any(q - in_bin.get(pid, 0) > 1e-6 for pid, q in stock_at.get(l, {}).items() if (pid, l) not in applied_pids)
        # órfãos (opção "deixar fora de bin"): o saldo continua no endereço, sem bin
        err = set_contents(db, l, entries, allow_loose=bool(orphan_keys) or l in staged_locs or loose)
        if err:
            refresh_contents(db, [l], force=True)
    if commit:
        db.commit()
    return changed, len({l for l in touched_locs | set(applied_entries) if l}), applied, left_out
