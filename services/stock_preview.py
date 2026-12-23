"""
Prévia da importação de saldos: o que vai mudar, ser zerado e ser criado, antes de gravar.

Roda a própria importação (import_stock) dentro de uma transação que é sempre desfeita no fim e compara os saldos de
antes e de depois. Não há uma segunda regra para simular: o que a prévia mostra é o que a gravação faz.

`signature` identifica a base vista na prévia. A tela só grava se ela ainda for a mesma (base_signature).
"""
from __future__ import annotations

import hashlib
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Iterator, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from database import IS_SQLITE, SessionLocal, engine
from models import Branch, Product, StockItem, StockPolicy, StorageLocation, Warehouse
from services.product_importer import ImportResult
from services.stock_importer import StockImportOptions, import_stock

ZERO = Decimal("0")
CHUNK = 900


@dataclass
class StockPreview:
    result: ImportResult
    signature: str
    units_before: Decimal = ZERO  # total da empresa
    units_after: Decimal = ZERO
    moves: list[dict] = field(default_factory=list)  # o item sai de uma posição e entra (ou aumenta) em outra
    zeroed: list[dict] = field(default_factory=list)  # fica sem saldo no endereço
    changed: list[dict] = field(default_factory=list)  # outra quantidade no mesmo endereço
    added: list[dict] = field(default_factory=list)  # saldo novo no endereço
    created: list[dict] = field(default_factory=list)  # endereços criados
    freed: list[dict] = field(default_factory=list)  # endereços que ficam livres
    reserved: list[dict] = field(default_factory=list)  # esvaziam, mas seguem como endereço padrão de um item sem saldo
    duplicated: list[dict] = field(default_factory=list)  # saldo novo + saldo em posição que não veio no arquivo
    cleaned: int = 0  # registros com quantidade 0 que saem ou entram
    absent: list[dict] = field(default_factory=list)  # armazém da filial com saldo, fora do arquivo

    @property
    def has_changes(self) -> bool:
        r = self.result
        return bool(self.moves or self.zeroed or self.changed or self.added or self.created or self.freed or self.cleaned
                    or r.pending or r.products_created or r.branches_created or r.warehouses_created
                    or r.branch_warehouse_links_created or r.default_locations_set or r.bin_contents_set)


@contextmanager
def dry_session() -> Iterator[Session]:
    """Sessão em que commit() e rollback() só valem dentro de uma transação externa, sempre desfeita no fim."""
    with engine.connect() as conn:
        outer = conn.begin()
        if IS_SQLITE:  # o driver só abre a transação no 1º INSERT/UPDATE; sem isto, o SAVEPOINT gravaria de verdade
            conn.exec_driver_sql("BEGIN")
        try:
            with SessionLocal(bind=conn, join_transaction_mode="create_savepoint") as db:
                yield db
        finally:
            outer.rollback()


def _stock(db: Session) -> dict[tuple[int, int], Decimal]:
    return {(p, l): q for p, l, q in db.execute(select(StockItem.product_id, StockItem.location_id, StockItem.quantity))}


def base_signature(db: Session, stock: Optional[dict] = None) -> str:
    """Impressão digital do que a importação de saldos lê: saldos, endereços, produtos, filiais, armazéns e endereços
    padrão."""
    h = hashlib.sha256()
    for (p, l), q in sorted((stock if stock is not None else _stock(db)).items()):
        h.update(f"{p},{l},{q};".encode())
    for cols in ((StorageLocation.id, StorageLocation.branch_id, StorageLocation.warehouse_id, StorageLocation.address),
                 (Product.id, Product.sku), (Branch.id, Branch.code), (Warehouse.id, Warehouse.code),
                 (StockPolicy.id, StockPolicy.default_location_id)):
        h.update(b"|")
        for row in db.execute(select(*cols).order_by(cols[0])):
            h.update((repr(tuple(row)) + ";").encode())
    return h.hexdigest()


def _chunks(ids) -> Iterator[list]:
    ids = list(ids)
    for i in range(0, len(ids), CHUNK):
        yield ids[i : i + CHUNK]


def preview_stock(path: Path, mapping: dict, qty_columns: list[int], opts: StockImportOptions) -> StockPreview:
    with dry_session() as db:
        before = _stock(db)
        old_locs = set(db.scalars(select(StorageLocation.id)))
        pv = StockPreview(result=ImportResult(), signature=base_signature(db, before))
        pv.result = import_stock(db, path, mapping, qty_columns, opts)
        db.expire_all()
        _compare(db, pv, before, _stock(db), old_locs)
    return pv


def _compare(db: Session, pv: StockPreview, before: dict, after: dict, old_locs: set[int]) -> None:
    from services.layout_service import natural_key

    r = pv.result
    pv.units_before, pv.units_after = sum(before.values(), ZERO), sum(after.values(), ZERO)
    branches = dict(db.execute(select(Branch.id, Branch.code)).all())
    whs = dict(db.execute(select(Warehouse.id, Warehouse.code)).all())
    locs = {i: {"address": a, "branch_id": b, "warehouse_id": w, "occupied": o,
                "branch": branches.get(b, ""), "warehouse": whs.get(w, "")}
            for i, a, b, w, o in db.execute(select(StorageLocation.id, StorageLocation.address, StorageLocation.branch_id,
                                                   StorageLocation.warehouse_id, StorageLocation.is_occupied))}
    diffs = {k: (before.get(k, ZERO), after.get(k, ZERO)) for k in before.keys() | after.keys()
             if before.get(k, ZERO) != after.get(k, ZERO)}
    pv.cleaned = sum(1 for k in before.keys() ^ after.keys() if k not in diffs)
    held: dict[tuple, list[int]] = defaultdict(list)  # (produto, filial) -> endereços com saldo depois
    for (p, l), q in after.items():
        if q > 0:
            held[(p, locs[l]["branch_id"])].append(l)

    pids = {p for p, _l in diffs}
    prods: dict[int, tuple] = {}
    for ch in _chunks(pids):
        prods.update({i: (s, n) for i, s, n in db.execute(select(Product.id, Product.sku, Product.name)
                                                          .where(Product.id.in_(ch)))})
    order = lambda l: (locs[l]["branch"], locs[l]["warehouse"], natural_key(locs[l]["address"]))  # noqa: E731

    def place(l: int) -> dict:
        return {k: locs[l][k] for k in ("address", "branch", "warehouse")}

    def row(p: int, l: int) -> dict:
        b, a = diffs[(p, l)]
        return {"sku": prods[p][0], "name": prods[p][1], **place(l), "before": b, "after": a, "delta": a - b}

    groups: dict[tuple, list[int]] = defaultdict(list)
    for p, l in diffs:
        groups[(p, locs[l]["branch_id"])].append(l)
    for (p, bid), ls in sorted(groups.items(), key=lambda g: (prods[g[0][0]][0], branches.get(g[0][1], ""))):
        ls.sort(key=order)
        left = [l for l in ls if diffs[(p, l)][0] > 0 and diffs[(p, l)][1] == 0]
        came = [l for l in ls if diffs[(p, l)][1] > diffs[(p, l)][0]]
        if left and came:  # esvaziou uma posição e entrou em outra
            pv.moves.append({"sku": prods[p][0], "name": prods[p][1], "branch": branches.get(bid, ""),
                             "src": [row(p, l) for l in left], "dst": [row(p, l) for l in came],
                             "delta": sum((diffs[(p, l)][1] - diffs[(p, l)][0] for l in ls), ZERO)})
            ls = [l for l in ls if l not in left and l not in came]
        for l in ls:
            b, a = diffs[(p, l)]
            (pv.zeroed if a == 0 else pv.added if b == 0 else pv.changed).append(row(p, l))
        # entrou numa posição nova, mas continua com saldo em outra que não veio no arquivo
        new = [l for l in came if diffs[(p, l)][0] == 0]
        kept = [l for l in held[(p, bid)] if (p, l) not in r.touched_pairs]
        if new and kept:
            pv.duplicated.append({"sku": prods[p][0], "name": prods[p][1], "branch": branches.get(bid, ""),
                                  "new": [{**place(l), "qty": after[(p, l)]} for l in new],
                                  "kept": [{**place(l), "qty": after[(p, l)]} for l in sorted(kept, key=order)]})

    pv.created = [place(l) for l in sorted(locs.keys() - old_locs, key=order)]
    pv.freed = [place(l) for l in sorted(r.freed_ids, key=order)]
    had = {l for (_p, l), q in before.items() if q != 0}
    has = {l for (_p, l) in after}
    pv.reserved = [place(l) for l in sorted((l for l in had - has if locs[l]["occupied"]), key=order)]

    in_file = {b for b, _w in r.scopes}
    out: dict[tuple, list] = defaultdict(lambda: [0, ZERO])
    for (_p, l), q in after.items():
        s = (locs[l]["branch_id"], locs[l]["warehouse_id"])
        if q != 0 and s[0] in in_file and s not in r.scopes:
            out[s][0] += 1
            out[s][1] += q
    pv.absent = sorted(({"branch": branches.get(b, ""), "warehouse": whs.get(w, ""), "items": n, "qty": q}
                        for (b, w), (n, q) in out.items()), key=lambda x: (x["branch"], x["warehouse"]))
