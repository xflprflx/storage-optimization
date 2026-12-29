"""Ponte entre o banco e o otimizador de bins: carrega o escopo, executa e aplica sugestões."""
from __future__ import annotations

from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from models import BinType, LocationBin, Product, StockItem, StockPolicy, StorageLocation
from services.bin_optimizer import AddressIn, BinSpec, LevelLedger, LevelSlot, Params, ProductUnit, optimize
from services.bin_service import set_location_bins
from services.layout_service import natural_key
from services.level_service import bay_levels, ensure_level, fit_structure, usage_for
from services.i18n import _
from services.addressing import join_parts

MAX_SCOPE = 20_000


def _f(v) -> Optional[float]:
    return float(v) if v is not None else None


def load_types(db: Session) -> dict[int, BinSpec]:
    from services.bin_type_service import footprint_width, outer_kw

    return {
        bt.id: BinSpec(bt.id, bt.code, _f(bt.height), _f(bt.width), _f(bt.length), _f(bt.volume), _f(bt.max_weight),
                       front_w=footprint_width(bt), cost=bin_cost(bt), **outer_kw(bt), open_top=bool(bt.open_top), over_cm=_f(bt.over_cm),
                       store_as=bt.store_as or "units")
        for bt in db.scalars(select(BinType))
    }


def load_splits(db: Session) -> dict:
    """Compartimentos com "permitir fracionar a bin pai": {compartimento: (bin pai, compartimentos por pai)}."""
    return {bt.id: (bt.parent_id, bt.per_parent) for bt in db.scalars(select(BinType).where(BinType.allow_split.is_(True)))
            if bt.is_fraction and bt.parent_id is not None}


def bin_cost(bt: BinType) -> Optional[float]:
    """Custo de uma bin do tipo; compartimento sem custo próprio = custo da bin pai ÷ compartimentos por pai."""
    if bt.cost is not None:
        return float(bt.cost)
    if bt.is_fraction and bt.parent is not None and bt.parent.cost is not None:
        return float(bt.parent.cost) / bt.per_parent
    return None


def derive_caps(caps: dict[int, int], types: dict[int, BinSpec],
                height: Optional[float] = None) -> tuple[dict[int, int], set]:
    """Tipos sem capacidade cadastrada no nível (estante sem estrutura): estima pela largura útil do nível
    (a maior largura entre os tipos cadastrados: cabem 8× CX-P de 20 cm = 160 cm -> cabem 4× de 40 cm).
    Com o vão do nível (`height`), um tipo mais alto que ele não é estimado (não cabe).
    Nas estantes com estrutura não se usa: a capacidade é calculada para todo tipo com medidas, e o tipo que falta
    é o que não cabe."""
    widths = [n * types[t].fw for t, n in caps.items() if t in types and types[t].fw]
    if not widths:
        return dict(caps), set()
    usable = max(widths)
    out, derived = dict(caps), set()
    for t, spec in types.items():
        if height is not None and spec.oh and spec.oh > height + 1e-9:
            continue
        if t not in out and spec.fw:
            n = int(usable // spec.fw + 1e-9)
            if n > 0:
                out[t] = n
                derived.add(t)
    return out, derived


def level_slots(db: Session, usage: dict, types: Optional[dict[int, BinSpec]]) -> dict:
    """{chave do nível: LevelSlot} a partir de level_service.usage_for (capacidades já recalculadas): a capacidade de cada
    tipo e os que se sabe que NÃO cabem no nível (`blocked`): com estrutura na estante, o tipo com medidas que ficou sem
    capacidade; em qualquer nível com vão cadastrado, o tipo mais alto que ele. Compartimento vale a bin pai. Um nível em
    que nada cabe não é o mesmo que um nível sem cadastro (que não limita)."""
    from models import BayStructure
    from services.app_settings import canon

    types = types or {}
    c = lambda v: canon((v or "").upper())  # noqa: E731
    bays = {(b, w, c(a), c(y)) for b, w, a, y in db.execute(
        select(BayStructure.branch_id, BayStructure.warehouse_id, BayStructure.aisle, BayStructure.bay)
        .where(BayStructure.branch_id.in_({k[0] for k in usage})))} if usage else set()
    root = {bt.id: bt.parent_id for bt in db.scalars(select(BinType).where(BinType.parent_id.is_not(None))) if bt.is_fraction}
    slots = {}
    for k, u in usage.items():
        built = (k[0], k[1], c(k[2]), c(k[3])) in bays
        if u.structured or built:  # estrutura: o tipo sem capacidade não cabe no nível
            caps, derived = dict(u.capacity), set()
        else:
            caps, derived = derive_caps(dict(u.capacity), types, u.height) if u.capacity else ({}, set())
        blocked = set()
        for t in types:
            spec = types.get(root.get(t, t)) or types[t]
            if built and spec.has_dims and t not in caps:
                blocked.add(t)
            elif u.height is not None and spec.oh and spec.oh > u.height + 1e-9:
                blocked.add(t)
        slots[k] = LevelSlot(k, join_parts(k[2:]), caps or None, u.height, derived, blocked)
    return slots


def load_addresses(db: Session, location_ids: list[int], basis: str = "stock",
                   types: Optional[dict[int, BinSpec]] = None, unit_run: str = "branch", rule=None):
    """Retorna (endereços, ledger de níveis). Chave de nível = (filial, armazém, corredor, estante, nível).

    `basis` define a quantidade de cada SKU no endereço:
      - "stock": saldo atual do endereço;
      - "min"/"max": nível mínimo/máximo do produto, no ENDEREÇO PADRÃO dele (o endereço onde ele fica),
        inclusive se ainda não houver saldo lançado. Nunca menos que o saldo físico do endereço. Sem o nível cadastrado (vazio ou 0), usa o saldo atual (com aviso).
        Em endereços que não são o padrão do produto, vale o saldo atual.
    `rule` (services/qty_rule.QtyRule): condição por SKU sobre a base, também no endereço padrão."""
    from models import ProductPackaging
    from services.packaging import branch_modes, load_products, product_packs, run_mode
    from services.qty_rule import over_text, quantity

    # unitização: embalagens dos produtos, no modo da filial de cada endereço (restringido pela rodada)
    bmodes = branch_modes(db)
    pprods = load_products(db, db.scalars(select(ProductPackaging.product_id).distinct()))
    pk_cache: dict = {}
    loc_branch: dict[int, int] = {}

    def packs_of(pid, lid):
        br = loc_branch.get(lid)
        mode = run_mode(bmodes.get(br, "off"), unit_run)
        key = (pid, mode, br)
        if key not in pk_cache:  # só as embalagens habilitadas na filial do endereço
            pk_cache[key] = product_packs(pprods.get(pid), mode, br)
        return pk_cache[key]
    from models import ShelfLevel

    out: dict[int, AddressIn] = {}
    bays: set[tuple] = set()
    sl_key: dict[int, tuple] = {}
    for i in range(0, len(location_ids), 900):
        chunk = location_ids[i : i + 900]
        for r in db.execute(select(StorageLocation.id, StorageLocation.address, StorageLocation.branch_id,
                                   StorageLocation.warehouse_id, StorageLocation.aisle, StorageLocation.bay,
                                   StorageLocation.level).where(StorageLocation.id.in_(chunk))):
            a = AddressIn(r.id, r.address, {}, [])
            loc_branch[r.id] = r.branch_id
            if r.bay and r.level:
                a.own_level = (r.branch_id, r.warehouse_id, r.aisle, r.bay, r.level)
                bays.add(a.own_level[:4])
            out[r.id] = a
        rows = db.execute(select(LocationBin.location_id, LocationBin.bin_type_id, LocationBin.quantity,
                                 LocationBin.shelf_level_id).where(LocationBin.location_id.in_(chunk))).all()
        need = {r[3] for r in rows if r[3] and r[3] not in sl_key}
        if need:
            for sl in db.scalars(select(ShelfLevel).where(ShelfLevel.id.in_(need))):
                sl_key[sl.id] = (sl.branch_id, sl.warehouse_id, sl.aisle, sl.bay, sl.level)
        for lid, tid, qty, sl_id in rows:
            a = out[lid]
            a.current[tid] = a.current.get(tid, 0) + qty
            where = sl_key.get(sl_id) if sl_id else a.own_level
            if where is not None:
                pl = a.current_placement.setdefault(where, {})
                pl[tid] = pl.get(tid, 0) + qty
        seen: set[tuple[int, int]] = set()
        missing: dict[tuple[int, str], list[str]] = {}  # (endereço, nível que faltou) -> SKUs
        # endereço padrão e min/max level: política de estoque do produto na filial do endereço
        levels = (StockPolicy.min_level, StockPolicy.max_level)
        for lid, pid, sku, qty, h, w, ln, wt, dflt, mn, mx in db.execute(
            select(StockItem.location_id, Product.id, Product.sku, StockItem.quantity, Product.height, Product.width,
                   Product.length, Product.weight, StockPolicy.default_location_id, *levels)
            .join(Product, Product.id == StockItem.product_id)
            .join(StorageLocation, StorageLocation.id == StockItem.location_id)
            .outerjoin(StockPolicy, (StockPolicy.product_id == Product.id)
                       & (StockPolicy.branch_id == StorageLocation.branch_id))
            .where(StockItem.location_id.in_(chunk))
        ):
            seen.add((lid, pid))
            q = float(qty)
            if dflt == lid:
                stock = q
                q, miss = quantity(basis, rule, stock, mn, mx)
                if miss:
                    missing.setdefault((lid, miss), []).append(sku)
                if q < stock:
                    out[lid].over.append((sku, stock, q))
            out[lid].items.append(ProductUnit(sku, q, _f(h), _f(w), _f(ln), _f(wt), *packs_of(pid, lid)))
        for lid, pid, sku, h, w, ln, wt, mn, mx in db.execute(
            select(StockPolicy.default_location_id, Product.id, Product.sku, Product.height, Product.width,
                   Product.length, Product.weight, *levels)
            .join(Product, Product.id == StockPolicy.product_id).where(StockPolicy.default_location_id.in_(chunk))
        ):
            out[lid].linked_without_stock = True
            q = quantity(basis, rule, 0.0, mn, mx)[0] if (lid, pid) not in seen else 0.0
            if q > 0:
                # produto que fica aqui mas ainda sem saldo: dimensiona pelo min/max level
                out[lid].items.append(ProductUnit(sku, q, _f(h), _f(w), _f(ln), _f(wt), *packs_of(pid, lid)))
        for (lid, miss), skus in missing.items():
            label = _("nível mínimo") if miss == "min" else _("nível máximo")
            out[lid].notes.append(_("Sem {label} cadastrado (usou o saldo atual): ", label=label) + ", ".join(skus[:5])
                                  + ("…" if len(skus) > 5 else "") + ".")
        for lid in chunk:
            if lid in out and out[lid].over:
                out[lid].notes.append(_("Saldo acima da quantidade considerada pela condição: ")
                                      + over_text(out[lid].over, 5) + ".")

    # ---- níveis das estantes envolvidas: capacidade e uso atual (de TODOS os endereços) ----
    bay_keys: dict[tuple, list[tuple]] = {}
    all_keys: list[tuple] = []
    for b, w, a_, bay in bays:
        keys = [lv["key"] for lv in bay_levels(db, b, w, a_, bay)]
        keys.sort(key=lambda k: natural_key(k[4]))
        bay_keys[(b, w, a_, bay)] = keys
        all_keys += keys
    from services.structure_service import recalc_capacities

    recalc_capacities(db, bays)  # capacidade calculada em dia (níveis novos, medidas alteradas)
    usage = usage_for(db, all_keys) if all_keys else {}
    slots = level_slots(db, usage, types)
    ledger = LevelLedger(slots, {k: dict(u.used) for k, u in usage.items()})
    addresses = [out[i] for i in location_ids if i in out]
    for a in addresses:
        if a.own_level is not None:
            a.bay_levels = bay_keys.get(a.own_level[:4], [])
            u = usage.get(a.own_level)
            a.vao = u.height if u is not None else None  # bins abertas em cima: a carga sobe até o vão do nível
    return addresses, ledger


def run(db: Session, location_ids: list[int], prm: Params, donors: Optional[list[int]] = None):
    """`donors` (foco nos SKUs filtrados, bins existentes): outros endereços do escopo que podem ceder bins."""
    from services.or_engine import cached

    donors = donors if (donors and prm.limit_inventory) else None
    prm.splits = load_splits(db) if prm.limit_inventory else None
    return cached(db, "address", location_ids, prm, tuple(donors or ()),
                  lambda: _run(db, location_ids, prm, donors))


def _donor_bins(db: Session, ids: list[int], codes: dict) -> dict[int, list]:
    """Bins físicas dos doadores com o conteúdo atual: {endereço: [(tipo, nº, {sku: qtd})]}."""
    from models import BinContent
    from services.bin_content_service import physical_bins, refresh_contents

    refresh_contents(db, ids)
    phys = physical_bins(db, ids)
    cont: dict[tuple, dict] = {}
    for i in range(0, len(ids), 900):
        for lid, t, seq, sku, q in db.execute(
                select(BinContent.location_id, BinContent.bin_type_id, BinContent.seq, Product.sku, BinContent.quantity)
                .join(Product, Product.id == BinContent.product_id).where(BinContent.location_id.in_(ids[i:i + 900]))):
            c = cont.setdefault((lid, t, seq), {})
            c[sku] = c.get(sku, 0.0) + float(q)
    return {lid: [(b.type_id, b.seq, cont.get((lid, b.type_id, b.seq), {})) for b in bl] for lid, bl in phys.items()}


def _in_order(results: list, ids: list[int]) -> list:
    pos = {i: k for k, i in enumerate(ids)}
    return sorted(results, key=lambda r: pos.get(r.id, len(pos)))


def _direct_split(db: Session, addresses: list, types: dict) -> tuple[list, list]:
    """Direto na estrutura (services/direct_store): endereços de níveis diretos e SKUs "só direto" não recebem bins.
    Retorna (endereços que seguem para a otimização, resultados "direto" — não aplicáveis, com o motivo). Os níveis
    diretos também saem de "outros níveis da estante"."""
    from models import Product, ShelfLevel
    from services.app_settings import canon
    from services.bin_optimizer import AddressResult, metrics

    def key(k):
        return (k[0], k[1], canon(k[2] or ""), canon(k[3] or ""), canon(k[4] or ""))

    branches = {a.own_level[0] for a in addresses if a.own_level is not None}
    dkeys = {key((sl.branch_id, sl.warehouse_id, sl.aisle, sl.bay, sl.level))
             for sl in db.scalars(select(ShelfLevel).where(ShelfLevel.direct.is_(True),
                                                           ShelfLevel.branch_id.in_(branches or {-1})))}
    skus = sorted({p.sku for a in addresses for p in a.items})
    hand: dict[str, str] = {}
    for i in range(0, len(skus), 900):
        hand.update({s: h for s, h in db.execute(select(Product.sku, Product.handling)
                                                  .where(Product.sku.in_(skus[i:i + 900]),
                                                         Product.handling.in_(("bin", "direct"))))})
    if not dkeys and not hand:
        return addresses, []

    def short(v):
        return ", ".join(v[:5]) + ("…" if len(v) > 5 else "")

    keep, out = [], []
    for a in addresses:
        on_direct = a.own_level is not None and key(a.own_level) in dkeys
        only = [p.sku for p in a.items if hand.get(p.sku) == "direct"]
        if on_direct or (only and len(only) == len(a.items)):
            r = AddressResult(a.id, a.address, "direto", dict(a.current), metrics(a.current, types))
            r.own_level = a.own_level
            r.current_placement = {k: dict(v) for k, v in a.current_placement.items()}
            r.notes.extend(a.notes)
            if on_direct:
                r.notes.append(_("Nível direto na estrutura: não leva bins; o Pool de bins planeja este nível."))
                need = [p.sku for p in a.items if hand.get(p.sku) == "bin"]
                if need:
                    r.notes.append(_("Exigem bin e estão soltos aqui: {v}. O Pool leva para bins.", v=short(need)))
                if a.current:
                    r.notes.append(_("Há {n} bin(s) cadastrada(s) num nível sem bin.", n=sum(a.current.values())))
            else:
                r.notes.append(_("Só direto na estrutura: {v}. Use o Pool de bins para levar a um nível direto.",
                                 v=short(only)))
            out.append(r)
            continue
        if only:
            a.items = [p for p in a.items if hand.get(p.sku) != "direct"]
            a.notes.append(_("Fora do cálculo (só direto na estrutura): {v}. Use o Pool de bins para levar a um nível "
                             "direto.", v=short(only)))
        if dkeys and a.bay_levels:
            a.bay_levels = [k for k in a.bay_levels if key(k) not in dkeys or (a.own_level and key(k) == key(a.own_level))]
        keep.append(a)
    return keep, out


def _run(db: Session, location_ids: list[int], prm: Params, donors: Optional[list[int]] = None):
    import copy
    import dataclasses

    from services.bin_optimizer import Donor, assign_donors, donors_inventory, split_report, summarize

    if len(location_ids) + len(donors or []) > MAX_SCOPE:
        raise ValueError(_("O escopo tem {len} endereços (limite {MAX_SCOPE}). Filtre por armazém ou corredor.", len=f"{len(location_ids) + len(donors or []):,}", MAX_SCOPE=f"{MAX_SCOPE:,}"))
    types = load_types(db)
    if prm.allowed_types is not None:
        prm.allowed_types = {t for t in prm.allowed_types if t in types}
    if not donors:
        addresses, ledger = load_addresses(db, location_ids, prm.basis, types, prm.unitization, prm.rule)
        over = [x for a in addresses for x in a.over]
        addresses, direct = _direct_split(db, addresses, types)
        results, summary = optimize(addresses, types, prm, ledger)
        summary.splits = split_report(results, prm)
        if direct:
            results = _in_order(results + direct, location_ids)
            solver, splits = summary.solver, summary.splits
            summary = summarize(results)
            summary.solver, summary.splits = solver, splits
        summary.over = over
        return results, summary, types
    # foco: os endereços filtrados podem usar as bins dos doadores (outros endereços do escopo)
    focus = set(location_ids)
    every, ledger0 = load_addresses(db, list(location_ids) + [i for i in donors if i not in focus], prm.basis, types,
                                   prm.unitization, prm.rule)
    addresses, direct = _direct_split(db, [a for a in every if a.id in focus], types)
    dn = [Donor(a) for a in every if a.id not in focus and a.current]
    pbins = _donor_bins(db, [d.a.id for d in dn if d.stocked], {})
    for d in dn:
        d.bins = pbins.get(d.a.id, [])
    extra = donors_inventory(dn, prm)
    for _x in range(4):
        ledger = ledger0.fork() if ledger0 is not None else None  # ledger0 não muda: cópia barata
        p2 = dataclasses.replace(prm, extra_inventory=extra)
        results, summary = optimize(addresses, types, p2, ledger)
        dres, uncovered, orphans = assign_donors(results, dn, types, prm, ledger)
        if not uncovered:
            break
        # doadores com saldo que não conseguiram ceder: tira do estoque disponível e refaz
        extra = {t: max(0, n - uncovered.get(t, 0)) for t, n in extra.items()}
    all_res = _in_order(results + direct, location_ids) + dres
    s = summarize(all_res)
    s.solver = summary.solver
    s.splits = split_report(results, dataclasses.replace(prm, extra_inventory=extra))
    s.orphans = orphans
    s.over = [x for a in every if a.id in focus for x in a.over]
    s.donors = {"free": sum(1 for d in dn if not d.stocked), "stocked": sum(1 for d in dn if d.stocked),
                "free_bins": sum(sum(d.a.current.values()) for d in dn if not d.stocked),
                "used": len(dres), "uncovered": uncovered, "focus": len(addresses)}
    return all_res, s, types


def inventory_closure(results, only: set, splits: Optional[dict] = None) -> set:
    """Bins existentes: aplicando só alguns endereços, o total de cada tipo não pode passar do que existe no escopo.
    Endereços que ganham bins de um tipo puxam junto os que liberam bins desse tipo (doadores), até fechar a conta."""
    from services.bin_family import family_stock, family_types, parent_units, parents_of
    from services.bin_optimizer import _after

    sel = {r.id for r in results if r.id in only and r.applicable}
    budget: dict[int, int] = {}
    for r in results:
        for t, n in (r.current or {}).items():
            budget[t] = budget.get(t, 0) + n
    donors = sorted((r for r in results if r.applicable and r.id not in sel), key=lambda r: r.address)
    fam, ftypes = parents_of(splits), family_types(splits)
    fstock = family_stock([r.current or {} for r in results], splits)
    while True:
        tot: dict[int, int] = {}
        cfgs = []
        for r in results:
            cfg = _after(r) if r.id in sel else dict(r.current or {})
            cfgs.append(cfg)
            for t, n in cfg.items():
                tot[t] = tot.get(t, 0) + n
        over = [t for t, n in tot.items() if t not in ftypes and n > budget.get(t, 0)]
        for p, kids in fam.items():  # família: contada em bins pai (fracionar e juntar são livres)
            if parent_units(cfgs, p, kids) > fstock.get(p, 0):
                over += [p] + [t for t, _k in kids]
        if not over:
            return sel
        d = next((r for r in donors if r.id not in sel
                  and any(_after(r).get(t, 0) < (r.current or {}).get(t, 0) for t in over)), None)
        if d is None:
            return sel
        sel.add(d.id)


def _kept_contents(db: Session, r) -> list:
    """Conteúdo das bins que o doador mantém, renumerado como fica depois (as cedidas saem; o conteúdo delas fica
    fora de bin no endereço)."""
    from models import BinContent

    gone = set(r.removed_bins or [])
    rows = db.execute(select(BinContent.bin_type_id, BinContent.seq, BinContent.product_id, BinContent.quantity)
                      .where(BinContent.location_id == r.id)).all()
    kept: dict[int, list[int]] = {}
    for t, seq, _p, _q in rows:
        if (t, seq) not in gone and seq not in kept.setdefault(t, []):
            kept[t].append(seq)
    new_seq = {(t, s_): i + 1 for t, seqs in kept.items() for i, s_ in enumerate(sorted(seqs))}
    return [(t, new_seq[(t, seq)], pid, q) for t, seq, pid, q in rows if (t, seq) in new_seq]


def apply(db: Session, location_ids: list[int], prm: Params, only: Optional[set] = None,
          donors: Optional[list[int]] = None, results: Optional[list] = None) -> int:
    """Grava as sugestões aplicáveis — todas, ou só as de `only` (com bins existentes, mais os endereços que liberam
    as bins que eles recebem). `results` = os da rodada mostrada na tela (services/run_store); sem eles, recalcula
    (mesmos parâmetros, no escopo todo). Retorna nº de endereços alterados."""
    if results is None:
        results, _x, _x = run(db, location_ids, prm, donors)
    chosen = None
    if only is not None:
        chosen = inventory_closure(results, only, load_splits(db)) if prm.limit_inventory else set(only)
    changed = 0
    touched: list[int] = []
    loose: dict[int, list] = {}  # doador "órfão": conteúdo das bins que ficam (o resto fica fora de bin)
    for r in results:
        if not r.applicable or (chosen is not None and r.id not in chosen):
            continue
        if r.status == "orfao":
            loose[r.id] = _kept_contents(db, r)
        if r.placement:
            rows = []
            for key, cfg in r.placement.items():
                lvl_id = None if key == r.own_level else ensure_level(db, key).id
                rows += [(t, n, lvl_id) for t, n in cfg.items() if n > 0]
            set_location_bins(db, r.id, rows)
        else:
            set_location_bins(db, r.id, sorted(r.suggested.items()))
        changed += 1
        touched.append(r.id)
    db.flush()
    from services.bin_content_service import refresh_contents

    refresh_contents(db, [i for i in touched if i not in loose], force=True, prm=prm)  # conteúdo = distribuição do plano
    from services.bin_content_service import set_contents

    for lid, rows in loose.items():
        set_contents(db, lid, rows, allow_loose=True)
    fit_structure(db)  # bin mais alta que o vão: a estrutura (vão) sobe, a bin fica
    db.commit()
    return changed
