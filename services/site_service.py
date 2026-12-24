"""Projeto de filial nova: configuração (JSON do projeto), carga da demanda/estruturas do banco, execução,
exportação para Excel e geração do cadastro da filial (endereços, níveis e bins) a partir do plano."""
from __future__ import annotations

import copy

from decimal import Decimal
from typing import Mapping, Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from models import (
    BayStructure,
    BinType,
    Branch,
    LocationBin,
    Product,
    ShelfLevel,
    StockItem,
    StorageLocation,
    StructureType,
    Warehouse,
)
from services.bin_optimizer import BASES, OBJECTIVES, BinSpec, ProductUnit, canonical_objective
from services.file_reader import parse_decimal
from services.material_service import NO_PACK, branch_materials, own_material, pack_condition, product_conditions
from services.optimization_service import load_types
from services.site_planner import (
    CAP_ALIGN,
    ORIENTATIONS,
    SITE_OBJECTIVES,
    ZONE_ORIENTATIONS,
    STRUCT_MODES,
    Building,
    Demand,
    SiteParams,
    SitePlan,
    StructureSpec,
    Obstacle,
    SECTOR_PLACES,
    SectorSpec,
    ZoneSpec,
    plan_site,
)
from services.i18n import N_, _

BUILDING_FIELDS = (  # chave, rótulo, padrão, mínimo
    ("length_m", "Comprimento (m)", "", 1),
    ("width_m", "Largura (m)", "", 1),
    ("clear_height_m", N_("Pé-direito útil (m)"), "", 1),
    ("aisle_m", N_("Largura dos corredores (m)"), "3", 0.5),
    ("wall_gap_m", N_("Afastamento das paredes (m)"), "0,3", 0),
    ("front_reserved_m", N_("Faixa reservada na frente — docas/expedição (m)"), "0", 0),
    ("back_reserved_m", N_("Faixa reservada no fundo (m)"), "0", 0),
    ("cross_aisles", N_("Corredores transversais (qtd.)"), "0", 0),
    ("cross_aisle_m", N_("Largura dos transversais (m)"), "2", 0),
    ("avenue_m", N_("Largura das avenidas entre zonas (m)"), "2", 0),
)
DEFAULT_CONFIG = {
    # "have_building": "1" = o imóvel existe (medidas informadas, como sempre foi); "" = o sistema sugere o tamanho
    # (o menor que comporta a demanda) e guarda em "suggested"; "ratio" = comprimento ÷ largura buscado
    "building": {k: d for k, _x, d, _x in BUILDING_FIELDS} | {"have_building": "1", "ratio": "2", "orientation": "auto", "end_caps": "1", "cap_align": "row", "address_mode": "aisle", "serpentine": "", "propose": "",
                                                          "zones": [], "obstacles": [], "sectors": []},
    "structures": {},
    "demand": {"source": "catalog", "branch_id": "", "warehouse_id": "", "sku": "", "material": "", "pack": "", "basis": "max", "growth": "0",
               "factor": "100", "unitization": "off"},
    "params": {"objective": "modules", "bin_objective": "min_volume", "fill_limit": "85", "rotation": "upright",
               "single_type": "1", "weight": "1", "level_fill": "100", "top_gap_cm": "5", "side_gap_cm": "0",
               "types": [], "time_limit": "15", "tl_unlimited": "", "priority": ["", "", ""],
               "t_v": "1", "t_gold": "5"},
    # posição dos SKUs: popularidade (auto = pedidos > coluna Saída), medida, ponto de referência, peso da zona de
    # ouro (metros de caminhada que ela vale) e itens que saem juntos lado a lado
    "slotting": {"on": "1", "source": "auto", "metric": "lines", "ref": "auto", "ref_x": "", "ref_y": "",
                 "golden_m": "5", "affinity": "1", "walk_m": ""},
}
SLOT_SOURCES = {"auto": N_("Automático (histórico de pedidos; senão a coluna Saída)"), "orders": N_("Histórico de pedidos"),
                "column": N_("Coluna Saída da aba SKUs"), "max": N_("Quantidade planejada (max level) — aproximação")}
SLOT_METRICS = {"lines": N_("Linhas de pedido (visitas ao endereço)"), "units": N_("Unidades")}


def _num(raw, label: str, errors: list, default: Optional[float] = None, lo: Optional[float] = None,
         hi: Optional[float] = None, required: bool = False) -> Optional[float]:
    try:
        v = parse_decimal(str(raw or "").strip())
    except ValueError:
        errors.append(_("{label}: número inválido.", label=label))
        return default
    if v is None:
        if required:
            errors.append(_("{label}: obrigatório.", label=label))
        return default
    f = float(v)
    if lo is not None and f < lo:
        errors.append(_("{label}: mínimo {lo}.", label=label, lo=f"{lo:g}"))
    if hi is not None and f > hi:
        errors.append(_("{label}: máximo {hi}.", label=label, hi=f"{hi:g}"))
    return f


def merged(config: Optional[dict]) -> dict:
    """Configuração do projeto com os padrões preenchidos (projetos antigos continuam abrindo)."""
    cfg = config or {}
    out = {}
    for sec, dflt in DEFAULT_CONFIG.items():
        if isinstance(dflt, dict) and sec != "structures":
            out[sec] = {**dflt, **(cfg.get(sec) or {})}
        else:
            out[sec] = dict(cfg.get(sec) or {})
    out["items"] = list(cfg.get("items") or [])  # SKUs enviados por arquivo (fonte "upload")
    out["import_mapping"] = dict(cfg.get("import_mapping") or {})  # colunas da última importação
    out["orders"] = dict(cfg.get("orders") or {})  # resumo do histórico de pedidos (popularidade e pares)
    out["sku_packs"] = dict(cfg.get("sku_packs") or {})  # aba Embalagens dos SKUs: {sku: [embalagem]}
    out["fences"] = list(cfg.get("fences") or [])  # aba Cercas: vão para a planta da filial criada (m e °C)
    return out


def config_from_form(form: Mapping) -> dict:
    """Lê o formulário da tela do projeto (checkbox ausente = desligado)."""
    on = lambda k: "1" if str(form.get(k) or "").lower() in {"1", "on", "true"} else ""  # noqa: E731
    cfg = merged(None)
    for k, *_x in BUILDING_FIELDS:
        cfg["building"][k] = str(form.get(f"b_{k}") or "").strip()
    cfg["building"]["have_building"] = on("b_have_building")
    cfg["building"]["ratio"] = str(form.get("b_ratio") or "").strip()
    cfg["building"]["orientation"] = form.get("b_orientation") if form.get("b_orientation") in ORIENTATIONS else "auto"
    cfg["building"]["end_caps"] = on("b_end_caps")
    cfg["building"]["cap_align"] = form.get("b_cap_align") if form.get("b_cap_align") in CAP_ALIGN else "row"
    cfg["building"]["address_mode"] = "row" if form.get("b_address_mode") == "row" else "aisle"
    cfg["building"]["serpentine"] = on("b_serpentine")
    cfg["building"]["propose"] = on("b_propose")  # proposta de disposição (rearranjo) no resultado
    zones = []
    for zi in (form.getlist("z_idx") if hasattr(form, "getlist") else []):
        ori = form.get(f"z_ori_{zi}")
        sts = form.getlist(f"z_st_{zi}") if hasattr(form, "getlist") else []
        zones.append({"name": str(form.get(f"z_name_{zi}") or "").strip()[:40],
                      "length_m": str(form.get(f"z_len_{zi}") or "").strip(),
                      "orientation": ori if ori in ZONE_ORIENTATIONS else "along",
                      "aisle_m": str(form.get(f"z_aisle_{zi}") or "").strip(),
                      "cross_aisles": str(form.get(f"z_cross_{zi}") or "").strip(),
                      "x_m": str(form.get(f"z_x_{zi}") or "").strip(),
                      "y_m": str(form.get(f"z_y_{zi}") or "").strip(),
                      "width_m": str(form.get(f"z_wid_{zi}") or "").strip(),
                      "structures": [x for x in sts if str(x).isdigit()]})
    cfg["building"]["zones"] = zones
    obs = []
    for oi in (form.getlist("o_idx") if hasattr(form, "getlist") else []):
        row = {k: str(form.get(f"o_{k}_{oi}") or "").strip() for k in ("name", "x_m", "y_m", "length_m", "width_m")}
        if any(row[k] for k in ("x_m", "y_m", "length_m", "width_m")):
            row["name"] = row["name"][:40]
            obs.append(row)
    cfg["building"]["obstacles"] = obs
    secs = []
    for si in (form.getlist("sec_idx") if hasattr(form, "getlist") else []):
        row = {k: str(form.get(f"sec_{k}_{si}") or "").strip()
               for k in ("name", "area_m2", "min_side_m", "place", "x_m", "y_m", "length_m", "width_m")}
        if row["area_m2"] or row["name"] or row["length_m"]:
            row["name"] = row["name"][:40]
            row["place"] = row["place"] if row["place"] in SECTOR_PLACES else "auto"
            secs.append(row)
    cfg["building"]["sectors"] = secs
    src, met = form.get("slot_source"), form.get("slot_metric")
    cfg["slotting"] = {"on": on("slot_on"), "source": src if src in SLOT_SOURCES else "auto",
                       "metric": met if met in SLOT_METRICS else "lines",
                       "ref": str(form.get("slot_ref") or "auto")[:60],
                       "ref_x": str(form.get("slot_ref_x") or "").strip(), "ref_y": str(form.get("slot_ref_y") or "").strip(),
                       "golden_m": str(form.get("slot_golden_m") or "").strip(), "affinity": on("slot_affinity"),
                       "walk_m": str(form.get("slot_walk_m") or "").strip()}
    sids = form.getlist("s_id") if hasattr(form, "getlist") else []
    for sid in sids:
        mode = form.get(f"s_mode_{sid}")
        cfg["structures"][str(sid)] = {
            "mode": mode if mode in STRUCT_MODES else "off",
            "qty": str(form.get(f"s_qty_{sid}") or "").strip(),
            "min_qty": str(form.get(f"s_min_{sid}") or "").strip(),
            "max_qty": str(form.get(f"s_max_{sid}") or "").strip(),
        }
    for k in ("branch_id", "warehouse_id", "sku", "material", "pack", "growth", "factor"):
        cfg["demand"][k] = str(form.get(f"d_{k}") or "").strip()
    cfg["demand"]["basis"] = form.get("d_basis") if form.get("d_basis") in BASES else "stock"
    cfg["demand"]["source"] = "upload" if form.get("d_source") == "upload" else "catalog"
    cfg["demand"]["unitization"] = form.get("d_unitization") if form.get("d_unitization") in ("off", "cases", "full") else "off"
    p = cfg["params"]
    p["objective"] = form.get("p_objective") if form.get("p_objective") in SITE_OBJECTIVES else "modules"
    p["priority"] = [form.get(f"p_prio{i}") or "" for i in (2, 3, 4)]
    p["bin_objective"] = form.get("p_bin_objective") if form.get("p_bin_objective") in OBJECTIVES else "min_volume"
    p["rotation"] = "any" if form.get("p_rotation") == "any" else "upright"
    for k in ("fill_limit", "level_fill", "top_gap_cm", "side_gap_cm", "time_limit", "t_v", "t_gold"):
        p[k] = str(form.get(f"p_{k}") or "").strip()
    p["single_type"], p["weight"] = on("p_single_type"), on("p_weight")
    p["tl_unlimited"] = on("p_tl_unlimited")
    types = form.getlist("p_types") if hasattr(form, "getlist") else []
    p["types"] = [t for t in types if str(t).isdigit()]
    return cfg


def parse_config(cfg: dict) -> tuple[Building, dict, SiteParams, list[str]]:
    """Valida a configuração. Retorna (imóvel, modos das estruturas, parâmetros, erros)."""
    errors: list[str] = []
    bc = cfg["building"]
    labels = {k: lab for k, lab, _x, _x in BUILDING_FIELDS}
    have = has_building(bc)
    req = {"length_m", "width_m", "clear_height_m"} if have else {"clear_height_m"}
    vals = {k: _num(bc.get(k), labels[k], errors, default=float(parse_decimal(d) or 0) if d else 0.0, lo=mn,
                    required=k in req)
            for k, _x, d, mn in BUILDING_FIELDS}
    if not have:  # sem o imóvel: as medidas são as sugeridas (busca do tamanho); as informadas são fixas/limite
        sg = bc.get("suggested") or {}
        if sg.get("length_m") and sg.get("width_m"):
            vals["length_m"], vals["width_m"] = float(sg["length_m"]), float(sg["width_m"])
        else:
            errors.append(_("Sem o imóvel: use Salvar e otimizar para o sistema sugerir o tamanho do imóvel."))
    b = Building(length_m=vals["length_m"] or 0, width_m=vals["width_m"] or 0,
                 clear_height_m=vals["clear_height_m"] or 0, aisle_m=vals["aisle_m"] or 0,
                 wall_gap_m=vals["wall_gap_m"] or 0, front_reserved_m=vals["front_reserved_m"] or 0,
                 back_reserved_m=vals["back_reserved_m"] or 0, cross_aisles=int(vals["cross_aisles"] or 0),
                 cross_aisle_m=vals["cross_aisle_m"] or 0, orientation=bc.get("orientation") or "auto",
                 end_caps=bool(bc.get("end_caps")), avenue_m=vals["avenue_m"] or 0,
                 cap_align=bc.get("cap_align") if bc.get("cap_align") in CAP_ALIGN else "row",
                 address_mode="row" if bc.get("address_mode") == "row" else "aisle",
                 serpentine=bool(bc.get("serpentine")))
    for i, zc in enumerate(bc.get("zones") or [], start=1):
        name = zc.get("name") or _("Zona {i}", i=i)
        ln = _num(zc.get("length_m"), _("{name}: comprimento", name=name), errors, None, lo=0.5)
        al = _num(zc.get("aisle_m"), _("{name}: largura do corredor", name=name), errors, None, lo=0.5)
        cr = _num(zc.get("cross_aisles"), _("{name}: corredores transversais", name=name), errors, 0, lo=0)
        zx = _num(zc.get("x_m"), f"{name}: X", errors, None, lo=0)
        zy = _num(zc.get("y_m"), f"{name}: Y", errors, None, lo=0)
        zw = _num(zc.get("width_m"), _("{name}: largura em Y", name=name), errors, None, lo=0.5)
        if (zx is None) != (zy is None):
            errors.append(_("{name}: informe X e Y juntos (ou deixe os dois vazios para empilhar a zona).", name=name))
        b.zones.append(ZoneSpec(length_m=ln, orientation=zc.get("orientation") if zc.get("orientation") in ZONE_ORIENTATIONS
                                else "along", aisle_m=al, cross_aisles=int(cr or 0),
                                structures={int(x) for x in zc.get("structures") or [] if str(x).isdigit()} or None,
                                name=name, x_m=zx, y_m=zy, width_m=zw))
    for i, oc in enumerate(bc.get("obstacles") or [], start=1):
        name = oc.get("name") or _("Obstáculo {i}", i=i)
        vals_o = {k: _num(oc.get(k), f"{name}: {lab}", errors, None, lo=0, required=True)
                  for k, lab in (("x_m", "X"), ("y_m", "Y"), ("length_m", "comprimento"), ("width_m", "largura"))}
        if any(v is None for v in vals_o.values()):
            continue
        if vals_o["length_m"] <= 0 or vals_o["width_m"] <= 0:
            errors.append(_("{name}: comprimento e largura devem ser maiores que zero.", name=name))
            continue
        if b.length_m and b.width_m and (vals_o["x_m"] + vals_o["length_m"] > b.length_m + 1e-6
                                         or vals_o["y_m"] + vals_o["width_m"] > b.width_m + 1e-6):
            errors.append(_("{name}: fica fora do imóvel ({length_m} × {width_m} m).", name=name, length_m=f"{b.length_m:g}", width_m=f"{b.width_m:g}"))
            continue
        b.obstacles.append(Obstacle(name, **vals_o))
    for i, sc in enumerate(bc.get("sectors") or [], start=1):
        name = sc.get("name") or _("Setor {i}", i=i)
        place = sc.get("place") if sc.get("place") in SECTOR_PLACES else "auto"
        if place == "fixed":
            v = {k: _num(sc.get(k), f"{name}: {lab}", errors, None, lo=0, required=True)
                 for k, lab in (("x_m", "X"), ("y_m", "Y"), ("length_m", "comprimento"), ("width_m", "largura"))}
            if any(x is None for x in v.values()):
                continue
            if v["length_m"] <= 0 or v["width_m"] <= 0:
                errors.append(_("{name}: comprimento e largura devem ser maiores que zero.", name=name))
                continue
            if b.length_m and b.width_m and (v["x_m"] + v["length_m"] > b.length_m + 1e-6
                                             or v["y_m"] + v["width_m"] > b.width_m + 1e-6):
                errors.append(_("{name}: fica fora do imóvel ({length_m} × {width_m} m).", name=name, length_m=f"{b.length_m:g}", width_m=f"{b.width_m:g}"))
                continue
            b.sectors.append(SectorSpec(name, v["length_m"] * v["width_m"], 0.0, "fixed", **v))
            continue
        area = _num(sc.get("area_m2"), _("{name}: área", name=name), errors, None, lo=0.5, required=True)
        side = _num(sc.get("min_side_m"), _("{name}: lado mínimo", name=name), errors, 2.0, lo=0)
        if area is None:
            continue
        b.sectors.append(SectorSpec(name, area, side if side is not None else 2.0, place))
    positioned = [z for z in b.zones if z.positioned]
    if positioned:  # zonas em qualquer lugar do imóvel
        if len(positioned) != len(b.zones):
            errors.append(_("Zonas posicionadas: informe X e Y em todas as zonas (ou em nenhuma, para empilhá-las a partir "
                          "da frente com avenidas)."))
        else:
            from services.site_planner import _overlap, zone_rects

            for z in b.zones:
                if not z.length_m:
                    errors.append(_("{name}: zona posicionada precisa do comprimento em X.", name=z.name))
                elif b.length_m and b.width_m and (z.x_m >= b.length_m or z.y_m >= b.width_m
                                                   or z.x_m + z.length_m > b.length_m + 1e-6
                                                   or (z.width_m and z.y_m + z.width_m > b.width_m + 1e-6)):
                    errors.append(_("{name}: fica fora do imóvel ({length_m} × {width_m} m).", name=z.name, length_m=f"{b.length_m:g}", width_m=f"{b.width_m:g}"))
            if not errors and b.length_m and b.width_m:
                rects = zone_rects(b)
                for i in range(len(rects)):
                    for j in range(i + 1, len(rects)):
                        if _overlap(rects[i], rects[j]):
                            errors.append(_("As zonas {v} e {v2} se sobrepõem.", v=b.zones[i].name, v2=b.zones[j].name))
    else:
        if len(b.zones) == 1:
            errors.append(_("Com zonas empilhadas, informe ao menos duas (uma zona só é o mesmo que não usar zonas); "
                          "para uma zona só, informe X e Y."))
        if b.zones and b.avenue_m <= 0:
            errors.append(_("Com zonas, a largura das avenidas entre elas deve ser maior que zero."))
    modes = {}
    for sid, sc in cfg["structures"].items():
        mode = sc.get("mode") if sc.get("mode") in STRUCT_MODES else "off"
        qty = _num(sc.get("qty"), _("Quantidade fixa ({sid})", sid=sid), errors, 0, lo=0)
        mn = _num(sc.get("min_qty"), _("Mínimo ({sid})", sid=sid), errors, 0, lo=0)
        mx = _num(sc.get("max_qty"), _("Máximo ({sid})", sid=sid), errors, None, lo=0)
        if mode == "fixed" and not qty:
            errors.append(_("Estrutura com quantidade fixa: informe a quantidade (ou use \"Otimizar quantidade\")."))
        if mode == "auto" and mx is not None and mn and mn > mx:
            errors.append(_("Estrutura: o mínimo é maior que o máximo."))
        modes[int(sid)] = {"mode": mode, "qty": int(qty or 0), "min_qty": int(mn or 0),
                           "max_qty": int(mx) if mx is not None else None}
    p = cfg["params"]
    prm = SiteParams(
        objective=p.get("objective") if p.get("objective") in SITE_OBJECTIVES else "modules",
        priority=[c for c in (p.get("priority") or []) if c in SITE_OBJECTIVES] or None,
        bin_objective=canonical_objective(p.get("bin_objective")) if p.get("bin_objective") in OBJECTIVES else "min_volume",
        walk_speed=_num(p.get("t_v"), _("Velocidade de caminhada"), errors, 1, 0.1, 5) or 1.0,
        gold_s=_num(p.get("t_gold"), _("Tempo extra fora da zona de ouro"), errors, 5, 0, 600) or 0.0,
        quick=bool(p.get("_quick")),
        fill_limit=(_num(p.get("fill_limit"), _("Taxa máxima de enchimento das bins"), errors, 85, 5, 100) or 85) / 100,
        rotation="any" if p.get("rotation") == "any" else "upright",
        single_type=bool(p.get("single_type")),
        enforce_weight=bool(p.get("weight")),
        growth=(_num(cfg["demand"].get("growth"), _("Margem de crescimento"), errors, 0, 0, 1000) or 0) / 100,
        level_fill=(_num(p.get("level_fill"), _("Aproveitamento da frente do nível"), errors, 100, 10, 100) or 100) / 100,
        top_gap_cm=_num(p.get("top_gap_cm"), _("Folga acima da bin"), errors, 5, 0) or 0,
        side_gap_cm=_num(p.get("side_gap_cm"), _("Folga entre bins"), errors, 0, 0) or 0,
        allowed_types={int(t) for t in p.get("types") or [] if str(t).isdigit()} or None,
        # sem limite (None): a solução do solver a qualquer custo — cada critério vai até provar o ótimo
        time_limit=None if p.get("tl_unlimited") else (_num(p.get("time_limit"), _("Tempo limite"), errors, 15, 1, 3600) or 15),
    )
    if b.length_m and b.width_m and b.front_reserved_m + b.back_reserved_m >= max(b.length_m, b.width_m):
        errors.append(_("As faixas reservadas ocupam todo o imóvel."))
    return b, modes, prm, errors


def has_building(bc: dict) -> bool:
    """O usuário já tem o imóvel (medidas informadas)? Projeto antigo, sem a chave: sim, como sempre foi."""
    return bool(bc.get("have_building", "1"))


def structure_specs(db: Session, modes: dict) -> list[StructureSpec]:
    from services.doors import door_of
    from services.structure_kinds import beam_of, column_of, kind_of

    out = []
    sts = list(db.scalars(select(StructureType).order_by(StructureType.code)))
    kinds = {st.id: kind_of(db, st) for st in sts}  # condição de armazenagem e porta vêm do tipo de estrutura
    for st in sts:
        md = modes.get(st.id, {"mode": "off", "qty": 0, "min_qty": 0, "max_qty": None})
        out.append(StructureSpec(st.id, st.code, st.name, float(st.width), float(st.depth), float(st.height),
                                 int(st.levels), float(st.level_height),
                                 float(st.max_load) if st.max_load is not None else None,
                                 float(st.cost) if st.cost is not None else None, **md,
                                 golden_from=float(st.golden_from) if st.golden_from is not None else None,
                                 golden_to=float(st.golden_to) if st.golden_to is not None else None,
                                 base=float(st.first_level_cm or 0), kind=st.kind or "",
                                 level_hs=st.vaos() if st.level_heights else None,
                                 condition=(kinds[st.id].condition or "") if kinds[st.id] is not None else "",
                                 door=door_of(kinds[st.id]),
                                 beam=beam_of(db, st, kinds[st.id]),
                                 **dict(zip(("col", "share"), column_of(db, st, kinds[st.id])))))
    return out


def open_types_for_plan(types: dict[int, BinSpec]) -> tuple[dict[int, BinSpec], str]:
    """Projeto de filial nova: os níveis ainda não existem, então a bin aberta em cima vale com o MÁXIMO acima da
    borda do tipo — a carga sobe até ele e o nível precisa comportar a bin + esse máximo (+ a folga). Sem o máximo,
    a carga fica na altura da bin. Retorna (tipos, observação)."""
    from dataclasses import replace

    out, used, no_max = dict(types), [], []
    for t, b in types.items():
        if not (b.open_top and b.has_dims):
            continue
        if b.over_cm:
            out[t] = replace(b, unit_h=b.h + b.over_cm)
            used.append(f"{b.code} +{b.over_cm:g} cm")
        else:
            no_max.append(b.code)
    parts = []
    if used:
        parts.append(_("Bins abertas em cima: a carga passa da borda ({v}); os níveis comportam a bin + a carga.", v=", ".join(used)))
    if no_max:
        parts.append(_("Bins abertas sem máximo acima da borda ({v}): no projeto a carga fica na altura da bin (informe o máximo no cadastro do tipo).", v=", ".join(no_max)))
    return out, " ".join(parts)


def parents_of(db: Session, types: dict[int, BinSpec]) -> dict:
    out = {}
    for bt in db.scalars(select(BinType).where(BinType.parent_id.is_not(None))):
        if bt.is_fraction and bt.parent_id in types:
            out[bt.id] = (types[bt.parent_id], bt.per_parent)
    return out


def grids_of(db: Session) -> dict:
    """Grade de cada compartimento (para o 3D): tipo -> (colunas, fileiras, espessura da divisória em cm)."""
    return {bt.id: (*bt.grid, float(bt.div_thick or 0))
            for bt in db.scalars(select(BinType).where(BinType.parent_id.is_not(None))) if bt.is_fraction}


def _factor(dc: dict) -> float:
    try:
        return float(parse_decimal(str(dc.get("factor") or "100")) or 100) / 100
    except ValueError:
        return 1.0


def unit_mode(dc: dict) -> str:
    """Unitização do projeto (aba Demanda): "off" (padrão) | "cases" | "full"."""
    m = (dc or {}).get("unitization")
    return m if m in ("off", "cases", "full") else "off"


def load_uploaded_demand(db: Session, items: list[dict], dc: dict,
                         sku_packs: Optional[dict] = None) -> tuple[list[Demand], list[str]]:
    """Demanda a partir dos SKUs enviados no arquivo do projeto (dados da filial NOVA).
    Dimensões/peso/nome vazios vêm do cadastro de produtos quando o SKU existe nele."""
    notes: list[str] = []
    basis = dc.get("basis") if dc.get("basis") in BASES else "stock"
    factor = _factor(dc)
    term = (dc.get("sku") or "").strip().casefold()
    mat = (dc.get("material") or "").strip()
    skus = [it["sku"] for it in items]
    cat = {}
    for i in range(0, len(skus), 900):
        for p in db.scalars(select(Product).where(Product.sku.in_(skus[i:i + 900]))):
            cat[p.sku] = p
    f = lambda v: float(v) if v is not None else None  # noqa: E731
    from services.packaging import ALL, catalogs, item_packs, load_products

    mode = unit_mode(dc)
    ref = int(dc["branch_id"]) if str(dc.get("branch_id") or "").isdigit() else ALL  # embalagens da filial de referência
    own = branch_materials(db, [p.id for p in cat.values()]) if ref != ALL else {}  # tipo de material na filial de referência
    models, pallets = catalogs(db)
    withpk = load_products(db, [p.id for p in cat.values()]) if mode != "off" else {}
    pack = str(dc.get("pack") or "").strip()
    cond = pack_condition(pack)
    pack_ok = None
    if cond is not None:
        ids = [p.id for p in cat.values()]
        pack_ok = {i for k in range(0, len(ids), 900) for i in db.scalars(select(Product.id).where(Product.id.in_(ids[k:k + 900]), cond))}
    out, no_level, from_cat, sug_q, sug_p = [], 0, 0, 0, 0
    for it in items:
        p = cat.get(it["sku"])
        name = it.get("name") or (p.name if p else "")
        material = it.get("material") or (own.get(p.id, {}).get(ref) or p.material_type if p else "") or ""
        if term and term not in it["sku"].casefold() and term not in name.casefold():
            continue
        if mat and ((mat == "__none__" and material) or (mat != "__none__" and material != mat)):
            continue
        if pack_ok is not None and (p.id if p else None) not in pack_ok and not (pack == NO_PACK and p is None):
            continue  # filtro de embalagem: vale o cadastro do produto (sem cadastro = sem embalagem)
        q = it.get("stock") or 0.0
        if basis != "stock":
            lvl = it.get(basis)
            if lvl:
                q = max(lvl, q)
            elif q > 0:
                no_level += 1
        if q <= 0:
            continue
        dims = [it.get(k) for k in ("h", "w", "l", "wt")]
        if p is not None and any(v is None for v in dims):
            filled = [v if v is not None else f(pv) for v, pv in zip(dims, (p.height, p.width, p.length, p.weight))]
            if filled != dims:
                from_cat += 1
            dims = filled
        cond = (it.get("condition") or (p.storage_condition if p is not None else "") or "").strip().lower()
        # embalagens (unitização do projeto): a padrão da planilha (aba SKUs) sobre as do cadastro do produto
        pk, alts, sug = item_packs({**it, "h": dims[0], "w": dims[1], "l": dims[2], "wt": dims[3]},
                                   withpk.get(p.id) if p is not None else None, models, pallets, mode,
                                   (sku_packs or {}).get(it["sku"]), ref)
        sug_q += "case_qty" in sug
        sug_p += "pallet" in sug
        out.append(Demand(it["sku"], name, material, ProductUnit(it["sku"], q * factor, *dims, pk, alts),
                          condition=cond))
    if no_level:
        notes.append(_("{no_level} SKU(s) do arquivo sem {v} level: usou o saldo.", no_level=no_level, v='min' if basis == 'min' else 'max'))
    if from_cat:
        notes.append(_("{from_cat} SKU(s) do arquivo tiveram dimensões/peso completados pelo cadastro de produtos.", from_cat=from_cat))
    if sug_q:
        notes.append(_("Embalagem: {n} SKU(s) com unidades por caixa calculadas pelas medidas.", n=sug_q))
    if sug_p:
        notes.append(_("Embalagem: {n} SKU(s) com caixas por camada e camadas do palete calculadas pelas medidas.", n=sug_p))
    return out, notes


def load_demand(db: Session, dc: dict) -> tuple[list[Demand], list[str]]:
    """SKUs e quantidades a guardar na filial nova, a partir dos produtos cadastrados.
    Base: saldo atual (da filial/armazém de referência, ou de todas) ou o nível mínimo/máximo do produto
    (sem nível cadastrado, usa o saldo). O fator (%) escala a demanda da referência para a filial nova."""
    notes: list[str] = []
    stock_q = select(StockItem.product_id, func.sum(StockItem.quantity)).join(
        StorageLocation, StorageLocation.id == StockItem.location_id)
    bid = dc.get("branch_id")
    if str(bid).isdigit():
        stock_q = stock_q.where(StorageLocation.branch_id == int(bid))
        wid = dc.get("warehouse_id")
        if wid == "none":
            stock_q = stock_q.where(StorageLocation.warehouse_id.is_(None))
        elif str(wid).isdigit():
            stock_q = stock_q.where(StorageLocation.warehouse_id == int(wid))
    stock = {pid: float(q or 0) for pid, q in db.execute(stock_q.group_by(StockItem.product_id))}
    stmt = select(Product)
    stmt = stmt.where(*product_conditions(dc.get("material"), dc.get("pack"), int(bid) if str(bid).isdigit() else None))
    term = (dc.get("sku") or "").strip()
    if term:
        like = f"%{term}%"
        stmt = stmt.where(Product.sku.ilike(like) | Product.name.ilike(like))
    basis = dc.get("basis") if dc.get("basis") in BASES else "stock"
    factor = _factor(dc)
    scoped = str(bid).isdigit()
    # min/max level: política de estoque da filial de referência (todas as filiais = soma das políticas)
    levels: dict[int, float] = {}
    if basis != "stock":
        from models import StockPolicy

        col = StockPolicy.min_level if basis == "min" else StockPolicy.max_level
        lq = select(StockPolicy.product_id, func.sum(col)).where(col.is_not(None))
        if scoped:
            lq = lq.where(StockPolicy.branch_id == int(bid))
        levels = {pid: float(v or 0) for pid, v in db.execute(lq.group_by(StockPolicy.product_id))}
    out, no_level = [], 0
    from services.packaging import ALL, load_products, product_packs

    mode = unit_mode(dc)
    ref = int(dc["branch_id"]) if str(dc.get("branch_id") or "").isdigit() else ALL  # embalagens da filial de referência
    withpk = load_products(db, db.scalars(stmt.with_only_columns(Product.id))) if mode != "off" else {}
    found = list(db.scalars(stmt.order_by(Product.sku)))
    own = branch_materials(db, [p.id for p in found]) if scoped else {}  # tipo de material na filial de referência
    for p in found:
        q = stock.get(p.id, 0.0)
        if basis != "stock":
            lvl = levels.get(p.id)
            if lvl is not None and lvl > 0:
                if scoped and p.id not in stock:
                    continue  # referência = filial: só os produtos que ela trabalha
                q = max(float(lvl), q)
            elif q > 0:
                no_level += 1
        if q <= 0:
            continue
        f = lambda v: float(v) if v is not None else None  # noqa: E731
        out.append(Demand(p.sku, p.name, own.get(p.id, {}).get(ref) or p.material_type or "",
                          ProductUnit(p.sku, q * factor, f(p.height), f(p.width), f(p.length), f(p.weight),
                                      *product_packs(withpk.get(p.id), mode, ref)),
                          condition=p.storage_condition or ""))
    if no_level:
        label = _("nível mínimo") if basis == "min" else _("nível máximo")
        notes.append(_("{no_level} SKU(s) sem {label} cadastrado: usou o saldo atual.", no_level=no_level, label=label))
    return out, notes


def run_project(db: Session, cfg: dict) -> tuple[Optional[SitePlan], list[str]]:
    b, modes, prm, errors = parse_config(cfg)
    if errors:
        return None, errors
    types, open_note = open_types_for_plan(load_types(db))
    structs = structure_specs(db, modes)
    if cfg["demand"].get("source") == "upload":
        if not cfg.get("items"):
            return None, [_("Fonte da demanda = arquivo, mas nenhum SKU foi enviado. Importe a planilha (aba SKUs).")]
        demands, notes = load_uploaded_demand(db, cfg["items"], cfg["demand"], cfg.get("sku_packs"))
    else:
        demands, notes = load_demand(db, cfg["demand"])
    caps = cfg["demand"].get("caps") or {}
    for d in demands:  # limites por SKU (sugestão de redução da demanda)
        if d.sku in caps:
            d.cap = int(caps[d.sku])
    if caps:
        notes.append(_("{sum} SKU(s) com limite de quantidade (redução da demanda).", sum=sum(1 for d in demands if d.cap is not None)))
    prm.slotting, slot_note = slotting_spec(cfg, demands)
    if slot_note:
        notes.append(slot_note)
    if open_note:
        notes.append(open_note)
    from services.packaging import pallet_notes

    notes.extend(pallet_notes([d.unit for d in demands], types.values(), unit_mode(cfg["demand"])))
    plan = plan_site(b, structs, types, demands, prm, parents_of(db, types))
    plan.grids = grids_of(db)
    plan.notes = notes + plan.notes
    return plan, []


def popularity(cfg: dict, demands: list[Demand]) -> tuple[dict, str, str]:
    """Popularidade por SKU conforme a fonte escolhida: ({sku: valor}, rótulo da fonte, fonte usada)."""
    sl, orders = cfg.get("slotting") or {}, cfg.get("orders") or {}
    src, metric = sl.get("source") or "auto", sl.get("metric") or "lines"
    col = {it["sku"]: it["out"] for it in cfg.get("items") or [] if it.get("out")}
    if src in ("auto", "orders") and orders.get("skus"):
        k = 0 if metric == "lines" else 1
        return ({s: v[k] for s, v in orders["skus"].items()},
                _("histórico de pedidos ({orders} pedidos, {v})", orders=orders.get('orders', 0), v=N_('linhas de pedido') if metric == 'lines' else 'unidades'), "orders")
    if src in ("auto", "column") and col:
        return col, _("coluna Saída da aba SKUs"), "column"
    if src == "max":
        return {d.sku: d.units for d in demands}, "quantidade planejada (max level)", "max"
    return {}, "", ""


def slotting_spec(cfg: dict, demands: list[Demand]) -> tuple[Optional[dict], str]:
    """Popularidade nos SKUs e parâmetros do slotting para o planejador (+ aviso quando não há dados)."""
    sl = cfg.get("slotting") or {}
    pop, label, used = popularity(cfg, demands)
    for d in demands:
        d.pop = float(pop.get(d.sku) or 0.0) if pop else None
    ref = sl.get("ref") or "auto"
    ref_xy = None
    if ref == "xy":
        try:
            ref_xy = (float(parse_decimal(sl.get("ref_x")) or 0), float(parse_decimal(sl.get("ref_y")) or 0))
        except (ValueError, TypeError):
            ref_xy = None
    try:
        golden_m = float(parse_decimal(str(sl.get("golden_m") or "0")) or 0)
    except ValueError:
        golden_m = 0.0
    from services.slotting import affinity as pair_affinity

    orders = cfg.get("orders") or {}
    affinity, counts = pair_affinity(orders) if sl.get("affinity") and used == "orders" else ({}, {})
    try:
        walk_m = float(parse_decimal(str(sl.get("walk_m") or "")) or 0) or None
    except ValueError:
        walk_m = None
    spec = {"on": bool(sl.get("on")), "ref": ref, "ref_xy": ref_xy, "golden_m": golden_m, "affinity": affinity,
            "walk_golden_m": walk_m,
            "source": label, "metric": sl.get("metric") or "lines", "pair_counts": counts}
    note = ""
    if sl.get("on") and not pop and (sl.get("source") or "auto") != "auto":  # no automático, o cartão já explica
        note = (_("Posição dos SKUs: a fonte de popularidade escolhida não tem dados (aba Pedidos ou coluna Saída) — os SKUs "
                "ficam na ordem de material/código. Importe os dados ou escolha a aproximação pelo max level."))
    return spec, note


class Cancelled(Exception):
    """A busca foi cancelada pelo usuário."""


def _probe_cfg(cfg: dict, per_run_s: float, quick: bool = True) -> dict:
    """Configuração de uma rodada das buscas de fator: tempo curto (nunca "sem limite") e, nas rodadas de teste
    (`quick`), só a 1ª tentativa de peso (a média). Fica conservadora: se a rodada de teste cabe, a otimização
    completa também cabe. A rodada do plano atual (quick=False) faz as duas tentativas, como a tela do projeto."""
    import copy

    c2 = copy.deepcopy(cfg)
    c2["params"]["time_limit"] = str(min(float(parse_decimal(str(cfg["params"].get("time_limit") or 15)) or 15), per_run_s))
    c2["params"]["tl_unlimited"] = ""
    c2["params"]["_quick"] = quick
    return c2


def suggest_reduction(db: Session, cfg: dict, steps: int = 7, per_run_s: float = 4.0, progress=None, cancelled=None) -> dict:
    """Quanto da demanda cabe com as estruturas e o imóvel atuais.
    - fator: busca binária do maior fator de demanda (relativo ao atual) sem falta de espaço;
    - por SKU: no plano atual, quanto coube de cada SKU que ficou sem lugar (limite sugerido);
    - maiores consumidores: SKUs que mais ocupam volume de bins (candidatos a revisão).
    `progress(passo, total, texto)` e `cancelled()` (opcionais) acompanham e interrompem a busca entre as rodadas."""
    import math

    prog = progress or (lambda *_a: None)
    stop = cancelled or (lambda: False)
    prog(0, steps + 1, _("Otimizando o plano atual"))
    # a 1ª rodada é a do plano atual, mas com tempo limitado (um projeto "sem limite de tempo" não prende a busca)
    base, errors = run_project(db, _probe_cfg(cfg, max(per_run_s, 15.0), quick=False))
    if errors or base is None:
        return {"error": " ".join(errors) or _("Não foi possível rodar o plano.")}
    f0 = float(parse_decimal(str(cfg["demand"].get("factor") or "100")) or 100)
    out = {"factor": f0, "shortage": base.shortage, "bins_needed": base.bins_needed, "plan": base, "fit_factor": None,
           "cuts": [], "top": [], "limits": []}
    # maiores consumidores (volume das bins de cada SKU)
    vol = {t.spec.id: (t.spec.unit_volume_cm3 or 0) / 1000.0 for t in base.types}
    total = sum(n * vol.get(t, 0) for d in base.demands for t, n in (d.bins or {}).items()) or 1
    top = sorted(((sum(n * vol.get(t, 0) for t, n in (d.bins or {}).items()), d) for d in base.demands if d.bins),
                 key=lambda x: -x[0])[:15]
    out["top"] = [{"sku": d.sku, "name": d.name, "units": d.units, "bins": d.total_bins, "volume_l": v,
                   "share": v / total * 100} for v, d in top]
    for s in base.structs:  # estruturas que limitam (quantidade fixa ou máximo atingido)
        st = s.struct
        if st.mode == "fixed" or (st.mode == "auto" and st.max_qty is not None and s.qty >= st.max_qty):
            out["limits"].append(_("{code}: {v} de {v2} módulo(s) atingido", code=st.code, v=N_('quantidade fixa') if st.mode == 'fixed' else N_('máximo'), v2=st.qty if st.mode == 'fixed' else st.max_qty))
        elif s.floor_max and s.qty >= s.floor_max:
            out["limits"].append(_("{code}: a planta comporta no máximo {floor_max} módulo(s)", code=st.code, floor_max=s.floor_max))
    if not base.shortage:
        return out
    # cortes por SKU: o que coube de cada SKU sem lugar
    placed = {}
    for p in base.positions:
        placed[p.sku] = placed.get(p.sku, 0) + p.units
    for d in base.demands:
        if d.status == "falta":
            out["cuts"].append({"sku": d.sku, "name": d.name, "units": d.units, "fits": placed.get(d.sku, 0),
                                "missing_bins": d.total_bins - d.placed_bins})
    # fator que cabe (relativo ao atual)
    lo, hi = 0.0, 1.0
    for i in range(steps):
        if stop():
            out["partial"] = True
            break
        mid = (lo + hi) / 2
        prog(i + 1, steps + 1, _("Testando {v}% da demanda", v=f"{f0 * mid:.0f}"))
        c2 = copy.deepcopy(cfg)
        c2["demand"]["factor"] = f"{f0 * mid:.4f}"
        plan, errs = run_project(db, _probe_cfg(c2, per_run_s))
        if plan is not None and not errs and not plan.errors and plan.shortage == 0:
            lo = mid
        else:
            hi = mid
    prog(steps + 1, steps + 1, _("Pronto"))
    out["fit_factor"] = math.floor(f0 * lo * 10) / 10 if lo > 0 else None
    return out


def suggest_growth(db: Session, cfg: dict, steps: int = 7, per_run_s: float = 4.0, max_mult: float = 8.0,
                   progress=None, cancelled=None) -> dict:
    """Até quanto a demanda pode crescer com as estruturas e o imóvel atuais: busca o maior fator de demanda (relativo
    ao atual) em que ainda não falta espaço. Só faz sentido quando a demanda atual já cabe.
    Retorna {"factor", "max_factor" (% — None se nem a atual cabe), "growth_pct" (crescimento sobre a atual),
    "capped" (passou do limite da busca), "partial" (cancelada: o melhor fator achado até ali), "plan" (plano atual),
    "limits" (o que limita: estruturas no máximo)}. As rodadas de teste são rápidas e conservadoras (ver _probe_cfg)."""
    import math

    prog = progress or (lambda *_a: None)
    stop = cancelled or (lambda: False)
    prog(0, steps + 2, _("Otimizando o plano atual"))
    base, errors = run_project(db, _probe_cfg(cfg, max(per_run_s, 15.0), quick=False))
    if errors or base is None:
        return {"error": " ".join(errors) or _("Não foi possível rodar o plano.")}
    f0 = float(parse_decimal(str(cfg["demand"].get("factor") or "100")) or 100)
    out = {"factor": f0, "plan": base, "max_factor": None, "growth_pct": None, "capped": False, "limits": [],
           "shortage": base.shortage, "levels_free": None}
    for s in base.structs:
        st = s.struct
        if st.mode == "fixed" or (st.mode == "auto" and st.max_qty is not None and s.qty >= st.max_qty):
            out["limits"].append(_("{code}: {v} de {v2} módulo(s)", code=st.code, v=N_('quantidade fixa') if st.mode == 'fixed' else N_('máximo'), v2=st.qty if st.mode == 'fixed' else st.max_qty))
        elif s.floor_max and s.qty >= s.floor_max:
            out["limits"].append(_("{code}: a planta comporta no máximo {floor_max} módulo(s)", code=st.code, floor_max=s.floor_max))
    total_levels = sum(s.struct.levels * s.qty for s in base.structs)
    used_levels = sum(1 for m in base.modules for lv in m.levels if lv.type_id is not None)
    out["levels_free"] = max(0, total_levels - used_levels)
    if base.shortage:
        return out  # a demanda atual não cabe: use "Sugerir redução da demanda"

    def fits(mult: float) -> bool:
        c2 = copy.deepcopy(cfg)
        c2["demand"]["factor"] = f"{f0 * mult:.4f}"
        plan, errs = run_project(db, _probe_cfg(c2, per_run_s))
        return plan is not None and not errs and not plan.errors and plan.shortage == 0

    lo, hi = 1.0, max_mult
    prog(1, steps + 2, _("Testando {v}% da demanda", v=f"{f0 * max_mult:.0f}"))
    if stop():
        raise Cancelled()
    if fits(max_mult):  # cabe até o limite da busca
        out.update(max_factor=f0 * max_mult, growth_pct=(max_mult - 1) * 100, capped=True)
        prog(steps + 2, steps + 2, _("Pronto"))
        return out
    for i in range(steps):
        if stop():
            out["partial"] = True
            break
        mid = (lo + hi) / 2
        prog(i + 2, steps + 2, _("Testando {v}% da demanda", v=f"{f0 * mid:.0f}"))
        if fits(mid):
            lo = mid
        else:
            hi = mid
    prog(steps + 2, steps + 2, _("Pronto"))
    out["max_factor"] = math.floor(f0 * lo * 10) / 10
    out["growth_pct"] = math.floor((lo - 1) * 1000) / 10
    return out


# --------------------------------------------------------------------------- #
# Tamanho do imóvel (projeto sem o imóvel: o menor que comporta a demanda)
# --------------------------------------------------------------------------- #
SIZE_MAX_M = 2000.0  # maior lado testado na busca do tamanho (m)
SIZE_STEP_M = 1.0  # as medidas sugeridas são arredondadas para cima neste passo (m)


def _size_bounds(cfg: dict) -> tuple[float, float]:
    """Medidas mínimas (comprimento, largura em m) pelo que já tem posição no imóvel: zonas posicionadas, obstáculos e
    setores de posição fixa (o canto mais longe de cada um). (As faixas da frente e do fundo ficam nas pontas das
    fileiras, no sentido que o planejador escolher: não dão um mínimo fixo de comprimento.)"""
    bc = cfg["building"]

    def f(v):
        try:
            return float(parse_decimal(str(v or "")) or 0)
        except ValueError:
            return 0.0

    lmin = wmin = 2 * f(bc.get("wall_gap_m"))
    items = list(bc.get("obstacles") or []) + [z for z in bc.get("zones") or [] if str(z.get("x_m") or "").strip()] + \
        [sc for sc in bc.get("sectors") or [] if sc.get("place") == "fixed"]
    for it in items:
        lmin = max(lmin, f(it.get("x_m")) + f(it.get("length_m")))
        wmin = max(wmin, f(it.get("y_m")) + f(it.get("width_m")))
    return lmin, wmin


def suggest_size(db: Session, cfg: dict, steps: int = 8, per_run_s: float = 4.0, progress=None, cancelled=None) -> dict:
    """Projeto sem o imóvel: o menor imóvel em que toda a demanda cabe (sem bins sem lugar), rodando o projeto em cada
    tamanho testado (rodadas rápidas e conservadoras, ver _probe_cfg). O que o usuário informou vale como restrição:
    - só o comprimento ou só a largura: essa medida fica fixa e a outra é buscada;
    - as duas: são o limite (o terreno) — busca o menor imóvel na mesma proporção, até elas;
    - nenhuma: comprimento = `ratio` × largura.
    Retorna {"length_m", "width_m", "area_m2", "fits" (False = nem no limite cabe), "mode", "ratio", "tried"} ou
    {"error"}."""
    import math

    prog = progress or (lambda *_a: None)
    stop = cancelled or (lambda: False)
    bc = cfg["building"]
    errors: list[str] = []
    labels = {k: lab for k, lab, _x, _x in BUILDING_FIELDS}
    L_in = _num(bc.get("length_m"), labels["length_m"], errors, None, lo=1)
    W_in = _num(bc.get("width_m"), labels["width_m"], errors, None, lo=1)
    ratio = _num(bc.get("ratio"), _("Proporção comprimento ÷ largura"), errors, 2.0, lo=0.2, hi=10) or 2.0
    if errors:
        return {"error": " ".join(errors)}
    lmin, wmin = _size_bounds(cfg)
    if L_in and W_in:
        mode, dims, lo, hi = "limit", (lambda t: (L_in * t, W_in * t)), 0.0, 1.0
        if L_in < lmin or W_in < wmin:
            return {"error": _("O terreno informado ({l} × {w} m) é menor que o espaço das zonas, obstáculos e setores "
                               "com posição.", l=f"{L_in:g}", w=f"{W_in:g}")}
    elif L_in:
        mode, dims, lo, hi = "length", (lambda t: (L_in, t)), max(wmin, 1.0), None
        if L_in < lmin:
            return {"error": _("O comprimento informado ({l} m) é menor que o espaço das zonas, obstáculos e setores com "
                               "posição ({m} m).", l=f"{L_in:g}", m=f"{lmin:g}")}
    elif W_in:
        mode, dims, lo, hi = "width", (lambda t: (t, W_in)), max(lmin, 1.0), None
        if W_in < wmin:
            return {"error": _("A largura informada ({w} m) é menor que o espaço das zonas, obstáculos e setores com "
                               "posição ({m} m).", w=f"{W_in:g}", m=f"{wmin:g}")}
    else:
        mode, dims, lo, hi = "ratio", (lambda t: (ratio * t, t)), max(wmin, lmin / ratio, 1.0), None

    def rounded(t):
        L, W = dims(t)
        return math.ceil(L / SIZE_STEP_M - 1e-9) * SIZE_STEP_M, math.ceil(W / SIZE_STEP_M - 1e-9) * SIZE_STEP_M

    def with_size(L, W, quick=True, run_s=per_run_s):
        c2 = copy.deepcopy(cfg)
        c2["building"]["suggested"] = {"length_m": L, "width_m": W}
        return _probe_cfg(c2, run_s, quick=quick)

    # a configuração tem erro que não é de tamanho? (num imóvel enorme não pode faltar espaço por medida)
    _b, _m, _p, errs = parse_config(with_size(SIZE_MAX_M, SIZE_MAX_M))
    if errs:
        return {"error": " ".join(errs)}
    tried: list[dict] = []
    total = steps + 8
    n = [0]
    seen: dict[tuple, bool] = {}

    def fits(t) -> bool:
        if stop():
            raise Cancelled()
        L, W = rounded(t)
        if (L, W) in seen:  # o mesmo tamanho depois de arredondar: não roda de novo
            return seen[(L, W)]
        n[0] += 1
        prog(min(n[0], total - 1), total, _("Testando um imóvel de {l} × {w} m", l=fmt_m(L), w=fmt_m(W)))
        plan, errs = run_project(db, with_size(L, W))
        ok = plan is not None and not errs and not plan.errors and bool(plan.modules) and plan.shortage == 0
        tried.append({"length_m": L, "width_m": W, "fits": ok, "shortage": plan.shortage if plan is not None else None})
        seen[(L, W)] = ok
        return ok

    out = {"mode": mode, "ratio": ratio, "tried": tried, "fits": True}
    if hi is None:  # sem limite: dobra até caber (o menor lado começa em 10 m)
        t = max(lo, 10.0)
        if fits(t):
            hi = t
            while t / 2 >= lo and fits(t / 2):
                hi = t = t / 2
            lo = max(lo, t / 2) if t / 2 >= lo else lo
        else:
            while True:
                lo, t = t, t * 2
                if max(dims(t)) > SIZE_MAX_M:
                    return {"error": _("Nem um imóvel de {m} m de lado comporta a demanda: revise as estruturas "
                                       "(quantidades máximas, pé-direito) e a demanda.", m=f"{SIZE_MAX_M:g}")}
                if fits(t):
                    hi = t
                    break
    else:  # limite do terreno: cabe no limite?
        if not fits(1.0):
            L, W = rounded(1.0)
            out.update(length_m=L, width_m=W, area_m2=L * W, fits=False)
            prog(total, total, _("Pronto"))
            return out
        lo = 0.05
    for _i in range(steps):  # busca binária entre o que não cabe (lo) e o que cabe (hi)
        mid = (lo + hi) / 2
        if rounded(mid) == rounded(hi):
            break
        if fits(mid):
            hi = mid
        else:
            lo = mid
    L, W = rounded(hi)
    # confirma com a rodada completa (as rodadas de teste são conservadoras; a completa não pode faltar espaço)
    prog(total - 1, total, _("Conferindo o imóvel de {l} × {w} m", l=fmt_m(L), w=fmt_m(W)))
    for _k in range(4):
        plan, errs = run_project(db, with_size(L, W, quick=False, run_s=max(per_run_s, 15.0)))
        if plan is not None and not errs and not plan.errors and plan.shortage == 0:
            break
        if mode == "limit" and (L >= L_in - 1e-6 or W >= W_in - 1e-6):
            break
        L, W = (L, W + SIZE_STEP_M) if mode == "length" else (L + SIZE_STEP_M, W) if mode == "width" else \
            (L + SIZE_STEP_M * max(1, round(ratio)), W + SIZE_STEP_M)
        if mode == "limit":
            L, W = min(L, L_in), min(W, W_in)
    out.update(length_m=L, width_m=W, area_m2=L * W)
    prog(total, total, _("Pronto"))
    return out


def fmt_m(v: float) -> str:
    from services.i18n import fmt_num

    return fmt_num(v, None)


# --------------------------------------------------------------------------- #
# Gerar o cadastro da filial
# --------------------------------------------------------------------------- #
DEFAULT_LOCATION_MODES = {  # o endereço padrão é da política de estoque da filial: as outras filiais não mudam
    "empty": N_("Definir o endereço padrão de cada produto na filial nova (o 1º endereço dele no plano)"),
    "none": N_("Não definir o endereço padrão"),
}


def create_branch(db: Session, plan: SitePlan, code: str, name: str, wh_code: str, wh_name: str,
                  link_skus: bool = True, items: Optional[list] = None, create_products: bool = True,
                  update_products: bool = False, default_mode: str = "empty",
                  launch_stock: bool = False, sku_packs: Optional[dict] = None,
                  fences: Optional[list] = None) -> tuple[Branch, dict]:
    """Cria a filial a partir do plano: armazém (opcional), estantes com a estrutura, níveis com vão e capacidade,
    endereços com as bins e, para os SKUs:
      - `create_products`: cadastra os produtos que ainda não existem (nome, material, dimensões, peso, min/max level,
        vindos do arquivo do projeto ou da demanda);
      - `update_products`: atualiza esses dados nos produtos que já existem (só com valores informados no arquivo);
      - `link_skus`: atribui cada SKU ao(s) seu(s) endereço(s) por um registro de saldo (zerado ou, com `launch_stock`,
        o saldo do arquivo dividido entre os endereços do SKU na proporção do plano);
      - `default_mode`: endereço padrão do produto = 1º endereço dele na filial nova ("empty": só para quem não tem;
        "all": todos; "none": não altera);
      - `fences`: cercas de condição da planilha do projeto (aba Cercas, em m): entram na planta da filial.
    A condição de armazenagem e a faixa (temperatura, umidade, luz, classe de risco) do SKU vão para o produto."""
    from services.bin_content_service import refresh_contents
    from services.stock_service import refresh_occupancy

    by_item = {it["sku"]: it for it in (items or [])}
    demand = {d.sku: d for d in plan.demands}
    stats = {"levels": 0, "locations": 0, "bins": 0, "bays": 0, "products_created": 0, "products_updated": 0,
             "assigned": 0, "defaults": 0, "stock_units": 0.0, "skus_without_product": 0, "unplaced": 0}
    br = Branch(code=code, name=name)
    db.add(br)
    wh = None
    if wh_code:
        wh = db.scalar(select(Warehouse).where(Warehouse.code == wh_code))
        if wh is None:
            wh = Warehouse(code=wh_code, name=wh_name or wh_code)
            db.add(wh)
        br.warehouses.append(wh)
    db.flush()

    # ---- produtos ----
    placed = list(dict.fromkeys(p.sku for p in plan.positions))
    # SKUs do arquivo que ficaram fora do plano (sem dimensões, sem quantidade...) também são cadastrados, sem endereço
    skus = placed + [s for s in by_item if s not in set(placed)]
    products = {}
    for i in range(0, len(skus), 900):
        for pr in db.scalars(select(Product).where(Product.sku.in_(skus[i:i + 900]))):
            products[pr.sku] = pr
    dec = lambda v: Decimal(str(v)) if v is not None else None  # noqa: E731
    sku_set = set(placed)
    from services.packaging import apply_item_pack, apply_sheet_packs, catalogs

    sku_packs = sku_packs or {}

    def pack_into(pr, it, sku) -> bool:  # embalagens da planilha -> cadastro do produto
        changed = False
        if it.get("unitization") and pr.unitization != it["unitization"]:
            pr.unitization, changed = it["unitization"], True
        if it.get("mixed_packs") is not None and bool(pr.mixed_packs) != it["mixed_packs"]:
            pr.mixed_packs, changed = it["mixed_packs"], True
        if sku in sku_packs:  # as habilitadas na planilha ficam habilitadas na filial nova
            return apply_sheet_packs(db, pr, sku_packs[sku], pk_models, pk_pallets, br) or changed
        return apply_item_pack(db, pr, it, pk_models, pk_pallets, [br]) or changed

    pk_models, pk_pallets = catalogs(db)
    pending_levels: dict[str, dict] = {}  # sku -> min/max da filial nova (gravados na política depois)
    pending_material: dict[str, str] = {}
    for sku in skus:
        it, d = by_item.get(sku, {}), demand.get(sku)
        vals = {"name": (it.get("name") or (d.name if d else "") or sku)[:255],
                "material_type": (it.get("material") or (d.material if d else "") or "")[:60],
                "height": dec(it.get("h") if it.get("h") is not None else (d.unit.h if d else None)),
                "width": dec(it.get("w") if it.get("w") is not None else (d.unit.w if d else None)),
                "length": dec(it.get("l") if it.get("l") is not None else (d.unit.l if d else None)),
                "weight": dec(it.get("wt") if it.get("wt") is not None else (d.unit.weight if d else None)),
                # condição e faixa de armazenagem (o Pool e a conformidade da filial usam)
                "storage_condition": it.get("condition") or (d.condition if d else "") or "",
                "temp_min": dec(it.get("t_min")), "temp_max": dec(it.get("t_max")), "rh_max": dec(it.get("rh_max")),
                "light_protect": bool(it.get("light")), "hazard_class": (it.get("haz") or "")[:20]}
        levels = {"min_level": dec(it.get("min")), "max_level": dec(it.get("max"))}  # política da filial nova
        pr = products.get(sku)
        if pr is None:
            if not create_products:
                stats["skus_without_product"] += 1
                continue
            pr = Product(sku=sku[:60], **vals)
            db.add(pr)
            pack_into(pr, it, sku)
            products[sku] = pr
            stats["products_created"] += 1
            stats["unplaced"] += int(sku not in sku_set)
        elif update_products and it:
            changed = False
            src = {"name": "name", "height": "h", "width": "w", "length": "l",
                   "weight": "wt", "storage_condition": "condition", "temp_min": "t_min", "temp_max": "t_max",
                   "rh_max": "rh_max", "light_protect": "light", "hazard_class": "haz"}
            for k, v in vals.items():
                informed = k in src and it.get(src[k]) not in (None, "")  # só o que veio preenchido no arquivo
                if informed and getattr(pr, k) != v:
                    setattr(pr, k, v)
                    changed = True
            changed = pack_into(pr, it, sku) or changed
            stats["products_updated"] += int(changed)
        if vals["material_type"] and own_material(vals["material_type"], pr.material_type):
            pending_material[sku] = vals["material_type"]  # o produto já existe com outro tipo: este é só da filial nova
        if any(v is not None for v in levels.values()):
            pending_levels[sku] = levels
    db.flush()
    # política de estoque da filial nova: min/max level do arquivo (o cadastro do produto é o mesmo das outras filiais)
    from models import StockPolicy

    policies: dict[str, StockPolicy] = {}

    def policy_of(sku: str) -> StockPolicy:
        if sku not in policies:
            policies[sku] = StockPolicy(branch_id=br.id, product_id=products[sku].id)
            db.add(policies[sku])
        return policies[sku]

    for sku, lv in pending_levels.items():
        if sku in products:
            pol = policy_of(sku)
            pol.min_level, pol.max_level = lv["min_level"], lv["max_level"]
            stats["policies"] = stats.get("policies", 0) + 1

    for sku, m in pending_material.items():
        policy_of(sku).material_type = m

    # ---- estantes, níveis, endereços e bins ----
    new_ids: list[int] = []
    sku_locs: dict[str, list[tuple[int, int]]] = {}  # sku -> [(endereço, unidades planejadas)]
    # folgas do projeto: a capacidade calculada dos níveis (recalc_capacities) é a mesma conta do plano
    pp = plan.params or SiteParams()
    cap_params = {"top_gap": pp.top_gap_cm, "side_gap": pp.side_gap_cm, "fill": pp.level_fill}
    new_bays: set[tuple] = set()
    for m in plan.modules:
        db.add(BayStructure(branch_id=br.id, warehouse_id=wh.id if wh else None, aisle=m.aisle, bay=m.bay,
                            structure_type_id=m.struct.id, cap_params=cap_params))
        new_bays.add((br.id, wh.id if wh else None, m.aisle, m.bay))
        stats["bays"] += 1
        for lv in m.levels:
            sl = ShelfLevel(branch_id=br.id, warehouse_id=wh.id if wh else None, aisle=m.aisle, bay=m.bay,
                            level=str(lv.n), height_cm=Decimal(str(m.struct.vao(lv.n))),
                            notes=_("Estrutura {code}", code=m.struct.code))
            db.add(sl)
            db.flush()
            stats["levels"] += 1
            for p in lv.positions:
                loc = StorageLocation(branch_id=br.id, warehouse_id=wh.id if wh else None, aisle=p.aisle, bay=p.bay,
                                      level=p.level, position=p.position, compartment="", address=p.address,
                                      is_occupied=False)
                db.add(loc)
                db.flush()
                db.add(LocationBin(location_id=loc.id, bin_type_id=p.type_id, quantity=p.bins))
                sku_locs.setdefault(p.sku, []).append((loc.id, p.units))
                new_ids.append(loc.id)
                stats["locations"] += 1
                stats["bins"] += p.bins

    # ---- atribuição dos produtos aos endereços ----
    if link_skus:
        for sku, locs in sku_locs.items():
            pr = products.get(sku)
            if pr is None:
                continue
            qty = [0.0] * len(locs)
            stock = (by_item.get(sku) or {}).get("stock") if launch_stock else None
            if stock:
                total = sum(u for _x, u in locs) or 1
                left = float(stock)
                for i, (_x, u) in enumerate(locs):  # proporcional ao planejado; o resto fica no último endereço
                    q = left if i == len(locs) - 1 else round(float(stock) * u / total, 4)
                    q = min(q, left)
                    qty[i], left = q, left - q
                stats["stock_units"] += float(stock)
            for (lid, _x), q in zip(locs, qty):
                db.add(StockItem(product_id=pr.id, location_id=lid, quantity=Decimal(str(q))))
                stats["assigned"] += 1
            pol = policy_of(sku)  # filial nova: a política começa sem endereço padrão
            if default_mode in ("all", "empty") and pol.default_location_id is None:
                pol.default_location_id = locs[0][0]
                stats["defaults"] += 1
    db.flush()
    from services.structure_service import recalc_capacities

    recalc_capacities(db, new_bays)  # capacidade de cada nível pela estrutura, com as folgas do projeto
    refresh_occupancy(db, new_ids)
    refresh_contents(db, new_ids)
    # planta da filial: a do plano (o simulador de trajeto, a caminhada da posição pela saída e o 3D usam os
    # corredores do projeto, sem precisar desenhar)
    from models import BranchLayout
    from services.branch_layout import from_plan

    data = from_plan(plan)
    if fences:
        from services.climate import clean_fence

        for f in fences:  # mesmas regras da cerca desenhada na planta (faixa, umidade, classes, altura)
            raw = {k: f[k] for k in ("t_min", "t_max", "rh_max", "dark", "haz", "adj", "z_from", "z_to") if k in f}
            data.setdefault("areas", []).append(
                {"kind": "fence", "name": str(f.get("name") or "")[:60], "x": round(float(f["x"]) * 100, 1),
                 "y": round(float(f["y"]) * 100, 1), "w": round(float(f["length"]) * 100, 1),
                 "d": round(float(f["width"]) * 100, 1), **clean_fence(raw)})
        stats["fences"] = len(fences)
    if data["rows"]:
        db.add(BranchLayout(branch_id=br.id, warehouse_id=wh.id if wh else None, data=data))
        stats["layout_rows"] = len(data["rows"])
    db.flush()
    return br, stats
