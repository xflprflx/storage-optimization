"""Edição visual no mapa do estoque: as mesmas operações do cadastro do endereço e da capacidade dos níveis, feitas
direto no desenho — bins do endereço (+/−, por tipo e por nível), bins para outro nível do mesmo endereço ou para outro
endereço, excluir endereço, capacidade/vão/excluir nível e ações em lote — com desfazer.

Depois de cada ação valem as regras de sempre: o excedente do nível sobe (spill_overflow), a estrutura acompanha a bin
mais alta (fit_structure), o conteúdo das bins e a ocupação são recalculados, e os avisos de capacidade voltam na
mensagem.

Desfazer: antes de cada ação, uma foto COMPLETA das estantes afetadas (endereços, bins, conteúdo das bins, níveis,
capacidades e a estrutura da estante); desfazer restaura a foto. Fica na memória do servidor, por usuário (as últimas
UNDO_MAX ações). Desfazer volta a estante inteira ao momento da foto — inclusive mudanças feitas nela por outra tela
depois disso, menos as de saldo: se o saldo das estantes mudou depois da ação (movido, importado, contado...), voltar a
foto o duplicaria ou apagaria, e o desfazer é recusado.
"""
from __future__ import annotations

import threading
from typing import Optional

from sqlalchemy import delete, insert, inspect, select
from sqlalchemy.orm import Session

from services.bin_repeats import problem
from services.i18n import _

UNDO_MAX = 20
_UNDO: dict[str, list[dict]] = {}
_LOCK = threading.Lock()


def _user_key() -> str:
    from services.auth import current_user

    from services import tenancy

    u = current_user() or {}  # desfazer por usuário e por empresa
    return f'{u.get("id") or u.get("username") or "anon"}@{tenancy.current()}'


def _cols(obj) -> dict:
    return {c.key: getattr(obj, c.key) for c in inspect(type(obj)).mapper.column_attrs}


def _bay_filter(model, b, w, a, bay):
    q = select(model).where(model.branch_id == b, model.aisle == a, model.bay == bay)
    return q.where(model.warehouse_id.is_(None) if w is None else model.warehouse_id == w)


def bay_of(loc) -> tuple:
    return (loc.branch_id, loc.warehouse_id, loc.aisle, loc.bay)


def snapshot(db: Session, bays) -> dict:
    """Foto das estantes: endereços, bins, conteúdo das bins, níveis, capacidades e a estrutura."""
    from models import BayLock, BayStructure, BinContent, LevelCapacity, LocationBin, ShelfLevel, StorageLocation

    from models import StockItem, StockPolicy

    out = {"bays": [list(b) for b in sorted(set(bays), key=str)], "locs": [], "bins": [], "contents": [], "levels": [],
           "caps": [], "structs": [], "locks": [], "stock": [], "policies": [], "pending_ids": []}
    for b, w, a, bay in set(bays):
        locs = list(db.scalars(_bay_filter(StorageLocation, b, w, a, bay)))
        ids = [x.id for x in locs]
        out["locs"] += [_cols(x) for x in locs]
        if ids:
            out["bins"] += [_cols(x) for x in db.scalars(select(LocationBin).where(LocationBin.location_id.in_(ids)))]
            out["contents"] += [_cols(x) for x in db.scalars(select(BinContent).where(BinContent.location_id.in_(ids)))]
            out["stock"] += [_cols(x) for x in db.scalars(select(StockItem).where(StockItem.location_id.in_(ids)))]
            out["policies"] += [[x.id, x.default_location_id] for x in db.scalars(
                select(StockPolicy).where(StockPolicy.default_location_id.in_(ids)))]
        lvls = list(db.scalars(_bay_filter(ShelfLevel, b, w, a, bay)))
        out["levels"] += [_cols(x) for x in lvls]
        if lvls:
            out["caps"] += [_cols(x) for x in db.scalars(select(LevelCapacity).where(
                LevelCapacity.shelf_level_id.in_([x.id for x in lvls])))]
        out["structs"] += [_cols(x) for x in db.scalars(_bay_filter(BayStructure, b, w, a, bay))]
        out["locks"] += [_cols(x) for x in db.scalars(_bay_filter(BayLock, b, w, a, bay))]
    return out


def restore(db: Session, snap: dict) -> None:
    """Volta as estantes da foto exatamente como estavam (sem commit)."""
    from models import BayStructure, BinContent, LevelCapacity, LocationBin, ShelfLevel, StorageLocation
    from services.stock_service import refresh_occupancy

    from models import StockItem, StockPolicy, UnaddressedStock

    # saldos que a ação deixou sem endereço: precisam continuar pendentes (senão já foram endereçados ou descartados
    # e voltar o saldo ao endereço o duplicaria)
    pend = [db.get(UnaddressedStock, i) for i in snap.get("pending_ids") or []]
    if any(x is None for x in pend):
        raise ValueError(_("O saldo que ficou sem endereço já foi endereçado ou descartado: não dá para desfazer."))
    for x in pend:
        db.delete(x)
    bays = [tuple(x) for x in snap["bays"]]
    cur_locs, cur_lvls, cur_structs = [], [], []
    for b, w, a, bay in bays:
        cur_locs += list(db.scalars(_bay_filter(StorageLocation, b, w, a, bay)))
        cur_lvls += list(db.scalars(_bay_filter(ShelfLevel, b, w, a, bay)))
        cur_structs += list(db.scalars(_bay_filter(BayStructure, b, w, a, bay)))
    loc_ids = {x.id for x in cur_locs} | {r["id"] for r in snap["locs"]}
    # 1) bins e conteúdo dos endereços (libera os níveis)
    if loc_ids:
        db.execute(delete(LocationBin).where(LocationBin.location_id.in_(loc_ids)))
        db.execute(delete(BinContent).where(BinContent.location_id.in_(loc_ids)))
        if "stock" in snap:
            db.execute(delete(StockItem).where(StockItem.location_id.in_(loc_ids)))
    # 2) níveis: os criados depois da foto saem; os da foto voltam com o mesmo id, vão, notas e capacidades
    snap_lvl = {r["id"]: r for r in snap["levels"]}
    cur_lvl_ids = {x.id for x in cur_lvls}
    if cur_lvl_ids:
        db.execute(delete(LevelCapacity).where(LevelCapacity.shelf_level_id.in_(cur_lvl_ids | set(snap_lvl))))
    gone = [i for i in cur_lvl_ids if i not in snap_lvl]
    if gone:
        db.execute(delete(ShelfLevel).where(ShelfLevel.id.in_(gone)))
    db.flush()
    db.expire_all()
    for i, r in snap_lvl.items():
        sl = db.get(ShelfLevel, i)
        if sl is None:
            db.execute(insert(ShelfLevel), [r])
        else:
            for k, v in r.items():
                setattr(sl, k, v)
    db.flush()
    if snap["caps"]:
        db.execute(insert(LevelCapacity), snap["caps"])
    # 3) endereços: os excluídos voltam com o mesmo id; os existentes voltam aos campos da foto
    for r in snap["locs"]:
        loc = db.get(StorageLocation, r["id"])
        if loc is None:
            db.execute(insert(StorageLocation), [r])
        else:
            for k, v in r.items():
                setattr(loc, k, v)
    db.flush()
    if snap["bins"]:
        db.execute(insert(LocationBin), snap["bins"])
    if snap["contents"]:
        db.execute(insert(BinContent), snap["contents"])
    if snap.get("stock"):
        db.execute(insert(StockItem), snap["stock"])
    for pid, lid in snap.get("policies") or []:
        pol = db.get(StockPolicy, pid)
        if pol is not None:
            pol.default_location_id = lid
    # produto adicionado pelo mapa: o endereço padrão volta ao de antes e os endereços criados na ação saem
    old_defaults = []
    for pid, bid, existed, lid in snap.get("product_policies") or []:
        pol = db.scalar(select(StockPolicy).where(StockPolicy.product_id == pid, StockPolicy.branch_id == bid))
        if pol is not None and not existed and pol.min_level is None and pol.max_level is None and not pol.material_type:
            db.delete(pol)
        elif pol is not None:
            pol.default_location_id = lid if lid and db.get(StorageLocation, lid) else None
        old_defaults.append(lid)
    db.flush()
    if snap.get("new_locs"):
        db.execute(delete(StorageLocation).where(StorageLocation.id.in_(snap["new_locs"])))
    # 4) estrutura da estante
    snap_st = {r["id"]: r for r in snap["structs"]}
    for x in cur_structs:
        if x.id not in snap_st:
            db.delete(x)
    db.flush()
    for i, r in snap_st.items():
        st = db.get(BayStructure, i)
        if st is None:
            db.execute(insert(BayStructure), [r])
        else:
            for k, v in r.items():
                setattr(st, k, v)
    db.flush()
    # modelos de estrutura criados pela ação ("salvar como novo modelo"): saem se nenhuma estante os usa
    if snap.get("new_types"):
        from sqlalchemy import func

        from models import StructureType

        for tid in snap["new_types"]:
            if not db.scalar(select(func.count()).select_from(BayStructure).where(BayStructure.structure_type_id == tid)):
                db.execute(delete(StructureType).where(StructureType.id == tid))
        db.flush()
    # 5) travas da estante (fotos antigas, sem a chave, não mexem nelas)
    if "locks" in snap:
        from models import BayLock

        for b, w, a, bay in bays:
            db.execute(delete(BayLock).where(BayLock.id.in_(select(BayLock.id).where(
                BayLock.branch_id == b, BayLock.aisle == a, BayLock.bay == bay,
                BayLock.warehouse_id.is_(None) if w is None else BayLock.warehouse_id == w))))
        db.flush()
        if snap["locks"]:
            db.execute(insert(BayLock), snap["locks"])
        db.flush()
    refresh_occupancy(db, [r["id"] for r in snap["locs"]] + old_defaults)


def _stock_now(db: Session, snap: dict) -> dict:
    """{(endereço, produto): saldo} do que o desfazer regravaria: os endereços da foto e os que as estantes têm agora."""
    from models import StockItem, StorageLocation

    ids = {r["id"] for r in snap["locs"]} | set(snap.get("new_locs") or [])
    for bk in snap["bays"]:
        ids |= {x.id for x in db.scalars(_bay_filter(StorageLocation, *bk))}
    out: dict = {}
    ids = sorted(ids)
    for k in range(0, len(ids), 900):
        for lid, pid, q in db.execute(select(StockItem.location_id, StockItem.product_id, StockItem.quantity).where(
                StockItem.location_id.in_(ids[k:k + 900]), StockItem.quantity != 0)):
            out[(lid, pid)] = out.get((lid, pid), 0) + q
    return out


def _check_undo(db: Session, snap: dict) -> None:
    """Recusa o desfazer quando o saldo mudou depois da ação ou um produto da foto não existe mais."""
    from models import Product

    if _stock_now(db, snap) != snap["stock_after"]:
        raise ValueError(_("O saldo destas estantes mudou depois da ação ({v}): desfazer duplicaria ou apagaria saldo. "
                           "Nada foi alterado.", v=", ".join(f"{a}-{bay}" for _b, _w, a, bay in snap["bays"][:5])))
    pids = sorted({r["product_id"] for r in snap["stock"] + snap["contents"]})
    for k in range(0, len(pids), 900):
        ch = pids[k:k + 900]
        if len(set(db.scalars(select(Product.id).where(Product.id.in_(ch))))) != len(ch):
            raise ValueError(_("Um produto que estava nestas estantes foi excluído depois da ação: não dá para desfazer. "
                               "Nada foi alterado."))


def _push(db: Session, label: str, snap: dict) -> None:
    db.flush()
    snap["stock_after"] = _stock_now(db, snap)
    with _LOCK:
        st = _UNDO.setdefault(_user_key(), [])
        st.append({"label": label, "snap": snap})
        del st[:-UNDO_MAX]


def undo_info() -> dict:
    with _LOCK:
        st = _UNDO.get(_user_key()) or []
        return {"n": len(st), "label": st[-1]["label"] if st else ""}


def undo(db: Session) -> tuple[str, str]:
    with _LOCK:
        st = _UNDO.get(_user_key()) or []
        item = st.pop() if st else None
    if item is None:
        return _("Nada para desfazer."), "warning"
    try:
        _check_undo(db, item["snap"])
        restore(db, item["snap"])
    except ValueError as exc:
        db.rollback()
        return str(exc), "danger"
    db.commit()
    return _("Desfeito: {label}.", label=item["label"]), "secondary"


def _finish(db: Session, keys: set, msg: str) -> tuple[str, str]:
    """As regras de depois de mexer nas bins: excedente sobe, estrutura acompanha a bin mais alta, avisos."""
    from models import BinType
    from services.level_service import (bay_levels, capacity_warnings, fit_structure, spill_message, spill_overflow,
                                        structure_message)

    codes = dict(db.execute(select(BinType.id, BinType.code)).all())
    bays = {k[:4] for k in keys}
    spilled = spill_message(db, spill_overflow(db, bays)) if bays else ""
    if spilled:
        msg += " " + spilled
        for bk in bays:
            keys |= {lv["key"] for lv in bay_levels(db, *bk)}
    adj = structure_message(fit_structure(db, keys)) if keys else ""
    if adj:
        msg += " " + adj
    warns = capacity_warnings(db, keys, codes) if keys else []
    if warns:
        return msg + _(" ATENÇÃO: ") + " ".join(warns), "warning"
    return msg, "success"


def _keys_of(db: Session, loc) -> set:
    """Níveis do endereço: o próprio e os níveis extras onde ele tem bins."""
    from models import LocationBin, ShelfLevel
    from services.level_service import level_key_of

    keys = set()
    own = level_key_of(loc)
    if own:
        keys.add(own)
    ids = {lb.shelf_level_id for lb in db.scalars(select(LocationBin).where(LocationBin.location_id == loc.id))
           if lb.shelf_level_id}
    if ids:
        for sl in db.scalars(select(ShelfLevel).where(ShelfLevel.id.in_(ids))):
            keys.add((sl.branch_id, sl.warehouse_id, sl.aisle, sl.bay, sl.level))
    return keys


def _level_id(db: Session, loc, code: str) -> tuple[Optional[int], str]:
    """Nível `code` da estante do endereço: (None, "") = o nível do próprio endereço; (id, "") = outro nível da
    estante; (None, erro) se não existir."""
    from models import ShelfLevel
    from services.app_settings import canon

    code = (code or "").strip()
    if not code or (loc.level and canon(code) == canon(loc.level) and not loc.is_generic):
        return None, ""
    b, w, a, bay = bay_of(loc)
    for sl in db.scalars(_bay_filter(ShelfLevel, b, w, a, bay)):
        if canon(sl.level) == canon(code):
            return sl.id, ""
    return None, _("O nível {code} não existe na estante {aisle}-{bay}.", code=code, aisle=a, bay=bay)


def _rows(db: Session, loc_id: int) -> list[list]:
    from models import LocationBin

    return [[lb.bin_type_id, lb.quantity, lb.shelf_level_id]
            for lb in db.scalars(select(LocationBin).where(LocationBin.location_id == loc_id).order_by(LocationBin.id))]


def _add(rows: list[list], t: int, sl_id, n: int) -> int:
    """Soma n bins (negativo tira) na linha (tipo, nível); devolve quanto realmente mudou."""
    for r in rows:
        if r[0] == t and r[2] == sl_id:
            new = max(0, r[1] + n)
            done = new - r[1]
            r[1] = new
            return done
    if n > 0:
        rows.append([t, n, sl_id])
        return n
    return 0


def _set_bins(db: Session, loc, rows) -> None:
    from services.bin_service import set_location_bins
    from services.stock_service import refresh_occupancy

    set_location_bins(db, loc.id, [tuple(r) for r in rows if r[1] > 0])
    refresh_occupancy(db, [loc.id])


def _loc(db: Session, loc_id) -> Optional[object]:
    from models import StorageLocation

    try:
        return db.get(StorageLocation, int(loc_id))
    except (TypeError, ValueError):
        return None


def _climate_warn(db: Session, res: tuple[str, str], loc, ids: list) -> tuple[str, str]:
    """Depois de gravar: se algum item desses endereços ficou fora da faixa de armazenagem (cercas da planta), avisa."""
    try:
        from services.climate import warn_moved

        w = warn_moved(db, loc.branch_id, loc.warehouse_id, ids)
    except Exception:  # noqa: BLE001 — o aviso é auxiliar: a mudança já foi gravada
        w = ""
    if not w:
        return res
    return res[0] + " " + w, ("warning" if res[1] in ("success", "info") else res[1])


def adjust_bins(db: Session, loc_id, type_id, level: str, delta: int) -> tuple[str, str]:
    """+n / −n bins de um tipo num nível do endereço (o próprio ou outro nível da estante)."""
    from models import BinType

    loc = _loc(db, loc_id)
    if loc is None:
        return _("Endereço não encontrado."), "danger"
    bt = db.get(BinType, int(type_id or 0))
    if bt is None:
        return _("Tipo de bin não encontrado."), "danger"
    sl_id, err = _level_id(db, loc, level)
    if err:
        return err, "danger"
    snap = snapshot(db, {bay_of(loc)})
    keys = _keys_of(db, loc)
    rows = _rows(db, loc.id)
    done = _add(rows, bt.id, sl_id, int(delta))
    if not done:
        db.rollback()
        return _("Nada mudou."), "info"
    if err := problem(db, loc.address, rows, loc.id) if done > 0 else None:
        db.rollback()
        return err, "danger"
    _set_bins(db, loc, rows)
    keys |= _keys_of(db, loc)
    lbl = (_("{n} bin(s) {code} a mais em {address}", n=done, code=bt.code, address=loc.address) if done > 0 else
           _("{n} bin(s) {code} a menos em {address}", n=-done, code=bt.code, address=loc.address))
    res = _finish(db, keys, lbl + ".")
    _push(db, lbl, snap)
    db.commit()
    return _climate_warn(db, res, loc, [loc.id])


def move_bins(db: Session, loc_id, type_id, from_level: str, to_loc_id, to_level: str, qty: int) -> tuple[str, str]:
    """Leva `qty` bins de um tipo de um nível do endereço para outro nível (do mesmo endereço) ou para outro
    endereço (no nível dele ou em outro nível da estante dele). As bins mudam de nível ou de dono; o conteúdo das
    bins e a ocupação são recalculados."""
    from models import BinType

    src = _loc(db, loc_id)
    dst = _loc(db, to_loc_id) if to_loc_id not in (None, "") else src
    if src is None or dst is None:
        return _("Endereço não encontrado."), "danger"
    bt = db.get(BinType, int(type_id or 0))
    if bt is None:
        return _("Tipo de bin não encontrado."), "danger"
    qty = int(qty or 0)
    if qty <= 0:
        return _("Quantidade inválida."), "danger"
    s_sl, err = _level_id(db, src, from_level)
    if err:
        return err, "danger"
    d_sl, err = _level_id(db, dst, to_level)
    if err:
        return err, "danger"
    if dst.id == src.id and s_sl == d_sl:
        return _("Nada mudou."), "info"

    def at_dest() -> int:  # bins do tipo do endereço de destino no nível de destino
        return next((r[1] for r in _rows(db, dst.id) if r[0] == bt.id and r[2] == d_sl), 0)
    before_dest = at_dest()
    snap = snapshot(db, {bay_of(src), bay_of(dst)})
    keys = _keys_of(db, src) | _keys_of(db, dst)
    rows = _rows(db, src.id)
    have = next((r[1] for r in rows if r[0] == bt.id and r[2] == s_sl), 0)
    if have < qty:
        db.rollback()
        return _("O endereço {address} não tem {n} bin(s) {code} nesse nível.", address=src.address, n=qty, code=bt.code), "danger"
    _add(rows, bt.id, s_sl, -qty)
    if dst.id == src.id:
        _add(rows, bt.id, d_sl, qty)
        _set_bins(db, src, rows)
        where = to_level or dst.level
        lbl = _("{n} bin(s) {code} de {address} para o nível {level}", n=qty, code=bt.code, address=src.address, level=where)
    else:
        drows = _rows(db, dst.id)
        _add(drows, bt.id, d_sl, qty)
        if err := problem(db, dst.address, drows, dst.id):
            db.rollback()
            return err, "danger"
        _set_bins(db, src, rows)
        _set_bins(db, dst, drows)
        lbl = _("{n} bin(s) {code} de {src} para {dst}", n=qty, code=bt.code, src=src.address, dst=dst.address)
    keys |= _keys_of(db, src) | _keys_of(db, dst)
    res = _finish(db, keys, lbl + ".")
    if at_dest() < before_dest + qty:  # a regra do excedente tirou as bins do destino: o nível não comporta
        db.rollback()
        where = _("o nível {l}", l=to_level or dst.level) if dst.id == src.id else dst.address
        return _("Não foi possível levar {n} bin(s) {code} para {w}: não cabe(m) (capacidade do nível cheia). "
                 "Nada foi alterado.", n=qty, code=bt.code, w=where), "danger"
    _push(db, lbl, snap)
    db.commit()
    return _climate_warn(db, res, src, [src.id, dst.id])


def _unaddress(db: Session, loc) -> tuple[list[int], int]:
    """Leva o saldo do endereço para Saldos sem endereço (antes de excluí-lo). Retorna (ids criados, nº de SKUs)."""
    from models import StockItem, UnaddressedStock

    ids = []
    for si in db.scalars(select(StockItem).where(StockItem.location_id == loc.id, StockItem.quantity > 0)):
        u = UnaddressedStock(branch_id=loc.branch_id, warehouse_id=loc.warehouse_id, product_id=si.product_id,
                             quantity=si.quantity, former_address=loc.address,
                             note=_("endereço excluído no mapa do estoque"))
        db.add(u)
        db.flush()
        ids.append(u.id)
    return ids, len(ids)


def delete_location(db: Session, loc_id, keep_items: bool = False) -> tuple[str, str]:
    """Exclui o endereço. Ocupado (saldo ou produto com ele como endereço padrão): pede confirmação; confirmado, o
    saldo vai para Saldos sem endereço (com o código antigo) e os produtos ficam sem endereço padrão."""
    from models import StorageLocation
    from services.stock_service import location_has_items

    loc = _loc(db, loc_id)
    if loc is None:
        return _("Endereço não encontrado."), "danger"
    busy = loc.is_occupied or location_has_items(db, loc.id)
    if busy and not keep_items:
        return _("O endereço {address} tem saldo ou é o endereço padrão de algum produto. Excluir mesmo assim? O saldo "
                 "vai para Saldos sem endereço (Pendências de cadastro) e os produtos ficam sem endereço padrão.",
                 address=loc.address), "confirm"
    snap = snapshot(db, {bay_of(loc)})
    address = loc.address
    pend, n = _unaddress(db, loc) if busy else ([], 0)
    snap["pending_ids"] = pend
    db.execute(delete(StorageLocation).where(StorageLocation.id == loc.id))
    lbl = _("endereço {address} excluído", address=address)
    _push(db, lbl, snap)
    db.commit()
    msg = _("Endereço {address} excluído.", address=address)
    if n:
        msg += " " + _("{n} SKU(s) com saldo ficaram em Saldos sem endereço.", n=n)
    return msg, ("warning" if n else "success")


SEG_KEYS = ("aisle", "bay", "level", "position", "compartment")


def rename_location(db: Session, loc_id, fields: dict, confirm_stock: bool = False) -> tuple[str, str]:
    """Muda o código do endereço (corredor, estante, nível, posição, compartimento), com as regras do cadastro:
    hierarquia (um segmento só com o anterior preenchido), até 20 caracteres e sem conflito com outro endereço; com
    saldo, só com `confirm_stock` (o saldo continua no endereço). O endereço continua o mesmo registro (bins, conteúdo e política de estoque vão junto). Mudou de
    estante: as bins que ele tinha em outros níveis da estante antiga voltam para o nível dele."""
    from sqlalchemy import exists

    from models import LocationBin, StockItem
    from services.addressing import build_address, check_location_conflict, normalize_code

    loc = _loc(db, loc_id)
    if loc is None:
        return _("Endereço não encontrado."), "danger"
    new = {k: normalize_code((fields or {}).get(k, getattr(loc, k) or "")) for k in SEG_KEYS}
    if not new["aisle"]:
        return _("Corredor é obrigatório."), "danger"
    names = {"aisle": _("Corredor"), "bay": _("Estante"), "level": _("Nível"), "position": _("Posição"),
             "compartment": _("Compartimento")}
    for prev, cur in zip(SEG_KEYS, SEG_KEYS[1:]):
        if new[cur] and not new[prev]:
            return _("{cur} exige {prev} preenchido (hierarquia estrita).", cur=names[cur], prev=names[prev]), "danger"
    if any(len(v) > 20 for v in new.values()):
        return _("Máximo de 20 caracteres por segmento."), "danger"
    if all(new[k] == (getattr(loc, k) or "") for k in SEG_KEYS):
        return _("Nada mudou."), "info"
    if not confirm_stock and db.scalar(select(exists().where(StockItem.location_id == loc.id, StockItem.quantity > 0))):
        return _("O endereço {address} tem saldo. Mudar o código mesmo assim? Só o código muda: o saldo, as bins e o "
                 "conteúdo continuam neste endereço (confira se a etiqueta física e outros sistemas acompanham).",
                 address=loc.address), "confirm"
    conflict = check_location_conflict(db, loc.branch_id, loc.warehouse_id, tuple(new[k] for k in SEG_KEYS),
                                       exclude_id=loc.id)
    if conflict:
        return conflict, "danger"
    old_bay, old_addr = bay_of(loc), loc.address
    new_bay = (loc.branch_id, loc.warehouse_id, new["aisle"], new["bay"])
    snap = snapshot(db, {old_bay, new_bay})
    keys = _keys_of(db, loc)
    back = 0
    if new_bay != old_bay:  # bins em outros níveis da estante antiga: voltam para o nível do endereço
        rows = list(db.scalars(select(LocationBin).where(LocationBin.location_id == loc.id)))
        own = {lb.bin_type_id: lb for lb in rows if lb.shelf_level_id is None}
        for lb in rows:
            if lb.shelf_level_id is None:
                continue
            back += lb.quantity
            if lb.bin_type_id in own:  # o tipo já existe no nível do endereço: soma (uma linha por tipo e nível)
                own[lb.bin_type_id].quantity += lb.quantity
                db.delete(lb)
            else:
                lb.shelf_level_id = None
                own[lb.bin_type_id] = lb
    for k in SEG_KEYS:
        setattr(loc, k, new[k])
    loc.address = build_address(*(new[k] for k in SEG_KEYS))
    db.flush()
    if back:  # juntou linhas do mesmo tipo no próprio nível: regrava as bins
        _set_bins(db, loc, _rows(db, loc.id))
    keys |= _keys_of(db, loc)
    lbl = _("endereço {old} renomeado para {new}", old=old_addr, new=loc.address)
    msg = _("Endereço {old} agora é {new}.", old=old_addr, new=loc.address)
    if back:
        msg += " " + _("{n} bin(s) que estavam em outros níveis da estante antiga voltaram para o nível do endereço.", n=back)
    res = _finish(db, keys, msg)
    _push(db, lbl, snap)
    db.commit()
    return res


def update_level(db: Session, sl_id, caps: dict, height, notes: Optional[str],
                 direct: Optional[bool] = None) -> tuple[str, str]:
    """Capacidade por tipo (limite manual; vazio/0 = sem limite manual), vão, observação e "direto na estrutura" de um
    nível (`direct` None = fica como está)."""
    from decimal import Decimal

    from models import BinType, ShelfLevel
    from services.level_service import set_manual
    from services.structure_service import recalc_capacities

    sl = db.get(ShelfLevel, int(sl_id or 0))
    if sl is None:
        return _("Nível não encontrado."), "danger"
    bay = (sl.branch_id, sl.warehouse_id, sl.aisle, sl.bay)
    snap = snapshot(db, {bay})
    for t, v in (caps or {}).items():
        if db.get(BinType, int(t)) is None:
            continue
        val = int(v) if v not in (None, "") else 0
        if val < 0 or val > 100_000:
            db.rollback()
            return _("Capacidade inválida: {v}", v=v), "danger"
        set_manual(db, sl.id, int(t), val or None)
    if height not in (None, "__keep__"):
        h = Decimal(str(height)) if height != "" else None
        if h is not None and (h <= 0 or h > 5000):
            db.rollback()
            return _("Altura fora do intervalo (0–5000 cm): {v}", v=height), "danger"
        sl.height_cm = h
    if notes is not None:
        sl.notes = str(notes).strip()[:200]
    if direct is not None:
        from services.direct_store import guests_of

        if not direct and (guests := guests_of(db, sl)):
            db.rollback()
            return _("O nível {code} guarda itens de outros endereços ({v}). Tire o nível desses endereços antes.",
                     code=sl.code, v=", ".join(guests)), "danger"
        sl.direct = bool(direct)
    db.flush()
    recalc_capacities(db, [bay])
    lbl = _("nível {code} alterado", code=sl.code)
    res = _finish(db, {(sl.branch_id, sl.warehouse_id, sl.aisle, sl.bay, sl.level)}, _("Nível {code} salvo.", code=sl.code))
    _push(db, lbl, snap)
    db.commit()
    return res


def delete_level(db: Session, sl_id) -> tuple[str, str]:
    from sqlalchemy import func

    from models import LocationBin, ShelfLevel, StorageLocation
    from services.structure_service import recalc_capacities

    sl = db.get(ShelfLevel, int(sl_id or 0))
    if sl is None:
        return _("Nível não encontrado."), "danger"
    n_bins = db.scalar(select(func.count()).select_from(LocationBin).where(LocationBin.shelf_level_id == sl.id))
    if n_bins:
        return _("O nível {code} guarda bins de outros endereços ({n_bins} linha(s)). Mova-as antes de excluir.",
                 code=sl.code, n_bins=n_bins), "danger"
    from services.direct_store import guests_of

    if guests := guests_of(db, sl):
        return _("O nível {code} guarda itens de outros endereços ({v}). Tire o nível desses endereços antes.",
                 code=sl.code, v=", ".join(guests)), "danger"
    bay = (sl.branch_id, sl.warehouse_id, sl.aisle, sl.bay)
    n_locs = db.scalar(select(func.count()).select_from(StorageLocation).where(
        StorageLocation.branch_id == sl.branch_id, StorageLocation.aisle == sl.aisle, StorageLocation.bay == sl.bay,
        StorageLocation.level == sl.level,
        StorageLocation.warehouse_id.is_(None) if sl.warehouse_id is None else StorageLocation.warehouse_id == sl.warehouse_id))
    snap = snapshot(db, {bay})
    code = sl.code
    db.delete(sl)
    db.flush()
    if n_locs:
        recalc_capacities(db, [bay])
    _push(db, _("nível {code} excluído", code=code), snap)
    db.commit()
    if n_locs:
        return _("Capacidades do nível {code} removidas (o nível continua existindo pelos seus endereços).", code=code), "success"
    return _("Nível {code} excluído.", code=code), "success"


def _new_address_in(db: Session, bk: tuple, code: str) -> tuple[Optional[object], str]:
    """Cria o endereço de um nível da estante que ainda não tem nenhum: a posição segue a dos outros níveis (a primeira
    deles; sem posição se os outros não têm; "01" se a estante não tem outro nível com endereço). (endereço, erro)."""
    from models import LocationBin, ShelfLevel, StorageLocation
    from services.addressing import build_address, check_location_conflict
    from services.app_settings import canon
    from services.layout_service import natural_key
    from services.level_service import bay_levels

    b, w, a, bay = bk
    code = next((lv["level"] for lv in bay_levels(db, b, w, a, bay) if canon(lv["level"]) == canon(code)), None)
    if code is None:
        return None, _("O nível não existe na estante {aisle}-{bay}.", aisle=a, bay=bay)
    locs = [x for x in db.scalars(_bay_filter(StorageLocation, b, w, a, bay)) if x.level and not x.is_generic]
    if any(canon(x.level) == canon(code) for x in locs):
        return None, _("O nível {code} já tem endereço: escolha um deles.", code=code)
    sl = next((x for x in db.scalars(_bay_filter(ShelfLevel, b, w, a, bay)) if canon(x.level) == canon(code)), None)
    if sl is not None and db.scalar(select(LocationBin.id).where(LocationBin.shelf_level_id == sl.id).limit(1)):
        return None, _("O nível {code} guarda bins de outros endereços: não dá para criar um endereço nele por aqui.", code=code)
    pos = min((x.position or "" for x in locs), key=natural_key) if locs else "01"
    parts = (a, bay, code, pos, "")
    conflict = check_location_conflict(db, b, w, parts)
    if conflict:
        return None, conflict
    loc = StorageLocation(branch_id=b, warehouse_id=w, aisle=a, bay=bay, level=code, position=pos, compartment="",
                          address=build_address(*parts))
    db.add(loc)
    db.flush()
    return loc, ""


def add_product(db: Session, bk: tuple, sku: str, items, confirm_range: bool = False) -> tuple[str, str]:
    """Lança saldo de um produto em um ou mais níveis da estante. `items` = [{"location_id" ou "level", "qty"}]: com
    `level`, o nível ainda não tem endereço e ele é criado. A quantidade soma ao saldo que o produto já tem no endereço.
    Fora da faixa de armazenagem: pede confirmação. Ou grava tudo, ou nada."""
    from decimal import Decimal

    from models import LocationBin, Product, ShelfLevel, StockItem, StockPolicy
    from services.addressing import normalize_code
    from services.app_settings import canon
    from services.bin_content_service import refresh_contents
    from services.climate import range_problems, range_warning
    from services.file_reader import parse_decimal
    from services.stock_move import _num
    from services.stock_service import refresh_occupancy, sync_default_locations

    code = normalize_code(sku or "")
    prod = db.scalar(select(Product).where(Product.sku == code)) if code else None
    if prod is None:
        return _("SKU não encontrado."), "danger"
    rows = []
    for it in items if isinstance(items, list) else []:
        try:
            q = parse_decimal(it.get("qty"))
        except (ValueError, AttributeError):
            q = None
        if q is None or not 0 < q < Decimal(10) ** 12:
            return _("Quantidade inválida: informe um número maior que zero."), "danger"
        rows.append((it.get("location_id"), str(it.get("level") or ""), q))
    if not rows:
        return _("Informe a quantidade em pelo menos um nível."), "danger"
    snap = snapshot(db, {bk})
    pol = db.scalar(select(StockPolicy).where(StockPolicy.product_id == prod.id, StockPolicy.branch_id == bk[0]))
    snap["product_policies"] = [[prod.id, bk[0], pol is not None, pol.default_location_id if pol else None]]
    snap["new_locs"] = []
    qty: dict[int, Decimal] = {}
    locs = {}
    for lid, level, q in rows:
        if lid not in (None, ""):
            loc = _loc(db, lid)
            err = "" if loc is not None and bay_of(loc) == bk else _("Endereço não encontrado.")
        else:
            loc, err = _new_address_in(db, bk, level)
            if loc is not None:
                snap["new_locs"].append(loc.id)
        if err:
            db.rollback()
            return err, "danger"
        locs[loc.id] = loc
        qty[loc.id] = qty.get(loc.id, Decimal(0)) + q
    out = {lid: why for lid in locs if (why := range_problems(db, prod.id, lid))}
    warns = [range_warning(prod.sku, locs[lid].address, why) for lid, why in out.items()]
    if warns and not confirm_range:
        db.rollback()
        return " ".join(warns) + " " + _("Adicionar mesmo assim?"), "confirm"
    summed = []
    for lid, q in qty.items():
        si = db.scalar(select(StockItem).where(StockItem.product_id == prod.id, StockItem.location_id == lid))
        if si is None:
            db.add(StockItem(product_id=prod.id, location_id=lid, quantity=q))
        else:
            if si.quantity > 0:
                summed.append(_("{address} ficou com {q}", address=locs[lid].address, q=_num(si.quantity + q)))
            si.quantity = si.quantity + q
    db.flush()
    refresh_occupancy(db, list(qty))
    sync_default_locations(db, [prod.id])
    refresh_contents(db, list(qty))
    # acondicionamento do produto e nível sem bin
    direct = {canon(sl.level) for sl in db.scalars(_bay_filter(ShelfLevel, *bk)) if sl.direct}
    binned = set(db.scalars(select(LocationBin.location_id).where(LocationBin.location_id.in_(list(qty)))))
    on_direct = [x.address for x in locs.values() if canon(x.level or "") in direct]
    off = [x for x in locs.values() if canon(x.level or "") not in direct]
    if prod.handling == "bin" and on_direct:
        warns.append(_("Atenção: {sku} exige bin e {v} é direto na estrutura.", sku=prod.sku, v=", ".join(on_direct)))
    if prod.handling == "direct" and off:
        warns.append(_("Atenção: {sku} é só direto na estrutura e o nível de {v} não está marcado assim.", sku=prod.sku,
                       v=", ".join(x.address for x in off)))
    elif any(x.id not in binned for x in off):
        warns.append(_("Atenção: {v} não tem bin, e o nível não está marcado como direto na estrutura.",
                       v=", ".join(x.address for x in off if x.id not in binned)))
    where = ", ".join(f"{locs[lid].address} ({_num(q)})" for lid, q in qty.items())
    msg = _("{sku} adicionado em {v}.", sku=prod.sku, v=where)
    if snap["new_locs"]:
        msg += " " + _("Endereço(s) criado(s): {v}.", v=", ".join(locs[i].address for i in snap["new_locs"]))
    if summed:
        msg += " " + _("Somado ao saldo que já havia: {v}.", v="; ".join(summed))
    _push(db, _("{sku} adicionado em {n} endereço(s)", sku=prod.sku, n=len(qty)), snap)
    db.commit()
    return " ".join([msg, *warns]), ("warning" if warns else "success")


def _bay_drawn_levels(db: Session, bk: tuple) -> list[dict]:
    """Os níveis da estante como o mapa os mostra, de baixo para cima: inclui os do modelo ainda sem cadastro."""
    from services.app_settings import canon
    from services.layout_service import load_layout

    b, w, a, bay = bk
    for ai in load_layout(db, b, w, a).get("aisles") or []:
        for n in ai.get("children") or []:
            if canon(ai["code"]) == canon(a) and canon(n["code"]) == canon(bay):
                return [{"code": c["code"], **c["lvl"]} for c in n.get("children") or [] if c.get("lvl")]
    return []


def _direct_at(db: Session, loc):
    """O nível (services/direct_store.DLevel) do endereço direto na estrutura, ou None."""
    from services.direct_store import direct_spaces

    return direct_spaces(db, [loc.id]).get(loc.id) if loc is not None else None


def direct_levels_info(db: Session, loc_id) -> Optional[dict]:
    """Os níveis que um endereço direto na estrutura ocupa, quanto do saldo fica em cada um, quanto cabe (com um só SKU) e
    o que não cabe em nenhum; e os outros níveis da estante que ele pode passar a ocupar. None = não é direto, ou a
    estante não tem modelo de estrutura."""
    from models import LocationBin, Product, ShelfLevel, StockItem, StorageLocation
    from routers.packing import Arranger
    from services.app_settings import arr_options, canon
    from services.direct_store import fit_units, spread

    loc = _loc(db, loc_id)
    lv = _direct_at(db, loc)
    if lv is None or db.scalar(select(LocationBin.id).where(LocationBin.location_id == loc.id).limit(1)):
        return None
    bk = bay_of(loc)
    items = [(p, q) for p, q in db.execute(select(Product, StockItem.quantity).join(StockItem, StockItem.product_id == Product.id)
                                           .where(StockItem.location_id == loc.id, StockItem.quantity > 0))]
    arr = Arranger(db, *arr_options()[:2])
    parts, rest = spread(arr, lv, loc.id, items, loc.branch_id)
    one = items[0][0] if len(items) == 1 else None
    used = [{"code": x.key[4], "id": x.sl_id, "own": k == 0, "items": [{"sku": p.sku, "qty": float(q)} for p, q in its],
             "cap": fit_units(arr, x, one, limit, loc.branch_id) if one is not None else None}
            for k, (x, limit, its, _u) in enumerate(parts)]
    taken = {canon(u["code"]) for u in used}
    lvls = {canon(x.level): x for x in db.scalars(_bay_filter(ShelfLevel, *bk))}
    has_locs = {canon(x.level) for x in db.scalars(_bay_filter(StorageLocation, *bk)) if x.level and not x.is_generic}
    drawn = _bay_drawn_levels(db, bk)
    free = []
    for d in drawn:
        c = canon(d["code"])
        sl = lvls.get(c)
        if c in taken or any(not e.get("direct") for e in d["extra"]):
            continue  # já ocupa, ou guarda bins de outros endereços
        free.append({"code": d["code"], "ok": bool(sl is not None and sl.direct) or c not in has_locs})
    order = [canon(d["code"]) for d in drawn]
    top = max((order.index(c) for c in taken if c in order), default=-1)
    up = next((f["code"] for f in free if f["ok"] and order.index(canon(f["code"])) > top), None)
    return {"used": used, "free": free, "next": up or next((f["code"] for f in reversed(free) if f["ok"]), None),
            "total": sum(float(q) for _p, q in items), "over": [{"sku": p.sku, "qty": float(q)} for p, q in rest],
            "known": all(u is not None for _x, _l, _i, u in parts)}


def set_direct_level(db: Session, loc_id, level: str, on: bool = True) -> tuple[str, str]:
    """O endereço direto na estrutura passa a ocupar também outro nível da estante (`on`) ou deixa de ocupá-lo: o endereço
    e o saldo não mudam, só o espaço. Nível sem endereços: passa a ser direto, como o do endereço (e é criado, se só
    existe no modelo de estrutura)."""
    from models import LocationBin, ShelfLevel, StorageLocation
    from services.app_settings import canon

    loc = _loc(db, loc_id)
    if loc is None:
        return _("Endereço não encontrado."), "danger"
    if _direct_at(db, loc) is None:
        return _("O endereço {address} não está num nível direto na estrutura com modelo de estrutura.", address=loc.address), "danger"
    bk = bay_of(loc)
    lvls = {canon(x.level): x for x in db.scalars(_bay_filter(ShelfLevel, *bk))}
    own, code = lvls[canon(loc.level)], canon(str(level or ""))
    sl = lvls.get(code)
    have = list(loc.direct_levels or [])
    snap = snapshot(db, {bk})
    notes = []
    if not on:
        if sl is None or sl.id not in have:
            return _("Nada mudou."), "info"
        loc.direct_levels = [i for i in have if i != sl.id] or None
        lbl = _("{address} deixou de ocupar o nível {level}", address=loc.address, level=sl.level)
    else:
        if db.scalar(select(LocationBin.id).where(LocationBin.location_id == loc.id).limit(1)):
            return _("O endereço {address} tem bins: leve as bins para outro nível.", address=loc.address), "danger"
        drawn = next((d for d in _bay_drawn_levels(db, bk) if canon(d["code"]) == code), None)
        if drawn is None:
            return _("O nível não existe na estante {aisle}-{bay}.", aisle=bk[2], bay=bk[3]), "danger"
        if sl is not None and (sl.id == own.id or sl.id in have):
            return _("Nada mudou."), "info"
        if any(not e.get("direct") for e in drawn["extra"]):
            return _("O nível {code} guarda bins de outros endereços.", code=drawn["code"]), "danger"
        if sl is None or not sl.direct:
            if any(canon(x.level or "") == code and not x.is_generic for x in db.scalars(_bay_filter(StorageLocation, *bk))):
                return _("O nível {code} tem endereços e não é direto na estrutura: marque-o antes, se ele não usa bins.",
                         code=drawn["code"]), "danger"
            if sl is None:
                sl = _create_level(db, bk, drawn["code"])
                notes.append(_("Nível {code} criado.", code=sl.code))
            sl.direct, sl.direct_space = True, own.direct_space
            notes.append(_("O nível {code} passou a ser direto na estrutura.", code=sl.code))
        loc.direct_levels = [*have, sl.id]
        lbl = _("{address} ocupa também o nível {level}", address=loc.address, level=sl.level)
    loc.arranged_sig = None  # o arranjo conferido era com os outros níveis
    db.flush()
    inf = direct_levels_info(db, loc.id) or {"over": []}
    if inf["over"]:
        notes.append(_("Ainda não cabe: {v}.", v=", ".join(f"{o['sku']} ({o['qty']:g})" for o in inf["over"])))
    _push(db, lbl, snap)
    db.commit()
    return " ".join([lbl + ".", *notes]), ("warning" if inf["over"] else "success")


BATCH_ACTIONS = ("add", "remove", "set", "clear", "delete")


def batch(db: Session, ids: list, action: str, type_id=None, qty: int = 1, keep_items: bool = False) -> tuple[str, str]:
    """Ação em vários endereços: + bins de um tipo, − bins de um tipo, deixar só N bins do tipo, tirar todas as bins
    ou excluir os endereços (com ocupados, pede confirmação; confirmado, o saldo vai para Saldos sem endereço)."""
    from models import BinType, StorageLocation
    from services.bin_service import bulk_assign
    from services.stock_service import location_has_items, refresh_occupancy

    if action not in BATCH_ACTIONS:
        return _("Ação inválida."), "danger"
    locs = [x for x in (_loc(db, i) for i in ids or []) if x is not None]
    if not locs:
        return _("Nenhum endereço selecionado."), "warning"
    bt = db.get(BinType, int(type_id)) if type_id not in (None, "") else None
    if action in ("add", "remove", "set") and bt is None:
        return _("Escolha o tipo de bin."), "danger"
    qty = int(qty or 0)
    snap = snapshot(db, {bay_of(x) for x in locs})
    keys: set = set()
    for x in locs:
        keys |= _keys_of(db, x)
    n = len(locs)
    if action == "delete":
        busy = [x.address for x in locs if x.is_occupied or location_has_items(db, x.id)]
        if busy and not keep_items:
            return _("{n} dos endereços têm saldo ou são endereço padrão de produtos ({list}). Excluir todos mesmo assim? "
                     "O saldo vai para Saldos sem endereço (Pendências de cadastro).", n=len(busy),
                     list=", ".join(busy[:10]) + ("…" if len(busy) > 10 else "")), "confirm"
        n_pend = 0
        for x in locs:
            if x.address in busy:
                pend, k = _unaddress(db, x)
                snap["pending_ids"] += pend
                n_pend += k
            db.execute(delete(StorageLocation).where(StorageLocation.id == x.id))
        lbl = _("{n} endereço(s) excluído(s)", n=len(locs))
        msg = lbl + "."
        if n_pend:
            msg += " " + _("{n} saldo(s) ficaram em Saldos sem endereço.", n=n_pend)
        _push(db, lbl, snap)
        db.commit()
        return msg, ("warning" if n_pend else "success")
    if action == "remove":  # tira até qty bins do tipo de cada endereço (no nível do próprio endereço)
        done = 0
        for x in locs:
            rows = _rows(db, x.id)
            d = -_add(rows, bt.id, None, -max(1, qty))
            if d:
                done += d
                _set_bins(db, x, rows)
        lbl = _("{d} bin(s) {code} a menos em {n} endereço(s)", d=done, code=bt.code, n=n)
    else:
        try:
            bulk_assign(db, [x.id for x in locs], {"add": "add", "set": "replace", "clear": "clear"}[action],
                        bt.id if bt else None, max(1, qty))
        except ValueError as exc:
            db.rollback()
            return str(exc), "danger"
        db.flush()
        from services.bin_content_service import refresh_contents

        refresh_contents(db, [x.id for x in locs])
        refresh_occupancy(db, [x.id for x in locs])
        lbl = {"add": _("{q} bin(s) {code} a mais em {n} endereço(s)", q=max(1, qty), code=bt.code if bt else "", n=n),
               "set": _("{n} endereço(s) só com {q} bin(s) {code}", n=n, q=max(1, qty), code=bt.code if bt else ""),
               "clear": _("bins tiradas de {n} endereço(s)", n=n)}[action]
    for x in locs:
        keys |= _keys_of(db, x)
    res = _finish(db, keys, lbl + ".")
    _push(db, lbl, snap)
    db.commit()
    return res


# --------------------------------------------------------------------------- #
# Estantes: modelo de estrutura, travas e níveis (as mesmas operações de Capacidade dos níveis)
# --------------------------------------------------------------------------- #
def parse_bays(db: Session, branch_id, warehouse_id, bays) -> list[tuple]:
    """[(filial, armazém, corredor, estante)] a partir de [[corredor, estante], …] do mapa (só as que existem)."""
    from models import ShelfLevel, StorageLocation
    from services.app_settings import canon

    try:
        b = int(branch_id)
    except (TypeError, ValueError):
        return []
    w = None if warehouse_id in (None, "", "none", "null") else int(warehouse_id)
    out = []
    for item in bays or []:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            continue
        a, bay = (str(x or "").strip() for x in item)
        if not a or not bay:
            continue
        found = None
        for model in (StorageLocation, ShelfLevel):  # o código como está gravado (maiúsculas, zeros)
            for code in db.scalars(select(model.bay).distinct().where(
                    model.branch_id == b, model.aisle == a,
                    model.warehouse_id.is_(None) if w is None else model.warehouse_id == w)):
                if canon(code) == canon(bay):
                    found = (b, w, a, code)
                    break
            if found:
                break
        if found and found not in out:
            out.append(found)
    return out


def _bay_label(bays: list[tuple]) -> str:
    names = [f"{a}-{bay}" for _b, _w, a, bay in bays]
    return ", ".join(names[:6]) + ("…" if len(names) > 6 else "")


def bay_info(db: Session, bk: tuple) -> dict:
    """Para o painel da estante: estrutura, folga, 1º nível, travas, níveis e as listas (modelos e motivos)."""
    from models import BayLock, BayStructure, LockReason, StructureType
    from services.layout_service import level_order_key, natural_key
    from services.level_service import bay_levels, get_level

    b, w, a, bay = bk
    link = db.scalar(_bay_filter(BayStructure, b, w, a, bay))
    lk = db.scalar(_bay_filter(BayLock, b, w, a, bay))
    f = lambda v: float(v) if v is not None else None  # noqa: E731
    levels = bay_levels(db, b, w, a, bay)
    return {
        "aisle": a, "bay": bay,
        "structure_id": link.structure_type_id if link else None,
        "first_level": f(link.first_level_cm) if link else None,
        "top_gap": float((link.cap_params or {}).get("top_gap", 5)) if link else 5.0,
        "fixed": bool(lk and lk.fixed_position), "no_recompose": bool(lk and lk.no_recompose),
        "reason_id": lk.reason_id if lk else None,
        "levels": [{"code": lv["level"], "reserved": not lv["has_locations"],
                    "height": f(sl.height_cm) if (sl := get_level(db, lv["key"])) is not None else None}
                   for lv in sorted(levels, key=lambda lv: level_order_key(lv["level"]))],
        "differs": _differs(db, bk, link),
        "structures": [{"id": st.id, "code": st.code, "name": st.name, "levels": st.levels,
                        "level_h": float(st.level_height), "width": float(st.width), "depth": float(st.depth)}
                       for st in sorted(db.scalars(select(StructureType)), key=lambda x: natural_key(x.code))],
        "reasons": [{"id": r.id, "name": r.name} for r in db.scalars(select(LockReason).order_by(LockReason.name))],
    }


def bay_structure(db: Session, bays: list[tuple], structure_id, *, first_level=None, top_gap=None,
                  set_heights: bool = True, create_levels: bool = False, clear_manual: bool = False,
                  confirm_spill: bool = False) -> tuple[str, str]:
    """Aplica o modelo de estrutura às estantes (ou remove, com structure_id "remove"). Se o modelo novo deixa bins
    sem lugar no nível (elas subiriam pela regra do excedente), pergunta antes."""
    from decimal import Decimal, InvalidOperation

    from models import StructureType
    from services.level_service import spill_message, structure_message
    from services.structure_service import apply_structure, remove_structure

    if not bays:
        return _("Nenhuma estante selecionada."), "danger"
    names = _bay_label(bays)
    if structure_id == "remove":
        snap = snapshot(db, set(bays))
        n = remove_structure(db, bays)
        if not n:
            db.rollback()
            return _("As estantes {list} não têm modelo de estrutura.", list=names), "warning"
        lbl = _("modelo de estrutura removido de {list}", list=names)
        _push(db, lbl, snap)
        db.commit()
        return _("Modelo removido de {n} estante(s). Vão e capacidades dos níveis foram mantidos (as capacidades "
                 "passam a ser limites manuais).", n=n), "success"
    st = db.get(StructureType, int(structure_id)) if str(structure_id or "").isdigit() else None
    if st is None:
        return _("Escolha o modelo de estrutura."), "danger"
    try:
        gap = float(Decimal(str(top_gap))) if top_gap not in (None, "") else 5.0
        fl = Decimal(str(first_level)) if first_level not in (None, "", "keep") else None
    except (InvalidOperation, ValueError):
        return _("Número inválido."), "danger"
    if gap < 0 or gap > 500:
        return _("Folga acima da bin inválida."), "danger"
    if fl is not None and (fl < 0 or fl > 5000):
        return _("Altura do 1º nível não pode ser negativa."), "danger"
    snap = snapshot(db, set(bays))
    stats = apply_structure(db, bays, st, create_levels=create_levels, set_heights=set_heights,
                            clear_manual=clear_manual, top_gap_cm=gap,
                            first_level_cm="keep" if first_level == "keep" else fl)
    spill = stats["spill"]
    if spill and not confirm_spill:
        n_bins = sum(m[1] for m in spill)
        db.rollback()
        return _("Com o modelo {code}, {n} bin(s) de {m} endereço(s) não cabem mais no nível delas e sobem para o "
                 "nível de cima ou para um nível dedicado. Aplicar mesmo assim?", code=st.code, n=n_bins,
                 m=len({m[0] for m in spill})), "confirm"
    lbl = _("modelo {code} aplicado em {list}", code=st.code, list=names)
    msg = _("Modelo {code} aplicado a {bays} estante(s) ({levels} níveis", code=st.code, bays=stats["bays"],
            levels=stats["levels"]) + (_(", {n} criados", n=stats["levels_created"]) if stats["levels_created"] else "") + ")."
    level = "success"
    if stats["extra_levels"]:
        msg += " " + _("Atenção: {extra_levels} nível(is) além dos {levels} da estrutura.",
                       extra_levels=stats["extra_levels"], levels=st.levels)
        level = "warning"
    for extra in (structure_message(stats["fit"]), spill_message(db, spill)):
        if extra:
            msg += " " + extra
            level = "warning"
    _push(db, lbl, snap)
    db.commit()
    return msg, level


def bay_locks(db: Session, bays: list[tuple], fixed: bool, no_recompose: bool, reason_id=None) -> tuple[str, str]:
    """Grava exatamente as travas marcadas nas estantes (desmarcado = sem a trava), com o motivo."""
    from models import LockReason
    from services.bay_locks import set_locks

    if not bays:
        return _("Nenhuma estante selecionada."), "danger"
    rid = int(reason_id) if str(reason_id or "").isdigit() else None
    if rid is not None and db.get(LockReason, rid) is None:
        rid = None
    snap = snapshot(db, set(bays))
    n = set_locks(db, bays, bool(fixed), bool(no_recompose), rid)
    if not n:
        db.rollback()
        return _("Nada mudou."), "info"
    names = _bay_label(bays)
    lbl = _("travas de {list}", list=names)
    _push(db, lbl, snap)
    db.commit()
    if not (fixed or no_recompose):
        return _("{n} estante(s) destravada(s).", n=n), "success"
    return _("Travas salvas: {n} estante(s) alterada(s).", n=n), "success"


def _create_level(db: Session, bk: tuple, code: str, height=None, notes: str = ""):
    """Grava um nível novo da estante (sem conferir o código): vão vazio = o do modelo de estrutura naquela posição, ou o
    do nível de baixo."""
    from decimal import Decimal

    from models import BayStructure, StructureType
    from services.layout_service import level_order_key
    from services.level_service import bay_levels, ensure_level, get_level
    from services.structure_service import recalc_capacities, vaos_of

    b, w, a, bay = bk
    levels = sorted(bay_levels(db, b, w, a, bay), key=lambda lv: level_order_key(lv["level"]))
    codes = [lv["level"] for lv in levels]
    if height is None:
        link = db.scalar(_bay_filter(BayStructure, b, w, a, bay))
        st = db.get(StructureType, link.structure_type_id) if link else None
        pos = sorted(codes + [code], key=level_order_key).index(code)
        if st is not None:
            v = vaos_of(link, st)
            height = Decimal(str(v[min(pos, len(v) - 1)]))
        elif levels:
            below = get_level(db, levels[max(0, pos - 1)]["key"])
            height = below.height_cm if below is not None else None
    sl = ensure_level(db, (b, w, a, bay, code))
    sl.height_cm = height
    sl.notes = str(notes or "").strip()[:200]
    db.flush()
    recalc_capacities(db, [bk])
    return sl


def add_level(db: Session, bk: tuple, code: str = "", height=None, notes: str = "") -> tuple[str, str]:
    """Cria um nível reservado (sem endereços) na estante: `code` vazio = o próximo acima do último; o vão vazio =
    o do modelo de estrutura naquela posição (ou o do nível de baixo)."""
    from decimal import Decimal, InvalidOperation

    from services.addressing import normalize_code
    from services.app_settings import canon
    from services.layout_service import level_order_key
    from services.level_service import bay_levels
    from services.structure_service import _level_codes

    b, w, a, bay = bk
    levels = sorted(bay_levels(db, b, w, a, bay), key=lambda lv: level_order_key(lv["level"]))
    codes = [lv["level"] for lv in levels]
    code = normalize_code(code or "")
    if not code:  # o próximo acima: maior número entre os níveis numéricos (níveis como "3A" ficam de fora)
        nums = [int(c) for c in codes if c.isdigit()]
        if codes and not nums:
            return _("Os níveis da estante não são numéricos: informe o código do nível novo."), "danger"
        code = _level_codes([c for c in codes if c.isdigit()], (max(nums) if nums else 0) + 1)[-1]
    if len(code) > 20:
        return _("Códigos com no máximo 20 caracteres."), "danger"
    if any(canon(c) == canon(code) for c in codes):
        return _("O nível {code} já existe na estante {aisle}-{bay}.", code=code, aisle=a, bay=bay), "danger"
    try:
        h = Decimal(str(height)) if height not in (None, "") else None
    except InvalidOperation:
        return _("Número inválido."), "danger"
    if h is not None and (h <= 0 or h > 5000):
        return _("Altura fora do intervalo (0–5000 cm): {v}", v=height), "danger"
    snap = snapshot(db, {bk})
    sl = _create_level(db, bk, code, h, notes)
    h = sl.height_cm
    lbl = _("nível {code} criado", code=sl.code)
    _push(db, lbl, snap)
    db.commit()
    return _("Nível {code} criado (reservado, sem endereços){h}.", code=sl.code,
             h=_(", vão {v} cm", v=f"{float(h):g}") if h is not None else ""), "success"


def _bay_vaos(db: Session, bk: tuple, st) -> list[float]:
    """Vão atual de cada nível da estante, de baixo para cima (nível sem vão gravado: o do modelo naquela posição)."""
    from services.layout_service import level_order_key
    from services.level_service import bay_levels, get_level

    levels = sorted(bay_levels(db, *bk), key=lambda lv: level_order_key(lv["level"]))
    mv = st.vaos() if st is not None else []
    out = []
    for i, lv in enumerate(levels):
        sl = get_level(db, lv["key"])
        if sl is not None and sl.height_cm is not None:
            out.append(float(sl.height_cm))
        elif mv:
            out.append(mv[min(i, len(mv) - 1)])
    return out


def _differs(db: Session, bk: tuple, link) -> bool:
    """A estante saiu do modelo (nº de níveis, vão de algum nível ou altura do 1º nível)?"""
    from models import StructureType
    from services.structure_service import vaos_of

    st = db.get(StructureType, link.structure_type_id) if link else None
    if st is None:
        return False
    mine, model = _bay_vaos(db, bk, st), vaos_of(link, st)
    return (len(mine) != len(model) or any(abs(x - y) > 0.01 for x, y in zip(mine, model))
            or link.first_level_cm is not None and float(link.first_level_cm) != float(st.first_level_cm or 0))


def save_as_structure(db: Session, bk: tuple, code: str, name: str) -> tuple[str, str]:
    """Novo modelo de estrutura a partir da estante como ela está: nº de níveis e vão de cada nível atuais, altura do
    1º nível da estante; frente, profundidade, tipo, carga, custo, zona de ouro e aparência do modelo de origem. A
    estante passa a usar o modelo novo (as capacidades não mudam: os vãos são os mesmos)."""
    from collections import Counter
    from decimal import Decimal

    from models import BayStructure, StructureType
    from services.structure_service import recalc_capacities

    b, w, a, bay = bk
    link = db.scalar(_bay_filter(BayStructure, b, w, a, bay))
    src = db.get(StructureType, link.structure_type_id) if link else None
    if src is None:
        return _("A estante {aisle}-{bay} não tem modelo de estrutura: aplique um modelo antes (ele dá a frente e a "
                 "profundidade do módulo).", aisle=a, bay=bay), "danger"
    code = (code or "").strip().upper()
    name = (name or "").strip()
    if not code or not name:
        return _("Informe o código e o nome do modelo novo."), "danger"
    if len(code) > 30 or len(name) > 150:
        return _("Código com até 30 caracteres e nome com até 150."), "danger"
    if db.scalar(select(StructureType.id).where(StructureType.code == code)):
        return _("Já existe um modelo de estrutura com o código {code}.", code=code), "danger"
    vaos = _bay_vaos(db, bk, src)
    if not vaos:
        return _("A estante {aisle}-{bay} não tem níveis.", aisle=a, bay=bay), "danger"
    base = float(link.first_level_cm if link.first_level_cm is not None else (src.first_level_cm or 0))
    common = Counter(round(v, 2) for v in vaos).most_common(1)[0][0]
    total = base + sum(vaos)
    snap = snapshot(db, {bk})
    keep = {c: getattr(src, c) for c in ("kind", "kind_id", "width", "depth", "max_load", "cost", "golden_from",
                                         "golden_to", "look_model", "appearance")}
    D = lambda v: Decimal(str(v))  # noqa: E731
    st = StructureType(code=code, name=name, **keep, levels=len(vaos), level_height=D(common),
                       level_heights=None if all(abs(v - common) < 0.01 for v in vaos) else vaos,
                       height=max(src.height, D(round(total, 2))), first_level_cm=D(base) if base else None,
                       notes=_("Criado a partir da estante {aisle}-{bay} (modelo {src}).", aisle=a, bay=bay,
                               src=src.code)[:200])
    db.add(st)
    db.flush()
    link.structure_type_id = st.id
    link.first_level_cm = link.pallet_layers = None  # agora fazem parte do modelo
    db.flush()
    recalc_capacities(db, [bk])
    snap["new_types"] = [st.id]
    _push(db, _("modelo {code} criado da estante {aisle}-{bay}", code=code, aisle=a, bay=bay), snap)
    db.commit()
    msg = _("Modelo {code} criado a partir da estante {aisle}-{bay} ({n} níveis: {v} cm) e aplicado a ela.",
            code=code, aisle=a, bay=bay, n=len(vaos), v=" · ".join(f"{v:g}" for v in reversed(vaos)))
    if total > float(src.height) + 0.01:
        msg += " " + _("Altura total ajustada para {h} cm (1º nível + vãos).", h=f"{total:g}")
    return msg, "success"
