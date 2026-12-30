"""Itens sem saldo cujo ENDEREÇO PADRÃO é usado pelo plano do Pool.

O Pool trata as bins vazias como livres, mesmo quando o endereço é o padrão de um item que está sem saldo. Para o item
não ficar com um endereço que passou a ser de outro SKU, o plano inclui a realocação dele: a troca do endereço padrão
(não há unidades a mover) para um endereço que continua livre depois do plano.

Regras:
  - Entra o item sem saldo na filial, com o endereço padrão no escopo, quando o plano leva para lá um SKU que hoje não
    está no endereço. Se ainda sobra no endereço uma bin livre em que ele cabe, ele fica (uma bin por item).
  - O destino é uma bin que fica livre depois do plano, em que ao menos 1 unidade cabe, no mesmo depósito e num endereço
    que atende a condição e a faixa de armazenagem que o ITEM exige (não as do endereço antigo). Ordem: endereço sem
    outro item, bin que já está vazia hoje, mais perto do endereço antigo (as partes iniciais do código em comum), mesmo tipo de bin.
  - No nível direto na estrutura, cada endereço guarda um SKU: o destino é outro endereço direto livre.
  - Sem destino no escopo, o plano avisa e o endereço padrão não muda.
  - O item sem saldo que entra no plano pelo nível mín./máx. também aparece aqui quando o endereço dele muda.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from models import Product, StockItem, StockPolicy, StorageLocation
from services.addressing import split_address
from services.layout_service import natural_key

EPS = 1e-9


@dataclass
class Rehome:
    """Troca do endereço padrão de um item sem saldo."""
    sku: str
    product_id: int
    branch_id: int
    src_loc: int
    src_address: str
    takers: list = field(default_factory=list)  # SKUs que o plano leva para o endereço antigo
    dst_loc: Optional[int] = None  # None = sem endereço livre no escopo
    dst_address: str = ""
    dst_bin: Optional[object] = None  # PoolBin sugerida (None no nível direto)
    waits: list = field(default_factory=list)  # SKUs que ainda precisam sair da bin de destino
    planned: bool = False  # o item está no plano (nível mín./máx.): a troca é a do próprio plano
    done: bool = False  # gravada pelo Aplicar
    missed: bool = False  # no Aplicar, o endereço foi ocupado e a troca não foi gravada (definir à mão)


def _chunks(ids, n=900):
    ids = list(ids)
    for i in range(0, len(ids), n):
        yield ids[i:i + n]


def _near(a: str, b: str) -> int:
    """Partes iniciais em comum de dois códigos de endereço (corredor, estante, nível…)."""
    n = 0
    for x, y in zip(split_address(a), split_address(b)):
        if x != y:
            break
        n += 1
    return n


def plan_rehome(db: Session, results: list, locs: dict, types: dict, prm) -> None:
    """Preenche `rehomed` de cada resultado do pool. `locs` = {endereço: (código, filial, armazém)} do escopo."""
    for r in results:
        r.rehomed = []
    if prm.unlimited or not results:
        return
    zero = _zero_items(db, locs)
    if not zero:
        return
    plans = {p.product_id: p for r in results for p in r.plans}
    direct = [dp for r in results for dp in (r.direct or [])]
    # SKUs que saem de onde estão: os do plano com bin para tudo e os que mudam no nível direto
    leaves = {p.sku for r in results for p in r.plans if p.shortage <= p.staged} | {dp.sku for dp in direct if dp.moves}
    stocked: dict[int, set] = {}  # endereço -> SKUs com saldo hoje
    for ch in _chunks(locs):
        for lid, sku in db.execute(select(StockItem.location_id, Product.sku).join(Product, Product.id == StockItem.product_id)
                                   .where(StockItem.location_id.in_(ch), StockItem.quantity > 0)):
            stocked.setdefault(lid, set()).add(sku)
    out: list[Rehome] = []
    todo: list[tuple] = []
    for pid, sku, lid in zero:
        rh = Rehome(sku, pid, locs[lid][1], lid, locs[lid][0])
        p = plans.get(pid)
        if p is not None and p.planned:
            best = max(p.planned, key=lambda l: p.planned[l])  # a mesma escolha do Aplicar
            if best != lid and p.shortage <= p.staged:
                rh.planned, rh.dst_loc, rh.dst_address = True, best, locs[best][0]
                rh.dst_bin = next(b for b, _n in p.allocations if b.location_id == best)
                rh.waits = sorted(s for s in rh.dst_bin.orig if s not in rh.dst_bin.contents)
                out.append(rh)
            continue
        todo.append(rh)
    if not todo:
        results[0].rehomed = _sorted(out)
        return
    from services.storage_check import StorageCheck

    units = _units(db, [rh.product_id for rh in todo])
    held = [(p.product_id, l) for p in plans.values() for l in p.planned]
    chk = StorageCheck(db, locs, {rh.product_id for rh in todo} | {pid for pid, _l in held})
    for pid, lid in held:
        chk.hold(pid, lid)
    _in_bins(db, results, types, prm, todo, units, leaves, stocked, out, chk)
    _in_direct(db, direct, locs, prm, todo, units, leaves, stocked, out)
    results[0].rehomed = _sorted(out)


def _sorted(out: list) -> list:
    return sorted(out, key=lambda x: ([natural_key(p) for p in split_address(x.src_address)], x.sku))


def _zero_items(db: Session, locs: dict) -> list[tuple]:
    """[(produto, SKU, endereço padrão)] dos itens com o padrão no escopo e sem saldo na filial."""
    rows = []
    for ch in _chunks(locs):
        rows += db.execute(select(StockPolicy.product_id, Product.sku, StockPolicy.default_location_id, StockPolicy.branch_id)
                           .join(Product, Product.id == StockPolicy.product_id)
                           .where(StockPolicy.default_location_id.in_(ch))).all()
    have = set()
    for ch in _chunks({r[0] for r in rows}):
        have |= {tuple(x) for x in db.execute(
            select(StockItem.product_id, StorageLocation.branch_id)
            .join(StorageLocation, StorageLocation.id == StockItem.location_id)
            .where(StockItem.product_id.in_(ch), StockItem.quantity > 0).distinct())}
    return sorted(((pid, sku, lid) for pid, sku, lid, b in rows if (pid, b) not in have), key=lambda x: x[1])


def _units(db: Session, pids: list) -> dict:
    """{produto: medidas da unidade}. Sem embalagem: a pergunta é se ao menos 1 unidade cabe."""
    from services.bin_optimizer import ProductUnit

    f = lambda v: float(v) if v is not None else None  # noqa: E731
    out = {}
    for ch in _chunks(set(pids)):
        for p in db.scalars(select(Product).where(Product.id.in_(ch))):
            out[p.id] = ProductUnit(p.sku, 0, f(p.height), f(p.width), f(p.length), f(p.weight))
    return out


def _in_bins(db, results, types, prm, todo, units, leaves, stocked, out, chk) -> None:
    from services.bin_optimizer import capacity
    from services.pool_service import _open_types

    params = prm.as_params()
    at: dict[int, list] = {}  # endereço -> bins, de todos os pools (um depósito tem um pool por condição e faixa)
    pool_of: dict[int, int] = {}  # endereço -> resultado
    for i, r in enumerate(results):
        for b in r.bins:
            if b.location_id is not None and b.location_id not in r.reserved_locations:
                at.setdefault(b.location_id, []).append(b)
                pool_of[b.location_id] = i
    mine = [rh for rh in todo if rh.src_loc in at]
    if not mine:
        return
    rtypes: dict[int, dict] = {}
    # livre depois do plano: nada planejado nela e tudo o que ela guarda hoje sai
    free = {(l, id(b)): b for l, bs in at.items() for b in bs if not b.contents and set(b.orig) <= leaves}
    busy = {l for l, bs in at.items() if any((l, id(b)) not in free for b in bs)}
    cap: dict[tuple, bool] = {}

    def fits(rh, b) -> bool:
        u = units[rh.product_id]
        if not u.has_dims:  # sem medidas: só nos tipos de bin que o endereço dele já tem
            return b.type_id in {x.type_id for x in at[rh.src_loc]}
        i = pool_of[b.location_id]
        k = (rh.product_id, i, b.type_id)
        if k not in cap:
            if i not in rtypes:
                rtypes[i] = _open_types(db, types, results[i].bins, False)[0]
            cap[k] = b.type_id in rtypes[i] and capacity(u, rtypes[i][b.type_id], params) >= 1
        return cap[k]

    move = []
    for rh in mine:
        here = at[rh.src_loc]
        home = sorted((b for b in here if (rh.src_loc, id(b)) in free and fits(rh, b)),
                      key=lambda b: (bool(b.orig), b.type_id, b.seq))
        now = {s for b in here for s in b.orig} | stocked.get(rh.src_loc, set())
        rh.takers = sorted({s for b in here for s in b.contents} - now)
        if home:  # sobra uma bin para ele: fica
            free.pop((rh.src_loc, id(home[0])))
            busy.add(rh.src_loc)
        elif rh.takers:
            move.append(rh)
        else:
            busy.add(rh.src_loc)  # nada muda no endereço dele
    for rh in move:
        old = {b.type_id for b in at[rh.src_loc]}
        ok: dict[int, bool] = {}  # o endereço atende a condição e a faixa que o item exige

        def serves(lid) -> bool:
            if lid not in ok:
                ok[lid] = chk.depot[lid] == chk.depot[rh.src_loc] and chk.serves(rh.product_id, lid)  # noqa: B023
            return ok[lid]

        cands = [b for b in free.values() if b.location_id != rh.src_loc and fits(rh, b)
                 and (prm.allowed_types is None or b.type_id in prm.allowed_types) and serves(b.location_id)]
        if cands:
            b = min(cands, key=lambda b: (b.location_id in busy, bool(b.orig), -_near(rh.src_address, b.address),
                                          b.type_id not in old, [natural_key(p) for p in split_address(b.address)],
                                          b.type_id, b.seq))
            free.pop((b.location_id, id(b)))
            busy.add(b.location_id)
            chk.hold(rh.product_id, b.location_id)
            rh.dst_loc, rh.dst_address, rh.dst_bin, rh.waits = b.location_id, b.address, b, sorted(b.orig)
        out.append(rh)


def _in_direct(db, direct, locs, prm, todo, units, leaves, stocked, out) -> None:
    """Endereços de nível direto na estrutura: um SKU por endereço."""
    from services.direct_store import blocked_widths, direct_levels, lane_width
    from services.pool_service import _direct_allowed

    dst_of: dict[int, list] = {}
    for dp in direct:
        if dp.dst is not None:
            dst_of.setdefault(dp.dst, []).append(dp)
    hit = [rh for rh in todo if any(dp.sku not in stocked.get(rh.src_loc, set()) for dp in dst_of.get(rh.src_loc, []))]
    if not hit:
        return
    params = prm.as_params()
    held = {rh.src_loc for rh in todo}  # endereço padrão de outro item sem saldo
    for gk in sorted({locs[rh.src_loc][1:] for rh in hit}, key=lambda k: (k[0], k[1] or 0)):
        mine = [rh for rh in hit if locs[rh.src_loc][1:] == gk]
        levels, _notes = direct_levels(db, gk[0], gk[1], set(locs))
        blocked = blocked_widths(db, levels, {dp.product_id for dp in direct}, params)
        allowed = _direct_allowed(db, gk, {lid for lv in levels for lid, _a in lv.locs}, mine)
        room = {lv.sl_id: lv.width - sum(blocked.get(lid, 0.0) + sum(dp.width or 0.0 for dp in dst_of.get(lid, []))
                                         for lid, _a in lv.locs) - sum(lv.guests.values()) for lv in levels}
        taken = set(dst_of) | set(blocked) | held
        for rh in mine:
            rh.takers = sorted({dp.sku for dp in dst_of[rh.src_loc]} - stocked.get(rh.src_loc, set()))
            best = None
            for lv in levels:
                u = units[rh.product_id]
                w = lane_width(u, 1, lv, params) if u.has_dims else lv.slot
                if w is None or w > (room[lv.sl_id] if lv.free else lv.slot) + EPS:
                    continue
                for lid, a in lv.locs:
                    left = stocked.get(lid, set())
                    if lid in taken or not left <= leaves or not allowed(rh, lid):
                        continue
                    key = (bool(left), -_near(rh.src_address, a), [natural_key(p) for p in split_address(a)])
                    if best is None or key < best[0]:
                        best = (key, lv, lid, a, w, left)
            if best is not None:
                _k, lv, lid, a, w, left = best
                taken.add(lid)
                room[lv.sl_id] -= w
                rh.dst_loc, rh.dst_address, rh.waits = lid, a, sorted(left)
            out.append(rh)


def move_zero_rows(db: Session, product_id: int, branch_id: int, src_loc: Optional[int], dst_loc: int) -> None:
    """O registro de saldo zerado acompanha o endereço padrão: ele ainda ocuparia o endereço antigo, e a sincronização
    (stock_service.sync_default_locations) voltaria o padrão para lá. Não cria registro para quem não tinha."""
    rows = db.execute(select(StockItem.location_id).join(StorageLocation, StorageLocation.id == StockItem.location_id)
                      .where(StockItem.product_id == product_id, StorageLocation.branch_id == branch_id)).scalars().all()
    if not rows:
        return
    if src_loc in rows:
        db.execute(delete(StockItem).where(StockItem.product_id == product_id, StockItem.location_id == src_loc,
                                           StockItem.quantity <= 0))
    if dst_loc not in rows:
        db.add(StockItem(product_id=product_id, location_id=dst_loc, quantity=0))


def apply_rehome(db: Session, results: list, applied: set) -> set:
    """Grava as trocas de endereço padrão que valem para os SKUs aplicados (inclusive os do nível direto). `applied` =
    {(SKU, endereço)}: o mesmo SKU pode ter sido aplicado num armazém e ficado de fora em outro. A troca não
    é gravada se um SKU que ficou de fora ainda ocupa a bin de destino. Retorna os endereços tocados."""
    from services.policy_service import get_policy

    touched = set()
    for rh in [x for r in results for x in (r.rehomed or [])]:
        rh.done = rh.missed = False
        if rh.planned:  # gravada com o próprio SKU (apply_pool)
            rh.done = (rh.sku, rh.dst_loc) in applied
            continue
        if not any((s, rh.src_loc) in applied for s in rh.takers):
            continue
        rh.missed = True
        pol = get_policy(db, rh.branch_id, rh.product_id)
        if pol is None or pol.default_location_id != rh.src_loc:
            rh.missed = False  # o cadastro mudou depois da rodada: fica como o usuário deixou
            continue
        if rh.dst_loc is None or not all((s, rh.dst_loc) in applied for s in rh.waits):
            continue
        pol.default_location_id = rh.dst_loc
        move_zero_rows(db, rh.product_id, rh.branch_id, rh.src_loc, rh.dst_loc)
        touched |= {rh.src_loc, rh.dst_loc}
        rh.done, rh.missed = True, False
    return touched
