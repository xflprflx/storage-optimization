"""
Otimização "cega aos endereços" (pool de bins).

As bins físicas ficam onde estão (cada bin pertence a um endereço); o motor ignora a divisão por endereço e
decide em QUAIS bins cada SKU deve ficar, podendo usar qualquer quantidade das bins de qualquer endereço do
escopo (sempre dentro do mesmo depósito: filial + armazém). Resultado = plano de movimentação.

Objetivos (escolhidos pelo usuário):
  - min_bins   : usar o menor número de bins (bins de maior capacidade primeiro; o resto vai na menor bin que cabe)
  - min_volume : menor volume ocioso (bins com menor volume por unidade do SKU; resto na menor bin que cabe)
  - min_moves  : mínimo de movimentações (usa primeiro as bins dos endereços onde o SKU já está)
  - min_loose  : reduzir excedente: só otimiza quem tem saldo fora de bin ou além do que cabe nas bins; os outros ficam
                 onde estão (`_well_stored`), e só saem para abrir espaço, se a opção estiver ligada (pool_rescue.make_room)
Em empate, prefere bins dos endereços onde o SKU já está (menos movimentação).

Algoritmo puro (sem banco) para ser testável.
"""
from __future__ import annotations

import math
from fractions import Fraction
import time
from dataclasses import dataclass, field, replace
from typing import Optional

from services import solve_control
from services.bin_optimizer import CRITERIA, BinSpec, Params, ProductUnit, capacity
from services.i18n import N_, _

EPS = 1e-9
POOL_OBJECTIVES = {
    "min_bins": N_("Menos bins"),
    "min_volume": N_("Menos volume de bins (menos ar)"),
    "max_fill": N_("Maior ocupação das bins (volume das unidades ÷ volume das bins)"),
    "min_width": N_("Menor largura de frente (mais espaço livre na prateleira)"),
    "min_moves": N_("Mínimo de movimentações (mantém o que já está nas bins)"),
    "min_loose": N_("Reduzir excedente (guarda o que está fora de bin e não mexe em quem está bem guardado)"),
    "min_cost": N_("Menor custo de bins (R$)"),
    "min_walk": N_("Menor caminhada na separação (mais procurados perto da expedição)"),
    "max_pick": N_("Mais saídas na zona de ouro da pega (mais procurados nos níveis de ouro)"),
    "min_time": N_("Menor tempo de separação (caminhada ÷ velocidade + pega fora da zona de ouro)"),
}
SLOT_OBJECTIVES = {"min_walk", "max_pick", "min_time"}  # objetivos de posição pela saída (precisam do histórico de saídas)
# critérios de desempate do pool: os do motor (bins, volume, largura, movimentações, custo) e os de posição pela saída
SLOT_CRITERIA = {"walk": N_("Menor caminhada na separação"), "pick": N_("Mais saídas na zona de ouro da pega"),
                 "time": N_("Menor tempo de separação")}
POOL_CRITERIA = {**CRITERIA, **SLOT_CRITERIA}
OBJ_TB = {"min_bins": "bins", "min_volume": "volume", "max_fill": "volume", "min_width": "width", "min_moves": "changes",
          "min_loose": "changes", "min_cost": "cost", "min_walk": "walk", "max_pick": "pick", "min_time": "time"}


@dataclass(eq=False)  # cada bin só é igual a ela mesma: tirar uma de uma lista não compara campo a campo com as outras
class PoolBin:
    """Uma bin física (uma unidade de LocationBin)."""
    id: int
    location_id: int
    address: str
    type_id: int
    seq: int  # nº da bin daquele tipo no endereço (1, 2, …)
    level: str = ""  # nível onde a bin está, se não for o do endereço
    used: float = 0.0  # fração ocupada (0–1) no plano
    contents: dict = field(default_factory=dict)  # sku -> unidades no PLANO
    orig: dict = field(default_factory=dict)  # sku -> unidades HOJE (conteúdo atual da bin física)
    type_code: str = ""
    # bin ocupada por um produto fora do foco, ou por um SKU de outra condição de armazenagem: não entra no pool
    locked: bool = False
    # compartimento a mais no endereço (só um é usado, services/bin_repeats): travado, e o que há nele sai se houver lugar
    extra: bool = False

    @property
    def label(self) -> str:
        return f"{self.address} #{self.seq}" + (_(" (nível {level})", level=self.level) if self.level else "")

    @property
    def tag(self) -> str:
        """Identificação da bin física: 'CX-M #2' (+ nível extra)."""
        return f"{self.type_code or self.type_id} #{self.seq}" + (f" ↳{self.level}" if self.level else "")


@dataclass
class Move:
    """Uma movimentação física: N unidades de um SKU de uma bin (ou do endereço, se estava fora de bin) para outra."""
    sku: str
    product_id: int
    qty: float
    src_loc: Optional[int]
    src_bin: Optional[PoolBin]  # None = saldo fora de bin no endereço de origem
    dst_loc: Optional[int]
    dst_bin: Optional[PoolBin]


@dataclass
class SkuDemand:
    sku: str
    product_id: int
    unit: ProductUnit  # dimensões/peso (qty = demanda total)
    qty: float  # unidades a guardar (saldo, min ou max level)
    current: dict  # location_id -> unidades atuais (saldo) no escopo
    default_location_id: Optional[int] = None
    secondary: bool = False  # produto fora do foco, desalojado de uma bin usada pelo foco (realocação de órfãos)


@dataclass
class PoolParams:
    objective: str = "min_bins"
    fill_limit: float = 0.85
    growth: float = 0.0
    use_geometry: bool = True
    rotation: str = "upright"
    enforce_weight: bool = True
    mix_skus: bool = False
    # "existing": só as bins que existem nos endereços do escopo (são uma restrição);
    # "unlimited": bins como recurso infinito — o motor escolhe livremente quantas bins de cada tipo precisaria
    bins_mode: str = "existing"
    allowed_types: Optional[set] = None  # None = todos os tipos
    allow_split: bool = False  # permite o mesmo SKU em mais de um endereço
    single_type: bool = False  # um único tipo de bin por SKU
    max_bins: Optional[int] = None  # máximo de bins por SKU
    engine: str = "heuristic"  # "heuristic" | "or" (pesquisa operacional)
    time_limit: Optional[float] = 15.0  # None = sem limite (solução do solver a qualquer custo)
    tolerance: float = 0.0  # motor exato: fração que cada critério pode piorar para melhorar os seguintes (0 = nada)
    priority: Optional[list] = None  # ordem dos critérios ("bins", "volume", "width", "changes")
    # foco nos SKUs filtrados: "free" = só bins livres (sem saldo de outros produtos); "any" = qualquer bin
    bin_source: str = "free"
    orphans: str = "relocate"  # "relocate" = realoca os produtos desalojados; "leave" = ficam fora de bin (órfãos)
    # posição pela saída (slotting, ver services/slotting.py): {"geo": {endereço: Geo}, "pop": {sku: popularidade},
    # "abc": {sku: A/B/C}, "aff": {(a, b): força}}; fora do repr (o cache usa `slot_key`)
    slotting: Optional[dict] = field(default=None, repr=False, compare=False)
    slot_key: str = ""
    rule: Optional[object] = None  # condição por SKU sobre a quantidade considerada (services/qty_rule.QtyRule)
    # bins existentes: compartimento -> (bin pai, k) dos tipos com "permitir fracionar a bin pai" (services/pool_family)
    splits: Optional[dict] = None
    unitization: str = "branch"  # unitização da rodada: "branch" | "off" | "cases" (só restringe a da filial)
    # quando faltar bin para um SKU (bins existentes), o que o sistema pode fazer só para ele (services/pool_rescue):
    short_fill: bool = False  # encher as bins até 100% (ignora o enchimento máximo)
    short_split: bool = False  # dividir o SKU entre endereços
    short_reuse: bool = False  # trazer bins vazias de outros endereços do escopo para o endereço do SKU
    short_add: bool = False  # acrescentar bins novas no endereço do SKU (no espaço livre do nível)
    short_rearrange: bool = False  # mudar outros SKUs de endereço para abrir espaço
    short_staging: bool = False  # o que ainda sobrar fica fora de bin, na área de espera (o plano pode ser aplicado)
    # espaço dos níveis para acrescentar bins: {"slot": {endereço: chave do nível}, "ledger": LevelLedger}
    room: Optional[dict] = field(default=None, repr=False, compare=False)
    parts: int = 1  # interno: em quantas partes a unidade foi dividida (saldo fracionado, ver optimize_pool)
    fractions: Optional[set] = None  # tipos que são compartimento de outra bin: no máximo um por endereço (services/bin_repeats)

    @property
    def rescue_on(self) -> bool:
        return self.short_fill or self.short_split or self.short_reuse or self.short_add or self.short_rearrange or self.short_staging

    @property
    def unlimited(self) -> bool:
        return self.bins_mode == "unlimited"

    def as_params(self) -> Params:
        return Params(fill_limit=self.fill_limit, use_geometry=self.use_geometry, rotation=self.rotation,
                      enforce_weight=self.enforce_weight)


@dataclass
class SkuPlan:
    sku: str
    product_id: int
    qty: float
    needed: int  # unidades planejadas (com margem)
    current: dict  # location_id -> unidades
    allocations: list = field(default_factory=list)  # [(PoolBin, unidades)]
    shortage: int = 0  # unidades sem bin
    note: str = ""
    orig_bins: list = field(default_factory=list)  # [(PoolBin, unidades)] onde o SKU está hoje
    spread: bool = True  # divide o saldo físico entre as bins planejadas (False: mínimo de movimentações)
    unit_vol: float = 0.0  # cm³ por unidade
    secondary: bool = False  # produto desalojado e realocado (fora do foco)
    rescue: list = field(default_factory=list)  # alternativas usadas por faltar bin (services/pool_rescue)
    over_before: float = 0.0  # unidades registradas nas bins de hoje além do que cabe nelas (100%)
    over_after: float = 0.0  # o mesmo nas bins do plano (bin que a rodada não mexe)
    staged: int = 0  # unidades que ficam fora de bin, na área de espera (opção do usuário)
    # condição que considera menos que o saldo: unidades além do planejado que ainda cabem nas bins do próprio SKU
    top_up: dict = field(default_factory=dict)  # bin id -> unidades
    # bins de hoje que o plano não dá a ninguém (travadas ou de endereço reservado): o que não sai delas continua nelas
    held: set = field(default_factory=set)  # bin ids
    _left: Optional[list] = None
    _moves: Optional[list] = None
    _phys: Optional[dict] = None
    _stores: Optional[list] = None

    def reset(self) -> None:
        """Esquece as movimentações calculadas: chamar sempre que as bins planejadas ou as de hoje mudarem."""
        self._moves = self._phys = self._left = self._stores = None

    @property
    def moves(self) -> list:
        """Movimentações bin a bin (inclusive dentro do mesmo endereço). Só o saldo existente se move."""
        if self._moves is not None:
            return self._moves
        have: dict[int, float] = {}
        bins: dict[int, PoolBin] = {}
        for b, q in self.orig_bins:
            have[b.id] = have.get(b.id, 0) + q
            bins[b.id] = b
        want: dict[int, float] = {}
        for b, q in self.allocations:
            want[b.id] = want.get(b.id, 0) + q
            bins[b.id] = b
        for bid, q in self.top_up.items():
            want[bid] = want.get(bid, 0) + q
        total = sum(self.current.values())
        if self.spread and want and total < sum(want.values()) - EPS:
            # plano maior que o saldo (min/max level ou margem): o que já está numa bin planejada fica nela; só o que
            # precisa sair de onde está é dividido entre as bins planejadas, na proporção do espaço que falta encher
            from decimal import Decimal

            from services.bin_content_service import split_whole

            kept = {i: min(have.get(i, 0), q) for i, q in want.items()}
            ids = [i for i in want if want[i] - kept[i] > EPS]
            parts = split_whole(Decimal(str(round(max(total - sum(kept.values()), 0), 4))), [want[i] - kept[i] for i in ids])
            want = kept | {i: kept[i] + float(p) for i, p in zip(ids, parts)}
        sources = []  # (loc, bin|None, qtd)
        in_bins: dict[int, float] = {}
        for bid, q in have.items():
            in_bins[bins[bid].location_id] = in_bins.get(bins[bid].location_id, 0) + q
            s = q - want.get(bid, 0)
            if s > EPS:
                sources.append((bins[bid].location_id, bins[bid], s))
        for loc, q in self.current.items():  # saldo do endereço que não está em nenhuma bin
            loose = q - in_bins.get(loc, 0)
            if loose > EPS:
                sources.append((loc, None, loose))
        deficits = {bid: q - have.get(bid, 0) for bid, q in want.items() if q - have.get(bid, 0) > EPS}
        phys = {bid: min(have.get(bid, 0), q) for bid, q in want.items()}  # o que já está e fica
        key = lambda b: (b.address, b.type_id, b.seq)  # noqa: E731
        out = []
        left = []
        stores = []
        for loc, sb, s in sorted(sources, key=lambda x: (x[1].address if x[1] else "", x[0] or 0)):
            order = sorted(deficits, key=lambda bid: (0 if bins[bid].location_id == loc else 1, key(bins[bid])))
            for bid in order:
                if s <= EPS:
                    break
                m = min(s, deficits[bid])
                if m > EPS:
                    db_ = bins[bid]
                    # saldo sem bin conhecida indo para uma bin do MESMO endereço: só guarda, não é movimentação
                    mv = Move(self.sku, self.product_id, m, loc, sb, db_.location_id, db_)
                    (stores if sb is None and loc == db_.location_id else out).append(mv)
                    s -= m
                    phys[bid] = phys.get(bid, 0) + m
                    deficits[bid] -= m
                    if deficits[bid] <= EPS:
                        del deficits[bid]
            if s > EPS:
                left.append((loc, sb, s))
        self._left = left
        self._stores = stores
        self._moves = out
        self._phys = phys
        return out

    @property
    def physical_after(self) -> dict:
        """{bin id: unidades FÍSICAS do SKU na bin depois das movimentações}. Pode ser menor que o planejado
        (allocations) quando o plano usa nível mín./máx. ou margem de crescimento: a diferença é espaço reservado."""
        self.moves  # noqa: B018 (calcula)
        return self._phys or {}

    @property
    def stores(self) -> list:
        """O saldo que está fora de bin e é guardado numa bin do mesmo endereço (não conta como movimentação)."""
        self.moves  # noqa: B018 (calcula)
        return self._stores or []

    @property
    def excess(self) -> float:
        """Unidades do saldo além do planejado e sem lugar nas bins do SKU (só com a condição por SKU, que pode
        considerar menos que o saldo): ficam fora de bin."""
        e = sum(self.current.values()) - self.needed - sum(self.top_up.values())
        return e if e > EPS else 0.0

    @property
    def unplaced(self) -> float:
        """Unidades do saldo que o plano não guarda em bin. Pode ser menos que `shortage`, que conta também a reserva
        (nível mín./máx. ou margem) que ficou sem bin."""
        return sum(q for _l, _b, q in self.left)

    @property
    def stays(self) -> list:
        """[(endereço, bin, unidades)] do que não tem bin no plano e continua na bin de hoje, que ninguém mais usa."""
        return [(l, b, q) for l, b, q in self.left if b is not None and b.id in self.held]

    @property
    def outside(self) -> float:
        """Unidades do saldo que ficam de fato fora de bin."""
        return self.unplaced - sum(q for _l, _b, q in self.stays)

    @property
    def loose(self) -> float:
        """Unidades que o plano deixa fora de bin: a falta de bin aceita (área de espera) e o excesso da condição."""
        return self.staged + self.excess

    @property
    def left(self) -> list:
        """[(endereço, bin ou None, unidades)] do saldo que não vai para nenhuma bin do plano."""
        self.moves  # noqa: B018 (calcula)
        return self._left or []

    @property
    def planned(self) -> dict:
        out: dict[int, int] = {}
        for b, n in self.allocations:
            out[b.location_id] = out.get(b.location_id, 0) + n
        return out

    @property
    def transfers(self) -> list[tuple[int, int, float]]:
        """[(endereço origem, endereço destino, unidades)] — só entre endereços diferentes."""
        agg: dict[tuple, float] = {}
        for mv in self.moves:
            if mv.src_loc != mv.dst_loc:
                agg[(mv.src_loc, mv.dst_loc)] = agg.get((mv.src_loc, mv.dst_loc), 0) + mv.qty
        return [(s, d, q) for (s, d), q in agg.items()]

    @property
    def moved_units(self) -> float:
        return sum(m.qty for m in self.moves)


@dataclass
class PoolResult:
    plans: list
    bins: list
    no_dims: list  # SKUs sem dimensões (ficam onde estão; bins dos seus endereços reservadas)
    reserved_locations: set
    bins_used_before: int = 0
    bins_used_after: int = 0
    addresses_before: int = 0
    addresses_after: int = 0
    unlimited: bool = False
    by_type: dict = field(default_factory=dict)  # tipo -> {"existing": n no escopo, "needed": n no plano}
    volume_before: float = 0.0  # L das bins usadas hoje
    volume_after: float = 0.0  # L das bins usadas no plano
    width_before: float = 0.0  # cm de frente das bins usadas hoje
    width_after: float = 0.0
    units_volume: float = 0.0  # L ocupados pelas unidades (saldo físico)
    units_volume_after: float = 0.0  # L das unidades que o plano guarda em bins (sem as que ficaram sem bin)
    orphans: list = field(default_factory=list)  # [(sku, endereço, PoolBin, unidades)] que ficam fora de bin
    displaced: dict = field(default_factory=dict)  # sku -> unidades desalojadas (realocadas)
    fixed_pids: dict = field(default_factory=dict)  # SKUs fora do foco que ficam nas suas bins: sku -> produto
    focus: Optional[dict] = None  # foco nos SKUs filtrados: {"skus": n, "locked_bins": n, "free_bins": n}
    solver: Optional[dict] = None  # pesquisa operacional: status, tempo, valores por critério, comparação c/ heurística
    reshape: list = field(default_factory=list)  # bins pai fracionadas / compartimentos juntados (services/pool_family)
    direct: list = field(default_factory=list)  # SKUs direto na estrutura (services/direct_store.DirectPlan)
    rehomed: list = field(default_factory=list)  # itens sem saldo que trocam de endereço padrão (services/pool_rehome)
    notes: list = field(default_factory=list)
    stock: dict = field(default_factory=dict)  # no 1º resultado da rodada: saldo de TODOS os SKUs por endereço, também os
    # que o plano não trata (fora do filtro, sem medidas, desconsiderados pela condição)

    @property
    def shortage(self) -> bool:
        """Falta que impede aplicar o plano (a que vai para a área de espera, por opção do usuário, não impede)."""
        return any(p.shortage > p.staged for p in self.plans) or any(dp.short for dp in self.direct)

    @property
    def freed_bins(self) -> int:
        return self.bins_used_before - self.bins_used_after

    @property
    def moves(self) -> int:
        return 0 if self.unlimited else sum(len(p.moves) for p in self.plans)

    @property
    def moved_units(self) -> float:
        return 0.0 if self.unlimited else sum(p.moved_units for p in self.plans)


def vacated(results: list) -> set:
    """Endereços que tinham saldo e ficam vazios depois do plano: nenhuma unidade de nenhum SKU (em bin, fora de bin, fora
    do filtro ou trazida por outro pool da rodada) e nenhuma bin reservada pelo plano."""
    left: dict[int, float] = {}
    for r in results:
        for l, q in (r.stock or {}).items():
            left[l] = left.get(l, 0) + q
    if not left:  # resultado montado sem o saldo dos endereços: só o que está nos planos
        for x in (x for r in results for x in [*r.plans, *(r.direct or [])]):
            for l, q in x.current.items():
                left[l] = left.get(l, 0) + q
    had = {l for l, q in left.items() if q > EPS}
    for r in results:
        for p in r.plans:
            for mv in p.moves:
                left[mv.src_loc] = left.get(mv.src_loc, 0) - mv.qty
                left[mv.dst_loc] = left.get(mv.dst_loc, 0) + mv.qty
        for dp in r.direct or []:
            for l, q in dp.moves:
                left[l] = left.get(l, 0) - q
                left[dp.dst] = left.get(dp.dst, 0) + q
    used = {b.location_id for r in results for b in r.bins if b.contents}
    used |= {l for r in results for l in r.reserved_locations}
    return {l for l in had - used if left[l] < 1e-6}


def _parts_of(quantities) -> int:
    """Em quantas partes dividir a unidade para todas as quantidades (até 4 casas) virarem números inteiros: 1 sem saldo
    fracionado, 2 para 2,5, 10 para 0,1…"""
    parts = 1
    for q in quantities:
        parts = math.lcm(parts, Fraction(round(q * 10000), 10000).denominator)
    return parts


def optimize_pool(bins: list[PoolBin], demands: list[SkuDemand], types: dict[int, BinSpec], prm: PoolParams,
                  reserved_locations: Optional[set] = None, no_dims: Optional[list] = None,
                  secondary: Optional[list] = None) -> PoolResult:
    """O plano do pool (ver _optimize_pool). Os motores contam em números inteiros. Com saldo fracionado (2,5 un.), o
    cálculo inteiro é feito em partes da unidade (meias unidades, décimos…): a capacidade de cada bin e as quantidades são
    multiplicadas pelo mesmo número, e o resultado volta para unidades. Assim a fração conta no que cabe e não se perde."""
    parts = _parts_of([q for d in list(demands) + list(secondary or []) for q in (d.qty, *d.current.values())]
                      + [q for b in bins for q in b.orig.values()])
    if parts == 1:
        return _optimize_pool(bins, demands, types, prm, reserved_locations, no_dims, secondary)
    up = lambda q: round(q * parts)  # noqa: E731

    def scaled(ds):
        return [replace(d, unit=replace(d.unit, parts=parts), qty=up(d.qty), current={l: up(q) for l, q in d.current.items()})
                for d in ds]
    for b in bins:
        b.orig = {s: up(q) for s, q in b.orig.items()}
    res = _optimize_pool(bins, scaled(demands), types, replace(prm, parts=parts), reserved_locations, no_dims,
                         None if secondary is None else scaled(secondary))
    _to_units(res, bins, parts)
    return res


def _to_units(res: PoolResult, bins, parts: int) -> None:
    """Volta o resultado calculado em partes da unidade (`optimize_pool`) para unidades."""
    def down(q):
        v = round(q / parts, 4)
        return int(v) if float(v).is_integer() else v

    seen = {id(b): b for b in [*bins, *res.bins]}
    for op in res.reshape or []:
        seen.update((id(b), b) for b in [*op["created"], *op["removed"]])
    for p in res.plans:
        seen.update((id(b), b) for b, _q in [*p.allocations, *p.orig_bins])
    seen.update((id(o[2]), o[2]) for o in res.orphans or [] if o[2] is not None)
    for b in seen.values():
        b.orig = {s: down(q) for s, q in b.orig.items()}
        b.contents = {s: down(q) for s, q in b.contents.items()}
    for p in res.plans:
        p.qty, p.needed, p.shortage, p.staged = down(p.qty), down(p.needed), down(p.shortage), down(p.staged)
        p.over_before, p.over_after = down(p.over_before), down(p.over_after)
        p.current = {l: down(q) for l, q in p.current.items()}
        p.allocations = [(b, down(m)) for b, m in p.allocations]
        p.orig_bins = [(b, down(q)) for b, q in p.orig_bins]
        p.top_up = {i: down(q) for i, q in p.top_up.items()}
        p.rescue = [{**x, "units": down(x["units"])} if "units" in x else x for x in p.rescue]
        p.reset()
    res.orphans = [(*o[:3], down(o[3]), *o[4:]) for o in res.orphans or []]
    res.displaced = {s: down(q) for s, q in (res.displaced or {}).items()}
    res.units_volume /= parts
    res.units_volume_after /= parts
    if res.solver:
        for m in {id(res.solver[k]): res.solver[k] for k in ("heuristic", "final") if res.solver.get(k)}.values():
            m.update({c: down(m[c]) for c in ("short", "changes") if c in m})
        for st in res.solver.get("stages") or []:
            if st["criterion"] in ("short", "changes", "displaced"):
                st["value"], st["bound"] = down(st["value"]), down(st["bound"])


def _optimize_pool(bins: list[PoolBin], demands: list[SkuDemand], types: dict[int, BinSpec], prm: PoolParams,
                   reserved_locations: Optional[set] = None, no_dims: Optional[list] = None,
                   secondary: Optional[list] = None) -> PoolResult:
    """Motor escolhido: pesquisa operacional (OR-Tools CP-SAT) ou a heurística gulosa.
    `secondary` = produtos fora do foco que podem ser desalojados (bins com saldo usadas pelo foco).
    Com compartimentos fracionáveis (bins existentes), fraciona/junta bins pai sobre o resultado (pool_family)."""
    end = time.monotonic() + prm.time_limit if prm.engine == "or" and prm.time_limit else None
    hold = prm.objective == "min_loose"
    if hold:  # quem precisa de lugar segue o mínimo de movimentações
        prm = replace(prm, objective="min_moves")
        hold = not prm.unlimited
    reserve = False
    if hold:  # só o saldo que existe: reservar espaço (nível mín./máx., margem) tiraria do lugar quem está bem guardado
        have = {d.sku: sum(d.current.values()) for d in demands}
        reserve = any(d.qty * (1 + prm.growth) > have[d.sku] + EPS for d in demands)
        prm = replace(prm, growth=0.0)
        demands = [replace(d, qty=min(d.qty, have[d.sku])) for d in demands if have[d.sku] > EPS]

    def solve(bins_, demands_, types_, prm_, reserved_, no_dims_, secondary_, part=0.5):
        """O tempo limite vale para a rodada toda: cada vez que o solver roda usa uma parte do que ainda resta."""
        if end is not None:
            prm_ = replace(prm_, time_limit=max(1.0, (end - time.monotonic()) * part))
        return (_solve_loose if hold else _solve_pool)(bins_, demands_, types_, prm_, reserved_, no_dims_, secondary_)
    again = bool(prm.splits) and not prm.unlimited  # fracionar/juntar pode rodar o solver de novo: guarda tempo para isso
    res = solve(bins, demands, types, prm, reserved_locations, no_dims, secondary, 0.6 if again else 1.0)
    if again:
        from services.pool_family import reshape

        res = reshape(res, bins, demands, types, prm, reserved_locations, no_dims, secondary, solve)
    if prm.rescue_on and not prm.unlimited and any(p.shortage for p in res.plans):
        from services.pool_rescue import rescue

        res = rescue(res, demands, types, prm, reserved_locations, no_dims)
    if not prm.unlimited:
        if secondary is None:
            from services.pool_rescue import keep_stock

            res = keep_stock(res, demands, types, prm, reserved_locations, no_dims)
        from services.pool_rescue import leave_leftover, one_address, open_space

        kept = _well_stored(res.bins, demands, types, prm, reserved_locations) if hold else {}
        made = {c.id for op in res.reshape or [] for c in op["created"]}  # a mudança de forma ainda pode ser desfeita: entra
        kept = {s: at for s, at in kept.items() if not any(b.id in made for b, _m in at)}
        res = one_address(res, [d for d in demands if d.sku not in kept] + list(secondary or []), types, prm,
                          reserved_locations, no_dims)
        res = leave_leftover(res, demands, types, prm, reserved_locations, no_dims)
        res = open_space(res, demands, types, prm, reserved_locations, no_dims)
        if hold:
            res = leave_leftover(res, demands, types, prm, reserved_locations, no_dims, whole=True)
        keep_in_place(res)
        from services.pool_family import settle_joined

        settle_joined(res)
        if reserve:
            res.notes = list(res.notes or []) + [_("Reduzir excedente considera só o saldo que existe: o nível mínimo ou máximo "
                                                   "e a margem não reservam espaço.")]
        _count_over(res, list(demands) + list(secondary or []), types, prm)
    return res


def _count_over(res: PoolResult, demands: list, types: dict, prm: PoolParams) -> None:
    """Quanto de cada SKU passa do que cabe nas bins (100%), hoje e no plano: é saldo sem lugar, mesmo registrado na bin."""
    full = replace(prm.as_params(), fill_limit=1.0)
    units = {d.sku: d.unit for d in demands}
    memo: dict = {}

    def over(sku: str, b, q: float) -> float:
        if b.type_id not in types:
            return 0.0
        if (sku, b.type_id) not in memo:
            memo[(sku, b.type_id)] = capacity(units[sku], types[b.type_id], full)
        return max(0.0, q - memo[(sku, b.type_id)])

    for p in res.plans:
        if p.sku not in units:
            continue
        now: dict = {}
        for b, q in p.orig_bins:
            now[b.id] = (b, now.get(b.id, (b, 0))[1] + q)
        p.over_before = sum(over(p.sku, b, q) for b, q in now.values())
        bins = {b.id: b for b, _m in p.allocations}
        p.over_after = sum(over(p.sku, bins[i], q) for i, q in p.physical_after.items() if i in bins)


def _well_stored(bins, demands, types, prm: PoolParams, reserved_locations=None) -> dict:
    """Objetivo "Reduzir excedente": {SKU: [(bin, unidades)]} de quem já está bem guardado e fica onde está. É quem tem
    todo o saldo em bins em que ele cabe de fato (100%, mesmo acima do enchimento máximo ou em mais de um endereço). Se um dos SKUs que dividem a bin não está bem
    guardado, os outros dela também entram na otimização."""
    reserved = reserved_locations or set()
    by_sku = {d.sku: d for d in demands}
    held: dict[str, list] = {s: [] for s in by_sku}
    out: set = set()
    full = replace(prm.as_params(), fill_limit=1.0)
    memo: dict = {}

    def cap(sku: str, t: int) -> int:
        if (sku, t) not in memo:
            memo[(sku, t)] = capacity(by_sku[sku].unit, types[t], full) if t in types else 0
        return memo[(sku, t)]

    shared: list = []
    for b in bins:
        here = {s: q for s, q in b.orig.items() if q > EPS}
        if not here:
            continue
        ok = (b.location_id not in reserved and not b.locked and all(s in by_sku for s in here)
              and sum(q / (cap(s, b.type_id) or EPS) for s, q in here.items()) <= 1 + 1e-6)
        for s, q in here.items():
            if s in held:
                held[s].append((b, q))
        if not ok:
            out |= set(here)
        elif len(here) > 1:
            shared.append(set(here))
    alloc: dict[str, list] = {}
    for s, at in held.items():
        d = by_sku[s]
        have = sum(d.current.values())
        if not at or sum(q for _b, q in at) < have - EPS or d.qty < have - EPS:
            out.add(s)  # parte fora de bin, ou a condição considera menos que o saldo
            continue
        alloc[s] = [(b, int(q) if float(q).is_integer() else q) for b, q in at]
    while True:
        more = {s for g in shared if g & out for s in g} - out
        if not more:
            break
        out |= more
    return {s: a for s, a in alloc.items() if s not in out}


def _solve_loose(bins, demands, types, prm: PoolParams, reserved_locations=None, no_dims=None, secondary=None):
    """Objetivo "Reduzir excedente": resolve só quem não está bem guardado, com as bins dos outros fora do cálculo, e
    devolve o resultado completo (as etapas seguintes ainda podem mudar um vizinho para abrir espaço). Quem ficaria com
    mais saldo fora de bin do que hoje continua nas bins dele, com o que cabe nelas, e os demais são refeitos."""
    kept = _well_stored(bins, demands, types, prm, reserved_locations)
    end = time.monotonic() + prm.time_limit if prm.time_limit else None
    full = replace(prm.as_params(), fill_limit=1.0)
    by_sku = {d.sku: d for d in demands}
    reserved = reserved_locations or set()
    at_now: dict = {}
    for b in bins:
        for s in b.orig:
            at_now.setdefault(s, []).append(b)

    def today(d) -> list:
        """[(bin, unidades)] que o SKU mantém se ficar onde está: só em bins dele, até o que cabe de fato."""
        out = []
        for b in at_now.get(d.sku, ()):
            q = b.orig[d.sku]
            if q > EPS and len(b.orig) == 1 and not b.locked and b.location_id not in reserved and b.type_id in types:
                m = min(q, capacity(d.unit, types[b.type_id], full))
                if m > 0:
                    out.append((b, int(m) if float(m).is_integer() else m))
        return out

    for last in (False, False, True):
        if not kept:
            res = _solve_pool(bins, demands, types, prm, reserved_locations, no_dims, secondary)
        else:
            res = _solve_around(kept, bins, demands, types, prm, reserved_locations, no_dims, secondary)
        worse = {}
        for p in res.plans if not last else ():
            if p.sku in by_sku and p.sku not in kept and p.unplaced > EPS:
                at = today(by_sku[p.sku])
                if sum(p.current.values()) - sum(m for _b, m in at) < p.unplaced - EPS:
                    worse[p.sku] = at
        if not worse:
            break
        kept |= worse
        for b in bins:
            if not b.locked:
                b.contents, b.used = {}, 0.0
        if end is not None:
            prm = replace(prm, time_limit=max(1.0, end - time.monotonic()))
    return res


def _solve_around(kept: dict, bins, demands, types, prm: PoolParams, reserved_locations, no_dims, secondary) -> PoolResult:
    """Resolve os SKUs fora de `kept` {SKU: [(bin, unidades)]} sem usar as bins de `kept`, e junta os planos."""
    mine = {b.id: b for at in kept.values() for b, _m in at}
    for b in mine.values():
        b.locked = True
    rest = [d for d in demands if d.sku not in kept]
    if rest:
        res = _solve_pool(bins, rest, types, prm, reserved_locations, no_dims, secondary)
    else:
        res = greedy_pool(bins, [], types, prm, reserved_locations, no_dims)
    for b in mine.values():
        b.locked = False
        b.contents, b.used = {}, 0.0
    full = replace(prm.as_params(), fill_limit=1.0)
    plans = list(res.plans)
    now: dict = {}
    for b in bins:
        for s, q in b.orig.items():
            if s in kept and q > 0:
                now.setdefault(s, []).append((b, q))
    for d in demands:
        if d.sku not in kept:
            continue
        need = math.ceil(d.qty - EPS)
        p = SkuPlan(d.sku, d.product_id, d.qty, need, dict(d.current), list(kept[d.sku]), spread=False,
                    shortage=max(0, math.ceil(d.qty - sum(m for _b, m in kept[d.sku]) - EPS)),
                    orig_bins=now.get(d.sku, []), unit_vol=d.unit.volume_cm3 or 0.0)
        if p.shortage:
            p.note = _("Faltam bins no escopo para este SKU.")
        for b, m in p.allocations:
            b.contents[d.sku] = m
            b.used += m / (capacity(d.unit, types[b.type_id], full) or m)
        plans.append(p)
    there = {p.sku for p in res.plans}
    out = rebuild_pool_result(bins, list(demands) + [d for d in secondary or [] if d.sku in there],
                              plans, types, prm, reserved_locations, no_dims)
    for k_ in ("solver", "orphans", "displaced", "fixed_pids", "focus", "direct", "notes"):
        setattr(out, k_, getattr(res, k_))
    return out


def keep_in_place(res: PoolResult) -> None:
    """Bins iguais do mesmo endereço e nível são intercambiáveis: o conteúdo planejado fica nas que já o guardam hoje,
    em vez de trocar de lugar entre elas."""
    plans = {p.sku: p for p in res.plans}
    made = {c.id for op in res.reshape or [] for c in op["created"]}
    groups: dict[tuple, list] = {}
    for b in res.bins:
        if (b.location_id is not None and b.location_id not in res.reserved_locations and not b.locked
                and b.id not in made and set(b.orig) <= set(plans)):
            groups.setdefault((b.location_id, b.level, b.type_id), []).append(b)
    swap: dict[int, PoolBin] = {}
    for bs in groups.values():
        full = [b for b in bs if b.contents]
        if len(bs) < 2 or not any(b.orig for b in bs) or not full:
            continue
        phys = {b.id: {s: plans[s].physical_after.get(b.id, 0) for s in b.contents if s in plans} for b in full}
        stay = lambda a, b: sum(min(q, b.orig.get(s, 0)) for s, q in phys[a.id].items())  # noqa: B023,E731
        pairs = sorted(((a, b) for a in full for b in bs), key=lambda ab: (-stay(*ab), ab[0] is not ab[1], ab[0].seq, ab[1].seq))
        to: dict[int, PoolBin] = {}
        taken: set = set()
        for a, b in pairs:
            if stay(a, b) > EPS and a.id not in to and b.id not in taken:
                to[a.id] = b
                taken.add(b.id)
        for a in full:  # o que vem de fora: na própria bin, se sobrou; senão numa que já está vazia hoje
            if a.id not in to:
                b = min((b for b in bs if b.id not in taken), key=lambda b: (b is not a, bool(b.orig), b.seq))
                to[a.id] = b
                taken.add(b.id)
        if sum(stay(a, to[a.id]) for a in full) > sum(stay(a, a) for a in full) + EPS:
            new = {to[a.id].id: (a.contents, a.used) for a in full}
            for b in bs:
                b.contents, b.used = new.get(b.id, ({}, 0.0))
            swap.update(to)
    if not swap:
        return
    for p in res.plans:
        if any(b.id in swap for b, _m in p.allocations):
            p.allocations = [(swap.get(b.id, b), m) for b, m in p.allocations]
            p.reset()


def _solve_pool(bins, demands, types, prm: PoolParams, reserved_locations=None, no_dims=None, secondary=None):
    if prm.engine == "or":
        from services.or_engine import solve_pool

        res = solve_pool(bins, demands, types, prm, reserved_locations, no_dims)
    else:
        res = greedy_pool(bins, demands, types, prm, reserved_locations, no_dims)
    if secondary is not None:
        res = handle_displaced(res, bins, demands, secondary, types, prm, reserved_locations, no_dims)
    return res


def handle_displaced(res: PoolResult, bins, demands, secondary, types, prm: PoolParams, reserved_locations, no_dims):
    """Bins com saldo de outros produtos usadas pelo foco: esses produtos ficam órfãos (fora de bin, no mesmo
    endereço) ou são realocados — para as próprias bins que sobraram ou para bins livres, com o mínimo de
    movimentação."""
    if prm.unlimited:
        return res
    focus = {d.sku for d in demands}
    displaced: dict[str, float] = {}
    hit: list = []
    for b in bins:
        if not b.contents or b.location_id in (reserved_locations or set()):
            continue
        for sku, q in b.orig.items():
            if sku not in focus and q > 0:
                displaced[sku] = displaced.get(sku, 0) + q
                hit.append((sku, b.location_id, b, q))
    if not displaced:
        return res
    if prm.orphans == "leave":
        res.orphans = hit
        return res
    sec = [replace(d, secondary=True) for d in secondary if d.sku in displaced]
    # bins disponíveis para os desalojados: as não usadas pelo foco, sem saldo de produtos que ficam
    temp = []
    for b in bins:
        if b.locked:
            continue
        if b.contents or any(sku not in focus and sku not in displaced for sku in b.orig):
            b.locked = True
            temp.append(b)
    prm2 = replace(prm, objective="min_moves", engine="heuristic", single_type=False, max_bins=None)
    res2 = greedy_pool(bins, sec, types, prm2, reserved_locations, [])
    for b in temp:
        b.locked = False
    for p in res2.plans:
        p.secondary = True
    plans = list(res.plans) + list(res2.plans)
    out = rebuild_pool_result(bins, list(demands) + sec, plans, types, prm, reserved_locations, no_dims)
    out.solver, out.displaced = res.solver, displaced
    out.orphans = [(p.sku, None, None, p.shortage) for p in res2.plans if p.shortage]
    return out


def rebuild_pool_result(bins, demands, plans, types, prm: PoolParams, reserved_locations, no_dims) -> PoolResult:
    """Recalcula os indicadores de um resultado com planos já montados."""
    reserved_locations = reserved_locations or set()
    pool = [b for b in bins if b.location_id not in reserved_locations and not b.locked]
    vol = {t: (s.unit_volume_cm3 or 0.0) for t, s in types.items()}
    wid = {t: (s.fw or 0.0) for t, s in types.items()}
    occupied_before = {l for d in demands for l, q in d.current.items() if q > 0}
    occupied_before |= {d.default_location_id for d in demands if d.default_location_id}
    res = PoolResult([], bins, list(no_dims or []), set(reserved_locations))
    known = any(b.orig for b in pool)
    res.bins_used_before = (sum(1 for b in pool if b.orig) if known
                            else sum(1 for b in pool if b.location_id in occupied_before))
    res.addresses_before = len({b.location_id for b in pool if b.location_id in occupied_before})
    res.unlimited = prm.unlimited
    return finish_pool_result(res, bins, pool, pool, [], plans, prm, vol, wid, known, occupied_before,
                              reserved_locations)


def greedy_pool(bins: list[PoolBin], demands: list[SkuDemand], types: dict[int, BinSpec], prm: PoolParams,
                  reserved_locations: Optional[set] = None, no_dims: Optional[list] = None) -> PoolResult:
    reserved_locations = reserved_locations or set()
    base_prm = prm.as_params()
    pool = [b for b in bins if b.location_id not in reserved_locations and not b.locked]
    pool_all = list(pool)
    vol = {t: (s.unit_volume_cm3 or 0.0) for t, s in types.items()}
    wid = {t: (s.fw or 0.0) for t, s in types.items()}

    # endereços/bins "usados antes": todo endereço com item ocupa todas as suas bins
    occupied_before = {l for d in demands for l, q in d.current.items() if q > 0}
    occupied_before |= {d.default_location_id for d in demands if d.default_location_id}
    res = PoolResult([], bins, list(no_dims or []), set(reserved_locations))
    known = any(b.orig for b in pool)
    # com o conteúdo por bin conhecido, "usada hoje" = bin com algo dentro; senão, todas as bins de endereços ocupados
    res.bins_used_before = (sum(1 for b in pool if b.orig) if known
                            else sum(1 for b in pool if b.location_id in occupied_before))
    res.addresses_before = len({b.location_id for b in pool if b.location_id in occupied_before})

    res.unlimited = prm.unlimited
    plans: list[SkuPlan] = []
    caps: dict[str, dict[int, int]] = {}
    full_caps: dict[str, dict[int, int]] = {}  # capacidade física (100%), para manter o que já está na bin
    full_prm = Params(fill_limit=1.0, use_geometry=prm.use_geometry, rotation=prm.rotation, enforce_weight=prm.enforce_weight)
    for d in demands:
        caps[d.sku] = {t: (capacity(d.unit, types[t], base_prm)
                           if prm.allowed_types is None or t in prm.allowed_types else 0) for t in types}
        full_caps[d.sku] = {t: capacity(d.unit, types[t], full_prm) for t in types}
    if prm.unlimited:
        pool = []  # as bins existentes não limitam: cada tipo tem estoque infinito de bins novas
    virtual: list[PoolBin] = []
    vseq: dict[int, int] = {}

    # Índice das bins livres: (tipo, endereço) -> bins livres; e endereços com bins livres por tipo (em ordem)
    fresh: dict[tuple[int, int], list[PoolBin]] = {}
    dem_skus = {d.sku for d in demands}

    fb: dict[int, bool] = {}  # bin -> guarda hoje outro produto? (o conteúdo original não muda)

    def foreign(b) -> bool:
        if b.id not in fb:
            fb[b.id] = any(s_ not in dem_skus and q_ > 0 for s_, q_ in b.orig.items())
        return fb[b.id]

    # compartimentos fracionáveis: preferir os de uma bin pai já usada (as irmãs juntas), depois da zona de ouro e
    # da caminhada (é só desempate)
    from services.pool_family import groups_of

    sgid, sgroups = groups_of(pool, prm.splits or {}) if prm.splits and not prm.unlimited else ({}, {})

    def sib(b) -> int:
        g = sgid.get(b.id)
        return 0 if g is None or any(x.contents for x in sgroups[g] if x is not b) else 1

    def first(lst):
        return min(enumerate(lst), key=lambda ib: (foreign(ib[1]), sib(ib[1]), ib[0]))[1] if sgid else lst[0]
    # bins livres antes das que guardam outros produtos (só usadas com "qualquer bin")
    for b in sorted(pool, key=lambda b: (b.address, any(s not in dem_skus for s in b.orig), b.id)):
        fresh.setdefault((b.type_id, b.location_id), []).append(b)
    locs_by_type: dict[int, list[int]] = {}
    for (t, l) in fresh:
        locs_by_type.setdefault(t, []).append(l)
    partials: list[PoolBin] = []  # bins abertas e não cheias
    # índices das bins abertas (mesma ordem da lista): por endereço, e as que cada SKU abriu — para não varrer todas
    # as bins abertas a cada SKU
    partials_at: dict = {}
    in_partials: set = set()
    opened_by: dict[str, list] = {}

    def p_add(b) -> None:
        partials.append(b)
        partials_at.setdefault(b.location_id, []).append(b)
        in_partials.add(b.id)

    def p_del(b) -> None:
        partials.remove(b)
        partials_at[b.location_id].remove(b)
        in_partials.discard(b.id)

    def note_sku(b, sku) -> None:
        if sku not in b.contents:
            opened_by.setdefault(sku, []).append(b)

    # Índice para escolher o endereço do SKU sem avaliar todos os endereços a cada SKU (antes, SKUs × endereços):
    # a "assinatura" de um endereço = as bins livres dele, por tipo, na ordem em que a escolha as considera (com a marca
    # "guarda outro produto"); endereços de mesma assinatura têm a mesma avaliação de capacidade, volume e largura.
    for b in pool:
        foreign(b)  # preenche `fb`
    loc_types: dict[int, list[int]] = {}
    loc_order: dict[int, int] = {}  # ordem do endereço na varredura original (desempate igual ao de antes)
    for (t, l) in fresh:
        loc_types.setdefault(l, []).append(t)
        loc_order.setdefault(l, len(loc_order))
    free_count: dict[int, int] = {}
    for (t, _l), lst in fresh.items():
        free_count[t] = free_count.get(t, 0) + len(lst)
    addr_l = {b.location_id: b.address for b in pool}

    def sig_now(l) -> tuple:
        return tuple((t, tuple(fb[x.id] for x in fresh[(t, l)])) for t in loc_types.get(l, ()) if fresh[(t, l)])

    import heapq

    sig_of: dict[int, tuple] = {}
    groups: dict[tuple, list] = {}  # assinatura -> heap [(endereço, ordem, id)] (entradas velhas são ignoradas)
    for l in loc_types:
        sg = sig_now(l)
        sig_of[l] = sg
        if sg:
            groups.setdefault(sg, []).append((addr_l.get(l, ""), loc_order[l], l))
    for h in groups.values():
        heapq.heapify(h)
    # com a posição pela saída: os endereços de cada grupo também em ordem de facilidade (a nota do endereço nunca é
    # menor que peso ABC × facilidade — busca com poda, ver a escolha do endereço)
    sl_geo = (prm.slotting or {}).get("geo") if (prm.slotting and prm.slotting.get("pop") and not prm.unlimited) else None
    ease_of = (lambda l: sl_geo[l].ease if l in sl_geo else 0.0) if sl_geo is not None else None
    groups_eb: dict[tuple, dict] = {}  # grupo -> facilidade -> heap [(endereço, ordem, id)]
    groups_ek: dict[tuple, list] = {}  # grupo -> heap das facilidades distintas

    def e_push(sg, l) -> None:
        e_ = ease_of(l)
        eb = groups_eb.setdefault(sg, {})
        if e_ not in eb:
            eb[e_] = []
            heapq.heappush(groups_ek.setdefault(sg, []), e_)
        heapq.heappush(eb[e_], (addr_l.get(l, ""), loc_order[l], l))
    if ease_of is not None:
        for sg, h in groups.items():
            for _a, _o, l in h:
                e_push(sg, l)

    def take_bin(b) -> None:
        """Tira a bin das livres e atualiza a assinatura do endereço e a contagem do tipo."""
        fresh[(b.type_id, b.location_id)].remove(b)
        free_count[b.type_id] -= 1
        l = b.location_id
        sg = sig_now(l)
        if sg != sig_of.get(l):
            sig_of[l] = sg
            if sg:
                heapq.heappush(groups.setdefault(sg, []), (addr_l.get(l, ""), loc_order[l], l))
                if ease_of is not None:
                    e_push(sg, l)

    only = {"loc": None}  # endereço escolhido para o SKU (quando não pode dividir entre endereços)

    def take_fresh(t: int, here: set, sku: str = "") -> list[PoolBin]:
        """Candidatas livres do tipo t: uma de um endereço onde o SKU já está + uma de outro endereço.
        Modo ilimitado: sempre uma bin nova (virtual) do tipo."""
        if prm.unlimited:
            vseq[t] = vseq.get(t, 0) + 1
            return [PoolBin(-(len(virtual) * 1000 + t) - 1, None, "", t, vseq[t], type_code=types[t].code)]
        out, got_far = [], False
        far_pick, sib_pick = [None], [None]
        if only["loc"] is not None:
            lst = fresh.get((t, only["loc"])) or []
            mine = [b for b in lst if sku in b.orig]
            return (mine[:2] or [first(lst)] if lst else [])
        for l in locs_by_type.get(t, []):
            lst = fresh.get((t, l))
            if not lst:
                continue
            if l in here:
                mine = [b for b in lst if sku in b.orig]  # a bin onde o SKU já está vem primeiro
                out.extend(mine[:2] or [first(lst)])
            elif not got_far or (foreign(far_pick[0]) and not foreign(lst[0])):
                # uma candidata de outro endereço (livre, se houver)
                if got_far:
                    out.remove(far_pick[0])
                out.append(first(lst))
                far_pick[0] = first(lst)
                got_far = True
            elif sgid and not sib_pick[0] and not sib(first(lst)) and not foreign(first(lst)):
                # e o compartimento livre de uma bin pai já usada (irmãs juntas), se houver: a escolha final decide
                # pela posição (com tolerância) — ver skb
                sib_pick[0] = first(lst)
                out.append(first(lst))
        return out

    # SKUs que precisam de mais bins primeiro (melhor escolha das bins grandes)
    def bins_needed(d: SkuDemand) -> float:
        best = max(caps[d.sku].values() or [0])
        return d.qty / best if best else math.inf
    order = sorted(demands, key=lambda d: (-bins_needed(d), d.sku))
    sl = prm.slotting if prm.slotting and prm.slotting.get("pop") and not prm.unlimited else None
    placed_locs: dict[str, set] = {}  # SKU -> endereços onde já ficou (para aproximar os que saem juntos)
    if sl:
        # posição pela saída: os mais procurados (por bin) escolhem primeiro, os que saem juntos em sequência; os
        # endereços livres de cada tipo ficam em ordem de facilidade (o "outro endereço" candidato é o mais fácil)
        from services.slotting import geo_dist, slot_order

        geo, pop, abc = sl["geo"], sl["pop"], sl.get("abc") or {}
        partners: dict[str, dict] = {}
        for (a_, b_), st in (sl.get("aff") or {}).items():
            partners.setdefault(a_, {})[b_] = st
            partners.setdefault(b_, {})[a_] = st
        need_of = {d.sku: (bins_needed(d) if bins_needed(d) != math.inf else 1e6) for d in demands}
        by_sku = {d.sku: d for d in demands}
        order = [by_sku[s_] for s_ in slot_order([d.sku for d in order], pop, need_of, sl.get("aff") or {})]
        far_ease = lambda l: geo[l].ease if l in geo else 1e9  # noqa: E731
        for t_ in locs_by_type:
            locs_by_type[t_].sort(key=far_ease)

    # o conteúdo original das bins não muda no laço: onde cada SKU está e o endereço de cada local, calculados uma
    # vez (antes, varridos no pool inteiro para cada SKU e cada endereço candidato)
    orig_bins_of: dict[str, list] = {}
    for b in bins:
        for s_ in b.orig:
            orig_bins_of.setdefault(s_, []).append(b)
    orig_locs_of: dict[str, set] = {}
    for b in pool:
        for s_ in b.orig:
            orig_locs_of.setdefault(s_, set()).add(b.location_id)
    addr_of = {b.location_id: b.address for b in pool}

    for d in order:
        solve_control.check()
        need = int(math.ceil(d.qty * (1 + prm.growth) - EPS)) if d.qty > 0 else 0
        plan = SkuPlan(d.sku, d.product_id, d.qty, need, dict(d.current), spread=prm.objective != "min_moves",
                       unit_vol=d.unit.volume_cm3 or 0.0)
        plan.orig_bins = [(b, b.orig[d.sku]) for b in orig_bins_of.get(d.sku, ())]
        plans.append(plan)
        cap = caps[d.sku]
        if need <= 0:
            continue
        if prm.single_type and any(cap.values()):
            # um único tipo de bin para o SKU: escolhe o tipo antes, pelo objetivo, entre os que têm bins livres suficientes
            free_n = {t: (math.inf if prm.unlimited else free_count.get(t, 0)) for t in cap}
            orig_types = {b.type_id for b, _q in plan.orig_bins}

            def tkey(t):
                n = math.ceil(need / cap[t])
                if prm.objective == "min_volume":
                    main = n * vol[t]
                elif prm.objective == "min_width":
                    main = n * wid[t]
                elif prm.objective == "min_cost":
                    main = n * (types[t].cost or 0.0) if t in types else n
                elif prm.objective == "min_moves":
                    main = 0 if t in orig_types else 1
                else:
                    main = n
                return (main, n, vol[t], t)
            ok_t = [t for t, c in cap.items() if c > 0 and free_n[t] * c >= need]
            if ok_t:
                chosen = min(ok_t, key=tkey)
            else:
                chosen = max((t for t, c in cap.items() if c > 0), key=lambda t: free_n[t] * cap[t])
            cap = {t: (c if t == chosen else 0) for t, c in cap.items()}
        if not any(cap.values()):
            plan.shortage, plan.note = need, _("Não cabe em nenhum tipo de bin do escopo.")
            continue
        here = set(d.current) | ({d.default_location_id} if d.default_location_id else set())

        sk_w = {"A": 1.0, "B": 0.5}.get(abc.get(d.sku, "C"), 0.0) if sl else 0.0
        sk_memo: dict = {}
        # parceiros já posicionados: não dependem do endereço avaliado (calculados uma vez por SKU, salvo se o SKU for
        # parceiro de si mesmo — aí mudam enquanto ele é alocado)
        sk_self = bool(sl) and d.sku in partners.get(d.sku, {})
        sk_near = ([(st, o) for o_, st in partners.get(d.sku, {}).items() for o in placed_locs.get(o_, ()) if o in geo]
                   if sl and not sk_self else None)

        def sk(l) -> float:
            """Nota do endereço para o SKU (posição pela saída): facilidade para os itens A/B (os C não disputam os
            melhores endereços) + força × distância até os parceiros já posicionados."""
            if not sl or l is None or l not in geo:
                return 0.0
            if not sk_self and l in sk_memo:
                return sk_memo[l]
            v = sk_w * geo[l].ease
            near = sk_near if not sk_self else [(st, o) for o_, st in partners.get(d.sku, {}).items()
                                                 for o in placed_locs.get(o_, ()) if o in geo]
            if near:
                v += min(st * geo_dist(geo[l], geo[o]) for st, o in near)
            v = round(v, 1)
            if not sk_self:
                sk_memo[l] = v
            return v
        def skb(b) -> float:
            """Nota do endereço (sk) com tolerância para as irmãs: um compartimento de bin pai já usada vale até 1
            ponto (≈ 1 m de caminhada) a menos — só desempata posições parecidas."""
            v = sk(b.location_id)
            return round(v - 1.0, 1) if (sl and sgid and b.id in sgid and not sib(b)) else v
        mm = prm.objective == "min_moves"
        far2 = (lambda b: (far(b), skb(b))) if mm else (lambda b: (skb(b), far(b)))  # noqa: E731

        def eff(b: PoolBin) -> int:
            c = cap.get(b.type_id, 0)
            if not c:
                return 0
            if b.used <= EPS:
                return c
            if not prm.mix_skus and set(b.contents) != {d.sku}:
                return 0  # sem mistura: bin aberta só aceita o mesmo SKU
            return math.floor((1 - b.used) * c + EPS)

        # proximidade (0 = já está na bin, 1 = no mesmo endereço, 2 = outro) e, no empate, bin livre antes de bin
        # com saldo de outro item (só existe no foco com "qualquer bin")
        far = lambda b: (0 if d.sku in b.orig else (1 if b.location_id in here else 2)) * 2 + (1 if foreign(b) else 0)  # noqa: E731

        # desempates escolhidos pelo usuário (depois do critério do objetivo): entram logo após o critério principal
        # na escolha do endereço e da bin; sem desempate escolhido, valem as regras de antes
        main_c = OBJ_TB.get(prm.objective, "bins")
        custom = [c for c in dict.fromkeys(prm.priority or []) if c in POOL_CRITERIA and c != main_c]
        if not sl:
            custom = [c for c in custom if c not in SLOT_CRITERIA]
        # peso pela classe ABC (os C também desempatam, com peso menor: os A já escolheram antes)
        wabc = {"A": 1.0, "B": 0.5}.get(abc.get(d.sku, "C"), 0.25) if sl else 0.0

        def slot_c(c: str, l) -> float:
            """Caminhada (m), fora da zona de ouro (0/1) ou tempo (s) do endereço, pesados pela classe ABC do SKU."""
            if not sl or l is None or l not in geo:
                return 0.0
            gm = geo[l]
            if c == "walk":
                v = gm.walk_m
            elif c == "pick":
                v = 1.0 if gm.golden is False else 0.0
            else:
                v = gm.walk_m / sl.get("v", 1.0) + (sl.get("gold_s", 5.0) if gm.golden is False else 0.0)
            return round(wabc * v, 2)

        def tb_bin(be) -> tuple:
            b_, e_ = be
            t_ = b_.type_id
            comp = {"bins": lambda: -min(e_, need), "volume": lambda: round(vol.get(t_, 0.0) * (1 - b_.used), 3),
                    "width": lambda: round(wid.get(t_, 0.0) if b_.used <= EPS else 0.0, 3), "changes": lambda: far(b_),
                    "cost": lambda: round(((types[t_].cost or 0.0) if t_ in types else 0.0) * (1 - b_.used), 2)}
            return tuple(slot_c(c, b_.location_id) if c in SLOT_CRITERIA else comp[c]() for c in custom)
        nlead = 1 if prm.objective == "min_moves" or prm.objective in SLOT_OBJECTIVES else 2

        def pick(items, key):
            """min com os desempates do usuário inseridos depois do critério principal da chave."""
            if not custom:
                return min(items, key=key)
            return min(items, key=lambda x: (lambda kk: kk[:nlead] + tb_bin(x) + kk[nlead:])(key(x)))
        only["loc"] = None
        if not prm.allow_split and not prm.unlimited:
            # o SKU inteiro precisa caber em UM endereço: escolhe o endereço antes de escolher as bins
            def choose_full():
                """Escolha original, avaliando todos os endereços (só quando nenhum endereço comporta o SKU)."""
                per_loc: dict[int, list[tuple]] = {}  # endereço -> [(capacidade, bin nova?, volume)]
                for (t, l), lst in fresh.items():
                    c = cap.get(t, 0)
                    if c and lst:
                        per_loc.setdefault(l, []).extend([(c, 1, vol[t], wid[t], 1 if foreign(b) else 0) for b in lst])
                for b in partials:
                    c = cap.get(b.type_id, 0)
                    if c and (prm.mix_skus or set(b.contents) == {d.sku}):
                        e = math.floor((1 - b.used) * c + EPS)
                        if e > 0:
                            per_loc.setdefault(b.location_id, []).append((e, 0, 0.0, 0.0, 0))
                if per_loc:
                    def evaluate(l):
                        # bins já abertas primeiro (não custam bin nova), depois as maiores
                        cs = sorted(per_loc[l], key=lambda x: (x[1], -x[0], x[4]))
                        total, nb, vv, ww, k, no = 0, 0, 0.0, 0.0, 0, 0
                        for c, new_bin, v, w, oc in cs:
                            if total >= need or (prm.max_bins and k >= prm.max_bins):
                                break
                            total += c
                            nb += new_bin
                            vv += v
                            ww += w
                            no += oc
                            k += 1
                        has_orig = l in orig_locs_of.get(d.sku, ())
                        closeness = 0 if has_orig else (1 if l in here else 2)
                        return total, nb, closeness, vv, ww, no
                    ev = {l: evaluate(l) for l in per_loc}
                    ok_locs = [l for l, e in ev.items() if e[0] >= need]
                    if ok_locs:
                        # com a posição pela saída, a nota do endereço (sk) vem antes da proximidade de hoje (ev[l][2])
                        if prm.objective == "min_moves":
                            k = lambda l: (ev[l][2], ev[l][1], ev[l][5], sk(l), ev[l][3], addr_of.get(l, ""))  # noqa: E731
                        elif prm.objective == "min_volume":
                            k = lambda l: (round(ev[l][3], 3), ev[l][5], ev[l][1], sk(l), ev[l][2], addr_of.get(l, ""))  # noqa: E731
                        elif prm.objective == "min_width":
                            k = lambda l: (round(ev[l][4], 3), ev[l][5], ev[l][1], sk(l), ev[l][2], addr_of.get(l, ""))  # noqa: E731
                        elif prm.objective == "min_cost":  # bins já existentes: menos bins de maior valor
                            k = lambda l: (ev[l][1], round(ev[l][3], 3), ev[l][5], sk(l), ev[l][2], addr_of.get(l, ""))  # noqa: E731
                        elif prm.objective in SLOT_OBJECTIVES:
                            k = lambda l: (sk(l), ev[l][1], ev[l][5], ev[l][2], round(ev[l][3], 3), addr_of.get(l, ""))  # noqa: E731
                        else:
                            k = lambda l: (ev[l][1], ev[l][5], sk(l), ev[l][2], round(ev[l][3], 3), addr_of.get(l, ""))  # noqa: E731
                        if custom:  # desempates do usuário logo depois do critério principal do endereço
                            comp_l = {"bins": lambda l: ev[l][1], "volume": lambda l: round(ev[l][3], 3),
                                      "width": lambda l: round(ev[l][4], 3), "changes": lambda l: ev[l][2],
                                      "cost": lambda l: ev[l][1]}
                            k0 = k
                            k = lambda l: k0(l)[:1] + tuple(slot_c(c, l) if c in SLOT_CRITERIA else comp_l[c](l)  # noqa: E731
                                                           for c in custom) + k0(l)[1:]
                        only["loc"] = min(ok_locs, key=k)
                    else:
                        only["loc"] = max(per_loc, key=lambda l: (ev[l][0], -ev[l][2]))
                        plan.note = (_("Nenhum endereço do escopo comporta todo o SKU (o mesmo SKU em mais de um endereço "
                                     "não está permitido)."))

            def eval_cs(cs):
                # bins já abertas primeiro (não custam bin nova), depois as maiores
                cs = sorted(cs, key=lambda x: (x[1], -x[0], x[4]))
                total, nb, vv, ww, k_, no = 0, 0, 0.0, 0.0, 0, 0
                for c, new_bin, v, w, oc in cs:
                    if total >= need or (prm.max_bins and k_ >= prm.max_bins):
                        break
                    total += c
                    nb += new_bin
                    vv += v
                    ww += w
                    no += oc
                    k_ += 1
                return total, nb, vv, ww, no

            def fresh_cs(l) -> list:
                out = []
                for t in loc_types.get(l, ()):
                    c, lst = cap.get(t, 0), fresh[(t, l)]
                    if c and lst:
                        out.extend((c, 1, vol[t], wid[t], 1 if fb[b.id] else 0) for b in lst)
                return out

            part_of: dict[int, list] = {}  # bins abertas que servem a este SKU, por endereço
            part_pos: dict[int, int] = {}
            # sem misturar SKUs, só servem as bins abertas que têm apenas este SKU (as que ele mesmo abriu)
            p_src = (list(enumerate(partials)) if prm.mix_skus else
                     sorted((partials.index(b), b) for b in opened_by.get(d.sku, ()) if b.id in in_partials))
            for i_, b in p_src:
                c = cap.get(b.type_id, 0)
                if c and (prm.mix_skus or set(b.contents) == {d.sku}):
                    e = math.floor((1 - b.used) * c + EPS)
                    if e > 0:
                        part_of.setdefault(b.location_id, []).append((e, 0, 0.0, 0.0, 0))
                        part_pos.setdefault(b.location_id, i_)
            orig_l = orig_locs_of.get(d.sku, set())
            special = orig_l | here | set(part_of)  # avaliados um a um (o SKU já está, endereço de hoje, bin aberta)
            ev: dict = {}
            order: dict = {}
            for l in special:
                fc = fresh_cs(l)
                cs = fc + part_of.get(l, [])
                if not cs:
                    continue
                r = eval_cs(cs)
                ev[l] = (r[0], r[1], 0 if l in orig_l else (1 if l in here else 2), r[2], r[3], r[4])
                order[l] = loc_order[l] if fc else 10 ** 9 + part_pos[l]
            sig_ev: dict = {}

            def ev_sig(sg):
                if sg not in sig_ev:
                    cs = [(cap[t], 1, vol[t], wid[t], 1 if f else 0) for t, fl in sg if cap.get(t, 0) for f in fl]
                    sig_ev[sg] = eval_cs(cs) if cs else None
                return sig_ev[sg]
            if sl:
                # posição pela saída: num grupo de mesma assinatura, o resto da chave empata e vence o menor
                # (nota, endereço). A nota nunca é menor que arredondar(peso ABC × facilidade): percorre do mais fácil
                # e para quando esse limite passa da melhor nota achada (mesma escolha de avaliar todos)
                slot_custom = any(c in SLOT_CRITERIA for c in custom)
                has_near = sk_self or bool(sk_near)
                for sg in list(groups):
                    r = ev_sig(sg)
                    if r is None or r[0] < need:
                        continue
                    best = None
                    if slot_custom:  # desempate de caminhada/pega do usuário: todos os endereços do grupo entram
                        for a_, o_, l in groups[sg]:
                            if sig_of.get(l) == sg and l not in special:
                                ev[l] = (r[0], r[1], 2, r[2], r[3], r[4])
                                order[l] = o_
                        continue
                    if has_near:  # parceiros já posicionados: a nota depende da distância a eles — varre o grupo
                        for a_, o_, l in groups[sg]:
                            if sig_of.get(l) == sg and l not in special:
                                c_ = (sk(l), a_, o_, l)
                                if best is None or c_ < best:
                                    best = c_
                    elif sk_w == 0:  # nota 0 em todo endereço: vence o de menor endereço
                        h = groups[sg]
                        held = []
                        while h:
                            a_, o_, l = h[0]
                            if sig_of.get(l) != sg:
                                heapq.heappop(h)
                                continue
                            if l in special:
                                held.append(heapq.heappop(h))
                                continue
                            best = (0.0, a_, o_, l)
                            break
                        for x in held:
                            heapq.heappush(h, x)
                    else:  # nota = arredondar(peso × facilidade): das facilidades menores para as maiores
                        eb, ek = groups_eb.get(sg, {}), groups_ek.get(sg, [])
                        popped_e = []
                        while ek:
                            e_ = ek[0]
                            if best is not None and round(sk_w * e_, 1) > best[0]:
                                break
                            popped_e.append(heapq.heappop(ek))
                            hb, held = eb[e_], []
                            while hb:
                                a_, o_, l = hb[0]
                                if sig_of.get(l) != sg:
                                    heapq.heappop(hb)
                                    continue
                                if l in special:
                                    held.append(heapq.heappop(hb))
                                    continue
                                c_ = (sk(l), a_, o_, l)
                                if best is None or c_ < best:
                                    best = c_
                                break
                            for x in held:
                                heapq.heappush(hb, x)
                        for e_ in popped_e:
                            heapq.heappush(ek, e_)
                    if best is not None:
                        ev[best[3]] = (r[0], r[1], 2, r[2], r[3], r[4])
                        order[best[3]] = best[2]
            else:  # sem ela, num grupo de mesma assinatura vence o de menor endereço (o resto da chave empata)
                for sg, h in groups.items():
                    r = ev_sig(sg)
                    if r is None or r[0] < need:
                        continue
                    held = []
                    while h:
                        a_, o_, l = h[0]
                        if sig_of.get(l) != sg:
                            heapq.heappop(h)  # entrada velha: o endereço mudou de assinatura
                            continue
                        if l in special:
                            held.append(heapq.heappop(h))
                            continue
                        ev[l] = (r[0], r[1], 2, r[2], r[3], r[4])
                        order[l] = o_
                        break
                    for x in held:
                        heapq.heappush(h, x)
            ok_locs = sorted((l for l, e in ev.items() if e[0] >= need), key=lambda l: order[l])
            if not ok_locs:
                choose_full()
            else:
                # com a posição pela saída, a nota do endereço (sk) vem antes da proximidade de hoje (ev[l][2])
                if prm.objective == "min_moves":
                    k = lambda l: (ev[l][2], ev[l][1], ev[l][5], sk(l), ev[l][3], addr_of.get(l, ""))  # noqa: E731
                elif prm.objective == "min_volume":
                    k = lambda l: (round(ev[l][3], 3), ev[l][5], ev[l][1], sk(l), ev[l][2], addr_of.get(l, ""))  # noqa: E731
                elif prm.objective == "min_width":
                    k = lambda l: (round(ev[l][4], 3), ev[l][5], ev[l][1], sk(l), ev[l][2], addr_of.get(l, ""))  # noqa: E731
                elif prm.objective == "min_cost":  # bins já existentes: menos bins de maior valor
                    k = lambda l: (ev[l][1], round(ev[l][3], 3), ev[l][5], sk(l), ev[l][2], addr_of.get(l, ""))  # noqa: E731
                elif prm.objective in SLOT_OBJECTIVES:
                    k = lambda l: (sk(l), ev[l][1], ev[l][5], ev[l][2], round(ev[l][3], 3), addr_of.get(l, ""))  # noqa: E731
                else:
                    k = lambda l: (ev[l][1], ev[l][5], sk(l), ev[l][2], round(ev[l][3], 3), addr_of.get(l, ""))  # noqa: E731
                if custom:  # desempates do usuário logo depois do critério principal do endereço
                    comp_l = {"bins": lambda l: ev[l][1], "volume": lambda l: round(ev[l][3], 3),
                              "width": lambda l: round(ev[l][4], 3), "changes": lambda l: ev[l][2],
                              "cost": lambda l: ev[l][1]}
                    k0 = k
                    k = lambda l: k0(l)[:1] + tuple(slot_c(c, l) if c in SLOT_CRITERIA else comp_l[c](l)  # noqa: E731
                                                   for c in custom) + k0(l)[1:]
                # a chave começa por critérios que dependem só da avaliação (assinatura): fica só com os endereços
                # que empatam no melhor valor deles e calcula a nota da posição pela saída apenas nesses (mesmo mínimo)
                if prm.objective == "min_moves":
                    pf = lambda l: (ev[l][2], ev[l][1], ev[l][5])  # noqa: E731
                elif prm.objective == "min_volume":
                    pf = lambda l: (round(ev[l][3], 3), ev[l][5], ev[l][1])  # noqa: E731
                elif prm.objective == "min_width":
                    pf = lambda l: (round(ev[l][4], 3), ev[l][5], ev[l][1])  # noqa: E731
                elif prm.objective == "min_cost":
                    pf = lambda l: (ev[l][1], round(ev[l][3], 3), ev[l][5])  # noqa: E731
                elif prm.objective in SLOT_OBJECTIVES:
                    pf = None
                else:
                    pf = lambda l: (ev[l][1], ev[l][5])  # noqa: E731
                if pf is not None and custom:
                    pf0 = pf
                    pf = lambda l: pf0(l)[:1]  # noqa: E731 (os desempates do usuário vêm logo depois do 1º critério)
                if pf is not None and len(ok_locs) > 1:
                    best = min(pf(l) for l in ok_locs)
                    ok_locs = [l for l in ok_locs if pf(l) == best]
                only["loc"] = min(ok_locs, key=k)
        if prm.objective == "min_moves" and not prm.unlimited:
            # mínimo de movimentações: o que já está numa bin fica nela (até a capacidade física da bin)
            for b, q in sorted(plan.orig_bins, key=lambda bq: -bq[1]):
                if need <= 0 or b.location_id in reserved_locations or b.locked or b.used > EPS or not cap.get(b.type_id):
                    continue
                if only["loc"] is not None and b.location_id != only["loc"]:
                    continue
                if prm.allowed_types is not None and b.type_id not in prm.allowed_types:
                    continue
                m = int(min(need, math.floor(q + EPS), full_caps[d.sku].get(b.type_id, 0)))
                if m <= 0:
                    continue
                take_bin(b)
                note_sku(b, d.sku)
                b.contents[d.sku] = m
                b.used = m / cap[b.type_id]
                if b.used < 1 - EPS:
                    p_add(b)
                plan.allocations.append((b, m))
                need -= m
        partial = lambda b: 0 if b.used > EPS else 1  # noqa: E731 (completar bins já abertas primeiro)
        while need > 0:
            if prm.max_bins and len({b.id for b, _m in plan.allocations}) >= prm.max_bins:
                plan.shortage = need
                plan.note = plan.note or _("Atingiu o máximo de {max_bins} bin(s) por SKU.", max_bins=prm.max_bins)
                break
            pool_c = list(partials) if only["loc"] is None else list(partials_at.get(only["loc"], ()))
            for t, c in cap.items():
                if c > 0:
                    pool_c += take_fresh(t, here, d.sku)
            cands = [(b, e) for b, e in ((b, eff(b)) for b in pool_c) if e > 0]
            if not cands:
                plan.shortage = need
                plan.note = plan.note or _("Faltam bins no escopo para este SKU.")
                break
            fits = [(b, e) for b, e in cands if e >= need]
            if prm.objective == "min_moves":
                local = [be for be in cands if far(be[0]) <= 3]
                lfits = [be for be in fits if far(be[0]) <= 3]
                if lfits:
                    b, e = pick(lfits, lambda be: (far2(be[0]), partial(be[0]), be[1], vol[be[0].type_id], sib(be[0]), be[0].id))
                elif local:
                    b, e = pick(local, lambda be: (far2(be[0]), partial(be[0]), -be[1], sib(be[0]), be[0].id))
                elif fits:
                    b, e = pick(fits, lambda be: (partial(be[0]), be[1], vol[be[0].type_id], sib(be[0]), be[0].id))
                else:
                    b, e = pick(cands, lambda be: (partial(be[0]), -be[1], sib(be[0]), be[0].id))
            elif prm.objective == "min_width":
                if fits:
                    b, e = pick(fits, lambda be: (partial(be[0]), wid[be[0].type_id], far2(be[0]), sib(be[0]), be[0].id))
                else:
                    b, e = pick(cands, lambda be: (partial(be[0]), wid[be[0].type_id] / max(cap[be[0].type_id], 1),
                                                      far2(be[0]), -be[1], sib(be[0]), be[0].id))
            elif prm.objective == "min_cost":
                cst = lambda t: (types[t].cost or 0.0) if t in types else 0.0  # noqa: E731
                if fits:
                    b, e = pick(fits, lambda be: (partial(be[0]), cst(be[0].type_id) * (1 - be[0].used),
                                                     vol[be[0].type_id], far2(be[0]), sib(be[0]), be[0].id))
                else:
                    b, e = pick(cands, lambda be: (partial(be[0]), cst(be[0].type_id) / max(cap[be[0].type_id], 1),
                                                      far2(be[0]), -be[1], sib(be[0]), be[0].id))
            elif prm.objective == "min_volume":
                if fits:
                    b, e = pick(fits, lambda be: (partial(be[0]), vol[be[0].type_id] * (1 - be[0].used),
                                                     far2(be[0]), sib(be[0]), be[0].id))
                else:
                    b, e = pick(cands, lambda be: (partial(be[0]), vol[be[0].type_id] / max(cap[be[0].type_id], 1),
                                                      far2(be[0]), -be[1], sib(be[0]), be[0].id))
            elif prm.objective in SLOT_OBJECTIVES and sl:  # trajeto/pega: o endereço mais fácil manda
                pool_k = fits or cands
                b, e = pick(pool_k, lambda be: (skb(be[0]), partial(be[0]), -be[1] if not fits else be[1],
                                                   far(be[0]), sib(be[0]), be[0].id))
            else:  # min_bins
                if fits:
                    b, e = pick(fits, lambda be: (partial(be[0]), be[1], far2(be[0]), vol[be[0].type_id], sib(be[0]), be[0].id))
                else:
                    b, e = pick(cands, lambda be: (partial(be[0]), -be[1], far2(be[0]), sib(be[0]), be[0].id))
            m = min(need, e)
            if b.used <= EPS:
                if b.location_id is None:
                    virtual.append(b)
                else:
                    take_bin(b)
                p_add(b)
            note_sku(b, d.sku)
            b.contents[d.sku] = b.contents.get(d.sku, 0) + m
            b.used += m / cap[b.type_id]
            if b.used >= 1 - EPS and b.id in in_partials:
                p_del(b)
            plan.allocations.append((b, m))
            if b.location_id is not None:
                placed_locs.setdefault(d.sku, set()).add(b.location_id)
            need -= m

    return finish_pool_result(res, bins, pool_all, pool, virtual, plans, prm, vol, wid, known, occupied_before,
                              reserved_locations)


def finish_pool_result(res: PoolResult, bins, pool_all, pool, virtual, plans, prm: PoolParams, vol, wid, known,
                       occupied_before, reserved_locations) -> PoolResult:
    """Indicadores do resultado (bins/endereços/volume/largura antes e depois, bins por tipo)."""
    # numeração das bins virtuais por tipo, na ordem de uso
    seqs: dict[int, int] = {}
    for b in virtual:
        seqs[b.type_id] = seqs.get(b.type_id, 0) + 1
        b.seq = seqs[b.type_id]
    res.plans = sorted(plans, key=lambda p: p.sku)
    for b in bins:
        if b.location_id not in reserved_locations and not b.locked:
            res.by_type.setdefault(b.type_id, {"existing": 0, "needed": 0})["existing"] += 1
    used_before = [b for b in pool_all if (b.orig if known else b.location_id in occupied_before)]
    res.volume_before = sum(vol[b.type_id] for b in used_before) / 1000.0
    res.width_before = sum(wid[b.type_id] for b in used_before)
    res.units_volume = sum(p.unit_vol * sum(p.current.values()) for p in plans) / 1000.0
    # ocupação depois: só as unidades que ficaram em bins (SKU sem bin não entra, senão passaria de 100%)
    res.units_volume_after = sum(p.unit_vol * min(sum(p.current.values()), sum(m for _b, m in p.allocations))
                                 for p in plans) / 1000.0
    if prm.unlimited:
        for b in virtual:
            res.by_type.setdefault(b.type_id, {"existing": 0, "needed": 0})["needed"] += 1
        res.bins_used_after = len(virtual)
        res.addresses_after = 0
        res.volume_after = sum(vol[b.type_id] for b in virtual) / 1000.0
        res.width_after = sum(wid[b.type_id] for b in virtual)
        return res
    for b in pool:
        if b.contents:
            res.by_type.setdefault(b.type_id, {"existing": 0, "needed": 0})["needed"] += 1
    used_after = [b for b in pool if b.contents]
    res.volume_after = sum(vol[b.type_id] for b in used_after) / 1000.0
    res.width_after = sum(wid[b.type_id] for b in used_after)
    res.bins_used_after = len(used_after)
    res.addresses_after = len({b.location_id for b in used_after})
    return res
