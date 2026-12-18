"""
Ajuste do arranjo nas bins (como a coleta de medidas): a pessoa percorre os endereços na ordem, vê o que o sistema
definiu para cada bin (SKUs, quantidades e o desenho do arranjo das unidades) e arruma fisicamente. Ao marcar
"arranjado", o conteúdo do endereço passa a ser informado (conferido): fica como está quando o sistema recalcular
sozinho, enquanto continuar coerente com o saldo.

Endereços de nível direto na estrutura (sem bin) também entram: o espaço do endereço faz o papel da bin — a frente
do nível dividida igualmente entre os endereços dele (cada endereço é um nicho/vaga do mesmo tamanho) × a
profundidade da estrutura × o vão do nível. "Arranjado" ali guarda a assinatura do saldo no endereço (vale enquanto o saldo não mudar).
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


def _chunks(ids, n=900):
    ids = list(ids)
    for i in range(0, len(ids), n):
        yield ids[i:i + n]


def walk_items(db: Session, location_ids: list[int], status: str = "pending") -> tuple[list[dict], int]:
    """Endereços com bins e conteúdo (ou saldo fora das bins), na ordem de visita, com o arranjo de cada bin.
    status: "pending" = ainda não conferidos (conteúdo calculado pelo sistema); "issues" = com bin acima de 100% ou
    saldo fora das bins; "all" = todos."""
    from routers.packing import Arranger
    from services.app_settings import arr_options
    from services.bin_content_service import _caps, _loc_mode, cap_limit, location_vaos, physical_bins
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
    cand = [lid for lid in with_bins if lid in contents or lid in stock]
    if status == "pending":
        cand = [lid for lid in cand if any(c.presumed for c in contents.get(lid, []))
                or (lid not in contents and lid in stock)]
    direct = _direct_spaces(db, ids - with_bins)  # endereço de nível direto -> nível (DLevel)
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
    phys = physical_bins(db, [l.id for l in order])
    vaos = location_vaos(db, [l.id for l in order])
    caps: dict[tuple, Optional[int]] = {}
    limits: dict[tuple, Optional[dict]] = {}
    out = []
    total = 0
    for loc in order:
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


def _direct_spaces(db: Session, location_ids) -> dict:
    """Endereço (dos `location_ids`) de um nível direto na estrutura -> o nível (DLevel: frente, profundidade, vão)."""
    from models import ShelfLevel
    from services.direct_store import direct_levels

    ids = set(location_ids)
    if not ids or db.scalar(select(ShelfLevel.id).where(ShelfLevel.direct.is_(True)).limit(1)) is None:
        return {}
    scopes = set()
    for ch in _chunks(ids):
        scopes |= set(db.execute(select(StorageLocation.branch_id, StorageLocation.warehouse_id)
                                 .where(StorageLocation.id.in_(ch))).all())
    out = {}
    for b, w in scopes:
        for lv in direct_levels(db, b, w)[0]:  # o nível com todos os endereços dele (o espaço de cada um)
            for lid, _a in lv.locs:
                if lid in ids:
                    out[lid] = lv
    return out


def _direct_item(loc, lv, stock: dict, products: dict, arranger, sig: str, checked: bool, branches: dict) -> dict:
    """O endereço de nível direto como um "cartão de bin": o espaço do endereço (a frente do nível ÷ os endereços do
    nível) × a profundidade × o vão, com o desenho do arranjo. Ocupação = a faixa de que o saldo precisa (a soma das
    faixas de cada SKU, o mesmo cálculo do planejamento do direto) ÷ a largura do espaço."""
    from services.app_settings import arr_options
    from services.bin_optimizer import Params
    from services.direct_store import lane_width
    from services.packaging import unit_of

    rot, comb, _o = arr_options()
    prm = Params(fill_limit=1.0, rotation=rot, combine=comb, volume_cap=False)
    mode = arranger._mode(loc.branch_id)
    rows = sorted(stock.items(), key=lambda kv: products[kv[0]].sku)
    n = max(1, lv.n_locs or len(lv.locs))
    space = lv.slot  # espaço fixo: todos os endereços do nível com o mesmo espaço; livre: a frente toda
    need, known, too_big = 0.0, True, False
    for pid, q in rows:
        u = unit_of(products[pid], 0, mode, loc.branch_id)
        w = lane_width(u, float(q), lv, prm) if u.has_dims else None
        if w is None:
            known = False  # sem medidas: ocupação desconhecida; com medidas: não cabe nem na frente toda do nível
            too_big = too_big or u.has_dims
        else:
            need += w
    over = too_big or (known and need > space + 1e-6)
    fill = round(need / space * 100, 1) if known and space > 0 and not lv.free else None
    draw = space
    if lv.free and known and need > 0:  # espaço livre: o desenho na faixa de que o saldo precisa
        draw = min(need, lv.width)
    items = [{"sku": products[p].sku, "name": products[p].name or "", "qty": float(q), "text": "", "limit": None}
             for p, q in rows]
    tag = _("Direto na estrutura")
    view = [(i["sku"], i["qty"]) for i in items]
    pack = arranger.view(0, view, f"{loc.address} · {tag}", 130, branch=loc.branch_id,
                         space=(round(draw, 1), lv.depth, lv.height))
    if pack["overflow"] and draw < space:  # a faixa mínima da capacidade não serve ao desenho: na frente toda
        draw = space
        pack = arranger.view(0, view, f"{loc.address} · {tag}", 130, branch=loc.branch_id,
                             space=(round(draw, 1), lv.depth, lv.height))
    for i in items:
        i["text"] = pack["texts"].get(i["sku"], "")
    b = {"tag": tag, "direct": True, "type_id": 0, "seq": None, "fill": fill,
         "level": (_("espaço livre: faixa de {w} cm de {total} cm da frente · {d} cm de profundidade · vão {h} cm",
                      w=f"{round(need, 1):g}" if known else "?", total=f"{lv.width:g}", d=f"{lv.depth:g}",
                      h=f"{lv.height:g}") if lv.free else
                   _("espaço do endereço: {w} cm de frente ({total} cm ÷ {n} endereços do nível) · {d} cm de "
                     "profundidade · vão {h} cm", w=f"{round(space, 1):g}", total=f"{lv.width:g}", n=n,
                     d=f"{lv.depth:g}", h=f"{lv.height:g}")),
         "over": over or bool(pack["overflow"]), "items": items, "svg": pack["svg"], "url": pack["url"],
         "above": None, "over_max": None}
    return {"id": loc.id, "address": loc.address, "branch": branches.get(loc.branch_id, ""), "bins": [b],
            "excess": [], "issues": b["over"], "checked": checked, "sig": sig}


def confirm(db: Session, location_id: int, sig: str) -> tuple[Optional[list], Optional[str]]:
    """Marca o conteúdo do endereço como conferido (informado). Retorna (estado anterior para desfazer, erro).
    Endereço sem conteúdo de bin (nível direto na estrutura): guarda a assinatura do saldo."""
    cs = list(db.scalars(select(BinContent).where(BinContent.location_id == location_id, BinContent.quantity > 0)))
    if not cs:
        stock = db.execute(select(StockItem.product_id, StockItem.quantity)
                           .where(StockItem.location_id == location_id, StockItem.quantity > 0)).all()
        if not stock or signature((0, 0, p, q) for p, q in stock) != sig:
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
    if isinstance(prev, dict):  # nível direto na estrutura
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
