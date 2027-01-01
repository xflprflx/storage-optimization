"""Otimização de bins: escolha do objetivo e das restrições, análise e aplicação das sugestões."""
from __future__ import annotations

import html
import math
from collections import Counter
from typing import Mapping, Optional
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.datastructures import FormData

from database import get_db
from models import BinType, Branch, StockItem, StorageLocation, Warehouse, branch_warehouse
from routers.common import form_data, redirect, render, to_int
from routers.locations import FILTER_KEYS, _apply_filters
from services import solve_control
from services.demand import curve_condition, curve_filter
from services.bin_optimizer import BASES, CRITERIA, OBJECTIVES, STATUS_LABELS, Params, canonical_objective
from services.action_plan import build_address_plan, build_pool_plan
from services.file_reader import parse_decimal
from services.bin_repeats import repeated
from services.optimization_service import run
from services.pool_optimizer import POOL_OBJECTIVES, PoolParams, vacated
from routers.packing import NO_VAO, Arranger, bin_card, section
from services.plan_export import to_pdf, to_xlsx
from services.pool_service import plan_key, plan_place, run_pool
from services.i18n import N_, _, fmt_num
from services.qty_rule import DEFAULTS as RULE_DEFAULTS, FIELDS as RULE_FIELDS, KEYS as RULE_KEYS, OPS as RULE_OPS
from services.qty_rule import over_note, parse_rule
from services.storage_check import address_alerts, applied_alerts, pool_alerts, summary as alerts_text

router = APIRouter(prefix="/optimization", tags=[N_("Otimização de bins")])

PER_PAGE = 200
SYNC_MAX_SECONDS = 300  # sem limite de tempo fora do segundo plano (plano de ação recalculado): a página não pode esperar sem fim
ENGINE_KEYS = ("engine", "time_limit", "tl_unlimited", "tol", "prio2", "prio3", "prio4", "bin_source", "orphans", "unitization")
MAX_TOLERANCE = 20  # % que cada critério pode piorar
NO_PRODUCT = {k: "" for k in ("sku", "material", "pack", "abc", "pqr", "idle")}  # o escopo sem os filtros de produto
SCOPE_KEYS = (*FILTER_KEYS, "abc", "pqr", "idle")  # abc="AB", pqr="P" (as classes juntas), idle="1" (sem saída)
PARAM_KEYS = ENGINE_KEYS + RULE_KEYS + ("focus", "staging", "bins_mode", "basis", "objective", "fill_limit", "growth", "geometry", "rotation", "weight", "mix", "single_type",
              "max_bins", "keep_space", "max_width", "max_height", "clear_empty", "levels", "other_levels", "uniform_levels", "types")
ENGINE_DEFAULTS = {"engine": "or", "time_limit": "15", "tl_unlimited": "", "tol": "0", "prio2": "", "prio3": "", "prio4": "", "bin_source": "free",
                   "orphans": "relocate", "unitization": "branch"}
BIN_SOURCES = {"free": N_("Só bins livres (sem saldo)"), "any": N_("Qualquer bin (inclusive com saldo de outros itens)")}
ORPHAN_MODES = {"relocate": N_("Realocar os itens desalojados"), "leave": N_("Deixar fora de bin (órfãos)")}
DEFAULTS = {**ENGINE_DEFAULTS, **RULE_DEFAULTS, "focus": "1", "staging": N_("ÁREA DE ESPERA"), "bins_mode": "existing", "basis": "stock", "objective": "min_volume", "fill_limit": "85", "growth": "0", "geometry": "1", "rotation": "upright",
            "weight": "1", "mix": "", "single_type": "", "max_bins": "", "keep_space": "1", "max_width": "",
            "max_height": "", "clear_empty": "", "levels": "1", "other_levels": "", "uniform_levels": ""}
SORTS = {
    "address": lambda r: r.address,
    "status": lambda r: (list(STATUS_LABELS).index(r.status), r.address),
    "bins_delta": lambda r: (r.bins_delta, r.address),
    "volume_delta": lambda r: (r.volume_delta, r.address),
    "width_delta": lambda r: (r.width_delta, r.address),
    "fill_now": lambda r: (r.fill_now if r.fill_now is not None else -1, r.address),
    "fill_after": lambda r: (r.fill_after if r.fill_after is not None else -1, r.address),
}


def _getlist(src, key: str) -> list[str]:
    return src.getlist(key) if hasattr(src, "getlist") else ([src[key]] if key in src else [])


def parse_engine(raw: dict, errors: list, criteria: Optional[dict] = None) -> tuple[str, Optional[float], Optional[list]]:
    """Motor (heurística ou exato), tempo limite (s; None = sem limite) e ordem dos critérios."""
    engine = "or" if raw.get("engine") == "or" else "heuristic"
    prio = [raw.get(k) for k in ("prio2", "prio3", "prio4") if raw.get(k) in (criteria or CRITERIA)]
    if str(raw.get("tl_unlimited") or "").lower() in {"1", "on", "true"}:
        return engine, None, (prio or None)  # solução do solver a qualquer custo (até provar o ótimo)
    try:
        tl = float(str(raw.get("time_limit") or "15").replace(",", "."))
    except ValueError:
        errors.append(_("Tempo limite: número inválido."))
        tl = 15.0
    if not (1 <= tl <= 3600):
        errors.append(_("Tempo limite deve estar entre 1 e 3600 segundos (ou marque \"Sem limite de tempo\")."))
        tl = min(max(tl, 1.0), 3600.0)
    return engine, tl, (prio or None)


def parse_tolerance(raw: dict, errors: list) -> float:
    """Quanto cada critério do motor exato pode piorar para melhorar os seguintes (campo em %; fração de 0 a 0,2)."""
    try:
        v = parse_decimal(raw.get("tol") or "0")
        v = float(v) if v is not None else 0.0
    except ValueError:
        errors.append(_("Tolerância por etapa: número inválido."))
        return 0.0
    if not 0 <= v <= MAX_TOLERANCE:
        errors.append(_("Tolerância por etapa deve estar entre 0% e {n}%.", n=MAX_TOLERANCE))
        return 0.0
    return v / 100.0


def parse_params(src: Mapping) -> tuple[Params, dict, list[str]]:
    """Lê objetivo e restrições de query string ou formulário. Retorna (Params, valores p/ tela, erros)."""
    submitted = "objective" in src  # formulário enviado: checkbox ausente = desligado
    raw = {k: (src.get(k, "") if submitted else DEFAULTS.get(k, "")) for k in PARAM_KEYS if k != "types"}
    raw["types"] = [t for t in _getlist(src, "types") if t]
    errors: list[str] = []

    def num(key: str, label: str):
        try:
            v = parse_decimal(raw[key])
            return float(v) if v is not None else None
        except ValueError:
            errors.append(_("{label}: número inválido.", label=label))
            return None

    fill = num("fill_limit", _("Taxa máxima de enchimento"))
    growth = num("growth", _("Margem de crescimento"))
    max_w = num("max_width", _("Largura máxima"))
    max_h = num("max_height", _("Altura máxima"))
    max_bins = to_int(raw["max_bins"])
    if raw["max_bins"] and max_bins is None:
        errors.append(_("Máximo de bins: número inteiro inválido."))
    on = lambda k: str(raw.get(k) or "").lower() in {"1", "on", "true"}  # noqa: E731
    prm = Params(
        objective=canonical_objective(raw["objective"]) if raw["objective"] in OBJECTIVES else "min_volume",
        allowed_types={int(t) for t in raw["types"] if str(t).isdigit()} or None,
        fill_limit=(fill if fill is not None else 85.0) / 100.0,
        growth=(growth or 0.0) / 100.0,
        use_geometry=on("geometry"),
        rotation="any" if raw["rotation"] == "any" else "upright",
        enforce_weight=on("weight"),
        mix_skus=on("mix"),
        single_type=on("single_type"),
        max_bins=max_bins,
        keep_space=on("keep_space"),
        max_width_cm=max_w or None,
        max_height_cm=max_h or None,
        clear_empty=on("clear_empty"),
        respect_levels=True,  # sempre: nunca sugerir mais bins do que o nível suporta
        allow_other_levels=on("other_levels"),
        mixed_level_types=not on("uniform_levels"),
        basis=raw["basis"] if raw["basis"] in BASES else "stock",
    )
    # bins existentes: o plano só usa as bins que já existem no escopo (trocam de endereço);
    # recurso infinito: pode sugerir bins novas (a capacidade dos níveis continua valendo)
    prm.limit_inventory = raw.get("bins_mode") != "unlimited"
    prm.rule = parse_rule(raw, errors)
    prm.engine, prm.time_limit, prm.priority = parse_engine(raw, errors)
    prm.tolerance = parse_tolerance(raw, errors)
    prm.bin_source = "any" if raw.get("bin_source") == "any" else "free"
    prm.orphans = "leave" if raw.get("orphans") == "leave" else "relocate"
    prm.unitization = raw.get("unitization") if raw.get("unitization") in ("branch", "off", "cases", "full") else "branch"
    try:
        prm.validate()
    except ValueError as exc:
        errors.append(str(exc))
    return prm, raw, errors


def address_scope(db: Session, filters: dict, raw: dict) -> tuple[list[int], Optional[list[int]]]:
    """Endereços a otimizar e, com "foco nos SKUs filtrados" + bins existentes + filtro de SKU/material, os outros
    endereços do escopo (sem o filtro de SKU/material) que podem ceder bins (doadores)."""
    ids = _scope_ids(db, filters)
    on = str(raw.get("focus") or "").lower() in {"1", "on", "true"}
    if not on or not _by_product(filters) or raw.get("bins_mode") == "unlimited":
        return ids, None
    mine = set(ids)
    return ids, [i for i in _scope_ids(db, {**filters, **NO_PRODUCT}) if i not in mine]


def _lookups(db: Session) -> dict:
    wh_branches: dict[int, list[int]] = {}
    for b, w in db.execute(select(branch_warehouse.c.branch_id, branch_warehouse.c.warehouse_id)).all():
        wh_branches.setdefault(w, []).append(b)
    return {
        "branches": list(db.scalars(select(Branch).order_by(Branch.code))),
        "warehouses": list(db.scalars(select(Warehouse).order_by(Warehouse.code))),
        "wh_branches": wh_branches,
        "bin_types": list(db.scalars(select(BinType).order_by(BinType.code))),
    }


def _scope_ids(db: Session, filters: dict) -> list[int]:
    stmt = _apply_filters(select(StorageLocation.id), filters, curve_condition(db, filters)).order_by(StorageLocation.id)
    return list(db.scalars(stmt))


def _by_product(filters: dict) -> bool:
    """O escopo tem algum filtro de produto (SKU, material, embalagem ou curvas)?"""
    return any(str(filters.get(k) or "").strip() for k in NO_PRODUCT)


def scope_products(db: Session, filters: dict) -> Optional[set[int]]:
    """Ids dos produtos que passam nos filtros de produto do escopo (None = sem filtro de produto)."""
    from models import Product
    from routers.common import sku_name_fields, text_search
    from services.material_service import product_conditions

    if not _by_product(filters):
        return None
    get = lambda k: (filters.get(k) or "").strip()  # noqa: E731
    stmt = text_search(select(Product.id), get("sku"), Product.sku, Product.name, fields=sku_name_fields(Product), comma=True)
    stmt = stmt.where(*product_conditions(get("material"), get("pack"), to_int(filters.get("branch_id")) or None))
    curves = curve_condition(db, filters)
    return set(db.scalars(stmt.where(curves) if curves is not None else stmt))


STATUS_CLS = {"melhoria": "primary", "corrigir": "danger", "liberar": "info", "ok": "success",
              "inviavel": "warning", "sem_dados": "secondary", "sem_saldo": "light", "realocar": "warning",
              "orfao": "dark", "direto": "warning"}
POOL_STATUS = {"mover": (N_("Mover"), "primary"), "sem_bin": (N_("Sem bin"), "danger"),
               "espera": (N_("Parte fora de bin"), "warning"), "dimensionado": (N_("Dimensionado"), "info"),
               "realocado": (N_("Desalojado e realocado"), "warning"), "manter": (N_("Fica onde está"), "success")}


def kpi(label: str, before, after, unit: str = "", places: int = 0, good_negative: bool = True, pct: bool = False,
        hint: str = "") -> dict:
    """Cartão de indicador: antes → depois (com a diferença)."""
    d = None if before is None or after is None else after - before
    return {"label": label, "before": before, "after": after, "unit": unit, "places": places, "delta": d,
            "good_negative": good_negative, "pct": pct, "hint": hint}


CRIT_LABELS = {"displaced": N_("Unidades de outros itens desalojadas"), "short": N_("Violações / falta de bins"), "bins": N_("Bins"), "volume": N_("Volume de bins (L)"),
               "width": N_("Largura de frente (cm)"), "changes": N_("Mudanças / unidades movimentadas"), "levels": N_("Bins fora do próprio nível"),
               "cost": N_("Custo de bins (R$)"), "ease": N_("Posição pela saída (m por saída, com a pega fora do ouro)"),
               "walk": N_("Caminhada (m por saída)"), "pick": N_("Saídas fora da zona de ouro da pega (%)"),
               "time": N_("Tempo (s por saída)"), "splits": N_("Bins divididas")}
KIND_TITLES = {"address": N_("Por endereço"), "pool": N_("Pool de bins")}


def _solver_view(info: Optional[dict], objective: str, priority, drop_changes: bool = False, slot_prm=None) -> Optional[dict]:
    if not info:
        return None
    from services.bin_optimizer import priority_list

    order = priority_list(objective, priority)
    if slot_prm is not None and slot_prm.slotting:  # pool com a posição pela saída
        from services.pool_parts import slot_priority

        order = slot_priority(slot_prm, order)
    if drop_changes:
        order = [c for c in order if c != "changes"]
    return {**info, "order": order}


def _slot_raw(src: Mapping, raw: dict) -> dict:
    """Parâmetros da posição pela saída (slot_*) no `raw` da tela (padrões quando o formulário não foi enviado)."""
    from services.slotting import SLOT_DEFAULTS

    from services.app_settings import get as setting

    submitted = "objective" in src
    dflt = {**SLOT_DEFAULTS, "slot_v": f"{setting('sim_v'):g}", "slot_gold_s": f"{setting('sim_gold'):g}",
            "slot_batch": f"{float(setting('sim_batch') or 4):g}", "slot_bwait": f"{float(setting('sim_bwait') or 0):g}"}  # Configurações
    raw.update({k: (src.get(k, "") if submitted else d) for k, d in dflt.items()})
    return raw


def _slot_setup(db: Session, filters: dict, raw: dict, location_ids: Optional[list] = None) -> dict:
    """Histórico de saídas da filial do escopo e, se a posição pela saída estiver ligada e houver histórico, os dados
    para o motor/indicadores: popularidade, ABC, pares e a facilidade estimada de cada endereço."""
    from models import PickHistory
    from services.slotting import address_geo, affinity, classify_abc, popularity, slot_spec, summary_text

    out = {"history": None, "summary": "", "on": False}
    bid = to_int(filters.get("branch_id"))
    if not bid:
        return out
    h = db.scalar(select(PickHistory).where(PickHistory.branch_id == bid))
    if h is not None:
        data = h.data or {}
        # horário de liberação: marcado no resumo ou presente na amostra de pedidos (históricos de versões anteriores)
        out.update(history=h, summary=summary_text(data),
                   has_release=bool(data.get("has_release") or any(len(e) > 4 for e in data.get("sample") or [])))
    from models import BranchLayout

    # plantas desenhadas da filial: com planta, a caminhada é medida nela (pelos corredores)
    out["layouts"] = [(lay, db.get(Warehouse, lay.warehouse_id) if lay.warehouse_id else None)
                      for lay in db.scalars(select(BranchLayout).where(BranchLayout.branch_id == bid))]
    wh = filters.get("warehouse_id") or ""
    out["layout_link"] = f"/layout/plan?branch_id={bid}&warehouse_id={wh if wh else ''}"
    from services.slotting import gold_sources

    if location_ids is None:
        try:
            gold_ids = _scope_ids(db, filters)
        except ValueError:  # curvas sem histórico: o aviso sai ao otimizar
            gold_ids = []
    out["gold"] = gold_sources(db, location_ids if location_ids is not None else gold_ids)
    spec = slot_spec(raw)
    if not spec or h is None or location_ids is None:
        return out
    pop = popularity(h.data, spec["metric"])
    aff, counts = affinity(h.data) if spec["affinity"] else ({}, {})
    geo, ref = address_geo(db, location_ids, spec)
    out.update(on=bool(pop), spec=spec, pop=pop, abc=classify_abc(pop), aff=aff, counts=counts, geo=geo, ref=ref,
               key=f"{h.id}:{h.updated_at}:{sorted((k, str(v)) for k, v in spec.items())}:"
                   f"{[(lay.id, str(lay.updated_at)) for lay, _w in out['layouts']]}")
    return out


def _route_compare(db: Session, sl: dict, before: dict, after: dict, raw: dict, qp: Mapping,
                   filters: Optional[dict] = None) -> Optional[dict]:
    """Simulação dos pedidos da amostra do histórico com os SKUs onde estão hoje × onde ficam na proposta (por dia e
    por pedido). None sem amostra de pedidos."""
    from services.route_compare import compare
    from services.route_sim import time_params

    h = sl.get("history")
    sample = (h.data or {}).get("sample") if h is not None else None
    if not sample or not sl.get("geo"):
        return None
    if not any(before.values()):
        out = {"error": _("Sem saldo nos endereços do escopo: não há situação atual para comparar com a proposta.")}
        if any(after.values()) and any(g.node is not None for g in sl["geo"].values()):
            # planta desenhada: o rearranjo ainda pode ser proposto com os SKUs onde a proposta os põe
            from routers.layout import _plan_scope
            from services import route_compare

            br, wid, _w = _plan_scope(db, h.branch_id, (filters or {}).get("warehouse_id"))
            if br is not None:
                out.update(cmp=route_compare.save({"branch_id": br.id, "warehouse_id": wid, "before": before, "after": after}),
                           branch_id=br.id, warehouse_id=wid or "none")
        return out
    tq = {"t_v": raw.get("slot_v") or "", "t_gold": raw.get("slot_gold_s") or "", "t_batch": raw.get("slot_batch") or "",
          "t_bwait": raw.get("slot_bwait") or ""}
    tq.update({k: qp.get(k) for k in ("t_v", "t_stop", "t_piece", "t_gold", "t_gold_piece", "t_batch", "t_bwait") if qp.get(k)})
    lids = sorted({lid for d in (before, after) for lst in d.values() for lid, _q in lst})
    addr = {}
    for i in range(0, len(lids), 900):
        addr.update(dict(db.execute(select(StorageLocation.id, StorageLocation.address)
                                    .where(StorageLocation.id.in_(lids[i:i + 900]))).all()))
    res = compare(sample, before, after, sl["geo"], addr, time_params(tq),
                  release=str(raw.get("slot_release") or qp.get("t_release") or "") in ("1", "on", "true"))
    if not res:
        return {"error": _("Nenhum pedido da amostra tem SKUs nos endereços do escopo.")}
    if any(g.node is not None for g in sl["geo"].values()):  # planta desenhada: a mesma comparação em 3D
        from routers.layout import _plan_qs, _plan_scope
        from services import route_compare

        br, wid, _w = _plan_scope(db, h.branch_id, (filters or {}).get("warehouse_id"))
        if br is not None:
            token = route_compare.save({"branch_id": br.id, "warehouse_id": wid, "before": before, "after": after})
            res["view3d"] = f"/layout/plan/3d?{_plan_qs(br, wid)}&walk=1&cmp={token}&"
            res["cmp"], res["branch_id"], res["warehouse_id"] = token, br.id, wid or "none"  # proposta de rearranjo
    return res


def _sku_assign(db: Session, location_ids: list[int]) -> dict[str, list[tuple[int, float]]]:
    """Distribuição atual (saldo) dos SKUs nos endereços: SKU -> [(endereço, unidades)]."""
    from models import Product

    out: dict[str, list] = {}
    for i in range(0, len(location_ids), 900):
        for sku, lid, q in db.execute(select(Product.sku, StockItem.location_id, StockItem.quantity)
                                      .join(Product, Product.id == StockItem.product_id)
                                      .where(StockItem.location_id.in_(location_ids[i:i + 900]))):
            if q and float(q) > 0:
                out.setdefault(sku, []).append((lid, float(q)))
    return out


def _climate_keys(db: Session, location_ids: list[int]) -> dict:
    """Faixa de cada endereço pelas cercas da planta (só nos depósitos cuja planta tem cerca)."""
    from services.climate import address_climate

    scopes: dict[tuple, list] = {}
    for i in range(0, len(location_ids), 900):
        for lid, b, w in db.execute(select(StorageLocation.id, StorageLocation.branch_id, StorageLocation.warehouse_id)
                                    .where(StorageLocation.id.in_(location_ids[i:i + 900]))):
            scopes.setdefault((b, w), []).append(lid)
    out = {}
    for (b, w), ids in scopes.items():
        cl = address_climate(db, b, w, ids)
        if cl.active:
            out.update({l: cl.key(l) for l in ids})
    return out


def _address_slotting(db: Session, slot: dict, location_ids: list[int], results) -> dict:
    """Modo Por endereço: os produtos ficam onde estão, então a posição pela saída vira SUGESTÃO DE TROCAS — entre
    endereços com um único SKU e exatamente as mesmas bins (troca sempre viável: as bins já estão lá), os mais
    procurados vão para os endereços mais fáceis. Indicadores hoje × com as trocas."""
    from services.slotting import classify_abc, curve_of, kpis

    geo, pop = slot["geo"], slot["pop"]
    assign = _sku_assign(db, location_ids)
    by_loc: dict[int, list] = {}
    for sku, lst in assign.items():
        for l, q in lst:
            by_loc.setdefault(l, []).append((sku, q))
    sig = {r.id: tuple(sorted((r.current or {}).items())) for r in results if r.current}
    from services.structure_kinds import location_conditions

    cond = location_conditions(db, list(by_loc))  # trocas só entre endereços da mesma condição de armazenagem
    clim = _climate_keys(db, list(by_loc))  # ... e da mesma faixa (cercas da planta)
    groups: dict[tuple, list] = {}
    for l, items in by_loc.items():
        if len(items) == 1 and l in sig and l in geo:
            groups.setdefault((sig[l], cond.get(l, ""), clim.get(l)), []).append(l)
    # trocas aos pares, dentro de cada grupo (mesmas bins): do mais procurado para o menos, o SKU troca com o do
    # endereço mais fácil que esteja com um SKU bem menos procurado, se ganhar ao menos MIN_GAIN de caminhada
    min_gain = max(2.0, 2 * slot["spec"]["bay_m"])
    cur = {l: by_loc[l][0][0] for locs in groups.values() for l in locs}
    pairs_done = []
    for locs in groups.values():
        if len(locs) < 2:
            continue
        for sku in sorted({cur[l] for l in locs}, key=lambda s_: (-pop.get(s_, 0.0), s_)):
            p0 = pop.get(sku, 0.0)
            if p0 <= 0:
                break
            here = next(l for l in locs if cur[l] == sku)
            cands = [m for m in locs if geo[m].ease <= geo[here].ease - min_gain and pop.get(cur[m], 0.0) < 0.8 * p0]
            if not cands:
                continue
            dst = min(cands, key=lambda m: (geo[m].ease, m))
            other = cur[dst]
            cur[here], cur[dst] = other, sku
            pairs_done.append((sku, here, dst, other))
    now = {l: by_loc[l][0][0] for locs in groups.values() for l in locs}
    where = {}  # SKU -> endereço final (só os que trocaram)
    for l, sku in cur.items():
        if now[l] != sku:
            where[sku] = l
    after = {sku: [(where.get(sku, l) if l in now else l, q) for l, q in lst] for sku, lst in assign.items()}
    addr = {r.id: r.address for r in results}
    curve = curve_of(slot["history"].data, slot["spec"]["metric"])
    cls = classify_abc(pop, curve)
    swaps = []
    for sku, l_new in where.items():
        l_old = next(l for l, s_ in now.items() if s_ == sku)
        swaps.append({"sku": sku, "cls": cls.get(sku, ""), "out": pop.get(sku, 0.0),
                      "from": addr.get(l_old, l_old), "from_m": geo[l_old].walk_m, "from_gold": geo[l_old].golden,
                      "to": addr.get(l_new, l_new), "to_m": geo[l_new].walk_m, "to_gold": geo[l_new].golden})
    swaps.sort(key=lambda x: -x["out"])
    return {"before": kpis(assign, pop, geo, slot["counts"], slot["aff"]),
            "after": kpis(after, pop, geo, slot["counts"], slot["aff"]), "assign_before": assign, "assign_after": after,
            "swaps": swaps, "curve": curve, "n_pairs": len(pairs_done), "groups": sum(1 for g in groups.values() if len(g) > 1),
            "mono": sum(len(g) for g in groups.values())}


def _save_run(db: Session, request: Request, kind: str, filters: dict, kpis: list, rows: list, slot: Optional[dict],
              extra: Optional[dict] = None) -> Optional[int]:
    """Guarda o resultado (indicadores + linhas) para consulta e comparação; a mesma execução não é duplicada."""
    from services.run_history import data_fingerprint, kpi_from_card, save_run

    try:
        bid = to_int(filters.get("branch_id"))
        br = db.get(Branch, bid) if bid else None
        params = {k: (v if len(vs := request.query_params.getlist(k)) <= 1 else vs)
                  for k, v in request.query_params.items()}
        ks = [kpi_from_card(k) for k in kpis]
        if slot:
            a, z = slot.get("before") or {}, slot.get("after") or {}
            for label, key, unit, better in ((_("Caminhada média por saída"), "avg_dist", " m", "low"),
                                             (_("Saídas na zona de ouro da pega"), "golden_picks", "%", "high"),
                                             (_("Saídas na zona de ouro da caminhada"), "walk_picks", "%", "high"),
                                             (_("Distância entre itens que saem juntos"), "pairs_avg", " m", "low")):
                if a.get(key) is not None or z.get(key) is not None:
                    ks.append({"label": label, "before": a.get(key), "after": z.get(key), "unit": unit, "places": 1,
                               "better": better})
        scope = " · ".join(x for x in (br.code if br else "", filters.get("warehouse_id") and _("armazém {warehouse_id}", warehouse_id=filters['warehouse_id']),
                                       filters.get("sku") and f"SKU {filters['sku']}", *(f"{a} {b}" for a, b in _curve_desc(filters))) if x)
        from services.run_history import KINDS

        run = save_run(db, kind, f"{KINDS[kind]} · {scope or _('todas as filiais')} · objetivo {params.get('objective', _('padrão'))}",
                       params, {"kpis": ks, **(extra or {})}, {"rows": rows}, str(request.url.path) + "?" + urlencode([(k, v) for k, v in request.query_params.multi_items() if k != "job"]),
                       fingerprint=data_fingerprint(db), branch_id=bid if br else None)
        return run.id
    except Exception:  # noqa: BLE001  (guardar o histórico nunca impede de ver o resultado)
        import logging

        db.rollback()
        logging.getLogger("slotta").exception(_("Não foi possível guardar o resultado da otimização"))
        return None


def _common_ctx(db: Session, mode: str, filters: dict, raw: dict, errors: list, objectives: dict, unlimited: bool) -> dict:
    from services.pool_optimizer import POOL_CRITERIA

    return {"mode": mode, "criteria": POOL_CRITERIA if mode == "pool" else CRITERIA, "crit_labels": CRIT_LABELS, "solvers": [], "bin_sources": BIN_SOURCES, "short_options": SHORT_OPTIONS,
            "orphan_modes": ORPHAN_MODES, "orphans": [], "displaced": 0, "filters": filters, "params": raw, "errors": errors, "objectives": objectives, "bases": BASES,
            "rule_fields": RULE_FIELDS, "rule_ops": RULE_OPS,
            "bins_modes": BINS_MODES, "unlimited": unlimited, "results": None,
            "base_url": "/optimization" if mode == "address" else "/optimization/pool", **_lookups(db),
            "slot_info": _slot_setup(db, filters, raw), "slot": None, "unit_branch_label": _unit_branch_label(db, filters),
            **_last_apply(db, filters)}


def _last_apply(db: Session, filters: dict) -> dict:
    """A última aplicação da filial filtrada (aviso no topo, com o antes e depois e o Desfazer)."""
    from services.apply_log import KINDS, last_for_branch

    return {"last_apply": last_for_branch(db, to_int(filters.get("branch_id"))), "apply_kinds": KINDS}


def _unit_branch_label(db: Session, filters: dict) -> str:
    """O modo de unitização da filial filtrada (para a opção "Conforme a filial"); sem filial: vazio."""
    from services.branch_insights import unit_label
    from services.packaging import branch_mode

    bid = to_int(filters.get("branch_id"))
    return unit_label(branch_mode(db, bid)) if bid else ""


def _calculated(request: Request, db: Session, kind: str, filters: dict, prm, compute, objectives: dict):
    """(resultado de `compute`, None) ou (None, redirecionamento para a tela de andamento). A heurística calcula na hora.
    O motor exato calcula em segundo plano (services/calc_jobs): o link do resultado leva `job`; sem ele, começa um cálculo,
    e o que termina logo abre direto."""
    if prm.engine != "or":
        return compute(db), None
    from routers.calc import result_url
    from services import calc_jobs

    qp = request.query_params
    key = calc_jobs.key_of(kind, qp.multi_items())
    url = f"{request.url.path}?{qp}"
    job = calc_jobs.get(qp.get("job"))
    if job is None or job.key != key or not job.ready:
        bid = to_int(filters.get("branch_id"))
        br = db.get(Branch, bid) if bid else None
        title = " · ".join(x for x in (_(KIND_TITLES[kind]), br.code if br else "", _(objectives.get(prm.objective, ""))) if x)
        db.rollback()  # a espera não segura a transação desta tela
        job, mine = calc_jobs.start(key, url, title, compute)
        if not mine or not job.over.wait(calc_jobs.INLINE_WAIT):
            to = f"/optimization/calc/{job.token}"
            return None, redirect(to if mine else f"{to}?{urlencode({'next': url})}")
        if job.cancelled:
            return None, redirect(_no_run(url), _("Cálculo cancelado."), "warning")
        if job.control.interrupted:
            return None, redirect(result_url(job))
    job.seen = True
    if job.error:
        raise ValueError(job.error)
    return job.value, None


@router.get("")
def optimization_page(request: Request, db: Session = Depends(get_db)):
    qp = request.query_params
    filters = {k: qp.get(k, "") for k in SCOPE_KEYS}
    prm, raw, errors = parse_params(qp)
    _slot_raw(qp, raw)
    unlimited = raw.get("bins_mode") == "unlimited"
    ctx = _common_ctx(db, "address", filters, raw, errors, OBJECTIVES, unlimited)
    if qp.get("run") and not errors:
        if not filters.get("branch_id"):
            ctx["errors"] = [_("Selecione ao menos a filial do escopo.")]
        else:
            from services import run_store

            def compute(cdb):
                before = run_store.inputs(cdb)
                ids_, donors_ = address_scope(cdb, filters, raw)
                return before, ids_, donors_, run(cdb, ids_, prm, donors_)
            try:
                out, wait = _calculated(request, db, "address", filters, prm, compute, OBJECTIVES)
                if wait:
                    return wait
                before_run, ids, donors, (results, summary, types) = out
                sl = _slot_setup(db, filters, raw, ids)
                if sl.get("on"):
                    ctx["slot"] = {**_address_slotting(db, sl, ids, results), "ref": sl["ref"], "info": sl}
                    ctx["slot"]["routes"] = _route_compare(db, sl, ctx["slot"]["assign_before"],
                                                           ctx["slot"]["assign_after"], raw, qp, filters)
            except ValueError as exc:
                ctx["errors"] = [str(exc)]
            else:
                # o plano de ação mostra, e o Aplicar grava, esta rodada
                ctx["run_token"] = run_store.save(db, "address", ids, results, before_run, view=(summary, types))
                status_f = qp.get("status", "")
                shown = [r for r in results if not status_f or r.status == status_f]
                sort = qp.get("sort", "status")
                desc = qp.get("dir", "asc") == "desc"
                shown.sort(key=SORTS.get(sort, SORTS["status"]), reverse=desc)
                page = max(1, to_int(qp.get("page"), 1))
                pages = max(1, math.ceil(len(shown) / PER_PAGE))
                page = min(page, pages)
                page_rows = shown[(page - 1) * PER_PAGE : page * PER_PAGE]
                from services.bin_content_service import arrangement_rows, location_vaos

                vaos = location_vaos(db, [r.id for r in page_rows])
                arranger = Arranger(db, prm.rotation)
                arr_views: dict = {}
                code = lambda t: types[t].code if t in types else "?"  # noqa: E731
                for lid, ba in arrangement_rows(db, page_rows, prm).items():
                    tag = lambda b: f"{code(b.type_id)} #{b.seq}" + (f" ↳{b.level}" if b.level else "")  # noqa: E731
                    case = case_link(qp, "address", lid)
                    v = {}
                    for side in ("before", "after"):
                        if ba[side] is None:
                            v[side] = None
                            continue
                        v[side] = []
                        for i, (b, items) in enumerate(ba[side]):
                            pk = arranger.view(b.type_id, items, tag(b), seq=b.seq, vao=vaos.get(lid)) if items else None
                            if pk:
                                pk["url"] = f"{case}#b-{side if side == 'before' else 'after-' + _scenario(prm.basis, prm.rule)}-{i}"
                            label = tag(b) + " · " + ("+".join(f"{float(q):g}" for _s, q in items) if items else "vazia")
                            v[side].append((label, items, pk))
                    v["case"] = case
                    arr_views[lid] = v
                from services.direct_store import direct_cards

                # nível direto na estrutura: o arranjo de hoje no espaço do endereço
                for lid, c in direct_cards(db, [r.id for r in page_rows if r.status == "direto"], arranger, 46).items():
                    qty = "+".join(f"{i['qty']:g}" for i in c["items"])
                    arr_views[lid]["before"] = [(f"{c['tag']} · {qty}", c["items"], c["pack"])] + [
                        (f"{u['tag']} · " + "+".join(f"{i['qty']:g}" for i in u["items"]), u["items"], u["pack"])
                        for u in c["ups"] if u["items"]]
                # indicadores (mesmos cartões do pool)
                changed = [r for r in results if r.applicable and r.status != "ok"]
                changed_ids = {r.id for r in changed}
                addr_before = sum(1 for r in results if sum(r.current.values()) > 0)
                addr_after = sum(1 for r in results if sum(((r.suggested if r.id in changed_ids else r.current) or {}).values()) > 0)
                kpis = [kpi(_("Bins ocupadas"), summary.bins_before, summary.bins_after, hint=_("bins dos endereços do escopo")),
                        kpi(_("Volume de bins"), summary.volume_before, summary.volume_after, " L"),
                        kpi(_("Largura de frente"), summary.width_before, summary.width_after, " cm"),
                        kpi(_("Ocupação das bins"), summary.fill_before, summary.fill_after, "%", good_negative=False, pct=True,
                            hint=_("volume dos produtos ÷ volume das bins")),
                        kpi(_("Endereços com bins"), addr_before, addr_after),
                        {"label": _("Endereços a alterar"), "value": len(changed), "hint": _("trocas de bins")}]
                by_type: dict[int, dict] = {}
                for r in results:
                    for t, n in (r.current or {}).items():
                        by_type.setdefault(t, {"existing": 0, "needed": 0})["existing"] += n
                    for t, n in ((r.suggested if r.id in changed_ids else r.current) or {}).items():
                        by_type.setdefault(t, {"existing": 0, "needed": 0})["needed"] += n
                chips = [(k, label, STATUS_CLS[k], summary.by_status.get(k, 0)) for k, label in STATUS_LABELS.items()
                         if summary.by_status.get(k)]
                if unlimited:
                    extra = {t: v["needed"] - v["existing"] for t, v in by_type.items() if v["needed"] > v["existing"]}
                    if extra:
                        notes = [_("Recurso infinito: o plano usa bins que não existem no escopo — ")
                                 + ", ".join(f"{v} × {types[t].code if t in types else t}" for t, v in sorted(extra.items()))
                                 + _(" a mais (veja Bins por tipo).")]
                    else:
                        notes = [_("Recurso infinito: mesmo sem limite de quantidade, o plano cabe nas bins que já existem no escopo.")]
                else:
                    notes = []
                code_of = lambda t: types[t].code if t in types else str(t)  # noqa: E731
                dinfo = summary.donors
                if dinfo:
                    unc = dinfo.get("uncovered") or {}
                    if unc:
                        notes.append(_("Faltaram bins nos outros endereços do escopo para o plano dos itens filtrados: ")
                                     + ", ".join(f"{n} × {types[t].code if t in types else t}" for t, n in sorted(unc.items()))
                                     + _(". O plano foi refeito com o que dá para liberar."))
                if summary.over:
                    notes.append(over_note(summary.over) + " " + _("O que passa não tem espaço reservado no plano."))
                ctx["repeated"] = repeated(db, [*ids, *(donors or [])])
                ctx["storage_alerts"] = address_alerts(db, results, lambda only: _address_changes(db, results, prm, only),
                                                       _staging(raw))
                ctx.update(orphans=list(summary.orphans or []), addr_focus=dinfo,
                           splits=[{**s_, "parent_code": code_of(s_["parent"]), "child_code": code_of(s_["child"])}
                                   for s_ in (summary.splits or [])])
                ctx.update(results=results, rows=page_rows, arr_views=arr_views, n_shown=len(shown), n_total=len(results),
                           page_no=page, pages=pages, types=types, sort=sort, sort_dir="desc" if desc else "asc",
                           status_filter=status_f, chips=chips, kpis=kpis, by_type=by_type, notes=notes,
                           chip_cls=STATUS_CLS, chip_lbl=STATUS_LABELS,
                           solvers=[_solver_view(summary.solver, prm.objective, prm.priority)],
                           n_applicable=sum(1 for r in results if r.applicable),
                           can_apply=True, filter_query=urlencode({k: v for k, v in filters.items() if v}))
                code = lambda t: types[t].code if t in types else str(t)  # noqa: E731
                bins_txt = lambda d: " + ".join(f"{n}× {code(t)}" for t, n in sorted((d or {}).items()))  # noqa: E731
                ctx["run_id"] = _save_run(db, request, "address", filters, kpis, [
                    {N_("Endereço"): r.address, N_("Situação"): r.status_label, N_("Bins hoje"): bins_txt(r.current),
                     N_("Bins sugeridas"): bins_txt(r.suggested) if r.suggested is not None else "",
                     N_("Enchimento hoje (%)"): r.fill_now, N_("Enchimento plano (%)"): r.fill_after} for r in results],
                    ctx.get("slot"), {"status": {lbl: n for _k, lbl, _c, n in chips},
                                      "solver": _solver_txt([summary.solver], prm)})
    return render(request, "optimization/page.html", **ctx)


def _pool_reshape_view(results, types) -> list:
    """Bins pai fracionadas / compartimentos juntados no Pool, por par de tipos, com os endereços."""
    code = lambda t: types[t].code if t in types else str(t)  # noqa: E731
    agg: dict[tuple, dict] = {}
    for r in results:
        for op in r.reshape or []:
            if op["kind"] not in ("split", "join"):
                continue  # bins a mais por falta de bin: ver _pool_rescue_view
            s = agg.setdefault((op["parent"], op["child"]), {"parent_code": code(op["parent"]), "child_code": code(op["child"]),
                                                             "k": op["k"], "split": 0, "join": 0, "empty": 0, "where": []})
            s[op["kind"]] += 1
            lbl = op["address"] + (_(" (nível {level})", level=op["level"]) if op["level"] else "")
            s["where"].append((op["kind"], lbl))
    return list(agg.values())


def _extra_bins(results, types) -> dict:
    """Bins a mais por falta de bin: {"move": n, "add": n, "by_type": {código: n novas}}."""
    out = {"move": 0, "add": 0, "by_type": {}}
    for r in results:
        for op in r.reshape or []:
            if op["kind"] in ("move", "add"):
                out[op["kind"]] += 1
                if op["kind"] == "add":
                    c = types[op["child"]].code if op["child"] in types else str(op["child"])
                    out["by_type"][c] = out["by_type"].get(c, 0) + 1
    out["types_txt"] = ", ".join(f"{n}× {c}" for c, n in sorted(out["by_type"].items()))
    return out


def _pool_rescue_view(results, staging: str) -> list:
    """SKUs que estavam sem bin e o que o sistema fez por eles (alternativas escolhidas na rodada): [(sku, [textos])]."""
    out = []
    for r in results:
        for p in r.plans:
            if not p.rescue:
                continue
            txt = []
            for x in p.rescue:
                lvl = _(" (nível {level})", level=x["level"]) if x.get("level") else ""
                if x["kind"] == "fill":
                    txt.append(_("bins cheias até 100%"))
                elif x["kind"] == "split":
                    txt.append(_("dividido em {n} endereços", n=x["n"]))
                elif x["kind"] == "move":
                    txt.append(_("{n}× {type} vazia(s) trazida(s) de {src} para {dst}{lvl}, junto às bins dele",
                                 n=x["n"], type=x["type"], src=", ".join(x["from"][:4]) + ("…" if len(x["from"]) > 4 else ""),
                                 dst=x["to"], lvl=lvl))
                elif x["kind"] == "add":
                    txt.append(_("{n}× {type} nova(s) em {dst}{lvl}, junto às bins dele (a providenciar)",
                                 n=x["n"], type=x["type"], dst=x["to"], lvl=lvl)
                               + (_(" — espaço do nível não cadastrado: confira") if x.get("unknown_room") else ""))
                elif x["kind"] == "whole":
                    txt.append(_("vai inteiro para {dst}", dst=x["to"]))
                elif x["kind"] == "room":
                    txt.append(_("{n} SKU(s) mudam de endereço para abrir espaço: {v}", n=len(x["skus"]),
                                 v=", ".join(x["skus"][:4]) + ("…" if len(x["skus"]) > 4 else "")))
                elif x["kind"] == "stay":
                    txt.append(_("{n} un. continuam na bin de hoje, em {dst}", n=fmt_num(x["units"]), dst=x["to"]))
                elif x["kind"] == "staging":
                    if p.outside > 1e-6:
                        txt.append(_("{n} un. ficam fora de bin, no próprio endereço", n=fmt_num(round(p.outside, 2))))
                    if p.stays:
                        txt.append(_("{n} un. continuam na bin de hoje", n=fmt_num(round(sum(q for _l, _b, q in p.stays), 2))))
                    if p.unplaced <= 1e-6:
                        txt.append(_("o saldo fica todo em bin; falta bin só para a reserva ({n} un.)", n=fmt_num(x["units"])))
            out.append((p.sku, txt, p.shortage > p.staged))
    return sorted(out)


def _solver_txt(infos: list, prm) -> str:
    """Origem do resultado para o histórico: heurística, solver ótimo comprovado ou melhor no tempo."""
    if getattr(prm, "engine", "heuristic") != "or":
        return _("heurística (escolhida)")
    sts = [i.get("status_txt") or i.get("status") for i in infos if i]
    txt = " / ".join(dict.fromkeys(s for s in sts if s)) or _("exato")
    return txt + (_(" · sem limite de tempo") if prm.time_limit is None else f" · limite {prm.time_limit:g} s") \
        + (_(" · tolerância de {v}% por etapa", v=fmt_num(round(prm.tolerance * 100, 2))) if prm.tolerance else "")


@router.post("/apply")
def apply_page(form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    prm, raw, errors = parse_params(form)
    filters = {k: form.get(f"f_{k}", "") for k in SCOPE_KEYS}
    query = {**{k: v for k, v in filters.items() if v},
             **{k: v for k, v in raw.items() if k != "types" and v not in ("", None)}, "run": "1"}
    back_qs = urlencode(query) + "".join(f"&types={t}" for t in raw["types"])
    back = f"/optimization?{back_qs}"
    if errors:
        return redirect(back, " ".join(errors), "danger")
    try:
        scope_ids, donors = address_scope(db, filters, raw) if filters.get("branch_id") else ([], None)
    except ValueError as exc:
        return redirect(back, str(exc), "warning")
    only = None
    if form.get("scope") != "all":
        only = {i for i in (to_int(v) for v in form.getlist("ids")) if i}
        if not only:
            return redirect(back, _("Nenhum endereço selecionado."), "warning")
        if not scope_ids:
            scope_ids = sorted(only)
    if not scope_ids:
        return redirect(back, _("Nenhum endereço no escopo."), "warning")
    stored, why = _stored_run(db, form, "address", scope_ids)
    if why:
        return redirect(back, why, "warning")
    bid = _one_branch(db, filters, scope_ids)
    if bid is None:
        return redirect(back, _("Escolha uma filial para aplicar."), "warning")
    from services.plan_steps import start_address

    try:
        ex, changed = start_address(db, bid, scope_ids, prm, only, donors, stored, to_int(form.get("run_id")))
    except ValueError as exc:
        db.rollback()
        return redirect(back, str(exc), "danger")
    if ex is None:
        return redirect(back, _("Nada a executar: o cadastro já está como o plano."), "info")
    _drop_run(form)
    extra = (_(" {v} endereço(s) foram junto por liberarem as bins recebidas (bins existentes).", v=changed - len(only))
             if only is not None and changed > len(only) else "")
    return redirect(f"/optimization/executions/{ex.id}", _("Lista de passos criada para {changed} endereço(s).{extra} Nada mudou "
                                                           "ainda: o cadastro é atualizado a cada passo feito.", changed=changed, extra=extra))


def _one_branch(db: Session, filters: dict, scope_ids) -> Optional[int]:
    """Filial da execução: a do filtro ou, sem ela, a dos endereços, se for uma só."""
    bid = to_int(filters.get("branch_id"))
    if bid:
        return bid
    ids = list(scope_ids)
    bs = {b for i in range(0, len(ids), 900) for b in db.scalars(
        select(StorageLocation.branch_id).where(StorageLocation.id.in_(ids[i:i + 900])).distinct())}
    return bs.pop() if len(bs) == 1 else None


def _stored_run(db: Session, form, kind: str, ids: list[int]):
    """Resultados da rodada mostrada na tela (token `rt` do formulário): (resultados, "") ou (None, motivo). Sem token
    (chamada antiga ou externa), (None, ""): o Aplicar recalcula."""
    from services import run_store

    tok = str(form.get("rt") or "")
    if not tok:
        return None, ""
    e, why = run_store.load(db, tok, kind, ids)
    return (e["results"], "") if e else (None, why)


def _drop_run(form) -> None:
    from services import run_store

    run_store.drop(str(form.get("rt") or ""))  # aplicada: os dados mudaram, a rodada não vale mais


def _no_run(url: str) -> str:
    """A mesma tela com os mesmos filtros e parâmetros, sem rodar a otimização de novo (o usuário clica Otimizar)."""
    from urllib.parse import parse_qsl, urlsplit

    u = urlsplit(url)
    q = [(k, v) for k, v in parse_qsl(u.query, keep_blank_values=True) if k not in ("run", "job")]
    return f"{u.path}?{urlencode(q)}"


# --------------------------------------------------------------------------- #
# Otimização cega aos endereços (pool de bins)
# --------------------------------------------------------------------------- #
POOL_KEYS = ENGINE_KEYS + RULE_KEYS + ("focus", "staging", "split", "bins_mode", "basis", "objective", "fill_limit", "growth", "geometry", "rotation", "weight", "mix",
             "single_type", "max_bins", "short_fill", "short_split", "short_reuse", "short_add", "short_rearrange", "short_staging")
BINS_MODES = {"existing": N_("Bins existentes no escopo"), "unlimited": N_("Bins como recurso infinito")}
POOL_DEFAULTS = {**ENGINE_DEFAULTS, **RULE_DEFAULTS, "focus": "1", "staging": N_("ÁREA DE ESPERA"), "split": "", "bins_mode": "existing", "basis": "stock", "objective": "min_bins", "fill_limit": "85", "growth": "0", "geometry": "1",
                 "rotation": "upright", "weight": "1", "mix": "", "single_type": "", "max_bins": "",
                 "short_fill": "", "short_split": "", "short_reuse": "", "short_add": "", "short_rearrange": "", "short_staging": ""}
# quando faltar bin para um SKU: o que o sistema pode fazer só para ele (services/pool_rescue)
SHORT_OPTIONS = {"short_fill": N_("Encher as bins até 100% (passa do enchimento máximo)"),
                 "short_split": N_("Dividir o SKU entre endereços"),
                 "short_reuse": N_("Trazer bins vazias de outros endereços do escopo"),
                 "short_add": N_("Acrescentar bins novas no endereço (no espaço livre do nível)"),
                 "short_rearrange": N_("Mudar outros SKUs de endereço para abrir espaço"),
                 "short_staging": N_("Deixar o que ainda sobrar fora de bin, no próprio endereço")}
POOL_PER_PAGE = 200


CASE_DROP = {"run", "rt", "page", "sort", "dir", "status", "show", "mode", "key", "sc", "scf"}
SCENARIO_LABELS = [("stock", N_("Saldo atual")), ("min", N_("Min level")), ("max", N_("Max level"))]


def pool_scope(db: Session, filters: dict, raw: dict) -> tuple[list[int], Optional[set]]:
    """Endereços do pool e, com "foco nos SKUs filtrados", os produtos a otimizar.
    Com foco, o filtro de SKU/material escolhe só os PRODUTOS; as bins vêm do restante do escopo (filial, armazém,
    endereço, bins atuais). Sem foco (ou sem filtro de SKU/material), o filtro escolhe os endereços, como antes."""
    on = str(raw.get("focus") or "").lower() in {"1", "on", "true"}
    pids = scope_products(db, filters) if on else None
    if pids is None:
        return _scope_ids(db, filters), None
    if not pids:
        raise ValueError(_("Nenhum produto corresponde aos filtros de produto do escopo (SKU, material, embalagem, curvas)."))
    return _scope_ids(db, {**filters, **NO_PRODUCT}), pids


def case_link(qp, mode: str, key) -> str:
    """Link da tela do caso (endereço ou SKU) com os mesmos parâmetros da otimização."""
    q = [(k, v) for k, v in qp.multi_items() if k not in CASE_DROP] + [("mode", mode), ("key", str(key))]
    return "/optimization/case?" + urlencode(q)


def physical_map(results) -> dict:
    """{(bin id, SKU): unidades físicas depois do plano do pool}."""
    phys: dict = {}
    for r in results:
        for p in r.plans:
            for bid, q in p.physical_after.items():
                phys[(bid, p.sku)] = q
    return phys


def after_items(b, phys: dict) -> list:
    """Conteúdo planejado de uma bin do pool como [(SKU, físicas, reserva)]."""
    out = []
    for s_, n in b.contents.items():
        f = phys.get((b.id, s_), n)
        out.append((s_, f, max(n - f, 0)))
    return out


def _pool_vaos(db: Session, bins: list) -> dict:
    """{id da bin: vão do nível onde ela está}: até onde o desenho sobe a carga das bins abertas em cima. As bins novas
    (sem lugar definido) ficam de fora."""
    from services.bin_content_service import level_vaos

    at = {b.id: (b.location_id, b.level or "") for b in bins if b.location_id}
    vaos = level_vaos(db, at.values())
    return {bid: vaos[k] for bid, k in at.items() if k in vaos}


def _direct_packs(db: Session, plans: list, prm) -> dict:
    """Desenhos do quadro "Direto na estrutura" do Pool: (SKU, "o", endereço) = o endereço direto como está hoje;
    (SKU, "d") = o SKU no endereço planejado."""
    if not plans:
        return {}
    from services.direct_store import direct_cards, plan_view
    from services.packaging import branch_mode, run_mode

    arranger = Arranger(db, prm.rotation)
    today = direct_cards(db, {l for p in plans for l, q in p.current.items() if q > 0}, arranger, 46)
    out = {(p.sku, "o", l): today[l]["pack"] for p in plans for l in p.current if l in today}
    planned = Arranger(db, prm.rotation)  # o plano usa a unitização escolhida na rodada
    for p in plans:
        if p.branch_id is not None and p.branch_id not in planned._modes:
            planned._modes[p.branch_id] = run_mode(branch_mode(db, p.branch_id), getattr(prm, "unitization", None))
        pk = plan_view(planned, p)
        if pk:
            out[(p.sku, "d")] = pk
    return out


def _scenario(basis: str, rule) -> str:
    """Cenário da tela do caso que corresponde à rodada: a base ou, com a condição por SKU, "cond"."""
    return "cond" if rule is not None else basis


def _level_note(db: Session, skus, basis: str, branch_id: Optional[int] = None) -> str:
    """Aviso de SKUs sem o nível do cenário na política de estoque da filial (vazio ou 0 = usa o saldo)."""
    from models import Product, StockPolicy

    if basis not in ("min", "max") or not skus:
        return ""
    col = StockPolicy.min_level if basis == "min" else StockPolicy.max_level
    miss = [sku for sku, v in db.execute(
        select(Product.sku, col).outerjoin(StockPolicy, (StockPolicy.product_id == Product.id)
                                           & (StockPolicy.branch_id == (branch_id or -1)))
        .where(Product.sku.in_(list(skus)))) if not v or v <= 0]
    if not miss:
        return ""
    label = _("min level") if basis == "min" else _("max level")
    return _("Sem {label} cadastrado (usou o saldo): ", label=label) + ", ".join(sorted(miss)[:8]) + ("…" if len(miss) > 8 else "") + "."


@router.get("/case")
def case_page(request: Request, db: Session = Depends(get_db)):
    """Tela do caso (um endereço ou um SKU): ANTES e o DEPOIS em cada cenário escolhido (saldo, min, max level),
    todas as bins em 2D e 3D. Cada cenário recalcula a otimização com os mesmos parâmetros."""
    qp = request.query_params
    mode = "pool" if qp.get("mode") == "pool" else "address"
    key = qp.get("key", "")
    filters = {k: qp.get(k, "") for k in SCOPE_KEYS}
    run_basis = qp.get("basis") if qp.get("basis") in BASES else "stock"
    rule = parse_rule({k: qp.get(k, "") for k in RULE_KEYS}, [])
    labels = list(SCENARIO_LABELS)
    if rule is not None:
        labels.append(("cond", _("Condição por SKU ({base}; {rule})", base=_(dict(SCENARIO_LABELS)[run_basis]), rule=rule.text())))
    codes = [c for c, _x in labels]
    chosen = [c for c in codes if c in qp.getlist("sc")] if qp.get("scf") else codes
    hidden = [(k, v) for k, v in qp.multi_items() if k not in {"sc", "scf"}]
    scen = {"options": labels, "chosen": chosen, "run_basis": _scenario(run_basis, rule), "hidden": hidden}
    icons = {"stock": "bi-box-seam", "min": "bi-arrow-down-circle", "max": "bi-arrow-up-circle", "cond": "bi-signpost-split"}
    sections, title, errors, rotation = [], "", [], "upright"
    try:
        if not filters.get("branch_id"):
            raise ValueError(_("Selecione ao menos a filial do escopo."))
        ids = _scope_ids(db, filters)
        focus = None
        if mode == "pool":
            prm, _b, raw, errs = parse_pool_params(qp)
            if errs:
                raise ValueError(" ".join(errs))
            ids, focus = pool_scope(db, filters, raw)
            rotation = prm.rotation
            arranger = Arranger(db, rotation)
            title = f"SKU {key}"
            before_done = False
            for c in (chosen or ["stock"]):
                prm.rule = rule if c == "cond" else None
                results, locs, types, notes = run_pool(db, ids, prm, run_basis if c == "cond" else c, focus)
                where = lambda b: f"{locs[b.location_id][0]} · {b.tag}" if b.location_id in locs else f"bin nova · {b.tag}"  # noqa: E731
                plan = next((p for r in results for p in r.plans if p.sku == key), None)
                if not before_done:
                    before = list({b.id: b for b, _n in plan.orig_bins}.values()) if plan else []
                    vaos = _pool_vaos(db, before)
                    sections.append(section("before", _("Antes (hoje)"), "bi-clock-history",
                                            [bin_card(arranger, b.type_id, where(b), list(b.orig.items()), b.seq, vaos.get(b.id, NO_VAO))
                                             for b in before]))
                    before_done = True
                if c not in chosen:
                    break
                if plan is None:
                    sections.append(section(f"after-{c}", _("Depois — {v}", v=dict(labels)[c]), icons[c], [],
                                            _level_note(db, [key], c, to_int(filters.get("branch_id"))), _("SKU fora do plano neste cenário.")))
                    continue
                phys = physical_map(results)
                after = list({b.id: b for b, _n in plan.allocations}.values())
                vaos = _pool_vaos(db, after)
                bins = [bin_card(arranger, b.type_id, where(b), after_items(b, phys), b.seq, vaos.get(b.id, NO_VAO)) for b in after]
                cur_total = sum(plan.current.values())
                note = f"planejado {plan.needed:g} un. · saldo hoje {cur_total:g} un."
                if plan.needed > cur_total + 1e-9:
                    note += (_(" · o planejado é maior que o saldo: o saldo é dividido entre as bins planejadas e o "
                             "restante fica reservado (tracejado)"))
                if plan.shortage:
                    note += _(" · sem bin: {shortage} un.", shortage=fmt_num(plan.shortage))
                if plan.excess:
                    note += _(" · acima da quantidade considerada, fora de bin: {n} un.", n=fmt_num(round(plan.excess, 2)))
                lv = _level_note(db, [key], c, to_int(filters.get("branch_id")))
                sections.append(section(f"after-{c}", _("Depois — {v}", v=dict(labels)[c]), icons[c], bins,
                                        note + (" · " + lv if lv else "")))
        else:
            from services.bin_content_service import address_scenario, arrangement_rows, location_vaos
            from services.optimization_service import load_addresses, load_types

            lid = to_int(key)
            prm, raw, errs = parse_params(qp)
            if errs:
                raise ValueError(" ".join(errs))
            rotation = prm.rotation
            arranger = Arranger(db, rotation)
            loc = db.get(StorageLocation, lid) if lid else None
            if loc is None:
                raise ValueError(_("Endereço não encontrado."))
            title = _("endereço {address}", address=loc.address)
            vao = location_vaos(db, [loc.id]).get(loc.id)
            code = None
            ids, donors = address_scope(db, filters, raw)
            for c in (chosen or ["stock"]):
                prm.basis, prm.rule = (run_basis, rule) if c == "cond" else (c, None)
                results, summary, types = run(db, ids, prm, donors)
                code = lambda t: types[t].code if t in types else "?"  # noqa: E731
                tag = lambda b: f"{code(b.type_id)} #{b.seq}" + (f" ↳{b.level}" if b.level else "")  # noqa: E731
                r = next((x for x in results if x.id == lid), None)
                if r is None:
                    raise ValueError(_("Endereço fora do escopo da otimização."))
                if not sections:
                    ba = arrangement_rows(db, [r], prm)[lid]
                    sections.append(section("before", _("Antes (hoje)"), "bi-clock-history",
                                            [bin_card(arranger, b.type_id, tag(b), items, b.seq, vao) for b, items in ba["before"]]))
                if c not in chosen:
                    break
                addr, _x = load_addresses(db, [lid], prm.basis, load_types(db), rule=prm.rule)
                planned = {i.sku: i.qty for a in addr for i in a.items}
                after = address_scenario(db, r, planned, prm)
                bins = None if after is None else [bin_card(arranger, b.type_id, tag(b), items, b.seq, vao) for b, items in after]
                stock = sum(float(q) for q in db.scalars(select(StockItem.quantity).where(StockItem.location_id == lid)))
                note = f"{r.status_label} · planejado {sum(planned.values()):g} un. · saldo hoje {stock:g} un."
                if sum(planned.values()) > stock + 1e-9:
                    note += (_(" · o planejado é maior que o saldo: o saldo é dividido entre as bins sugeridas e o "
                             "restante fica reservado (tracejado)"))
                lv = _level_note(db, list(planned), c, to_int(filters.get("branch_id")))
                sections.append(section(f"after-{c}", _("Depois — {v}", v=dict(labels)[c]), icons[c], bins,
                                        note + (" · " + lv if lv else "")))
    except ValueError as exc:
        errors.append(str(exc))
    return render(request, "packing/case.html", title=title, rot=rotation, sections=sections, scenarios=scen,
                  errors=errors)


def parse_pool_params(src: Mapping):
    submitted = "objective" in src
    raw = {k: (src.get(k, "") if submitted else POOL_DEFAULTS.get(k, "")) for k in POOL_KEYS}
    raw["types"] = [t for t in _getlist(src, "types") if t]
    errors: list[str] = []

    def num(key, label, default):
        try:
            v = parse_decimal(raw[key])
            return float(v) if v is not None else default
        except ValueError:
            errors.append(_("{label}: número inválido.", label=label))
            return default

    fill = num("fill_limit", _("Enchimento máximo"), 85.0)
    growth = num("growth", _("Margem"), 0.0)
    if not (5 <= fill <= 100):
        errors.append(_("Enchimento máximo deve estar entre 5% e 100%."))
    if growth < 0 or growth > 1000:
        errors.append(_("Margem deve estar entre 0% e 1000%."))
    on = lambda k: str(raw.get(k) or "").lower() in {"1", "on", "true"}  # noqa: E731
    prm = PoolParams(objective=canonical_objective(raw["objective"]) if raw["objective"] in POOL_OBJECTIVES else "min_bins",
                     fill_limit=fill / 100.0, growth=growth / 100.0, use_geometry=on("geometry"),
                     rotation="any" if raw["rotation"] == "any" else "upright", enforce_weight=on("weight"),
                     mix_skus=on("mix"), allow_split=on("split"), single_type=on("single_type"),
                     max_bins=to_int(raw.get("max_bins")) or None,
                     bins_mode=raw["bins_mode"] if raw["bins_mode"] in BINS_MODES else "existing",
                     allowed_types={int(t) for t in raw["types"] if str(t).isdigit()} or None)
    if raw.get("max_bins") and not to_int(raw.get("max_bins")):
        errors.append(_("Máximo de bins: número inteiro inválido."))
    from services.pool_optimizer import POOL_CRITERIA

    prm.rule = parse_rule(raw, errors)
    prm.engine, prm.time_limit, prm.priority = parse_engine(raw, errors, POOL_CRITERIA)
    prm.tolerance = parse_tolerance(raw, errors)
    prm.bin_source = "any" if raw.get("bin_source") == "any" else "free"
    prm.orphans = "leave" if raw.get("orphans") == "leave" else "relocate"
    prm.unitization = raw.get("unitization") if raw.get("unitization") in ("branch", "off", "cases", "full") else "branch"
    for k in SHORT_OPTIONS:
        setattr(prm, k, on(k))
    if prm.unlimited and prm.objective in ("min_moves", "min_loose"):
        prm.objective = "min_bins"  # sem bins físicas não há movimentação a minimizar
    basis = raw["basis"] if raw["basis"] in BASES else "stock"
    return prm, basis, raw, errors


POOL_SORTS = {
    "sku": lambda m: m["sku"],
    "status": lambda m: (list(POOL_STATUS).index(m["status"]), m["sku"]),
    "qty": lambda m: (m["qty"], m["sku"]),
    "bins_delta": lambda m: (m["bins_delta"], m["sku"]),
    "volume_delta": lambda m: (m["volume_delta"], m["sku"]),
    "width_delta": lambda m: (m["width_delta"], m["sku"]),
    "fill_now": lambda m: (m["fill_now"] if m["fill_now"] is not None else -1, m["sku"]),
    "fill_after": lambda m: (m["fill_after"] if m["fill_after"] is not None else -1, m["sku"]),
    "moves": lambda m: (m["moves"], m["sku"]),
}


def pool_row(p, types: dict, unlimited: bool) -> dict:
    """Situação e indicadores de um SKU do pool (mesmas colunas do modo por endereço)."""
    before = {b.id: b for b, _n in p.orig_bins}
    after = {b.id: b for b, _n in p.allocations}
    vol = lambda bs: sum((types[b.type_id].volume_cm3 or 0) for b in bs if b.type_id in types) / 1000.0  # noqa: E731
    wid = lambda bs: sum((types[b.type_id].fw or 0) for b in bs if b.type_id in types)  # noqa: E731
    units = p.unit_vol * sum(p.current.values()) / 1000.0
    vb, va = vol(before.values()), vol(after.values())
    # falta aceita (área de espera): sem saldo fora de bin, falta só a reserva e o SKU segue como mover ou manter
    status = ("espera" if p.staged and p.staged >= p.shortage and p.unplaced > 1e-6 else "sem_bin" if p.shortage > p.staged else
              "espera" if p.excess and not unlimited else
              "dimensionado" if unlimited else
              ("realocado" if p.secondary and p.moves else "mover" if p.moves else "manter"))
    return {"sku": p.sku, "plan": p, "status": status, "qty": p.needed,
            "bins_before": len(before), "bins_after": len(after), "bins_delta": len(after) - len(before),
            "volume_delta": va - vb, "width_delta": wid(after.values()) - wid(before.values()),
            "fill_now": units / vb * 100 if vb else None, "fill_after": (units - p.unit_vol * p.excess / 1000.0) / va * 100 if va else None,
            "moves": 0 if unlimited else len(p.moves)}


def _pool_run(db: Session, filters: dict, prm, basis: str, raw: dict):
    """A rodada do Pool como a tela a mostra, com a posição pela saída (`raw` já com os slot_*, ver _slot_raw). A tela e o
    plano de ação passam por aqui: o mesmo pedido dá o mesmo plano. Retorna (ids, (resultados, endereços, tipos, avisos),
    posição pela saída)."""
    ids, focus = pool_scope(db, filters, raw)
    from services.pool_optimizer import SLOT_CRITERIA, SLOT_OBJECTIVES

    slot_tb = [c for c in (prm.priority or []) if c in SLOT_CRITERIA]  # caminhada/pega/tempo no desempate
    if prm.objective in SLOT_OBJECTIVES or slot_tb:
        raw["slot"] = "1"  # trajeto/pega no objetivo ou no desempate: a posição pela saída é obrigatória
        if prm.objective == "max_pick":
            raw["slot_golden_m"] = "1000"  # pega antes da caminhada
        elif prm.objective == "min_time":
            # tempo: um item fora da zona de ouro "custa" slot_gold_s segundos = segundos × velocidade metros
            from services.slotting import _num as _slot_num

            raw["slot_golden_m"] = f"{max(0.0, _slot_num(raw.get('slot_gold_s'), 5.0)) * max(0.05, _slot_num(raw.get('slot_v'), 1.0)):g}"
    sl = _slot_setup(db, filters, raw, ids)
    slot_notes = []
    if (prm.objective in SLOT_OBJECTIVES or slot_tb) and not sl.get("on"):
        raise ValueError(_("O objetivo de caminhada/zona de ouro usa o histórico de saídas da filial: envie a aba "
                         "Pedidos (ou a coluna Saída) na etapa Posição pela saída."))
    if sl.get("on") and not prm.unlimited:
        from services.slotting import _num as _slot_num2

        prm.slotting = {"geo": sl["geo"], "pop": sl["pop"], "abc": sl["abc"], "aff": sl["aff"],
                        # desempate por tempo: caminhada ÷ velocidade + segundos fora da zona de ouro
                        "v": max(0.05, _slot_num2(raw.get("slot_v"), 1.0)),
                        "gold_s": max(0.0, _slot_num2(raw.get("slot_gold_s"), 5.0))}
        prm.slot_key = sl["key"]
        if prm.engine == "or":
            if prm.time_limit is None and solve_control.current() is None:
                prm.time_limit = SYNC_MAX_SECONDS
            if sl["aff"]:
                slot_notes.append(_("Motor exato: \"Deixar perto os itens que saem juntos\" não entrou no cálculo. Para "
                                  "aproximar os pares, use a Heurística."))
    results, locs, types, notes = run_pool(db, ids, prm, basis, focus)
    return ids, (results, locs, types, list(notes) + slot_notes), sl


@router.get("/pool")
def pool_page(request: Request, db: Session = Depends(get_db)):
    qp = request.query_params
    filters = {k: qp.get(k, "") for k in SCOPE_KEYS}
    prm, basis, raw, errors = parse_pool_params(qp)
    _slot_raw(qp, raw)
    ctx = _common_ctx(db, "pool", filters, raw, errors, POOL_OBJECTIVES, prm.unlimited)
    if qp.get("run") and not errors:
        if not filters.get("branch_id"):
            ctx["errors"] = [_("Selecione ao menos a filial do escopo.")]
        else:
            from services import run_store

            def compute(cdb):
                before = run_store.inputs(cdb)
                return before, _pool_run(cdb, filters, prm, basis, raw), prm, raw
            try:
                out, wait = _calculated(request, db, "pool", filters, prm, compute, POOL_OBJECTIVES)
                if wait:
                    return wait
                # a posição pela saída ajusta os parâmetros ao calcular: a tela usa os do cálculo
                before_run, (ids, (results, locs, types, notes), sl), prm, raw_ = out
                raw.update(raw_)
                if sl.get("on"):
                    from services.slotting import kpis as slot_kpis

                    before, after = {}, {}  # o SKU pode ter um plano por armazém: soma os dois
                    for p in (p for r in results for p in r.plans):
                        before.setdefault(p.sku, []).extend((b.location_id, float(q)) for b, q in p.orig_bins)
                        after.setdefault(p.sku, []).extend((b.location_id, float(q)) for b, q in p.allocations
                                                           if b.location_id is not None)
                    ctx["slot"] = {"before": slot_kpis(before, sl["pop"], sl["geo"], sl["counts"], sl["aff"]),
                                   "after": slot_kpis(after, sl["pop"], sl["geo"], sl["counts"], sl["aff"]),
                                   "ref": sl["ref"], "info": sl, "applied": bool(prm.slotting),
                                   "routes": _route_compare(db, sl, before, after, raw, qp, filters)}
            except ValueError as exc:
                ctx["errors"] = [str(exc)]
            else:
                # o plano de ação mostra, e o Aplicar grava, esta rodada (com a posição pela saída, se ligada)
                ctx["run_token"] = run_store.save(db, "pool", ids, results, before_run, view=(locs, types, notes))
                rows_all = [pool_row(p, types, prm.unlimited) for r in results for p in r.plans]
                status_f = qp.get("status", "")
                shown = [m for m in rows_all if not status_f or m["status"] == status_f]
                sort = qp.get("sort", "status")
                desc = qp.get("dir", "asc") == "desc"
                shown.sort(key=POOL_SORTS.get(sort, POOL_SORTS["status"]), reverse=desc)
                page = max(1, to_int(qp.get("page"), 1))
                pages = max(1, math.ceil(len(shown) / POOL_PER_PAGE))
                page = min(page, pages)
                freed_addr = [] if prm.unlimited else sorted((locs[l][0] for l in vacated(results)), key=str)
                by_type: dict[int, dict] = {}
                for r in results:
                    for t, v in r.by_type.items():
                        bt = by_type.setdefault(t, {"existing": 0, "needed": 0})
                        bt["existing"] += v["existing"]
                        bt["needed"] += v["needed"]
                page_rows = shown[(page - 1) * POOL_PER_PAGE: page * POOL_PER_PAGE]
                arranger = Arranger(db, prm.rotation)
                packs: dict = {}
                where = lambda b: f"{locs[b.location_id][0]} · {b.tag}" if b.location_id in locs else f"bin nova · {b.tag}"  # noqa: E731
                phys = physical_map(results)
                vaos = _pool_vaos(db, [b for m in page_rows for b, _n in (*m["plan"].orig_bins, *m["plan"].allocations)])
                many = Counter(m["sku"] for m in rows_all)
                for m in page_rows:
                    p = m["plan"]
                    m["key"] = plan_key(results, p)  # o mesmo SKU em mais de um armazém: uma linha e uma seleção por plano
                    m["place"] = plan_place(db, p) if many[p.sku] > 1 else ""
                    before = list({b.id: b for b, _n in p.orig_bins}.values())
                    after = list({b.id: b for b, _n in p.allocations}.values())
                    case = case_link(qp, "pool", p.sku)
                    for i, b in enumerate(after):
                        pk = arranger.view(b.type_id, after_items(b, phys), where(b), seq=b.seq,
                                           vao=vaos.get(b.id, NO_VAO))
                        pk["url"] = f"{case}#b-after-{_scenario(basis, prm.rule)}-{i}"
                        packs[(p.sku, b.id)] = pk
                    for i, b in enumerate(before):
                        pk = arranger.view(b.type_id, list(b.orig.items()), where(b), seq=b.seq,
                                           vao=vaos.get(b.id, NO_VAO))
                        pk["url"] = f"{case}#b-before-{i}"
                        packs[(p.sku, "o", b.id)] = pk
                direct_packs = _direct_packs(db, [dp for r in results for dp in (r.direct or [])], prm)
                tot = {"before": sum(r.bins_used_before for r in results), "after": sum(r.bins_used_after for r in results),
                       "bins": sum(len([b for b in r.bins if b.location_id not in r.reserved_locations and not b.locked]) for r in results),
                       "moves": sum(r.moves for r in results), "units": sum(r.moved_units for r in results),
                       "addr_before": sum(r.addresses_before for r in results),
                       "addr_after": sum(r.addresses_after for r in results),
                       "no_dims": [s for r in results for s in r.no_dims]}
                vb = sum(r.volume_before for r in results)
                va = sum(r.volume_after for r in results)
                uv = sum(r.units_volume for r in results)
                uva = sum(r.units_volume_after for r in results)
                kpis = [kpi(_("Bins ocupadas"), tot["before"], tot["after"],
                            hint=(_("bins novas necessárias") if prm.unlimited else _("de {bins} bins no pool", bins=tot['bins']))),
                        kpi(_("Volume de bins"), vb, va, " L"),
                        kpi(_("Largura de frente"), sum(r.width_before for r in results), sum(r.width_after for r in results), " cm"),
                        kpi(_("Ocupação das bins"), uv / vb * 100 if vb else None, uva / va * 100 if va else None, "%",
                            good_negative=False, pct=True, hint=_("volume dos produtos ÷ volume das bins")),
                        kpi(_("Endereços com bins"), tot["addr_before"], None if prm.unlimited else tot["addr_after"]),
                        {"label": _("Dimensionados") if prm.unlimited else N_("Movimentações"),
                         "value": len(rows_all) if prm.unlimited else tot["moves"],
                         "hint": _("recurso infinito: só simulação") if prm.unlimited else _("{n} unidades", n=fmt_num(round(tot['units'], 1)))}]
                counts: dict[str, int] = {}
                for m in rows_all:
                    counts[m["status"]] = counts.get(m["status"], 0) + 1
                chips = [(k, lbl, cls, counts[k]) for k, (lbl, cls) in POOL_STATUS.items() if counts.get(k)]
                shortage = any(r.shortage for r in results)
                n_complete, n_blocked = 0, 0
                if shortage and not prm.unlimited:  # "Aplicar só os completos": SKUs que andam e não dependem de um sem bin
                    from services.pool_service import blocked_plans

                    blocked_ = blocked_plans(results)
                    n_complete = sum(1 for m in rows_all if m["status"] in ("mover", "espera") and id(m["plan"]) not in blocked_)
                    n_blocked = len({p.sku for p, _w, _d in blocked_.values()})
                ctx.update(n_complete=n_complete, n_blocked=n_blocked)
                ctx["repeated"] = [] if prm.unlimited else repeated(db, ids)
                ctx["storage_alerts"] = [] if prm.unlimited else pool_alerts(db, locs, results, _staging(raw))
                # filial fictícia: aplica também o plano incompleto, então conta também os SKUs sem bin suficiente
                ctx["n_fict"] = 0 if prm.unlimited else (sum(1 for m in rows_all if m["moves"] or m["plan"].shortage)
                                                         + sum(1 for r in results for dp in (r.direct or []) if dp.status == "move" or dp.short))
                from services.plan_summary import grouped, sku_changes

                ctx.update(results=results, rows=page_rows, by_type=by_type, packs=packs, phys=phys,
                           n_shown=len(shown), n_total=len(rows_all), page_no=page, pages=pages, sort=sort,
                           sort_dir="desc" if desc else "asc", status_filter=status_f, chips=chips, kpis=kpis,
                           chip_cls={k: c for k, (_l, c) in POOL_STATUS.items()},
                           chip_lbl={k: lbl for k, (lbl, _c) in POOL_STATUS.items()}, locs=locs,
                           solvers=[_solver_view(r.solver, prm.objective, prm.priority, prm.unlimited, prm) for r in results],
                           orphans=[(sku, locs[l][0] if l in locs else "—", b.tag if b is not None else "—", q)
                                    for r in results for sku, l, b, q in (r.orphans or [])],
                           splits=_pool_reshape_view(results, types),
                           rescue=_pool_rescue_view(results, _staging(raw)),
                           extra_bins=_extra_bins(results, types),
                           changes=grouped(sku_changes(results, locs, types)),
                           displaced=sum(len(r.displaced or {}) for r in results),
                           rehomed=[x for r in results for x in (r.rehomed or [])],
                           focus_info=({k: sum((r.focus or {}).get(k, 0) for r in results)
                                        for k in ("skus", "locked_bins", "free_bins", "fixed_skus")}
                                       if any(r.focus for r in results) else None), types=types, notes=notes, freed_addr=freed_addr, shortage=shortage, tot=tot,
                           direct=[dp for r in results for dp in (r.direct or [])], direct_packs=direct_packs,
                           n_applicable=0 if prm.unlimited else (sum(1 for m in rows_all if m["status"] in ("mover", "espera"))
                                                                 + sum(1 for r in results for dp in (r.direct or [])
                                                                       if dp.status == "move")),
                           can_apply=not prm.unlimited)
                ctx["run_id"] = _save_run(db, request, "pool", filters, kpis, [
                    {"SKU": m["sku"], N_("Situação"): POOL_STATUS.get(m["status"], (m["status"], ""))[0],
                     N_("Quantidade"): m["qty"], N_("Bins hoje"): m["bins_before"], N_("Bins plano"): m["bins_after"],
                     N_("Movimentações"): m["moves"], N_("Enchimento hoje (%)"): m["fill_now"],
                     N_("Enchimento plano (%)"): m["fill_after"]} for m in rows_all],
                    ctx.get("slot"), {"status": {lbl: n for _k, lbl, _c, n in chips},
                                      "solver": _solver_txt([r.solver for r in results], prm)})
    return render(request, "optimization/page.html", **ctx)


def _rehome_msg(results) -> str:
    """Itens sem saldo que trocam de endereço padrão no plano aplicado, e os que ficaram sem um livre."""
    out = ""
    done = [x for r in results for x in (r.rehomed or []) if x.done]
    if done:
        out += _(" {n} item(ns) sem saldo mudam de endereço padrão: {v}.", n=len(done),
                 v=", ".join(f"{x.sku} → {x.dst_address}" for x in done[:8]) + ("…" if len(done) > 8 else ""))
    miss = [x for r in results for x in (r.rehomed or []) if x.missed]
    if miss:
        out += _(" {n} item(ns) sem saldo ficam com um endereço padrão que vai guardar outro SKU (defina à mão): {v}.",
                 n=len(miss), v=", ".join(f"{x.sku} ({x.src_address})" for x in miss[:8]) + ("…" if len(miss) > 8 else ""))
    return out


@router.post("/pool/apply")
def pool_apply(form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    prm, basis, raw, errors = parse_pool_params(form)
    filters = {k: form.get(f"f_{k}", "") for k in SCOPE_KEYS}
    back = "/optimization/pool?" + urlencode({**{k: v for k, v in filters.items() if v},
                                              **{k: v for k, v in raw.items() if k != "types" and v not in ("", None)},
                                              "run": "1"}) + "".join(f"&types={t}" for t in raw["types"])
    if errors:
        return redirect(back, " ".join(errors), "danger")
    if prm.unlimited:
        return redirect(back, _("Com bins como recurso infinito o resultado é um dimensionamento (quantas bins de cada tipo "
                              "seriam necessárias) e não pode ser aplicado. Use \"Bins existentes no escopo\" para gerar "
                              "um plano de movimentação."), "warning")
    try:
        ids, focus = pool_scope(db, filters, raw)
    except ValueError as exc:
        return redirect(back, str(exc), "warning")
    if not ids:
        return redirect(back, _("Nenhum endereço no escopo."), "warning")
    only = None
    complete = form.get("scope") == "complete"  # só os SKUs completos (deixa de fora os sem bin e os que dependem deles)
    if form.get("scope") == "selected":
        only = {s_ for s_ in form.getlist("ids") if s_}
        if not only:
            return redirect(back, _("Nenhum SKU selecionado."), "warning")
    stored, why = _stored_run(db, form, "pool", ids)
    if why:
        return redirect(back, why, "warning")
    bid = _one_branch(db, filters, ids)
    if bid is None:
        return redirect(back, _("Escolha uma filial para aplicar."), "warning")
    from services.plan_steps import start_pool

    try:
        if stored is None:  # chamada sem a rodada da tela: roda agora (os resultados também vão para a mensagem)
            stored = run_pool(db, ids, prm, basis, focus)[0]
        alerts = pool_alerts(db, ids, stored, _staging(raw))  # antes de gravar: o plano parte do saldo de hoje
        ex, (n, nl, applied, left_out) = start_pool(db, bid, ids, prm, basis, only, focus, stored, complete,
                                                    to_int(form.get("run_id")), _staging(raw), alerts)
    except ValueError as exc:
        db.rollback()
        return redirect(back, str(exc), "danger")
    if ex is None:
        return redirect(back, _("Nada a executar: o cadastro já está como o plano."), "info")
    _drop_run(form)
    extra = ""
    if only is not None:
        mine = {p.sku for r in stored for p in r.plans if p.sku in only or plan_key(stored, p) in only}
        dep = sorted(applied - mine)
        extra = "" if not dep else (_(" Foram junto {len} SKU(s) que precisavam sair das bins de destino: ", len=len(dep))
                 + ", ".join(dep[:10]) + ("…" if len(dep) > 10 else "") + ".")
    if left_out:
        sh = sorted(s_ for s_, (k, _o) in left_out.items() if k == "short")
        dp = sorted(s_ for s_, (k, _o) in left_out.items() if k == "dep")
        extra += _(" Ficaram de fora {n} SKU(s) sem bin ({skus})", n=len(sh), skus=", ".join(sh[:8]) + ("…" if len(sh) > 8 else ""))
        if dp:
            extra += _(" e {n} que dependem deles — iriam para bins de onde eles teriam de sair ({skus})", n=len(dp),
                       skus=", ".join(dp[:8]) + ("…" if len(dp) > 8 else ""))
        extra += "."
    extra += _rehome_msg(stored)
    warn = alerts_text(applied_alerts(alerts, stored, applied))
    return redirect(f"/optimization/executions/{ex.id}", (warn + " " if warn else "")
                    + _("Lista de passos criada: {n} SKU(s) a movimentar em {nl} endereço(s).{extra} Nada mudou ainda: o cadastro é "
                        "atualizado a cada passo feito.", n=n, nl=nl, extra=extra), "danger" if warn else "success")


# --------------------------------------------------------------------------- #
# Plano de ação (tela, Excel e PDF) — os dois modos
# --------------------------------------------------------------------------- #
def _curve_desc(filters: dict) -> list[tuple[str, str]]:
    """As curvas do escopo por extenso: [(curva, classes)]."""
    abc, pqr, idle = curve_filter(filters)
    out = [(label, ", ".join(v)) for label, v in ((_("Curva ABC"), abc), (_("Curva PQR"), pqr)) if v]
    return out + ([(_("Sem saída"), _("incluídos") if out else _("só eles"))] if idle else [])


def _scope_desc(db: Session, filters: dict) -> list[tuple[str, str]]:
    out = []
    b = db.get(Branch, to_int(filters.get("branch_id"))) if filters.get("branch_id") else None
    out.append((_("Filial"), f"{b.code} - {b.name}" if b else "—"))
    wh = filters.get("warehouse_id") or ""
    w = db.get(Warehouse, to_int(wh)) if to_int(wh) else None
    out.append((_("Armazém"), f"{w.code} - {w.name}" if w else (_("Sem armazém") if wh == "none" else _("Todos"))))
    for k, label in (("q", _("Endereço contém")), ("sku", _("SKU ou produto")), ("material", _("Tipo de material"))):
        if filters.get(k):
            v = filters[k]
            out.append((label, _("Sem tipo de material") if v == "__none__" else v))
    out += _curve_desc(filters)
    pk = filters.get("pack") or ""
    if pk:
        from models import PackagingModel

        m = db.get(PackagingModel, to_int(pk)) if to_int(pk) else None
        out.append((_("Tipo de embalagem"), f"{m.code} - {m.name}" if m else
                    {"__none__": _("Sem embalagem"), "__any__": _("Com alguma embalagem")}.get(pk, pk)))
    bt = filters.get("bin_type_id") or ""
    if bt:
        t = db.get(BinType, to_int(bt)) if to_int(bt) else None
        out.append((_("Bins atuais"), t.code if t else {"any": _("Com alguma bin"), "none": _("Sem bin")}.get(bt, bt)))
    return out


def _types_desc(db: Session, ids) -> str:
    if not ids:
        return _("Todos")
    return ", ".join(t.code for t in db.scalars(select(BinType).where(BinType.id.in_([int(i) for i in ids if str(i).isdigit()]))))


def _yes(v) -> str:
    return _("Sim") if str(v or "").lower() in {"1", "on", "true"} else _("Não")


def _staging(raw) -> str:
    return (str(raw.get("staging") or "").strip() or _("ÁREA DE ESPERA"))[:60]


def _basis_desc(raw) -> str:
    rule = parse_rule(raw, [])
    base = _(BASES.get(raw.get("basis") or "stock", ""))
    return f"{base}; {rule.text()}" if rule else base


def _address_params_desc(db, raw) -> list[tuple[str, str]]:
    return [(N_("Bins"), BINS_MODES.get(raw.get("bins_mode") or "existing", "")),
            (_("Quantidade considerada"), _basis_desc(raw)),
            (_("Objetivo"), OBJECTIVES.get(raw.get("objective"), raw.get("objective"))),
            (_("Tipos de bin permitidos"), _types_desc(db, raw.get("types"))),
            (_("Enchimento máximo"), f"{raw.get('fill_limit')}%"), (_("Margem sobre a quantidade"), f"{raw.get('growth') or 0}%"),
            (_("Encaixe geométrico"), _yes(raw.get("geometry"))),
            (_("Rotação"), _("Qualquer orientação") if raw.get("rotation") == "any" else _("Só girar no plano")),
            (_("Peso máximo da bin"), _yes(raw.get("weight"))), (_("SKUs na mesma bin"), _yes(raw.get("mix"))),
            (_("Um tipo por endereço"), _yes(raw.get("single_type"))), (_("Capacidade dos níveis"), _("Sempre respeitada")),
            (_("Um único tipo de bin por nível"), _yes(raw.get("uniform_levels"))),
            (_("Outros níveis da estante"), _yes(raw.get("other_levels"))), (_("Não exceder espaço atual"), _yes(raw.get("keep_space"))),
            (_("Máx. bins / larg. / alt."), f"{raw.get('max_bins') or '—'} / {raw.get('max_width') or '—'} / {raw.get('max_height') or '—'}"),
            (_("Liberar bins de vazios"), _yes(raw.get("clear_empty"))), (_("Área de espera"), _staging(raw))]


def _pool_params_desc(db, raw) -> list[tuple[str, str]]:
    return [(N_("Bins"), BINS_MODES.get(raw.get("bins_mode") or "existing", "")),
            (_("Quantidade considerada"), _basis_desc(raw)),
            (_("Meta"), POOL_OBJECTIVES.get(raw.get("objective"), raw.get("objective"))),
            (_("Tipos de bin permitidos"), _types_desc(db, raw.get("types"))),
            (_("Enchimento máximo"), f"{raw.get('fill_limit')}%"), (_("Margem sobre a quantidade"), f"{raw.get('growth') or 0}%"),
            (_("Encaixe geométrico"), _yes(raw.get("geometry"))),
            (_("Rotação"), _("Qualquer orientação") if raw.get("rotation") == "any" else _("Só girar no plano")),
            (_("Peso máximo da bin"), _yes(raw.get("weight"))), (_("SKUs na mesma bin"), _yes(raw.get("mix"))),
            (_("Foco nos SKUs filtrados"), _yes(raw.get("focus"))),
            (_("Bins que podem ser usadas"), BIN_SOURCES.get(raw.get("bin_source") or "free", "")),
            (_("Itens desalojados"), ORPHAN_MODES.get(raw.get("orphans") or "relocate", "") if raw.get("bin_source") == "any" else "—"),
            (_("Mesmo SKU em mais de um endereço"), _yes(raw.get("split"))), (_("Um tipo por SKU"), _yes(raw.get("single_type"))),
            (_("Máx. bins por SKU"), raw.get("max_bins") or "—"), (_("Área de espera"), _staging(raw)),
            (_("Quando faltar bin"), "; ".join(_(v) for k, v in SHORT_OPTIONS.items() if raw.get(k)) or "—")]


def _shown_run(db: Session, qp, kind: str, ids: list[int]) -> tuple[Optional[dict], list[str]]:
    """A rodada que está na tela da otimização (`rt`, no link do plano): a mesma que o Aplicar e a filial fictícia gravam.
    Se ela não vale mais, (None, [aviso]): o plano é calculado agora e pode ser outro. Sem `rt`, (None, [])."""
    from services import run_store

    token = qp.get("rt") or ""
    e, why = run_store.load(db, token, kind, ids)
    if e is not None and "view" in e:
        return e, []
    return None, ([_("Este plano foi calculado agora e pode ser diferente do que está na tela da otimização e na filial "
                     "fictícia: {why}", why=why)] if token and why else [])


def _address_changes(db: Session, results, prm, only: Optional[set] = None) -> dict:
    """O que sai e entra em cada bin dos endereços que o plano por endereço altera (`only` = só estes endereços)."""
    from services.bin_content_service import content_changes

    changes = {}
    for r in results:
        if r.applicable and r.status not in ("liberar", "orfao") and (only is None or r.id in only):
            own = r.own_level if r.own_level is not None else "own"
            changes[r.id] = (r.placement if r.placement else {own: dict(r.suggested or {})}, own)
    return content_changes(db, changes, prm)


def _build_plan(db: Session, qp, mode: str):
    filters = {k: qp.get(k, "") for k in SCOPE_KEYS}
    if not filters.get("branch_id"):
        raise ValueError(_("Selecione ao menos a filial do escopo."))
    ids = _scope_ids(db, filters)
    if mode == "pool":
        prm, basis, raw, errors = parse_pool_params(qp)
        if errors:
            raise ValueError(" ".join(errors))
        shown, note = _shown_run(db, qp, "pool", pool_scope(db, filters, raw)[0])
        if shown is not None:
            results, (locs, types, notes) = shown["results"], shown["view"]
        else:
            _slot_raw(qp, raw)
            _ids, (results, locs, types, notes), _sl = _pool_run(db, filters, prm, basis, raw)
        plan = build_pool_plan(results, locs, types, _scope_desc(db, filters), _pool_params_desc(db, raw), prm.unlimited,
                               _staging(raw), [] if prm.unlimited else pool_alerts(db, locs, results, _staging(raw)))
        plan.warnings = note + list(notes) + plan.warnings
    else:
        prm, raw, errors = parse_params(qp)
        if errors:
            raise ValueError(" ".join(errors))
        ids, donors = address_scope(db, filters, raw)
        shown, note = _shown_run(db, qp, "address", ids)
        if shown is not None:
            results, (summary, types) = shown["results"], shown["view"]
        else:
            results, summary, types = run(db, ids, prm, donors)
        changes = _address_changes(db, results, prm)
        plan = build_address_plan(results, summary, types, _scope_desc(db, filters), _address_params_desc(db, raw),
                                  changes, _staging(raw),
                                  address_alerts(db, results, lambda only: {l: changes[l] for l in only & set(changes)},
                                                 _staging(raw)))
        if summary.over:
            plan.warnings.insert(0, over_note(summary.over))
        if raw.get("bins_mode") == "unlimited":
            plan.warnings.insert(0, _("Recurso infinito: o plano pode usar bins que não existem hoje no escopo "
                                    "(providencie as bins a mais antes de executar; veja Bins por tipo)."))
        plan.warnings = note + plan.warnings
    return plan, filters, raw


def _plan_response(request: Request, db: Session, mode: str, fmt: str):
    qp = request.query_params
    back = ("/optimization/pool?" if mode == "pool" else "/optimization?") + urlencode([(k, v) for k, v in qp.multi_items() if k != "rt"])
    try:
        plan, filters, raw = _build_plan(db, qp, mode)
    except ValueError as exc:
        return redirect(back, str(exc), "danger")
    stamp = plan.created.strftime("%Y%m%d_%H%M")
    name = f"plano_{'pool' if mode == 'pool' else 'enderecos'}_{stamp}"
    if fmt == "xlsx":
        return Response(to_xlsx(plan), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f'attachment; filename="{name}.xlsx"'})
    if fmt == "pdf":
        return Response(to_pdf(plan), media_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="{name}.pdf"'})
    qs = str(qp)
    return render(request, "optimization/plan.html", plan=plan, mode=mode, qs=qs, back=back, filters=filters,
                  params=raw)


@router.get("/plan")
def address_plan(request: Request, db: Session = Depends(get_db)):
    return _plan_response(request, db, "address", "html")


@router.get("/plan.xlsx")
def address_plan_xlsx(request: Request, db: Session = Depends(get_db)):
    return _plan_response(request, db, "address", "xlsx")


@router.get("/plan.pdf")
def address_plan_pdf(request: Request, db: Session = Depends(get_db)):
    return _plan_response(request, db, "address", "pdf")


@router.get("/pool/plan")
def pool_plan(request: Request, db: Session = Depends(get_db)):
    return _plan_response(request, db, "pool", "html")


@router.get("/pool/plan.xlsx")
def pool_plan_xlsx(request: Request, db: Session = Depends(get_db)):
    return _plan_response(request, db, "pool", "xlsx")


@router.get("/pool/plan.pdf")
def pool_plan_pdf(request: Request, db: Session = Depends(get_db)):
    return _plan_response(request, db, "pool", "pdf")


def _branch_sku_report(db: Session, branch_id: int, raw: Mapping):
    """Relatório de SKUs de uma filial existente: histórico de saídas + onde cada SKU está hoje (saldo), com a
    caminhada estimada pelo endereço e as duas zonas de ouro (parâmetros da posição pela saída da tela)."""
    from models import PickHistory, Product
    from services.slotting import SLOT_DEFAULTS, address_geo, sku_report, slot_spec

    h = db.scalar(select(PickHistory).where(PickHistory.branch_id == branch_id))
    data = h.data if h else {}
    spec = slot_spec({**SLOT_DEFAULTS, **{k: raw.get(k) for k in SLOT_DEFAULTS if raw.get(k) is not None}, "slot": "1"})
    names, where = {}, {}
    skus = list((data or {}).get("skus") or {})
    for i in range(0, len(skus), 900):
        for sku, name in db.execute(select(Product.sku, Product.name).where(Product.sku.in_(skus[i:i + 900]))).all():
            names[sku] = name
    rows = list(db.execute(select(Product.sku, StorageLocation.id, StorageLocation.address)
                           .join(StockItem, StockItem.product_id == Product.id)
                           .join(StorageLocation, StorageLocation.id == StockItem.location_id)
                           .where(StorageLocation.branch_id == branch_id, StockItem.quantity > 0)))
    geo, _ref = address_geo(db, sorted({r[1] for r in rows}), spec) if rows else ({}, "")
    for sku, lid, addr in rows:
        g = geo.get(lid)
        where.setdefault(sku, []).append({"address": addr, "dist": g.walk_m if g else None,
                                          "golden": bool(g and g.golden), "walk": bool(g and g.walk_golden)})
    for lst in where.values():
        lst.sort(key=lambda w: (w["dist"] is None, w["dist"] or 0))
    return sku_report(data, names, where, spec["metric"])


@router.get("/slotting/skus")
def branch_sku_report(request: Request, db: Session = Depends(get_db)):
    qp = request.query_params
    bid = to_int(qp.get("branch_id"))
    br = db.get(Branch, bid) if bid else None
    if br is None:
        return redirect("/optimization", _("Escolha a filial para ver o relatório de SKUs."), "warning")
    q = urlencode([(k, v) for k, v in qp.multi_items()])
    return render(request, "slotting/skus.html", rep=_branch_sku_report(db, bid, qp), title=f"Filial {br.code} - {br.name}",
                  back=f"/optimization/pool?{q}", xlsx=f"/optimization/slotting/skus.xlsx?{q}")


@router.get("/slotting/routes")
def branch_route_simulator(request: Request, db: Session = Depends(get_db)):
    """Simulador de trajeto numa filial existente: a amostra de pedidos do histórico, com a caminhada estimada pelo
    endereço (sem planta). Cada SKU é buscado no endereço dele (saldo) mais perto da referência."""
    from models import PickHistory, Product
    from services.route_sim import Node, simulate
    from services.slotting import SLOT_DEFAULTS, address_geo, geo_dist, slot_spec

    qp = request.query_params
    bid = to_int(qp.get("branch_id"))
    br = db.get(Branch, bid) if bid else None
    if br is None:
        return redirect("/simulator", _("Escolha a filial para simular os trajetos."), "warning")
    q = urlencode([(k, v) for k, v in qp.multi_items()])
    ctx = dict(title=f"Filial {br.code} - {br.name}", back=f"/optimization/pool?{q}", svg="", rows=[], sel=None, link="",
               ref_label="", how="", dist_note=_("Distância estimada pelo endereço (corredores × distância entre corredores + "
                                               "estantes × frente), como na posição pela saída."))
    h = db.scalar(select(PickHistory).where(PickHistory.branch_id == bid))
    sample = (h.data or {}).get("sample") if h else None
    if not sample:
        return render(request, "slotting/routes.html", **ctx, sim={}, error=(
            _("O simulador usa a amostra de pedidos do histórico de saídas da filial (aba Pedidos). Envie o histórico — se "
            "ele foi enviado antes desta versão, envie de novo.")))
    from routers.layout import _plan_scope, _plan_qs, branch_route_setup

    _br, wid, wlabel = _plan_scope(db, bid, qp.get("warehouse_id"))
    lsample, lnodes, lstart, lref, g, _err = branch_route_setup(db, bid, wid)
    if g is not None:  # planta desenhada: distância pelos corredores e as rotas desenhadas na planta
        return _layout_routes(request, ctx, g, sample, lnodes, lstart, lref, qp, f"{_plan_qs(br, wid)}", wlabel)
    ctx.update(plan_link=f"/layout/plan?{_plan_qs(br, wid)}",
               dist_note=ctx["dist_note"] + _(" Desenhe a planta da filial para medir pelos corredores reais e ver as rotas."))
    spec = slot_spec({**SLOT_DEFAULTS, **{k: qp.get(k) for k in SLOT_DEFAULTS if qp.get(k) is not None}, "slot": "1"})
    rows = list(db.execute(select(Product.sku, StorageLocation.id, StorageLocation.address)
                           .join(StockItem, StockItem.product_id == Product.id)
                           .join(StorageLocation, StorageLocation.id == StockItem.location_id)
                           .where(StorageLocation.branch_id == bid, StockItem.quantity > 0)))
    geo, ref = address_geo(db, sorted({r[1] for r in rows}), spec) if rows else ({}, "")
    by_addr = {}
    nodes: dict[str, list] = {}
    for sku, lid, addr in rows:
        g = geo.get(lid)
        if g is None:
            continue
        by_addr[addr] = g
        nodes.setdefault(sku, []).append(Node(key=addr, gx=0, gy=0, zone=0, aisle=g.aisle_idx, along=g.x_m * 100,
                                              cross=g.y_m * 100))
    start = Node(key="REF", gx=0, gy=0)

    def d(a, b):  # cm
        if a.key == "REF" and b.key == "REF":
            return 0.0
        if a.key == "REF" or b.key == "REF":
            return by_addr[(b if a.key == "REF" else a).key].walk_m * 100
        return geo_dist(by_addr[a.key], by_addr[b.key]) * 100

    from services.route_sim import add_times, day_rows, time_params

    tp = time_params(qp)
    sim = add_times(simulate(sample, nodes, start, d, batch=tp["t_batch"], release=qp.get("t_release") == "1", tp=tp), tp)
    ctx.update(keep=[(k, v) for k, v in qp.multi_items() if not k.startswith("t_")], rows=day_rows(sorted(sim["rows"], key=lambda r: -r["list_m"]), qp.get("day"))[:500],
               day_link="?" + urlencode([(k, v) for k, v in qp.multi_items() if k not in ("day", "order")]) + "&", ref_label=_("ponta do corredor {ref}", ref=ref),
               how=_("letras por rua") + (_(" em serpentina") if spec.get("serpentine") else "") if spec.get("rows")
               else _("uma letra por corredor"))
    return render(request, "slotting/routes.html", **ctx, sim=sim, error="" if sim["orders"] else
                  _("Nenhum pedido da amostra tem SKUs com saldo nesta filial."))


def _layout_routes(request: Request, ctx: dict, g, sample, nodes, start, ref, qp, plan_qs: str, wlabel: str):
    """Simulador de trajeto da filial com planta desenhada (mesma tela do projeto de filial nova)."""
    from services.branch_layout import svg as layout_svg
    from services.route_sim import path_points, simulate

    q_no_order = urlencode([(k, v) for k, v in qp.multi_items() if k != "order"])
    ctx.update(link=f"/optimization/slotting/routes?{q_no_order}&",
               day_link="/optimization/slotting/routes?" + urlencode([(k, v) for k, v in qp.multi_items() if k not in ("day", "order")]) + "&",
               walk3d=f"/layout/plan/3d?{plan_qs}&walk=1&",
               ref_label=f"{ref['label']} (planta, {wlabel})", how="planta desenhada",
               dist_note=_("Distância pelo menor caminho na planta desenhada: pelos corredores (respeitando a mão única), "
                         "saindo pela ponta da fileira ou por uma passagem para trocar de corredor, contornando fileiras e "
                         "obstáculos."),
               plan_link=f"/layout/plan?{plan_qs}")
    from services.route_sim import BATCH_COLOR, add_times, day_rows, time_params, trip_of

    tp = time_params(qp)
    sim = add_times(simulate(sample, nodes, start, batch=tp["t_batch"], release=qp.get("t_release") == "1", tp=tp), tp)
    ctx["keep"] = [(k, v) for k, v in qp.multi_items() if not k.startswith("t_")]
    if not sim["orders"]:
        return render(request, "slotting/routes.html", **ctx, sim={}, error=_("Nenhum pedido da amostra tem SKUs com saldo "
                      "em estantes da planta."))
    rows = day_rows(sorted(sim["rows"], key=lambda r: -r["list_m"]), qp.get("day")) or \
        sorted(sim["rows"], key=lambda r: -r["list_m"])
    chosen = qp.get("order") or rows[0]["order"]
    one = simulate([o for o in sample if o[0] == chosen], nodes, start, keep_routes={chosen})
    sel = next((r for r in rows if r["order"] == chosen), None)
    svg = ""
    if sel and one.get("routes", {}).get(chosen):
        fs = max(g.data["L"], g.data["W"]) / 70
        overlay = []
        for kind, color, dash in (("list", "#d62728", ""), ("s", "#2f6db5", "2 3"), ("opt", "#1a9850", "6 4")):
            pts = path_points(one["routes"][chosen][kind], start)
            overlay.append(f'<polyline points="{" ".join(f"{x:.0f},{y:.0f}" for x, y in pts)}" fill="none" stroke="{color}" '
                           f'stroke-width="{3 if kind == "list" else 2.5}" vector-effect="non-scaling-stroke" '
                           f'stroke-linejoin="round" opacity=".85"' + (f' stroke-dasharray="{dash}"' if dash else "") + '/>')
        trip = trip_of(sim, chosen)
        if trip:  # lote: o trajeto inteiro (todos os pedidos dele), por baixo das rotas do pedido
            pts = path_points(trip["route"], start)
            overlay.insert(0, f'<polyline points="{" ".join(f"{x:.0f},{y:.0f}" for x, y in pts)}" fill="none" '
                              f'stroke="{BATCH_COLOR}" stroke-width="6" vector-effect="non-scaling-stroke" '
                              f'stroke-linejoin="round" opacity=".35"/>')
            mine = {n.key for n in one["routes"][chosen]["list"]}
            for n in trip["route"]:
                if n.key not in mine:
                    overlay.append(f'<circle cx="{n.gx:.0f}" cy="{n.gy:.0f}" r="{fs * 0.4:.0f}" fill="{BATCH_COLOR}" '
                                   f'stroke="#fff"><title>{html.escape(n.key)}</title></circle>')
        for i, n in enumerate(one["routes"][chosen]["list"], start=1):
            overlay.append(f'<circle cx="{n.gx:.0f}" cy="{n.gy:.0f}" r="{fs * 0.55:.0f}" fill="#d62728" stroke="#fff"/>'
                           f'<text x="{n.gx:.0f}" y="{n.gy + fs * 0.25:.0f}" font-size="{fs * 0.7:.0f}" fill="#fff" '
                           f'text-anchor="middle" font-weight="bold">{i}<title>{html.escape(n.key)}</title></text>')
        svg = layout_svg(g).replace("</svg>", "".join(overlay) + "</svg>")
    return render(request, "slotting/routes.html", **{**ctx, "svg": svg, "rows": rows[:500], "sel": sel,
                                                      "trip": trip_of(sim, chosen)}, sim=sim, error="")


@router.get("/slotting/skus.xlsx")
def branch_sku_report_xlsx(request: Request, db: Session = Depends(get_db)):
    from routers.site import _attachment
    from services.slotting import sku_report_xlsx

    qp = request.query_params
    bid = to_int(qp.get("branch_id"))
    br = db.get(Branch, bid) if bid else None
    if br is None:
        return redirect("/optimization", _("Escolha a filial."), "warning")
    return Response(sku_report_xlsx(_branch_sku_report(db, bid, qp), f"Filial {br.code} - {br.name}"),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": _attachment(f"skus_popularidade_{br.code}.xlsx")})


@router.post("/slotting/history/delete")
def delete_history(form: FormData = Depends(form_data), db: Session = Depends(get_db)):
    from models import PickHistory

    back = str(form.get("back") or "/optimization")
    back = back if back.startswith(("/optimization", "/imports/history")) else "/optimization"
    h = db.scalar(select(PickHistory).where(PickHistory.branch_id == to_int(form.get("branch_id"))))
    if h is not None:
        db.delete(h)
        db.commit()
    return redirect(back, _("Histórico de saídas removido."), "secondary")

