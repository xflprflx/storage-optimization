"""
Conteúdo das bins físicas (qual bin guarda cada SKU e quanto).

Bin física = (endereço, tipo, nº). O nº segue a ordem das bins do endereço: para cada tipo, primeiro as que
estão no nível do próprio endereço, depois as de níveis extras (na ordem dos níveis).

Regras de consistência (refresh_contents):
  - Conteúdo informado (presumed=False) é mantido enquanto for coerente: todas as bins existem e a soma por SKU
    é igual ao saldo do SKU no endereço. Se o saldo ou as bins mudarem e deixar de ser coerente, o endereço volta
    para a distribuição presumida (e a função informa quais endereços foram recalculados).
  - Distribuição presumida (presumed=True): o sistema enche as bins em ordem, um SKU por bin, do maior volume para
    o menor, respeitando a capacidade de cada bin (geometria, volume e peso). Se as bins não forem suficientes, o
    excedente fica na última bin do SKU (a bin aparece acima de 100%).
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Iterable, Optional

from sqlalchemy import delete, insert, select, update
from sqlalchemy.orm import Session

from models import BinContent, BinType, Branch, LocationBin, Product, ShelfLevel, StockItem, StorageLocation
from services.i18n import _

EPS = Decimal("0.0001")


@dataclass(frozen=True)
class PhysBin:
    location_id: int
    type_id: int
    seq: int
    level: str = ""  # nível onde a bin está (vazio = nível do próprio endereço)


def _chunks(ids, n=900):
    ids = list(ids)
    for i in range(0, len(ids), n):
        yield ids[i:i + n]


def physical_bins(db: Session, location_ids: Iterable[int]) -> dict[int, list[PhysBin]]:
    from services.layout_service import natural_key

    out: dict[int, list[PhysBin]] = {}
    lv_code = {}
    rows = []
    for ch in _chunks(set(location_ids)):
        rows += db.execute(select(LocationBin.location_id, LocationBin.bin_type_id, LocationBin.quantity,
                                  LocationBin.shelf_level_id).where(LocationBin.location_id.in_(ch))).all()
    sl_ids = {r[3] for r in rows if r[3]}
    if sl_ids:
        lv_code = dict(db.execute(select(ShelfLevel.id, ShelfLevel.level).where(ShelfLevel.id.in_(sl_ids))).all())
    rows.sort(key=lambda r: (r[0], r[1], r[3] is not None, natural_key(lv_code.get(r[3], "")) if r[3] else (0,)))
    seq: dict[tuple, int] = {}
    for lid, tid, qty, sl in rows:
        for _x in range(qty or 0):
            k = (lid, tid)
            seq[k] = seq.get(k, 0) + 1
            out.setdefault(lid, []).append(PhysBin(lid, tid, seq[k], lv_code.get(sl, "") if sl else ""))
    return out


def location_vaos(db: Session, location_ids: Iterable[int]) -> dict[int, Optional[float]]:
    """Vão (cm) do nível de cada endereço: até onde a carga de uma bin aberta em cima pode subir (None = sem vão
    cadastrado)."""
    return {lid: v for (lid, _lv), v in level_vaos(db, [(i, "") for i in location_ids if i]).items()}


def level_vaos(db: Session, places: Iterable[tuple[int, str]]) -> dict[tuple[int, str], Optional[float]]:
    """Vão (cm) de cada (endereço, nível): o nível é o código do nível extra onde a bin está, ou "" = o do próprio
    endereço. Códigos equivalentes nas Configurações ("07" = "7") são o mesmo nível."""
    from models import ShelfLevel
    from services.app_settings import canon

    c = lambda v: canon((v or "").upper())  # noqa: E731
    places = set(places)
    of: dict[int, tuple] = {}
    for ch in _chunks({lid for lid, _lv in places}):
        for lid, b, w, a, bay, lv in db.execute(select(StorageLocation.id, StorageLocation.branch_id, StorageLocation.warehouse_id,
                                                       StorageLocation.aisle, StorageLocation.bay, StorageLocation.level)
                                                .where(StorageLocation.id.in_(ch))):
            of[lid] = (b, w, c(a), c(bay), c(lv))
    keys = {(lid, lv): (*of[lid][:4], c(lv)) if lv else of[lid] for lid, lv in places if lid in of}
    if not keys:
        return {}
    branches = {k[0] for k in keys.values()}
    height: dict[tuple, float] = {}
    for sl in db.scalars(select(ShelfLevel).where(ShelfLevel.branch_id.in_(list(branches)), ShelfLevel.height_cm.is_not(None))):
        height.setdefault((sl.branch_id, sl.warehouse_id, c(sl.aisle), c(sl.bay), c(sl.level)), float(sl.height_cm))
    return {p: height.get(k) for p, k in keys.items()}


def open_top_height(bt: BinType, vao: Optional[float]) -> Optional[float]:
    """Altura útil (cm) de um tipo de bin aberto em cima no nível de vão `vao`: até o máximo acima da borda do tipo e até
    o vão, o que for menor. None = a carga não passa da borda."""
    from services.bin_optimizer import BinSpec, open_height
    from services.bin_type_service import outer_kw

    f = lambda v: float(v) if v is not None else None  # noqa: E731
    b = BinSpec(bt.id, bt.code, f(bt.height), f(bt.width), f(bt.length), open_top=bool(bt.open_top), over_cm=f(bt.over_cm),
                store_as=bt.store_as or "units", **outer_kw(bt))
    return open_height(b, vao)


def _loc_mode(db: Session, location_id: int, prm=None, vaos: Optional[dict] = None) -> tuple:
    """(modo de unitização, filial, vão do nível) do endereço: o modo escolhido na rodada (prm.unitization) ou o da
    filial dele; o vão limita a carga das bins abertas em cima (`vaos`: os já calculados em lote)."""
    from services.packaging import branch_mode, run_mode

    loc = db.get(StorageLocation, location_id)
    bid = loc.branch_id if loc is not None else None
    vao = vaos.get(location_id) if vaos is not None else location_vaos(db, [location_id]).get(location_id)
    return run_mode(branch_mode(db, bid), getattr(prm, "unitization", None)), bid, vao


def _caps(product: Product, bt: BinType, prm=None, mode=("off", None)) -> Optional[int]:
    """Capacidade de uma bin do tipo para o produto. Sem `prm`: encaixe geométrico, enchimento 100% e o peso máximo
    (conteúdo de hoje), com a rotação e o encaixe de "Refazer arranjo das bins". Com `prm`: os mesmos parâmetros da
    otimização (enchimento máximo, rotação...)."""
    from services.bin_optimizer import BinSpec, Params, ProductUnit, capacity

    f = lambda v: float(v) if v is not None else None  # noqa: E731
    from services.packaging import unit_of

    from services.bin_type_service import outer_kw

    p = unit_of(product, 0, *mode[:2])  # embalagens habilitadas na filial do endereço
    vao = mode[2] if len(mode) > 2 else None  # vão do nível do endereço (bins abertas em cima)
    b = BinSpec(bt.id, bt.code, f(bt.height), f(bt.width), f(bt.length), f(bt.volume), f(bt.max_weight),
                open_top=bool(bt.open_top), over_cm=f(bt.over_cm), store_as=bt.store_as or "units", **outer_kw(bt))
    if not p.has_dims or b.volume_cm3 is None:
        return None
    from services.bin_optimizer import at_vao

    b = at_vao({b.id: b}, vao)[b.id]  # aberta em cima: até o máximo acima da borda do tipo e o vão do nível
    if prm is None:  # conteúdo de hoje: rotação e encaixe escolhidos em "Refazer arranjo das bins"
        from services.app_settings import arr_options

        rot, comb, _o = arr_options()
        prm = Params(fill_limit=1.0, rotation=rot, combine=comb, volume_cap=False)
    return capacity(p, b, prm)


def cap_limit(product: Product, bt: BinType, mode=("off", None)) -> Optional[dict]:
    """Por que a bin guarda menos unidades do que o encaixe permite: {"cap", "geo", "kg"} quando o peso máximo da bin
    limita o conteúdo (None quando vale o encaixe)."""
    from services.app_settings import arr_options
    from services.bin_optimizer import Params

    rot, comb, _o = arr_options()
    cap = _caps(product, bt, None, mode)
    geo = _caps(product, bt, Params(fill_limit=1.0, rotation=rot, combine=comb, volume_cap=False, enforce_weight=False), mode)
    if cap is None or geo is None or cap >= geo:
        return None
    return {"cap": cap, "geo": geo, "kg": float(bt.max_weight) if bt.max_weight is not None else None}


def split_units(total: Decimal, weights: list[float]) -> list[Decimal]:
    """Divide `total` em partes proporcionais aos pesos (unidades inteiras quando o total é inteiro;
    maiores restos primeiro). Com total >= nº de partes, nenhuma parte fica zerada."""
    n = len(weights)
    if n == 0:
        return []
    w = [max(float(x), 0.0) for x in weights]
    if sum(w) <= 0:
        w = [1.0] * n
    tw = sum(w)
    if total != total.to_integral_value():
        parts = [(total * Decimal(str(x / tw))).quantize(Decimal("0.0001")) for x in w]
        parts[-1] = total - sum(parts[:-1])
        return parts
    t = int(total)
    raw = [t * x / tw for x in w]
    out = [int(r) for r in raw]
    for i in sorted(range(n), key=lambda i: -(raw[i] - out[i]))[: t - sum(out)]:
        out[i] += 1
    if t >= n:  # nenhuma bin vazia: tira 1 das maiores para as zeradas
        for i in range(n):
            if out[i] == 0:
                j = max(range(n), key=lambda k: out[k])
                out[j] -= 1
                out[i] += 1
    return [Decimal(x) for x in out]


def split_whole(total: Decimal, weights: list[float]) -> list[Decimal]:
    """Como split_units, mas com saldo fracionado a parte inteira é dividida em unidades inteiras e a fração vai junto,
    para a parte com mais espaço (2,5 em duas bins = 1,5 e 1, e não 1,25 e 1,25)."""
    whole = total.to_integral_value(rounding="ROUND_FLOOR")
    parts = split_units(whole, weights)
    if parts and total != whole:
        i = max(range(len(parts)), key=lambda i: weights[i] - float(parts[i]))
        parts[i] += total - whole
    return parts


def presume_distribution(bins: list[PhysBin], stock: dict[int, Decimal], products: dict[int, Product],
                         types: dict[int, BinType], prm=None, mode=("off", None),
                         overflow: str = "in", caps: Optional[dict] = None) -> list[tuple[PhysBin, int, Decimal]]:
    """Distribuição automática do saldo pelas bins: um SKU por bin, maior volume primeiro. Bins que sobrariam vazias
    vão para os SKUs mais apertados, e cada SKU é dividido entre as suas bins na proporção da capacidade —
    assim nenhuma bin do endereço fica vazia enquanto houver unidades para dividir.
    `overflow`: "in" = o que não cabe fica na última bin do SKU (acima de 100%); "out" = cada bin só até a
    capacidade, e o resto fica fora das bins (excedente do endereço).
    `caps`: capacidades já calculadas, reaproveitadas entre endereços (com os mesmos `prm` e filial)."""
    if not bins:
        return []
    vol = lambda pid: float(products[pid].height or 0) * float(products[pid].width or 0) * float(products[pid].length or 0)  # noqa: E731
    order = sorted((pid for pid, q in stock.items() if q > 0), key=lambda pid: (-vol(pid) * float(stock[pid]), products[pid].sku))
    if prm is not None:  # plano: a rotação e o encaixe dele, mas cada bin enche até o limite físico antes do excedente
        import dataclasses

        prm = dataclasses.replace(prm, fill_limit=1.0, volume_cap=False)
    caps = {} if caps is None else caps

    def cap(pid, b):
        if b.type_id not in types:
            return None
        k = (pid, b.type_id, mode)
        if k not in caps:
            caps[k] = _caps(products[pid], types[b.type_id], prm, mode)
        return caps[k]

    free = list(bins)
    mine: dict[int, list[PhysBin]] = {}
    for pid in order:
        rest = stock[pid]
        got = mine.setdefault(pid, [])
        while rest > 0 and free:
            b = free.pop(0)
            c = cap(pid, b)
            take = rest if c is None else min(rest, Decimal(max(c, 0)))
            if take <= 0:
                free.append(b)  # não cabe nesta bin: tenta as próximas
                caps_left = [cap(pid, x) for x in free if x.type_id in types]
                if all(x is not None and x <= 0 for x in caps_left):
                    break
                continue
            got.append(b)
            rest -= take
    # bins que sobraram: para o SKU mais apertado que caiba nela e tenha unidades para dividir
    for b in list(free):
        best, best_key = None, None
        for pid in order:
            got = mine.get(pid, [])
            c = cap(pid, b)
            if not got or (c is not None and c <= 0) or stock[pid] < len(got) + 1:
                continue
            room = sum(float(cap(pid, x) or 0) for x in got) or 1.0
            k = float(stock[pid]) / room
            if best_key is None or k > best_key:
                best, best_key = pid, k
        if best is not None:
            mine[best].append(b)
            free.remove(b)
    out: list[tuple[PhysBin, int, Decimal]] = []
    for pid in order:
        got = mine.get(pid, [])
        if not got:
            if overflow == "out":
                continue  # nenhuma bin comporta: todo o saldo fica fora das bins
            got = [bins[-1]]  # nenhuma bin comporta: fica na última (aparece como excedente)
        caps_ = [cap(pid, b) for b in got]
        weights = [float(c) if c else 1.0 for c in caps_]
        total = stock[pid]
        if overflow == "out" and all(c is not None for c in caps_):
            total = min(total, Decimal(sum(max(c, 0) for c in caps_)))  # até o topo; o resto fica fora
        for b, q in zip(got, split_units(total, weights)):
            if q > 0:
                out.append((b, pid, q))
    return out


def coherent(rows: list[tuple], bins: list[PhysBin], stock: dict[int, Decimal]) -> bool:
    """O conteúdo informado [(tipo, nº, produto, quantidade)] bate com o endereço: as bins existem e nenhum SKU passa do
    saldo (a soma pode ser menor: o resto está fora de bin, ex. órfãos)."""
    valid = {(b.type_id, b.seq) for b in bins}
    sums: dict[int, Decimal] = {}
    for t, seq, pid, q in rows:
        if (t, seq) not in valid:
            return False
        sums[pid] = sums.get(pid, Decimal("0")) + q
    return all(p in stock and q <= stock[p] + EPS for p, q in sums.items())


def stock_by_location(db: Session, location_ids: Iterable[int]) -> dict[int, dict[int, Decimal]]:
    """{endereço: {produto: saldo}} dos saldos maiores que zero."""
    out: dict[int, dict[int, Decimal]] = {}
    for ch in _chunks(location_ids):
        for lid, pid, q in db.execute(select(StockItem.location_id, StockItem.product_id, StockItem.quantity)
                                      .where(StockItem.location_id.in_(ch), StockItem.quantity > 0)):
            out.setdefault(lid, {})[pid] = q
    return out


def refresh_contents(db: Session, location_ids: Optional[Iterable[int]] = None, force: bool = False, prm=None) -> list[int]:
    """Garante conteúdo coerente nos endereços. Retorna os endereços cujo conteúdo informado foi descartado."""
    if location_ids is None:
        location_ids = set(db.scalars(select(LocationBin.location_id).distinct())) | set(
            db.scalars(select(BinContent.location_id).distinct()))
    ids = {i for i in location_ids if i}
    if not ids:
        return []
    phys = physical_bins(db, ids)
    stock = stock_by_location(db, ids)
    contents: dict[int, list[BinContent]] = {}
    for ch in _chunks(ids):
        for bc in db.scalars(select(BinContent).where(BinContent.location_id.in_(ch))):
            contents.setdefault(bc.location_id, []).append(bc)
    from services.arrange_walk import EMPTY_SIG

    for ch in _chunks(stock):  # entrou saldo: o "conferido vazio" do Ajuste do arranjo deixa de valer
        db.execute(update(StorageLocation).where(StorageLocation.id.in_(ch), StorageLocation.arranged_sig == EMPTY_SIG)
                   .values(arranged_sig=None))
    pids = {p for s in stock.values() for p in s}
    products = {}
    for ch in _chunks(pids):
        products.update({p.id: p for p in db.scalars(select(Product).where(Product.id.in_(ch)))})
    types = {t.id: t for t in db.scalars(select(BinType))}
    from services.app_settings import arr_options

    over = arr_options()[2] if prm is None else "in"
    vaos = location_vaos(db, ids)
    # o _loc_mode de cada endereço lê o endereço e a filial com db.get: carregados em lote e mantidos aqui, ele os acha
    # na sessão em vez de fazer 2 consultas por endereço
    loaded = [x for ch in _chunks(ids) for x in db.scalars(select(StorageLocation).where(StorageLocation.id.in_(ch)))]
    loaded += db.scalars(select(Branch).where(Branch.id.in_({x.branch_id for x in loaded})))
    dropped: list[int] = []
    to_insert = []
    to_delete = []
    for lid in ids:
        bins = phys.get(lid, [])
        cur = contents.get(lid, [])
        st = stock.get(lid, {})
        manual = [c for c in cur if not c.presumed]
        if cur and not manual and not force:
            # presumido igual à distribuição presumida atual: mantém (sem regravar)
            fresh = sorted((b.type_id, b.seq, pid, round(float(q), 4)) for b, pid, q in presume_distribution(bins, st, products, types, prm, _loc_mode(db, lid, prm, vaos), over))
            if fresh == sorted((c.bin_type_id, c.seq, c.product_id, round(float(c.quantity), 4)) for c in cur):
                continue
        if manual and not force:
            if len(manual) == len(cur) and coherent([(c.bin_type_id, c.seq, c.product_id, c.quantity) for c in manual], bins, st):
                continue
            dropped.append(lid)
        # recalcula a distribuição presumida
        to_delete.append(lid)
        for b, pid, q in presume_distribution(bins, st, products, types, prm, _loc_mode(db, lid, prm, vaos), over):
            to_insert.append({"location_id": lid, "bin_type_id": b.type_id, "seq": b.seq, "product_id": pid,
                              "quantity": q, "presumed": prm is None})  # com prm: distribuição do plano aplicado (fica)
    for ch in _chunks(to_delete):
        db.execute(delete(BinContent).where(BinContent.location_id.in_(ch)))
    if to_insert:
        db.execute(insert(BinContent), to_insert)
    db.flush()
    return dropped


def refresh_products(db: Session, product_ids: Iterable[int]) -> None:
    """A distribuição presumida nas bins depende das medidas e das embalagens: recalcula onde os produtos têm saldo.
    O conteúdo informado (conferido, digitado ou de plano aplicado) fica como está."""
    locs: set[int] = set()
    for ch in _chunks({i for i in product_ids if i}):
        locs |= set(db.scalars(select(StockItem.location_id).where(StockItem.product_id.in_(ch), StockItem.quantity > 0)))
    if locs:
        refresh_contents(db, sorted(locs))


def rearrange_contents(db: Session, location_ids: Iterable[int], include_informed: bool = False) -> dict:
    """Refaz em lote a distribuição dos saldos pelas bins com a capacidade atual (ex.: depois de uma melhora no
    encaixe das unidades). Endereços com conteúdo informado (manual ou de um plano aplicado) ficam como estão,
    a menos que `include_informed`. Retorna {total, changed, kept}: endereços com bins considerados, os que
    mudaram e os informados mantidos."""
    ids = set(i for i in location_ids if i)
    with_bins: set[int] = set()
    before: dict[int, list] = {}
    informed: set[int] = set()
    for ch in _chunks(ids):
        with_bins |= set(db.scalars(select(LocationBin.location_id).where(LocationBin.location_id.in_(ch)).distinct()))
        for c in db.scalars(select(BinContent).where(BinContent.location_id.in_(ch))):
            before.setdefault(c.location_id, []).append((c.bin_type_id, c.seq, c.product_id, round(float(c.quantity), 4)))
            if not c.presumed:
                informed.add(c.location_id)
    scope = (with_bins | set(before)) - (set() if include_informed else informed)
    refresh_contents(db, scope, force=True)
    after: dict[int, list] = {}
    for ch in _chunks(scope):
        for c in db.scalars(select(BinContent).where(BinContent.location_id.in_(ch))):
            after.setdefault(c.location_id, []).append((c.bin_type_id, c.seq, c.product_id, round(float(c.quantity), 4)))
    changed = sum(1 for lid in scope if sorted(before.get(lid, [])) != sorted(after.get(lid, [])))
    return {"total": len(scope), "changed": changed, "kept": len(informed & (with_bins | set(before))) if not include_informed else 0}


def set_contents(db: Session, location_id: int, rows: list[tuple[int, int, int, Decimal]],
                 allow_loose: bool = False) -> Optional[str]:
    """Grava o conteúdo informado de um endereço: [(tipo, nº da bin, produto, qtd)].
    Valida que as bins existem e que a soma por SKU bate com o saldo (`allow_loose`: pode ser menor — o resto fica
    fora de bin no endereço, ex.: itens órfãos da otimização). Retorna erro ou None."""
    bins = {(b.type_id, b.seq) for b in physical_bins(db, [location_id]).get(location_id, [])}
    stock = dict(db.execute(select(StockItem.product_id, StockItem.quantity)
                            .where(StockItem.location_id == location_id, StockItem.quantity > 0)).all())
    merged: dict[tuple, Decimal] = {}
    for t, seq, pid, q in rows:
        if q is None or q <= 0:
            continue
        if (t, seq) not in bins:
            return _("A bin nº {seq} do tipo informado não existe neste endereço.", seq=seq)
        if pid not in stock:
            return _("Só é possível colocar nas bins produtos que têm saldo neste endereço.")
        merged[(t, seq, pid)] = merged.get((t, seq, pid), Decimal("0")) + Decimal(str(q))
    sums: dict[int, Decimal] = {}
    for (t, seq, pid), q in merged.items():
        sums[pid] = sums.get(pid, Decimal("0")) + q
    for pid, q in stock.items():
        if allow_loose and sums.get(pid, Decimal("0")) <= q + EPS:
            continue
        if abs(sums.get(pid, Decimal("0")) - q) > EPS:
            sku = db.get(Product, pid).sku
            return _("{sku}: a soma nas bins ({get}) precisa ser igual ao saldo do endereço ({q}).", sku=sku, get=f"{sums.get(pid, 0):g}", q=f"{q:g}")
    db.execute(delete(BinContent).where(BinContent.location_id == location_id))
    if merged:
        db.execute(insert(BinContent), [{"location_id": location_id, "bin_type_id": t, "seq": seq, "product_id": pid,
                                         "quantity": q, "presumed": False} for (t, seq, pid), q in merged.items()])
    db.flush()
    return None


def contents_view(db: Session, location_id: int) -> list[dict]:
    """Para a tela do endereço: cada bin física com o que tem dentro e a ocupação estimada."""
    bins = physical_bins(db, [location_id]).get(location_id, [])
    umode = _loc_mode(db, location_id)
    types = {t.id: t for t in db.scalars(select(BinType))}
    rows = db.scalars(select(BinContent).where(BinContent.location_id == location_id)).all()
    by_bin: dict[tuple, list[BinContent]] = {}
    for c in rows:
        by_bin.setdefault((c.bin_type_id, c.seq), []).append(c)
    out = []
    for b in bins:
        items = by_bin.get((b.type_id, b.seq), [])
        fill = 0.0
        known = True
        for c in items:
            cap = _caps(c.product, types[b.type_id], None, umode) if b.type_id in types else None
            if cap:
                fill += float(c.quantity) / cap
            else:
                known = False
        out.append({"bin": b, "type": types.get(b.type_id), "contents": items, "fill": fill * 100 if known and items else (None if items else 0),
                    "presumed": any(c.presumed for c in items)})
    return out


def planned_bins(location_id: int, cfg_by_level: dict, own_level) -> list[PhysBin]:
    """Bins físicas de uma configuração sugerida ({nível: {tipo: qtd}}), na mesma numeração do cadastro:
    por tipo, primeiro as do nível do endereço, depois as de outros níveis (ordem natural)."""
    from services.layout_service import natural_key

    levels = sorted(cfg_by_level, key=lambda k: (k != own_level, natural_key(k[4]) if isinstance(k, tuple) else (0,)))
    seq: dict[int, int] = {}
    out = []
    for t in sorted({t for cfg in cfg_by_level.values() for t in cfg}):
        for lv in levels:
            for _x in range(cfg_by_level[lv].get(t, 0)):
                seq[t] = seq.get(t, 0) + 1
                out.append(PhysBin(location_id, t, seq[t], "" if lv == own_level else (lv[4] if isinstance(lv, tuple) else "")))
    return out


def _bin_changes(before: list, before_c: dict, after: list, after_c: dict) -> tuple[list, list, list]:
    """Do conteúdo de hoje ao do plano num endereço, com o mínimo de manuseio: ([(bin, produto, qtd a tirar)],
    [(bin, [(produto, qtd a guardar)])], [(bin que fica com o conteúdo, a mesma bin depois)])."""
    get = lambda c, b: {p: Decimal(str(q)) for p, q in c.get((b.type_id, b.seq), [])}  # noqa: E731
    was, will = [(b, get(before_c, b)) for b in before], [(b, get(after_c, b)) for b in after]
    pairs = []
    for i, (a, x) in enumerate(was):
        for j, (b, y) in enumerate(will):
            stay = sum(min(q, y[p]) for p, q in x.items() if p in y)
            if stay > 0 and (a.type_id, a.level) == (b.type_id, b.level):
                pairs.append((x != y, -stay, a.seq != b.seq, i, j))
    of: dict[int, int] = {}
    for _d, _s, _n, i, j in sorted(pairs):
        if i not in of and j not in of.values():
            of[i] = j
    back = {j: i for i, j in of.items()}
    empty, store = [], []
    for i, (a, x) in enumerate(was):
        y = will[of[i]][1] if i in of else {}
        empty += [(a, p, q - y.get(p, 0)) for p, q in x.items() if q - y.get(p, 0) > EPS]
    for j, (b, y) in enumerate(will):
        x = was[back[j]][1] if j in back else {}
        items = [(p, q - x.get(p, 0)) for p, q in y.items() if q - x.get(p, 0) > EPS]
        if items:
            store.append((b, items))
    return empty, store, [(was[i][0], will[j][0]) for i, j in sorted(of.items())]


def content_changes(db: Session, changes: dict[int, tuple], prm=None) -> dict[int, dict]:
    """Para o plano por endereço: o que tirar das bins e como guardar nas novas.
    `changes` = {endereço: (config sugerida {nível: {tipo: qtd}}, nível do endereço)}.
    Retorna {endereço: {"empty": [(bin, sku, qtd)], "store": [(bin, [(sku, qtd)])], "keep": [(bin hoje, bin depois)],
    "loose": {sku: unidades que hoje estão fora de bin e o plano guarda (negativo: as que saem das bins e não cabem)}}}.
    Bins iguais (tipo e nível) são intercambiáveis: a que já guarda o que o plano pede fica no lugar, mesmo que o nº
    dela mude, e do SKU que só muda de quantidade sai ou entra apenas a diferença. Os nºs de "store" são os de depois."""
    if not changes:
        return {}
    types = {t.id: t for t in db.scalars(select(BinType))}
    before_bins = physical_bins(db, changes)
    cur: dict[int, dict[tuple, list]] = {}
    stock: dict[int, dict[int, Decimal]] = {}
    pids: set[int] = set()
    for ch in _chunks(changes):
        for c in db.scalars(select(BinContent).where(BinContent.location_id.in_(ch))):
            cur.setdefault(c.location_id, {}).setdefault((c.bin_type_id, c.seq), []).append((c.product_id, c.quantity))
            pids.add(c.product_id)
        for lid, pid, q in db.execute(select(StockItem.location_id, StockItem.product_id, StockItem.quantity)
                                      .where(StockItem.location_id.in_(ch), StockItem.quantity > 0)):
            stock.setdefault(lid, {})[pid] = q
            pids.add(pid)
    products = {}
    for ch in _chunks(pids):
        products.update({p.id: p for p in db.scalars(select(Product).where(Product.id.in_(ch)))})
    tag = lambda t, seq, lv="": f"{types[t].code if t in types else t} #{seq}" + (f" ↳{lv}" if lv else "")  # noqa: E731
    out = {}
    for lid, (cfg, own) in changes.items():
        after = planned_bins(lid, cfg, own)
        after_c: dict[tuple, list] = {}
        for b, pid, q in presume_distribution(after, stock.get(lid, {}), products, types, prm, _loc_mode(db, lid, prm)):
            after_c.setdefault((b.type_id, b.seq), []).append((pid, q))
        before_c = cur.get(lid, {})
        empty, store, keep = _bin_changes(before_bins.get(lid, []), before_c, after, after_c)
        sku = lambda pid: products[pid].sku if pid in products else pid  # noqa: B023,E731
        loose: dict = {}
        for pid, q in [(pid, q) for _b, items in store for pid, q in items] + [(pid, -q) for _b, pid, q in empty]:
            loose[sku(pid)] = loose.get(sku(pid), 0) + q
        out[lid] = {"empty": [(tag(b.type_id, b.seq, b.level), sku(pid), q) for b, pid, q in empty],
                    "store": [(tag(b.type_id, b.seq, b.level), [(sku(pid), q) for pid, q in items]) for b, items in store],
                    "keep": [(tag(a.type_id, a.seq, a.level), tag(b.type_id, b.seq, b.level)) for a, b in keep],
                    "loose": {k: q for k, q in loose.items() if abs(q) > EPS}}
    return out


def arrangement_rows(db: Session, results, prm=None) -> dict[int, dict]:
    """Para a tabela da otimização por endereço: o conteúdo de cada bin HOJE e DEPOIS da sugestão.
    Retorna {endereço: {"before": [(PhysBin, [(sku, qtd)])], "after": [...] | None}} (after None = não muda)."""
    ids = [r.id for r in results]
    if not ids:
        return {}
    types = {t.id: t for t in db.scalars(select(BinType))}
    phys = physical_bins(db, ids)
    cur: dict[int, dict[tuple, list]] = {}
    stock: dict[int, dict[int, Decimal]] = {}
    pids: set[int] = set()
    for ch in _chunks(ids):
        for c in db.scalars(select(BinContent).where(BinContent.location_id.in_(ch))):
            cur.setdefault(c.location_id, {}).setdefault((c.bin_type_id, c.seq), []).append((c.product_id, c.quantity))
            pids.add(c.product_id)
        for lid, pid, q in db.execute(select(StockItem.location_id, StockItem.product_id, StockItem.quantity)
                                      .where(StockItem.location_id.in_(ch), StockItem.quantity > 0)):
            stock.setdefault(lid, {})[pid] = q
            pids.add(pid)
    products = {}
    for ch in _chunks(pids):
        products.update({p.id: p for p in db.scalars(select(Product).where(Product.id.in_(ch)))})
    sku = lambda pid: products[pid].sku if pid in products else str(pid)  # noqa: E731
    out = {}
    for r in results:
        before = [(b, [(sku(p), q) for p, q in cur.get(r.id, {}).get((b.type_id, b.seq), [])]) for b in phys.get(r.id, [])]
        after = None
        if r.applicable:
            own = r.own_level if r.own_level is not None else "own"
            cfg = r.placement if r.placement else {own: dict(r.suggested or {})}
            nb = planned_bins(r.id, cfg, own)
            dist: dict[tuple, list] = {}
            for b, pid, q in presume_distribution(nb, stock.get(r.id, {}), products, types, prm, _loc_mode(db, r.id, prm)):
                dist.setdefault((b.type_id, b.seq), []).append((sku(pid), q))
            after = [(b, dist.get((b.type_id, b.seq), [])) for b in nb]
        out[r.id] = {"before": before, "after": after}
    return out


def address_scenario(db: Session, r, planned: dict[str, float], prm=None):
    """Conteúdo DEPOIS de uma sugestão por endereço, separando unidades físicas e espaço reservado.
    `planned` = {SKU: quantidade planejada} (saldo, min level ou max level). Retorna None (não muda) ou
    [(PhysBin, [(SKU, físicas, reserva)])]: o planejado é distribuído pelas bins sugeridas e o saldo físico
    ocupa essas mesmas posições; o que sobra do planejado é reserva."""
    if not r.applicable:
        return None
    types = {t.id: t for t in db.scalars(select(BinType))}
    stock = {pid: q for pid, q in db.execute(select(StockItem.product_id, StockItem.quantity)
                                               .where(StockItem.location_id == r.id, StockItem.quantity > 0))}
    skus = set(planned)
    products = {p.id: p for p in db.scalars(select(Product).where(
        (Product.id.in_(list(stock))) | (Product.sku.in_(list(skus)))))}
    pid_of = {p.sku: p.id for p in products.values()}
    want: dict[int, Decimal] = dict(stock)
    for sku, q in planned.items():
        pid = pid_of.get(sku)
        if pid is not None:
            want[pid] = max(Decimal(str(q)), stock.get(pid, Decimal(0)))
    own = r.own_level if r.own_level is not None else "own"
    cfg = r.placement if r.placement else {own: dict(r.suggested or {})}
    nb = planned_bins(r.id, cfg, own)
    dist = presume_distribution(nb, want, products, types, prm, _loc_mode(db, r.id, prm))
    # saldo físico dividido entre as bins planejadas do SKU na proporção do planejado (nenhuma fica só com reserva
    # enquanto houver unidades para dividir); o que falta para o planejado é reserva
    per_pid: dict[int, list] = {}
    for b, pid, n in dist:
        per_pid.setdefault(pid, []).append((b, n))
    by_bin: dict[tuple, list] = {}
    for pid, lst in per_pid.items():
        phys = split_units(stock.get(pid, Decimal(0)), [float(n) for _b, n in lst])
        for (b, n), f in zip(lst, phys):
            by_bin.setdefault((b.type_id, b.seq), []).append((products[pid].sku, float(f), max(float(n) - float(f), 0.0)))
    return [(b, by_bin.get((b.type_id, b.seq), [])) for b in nb]
