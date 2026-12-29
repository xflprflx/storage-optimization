"""
Cercas de condição (faixas de temperatura, umidade, luz e classes de risco) e conformidade de armazenagem.

Faixa ajustável: a cerca marcada assim não garante a faixa inteira o tempo todo; a faixa dela é o quanto o termostato
pode ser ajustado. O produto cabe ali se a faixa dele tem algo em comum com a da cerca, e a cerca passa a ter de ser
mantida na faixa comum a todos os produtos guardados nela ("manter entre 5 e 7 °C"). Produtos com faixas sem
sobreposição não ficam juntos na mesma cerca ajustável.

A cerca é uma área da planta da filial (`areas` com kind "fence"), desenhada com o mouse: um retângulo no piso e,
opcionalmente, uma faixa de altura (z de/até, em cm a partir do piso). Ela guarda a condição que o LOCAL garante:
temperatura mín./máx. (°C), umidade máx. (%), "protegido da luz" e as classes de risco permitidas.

Faixa de um endereço: a estante pertence à cerca quando o CENTRO dela está dentro do retângulo; cada nível, pela altura
da base dele (z), cai nas cercas cuja faixa de altura o contém. Calculado na hora (nunca gravado no endereço): mover a
cerca ou a estante na planta muda a faixa junto. Cercas sobrepostas: a menor, se estiver inteira dentro das outras
(ex.: câmara dentro do salão), vale; senão, só se todas garantem a mesma faixa — caso contrário é conflito.

Estados do endereço: "ok" (com faixa), "none" (fora de qualquer cerca), "unplaced" (estante fora da planta),
"conflict" (cercas diferentes ou níveis do endereço em faixas diferentes).

Conformidade de um item (produto) num endereço: a faixa garantida pelo local tem de estar DENTRO da faixa que o produto
exige (temperatura), a umidade do local não pode passar da máxima do produto, produto que pede proteção da luz só em
local protegido e produto com classe de risco só onde a classe é permitida. Produto sem exigência: conforme em qualquer
lugar. Produto com exigência em endereço sem faixa: "não verificado" (nunca conforme por omissão).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from services.i18n import _, fmt_num

STATES = ("ok", "none", "unplaced", "conflict")


def _f(v) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        return float(str(v).replace(",", "."))
    except ValueError:
        return None


def parse_haz(v) -> tuple:
    """Classes de risco: "3, 8" / ["3", "8"] -> ("3", "8") (maiúsculas, sem repetir)."""
    items = v if isinstance(v, (list, tuple)) else re.split(r"[;,\s]+", str(v or ""))
    return tuple(sorted({str(x).strip().upper()[:20] for x in items if str(x).strip()}))


@dataclass(frozen=True)
class Range:
    """Condição garantida por um local (cerca)."""
    t_min: Optional[float] = None
    t_max: Optional[float] = None
    rh_max: Optional[float] = None
    dark: bool = False
    haz: tuple = ()
    adj: bool = False  # faixa ajustável: a cerca é mantida na faixa comum aos produtos guardados nela

    def text(self) -> str:
        parts = []
        if self.t_min is not None or self.t_max is not None:
            parts.append(temp_text(self.t_min, self.t_max) + (" " + _("(ajustável)") if self.adj else ""))
        if self.rh_max is not None:
            parts.append(_("umidade até {v}%", v=fmt_num(self.rh_max, 0)))
        if self.dark:
            parts.append(_("protegido da luz"))
        if self.haz:
            parts.append(_("classes de risco {c}", c=", ".join(self.haz)))
        return " · ".join(parts) or _("sem limites informados")


@dataclass(frozen=True)
class Req:
    """O que o produto exige."""
    t_min: Optional[float] = None
    t_max: Optional[float] = None
    rh_max: Optional[float] = None
    dark: bool = False
    haz: str = ""

    def text(self) -> str:
        parts = []
        if self.t_min is not None or self.t_max is not None:
            parts.append(temp_text(self.t_min, self.t_max))
        if self.rh_max is not None:
            parts.append(_("umidade até {v}%", v=fmt_num(self.rh_max, 0)))
        if self.dark:
            parts.append(_("proteger da luz"))
        if self.haz:
            parts.append(_("classe de risco {c}", c=self.haz))
        return " · ".join(parts)


def temp_text(lo, hi) -> str:
    if lo is not None and hi is not None:
        return _("{a} a {b} °C", a=fmt_num(lo, 1), b=fmt_num(hi, 1))
    if lo is not None:
        return _("a partir de {a} °C", a=fmt_num(lo, 1))
    return _("até {b} °C", b=fmt_num(hi, 1))


@dataclass
class Fence:
    name: str
    x: float
    y: float
    w: float
    d: float
    rng: Range
    z_from: Optional[float] = None
    z_to: Optional[float] = None

    @property
    def area(self) -> float:
        return self.w * self.d

    def covers(self, x: float, y: float, z: Optional[float]) -> bool:
        if not (self.x <= x <= self.x + self.w and self.y <= y <= self.y + self.d):
            return False
        if z is None:
            return True
        return (self.z_from is None or z >= self.z_from - 1e-6) and (self.z_to is None or z < self.z_to - 1e-6)

    def inside(self, o: "Fence") -> bool:
        """Este retângulo cabe inteiro no da cerca o e é menor (cerca dentro de cerca, ex.: câmara fria no salão).
        A altura não entra: no ponto conferido as duas já valem."""
        return (o.x - 1e-6 <= self.x and self.x + self.w <= o.x + o.w + 1e-6 and o.y - 1e-6 <= self.y
                and self.y + self.d <= o.y + o.d + 1e-6 and self.area < o.area - 1e-6)


def clean_fence(a: dict) -> dict:
    """Campos próprios da cerca (a área já vem limpa: x, y, w, d, name)."""
    out = {}
    for k in ("t_min", "t_max", "rh_max", "z_from", "z_to"):
        v = _f(a.get(k))
        if v is not None:
            if k == "rh_max":
                v = min(100.0, max(0.0, v))
            elif k.startswith("z_"):
                v = max(0.0, v)
            else:
                v = min(200.0, max(-100.0, v))
            out[k] = round(v, 1)
    if "t_min" in out and "t_max" in out and out["t_min"] > out["t_max"]:
        out["t_min"], out["t_max"] = out["t_max"], out["t_min"]
    if "z_from" in out and "z_to" in out and out["z_from"] >= out["z_to"]:
        out.pop("z_to")
    if a.get("dark"):
        out["dark"] = True
    if a.get("adj"):
        out["adj"] = True
    haz = parse_haz(a.get("haz"))
    if haz:
        out["haz"] = list(haz)
    return out


def fences_of(data: Optional[dict]) -> list[Fence]:
    out = []
    for a in (data or {}).get("areas") or []:
        if a.get("kind") != "fence":
            continue
        out.append(Fence(a.get("name") or "", float(a["x"]), float(a["y"]), float(a["w"]), float(a["d"]),
                         Range(_f(a.get("t_min")), _f(a.get("t_max")), _f(a.get("rh_max")), bool(a.get("dark")),
                               parse_haz(a.get("haz")), bool(a.get("adj"))),
                         _f(a.get("z_from")), _f(a.get("z_to"))))
    return out


def resolve(fences: list[Fence], x: float, y: float, z: Optional[float]) -> tuple[str, Optional[Range], tuple]:
    """Faixa de um ponto (centro da estante, base do nível): (estado, faixa, nomes das cercas)."""
    hit = [f for f in fences if f.covers(x, y, z)]
    if not hit:
        return "none", None, ()
    if len(hit) == 1:
        return "ok", hit[0].rng, (hit[0].name,)
    inner = min(hit, key=lambda f: f.area)
    if all(f is inner or inner.inside(f) for f in hit):  # cerca dentro de cerca: a de dentro vale
        return "ok", inner.rng, (inner.name,)
    if len({f.rng for f in hit}) == 1:
        return "ok", hit[0].rng, tuple(f.name for f in hit)
    return "conflict", None, tuple(f.name for f in hit)


def combine(parts: list[tuple]) -> tuple[str, Optional[Range], tuple]:
    """Endereço com bins em mais de um nível (ou genérico, na estante toda): vale o que TODOS os níveis garantem — a
    faixa mais larga de temperatura e umidade, protegido da luz só se todos forem, as classes de risco comuns. Um nível
    em conflito deixa o endereço em conflito; um nível sem faixa, sem faixa."""
    if not parts:
        return "none", None, ()
    names = tuple(dict.fromkeys(n for p in parts for n in p[2]))
    if any(p[0] == "conflict" for p in parts):
        return "conflict", None, names
    rngs = list(dict.fromkeys(p[1] for p in parts))
    if any(r is None for r in rngs):
        return "none", None, names if len(rngs) > 1 else ()
    if len(rngs) == 1:
        return "ok", rngs[0], names

    def env(vals, pick):
        return None if any(v is None for v in vals) else pick(vals)
    haz = set(rngs[0].haz)
    for r in rngs[1:]:
        haz &= set(r.haz)
    return "ok", Range(env([r.t_min for r in rngs], min), env([r.t_max for r in rngs], max),
                       env([r.rh_max for r in rngs], max), all(r.dark for r in rngs), tuple(sorted(haz)),
                       all(r.adj for r in rngs)), names


# --------------------------------------------------------------------------- endereços da filial
@dataclass
class Climate:
    fences: list[Fence] = field(default_factory=list)
    by_loc: dict = field(default_factory=dict)  # location_id -> (estado, Range | None, nomes)
    addr: dict = field(default_factory=dict)  # location_id -> endereço
    aisle: dict = field(default_factory=dict)  # location_id -> corredor (links para o mapa)
    has_layout: bool = False

    @property
    def active(self) -> bool:  # há cerca na planta: as faixas valem (otimizadores, avisos)
        return bool(self.fences)

    def key(self, loc_id: int):  # classe do endereço: a faixa (ou None, sem faixa válida)
        st = self.by_loc.get(loc_id)
        return st[1] if st and st[0] == "ok" else None

    def counts(self) -> dict:
        out = {s: 0 for s in STATES}
        for st in self.by_loc.values():
            out[st[0]] += 1
        return out


def address_climate(db: Session, branch_id: int, warehouse_id: Optional[int], location_ids=None) -> Climate:
    """Faixa de cada endereço do escopo (filial + armazém) pelas cercas da planta desenhada."""
    from models import LocationBin, StorageLocation
    from services.addressing import scope_filter
    from services.app_settings import canon
    from services.branch_layout import (build, clean, fill_missing, get_layout, level_id, level_stack, scope_bays,
                                        shelf_info)
    from services.structure_kinds import beam_of

    out = Climate()
    L = StorageLocation
    q = scope_filter(select(L.id, L.aisle, L.bay, L.level, L.address, L.is_generic), branch_id, warehouse_id)
    if location_ids is not None:
        q = q.where(L.id.in_(list(location_ids))) if len(location_ids) <= 900 else q
    want = set(location_ids) if location_ids is not None else None
    locs = [r for r in db.execute(q) if want is None or r[0] in want]
    out.addr = {r[0]: r[4] for r in locs}
    out.aisle = {r[0]: r[1] for r in locs}
    lay = get_layout(db, branch_id, warehouse_id)
    if lay is None or not (lay.data or {}).get("rows"):
        out.by_loc = {r[0]: ("unplaced", None, ()) for r in locs}
        return out
    out.has_layout = True
    bays = scope_bays(db, branch_id, warehouse_id)
    data, _added = fill_missing(clean(lay.data), bays)
    out.fences = fences_of(data)
    g = build(data, bays)
    placed = {(canon(k[0]), canon(k[1])): p for k, p in g.placed.items()}
    sh = shelf_info(db, branch_id, warehouse_id)
    extra: dict[int, set] = {}  # endereço -> níveis onde estão as bins (nível extra)
    own_bins: set = set()
    ids = [r[0] for r in locs]
    for i in range(0, len(ids), 900):
        for lid, sl_id in db.execute(select(LocationBin.location_id, LocationBin.shelf_level_id)
                                     .where(LocationBin.location_id.in_(ids[i:i + 900]))):
            if sl_id and sl_id in sh["by_id"]:
                extra.setdefault(lid, set()).add(sh["by_id"][sl_id])
            else:
                own_bins.add(lid)
    by_bay: dict[tuple, list] = {}
    for r in locs:
        by_bay.setdefault((canon(r[1] or ""), canon(r[2] or "")), []).append(r)
    beams: dict = {}
    for key, rows in by_bay.items():
        p = placed.get(key)
        if p is None:
            for r in rows:
                out.by_loc[r[0]] = ("unplaced", None, ())
            continue
        b = p.bay
        lv = level_stack(b.struct, [r[3] for r in rows], sh["levels"].get(key, {}), b.base,
                         beam_of(db, b.struct, cache=beams), b.levels)
        zs = {n: x["z"] for x in lv["levels"] for n in (x["n"],)}
        cx, cy = p.x + p.w / 2, p.y + p.d / 2
        memo: dict = {}

        def at(z):
            if z not in memo:
                memo[z] = resolve(out.fences, cx, cy, z)
            return memo[z]

        for r in rows:
            levels = set(extra.get(r[0], ()))
            if r[3] and not r[5] and (r[0] in own_bins or not levels):
                levels.add(r[3])
            if not levels or (r[5] and not extra.get(r[0])):  # genérico: a estante toda
                zz = list(zs.values())
            else:
                zz = [zs.get(lv["index"].get(level_id(c))) for c in levels]
            out.by_loc[r[0]] = combine([at(z) for z in zz]) if zz else at(None)
    return out


# --------------------------------------------------------------------------- produtos
def product_reqs(db: Session, product_ids) -> dict[int, Optional[Req]]:
    """Exigência de cada produto (None = sem exigência)."""
    from models import Product

    ids = sorted(set(product_ids))
    out: dict[int, Optional[Req]] = {}
    for i in range(0, len(ids), 900):
        for pid, a, b, h, dk, hz in db.execute(select(Product.id, Product.temp_min, Product.temp_max, Product.rh_max,
                                                      Product.light_protect, Product.hazard_class)
                                               .where(Product.id.in_(ids[i:i + 900]))):
            r = Req(_f(a), _f(b), _f(h), bool(dk), (hz or "").strip().upper())
            out[pid] = r if (r.t_min is not None or r.t_max is not None or r.rh_max is not None or r.dark or r.haz) else None
    return out


def overlap(a: tuple, b: tuple) -> Optional[tuple]:
    """Faixa comum de duas faixas de temperatura (mín., máx.; None = sem limite). None se não há sobreposição."""
    lo = a[0] if b[0] is None else b[0] if a[0] is None else max(a[0], b[0])
    hi = a[1] if b[1] is None else b[1] if a[1] is None else min(a[1], b[1])
    if lo is not None and hi is not None and lo > hi + 1e-9:
        return None
    return lo, hi


def setpoint(rng: Range, reqs) -> Optional[tuple]:
    """Cerca ajustável: faixa em que ela tem de ser mantida para atender a todos os produtos (None = impossível)."""
    cur: Optional[tuple] = (rng.t_min, rng.t_max)
    for r in reqs:
        if r is None or (r.t_min is None and r.t_max is None):
            continue
        cur = overlap(cur, (r.t_min, r.t_max))
        if cur is None:
            return None
    return cur


def check(rng: Optional[Range], req: Optional[Req]) -> tuple[Optional[bool], list[str]]:
    """(conforme?, motivos). None = não verificado (exigência num endereço sem faixa)."""
    if req is None:
        return True, []
    if rng is None:
        return None, [_("endereço sem faixa definida")]
    why = []
    if rng.adj and (req.t_min is not None or req.t_max is not None):  # cerca ajustável: basta ter faixa em comum
        if overlap((rng.t_min, rng.t_max), (req.t_min, req.t_max)) is None:
            why.append(_("exige {a}; a faixa de ajuste da cerca é {b}", a=temp_text(req.t_min, req.t_max),
                         b=temp_text(rng.t_min, rng.t_max)))
        req = Req(None, None, req.rh_max, req.dark, req.haz)
    if req.t_min is not None and (rng.t_min is None or rng.t_min < req.t_min - 1e-9):
        why.append(_("exige a partir de {a} °C; o local garante {b}", a=fmt_num(req.t_min, 1),
                     b=temp_text(rng.t_min, rng.t_max) if rng.t_min is not None or rng.t_max is not None else _("sem mínima")))
    if req.t_max is not None and (rng.t_max is None or rng.t_max > req.t_max + 1e-9):
        why.append(_("exige até {a} °C; o local garante {b}", a=fmt_num(req.t_max, 1),
                     b=temp_text(rng.t_min, rng.t_max) if rng.t_min is not None or rng.t_max is not None else _("sem máxima")))
    if req.rh_max is not None and (rng.rh_max is None or rng.rh_max > req.rh_max + 1e-9):
        why.append(_("exige umidade até {a}%; o local {b}", a=fmt_num(req.rh_max, 0),
                     b=_("garante até {v}%", v=fmt_num(rng.rh_max, 0)) if rng.rh_max is not None else _("não garante umidade")))
    if req.dark and not rng.dark:
        why.append(_("exige proteção da luz; o local não é protegido"))
    if req.haz and req.haz not in rng.haz:
        why.append(_("classe de risco {c} não permitida no local", c=req.haz))
    return (not why), why


def fits(rng: Optional[Range], req: Optional[Req]) -> bool:
    """Pode ficar ali (para os otimizadores): conforme. Sem faixa, só o que não exige nada."""
    return check(rng, req)[0] is True


# --------------------------------------------------------------------------- relatório
def conformity(db: Session, branch_id: int, warehouse_id: Optional[int], cl: Optional[Climate] = None) -> dict:
    """Endereços sem faixa / em conflito e itens do estoque fora da faixa ou não verificados."""
    from models import Product, StockItem

    cl = cl or address_climate(db, branch_id, warehouse_id)
    ids = list(cl.by_loc)
    items = []
    for i in range(0, len(ids), 900):
        items += list(db.execute(select(StockItem.location_id, StockItem.product_id, Product.sku, Product.name,
                                        StockItem.quantity)
                                 .join(Product, Product.id == StockItem.product_id)
                                 .where(StockItem.location_id.in_(ids[i:i + 900]), StockItem.quantity > 0)))
    reqs = product_reqs(db, [it[1] for it in items])
    # cercas ajustáveis: a faixa em que cada uma tem de ser mantida para todos os produtos guardados nela
    adj: dict[tuple, list] = {}
    for lid, pid, *_r in items:
        st = cl.by_loc.get(lid, ("none", None, ()))
        if st[0] == "ok" and st[1].adj:
            adj.setdefault((st[1], st[2]), []).append(pid)
    setpoints, sp_of = [], {}
    for (rng, names), pids in adj.items():
        sp = setpoint(rng, [reqs.get(p) for p in pids])
        sp_of[(rng, names)] = sp
        setpoints.append({"fences": ", ".join(names), "range": temp_text(rng.t_min, rng.t_max)
                          if rng.t_min is not None or rng.t_max is not None else "",
                          "keep": temp_text(*sp) if sp is not None and (sp[0] is not None or sp[1] is not None) else "",
                          "ok": sp is not None})
    bad, unv, ok = [], [], 0
    by_loc_conf: dict[int, str] = {}
    rank = {"bad": 3, "unv": 2, "ok": 1}
    for lid, pid, sku, name, qty in items:
        st = cl.by_loc.get(lid, ("none", None, ()))
        req = reqs.get(pid)
        res, why = check(st[1] if st[0] == "ok" else None, req)
        if (res is True and req is not None and (req.t_min is not None or req.t_max is not None)
                and st[0] == "ok" and st[1].adj and sp_of.get((st[1], st[2]), ()) is None):
            res, why = False, [_("faixa sem sobreposição com a de outros produtos da mesma cerca ajustável")]
        row = {"loc": lid, "address": cl.addr.get(lid, ""), "aisle": cl.aisle.get(lid, ""), "pid": pid, "sku": sku, "name": name, "qty": float(qty),
               "req": req.text() if req else "", "where": st[1].text() if st[1] else "", "why": why,
               "fences": ", ".join(st[2])}
        if res is True:
            ok += 1
            c = "ok"
        elif res is None:
            unv.append(row)
            c = "unv"
        else:
            bad.append(row)
            c = "bad"
        if rank[c] > rank.get(by_loc_conf.get(lid, ""), 0):
            by_loc_conf[lid] = c
    no_range = sorted(({"loc": lid, "address": cl.addr.get(lid, ""), "aisle": cl.aisle.get(lid, ""), "state": st[0], "fences": ", ".join(st[2])}
                       for lid, st in cl.by_loc.items() if st[0] != "ok"), key=lambda r: r["address"])
    return {"climate": cl, "bad": bad, "unv": unv, "ok": ok, "no_range": no_range, "counts": cl.counts(), "setpoints": setpoints,
            "by_loc_conf": by_loc_conf, "n_items": len(items)}


def warn_moved(db: Session, branch_id: int, warehouse_id: Optional[int], loc_ids) -> str:
    """Aviso depois de mexer em bins: itens desses endereços que ficaram fora da faixa (só com cercas na planta)."""
    ids = [i for i in dict.fromkeys(loc_ids) if i]
    cl = address_climate(db, branch_id, warehouse_id, ids)
    if not cl.active:
        return ""
    bad = conformity(db, branch_id, warehouse_id, cl)["bad"]
    if not bad:
        return ""
    lst = ", ".join(f"{r['sku']} @ {r['address']}" for r in bad[:4]) + ("…" if len(bad) > 4 else "")
    return _("Atenção: {n} item(ns) ficaram fora da faixa de armazenagem exigida ({v}).", n=len(bad), v=lst)


def req_of(t_min=None, t_max=None, rh_max=None, dark=False, haz="") -> Optional[Req]:
    """Exigência a partir dos campos do produto (None = não exige nada)."""
    r = Req(_f(t_min), _f(t_max), _f(rh_max), bool(dark), (haz or "").strip().upper())
    return r if (r.t_min is not None or r.t_max is not None or r.rh_max is not None or r.dark or r.haz) else None


def range_problems(db: Session, product_id: Optional[int], location_id: int, req: Optional[Req] = None,
                   use_req: bool = False, cond: Optional[str] = None) -> list[str]:
    """Motivos para o produto NÃO ficar no endereço: a condição de armazenagem (tipo de estrutura) e a faixa (cercas da
    planta). Lista vazia = atende, ou o produto não exige nada; sem cerca na planta a faixa não é conferida.
    Cerca ajustável: também confere se a faixa do produto tem algo em comum com a dos produtos que já estão guardados
    nela. Usado para pedir confirmação ao mover saldo ou trocar o endereço padrão. `use_req`: confere a exigência `req` (a do formulário, ainda não gravada) em vez da do cadastro
    (e `cond`, a condição do formulário)."""
    from models import StorageLocation
    from services.storage_check import condition_problem
    from services.structure_kinds import location_conditions, product_conditions

    loc = db.get(StorageLocation, location_id) if location_id else None
    if loc is None:
        return []
    if not use_req:
        cond = product_conditions(db, [product_id]).get(product_id) if product_id else ""
    bad = condition_problem(cond or "", location_conditions(db, [loc.id]).get(loc.id, "")) if cond else ""
    return ([bad] if bad else []) + _fence_problems(db, product_id, loc, req, use_req)


def _fence_problems(db: Session, product_id: Optional[int], loc, req: Optional[Req], use_req: bool) -> list[str]:
    from models import StockItem

    if not use_req:
        req = product_reqs(db, [product_id]).get(product_id) if loc is not None and product_id else None
    if loc is None or req is None:
        return []
    cl = address_climate(db, loc.branch_id, loc.warehouse_id, [loc.id])
    if not cl.active:
        return []
    st = cl.by_loc.get(loc.id, ("none", None, ()))
    if st[0] == "conflict":
        return [_("o endereço está em cercas com faixas diferentes ({v})", v=", ".join(st[2]))]
    rng = st[1] if st[0] == "ok" else None
    ok, why = check(rng, req)
    if ok is None:
        return [_("o endereço está fora das cercas da planta: a faixa exigida não tem como ser garantida")]
    if not ok or not rng.adj or (req.t_min is None and req.t_max is None):
        return why
    # cerca ajustável: a faixa comum com os produtos que já estão nela
    full = address_climate(db, loc.branch_id, loc.warehouse_id)
    same = [lid for lid, x in full.by_loc.items() if x[0] == "ok" and x[1] == rng and x[2] == st[2]]
    others = set()
    for i in range(0, len(same), 900):
        others |= {pid for pid, in db.execute(select(StockItem.product_id).where(
            StockItem.location_id.in_(same[i:i + 900]), StockItem.quantity > 0, StockItem.product_id != (product_id or 0)))}
    reqs = [r for r in product_reqs(db, others).values() if r is not None]
    now = setpoint(rng, reqs)
    if now is not None and setpoint(rng, reqs + [req]) is None:
        return [_("exige {a}; a cerca ajustável {f} já está em {b} pelos produtos guardados nela",
                  a=temp_text(req.t_min, req.t_max), f=", ".join(st[2]), b=temp_text(*now))]
    return []


def range_warning(sku: str, address: str, why: list[str]) -> str:
    return _("Atenção: {sku} em {address} fica fora da faixa de armazenagem exigida: {v}.", sku=sku, address=address,
             v="; ".join(why))


STATE_LABELS = {"ok": "Com faixa", "none": "Sem faixa (fora das cercas)", "unplaced": "Estante fora da planta",
                "conflict": "Conflito entre cercas"}


def state_label(s: str) -> str:
    return _(STATE_LABELS.get(s, s))
