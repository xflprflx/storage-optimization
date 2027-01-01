"""
Plano de ação da otimização (os dois modos), em uma estrutura única usada pela tela, pelo Excel e pelo PDF:

  - cabeçalho: título, modo, data, escopo e parâmetros usados
  - indicadores antes × depois (com variação)
  - passo a passo numerado (ordem de execução, agrupado por corredor/endereço)
  - de-para detalhado
  - bins por tipo antes × depois
  - avisos
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Optional

from services.layout_service import natural_key
from services.addressing import split_address
from services.pool_optimizer import vacated
from services.i18n import N_, _, fmt_num, localize_number_text


def _addr_key(address: str):
    return tuple(natural_key(p) for p in split_address(address))


def _fmt(v, places=None) -> str:
    """Número para leitura. Sem ``places`` (quantidades): sem zeros à direita e sem arredondar a fração (3; 2,5)."""
    if v is None:
        return "—"
    if places is None:
        return fmt_num(round(Decimal(str(v)), 4))
    s = f"{v:,.{places}f}"
    return localize_number_text(s)


@dataclass
class Kpi:
    label: str
    before: Optional[float]
    after: Optional[float]
    unit: str = ""
    lower_is_better: bool = True
    places: int = 0

    @property
    def delta(self) -> Optional[float]:
        if self.before is None or self.after is None:
            return None
        return self.after - self.before

    @property
    def pct(self) -> Optional[float]:
        if self.delta is None or not self.before:
            return None
        return self.delta / self.before * 100.0

    @property
    def good(self) -> Optional[bool]:
        d = self.delta
        if d is None or abs(d) < 1e-9:
            return None
        return (d < 0) == self.lower_is_better


@dataclass
class Step:
    n: int
    group: str  # corredor / endereço de agrupamento
    action: str  # Trocar bins, Retirar, Colocar, Mover, Providenciar, Liberar…
    where: str  # endereço / origem
    detail: str  # texto do passo
    to: str = ""  # destino (de-para)
    qty: str = ""
    kind: str = "info"  # css: change, add, remove, move, info
    status: str = ""  # situação do destino no momento do passo (livre agora / livre após o passo N …)
    alert: str = ""  # condição de armazenagem do item que este passo não atende (services/storage_check)


@dataclass
class ActionPlan:
    title: str
    mode: str
    created: datetime
    scope: list  # [(rótulo, valor)]
    params: list  # [(rótulo, valor)]
    kpis: list = field(default_factory=list)
    steps: list = field(default_factory=list)
    depara_cols: list = field(default_factory=list)
    depara: list = field(default_factory=list)  # linhas (listas)
    visuals: list = field(default_factory=list)  # [{"label", "before": [(tipo, n, larg_cm)], "after": [...]}]
    by_type: list = field(default_factory=list)  # [(código, antes, depois)]
    warnings: list = field(default_factory=list)
    alerts: list = field(default_factory=list)  # condições de armazenagem não atendidas (services/storage_check)
    changes: list = field(default_factory=list)  # o que mudou por SKU, no Pool (services/plan_summary.SkuChange)
    applicable: bool = True

    @property
    def changes_by_group(self) -> list:
        from services.plan_summary import grouped

        return grouped(self.changes)

    @property
    def n_steps(self) -> int:
        return len(self.steps)


# --------------------------------------------------------------------------- #
# Modo "Por endereço"
# --------------------------------------------------------------------------- #
def _cfg_text(cfg: dict, types) -> str:
    if not cfg:
        return _("nenhuma bin")
    return " + ".join(f"{n}× {types[t].code if t in types else t}" for t, n in sorted(cfg.items()) if n)


def _placement_by_level(pl: Optional[dict], own) -> dict:
    """{nível (texto, '' = próprio): {tipo: qtd}}"""
    out: dict[str, dict[int, int]] = {}
    for key, cfg in (pl or {}).items():
        lv = "" if key == own else (key[4] if isinstance(key, tuple) else str(key))
        d = out.setdefault(lv, {})
        for t, n in cfg.items():
            if n:
                d[t] = d.get(t, 0) + n
    return out


def build_address_plan(results, summary, types, scope: list, params: list, contents: Optional[dict] = None,
                       staging: str = N_("ÁREA DE ESPERA"), alerts: Optional[list] = None) -> ActionPlan:
    plan = ActionPlan(_("Plano de ação — Otimização por endereço"), "address", datetime.now(), scope, params,
                      alerts=list(alerts or []))
    act = sorted([r for r in results if r.applicable], key=lambda r: _addr_key(r.address))
    s = summary
    changed = len(act)
    plan.kpis = [
        Kpi(N_("Bins"), s.bins_before, s.bins_after, "", True),
        Kpi(_("Volume das bins"), s.volume_before, s.volume_after, " L", True, 1),
        Kpi(_("Largura de frente"), s.width_before, s.width_after, " cm", True),
        Kpi(_("Enchimento médio"), s.fill_before, s.fill_after, "%", False, 1),
        Kpi(_("Endereços com ação"), None, changed, "", True),
    ]
    n = 0
    for sp in getattr(s, "splits", None) or []:  # bin pai <-> compartimentos: antes de distribuir as bins
        pc = types[sp["parent"]].code if sp["parent"] in types else str(sp["parent"])
        cc = types[sp["child"]].code if sp["child"] in types else str(sp["child"])
        if sp["split"]:
            n += 1
            plan.steps.append(Step(n, _("Preparar"), _("Fracionar"), _("bins pai que sobram"),
                                   _("Fracionar {n}× {parent} em {made}× {child} (colocar a divisória)", n=sp["split"],
                                     parent=pc, made=sp["split"] * sp["k"], child=cc), "", f"{sp['split']}× {pc}", "change"))
        if sp["join"]:
            n += 1
            plan.steps.append(Step(n, _("Preparar"), _("Juntar"), _("compartimentos que sobram"),
                                   _("Juntar {made}× {child} em {n}× {parent} conforme forem retirados dos endereços (tirar a "
                                     "divisória: os compartimentos de uma mesma bin pai)", n=sp["join"], parent=pc, made=sp["join"] * sp["k"], child=cc),
                                   "", f"{sp['join'] * sp['k']}× {cc}", "change"))
    for r in act:
        aisle = (split_address(r.address) or [""])[0]
        before_lv = _placement_by_level(r.current_placement, r.own_level) if r.current_placement else {"": dict(r.current)}
        after_lv = _placement_by_level(r.placement, r.own_level) if r.placement else {"": dict(r.suggested or {})}
        if not r.current_placement and not r.current:
            before_lv = {}
        levels = sorted(set(before_lv) | set(after_lv), key=lambda x: (x != "", natural_key(x) if x else 0))
        sub = []
        for lv in levels:
            b, a = before_lv.get(lv, {}), after_lv.get(lv, {})
            where = r.address + (_(" (nível {lv})", lv=lv) if lv else "")
            for t in sorted(set(b) | set(a)):
                d = a.get(t, 0) - b.get(t, 0)
                code = types[t].code if t in types else str(t)
                if d < 0:
                    sub.append((N_("Retirar"), where, f"Retirar {-d}× {code}", f"{-d}× {code}", "remove"))
                elif d > 0:
                    sub.append((_("Colocar"), where, f"Colocar {d}× {code}", f"{d}× {code}", "add"))
        if r.status == "liberar" and not any((r.suggested or {}).values()):  # quem cede só parte das bins: os passos acima
            sub = [(N_("Liberar"), r.address, _("Retirar todas as bins ({cfg_text}) — endereço sem saldo", cfg_text=_cfg_text(r.current, types)),
                    _cfg_text(r.current, types), "remove")]
        # retirar antes de colocar
        sub.sort(key=lambda x: 0 if x[0] in ("Retirar", "Liberar") else 1)
        if r.status == "orfao":
            sub = [(N_("Retirar"), r.address, _("{tag}: retirar {fmt} un. de {sku} — fica fora de bin no endereço (órfão, sem destino no plano: tratar à mão)", tag=tag, fmt=_fmt(q), sku=sku), f"{_fmt(q)} un.", "remove")
                   for sku, addr_, tag, q in (getattr(s, "orphans", None) or []) if addr_ == r.address] + sub
        cc = (contents or {}).get(r.id)
        if cc and r.status not in ("liberar", "orfao"):
            # 1) esvaziar as bins que mudam (para a área de espera) … 3) guardar nas bins novas
            pre = [(_("Esvaziar"), r.address, _("Tirar {fmt} un. de {sku} da {tag} e levar para a {staging}", fmt=_fmt(q), sku=sku, tag=tag, staging=staging), f"{_fmt(q)} un.",
                    "remove", sku) for tag, sku, q in cc["empty"]]
            loose = dict(cc.get("loose") or {})  # o que já está fora de bin no endereço entra direto; o resto vem da espera
            post = []
            for tag, items in cc["store"]:
                near = {}
                for sku, q in items:
                    if loose.get(sku, 0) > 0:
                        near[sku] = min(q, loose[sku])
                        loose[sku] -= near[sku]
                src = [_("{fmt} un. de {sku} que estavam fora de bin no endereço", fmt=_fmt(q), sku=sku) for sku, q in near.items()]
                if any(q > near.get(sku, 0) for sku, q in items):
                    src.insert(0, _("vindos da {staging}", staging=staging))
                post.append((_("Guardar"), r.address, f"{tag}: guardar " + " + ".join(
                    _("{fmt} un. de {sku}", fmt=_fmt(q), sku=sku) for sku, q in items) + f" ({'; '.join(src)})", "", "add"))
            post += [(_("Deixar fora de bin"), r.address, _("{fmt} un. de {sku} não cabem nas bins do plano: ficam fora de bin no endereço",
                                                            fmt=_fmt(-q), sku=sku), f"{_fmt(-q)} un.", "info") for sku, q in loose.items() if q < 0]
            keep = [(_("Manter"), r.address, _("Ficam no lugar, com o que já guardam: {v}", v="; ".join(
                a if a == b else _("{a} passa a ser {b}", a=a, b=b) for a, b in cc["keep"])), "", "info")] if (
                any(a != b for a, b in cc.get("keep", []))) else []
            sub = keep + pre + sub + post
        for action, where, detail, qty, kind, *who in sub:  # who = o SKU que vai para a área de espera
            n += 1
            plan.steps.append(Step(n, _("Corredor {aisle}", aisle=aisle), action, where, detail, "", qty, kind))
            if who:
                _flag(plan.steps[-1], plan.alerts, who[0], ("transit",))
        plan.depara.append([
            r.address, r.status_label, _cfg_text(r.current, types), _cfg_text(r.suggested or {}, types),
            r.bins_delta, round(r.volume_delta, 1), round(r.width_delta, 1),
            None if r.fill_now is None else round(r.fill_now, 1), None if r.fill_after is None else round(r.fill_after, 1),
            "; ".join(r.notes),
        ])
        if len(plan.visuals) < 60:
            plan.visuals.append({
                "label": r.address,
                "before": [(types[t].code if t in types else str(t), n_, types[t].w if t in types else None)
                           for t, n_ in sorted(r.current.items()) if n_],
                "after": [(types[t].code if t in types else str(t), n_, types[t].w if t in types else None)
                          for t, n_ in sorted((r.suggested or {}).items()) if n_],
            })
    plan.depara_cols = [N_("Endereço"), N_("Situação"), _("Bins antes"), _("Bins depois"), "Δ bins", "Δ volume (L)", _("Δ largura (cm)"),
                        _("Enchimento antes (%)"), _("Enchimento depois (%)"), _("Observações")]
    # bins por tipo
    before: dict[int, int] = {}
    after: dict[int, int] = {}
    for r in results:
        for t, q in r.current.items():
            before[t] = before.get(t, 0) + q
        cfg = r.suggested if r.applicable else r.current
        for t, q in (cfg or {}).items():
            after[t] = after.get(t, 0) + q
    plan.by_type = [(types[t].code if t in types else str(t), before.get(t, 0), after.get(t, 0))
                    for t in sorted(set(before) | set(after), key=lambda t: types[t].code if t in types else str(t))]
    others = {k: v for k, v in s.by_status.items() if k in ("inviavel", "sem_dados")}
    if getattr(s, "orphans", None):
        plan.warnings.append(_("{len} item(ns) ficam órfãos (fora de bin) para liberar bins aos itens filtrados.", len=len(s.orphans)))
    if others.get("inviavel"):
        plan.warnings.append(_("{inviavel} endereço(s) inviáveis com as restrições escolhidas — ficam como estão.", inviavel=others['inviavel']))
    if others.get("sem_dados"):
        plan.warnings.append(_("{sem_dados} endereço(s) com SKU sem dimensões — ficam como estão.", sem_dados=others['sem_dados']))
    if not act:
        plan.warnings.append(_("Nenhuma ação: os endereços do escopo já estão no melhor arranjo para os parâmetros escolhidos."))
    return plan


# --------------------------------------------------------------------------- #
# Sequenciamento das movimentações (dependências + área de espera)
# --------------------------------------------------------------------------- #
def sequence_moves(moves: list, addr, staging: str = N_("ÁREA DE ESPERA"), joins: Optional[list] = None) -> list[dict]:
    """Ordena as movimentações para que cada destino esteja livre quando chegar a vez dele.

    - Uma movimentação PARA a bin X depende das movimentações que TIRAM de X outros SKUs (que saem de lá).
    - Executa em "ondas": cada onda tem só passos cujo destino já está livre (podem ser feitos em qualquer ordem).
    - Se sobrar um ciclo (A→B e B→A, ou maior), um item vai para a ÁREA DE ESPERA e volta depois, quando o
      destino dele estiver livre.
    - `joins` (operações "join" de PoolResult.reshape cuja bin pai o plano usa): a divisória sai depois que os
      compartimentos esvaziam e antes de guardar na bin pai. Passo com "join" = a operação e "move" = None.
    Retorna [{"wave", "move", "leg": "direct"|"to_staging"|"from_staging", "after": [nº dos passos que liberam]}]
    na ordem de execução (o nº do passo é a posição + 1)."""
    from itertools import count

    ids = count()
    nodes = []  # cada nó: dict(move, leg, blockers=set(node ids))
    for mv in moves:
        nodes.append({"id": next(ids), "move": mv, "leg": "direct"})
    out_of: dict[int, list] = {}  # bin -> nós que tiram algo dela
    for n in nodes:
        mv = n["move"]
        for k in {mv.src_bin.id} if mv.src_bin is not None else set(getattr(mv, "frees", ())):
            out_of.setdefault(k, []).append(n)
        out_of.setdefault(("D", mv.src_loc), []).append(n)  # endereço direto na estrutura: ele todo faz o papel da bin
    for n in nodes:
        dst = n["move"].dst_bin
        n["blockers"] = {o["id"] for o in out_of.get(dst.id, []) if o["move"].sku != n["move"].sku} if dst is not None else set()
    for op in joins or []:
        j = {"id": next(ids), "move": None, "leg": "join", "join": op}
        j["blockers"] = {o["id"] for b in op["removed"] for o in out_of.get(b.id, [])}
        made = {c.id for c in op["created"]}
        for n in nodes:
            if n["move"] is not None and made & {b.id for b in (n["move"].src_bin, n["move"].dst_bin) if b is not None}:
                n["blockers"].add(j["id"])
        nodes.append(j)
    walk = lambda n: (_addr_key(n["join"]["address"]), (), "") if n["move"] is None else (_addr_key(addr(n["move"].src_loc)) if n["move"].src_loc else (), _addr_key(addr(n["move"].dst_loc)),  # noqa: E731
                      n["move"].sku)
    remaining = {n["id"]: n for n in nodes}
    freed_by: dict[int, int] = {}  # nó -> nº do passo que liberou (o passo dele ou a ida para a espera)
    done: set[int] = set()
    seq: list[dict] = []
    wave = 0
    while remaining:
        wave += 1
        ready = sorted((n for n in remaining.values() if n["blockers"] <= done), key=walk)
        if not ready:
            # ciclo: manda para a espera o primeiro item (na ordem de caminhada) que segura um destino
            holding = {b for n in remaining.values() for b in n["blockers"]}
            cand = sorted((n for n in remaining.values() if n["id"] in holding and n["move"] is not None), key=walk)[0]
            seq.append({"wave": wave, "move": cand["move"], "leg": "to_staging", "after": []})
            freed_by[cand["id"]] = len(seq)
            done.add(cand["id"])  # a bin de origem foi esvaziada
            cand2 = dict(cand, id=next(ids), leg="from_staging")
            del remaining[cand["id"]]
            remaining[cand2["id"]] = cand2
            continue
        for n in ready:
            seq.append({"wave": wave, "move": n["move"], "leg": n["leg"], "join": n.get("join"),
                        "after": sorted(freed_by[b] for b in n["blockers"] if b in freed_by)})
            freed_by[n["id"]] = len(seq)
            done.add(n["id"])
            del remaining[n["id"]]
    return seq


# --------------------------------------------------------------------------- #
# Modo "Cega aos endereços" (pool de bins)
# --------------------------------------------------------------------------- #
def _vacated(op: dict) -> bool:
    """Bin levada a outro endereço que hoje guarda algo: só pode sair depois que o plano a esvazia."""
    return op["kind"] == "move" and any(b.orig for b in op["removed"])


def plan_sequence(results, addr, staging: str) -> tuple[list, list]:
    """(passos das movimentações na ordem de execução, operações nas bins que vêm no meio delas: junções de
    compartimentos e bins levadas a outro endereço, depois de esvaziar e antes de guardar)."""
    plans = [p for r in results for p in r.plans]
    ops = [op for r in results for op in (r.reshape or [])]
    used_bins = {b.id for p in plans for b, _q in p.allocations + p.orig_bins}
    early = [op for op in ops if op["kind"] == "join" and any(c.id in used_bins for c in op["created"])]
    early += [op for op in ops if _vacated(op)]
    return sequence_moves([mv for p in plans for mv in p.moves + p.stores], addr, staging, early), early


def _loose_step(n: int, group: str, src: str, b, dst: str, sku: str, qty: str, text: str) -> Step:
    """O saldo que o plano deixa fora de bin no próprio endereço; o que já está assim não dá trabalho."""
    if b is None:
        text = _("{fmt} un. de {sku} já estão fora de bin e continuam no endereço (nada a fazer)", fmt=qty, sku=sku)
    return Step(n, group, _("Deixar fora de bin"), src, text, dst, f"{qty} un.", "info" if b is None else "remove")


def _stay_step(n: int, src: str, sku: str, qty: str) -> Step:
    """O saldo sem bin no plano que continua na bin de hoje, porque o plano não a dá a ninguém."""
    return Step(n, _("Sem bin"), _("Continua na bin"), src,
                _("{fmt} un. de {sku} não têm bin no plano e continuam na bin de hoje (nada a fazer)", fmt=qty, sku=sku),
                src, f"{qty} un.", "info")


def _flag(step: Step, alerts: list, sku: str, kinds: tuple, loc: Optional[int] = None) -> Step:
    """Escreve no próprio passo o aviso de condição de armazenagem do SKU, para quem executa ler ali."""
    a = next((a for a in alerts if a.sku == sku and a.kind in kinds and a.loc == loc), None)
    if a is not None:
        step.alert = _("ATENÇÃO: {sku} exige {need} — {why}", sku=sku, need=a.need, why=a.why)
    return step


def _rehome_steps(plan: ActionPlan, items: list, n: int) -> int:
    """Itens sem saldo que trocam de endereço padrão (services/pool_rehome): os passos e o aviso. Retorna o nº do
    último passo."""
    group = _("Realocar itens sem saldo")
    for x in items:
        n += 1
        who = ", ".join(x.takers[:5]) + ("…" if len(x.takers) > 5 else "")
        if x.dst_loc is None:
            plan.steps.append(Step(n, group, _("Definir endereço"), x.src_address,
                                   _("{sku} está sem saldo e perde o endereço padrão {src} para {who}. Não sobra endereço "
                                     "livre no escopo: escolha outro no cadastro do produto", sku=x.sku, src=x.src_address,
                                     who=who), "", "0", "remove", _("sem endereço livre: definir à mão")))
            _flag(plan.steps[-1], plan.alerts, x.sku, ("lost",))
            continue
        dst = x.dst_address + (f" · {x.dst_bin.tag}" if x.dst_bin is not None else "")
        text = (_("{sku} está sem saldo: trocar o endereço padrão de {src} para {dst}, onde o plano reserva espaço para "
                  "ele (nenhuma unidade a mover)", sku=x.sku, src=x.src_address, dst=dst) if x.planned else
                _("{sku} está sem saldo e o plano usa o endereço padrão dele para {who}: trocar o endereço padrão de {src} "
                  "para {dst} (nenhuma unidade a mover)", sku=x.sku, who=who, src=x.src_address, dst=dst))
        status = _("livre quando sair: ") + ", ".join(x.waits) if x.waits else _("livre agora")
        plan.steps.append(_flag(Step(n, group, _("Realocar"), x.src_address, text, dst, "0", "change", status),
                                plan.alerts, x.sku, ("default",), x.dst_loc))
    moved, lost = [x for x in items if x.dst_loc], [x for x in items if not x.dst_loc]
    if moved:
        plan.warnings.append(_("{n} item(ns) sem saldo mudam de endereço padrão neste plano: {v}", n=len(moved),
                               v=", ".join(f"{x.sku} ({x.src_address} → {x.dst_address})" for x in moved[:10])
                               + ("…" if len(moved) > 10 else "")) + ".")
    if lost:
        plan.warnings.append(_("{n} item(ns) sem saldo perdem o endereço padrão e não há outro livre no escopo (defina à "
                               "mão): {v}", n=len(lost), v=", ".join(f"{x.sku} ({x.src_address})" for x in lost[:10])
                               + ("…" if len(lost) > 10 else "")) + ".")
    return n


def _which(op: dict) -> str:
    """Quais bins mudam de forma: " (P #2 → 1/2 P #3 + 1/2 P #4)"."""
    return " (" + " → ".join(" + ".join(b.tag for b in op[k]) for k in ("removed", "created")) + ")"


def _join_step(n: int, group: str, op: dict, lvl, code) -> Step:
    return Step(n, group, _("Juntar"), lvl(op),
                _("Tirar a divisória: {k}× {child} (vazios) voltam a ser 1× {parent}", parent=code(op["parent"]),
                  k=op["k"], child=code(op["child"])) + _which(op), "", f"{op['k']}× {code(op['child'])}", "change")


def _renumbered(results) -> list[tuple]:
    """[(endereço, [(identificação da bin no plano, a que ela terá depois de aplicado)])]: ao gravar, as bins dos
    endereços que mudam de forma são numeradas de novo (pool_family.renumber)."""
    from dataclasses import replace

    from services.pool_family import renumber

    out = []
    for r in results:
        locs = {b.location_id for op in (r.reshape or []) for b in op["removed"] + op["created"]}
        old = [b for b in r.bins if b.location_id in locs]
        new = [replace(b) for b in old]
        renumber(new)
        by: dict[str, list] = {}
        for a, b in zip(old, new):
            if a.seq != b.seq:
                by.setdefault(a.address, []).append((a.tag, b.tag))
        out += by.items()
    return sorted(((a, sorted(v)) for a, v in out), key=lambda x: _addr_key(x[0]))


def build_pool_plan(results, locs, types, scope: list, params: list, unlimited: bool,
                    staging: str = N_("ÁREA DE ESPERA"), alerts: Optional[list] = None) -> ActionPlan:
    title = _("Plano de ação — Pool de bins") + (" (dimensionamento com bins ilimitadas)" if unlimited else "")
    plan = ActionPlan(title, "pool_unlimited" if unlimited else "pool", datetime.now(), scope, params,
                      alerts=list(alerts or []))
    plan.applicable = not unlimited and not any(r.shortage for r in results)
    code = lambda t: types[t].code if t in types else str(t)  # noqa: E731
    addr = lambda l: locs[l][0] if l in locs else "?"  # noqa: E731
    if not unlimited:
        from services.plan_summary import sku_changes

        plan.changes = sku_changes(results, locs, types)
    plans = [p for r in results for p in r.plans]
    by_type: dict[int, list] = {}
    for r in results:
        for t, v in r.by_type.items():
            bt = by_type.setdefault(t, [0, 0])
            bt[0] += v["existing"]
            bt[1] += v["needed"]
    plan.by_type = [(code(t), v[0], v[1]) for t, v in sorted(by_type.items(), key=lambda kv: code(kv[0]))]
    used_before = sum(r.bins_used_before for r in results)
    used_after = sum(r.bins_used_after for r in results)
    n = 0
    if unlimited:
        plan.kpis = [Kpi(_("Bins existentes no escopo"), sum(v[0] for v in by_type.values()), None),
                     Kpi(_("Bins usadas hoje (estimado)"), used_before, None),
                     Kpi(_("Bins necessárias (ideal)"), None, used_after),
                     Kpi(_("Tipos de bin no plano"), None, len([1 for v in by_type.values() if v[1]]), "", False)]
        for c, have, need in plan.by_type:
            if need > have:
                n += 1
                plan.steps.append(Step(n, _("Providenciar bins"), _("Providenciar"), c, _("Providenciar {v}× {c} (necessárias {need}, existentes {have})", v=need - have, c=c, need=need, have=have), "", f"{need - have}× {c}", "add"))
            elif have > need:
                n += 1
                plan.steps.append(Step(n, _("Bins que sobram"), _("Sobra"), c, _("Sobram {v}× {c} (necessárias {need}, existentes {have})", v=have - need, c=c, need=need, have=have), "", f"{have - need}× {c}", "remove"))
        for p in sorted(plans, key=lambda p: p.sku):
            per: dict[int, list] = {}
            for b, q in p.allocations:
                per.setdefault(b.type_id, []).append(q)
            for t, qs in per.items():
                n += 1
                plan.steps.append(Step(n, _("Armazenamento por SKU"), _("Armazenar"), p.sku,
                                       f"{p.sku}: {len(qs)}× {code(t)} ({' + '.join(_fmt(q) for q in qs)} un.)",
                                       "", f"{len(qs)}× {code(t)}", "info"))
            plan.depara.append([p.sku, p.needed, ", ".join(f"{addr(l)} ({_fmt(q)})" for l, q in sorted(p.current.items(), key=lambda kv: _addr_key(addr(kv[0])))),
                                " + ".join(f"{len(v)}× {code(t)}" for t, v in per.items()) or "—", p.shortage or None, p.note])
        plan.depara_cols = ["SKU", _("Quantidade planejada"), _("Onde está hoje (saldo)"), _("Bins necessárias"), _("Sem bin (un.)"), _("Observação")]
    else:
        moves = sum(r.moves for r in results)
        units = sum(r.moved_units for r in results)
        plan.kpis = [Kpi(_("Bins usadas"), used_before, used_after),
                     Kpi(_("Endereços ocupados"), sum(r.addresses_before for r in results), sum(r.addresses_after for r in results)),
                     Kpi(N_("Movimentações"), None, moves),
                     Kpi(_("Unidades movimentadas"), None, units)]
        # passo a passo: ordenado por dependência (o destino precisa estar livre) + área de espera em ciclos
        all_moves = [mv for p in plans for mv in p.moves + p.stores]
        tag = lambda b: b.tag if b is not None else _("fora de bin")  # noqa: E731
        ops = [op for r in results for op in (r.reshape or [])]
        seq, early = plan_sequence(results, addr, staging)
        n_staged = 0
        lvl = lambda op: op["address"] + (_(" (nível {level})", level=op["level"]) if op["level"] else "")  # noqa: E731
        for op in [o for o in ops if o["kind"] == "split"]:  # a divisória antes de guardar nos compartimentos
            n += 1
            plan.steps.append(Step(n, _("Preparar"), _("Fracionar"), lvl(op),
                                   _("Colocar a divisória: 1× {parent} vira {k}× {child}", parent=code(op["parent"]),
                                     k=op["k"], child=code(op["child"])) + _which(op), "", f"1× {code(op['parent'])}", "change"))
        # órfãos (opção "deixar fora de bin"): primeiro libera as bins que os itens filtrados vão ocupar
        orphans = [o for r in results for o in (r.orphans or []) if o[2] is not None]
        for sku, l, b, q in orphans:
            n += 1
            plan.steps.append(Step(n, _("Liberar bins (itens órfãos)"), N_("Retirar"), f"{addr(l)} · {b.tag}",
                                   _("{sku}: retirar {fmt} un. da bin — fica fora de bin no endereço (órfão, sem destino no plano: tratar à mão)", sku=sku, fmt=_fmt(q)), _("fora de bin"), _fmt(q), "remove"))
        if orphans:
            plan.warnings.append(_("{len} item(ns) ficam órfãos (fora de bin) para liberar bins aos itens filtrados.", len=len(orphans)))
        # o que fica fora de bin continua no próprio endereço, como o Aplicar grava: o passo só tira da bin (para o que
        # já está fora de bin, só informa). Condição que considera menos que o saldo: o excesso sai antes, para liberar as
        # bins de outros SKUs
        loose_at = lambda l: f"{addr(l)} · {_('fora de bin')}"  # noqa: E731
        for p in sorted((p for p in plans if p.excess), key=lambda p: p.sku):
            for l, b, q in sorted(p.left, key=lambda x: (_addr_key(addr(x[0])), tag(x[1]))):
                n += 1
                if b is not None and b.id in p.held:
                    plan.steps.append(_stay_step(n, f"{addr(l)} · {tag(b)}", p.sku, _fmt(q)))
                    _flag(plan.steps[-1], plan.alerts, p.sku, ("staging", "stay"), l)
                    continue
                plan.steps.append(_loose_step(n, _("Acima da quantidade considerada"), f"{addr(l)} · {tag(b)}", b, loose_at(l), p.sku, _fmt(q),
                                       _("Tirar {fmt} un. de {sku} da bin e deixar fora de bin no próprio endereço {src} (saldo "
                                         "acima da quantidade considerada pela condição)", fmt=_fmt(q), sku=p.sku, src=addr(l))))
                _flag(plan.steps[-1], plan.alerts, p.sku, ("staging",), l)
                _flag(plan.steps[-1], plan.alerts, p.sku, ("short",))
        # o que não coube em bin sai antes, para a bin onde ele está hoje ficar livre para quem o plano leva para lá
        for p in sorted((p for p in plans if p.shortage and not p.excess), key=lambda p: p.sku):
            for l, b, q in sorted(p.left, key=lambda x: (_addr_key(addr(x[0])), tag(x[1]))):
                n += 1
                if b is not None and b.id in p.held:
                    plan.steps.append(_stay_step(n, f"{addr(l)} · {tag(b)}", p.sku, _fmt(q)))
                    _flag(plan.steps[-1], plan.alerts, p.sku, ("staging", "stay"), l)
                    _flag(plan.steps[-1], plan.alerts, p.sku, ("short",))
                    continue
                plan.steps.append(_loose_step(n, _("Sem bin"), f"{addr(l)} · {tag(b)}", b, loose_at(l), p.sku, _fmt(q),
                                       _("Tirar {fmt} un. de {sku} da bin e deixar fora de bin no próprio endereço {src} (sem bin "
                                         "no plano)", fmt=_fmt(q), sku=p.sku, src=addr(l))))
                _flag(plan.steps[-1], plan.alerts, p.sku, ("staging",), l)
                _flag(plan.steps[-1], plan.alerts, p.sku, ("short",))
        # bins a mais por falta de bin (services/pool_rescue): antes de guardar nelas, junto às bins do SKU
        extra: dict[tuple, list] = {}
        for op in [o for o in ops if o["kind"] in ("move", "add") and not _vacated(o)]:
            extra.setdefault((op["kind"], lvl(op), op["child"], op.get("sku", "")), []).append(op)
        for (kind, where, t, sku), lst in sorted(extra.items(), key=lambda kv: (kv[0][0] != "move", _addr_key(kv[0][1]))):
            n += 1
            if kind == "move":
                src = ", ".join(f"{addr(b.location_id)} · {b.tag}" for op in lst for b in op["removed"])
                plan.steps.append(Step(n, _("Preparar"), _("Trazer bin"), src,
                                       _("Levar {k}× {type} vazia(s) para {dst}, ao lado das bins de {sku}", k=len(lst),
                                         type=code(t), dst=where, sku=sku), where, f"{len(lst)}× {code(t)}", "move"))
            else:
                plan.steps.append(Step(n, _("Preparar"), _("Acrescentar bin"), where,
                                       _("Colocar {k}× {type} nova(s) ao lado das bins de {sku}", k=len(lst), type=code(t),
                                         sku=sku), "", f"{len(lst)}× {code(t)}", "add"))
        n = _rehome_steps(plan, [x for r in results for x in (r.rehomed or [])], n)
        n0 = n  # os passos das ondas são numerados depois dos anteriores
        for item in seq:
            mv, leg = item["move"], item["leg"]
            if leg == "join":
                n += 1
                if item["join"]["kind"] == "move":
                    op = item["join"]
                    b = op["removed"][0]
                    plan.steps.append(Step(n, _("Onda {wave}", wave=item["wave"]), _("Trazer bin"), f"{addr(b.location_id)} · {b.tag}",
                                           _("Levar {k}× {type} vazia(s) para {dst}, ao lado das bins de {sku}", k=1,
                                             type=code(b.type_id), dst=lvl(op), sku=op.get("sku", "")), lvl(op), f"1× {code(b.type_id)}",
                                           "move", _("livre após o(s) passo(s) ") + ", ".join(str(n0 + a) for a in item["after"])
                                           if item["after"] else ""))
                    continue
                plan.steps.append(_join_step(n, _("Onda {wave}", wave=item["wave"]), item["join"], lvl, code))
                continue
            src = f"{addr(mv.src_loc)} · {tag(mv.src_bin)}"
            dst = f"{addr(mv.dst_loc)} · {tag(mv.dst_bin)}"
            others = [k for k in (mv.dst_bin.orig if mv.dst_bin else {}) if k != mv.sku and k in mv.dst_bin.contents]
            if leg == "to_staging":
                n_staged += 1
                status = _("área de espera (troca circular)")
                n += 1
                plan.steps.append(Step(n, _("Onda {wave}", wave=item['wave']), _("Para a espera"), src, _("Levar {fmt} un. de {sku} para {staging} (o destino {dst} ainda está ocupado — troca circular)", fmt=_fmt(mv.qty), sku=mv.sku, staging=staging, dst=dst), staging,
                                       _fmt(mv.qty), "remove", status))
                _flag(plan.steps[-1], plan.alerts, mv.sku, ("transit",))
                continue
            if item["after"]:
                status = _("livre após o(s) passo(s) ") + ", ".join(str(n0 + a) for a in item["after"])
            elif others:
                status = _("divide a bin com ") + ", ".join(others) + " (que fica)"
            elif mv.dst_bin is not None and mv.sku in mv.dst_bin.orig:
                status = _("completa a bin (já tem este SKU)")
            else:
                status = _("livre agora")
            origin = staging if leg == "from_staging" else src
            same = mv.src_loc == mv.dst_loc and leg != "from_staging"
            stored = mv.src_bin is None and same  # estava fora de bin no próprio endereço
            action = _("Guardar") if stored else _("Da espera") if leg == "from_staging" else (_("Trocar de bin") if same else _("Mover"))
            text = (_("Levar {fmt} un. de {sku} da {staging} para {dst}", fmt=_fmt(mv.qty), sku=mv.sku, staging=staging, dst=dst) if leg == "from_staging" else
                    _("Mover {fmt} un. de {sku} de {src} para {dst}", fmt=_fmt(mv.qty), sku=mv.sku, src=src, dst=dst))
            n += 1
            plan.steps.append(Step(n, _("Onda {wave}", wave=item['wave']), action, origin, text, dst, _fmt(mv.qty), "move", status))
            _flag(plan.steps[-1], plan.alerts, mv.sku, ("move", "stay"), mv.dst_loc)
            plan.depara.append([mv.sku, addr(mv.src_loc), tag(mv.src_bin), addr(mv.dst_loc), tag(mv.dst_bin), mv.qty,
                                "sim" if leg == "from_staging" else "", status])
        plan.depara_cols = ["SKU", _("Endereço origem"), _("Bin origem"), _("Endereço destino"), _("Bin destino"), N_("Quantidade"),
                            _("Passa pela área de espera"), _("Destino no momento do passo")]
        plan.depara += [[x.sku, x.src_address, "", x.dst_address or "—", x.dst_bin.tag if x.dst_bin is not None else "", 0, "",
                         _("sem saldo: muda só o endereço padrão") if x.dst_loc else _("sem endereço livre: definir à mão")]
                        for r in results for x in (r.rehomed or [])]
        if n_staged:
            plan.warnings.append(_("{n_staged} movimentação(ões) formam trocas circulares e passam pela {staging}.", n_staged=n_staged, staging=staging))
        for op in [o for o in ops if o["kind"] == "join" and not any(o is e for e in early)]:  # os compartimentos que o plano esvaziou
            n += 1
            plan.steps.append(_join_step(n, _("Finalizar"), op, lvl, code))
        for where, pairs in _renumbered(results):
            n += 1
            plan.steps.append(Step(n, _("Finalizar"), _("Numeração"), where,
                                   _("As bins que mudaram de forma alteram a numeração do endereço: {v}",
                                     v="; ".join(_("{a} passa a ser {b}", a=a, b=b) for a, b in pairs)), "", "", "info"))
        transfers = all_moves
        # endereços que ficam vazios
        for a in sorted((addr(l) for l in vacated(results)), key=_addr_key):
            n += 1
            plan.steps.append(Step(n, _("Ao final"), _("Liberado"), a, _("Endereço {a} fica vazio (todas as bins livres)", a=a), "", "", "info"))
        # visual: bins usadas por endereço antes × depois (top endereços que mudam)
        usage: dict[str, list] = {}
        for r in results:
            occ = {l for p in r.plans for l, q in p.current.items() if q > 0}
            known = any(b.orig for b in r.bins)
            for b in r.bins:
                if b.location_id in r.reserved_locations:
                    continue
                u = usage.setdefault(addr(b.location_id), [0, 0, 0])
                u[2] += 1
                if (b.orig if known else b.location_id in occ):
                    u[0] += 1
                if b.contents:
                    u[1] += 1
        changed = sorted(((a, v) for a, v in usage.items() if v[0] != v[1]), key=lambda kv: _addr_key(kv[0]))[:60]
        plan.visuals = [{"label": a, "before_used": v[0], "after_used": v[1], "total": v[2]} for a, v in changed]
        if any(r.shortage for r in results):
            plan.warnings.append(_("Faltam bins para alguns SKUs: o plano está incompleto e não pode ser aplicado."))
        if not transfers:
            plan.warnings.append(_("Nenhuma movimentação necessária para os parâmetros escolhidos."))
    no_dims = [s for r in results for s in r.no_dims]
    if no_dims:
        plan.warnings.append(_("{len} SKU(s) sem dimensões ficaram fora do plano: {v}", len=len(no_dims), v=', '.join(no_dims[:15]))
                             + ("…" if len(no_dims) > 15 else ""))
    staged = [p for p in plans if p.staged and p.outside > 1e-6]
    if staged:
        plan.warnings.append(_("{len} SKU(s) ficam com parte do saldo fora de bin, no próprio endereço: ", len=len(staged))
                             + ", ".join(f"{p.sku} ({_fmt(p.outside)} un.)" for p in staged[:10]) + ("…" if len(staged) > 10 else ""))
    spare = [p for p in plans if p.staged and p.unplaced <= 1e-6]
    if spare:
        plan.warnings.append(_("{len} SKU(s) com o saldo todo em bin, mas sem bin para a reserva inteira: ", len=len(spare))
                             + ", ".join(f"{p.sku} ({_fmt(p.staged)} un.)" for p in spare[:10]) + ("…" if len(spare) > 10 else ""))
    excess = [p for p in plans if p.excess] if not unlimited else []
    if excess:
        plan.warnings.append(_("{len} SKU(s) têm saldo acima da quantidade considerada e deixam o excesso fora de bin, no próprio "
                               "endereço: ", len=len(excess))
                             + ", ".join(f"{p.sku} ({_fmt(p.excess)} un.)" for p in excess[:10]) + ("…" if len(excess) > 10 else ""))
    short = [p for p in plans if p.shortage > p.staged]
    if short:
        plan.warnings.append(_("{len} SKU(s) sem bin: ", len=len(short)) + ", ".join(f"{p.sku} ({_fmt(p.shortage)} un.)" for p in short[:10])
                             + ("…" if len(short) > 10 else ""))
    return plan
