"""
Ajuste do arranjo nas bins (como a coleta de medidas): a pessoa percorre os endereços na ordem, vê o que o sistema
definiu para cada bin (SKUs, quantidades e o desenho do arranjo das unidades) e arruma fisicamente. Ao marcar
"arranjado", o conteúdo do endereço passa a ser informado (conferido): fica como está quando o sistema recalcular
sozinho, enquanto continuar coerente com o saldo.

Endereços de nível direto na estrutura (sem bin) também entram: o espaço do endereço faz o papel da bin — a frente
do nível dividida igualmente entre os endereços dele (cada endereço é um nicho/vaga do mesmo tamanho) × a
profundidade da estrutura × o vão do nível. "Arranjado" ali guarda a assinatura do saldo no endereço (vale enquanto o saldo não mudar).

O filtro de saldo separa os endereços com saldo dos vazios (visita só para confirmar que não há material). O vazio
conferido guarda EMPTY_SIG no endereço; quando entra saldo, bin_content_service.refresh_contents a apaga.
"""
from __future__ import annotations

import hashlib
from decimal import Decimal
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from models import BinContent, BinType, Branch, LocationBin, Product, StockItem, StorageLocation
from services.i18n import _

WALK_LIMIT = 300  # endereços por lista (cada um calcula o arranjo das bins)
STATUSES = ("pending", "issues", "all")


def signature(rows) -> str:
    """Assinatura do conteúdo de um endereço: (tipo, nº, produto, quantidade) de cada linha."""
    key = ";".join(f"{t}:{s}:{p}:{float(q):g}" for t, s, p, q in sorted(rows))
    return hashlib.sha1(key.encode()).hexdigest()[:16]


EMPTY_SIG = signature(())  # endereço sem saldo conferido: "não há material aqui"


def _chunks(ids, n=900):
    ids = list(ids)
    for i in range(0, len(ids), n):
        yield ids[i:i + n]


def walk_items(db: Session, location_ids: list[int], status: str = "pending", balance: str = "with",
               sku_stocked: Optional[set[int]] = None) -> tuple[list[dict], int]:
    """Endereços com bins e conteúdo (ou saldo fora das bins), na ordem de visita, com o arranjo de cada bin.
    status: "pending" = ainda não conferidos (conteúdo calculado pelo sistema); "issues" = com bin acima de 100% ou
    saldo fora das bins; "all" = todos.
    balance: "with" = endereços com saldo; "without" = sem saldo; "all" = os dois. Com busca de SKU, `sku_stocked` são os
    endereços com saldo do SKU buscado, e é esse saldo que conta."""
    from routers.packing import Arranger
    from services.app_settings import arr_options
    from services.bin_content_service import _caps, _loc_mode, cap_limit, location_vaos, physical_bins
    from services.direct_store import direct_spaces
    from services.layout_service import natural_key

    status = status if status in STATUSES else "pending"
    ids = set(location_ids)
    with_bins: set[int] = set()
    for ch in _chunks(ids):
        with_bins |= set(db.scalars(select(LocationBin.location_id).where(LocationBin.location_id.in_(ch)).distinct()))
    contents: dict[int, list[BinContent]] = {}
    stock: dict[int, dict[int, Decimal]] = {}
    for ch in _chunks(with_bins):
        for c in db.scalars(select(BinContent).where(BinContent.location_id.in_(ch), BinContent.quantity > 0)):
            contents.setdefault(c.location_id, []).append(c)
        for lid, pid, q in db.execute(select(StockItem.location_id, StockItem.product_id, StockItem.quantity)
                                      .where(StockItem.location_id.in_(ch), StockItem.quantity > 0)):
            stock.setdefault(lid, {})[pid] = q
    empty: set[int] = set()  # com bins ou direto na estrutura, sem saldo nem conteúdo
    cand = [lid for lid in with_bins if lid in contents or lid in stock]
    if status == "pending":
        cand = [lid for lid in cand if any(c.presumed for c in contents.get(lid, []))
                or (lid not in contents and lid in stock)]
    direct = direct_spaces(db, ids - with_bins)  # endereço de nível direto -> nível (DLevel)
    for ch in _chunks(direct):
        for lid, pid, q in db.execute(select(StockItem.location_id, StockItem.product_id, StockItem.quantity)
                                      .where(StockItem.location_id.in_(ch), StockItem.quantity > 0)):
            stock.setdefault(lid, {})[pid] = q
    dsig = {lid: signature((0, 0, p, q) for p, q in stock[lid].items()) for lid in direct if lid in stock}
    arranged = {}
    for ch in _chunks(dsig):
        arranged.update(dict(db.execute(select(StorageLocation.id, StorageLocation.arranged_sig)
                                        .where(StorageLocation.id.in_(ch))).all()))
    cand += [lid for lid in dsig if status != "pending" or arranged.get(lid) != dsig[lid]]
    if balance != "with" and status != "issues":  # endereço vazio não tem bin acima de 100% nem saldo fora
        empty = {lid for lid in with_bins if lid not in contents and lid not in stock} | (set(direct) - set(dsig))
        for ch in _chunks(empty):
            arranged.update(dict(db.execute(select(StorageLocation.id, StorageLocation.arranged_sig)
                                            .where(StorageLocation.id.in_(ch))).all()))
        cand += [lid for lid in empty if status != "pending" or arranged.get(lid) != EMPTY_SIG]
    if balance != "all":
        has = stock if sku_stocked is None else sku_stocked
        cand = [lid for lid in cand if (lid in has) == (balance == "with")]
    locs = {l.id: l for ch in _chunks(cand) for l in db.scalars(select(StorageLocation).where(StorageLocation.id.in_(ch)))}
    branches = dict(db.execute(select(Branch.id, Branch.code)).all())
    order = sorted(locs.values(), key=lambda l: (branches.get(l.branch_id, ""), natural_key(l.aisle or ""),
                                                 natural_key(l.bay or ""), natural_key(l.level or ""),
                                                 natural_key(l.position or ""), natural_key(l.compartment or ""),
                                                 l.address))
    pids = {c.product_id for cs in contents.values() for c in cs} | {p for s in stock.values() for p in s}
    products = {p.id: p for ch in _chunks(pids) for p in db.scalars(select(Product).where(Product.id.in_(ch)))}
    types = {t.id: t for t in db.scalars(select(BinType))}
    rot, comb, _o = arr_options()
    arranger = Arranger(db, rot, comb)
    filled = [l.id for l in order if l.id not in empty]
    phys = physical_bins(db, filled)
    vaos = location_vaos(db, filled)
    caps: dict[tuple, Optional[int]] = {}
    limits: dict[tuple, Optional[dict]] = {}
    out = []
    total = 0
    for loc in order:
        if loc.id in empty:
            total += 1
            if len(out) < WALK_LIMIT:
                out.append({"id": loc.id, "address": loc.address, "branch": branches.get(loc.branch_id, ""), "bins": [],
                            "excess": [], "issues": False, "checked": arranged.get(loc.id) == EMPTY_SIG,
                            "sig": EMPTY_SIG, "empty": True})
            continue
        if loc.id in dsig:  # nível direto na estrutura
            d = _direct_item(loc, direct[loc.id], stock[loc.id], products, arranger, dsig[loc.id],
                             arranged.get(loc.id) == dsig[loc.id], branches)
            if status == "issues" and not d["issues"]:
                continue
            total += 1
            if len(out) < WALK_LIMIT:
                out.append(d)
            continue
        cs = contents.get(loc.id, [])
        by_bin: dict[tuple, list[BinContent]] = {}
        inside: dict[int, Decimal] = {}
        for c in cs:
            by_bin.setdefault((c.bin_type_id, c.seq), []).append(c)
            inside[c.product_id] = inside.get(c.product_id, Decimal(0)) + c.quantity
        excess = [{"sku": products[p].sku, "name": products[p].name or "", "qty": float(q - inside.get(p, 0))}
                  for p, q in sorted(stock.get(loc.id, {}).items(), key=lambda kv: products[kv[0]].sku)
                  if q - inside.get(p, 0) > Decimal("0.0001")]
        mode = _loc_mode(db, loc.id, None, vaos)
        bins = []
        for b in phys.get(loc.id, []):
            t = types.get(b.type_id)
            items = sorted(by_bin.get((b.type_id, b.seq), []), key=lambda c: products[c.product_id].sku)
            fill, known = 0.0, True
            for c in items:
                k = (c.product_id, b.type_id, mode)
                if k not in caps:
                    caps[k] = _caps(products[c.product_id], t, None, mode) if t is not None else None
                    limits[k] = cap_limit(products[c.product_id], t, mode) if t is not None else None
                if caps[k]:
                    fill += float(c.quantity) / caps[k]
                else:
                    known = False
            bins.append({"tag": f"{t.code if t else '?'} #{b.seq}", "level": b.level, "type_id": b.type_id, "seq": b.seq,
                         "fill": round(fill * 100, 1) if known and items else None, "over": bool(known and fill > 1.0005),
                         "items": [{"sku": products[c.product_id].sku, "name": products[c.product_id].name or "",
                                    "qty": float(c.quantity), "text": "", "limit": limits.get((c.product_id, b.type_id, mode))}
                                   for c in items], "svg": "", "url": ""})
        issues = bool(excess) or any(b["over"] for b in bins)
        if status == "issues" and not issues:
            continue
        total += 1
        if len(out) >= WALK_LIMIT:
            continue
        for b in bins:  # o desenho do arranjo das unidades (só dos endereços que entram na lista)
            if not b["items"]:
                continue
            pack = arranger.view(b["type_id"], [(i["sku"], i["qty"]) for i in b["items"]],
                                 f"{loc.address} · {b['tag']}", 130, seq=b["seq"], vao=mode[2],
                                 branch=loc.branch_id)
            b["svg"], b["url"] = pack["svg"], pack["url"]
            b["above"] = pack["above"]  # bin aberta em cima: a carga passa da borda (pelo máximo acima da borda do tipo)
            b["over_max"] = pack["over_max"]
            b["over"] = b["over"] or bool(pack["overflow"])
            for i in b["items"]:
                i["text"] = pack["texts"].get(i["sku"], "")
        out.append({"id": loc.id, "address": loc.address, "branch": branches.get(loc.branch_id, ""),
                    "bins": bins, "excess": excess, "issues": issues or any(b["over"] for b in bins),
                    "checked": bool(cs) and not any(c.presumed for c in cs),
                    "sig": signature((c.bin_type_id, c.seq, c.product_id, c.quantity) for c in cs)})
    return out, total


def _direct_item(loc, lv, stock: dict, products: dict, arranger, sig: str, checked: bool, branches: dict) -> dict:
    """O endereço de nível direto como um "cartão de bin" (services/direct_store.direct_card)."""
    from services.direct_store import direct_card

    b = direct_card(arranger, lv, [(products[p], q) for p, q in stock.items()], loc.address, loc.branch_id, lid=loc.id)
    cards = [b, *(u for u in b["ups"] if u["items"])]  # os outros níveis que o endereço ocupa
    bins = [{k: v for k, v in c.items() if k not in ("pack", "need", "space", "ups")} for c in cards]  # só o que a tela usa
    return {"id": loc.id, "address": loc.address, "branch": branches.get(loc.branch_id, ""), "bins": bins,
            "excess": [], "issues": b["over"], "checked": checked, "sig": sig}


def confirm(db: Session, location_id: int, sig: str) -> tuple[Optional[list], Optional[str]]:
    """Marca o conteúdo do endereço como conferido (informado). Retorna (estado anterior para desfazer, erro).
    Endereço sem conteúdo de bin (nível direto na estrutura, ou sem saldo): guarda a assinatura do saldo."""
    cs = list(db.scalars(select(BinContent).where(BinContent.location_id == location_id, BinContent.quantity > 0)))
    if not cs:
        stock = db.execute(select(StockItem.product_id, StockItem.quantity)
                           .where(StockItem.location_id == location_id, StockItem.quantity > 0)).all()
        if signature((0, 0, p, q) for p, q in stock) != sig:
            return None, _("O conteúdo deste endereço mudou desde que a lista foi aberta. Atualize a lista.")
        loc = db.get(StorageLocation, location_id)
        prev = {"direct": loc.arranged_sig}
        loc.arranged_sig = sig
        db.commit()
        return prev, None
    if signature((c.bin_type_id, c.seq, c.product_id, c.quantity) for c in cs) != sig:
        return None, _("O conteúdo deste endereço mudou desde que a lista foi aberta. Atualize a lista.")
    prev = [[c.id, bool(c.presumed)] for c in cs]
    for c in cs:
        c.presumed = False
    db.commit()
    return prev, None


def restore(db: Session, location_id: int, prev: list) -> None:
    """Desfaz o "arranjado": volta cada linha de conteúdo ao estado anterior (calculado ou informado)."""
    if isinstance(prev, dict):  # nível direto na estrutura ou endereço sem saldo
        loc = db.get(StorageLocation, location_id)
        if loc is not None:
            loc.arranged_sig = prev.get("direct")
            db.commit()
        return
    flags = {int(i): bool(p) for i, p in prev or []}
    for c in db.scalars(select(BinContent).where(BinContent.location_id == location_id)):
        if c.id in flags:
            c.presumed = flags[c.id]
    db.commit()
