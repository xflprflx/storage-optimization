"""
Otimização da configuração de bins por endereço (algoritmo puro, sem banco de dados).

Para cada endereço, dado o saldo atual (SKUs × quantidade), procura a combinação de bins
(tipo × quantidade) que melhor atende ao OBJETIVO escolhido, respeitando as RESTRIÇÕES.

Capacidade de uma bin para um SKU (modo "um SKU por bin"):
    capacidade = mínimo entre
      - geometria: maior encaixe em grade entre as orientações permitidas
                   ⌊A_bin/a⌋ × ⌊L_bin/l⌋ × ⌊C_bin/c⌋
      - volume:    ⌊volume_bin × taxa máx. de enchimento ÷ volume da unidade⌋
      - peso:      ⌊peso máx. da bin ÷ peso da unidade⌋
Modo "SKUs misturados": as unidades de vários SKUs dividem a mesma bin, limitadas por
volume (× taxa máx.) e peso; cada unidade precisa caber geometricamente na bin.

A busca combina, por SKU, opções de um tipo de bin ou de dois tipos (ex.: 3 grandes +
1 pequena) e depois combina os SKUs do endereço. Para endereços com muitos SKUs a
busca é limitada (heurística) — o resultado continua válido, mas pode não ser o ótimo
absoluto.
"""
from __future__ import annotations

import itertools
import math
from dataclasses import dataclass, field, replace
from typing import Iterable, Optional

from services import solve_control
from services.bin_repeats import count as compartments
from services.i18n import N_, _, fmt_num, seps

EPS = 1e-9
MAX_COMBOS = 20_000
OPTIONS_PER_SKU = 10
PAIR_SPAN = 40  # quantas variações de "n bins grandes + resto em pequenas" testar

OBJECTIVES = {
    "min_bins": N_("Menos bins"),
    "min_volume": N_("Menos volume de bins (menos ar)"),
    "max_fill": N_("Maior ocupação das bins (volume das unidades ÷ volume das bins)"),
    "min_width": N_("Menor largura de frente (mais espaço livre na prateleira)"),
    "min_changes": N_("Mínimo de mudanças (só corrige o que não comporta o saldo)"),
    "min_cost": N_("Menor custo de bins (R$)"),
}

STATUS_LABELS = {
    "melhoria": N_("Pode melhorar"),
    "corrigir": N_("Bins atuais não comportam o saldo"),
    "liberar": N_("Sem saldo: liberar bins"),
    "ok": N_("Já está ótimo"),
    "inviavel": N_("Inviável com as restrições"),
    "sem_dados": N_("Faltam dimensões"),
    "sem_saldo": N_("Sem saldo"),
    "realocar": N_("Cede bins e é rearranjado"),
    "orfao": N_("Cede bins: itens ficam fora de bin"),
    "direto": N_("Direto na estrutura (sem bin)"),
}
APPLICABLE = {"melhoria", "corrigir", "liberar", "realocar", "orfao"}


# --------------------------------------------------------------------------- #
# Entradas
# --------------------------------------------------------------------------- #
@dataclass
class Pack:
    """Embalagem do produto (unitização): a caixa (unidades por caixa, medidas externas, peso da caixa cheia) e o
    palete (caixas por camada × camadas). `pref` = como guardar nas bins que aceitam unidades e caixas."""
    qty: int
    h: Optional[float] = None
    w: Optional[float] = None
    l: Optional[float] = None
    weight: Optional[float] = None
    layer: Optional[int] = None  # caixas por camada (lastro) — vale para qualquer palete sem paletização própria
    layers: Optional[int] = None  # camadas
    pref: str = "auto"
    name: str = ""  # nome da embalagem (Caixa, Display, Master…)
    # paletizações cadastradas: tipo de bin do palete -> [(caixas por camada, camadas), ...]
    pallets: dict = field(default_factory=dict)
    no_pallet: bool = False  # unitização "só caixas": não vai em palete fechado

    @property
    def ok(self) -> bool:
        return bool(self.qty and self.qty > 0 and all(v is not None and v > 0 for v in (self.h, self.w, self.l)))


@dataclass
class ProductUnit:
    sku: str
    qty: float
    h: Optional[float] = None
    w: Optional[float] = None
    l: Optional[float] = None
    weight: Optional[float] = None
    pack: Optional["Pack"] = None  # embalagem padrão (caixa e paletes), se cadastrada e a unitização permitir
    alts: tuple = ()  # outras embalagens (embalagens diferentes por bin), na ordem: usadas onde a padrão não serve
    parts: int = 1  # capacidade contada em partes da unidade (saldo fracionado, ver pool_optimizer.optimize_pool)

    @property
    def has_dims(self) -> bool:
        return all(v is not None and v > 0 for v in (self.h, self.w, self.l))

    @property
    def volume_cm3(self) -> Optional[float]:
        return self.h * self.w * self.l if self.has_dims else None


@dataclass
class BinSpec:
    id: int
    code: str
    h: Optional[float] = None
    w: Optional[float] = None
    l: Optional[float] = None
    volume_l: Optional[float] = None
    max_weight: Optional[float] = None
    front_w: Optional[float] = None  # largura de frente (compartimento: fração da largura da bin pai)
    cost: Optional[float] = None  # custo de uma bin (R$); None = não informado (conta como 0)
    open_top: bool = False  # aberta em cima: a carga pode passar da borda
    over_cm: Optional[float] = None  # máximo acima da borda (cm); None = para na borda (palete fechado: até o vão)
    unit_h: Optional[float] = None  # altura útil para as unidades neste nível (bin aberta); None = a da bin
    store_as: str = "units"  # o que a bin guarda: units | cases | both | pallet (unitização)
    # medidas EXTERNAS (cm): o espaço na prateleira; None = a interna (h, w, l são as internas, para o conteúdo)
    ext_h: Optional[float] = None
    ext_w: Optional[float] = None
    ext_l: Optional[float] = None

    @property
    def oh(self) -> Optional[float]:
        """Altura externa (a bin por fora)."""
        return self.ext_h if self.ext_h is not None else self.h

    @property
    def ow(self) -> Optional[float]:
        """Largura externa, ao longo da frente do nível."""
        return self.ext_w if self.ext_w is not None else self.w

    @property
    def ol(self) -> Optional[float]:
        """Comprimento externo, da frente para o fundo do nível."""
        return self.ext_l if self.ext_l is not None else self.l

    @property
    def need_h(self) -> Optional[float]:
        """Altura que a bin ocupa no nível: a externa + o que a carga sobe acima da borda (bin aberta em cima)."""
        if self.oh is None:
            return None
        return self.oh + max(0.0, (self.uh or 0.0) - (self.h or 0.0))

    @property
    def uh(self) -> Optional[float]:
        """Altura útil para as unidades: a da bin ou, aberta em cima, até onde a carga pode subir no nível."""
        return self.unit_h if self.unit_h is not None else self.h

    @property
    def unit_volume_cm3(self) -> Optional[float]:
        """Volume útil para as unidades (com a carga acima da borda, a altura útil no lugar da altura da bin)."""
        v = self.volume_cm3
        if v is None or self.unit_h is None or not self.h:
            return v
        return v * self.unit_h / self.h

    @property
    def fw(self) -> Optional[float]:
        """Largura que o tipo ocupa na frente do nível (rateada para compartimentos)."""
        return self.front_w if self.front_w is not None else self.ow

    @property
    def has_dims(self) -> bool:
        return all(v is not None and v > 0 for v in (self.h, self.w, self.l))

    @property
    def volume_cm3(self) -> Optional[float]:
        if self.volume_l is not None:
            return self.volume_l * 1000.0
        return self.h * self.w * self.l if self.has_dims else None


@dataclass
class AddressIn:
    id: int
    address: str
    current: dict[int, int]  # bin_type_id -> qtd
    items: list[ProductUnit]
    linked_without_stock: bool = False  # produto com endereço padrão aqui, sem saldo
    own_level: Optional[object] = None  # chave do nível físico do próprio endereço
    current_placement: dict = field(default_factory=dict)  # nível -> {tipo: qtd} (bins atuais por nível)
    bay_levels: list = field(default_factory=list)  # todos os níveis da estante (ordem natural)
    notes: list = field(default_factory=list)  # observações da carga (ex.: SKU sem max level -> usou saldo)
    over: list = field(default_factory=list)  # (sku, saldo, considerado): a condição considera menos que o saldo
    vao: Optional[float] = None  # vão do nível do endereço (cm): até onde a carga das bins abertas em cima pode subir


@dataclass
class LevelSlot:
    """Nível físico com capacidade (None = sem capacidade cadastrada: não limita)."""
    id: object
    label: str
    caps: Optional[dict[int, int]] = None
    height: Optional[float] = None  # vão do nível (cm): bin mais alta faz a estrutura subir
    derived: set = field(default_factory=set)  # tipos com capacidade estimada pela largura do nível
    blocked: set = field(default_factory=set)  # tipos que não cabem no nível (medidas da estrutura ou vão)


class _ForkUsage:
    """Uso dos níveis de uma cópia (LevelLedger.fork): lê do livro de origem e copia o nível na 1ª alteração."""

    __slots__ = ("base", "own")

    def __init__(self, base):
        self.base, self.own = base, {}

    def get(self, k, default=None):
        if k in self.own:
            return self.own[k]
        return self.base.get(k, default)

    def setdefault(self, k, default=None):
        if k not in self.own:
            v = self.base.get(k)
            self.own[k] = dict(v) if v is not None else (default if default is not None else {})
        return self.own[k]

    def __getitem__(self, k):
        v = self.get(k)
        if v is None:
            raise KeyError(k)
        return v

    def __contains__(self, k):
        return k in self.own or k in self.base

    def keys(self):
        return set(self.base.keys()) | set(self.own)

    def items(self):
        return [(k, self.get(k)) for k in self.keys()]

    def values(self):
        return [self.get(k) for k in self.keys()]


class LevelLedger:
    """Uso corrente de cada nível (todas as bins de todos os endereços), atualizado à medida
    que as sugestões são decididas — assim dois endereços não disputam o mesmo espaço livre."""

    def __init__(self, slots: dict, usage: dict):
        self.slots = slots  # id -> LevelSlot
        self.usage = {k: dict(v) for k, v in usage.items()}  # id -> {tipo: qtd}

    def free(self, slot_id, exclude: Optional[dict[int, int]] = None) -> Optional[float]:
        slot = self.slots.get(slot_id)
        if slot is None or not slot.caps:
            return None
        used = dict(self.usage.get(slot_id, {}))
        for t, n in (exclude or {}).items():
            used[t] = used.get(t, 0) - n
        frac = sum(n / slot.caps[t] for t, n in used.items() if n > 0 and slot.caps.get(t))
        return max(0.0, 1.0 - frac)

    def over(self, slot_id) -> bool:
        f = self.free(slot_id)
        if f is None:
            return False
        slot = self.slots[slot_id]
        used = self.usage.get(slot_id, {})
        return sum(n / slot.caps[t] for t, n in used.items() if n > 0 and slot.caps.get(t)) > 1.0 + EPS

    def fork(self) -> "LevelLedger":
        """Cópia barata para simular um endereço: os níveis são compartilhados (não mudam) e o uso é copiado só nos
        níveis que a cópia altera. O livro de origem NÃO pode mudar enquanto a cópia é usada (para isso, deepcopy)."""
        new = LevelLedger.__new__(LevelLedger)
        new.slots = self.slots
        new.usage = _ForkUsage(self.usage)
        return new

    def commit(self, old: dict, new: dict) -> None:
        for sid, cfg in old.items():
            u = self.usage.setdefault(sid, {})
            for t, n in cfg.items():
                u[t] = u.get(t, 0) - n
        for sid, cfg in new.items():
            u = self.usage.setdefault(sid, {})
            for t, n in cfg.items():
                u[t] = u.get(t, 0) + n


BASES = {
    "stock": N_("Saldo atual"),
    "min": N_("Nível mínimo (min level)"),
    "max": N_("Nível máximo (max level)"),
}


@dataclass
class Params:
    objective: str = "min_volume"
    allowed_types: Optional[set[int]] = None  # None = todos
    fill_limit: float = 0.85  # taxa máxima de enchimento por volume (0–1)
    growth: float = 0.0  # margem sobre o saldo (0.2 = +20%)
    use_geometry: bool = True
    rotation: str = "upright"  # "upright" (altura fixa) | "any" (6 orientações)
    combine: bool = True  # orientações combinadas no encaixe; False = padrão (grade simples, uma orientação)
    # o volume cadastrado da bin também limita, mesmo com o encaixe calculado pelas medidas. False (conteúdo físico das
    # bins): com medidas, vale o encaixe (o que cabe de fato); o volume só limita bins sem medidas
    volume_cap: bool = True
    enforce_weight: bool = True
    mix_skus: bool = False  # vários SKUs na mesma bin
    single_type: bool = False  # um único tipo de bin por endereço
    max_bins: Optional[int] = None
    keep_space: bool = False  # não exceder largura/altura atuais do endereço
    max_width_cm: Optional[float] = None
    max_height_cm: Optional[float] = None
    clear_empty: bool = False  # endereços sem saldo e sem produto: sugerir remover as bins
    respect_levels: bool = True  # bins precisam caber na capacidade dos níveis (sempre ligado na tela)
    allow_other_levels: bool = False  # pode sugerir usar outros níveis da estante com espaço livre
    mixed_level_types: bool = True  # permite tipos de bin diferentes no mesmo nível
    basis: str = "stock"  # quantidade considerada: "stock" (saldo atual) | "min" (min level) | "max" (max level)
    rule: Optional[object] = None  # condição por SKU sobre a base (services/qty_rule.QtyRule)
    # True ("bins existentes"): o total de bins de cada tipo no plano não passa do que existe hoje no escopo
    # (as bins só trocam de endereço); False ("recurso infinito"): pode sugerir bins que não existem no escopo
    limit_inventory: bool = False
    # motor: "heuristic" (o atual) | "or" (pesquisa operacional, OR-Tools CP-SAT) e o tempo limite (s) do solver
    engine: str = "heuristic"
    time_limit: Optional[float] = 15.0  # None = sem limite (solução do solver a qualquer custo)
    tolerance: float = 0.0  # motor exato: fração que cada critério pode piorar para melhorar os seguintes (0 = nada)
    # ordem de prioridade dos critérios ("bins", "volume", "width", "changes"); None = padrão do motor
    priority: Optional[list] = None
    # foco nos SKUs filtrados (bins existentes): de onde vêm as bins além das dos próprios endereços —
    # "free" = só de endereços sem saldo; "any" = também de endereços com saldo de outros itens, que são
    # rearranjados ("relocate") ou ficam com os itens fora de bin ("leave")
    bin_source: str = "free"
    orphans: str = "relocate"
    extra_inventory: Optional[dict] = None  # interno: bins de outros endereços disponíveis ao plano {tipo: qtd}
    # bins existentes: compartimento -> (bin pai, compartimentos por pai) dos compartimentos com "permitir fracionar a
    # bin pai" — uma bin pai sobrando no escopo pode virar compartimentos (coloca-se a divisória)
    splits: Optional[dict] = None
    # unitização da rodada: "branch" (conforme a filial) | "off" | "cases" — só restringe a da filial
    unitization: str = "branch"
    fractions: Optional[set] = None  # tipos que são compartimento de outra bin: no máximo um por endereço (services/bin_repeats)

    def validate(self) -> None:
        if self.objective not in OBJECTIVES:
            raise ValueError(_("Objetivo inválido."))
        if not (0.05 <= self.fill_limit <= 1.0):
            raise ValueError(_("Taxa máxima de enchimento deve estar entre 5% e 100%."))
        if self.growth < 0 or self.growth > 10:
            raise ValueError(_("Margem de crescimento deve estar entre 0% e 1000%."))
        if self.rotation not in ("upright", "any"):
            raise ValueError(_("Rotação inválida."))
        if self.basis not in BASES:
            raise ValueError(_("Base de cálculo inválida."))
        if self.max_bins is not None and self.max_bins < 1:
            raise ValueError(_("Máximo de bins por endereço deve ser ao menos 1."))
        if self.engine not in ("heuristic", "or"):
            raise ValueError(_("Motor inválido."))
        if self.time_limit is not None and not (1 <= self.time_limit <= 3600):  # None = sem limite
            raise ValueError(_("Tempo limite deve estar entre 1 e 3600 segundos (ou sem limite)."))


# --------------------------------------------------------------------------- #
# Saídas
# --------------------------------------------------------------------------- #
@dataclass
class Metrics:
    bins: int = 0
    volume_l: float = 0.0
    width_cm: float = 0.0
    height_cm: float = 0.0
    cost: float = 0.0  # R$ (tipos sem custo contam 0)
    unknown_dims: bool = False


@dataclass
class AddressResult:
    id: int
    address: str
    status: str
    current: dict[int, int]
    current_metrics: Metrics
    suggested: Optional[dict[int, int]] = None
    suggested_metrics: Optional[Metrics] = None
    used_volume_l: float = 0.0
    fill_now: Optional[float] = None  # %
    fill_after: Optional[float] = None  # %
    current_fits: Optional[bool] = None
    notes: list[str] = field(default_factory=list)
    placement: Optional[dict] = None  # nível -> {tipo: qtd} da sugestão
    own_level: Optional[object] = None
    current_placement: dict = field(default_factory=dict)
    removed_bins: Optional[list] = None  # doador "órfão": bins cedidas [(tipo, nº)] (o conteúdo fica fora de bin)

    @property
    def status_label(self) -> str:
        return STATUS_LABELS.get(self.status, self.status)

    @property
    def applicable(self) -> bool:
        return self.status in APPLICABLE and self.suggested is not None

    @property
    def bins_delta(self) -> int:
        return (self.suggested_metrics.bins - self.current_metrics.bins) if self.suggested_metrics else 0

    @property
    def volume_delta(self) -> float:
        return (self.suggested_metrics.volume_l - self.current_metrics.volume_l) if self.suggested_metrics else 0.0

    @property
    def width_delta(self) -> float:
        return (self.suggested_metrics.width_cm - self.current_metrics.width_cm) if self.suggested_metrics else 0.0


@dataclass
class Summary:
    addresses: int = 0
    by_status: dict[str, int] = field(default_factory=dict)
    bins_before: int = 0
    bins_after: int = 0
    volume_before: float = 0.0
    volume_after: float = 0.0
    width_before: float = 0.0
    width_after: float = 0.0
    used_volume: float = 0.0
    solver: Optional[dict] = None  # pesquisa operacional: status, tempo, valores por critério
    orphans: list = field(default_factory=list)  # (sku, endereço, bin, qtd) que ficam fora de bin
    donors: Optional[dict] = None  # foco: endereços doadores {"free": n, "stocked": n, "uncovered": {tipo: n}}
    splits: list = field(default_factory=list)  # bins pai fracionadas: [{"parent", "child", "parents", "made", "spare"}]
    over: list = field(default_factory=list)  # (sku, saldo, considerado): saldo acima do que a condição considera

    @property
    def fill_before(self) -> Optional[float]:
        return self.used_volume / self.volume_before * 100 if self.volume_before else None

    @property
    def fill_after(self) -> Optional[float]:
        return self.used_volume / self.volume_after * 100 if self.volume_after else None


# --------------------------------------------------------------------------- #
# Capacidade
# --------------------------------------------------------------------------- #
def _orientations(p: ProductUnit, rotation: str) -> list[tuple[float, float, float]]:
    if rotation == "any":
        return list(set(itertools.permutations((p.h, p.w, p.l))))
    return list({(p.h, p.w, p.l), (p.h, p.l, p.w)})  # altura sempre na vertical


def open_height(b: BinSpec, vao: Optional[float]) -> Optional[float]:
    """Altura útil de uma bin aberta em cima num nível de vão `vao` (cm): a altura da bin + o que sobe acima da borda,
    até o máximo acima da borda do tipo e até o vão do nível (o topo da carga chega, no máximo, ao nível de cima; sem
    folga escondida); sem o vão, vale só o máximo. Sem o máximo do tipo,
    a carga para na borda — menos no palete fechado (guarda "palete"), que sobe até o vão. None = não passa da borda."""
    if not b.open_top or not b.has_dims:
        return None
    room = max(0.0, vao - b.oh) if vao is not None else None  # do topo da bin (por fora) até o nível de cima
    if b.over_cm:
        extra = b.over_cm if room is None else min(b.over_cm, room)
    elif b.store_as == "pallet" and room is not None:
        extra = room
    else:
        return None
    return b.h + extra if extra > EPS else None


def at_vao(types: dict[int, BinSpec], vao: Optional[float]) -> dict[int, BinSpec]:
    """Os tipos de bin vistos num nível de vão `vao`: as bins abertas em cima ganham a altura útil desse nível."""
    out = {}
    for t, b in types.items():
        uh = open_height(b, vao)
        out[t] = replace(b, unit_h=uh) if uh is not None else b
    return out


def _grid(p: ProductUnit, b: BinSpec, rotation: str, combine: bool = True) -> int:
    """Unidades que cabem pela geometria, com orientações combinadas (sobras preenchidas com peças giradas, catavento
    na base e, com rotação "qualquer", camadas deitadas onde a altura sobra) — o mesmo cálculo do arranjo das
    unidades (services/unit_layout.py)."""
    from services.unit_layout import capacity as fit

    return fit(b.uh, b.w, b.l, (p.h, p.w, p.l), rotation, combine)


def unit_fits(p: ProductUnit, b: BinSpec, prm: Params) -> bool:
    if not (prm.use_geometry and p.has_dims and b.has_dims):
        return True
    return _grid(p, b, prm.rotation) >= 1


def _case_fits(pk, b: BinSpec) -> bool:
    """A caixa cabe na bin em alguma orientação (medidas ordenadas); bin sem medidas = cabe."""
    bd = [v for v in (b.uh, b.w, b.l) if v]
    if len(bd) < 3:
        return True
    return all(c <= d + EPS for c, d in zip(sorted((pk.h, pk.w, pk.l)), sorted(bd)))


@dataclass
class Choice:
    """Como o SKU fica na bin: how = "units" (soltas), "cases" (embalagens inteiras), "pallet" (palete fechado) ou
    "none" (não pode ficar); a embalagem usada e, no palete, a paletização (None = calculada pelo arranjo)."""
    how: str
    pack: Optional[Pack] = None
    layer: Optional[int] = None
    layers: Optional[int] = None


def _base_fits(pk: Pack, b: BinSpec) -> bool:
    """A embalagem (em pé) cabe na base do palete."""
    if not (b.w and b.l):
        return True
    return min(pk.w, pk.l) <= min(b.w, b.l) + EPS and max(pk.w, pk.l) <= max(b.w, b.l) + EPS


def _pallet_units(pk: Pack, b: BinSpec, layer: int, layers: int) -> int:
    uh = b.uh
    if uh:
        layers = min(layers, int(math.floor(uh / pk.h + EPS)))
    return layer * max(0, layers) * pk.qty


def choose(p: ProductUnit, b: BinSpec) -> Choice:
    """Escolhe a embalagem do SKU na bin: a padrão primeiro; as outras (só com embalagens diferentes por bin) onde a
    padrão não serve. No palete fechado, entre as paletizações cadastradas para aquele palete, a que mais guarda;
    sem paletização para o palete, calculada pelo arranjo das caixas."""
    packs = [pk for pk in ((p.pack,) + tuple(p.alts)) if pk is not None and pk.ok]
    pref = p.pack.pref if p.pack is not None else "auto"
    mode = getattr(b, "store_as", "units") or "units"
    if packs and pref == "units":  # "sempre em unidades soltas": abre a embalagem em qualquer bin (palete inclusive)
        return Choice("units")
    if mode == "pallet":
        for pk in packs:
            if pk.no_pallet or not _base_fits(pk, b):
                continue
            cfgs = [c for c in pk.pallets.get(b.id, []) if c[0] and c[1]]
            if not cfgs and pk.layer and pk.layers and not pk.pallets:
                cfgs = [(pk.layer, pk.layers)]
            if cfgs:
                layer, layers = max(cfgs, key=lambda c: _pallet_units(pk, b, *c))
                return Choice("pallet", pk, layer, layers)
            return Choice("pallet", pk)
        return Choice("units")
    if mode in ("cases", "both"):
        if mode == "both" and pref == "units":
            return Choice("units")
        fit = [pk for pk in packs if _case_fits(pk, b)]
        if fit:
            return Choice("cases", fit[0])
        if mode == "cases" and packs:  # bin só de caixas e nenhuma embalagem cabe: não guarda
            return Choice("cases", packs[0])
        if packs and pref == "cases":  # "sempre na caixa" e a caixa não cabe: o SKU não vai para esta bin
            return Choice("none")
        return Choice("units")  # "ambos": a caixa que não cabe fica solta
    return Choice("none") if (packs and pref == "cases") else Choice("units")


def handling(p: ProductUnit, b: BinSpec) -> str:
    """Como o SKU fica na bin: "units", "cases", "pallet" ou "none" (ver `choose`)."""
    return choose(p, b).how


def case_unit(p: ProductUnit, pk: Optional[Pack] = None) -> ProductUnit:
    """A embalagem do produto como uma "unidade" (medidas e peso da embalagem cheia)."""
    pk = pk or p.pack
    wt = pk.weight if pk.weight else ((p.weight or 0.0) * pk.qty or None)
    return ProductUnit(p.sku, 0, pk.h, pk.w, pk.l, wt)


def capacity(p: ProductUnit, b: BinSpec, prm: Params) -> int:
    """Unidades (ou partes da unidade, `p.parts`) de um SKU que cabem em UMA bin do tipo: só unidades inteiras contam."""
    return _capacity(p, b, prm) * p.parts


def _capacity(p: ProductUnit, b: BinSpec, prm: Params) -> int:
    """Unidades de um SKU que cabem em UMA bin do tipo (modo um SKU por bin). 0 = não cabe.
    Unitização: na bin que guarda caixas, contam embalagens inteiras (× unidades por embalagem); no palete fechado,
    caixas por camada × as camadas que cabem na altura (e no peso) — sem paletização, o arranjo das caixas."""
    ch = choose(p, b)
    if ch.how == "none":
        return 0
    if ch.how == "units":
        return _cap_units(p, b, prm)
    pk = ch.pack
    cu = case_unit(p, pk)
    if ch.how == "pallet" and ch.layer and ch.layers:
        n = _pallet_units(pk, b, ch.layer, ch.layers) // pk.qty
        if prm.enforce_weight and cu.weight and b.max_weight:
            n = min(n, int(math.floor(b.max_weight / cu.weight + EPS)))
        return max(0, n) * pk.qty
    n = _cap_units(cu, b, prm)
    if not mixes(p, b):
        return n * pk.qty
    plan = _mix(p, b, prm, pk)
    if plan is not None:  # a divisão da bin entre caixas e peças soltas que guarda mais peças
        n = min(n, plan[0])
    return n * pk.qty + loose_units(p, b, prm, pk, n, plan)


def _mix(p: ProductUnit, b: BinSpec, prm: Params, pk: Pack):
    """O arranjo misto da bin (services/unit_layout.mix_plan), quando a conta usa a geometria."""
    from services.unit_layout import mix_plan

    if not (prm.use_geometry and b.has_dims):
        return None
    return mix_plan(b.uh, b.w, b.l, (pk.h, pk.w, pk.l), (p.h, p.w, p.l), pk.qty, prm.rotation,
                    getattr(prm, "combine", True))


def mixes(p: ProductUnit, b: BinSpec) -> bool:
    """Bin "unidades ou caixas" com o SKU em "Automático": caixas inteiras e, no espaço que sobra, peças soltas."""
    return ((getattr(b, "store_as", "units") or "units") == "both" and p.pack is not None
            and (p.pack.pref or "auto") == "auto" and p.has_dims)


def loose_units(p: ProductUnit, b: BinSpec, prm: Params, pk: Pack, cases: int, plan=None) -> int:
    """Peças soltas no espaço que sobra com `cases` caixas inteiras: o encaixe nas sobras do arranjo misto (`plan`,
    de `_mix`; sem ele, as sobras do arranjo com o máximo de caixas), limitado pelo volume (enchimento máximo) e pelo
    peso máximo que restam."""
    from services.unit_layout import loose_capacity

    if not (prm.use_geometry and b.has_dims):
        return 0
    if plan is not None:
        limits = [plan[1]]
    else:
        limits = [loose_capacity(b.uh, b.w, b.l, (pk.h, pk.w, pk.l), (p.h, p.w, p.l), prm.rotation,
                                 getattr(prm, "combine", True))]
    cu = case_unit(p, pk)
    bv, uv = b.unit_volume_cm3, p.volume_cm3
    if bv is not None and uv and getattr(prm, "volume_cap", True):
        limits.append(math.floor((bv * prm.fill_limit - cases * (cu.volume_cm3 or 0.0)) / uv + EPS))
    if prm.enforce_weight and p.weight and b.max_weight:
        limits.append(math.floor((b.max_weight - cases * (cu.weight or 0.0)) / p.weight + EPS))
    return max(0, min(limits))


def _cap_units(p: ProductUnit, b: BinSpec, prm: Params) -> int:
    uv = p.volume_cm3
    if uv is None:
        return 0
    limits = []
    geo = prm.use_geometry and b.has_dims
    if geo:
        limits.append(_grid(p, b, prm.rotation, getattr(prm, "combine", True)))
    bv = b.unit_volume_cm3
    if bv is not None and (getattr(prm, "volume_cap", True) or not geo):
        limits.append(math.floor(bv * prm.fill_limit / uv + EPS))
    if not limits:
        return 0  # tipo sem dimensões nem volume: não dá para calcular
    if prm.enforce_weight and p.weight and b.max_weight:
        limits.append(math.floor(b.max_weight / p.weight + EPS))
    return max(0, min(limits))


# --------------------------------------------------------------------------- #
# Métricas, restrições e objetivo
# --------------------------------------------------------------------------- #
def metrics(cfg: dict[int, int], types: dict[int, BinSpec]) -> Metrics:
    m = Metrics()
    for tid, n in cfg.items():
        if n <= 0:
            continue
        t = types.get(tid)
        m.bins += n
        if t is None:
            m.unknown_dims = True
            continue
        m.cost += (t.cost or 0.0) * n
        if t.unit_volume_cm3 is not None:  # bin aberta em cima: o espaço da carga (altura útil)
            m.volume_l += t.unit_volume_cm3 / 1000.0 * n
        if t.fw is not None and t.h is not None:
            m.width_cm += t.fw * n
            m.height_cm = max(m.height_cm, t.oh)
        else:
            m.unknown_dims = True
    return m


CRITERIA = {"bins": N_("Menos bins"), "volume": N_("Menos volume de bins"), "width": N_("Menor largura de frente"),
            "changes": N_("Mínimo de mudanças / movimentações"), "cost": N_("Menor custo de bins")}
OBJ_CRITERION = {"min_bins": "bins", "min_volume": "volume", "min_width": "width", "min_changes": "changes",
                 "min_moves": "changes", "min_loose": "changes", "min_cost": "cost"}


def canonical_objective(objective: str) -> str:
    """"Maior ocupação" é o mesmo cálculo de "menos volume de bins": as unidades guardadas são as mesmas, então
    ocupação = volume das unidades ÷ volume das bins sobe exatamente quando o volume das bins cai. O nome existe para
    quem pensa em ocupação; o motor usa o menor volume."""
    return "min_volume" if objective == "max_fill" else objective


def priority_list(objective: str, custom: Optional[list] = None) -> list[str]:
    """Ordem completa dos critérios: o do objetivo primeiro; depois a ordem escolhida pelo usuário (ou o padrão:
    mínimo de mudanças e os demais na ordem bins, volume, largura)."""
    first = OBJ_CRITERION.get(objective, "volume")
    rest = [c for c in (custom or []) if c in CRITERIA and c != first]
    default = ["changes", "bins", "volume", "width", "cost"]
    out = [first] + rest
    return out + [c for c in default if c not in out]


def prio_key(m: Metrics, prio: list, changes: int = 0) -> tuple:
    r = lambda v: round(v, 4)  # noqa: E731
    val = {"bins": m.bins, "volume": r(m.volume_l), "width": r(m.width_cm), "changes": changes, "cost": r(m.cost)}
    return tuple(val[c] for c in prio)


def objective_key(m: Metrics, objective: str, changes: int = 0) -> tuple:
    r = lambda v: round(v, 4)  # noqa: E731
    if objective == "min_bins":
        return (m.bins, r(m.volume_l), r(m.width_cm), changes)
    if objective == "min_width":
        return (r(m.width_cm), m.bins, r(m.volume_l), changes)
    if objective == "min_cost":
        return (r(m.cost), r(m.volume_l), m.bins, r(m.width_cm), changes)
    return (r(m.volume_l), m.bins, r(m.width_cm), changes)  # min_volume (e base do min_changes)


def changes_between(a: dict[int, int], b: dict[int, int]) -> int:
    return sum(abs(a.get(k, 0) - b.get(k, 0)) for k in set(a) | set(b))


def _space_limits(current_m: Metrics, prm: Params) -> tuple[float, float, list[str]]:
    notes = []
    max_w, max_h = math.inf, math.inf
    if prm.keep_space:
        if current_m.bins and not current_m.unknown_dims and current_m.width_cm > 0:
            max_w, max_h = current_m.width_cm, current_m.height_cm
        else:
            notes.append(_("Espaço atual desconhecido (sem bins dimensionadas): restrição de espaço ignorada."))
    if prm.max_width_cm:
        max_w = min(max_w, prm.max_width_cm)
    if prm.max_height_cm:
        max_h = min(max_h, prm.max_height_cm)
    return max_w, max_h, notes


def violations(cfg: dict[int, int], m: Metrics, prm: Params, max_w: float, max_h: float) -> list[str]:
    v = []
    if prm.allowed_types is not None and any(t not in prm.allowed_types for t, n in cfg.items() if n > 0):
        v.append(_("usa tipo de bin não permitido"))
    if prm.single_type and len([1 for n in cfg.values() if n > 0]) > 1:
        v.append(_("mais de um tipo de bin"))
    if prm.max_bins is not None and m.bins > prm.max_bins:
        v.append(f"mais de {prm.max_bins} bin(s)")
    if compartments(cfg, prm.fractions) > 1:
        v.append(_("mais de um compartimento no endereço"))
    if max_w < math.inf or max_h < math.inf:
        if m.unknown_dims:
            v.append(_("tipo de bin sem dimensões (não dá para checar o espaço)"))
        else:
            if m.width_cm > max_w + 0.01:
                v.append(_("largura {a} cm > {b} cm", a=fmt_num(round(m.width_cm, 2)), b=fmt_num(round(max_w, 2))))
            if m.height_cm > max_h + 0.01:
                v.append(_("altura {a} cm > {b} cm", a=fmt_num(round(m.height_cm, 2)), b=fmt_num(round(max_h, 2))))
    return v


# --------------------------------------------------------------------------- #
# Geração de candidatos
# --------------------------------------------------------------------------- #
def _units(qty: float, growth: float) -> int:
    return max(0, math.ceil(qty * (1.0 + growth) - EPS))


def _merge(cfgs: Iterable[dict[int, int]]) -> dict[int, int]:
    out: dict[int, int] = {}
    for c in cfgs:
        for k, n in c.items():
            if n > 0:
                out[k] = out.get(k, 0) + n
    return out


def _key(cfg: dict[int, int]) -> tuple:
    return tuple(sorted((k, n) for k, n in cfg.items() if n > 0))


def _sku_options(units: int, caps: dict[int, int], types: dict[int, BinSpec], prm: Params) -> list[dict[int, int]]:
    opts: dict[tuple, dict[int, int]] = {}
    usable = [t for t, c in caps.items() if c > 0]
    for t in usable:
        cfg = {t: math.ceil(units / caps[t])}
        opts[_key(cfg)] = cfg
    if not prm.single_type:
        for t1, t2 in itertools.permutations(usable, 2):
            n1max = math.ceil(units / caps[t1])
            for n1 in range(max(1, n1max - PAIR_SPAN), n1max):
                rest = units - n1 * caps[t1]
                if rest <= 0:
                    continue
                cfg = {t1: n1, t2: math.ceil(rest / caps[t2])}
                opts[_key(cfg)] = cfg
    one = {k: c for k, c in opts.items() if compartments(c, prm.fractions) <= 1}  # um compartimento por endereço
    opts = one or opts  # sem nenhuma, as violações dizem o motivo
    ranked = sorted(opts.values(), key=lambda c: objective_key(metrics(c, types), prm.objective))
    keep = ranked[:OPTIONS_PER_SKU]
    # garante diversidade: melhor de cada métrica (ajuda quando há restrição de espaço / nº de bins)
    for obj in ("min_bins", "min_volume", "min_width", "min_cost"):
        best = min(opts.values(), key=lambda c: objective_key(metrics(c, types), obj))
        if best not in keep:
            keep.append(best)
    whole = [c for c in ranked if not compartments(c, prm.fractions)] if prm.fractions else []
    if whole and whole[0] not in keep:  # para o compartimento do endereço poder ficar com outro SKU
        keep.append(whole[0])
    return keep


def _fill_count(items: list[tuple[ProductUnit, int]], sequence, prm: Params) -> Optional[dict[int, int]]:
    """Preenche bins em sequência com unidades de vários SKUs (volume × taxa e peso).
    `sequence(k)` devolve o BinSpec da k-ésima bin (ou None = acabou). Retorna contagem por tipo."""
    order = sorted(items, key=lambda it: -(it[0].volume_cm3 or 0))
    counts: dict[int, int] = {}
    k = 0
    cur: Optional[BinSpec] = None
    rem_v = rem_w = 0.0
    for p, u in order:
        uv = p.volume_cm3
        uw = p.weight if (prm.enforce_weight and p.weight) else 0.0
        while u > 0:
            fits_cur = cur is not None and uv <= rem_v + EPS and (not uw or not cur.max_weight or uw <= rem_w + EPS)
            if not fits_cur:
                cur = sequence(k)
                k += 1
                if cur is None:
                    return None
                if not unit_fits(p, cur, prm):
                    return None
                rem_v = (cur.unit_volume_cm3 or 0) * prm.fill_limit
                rem_w = cur.max_weight or math.inf
                counts[cur.id] = counts.get(cur.id, 0) + 1
                if uv > rem_v + EPS or (uw and cur.max_weight and uw > rem_w + EPS):
                    return None  # unidade maior que a bin inteira
            by_v = math.floor(rem_v / uv + EPS)
            by_w = math.floor(rem_w / uw + EPS) if (uw and cur.max_weight) else u
            n = min(u, by_v, by_w)
            u -= n
            rem_v -= n * uv
            if uw and cur.max_weight:
                rem_w -= n * uw
            if n == 0:
                cur = None  # força nova bin
    return counts


def _mixed_candidates(items, types: dict[int, BinSpec], prm: Params) -> list[dict[int, int]]:
    usable = [t for t in types.values()
              if t.volume_cm3 and all(unit_fits(p, t, prm) for p, _x in items)]
    out: dict[tuple, dict[int, int]] = {}
    for t in usable:
        c = _fill_count(items, lambda k, t=t: t, prm)
        if c:
            out[_key(c)] = c
    if not prm.single_type:
        for t1, t2 in itertools.permutations(usable, 2):
            full = _fill_count(items, lambda k, t=t1: t, prm)
            if not full:
                continue
            n1max = full.get(t1.id, 0)
            for n1 in range(max(1, n1max - 6), n1max):
                c = _fill_count(items, lambda k, n1=n1, a=t1, b=t2: a if k < n1 else b, prm)
                if c:
                    out[_key(c)] = c
    return list(out.values())


def _current_fits(items, current: dict[int, int], types: dict[int, BinSpec], prm: Params) -> Optional[bool]:
    """As bins atuais comportam o saldo (com a margem)? None = não dá para saber."""
    if not current:
        return False
    if any(types.get(t) is None or types[t].volume_cm3 is None for t in current):
        return None
    if prm.mix_skus:
        pool = sorted((types[t] for t, n in current.items() for _x in range(n)), key=lambda b: -(b.volume_cm3 or 0))
        return _fill_count(items, lambda k: pool[k] if k < len(pool) else None, prm) is not None
    pool = dict(current)
    for p, u in sorted(items, key=lambda it: -(it[0].volume_cm3 or 0) * it[1]):
        while u > 0:
            best_t, best_c = None, 0
            for t, n in pool.items():
                if n > 0:
                    c = capacity(p, types[t], prm)
                    if c > best_c:
                        best_t, best_c = t, c
            if best_t is None:
                return False
            pool[best_t] -= 1
            u -= best_c
    return True


# --------------------------------------------------------------------------- #
# Níveis: alocação gulosa das bins (mesma regra de level_service.place)
# --------------------------------------------------------------------------- #
def place_in_levels(cfg: dict[int, int], slots: list[tuple], heights: Optional[dict[int, float]] = None):
    """Distribui as bins pelos níveis em ordem de preferência.
    slots = [(id, capacidade{tipo:max}|None, fração livre|None, vão_cm|None, tipos que não cabem)]."""
    heights = heights or {}
    remaining = {t: n for t, n in cfg.items() if n > 0}
    alloc: dict[object, dict[int, int]] = {}
    for slot in slots:
        sid, caps, free = slot[0], slot[1], slot[2]
        max_h = slot[3] if len(slot) > 3 else None
        if not remaining:
            break
        blocked = slot[4] if len(slot) > 4 else ()
        fits_h = lambda t: t not in blocked and (  # noqa: E731
            max_h is None or heights.get(t) is None or heights[t] <= max_h + EPS)
        if not caps or free is None:
            dst = None
            for t, n in list(remaining.items()):
                if fits_h(t):
                    dst = alloc.setdefault(sid, {})
                    dst[t] = dst.get(t, 0) + n
                    del remaining[t]
            continue
        for t in sorted(remaining, key=lambda t: -(1.0 / caps[t]) if caps.get(t) else 0):
            mx = caps.get(t)
            if not mx or not fits_h(t):
                continue
            k = min(remaining[t], math.floor(free * mx + EPS))
            if k > 0:
                dst = alloc.setdefault(sid, {})
                dst[t] = dst.get(t, 0) + k
                remaining[t] -= k
                free -= k / mx
        remaining = {t: n for t, n in remaining.items() if n > 0}
    return alloc, remaining


def _level_slots(a: AddressIn, ledger: Optional[LevelLedger], prm: Params):
    """Níveis disponíveis para o endereço, em ordem de preferência, com a fração livre
    (descontando as bins do próprio endereço, que serão substituídas)."""
    if not (prm.respect_levels and ledger and a.own_level is not None):
        return None
    order = [a.own_level] + [k for k in a.current_placement if k != a.own_level]
    if prm.allow_other_levels:
        order += [k for k in a.bay_levels if k not in order]
    out = []
    for sid in order:
        slot = ledger.slots.get(sid)
        caps = slot.caps if slot else None
        # o tipo que o endereço já tem no nível continua valendo ali (o vão cadastrado é que está menor que o real)
        blocked = slot.blocked - {t for t, n in a.current_placement.get(sid, {}).items() if n} if slot else set()
        out.append((sid, caps, ledger.free(sid, exclude=a.current_placement.get(sid)), slot.height if slot else None, blocked))
    return out


def _placement_key(pl: Optional[dict]) -> tuple:
    if not pl:
        return ()
    return tuple(sorted((str(sid), tuple(sorted((t, n) for t, n in cfg.items() if n))) for sid, cfg in pl.items()
                        if any(cfg.values())))


# --------------------------------------------------------------------------- #
# Otimização de um endereço
# --------------------------------------------------------------------------- #
def optimize_address(a: AddressIn, all_types: dict[int, BinSpec], prm: Params,
                     ledger: Optional[LevelLedger] = None, limits: Optional["StockLimit"] = None,
                     collect: Optional[dict] = None, force: Optional[tuple] = None) -> AddressResult:
    """`limits` = máximo de bins de cada tipo que este endereço pode ter (bins disponíveis no escopo).
    Pesquisa operacional: `collect` (dict) recebe as configurações candidatas que respeitam as restrições do próprio
    endereço (sem os níveis, que o modelo global trata) e a função retorna logo; `force` = (configuração, níveis)
    escolhida pelo modelo — o resultado (situação, observações) é montado como na heurística."""
    all_types = at_vao(all_types, a.vao)  # bins abertas em cima: a carga pode subir até o vão deste nível
    cur_m = metrics(a.current, all_types)
    res = AddressResult(a.id, a.address, "ok", dict(a.current), cur_m)
    res.own_level, res.current_placement = a.own_level, {k: dict(v) for k, v in a.current_placement.items()}
    types = {t: b for t, b in all_types.items() if prm.allowed_types is None or t in prm.allowed_types}
    res.notes.extend(a.notes)

    items = [(p, _units(p.qty, prm.growth)) for p in a.items if p.qty and p.qty > 0]
    items = [(p, u) for p, u in items if u > 0]
    used = sum((p.volume_cm3 or 0) * p.qty for p, _x in items) / 1000.0
    res.used_volume_l = used
    if cur_m.volume_l and items:
        res.fill_now = used / cur_m.volume_l * 100.0

    if not items:
        if prm.clear_empty and a.current and not a.linked_without_stock:
            res.status, res.suggested, res.suggested_metrics = "liberar", {}, Metrics()
            res.notes.append(_("Endereço sem saldo e sem produto atrelado."))
        else:
            res.status = "sem_saldo"
        return res

    missing = [p.sku for p, _x in items if not p.has_dims]
    if missing:
        res.status = "sem_dados"
        res.notes.append(_("SKU sem dimensões: ") + ", ".join(missing[:5]) + ("…" if len(missing) > 5 else ""))
        return res
    if not types:
        res.status = "inviavel"
        res.notes.append(_("Nenhum tipo de bin permitido."))
        return res

    slots = _level_slots(a, ledger, prm)
    heights = {t: b.h for t, b in all_types.items() if b.h is not None}

    def level_types(sid) -> set:
        """Tipos que OUTROS endereços usam no nível (no estado atual do plano)."""
        used = dict(ledger.usage.get(sid, {})) if ledger else {}
        for t, n in a.current_placement.get(sid, {}).items():
            used[t] = used.get(t, 0) - n
        return {t for t, n in used.items() if n > 0}

    if slots is not None and not slots[0][1]:
        res.notes.append(_("Nível sem capacidade cadastrada: não dá para garantir que as bins cabem "
                         "(cadastre em Capacidade dos níveis)."))
    if slots is not None and (slots[0][1] or slots[0][3] is not None):
        # O nível do endereço tem capacidade cadastrada: ela define o espaço (substitui "espaço atual")
        max_w, max_h, _x = _space_limits(cur_m, Params(keep_space=False, max_width_cm=prm.max_width_cm,
                                                      max_height_cm=prm.max_height_cm))
    else:
        max_w, max_h, space_notes = _space_limits(cur_m, prm)
        res.notes.extend(space_notes)

    # ---- candidatos ----
    candidates: list[dict[int, int]] = []
    if prm.mix_skus:
        candidates = _mixed_candidates(items, types, prm)
        if not candidates:
            res.status = "inviavel"
            res.notes.append(_("Algum SKU não cabe (geometria/peso) em nenhum tipo de bin permitido."))
            return res
    else:
        per_sku = []
        for p, u in items:
            caps = {t: capacity(p, b, prm) for t, b in types.items()}
            if not any(c > 0 for c in caps.values()):
                res.status = "inviavel"
                res.notes.append(_("SKU {sku} não cabe em nenhum tipo de bin permitido.", sku=p.sku))
                return res
            per_sku.append((p, u, caps))
        if prm.single_type:
            for t in types:
                if all(caps[t] > 0 for _x, _x, caps in per_sku):
                    candidates.append({t: sum(math.ceil(u / caps[t]) for _x, u, caps in per_sku)})
        else:
            options = [_sku_options(u, caps, types, prm) for _x, u, caps in per_sku]
            if prm.fractions and len(options) > 1:
                # o corte das opções abaixo pode deixar só as de compartimento: todos em bins inteiras, ou um SKU só no compartimento
                pick = lambda o, n: next((c for c in o if compartments(c, prm.fractions) == n), None)  # noqa: E731
                whole, part = [pick(o, 0) for o in options], [pick(o, 1) for o in options]
                for combo in [whole] + [whole[:i] + [c] + whole[i + 1:] for i, c in enumerate(part)]:
                    if all(c is not None for c in combo):
                        candidates.append(_merge(combo))
            k = max(1, int(MAX_COMBOS ** (1.0 / len(options))))
            options = [o[:k] for o in options]
            for combo in itertools.product(*options):
                candidates.append(_merge(combo))

    if collect is not None:
        collect["cands"] = []
        for c in candidates:
            m = metrics(c, all_types)
            if not violations(c, m, prm, max_w, max_h):
                collect["cands"].append((c, m))
        # a configuração atual também é opção válida quando comporta o saldo e respeita as restrições do endereço
        if a.current and _current_fits(items, a.current, all_types, prm) and not violations(a.current, cur_m, prm, max_w, max_h):
            if all(_key(c) != _key(a.current) for c, _x in collect["cands"]):
                collect["cands"].append((dict(a.current), cur_m))
        collect["slots"] = [sl[0] for sl in slots] if slots is not None else None
        collect["res"] = res
        return res
    if force is not None:
        candidates = [force[0]]

    # ---- filtra restrições e escolhe ----
    feasible = []
    reasons: dict[str, int] = {}
    for c in candidates:
        m = metrics(c, all_types)
        v = violations(c, m, prm, max_w, max_h)
        if not v and limits is not None and not limits.allows(c):
            v = ["faltam bins desse tipo no escopo (bins existentes)"]
        pl = None
        if force is not None:
            v, pl = [], force[1]
        elif not v and slots is not None:
            # O tipo que não cabe no nível não entra; só o que já está ali e é mais alto que o vão cadastrado faz o vão subir.
            pl, rest = place_in_levels(c, slots)
            if rest:
                v = [_("não cabe na capacidade do(s) nível(is)")]
            elif not prm.mixed_level_types and pl:
                for sid, cfg in pl.items():
                    placed = {t for t, n in cfg.items() if n > 0}
                    if len(placed | level_types(sid)) > 1:
                        v = [_("tipos de bin diferentes no mesmo nível")]
                        break
        if v:
            for r in v:
                reasons[r] = reasons.get(r, 0) + 1
        else:
            feasible.append((c, m, pl))

    res.current_fits = _current_fits(items, a.current, all_types, prm)
    cur_ok = not violations(a.current, cur_m, prm, max_w, max_h) if a.current else False
    if cur_ok and slots is not None:
        cur_over = [sid for sid in a.current_placement if ledger.over(sid)]
        if cur_over:
            cur_ok = False
            res.notes.append(_("Nível atual acima da capacidade."))

    if not feasible:
        res.status = "inviavel"
        top = sorted(reasons.items(), key=lambda kv: -kv[1])[:2]
        res.notes.append(_("Nenhuma combinação respeita as restrições") + (": " + "; ".join(r for r, _x in top) if top else "."))
        return res

    base_obj = "min_volume" if prm.objective == "min_changes" else prm.objective
    n_levels = lambda pl: len([1 for cfg in (pl or {}).values() if any(cfg.values())])  # noqa: E731
    if prm.priority:  # ordem de prioridade escolhida pelo usuário
        prio = priority_list(prm.objective, prm.priority)
        best_cfg, best_m, best_pl = min(
            feasible, key=lambda cm: prio_key(cm[1], prio, changes_between(cm[0], a.current)) + (n_levels(cm[2]),))
    else:
        best_cfg, best_m, best_pl = min(
            feasible, key=lambda cm: objective_key(cm[1], base_obj, changes_between(cm[0], a.current)) + (n_levels(cm[2]),))

    if prm.objective == "min_changes" and res.current_fits and cur_ok and force is None:
        best_cfg, best_m, best_pl = dict(a.current), cur_m, (res.current_placement if slots is not None else None)

    res.suggested, res.suggested_metrics, res.placement = best_cfg, best_m, best_pl
    if best_pl and ledger is not None:
        est = sorted({all_types[t].code for sid, cfg in best_pl.items() for t, n in cfg.items()
                      if n and ledger.slots.get(sid) and t in ledger.slots[sid].derived and t in all_types})
        if est:
            res.notes.append(_("Capacidade de ") + ", ".join(est) + _(" no nível estimada pela largura (não cadastrada)."))
    if best_pl:
        extra_lv = [str(k[4]) if isinstance(k, tuple) else str(k) for k, cfg in best_pl.items()
                    if k != a.own_level and any(cfg.values())]
        if extra_lv:
            res.notes.append(_("Usa nível(is) extra(s) da estante: ") + ", ".join(extra_lv) + ".")
    if ledger is not None:
        lifts = []
        for sid, cfg in (best_pl or ({a.own_level: best_cfg} if a.own_level is not None else {})).items():
            slot = ledger.slots.get(sid)
            top = max((heights.get(t) or 0 for t, n in cfg.items() if n), default=0)
            if slot and slot.height is not None and top > slot.height + EPS:
                lifts.append(f"{slot.label} {slot.height:g}→{top:g} cm".replace(".", seps()[0]))
        if lifts:
            res.notes.append(_("Estrutura sobe para acomodar a bin (vão): ") + ", ".join(lifts) + ".")
    res.fill_after = used / best_m.volume_l * 100.0 if best_m.volume_l else None
    same_place = slots is None or _placement_key(best_pl) == _placement_key(res.current_placement)

    if _key(best_cfg) == _key(a.current) and same_place:
        res.status = "ok"
    elif _key(best_cfg) == _key(a.current):
        res.status = "melhoria"
        res.notes.append(_("Mesmas bins, redistribuídas entre os níveis."))
    elif res.current_fits is False:
        res.status = "corrigir"
    elif force is None and res.current_fits and cur_ok and (
            prio_key(best_m, priority_list(prm.objective, prm.priority), changes_between(best_cfg, a.current))
            >= prio_key(cur_m, priority_list(prm.objective, prm.priority), 0) if prm.priority
            else objective_key(best_m, base_obj) >= objective_key(cur_m, base_obj)):
        res.status = "ok"  # atual já é tão bom quanto
        res.suggested, res.suggested_metrics, res.fill_after = dict(a.current), cur_m, res.fill_now
        res.placement = res.current_placement if slots is not None else None
    else:
        res.status = "melhoria"
        if not cur_ok and a.current:
            res.notes.append(_("Configuração atual viola as restrições escolhidas."))
    return res


def _after(r: AddressResult) -> dict[int, int]:
    return dict(r.suggested or {}) if (r.applicable and r.status != "ok") or r.status == "liberar" else dict(r.current or {})


class StockLimit(dict):
    """Máximo de bins que um endereço pode ter: {tipo: qtd} e, na família bin pai + compartimentos (services/bin_family),
    `fam` = {bin pai: (bins pai, compartimentos)} — a bin pai serve inteira ou dividida, mas uma vez só."""

    def __init__(self, limits: dict, fam: Optional[dict] = None):
        super().__init__(limits)
        self.fam = fam or {}
        for p, (units, kids) in self.fam.items():
            self[p] = units
            for t, k in kids:
                self[t] = units * k

    def allows(self, cfg: dict[int, int]) -> bool:
        from services.bin_family import parent_units

        return all(n <= self.get(t, 0) for t, n in cfg.items() if n) and all(
            parent_units([cfg], p, kids) <= units for p, (units, kids) in self.fam.items())


def inventory_budget(results: list, prm: Params) -> dict:
    """Bins de cada tipo disponíveis ao plano (bins existentes): as do escopo + as de outros endereços (foco)."""
    budget: dict[int, int] = dict(prm.extra_inventory or {})
    for r in results:
        for t, n in (r.current or {}).items():
            budget[t] = budget.get(t, 0) + n
    return budget


def split_report(results: list, prm: Params) -> list:
    """Bins pai a fracionar ou a juntar no plano final (família bin pai + compartimentos fracionáveis): ver
    services/bin_family.report."""
    if not (prm.limit_inventory and prm.splits):
        return []
    from services.bin_family import report

    return report([dict(r.current or {}) for r in results], [_after(r) for r in results], prm.splits)


def _limit_inventory(addresses: list[AddressIn], results: list[AddressResult], types: dict[int, BinSpec], prm: Params,
                     ledger: Optional[LevelLedger]) -> None:
    """Bins existentes: o plano só pode usar as bins que existem hoje no escopo (elas trocam de endereço).
    Se algum tipo passar do estoque, refaz os endereços que ganham bins desse tipo, limitando cada um ao que sobra:
    primeiro as correções (o saldo não cabe nas bins atuais), contando que as melhorias opcionais ainda não
    decididas abrem mão do que ganhariam; depois as melhorias, com o que restou."""
    budget = inventory_budget(results, prm)
    by_id = {a.id: a for a in addresses}
    done: set[int] = set()

    def used() -> dict[int, int]:
        u: dict[int, int] = {}
        for r in results:
            for t, n in _after(r).items():
                u[t] = u.get(t, 0) + n
        return u

    from services.bin_family import family_stock, family_types, parent_units, parents_of

    fam = parents_of(prm.splits)
    ftypes = family_types(prm.splits)
    fstock = family_stock([r.current or {} for r in results], prm.splits, prm.extra_inventory)

    def over_types() -> list:
        """Tipos que passam do estoque: por tipo, ou (família) em bins pai — fracionar e juntar são livres."""
        u = used()
        out = [t for t, n in u.items() if t not in ftypes and n > budget.get(t, 0)]
        afters = [_after(r) for r in results]
        for p, kids in fam.items():
            if parent_units(afters, p, kids) > fstock.get(p, 0):
                out += [p] + [t for t, _k in kids]
        return out

    def limits_for(i: int, give_up: bool) -> StockLimit:
        """O que sobra do estoque para o endereço `i`. `give_up`: as melhorias ainda não decididas abrem mão do ganho."""
        cfgs = []
        for j, o in enumerate(results):
            if j == i:
                continue
            oa = _after(o)
            if give_up and o.status == "melhoria" and o.id not in done:
                oa = {t: min(n, (o.current or {}).get(t, 0)) for t, n in oa.items()}
            cfgs.append(oa)
        others = _merge(cfgs)
        return StockLimit({t: max(budget.get(t, 0) - others.get(t, 0), 0) for t in set(budget) | set(types)},
                          {p: (max(0, fstock.get(p, 0) - parent_units(cfgs, p, kids)), kids) for p, kids in fam.items()})

    def swap(i: int, nr: AddressResult) -> None:
        """Troca o resultado do endereço `i` e acerta o uso dos níveis."""
        r, a = results[i], by_id[results[i].id]
        if ledger is not None:
            if r.applicable and r.placement is not None:
                ledger.commit(r.placement, a.current_placement)
            if nr.applicable and nr.placement is not None:
                ledger.commit(a.current_placement, nr.placement)
        results[i] = nr

    def redo(i: int, give_up: bool) -> None:
        """Refaz o endereço `i` com as bins que sobram para ele."""
        r, a = results[i], by_id[results[i].id]
        limits = limits_for(i, give_up)
        if ledger is not None and r.applicable and r.placement is not None:
            ledger.commit(r.placement, a.current_placement)  # desfaz a sugestão antes de refazer
        nr = optimize_address(a, types, prm, ledger, limits)
        if ledger is not None and r.applicable and r.placement is not None:
            ledger.commit(a.current_placement, r.placement)
        if nr.status == "inviavel" and r.status == "melhoria":
            nr = _as_is(a, r)  # a melhoria precisaria de bins que não existem no escopo: fica como está
        elif nr.status == "inviavel":
            nr.notes.append(_("Faltam bins no escopo para corrigir (bins existentes) — simule com recurso infinito."))
        elif nr.status == "ok" and r.status == "melhoria":
            nr.notes.append(_("Haveria melhoria, mas faltam bins desse tipo no escopo (bins existentes)."))
        elif nr.applicable and _key(nr.suggested or {}) != _key(r.suggested or {}):
            nr.notes.append(_("Sugestão ajustada às bins existentes no escopo."))
        swap(i, nr)

    def _as_is(a: AddressIn, r: AddressResult) -> AddressResult:
        """O endereço como está hoje, no lugar de uma sugestão que usaria bins que não existem."""
        fix = r.status == "corrigir"
        nr = AddressResult(a.id, a.address, "inviavel" if fix else "ok", dict(a.current), r.current_metrics,
                           used_volume_l=r.used_volume_l, fill_now=r.fill_now, current_fits=r.current_fits,
                           own_level=r.own_level, current_placement=r.current_placement)
        if not fix:
            nr.suggested, nr.suggested_metrics, nr.fill_after = dict(a.current), r.current_metrics, r.fill_now
            nr.placement = r.current_placement
        nr.notes = list(a.notes) + [_("Faltam bins no escopo para corrigir (bins existentes) — simule com recurso infinito.") if fix
                                    else _("Haveria melhoria, mas faltam bins desse tipo no escopo (bins existentes).")]
        return nr

    # 1) refaz quem ganha os tipos que faltam, contando que as melhorias ainda não decididas abrem mão do ganho
    prio = {"corrigir": 0, "melhoria": 1}
    while True:
        over = over_types()
        gainers = [i for i, r in enumerate(results) if r.id not in done and r.status in prio
                   and any(_after(r).get(t, 0) > (r.current or {}).get(t, 0) for t in over)]
        if not gainers:
            break
        i = min(gainers, key=lambda i: (prio[results[i].status], results[i].address))
        done.add(results[i].id)
        redo(i, True)

    # 2) uma melhoria decidida pode ter ficado com o que as correções contavam que ela devolveria: ela é desfeita. Se
    # ainda faltar bin (ou espaço no nível que ela tinha liberado), as correções são refeitas com o que existe de fato,
    # e por fim ficam como estão. Cada passo só anda para a frente, e tudo como está sempre cabe no estoque
    start = {k: _level_use(ledger, k) for k in ledger.slots} if ledger is not None else {}
    if ledger is not None:
        for r in results:  # o uso de antes do plano: o de agora sem as sugestões
            for k, cfg in _moves(r).items():
                if k in start:
                    caps = ledger.slots[k].caps or {}
                    start[k] -= sum(n / caps[t] for t, n in cfg.items() if caps.get(t))

    def over_levels() -> set:
        return {k for k, u in start.items() if _level_use(ledger, k) > max(1.0, u) + EPS} if prm.respect_levels else set()

    redone: set[int] = set()
    while True:
        over, full = over_types(), over_levels()
        if not over and not full:
            return
        gain = [i for i, r in enumerate(results) if r.status in prio and (
            any(_after(r).get(t, 0) > (r.current or {}).get(t, 0) for t in over)
            or any(n > 0 for k, cfg in _moves(r).items() if k in full for n in cfg.values()))]
        if not gain:
            return
        i = min(gain, key=lambda i: (results[i].status != "melhoria", results[i].id in redone, results[i].address))
        r = results[i]
        if r.status == "melhoria" and r.id not in redone or r.id in redone:
            swap(i, _as_is(by_id[r.id], r))
        else:
            redone.add(r.id)
            redo(i, False)


def _moves(r: AddressResult) -> dict:
    """{nível: {tipo: bins a mais (ou a menos)}} que o plano do endereço muda."""
    new = {} if r.status == "liberar" else (r.placement if r.applicable and r.placement is not None else r.current_placement)
    out: dict = {}
    for sign, pl in ((1, new or {}), (-1, r.current_placement or {})):
        for k, cfg in pl.items():
            for t, n in cfg.items():
                out.setdefault(k, {})[t] = out.get(k, {}).get(t, 0) + sign * n
    return out


def _level_use(ledger: LevelLedger, k) -> float:
    """Fração do nível em uso (1 = cheio); nível sem capacidade cadastrada = 0."""
    caps = ledger.slots[k].caps or {}
    return sum(n / caps[t] for t, n in (ledger.usage.get(k) or {}).items() if n > 0 and caps.get(t))


def optimize(addresses: list[AddressIn], types: dict[int, BinSpec], prm: Params,
             ledger: Optional[LevelLedger] = None) -> tuple[list[AddressResult], Summary]:
    prm.validate()
    solver_info = None
    if prm.engine == "or":
        from services.or_engine import solve_addresses

        results, solver_info = solve_addresses(addresses, types, prm, ledger)
    else:
        results = greedy_addresses(addresses, types, prm, ledger)
    s = summarize(results)
    s.solver = solver_info
    return results, s


def summarize(results: list[AddressResult]) -> Summary:
    s = Summary(addresses=len(results))
    for r in results:
        s.by_status[r.status] = s.by_status.get(r.status, 0) + 1
        s.bins_before += r.current_metrics.bins
        s.volume_before += r.current_metrics.volume_l
        s.width_before += r.current_metrics.width_cm
        after = r.suggested_metrics if r.applicable else r.current_metrics
        s.bins_after += after.bins
        s.volume_after += after.volume_l
        s.width_after += after.width_cm
        s.used_volume += r.used_volume_l
    return s


def greedy_addresses(addresses: list[AddressIn], types: dict[int, BinSpec], prm: Params,
                     ledger: Optional[LevelLedger] = None) -> list[AddressResult]:
    """Heurística: endereço por endereço, cada um com a melhor configuração que cabe no que sobrou."""
    results = []
    for a in addresses:
        solve_control.check()
        r = optimize_address(a, types, prm, ledger)
        if ledger is not None and r.applicable and r.placement is not None:
            ledger.commit(a.current_placement, r.placement)
        elif ledger is not None and r.status == "liberar":
            ledger.commit(a.current_placement, {})
        results.append(r)
    if prm.limit_inventory:
        _limit_inventory(addresses, results, types, prm, ledger)
    return results


# --------------------------------------------------------------------------- #
# Foco nos SKUs filtrados: bins de outros endereços (doadores)
# --------------------------------------------------------------------------- #
@dataclass
class Donor:
    """Endereço fora do foco que pode ceder bins. `bins` = bins físicas [(tipo, nº, {sku: qtd})] (conteúdo atual)."""
    a: AddressIn
    bins: list = field(default_factory=list)

    @property
    def stocked(self) -> bool:
        return any(p.qty and p.qty > 0 for p in self.a.items)


def _remove_from_placement(pl: dict, own, take: dict[int, int]) -> dict:
    """Tira `take` bins do arranjo por nível: primeiro dos níveis extras, por último do nível do próprio endereço."""
    out = {k: dict(v) for k, v in (pl or {}).items()}
    for t, n in take.items():
        for k in sorted(out, key=lambda k: k == own):
            if n <= 0:
                break
            d = min(n, out[k].get(t, 0))
            if d:
                out[k][t] -= d
                n -= d
    return {k: {t: n for t, n in v.items() if n > 0} for k, v in out.items() if any(v.values())}


def _emptiest(d: Donor, t: int, k: int) -> list:
    """As `k` bins do tipo `t` com menos conteúdo (são as que o doador cede)."""
    bins = [b for b in d.bins if b[0] == t]
    bins.sort(key=lambda b: (sum(b[2].values()), -b[1]))
    return bins[:k]


def donors_inventory(donors: list[Donor], prm: Params) -> dict[int, int]:
    """Bins dos doadores que o plano dos itens filtrados pode usar."""
    inv: dict[int, int] = {}
    for d in donors:
        if d.stocked and prm.bin_source != "any":
            continue
        for t, n in (d.a.current or {}).items():
            inv[t] = inv.get(t, 0) + n
    return inv


def plan_with_donors(focus: list[AddressIn], donors: list[Donor], types: dict[int, BinSpec], prm: Params,
                     ledger: Optional[LevelLedger] = None):
    """Foco: o plano dos endereços filtrados com as bins que os doadores podem ceder. Um doador com saldo pode não
    conseguir: o que ele não cobriu sai do estoque e o plano é refeito; se ainda faltar, valem só as bins dos endereços
    sem saldo, que sempre podem ceder. Assim toda bin do plano sai de um lugar. Retorna (resultados, resumo, resultados
    dos doadores, bins sem origem (vazio), órfãos, estoque de fora usado)."""
    import dataclasses

    from services.bin_family import parents_of

    fam = parents_of(prm.splits)
    extra = donors_inventory(donors, prm)
    for turn in range(5):
        if turn == 4:
            extra = donors_inventory([d for d in donors if not d.stocked], prm)
        led = ledger.fork() if ledger is not None else None  # o livro de origem não muda: cópia barata
        results, summary = optimize(focus, types, dataclasses.replace(prm, extra_inventory=extra), led)
        dres, uncovered, orphans = assign_donors(results, donors, types, prm, led)
        if not uncovered:
            break
        extra = dict(extra)
        for t, n in uncovered.items():
            for s_, per in [(t, 1)] + list(fam.get(t, [])):  # família: bins pai inteiras e depois as divididas
                x = min(extra.get(s_, 0), n * per)
                extra[s_] = extra.get(s_, 0) - x
                n -= x // per
    return results, summary, dres, uncovered, orphans, extra


def assign_donors(results: list[AddressResult], donors: list[Donor], types: dict[int, BinSpec], prm: Params,
                  ledger: Optional[LevelLedger] = None) -> tuple[list[AddressResult], dict[int, int], list]:
    """Depois do plano dos endereços filtrados, decide DE ONDE vêm as bins que eles ganham: primeiro de endereços
    sem saldo; com "qualquer bin", também de endereços com saldo de outros itens — que são rearranjados nas bins
    que sobram (realocar) ou cedem as bins mais vazias e o conteúdo delas fica fora de bin (órfãos).
    Retorna (resultados dos doadores, bins que faltaram {tipo: qtd}, órfãos [(sku, endereço, bin, qtd)])."""
    from services.bin_family import ceil_div, family_types, parent_units, parents_of

    # família bin pai + compartimentos: contada em bins pai (chave = a bin pai), que o doador cede inteiras ou divididas
    fam, ftypes = parents_of(prm.splits), family_types(prm.splits)
    need: dict[int, int] = {}
    spare: dict[int, int] = {}
    for p, kids in fam.items():
        d = parent_units([_after(r) for r in results], p, kids) - parent_units([r.current or {} for r in results], p, kids)
        (need if d > 0 else spare)[p] = abs(d)
    for r in results:
        after = _after(r)
        for t in (set(after) | set(r.current or {})) - ftypes:
            d = after.get(t, 0) - (r.current or {}).get(t, 0)
            if d > 0:
                need[t] = need.get(t, 0) + d
            elif d < 0:
                spare[t] = spare.get(t, 0) - d
    # o que os próprios endereços filtrados liberam cobre primeiro
    for t in [t for t in need if t not in fam]:
        c = min(need[t], spare.get(t, 0))
        need[t] -= c
        spare[t] = spare.get(t, 0) - c
    need = {t: n for t, n in need.items() if n > 0}
    out: dict[int, AddressResult] = {}
    taken: dict[int, dict[int, int]] = {}
    orphans: list = []
    code = lambda t: types[t].code if t in types else str(t)  # noqa: E731

    def give(d: Donor, t: int, s_: int, units: int) -> dict[int, int]:
        """O doador cede `units` do tipo `t` com as bins do tipo `s_` (o próprio ou, na família, os compartimentos que
        completam bins pai). Retorna {tipo: bins cedidas}."""
        n, k = remaining(d).get(s_, 0), dict(sources(t))[s_]
        x = n - (ceil_div(n, k) - units) * k
        taken.setdefault(d.a.id, {})[s_] = taken.get(d.a.id, {}).get(s_, 0) + x
        need[t] -= units
        return {s_: x}

    def sources(t: int) -> list[tuple[int, int]]:
        """[(tipo, quantas bins dele valem uma do tipo `t`)]."""
        return [(t, 1)] + list(fam.get(t, []))

    def remaining(d: Donor) -> dict[int, int]:
        tk = taken.get(d.a.id, {})
        return {t: n - tk.get(t, 0) for t, n in d.a.current.items() if n - tk.get(t, 0) > 0}

    # 1) endereços sem saldo
    for d in sorted((d for d in donors if not d.stocked), key=lambda d: d.a.address):
        for t in list(need):
            for s_, per in sources(t):
                u = min(need[t], ceil_div(remaining(d).get(s_, 0), per))
                if u > 0:
                    give(d, t, s_, u)
        if not any(need.values()):
            break
    for d in donors:
        if d.a.id in taken and not d.stocked:
            left = remaining(d)
            pl = _remove_from_placement(d.a.current_placement, d.a.own_level, taken[d.a.id])
            r = AddressResult(d.a.id, d.a.address, "liberar", dict(d.a.current), metrics(d.a.current, types),
                              suggested=left, suggested_metrics=metrics(left, types), own_level=d.a.own_level,
                              current_placement={k: dict(v) for k, v in d.a.current_placement.items()},
                              placement=pl if d.a.current_placement else None)
            r.notes.append(_("Sem saldo: cede ") + ", ".join(f"{n}× {code(t)}" for t, n in sorted(taken[d.a.id].items()))
                           + _(" para os itens filtrados."))
            if ledger is not None and d.a.current_placement:
                ledger.commit(d.a.current_placement, pl)
            out[d.a.id] = r

    # 2) endereços com saldo de outros itens
    if prm.bin_source == "any" and any(n > 0 for n in need.values()):
        stocked = [d for d in donors if d.stocked]
        for t in sorted(need, key=lambda t: -need[t]):
            # quem desaloja menos unidades primeiro (bins mais vazias), depois quem tem mais bins do tipo
            def gives(d, s_, per):
                """(unidades, bins do tipo `s_`) que o doador pode ceder para o que falta."""
                n = d.a.current.get(s_, 0)
                u = min(need[t], ceil_div(n, per))
                return u, max(0, n - (ceil_div(n, per) - u) * per)

            def cost(ds):
                d, s_, per = ds
                u, x = gives(d, s_, per)
                return (sum(sum(b[2].values()) for b in _emptiest(d, s_, x)) / max(u, 1), per > 1,
                        -d.a.current.get(s_, 0), d.a.address)
            for d, s_, per in sorted(((d, s_, per) for d in stocked for s_, per in sources(t)
                                      if d.a.current.get(s_, 0) > 0 and d.a.id not in out), key=cost):
                if need[t] <= 0:
                    break
                if d.a.id in out:
                    continue
                units, k = gives(d, s_, per)
                cede = _("Cede {k}× {code} para os itens filtrados", k=k, code=code(s_))
                if prm.orphans == "leave":
                    give(d, t, s_, units)
                    gone = _emptiest(d, s_, k)
                    left = remaining(d)
                    pl = _remove_from_placement(d.a.current_placement, d.a.own_level, {s_: k})
                    r = AddressResult(d.a.id, d.a.address, "orfao", dict(d.a.current), metrics(d.a.current, types),
                                      suggested=left, suggested_metrics=metrics(left, types), own_level=d.a.own_level,
                                      current_placement={kk: dict(v) for kk, v in d.a.current_placement.items()},
                                      placement=pl if d.a.current_placement else None)
                    r.removed_bins = [(b[0], b[1]) for b in gone]
                    loose = [(sku, f"{code(b[0])} #{b[1]}", q) for b in gone for sku, q in b[2].items() if q > 0]
                    orphans += [(sku, d.a.address, tag, q) for sku, tag, q in loose]
                    r.notes.append(cede + (_("; ficam fora de bin: ") + ", ".join(f"{sku} {q:g} un." for sku, _tg, q in loose)
                                           if loose else " (bins vazias)."))
                    if ledger is not None and d.a.current_placement:
                        ledger.commit(d.a.current_placement, pl)
                    out[d.a.id] = r
                    continue
                # realocar: o doador é refeito só com as bins que ficam com ele + as que sobraram no plano
                # (o ponto de partida é "atual menos as bins cedidas": menos trocas = só tirar as bins)
                rest = {tt: n for tt, n in d.a.current.items()}
                rest[s_] = rest.get(s_, 0) - k
                rest = {tt: n for tt, n in rest.items() if n > 0}
                rest_pl = _remove_from_placement(d.a.current_placement, d.a.own_level, {s_: k})
                lim = StockLimit({tt: rest.get(tt, 0) + (spare.get(tt, 0) if tt not in ftypes else 0)
                                  for tt in set(rest) | set(spare)},
                                 {p: (parent_units([rest], p, kids) + spare.get(p, 0), kids) for p, kids in fam.items()})
                a2 = AddressIn(d.a.id, d.a.address, rest, d.a.items, d.a.linked_without_stock, d.a.own_level,
                               rest_pl, d.a.bay_levels, [])
                if ledger is not None and d.a.current_placement:
                    ledger.commit(d.a.current_placement, rest_pl)
                nr = optimize_address(a2, types, prm, ledger, lim)
                cfg = nr.suggested if nr.suggested is not None else dict(rest)
                ok = nr.status in ("melhoria", "corrigir", "ok") and lim.allows(cfg)
                if not ok:
                    if ledger is not None and d.a.current_placement:
                        ledger.commit(rest_pl, d.a.current_placement)
                    continue
                give(d, t, s_, units)
                for tt in (set(cfg) | set(rest)) - ftypes:
                    spare[tt] = spare.get(tt, 0) - (cfg.get(tt, 0) - rest.get(tt, 0))  # usa / devolve sobras
                for p, kids in fam.items():
                    spare[p] = spare.get(p, 0) - (parent_units([cfg], p, kids) - parent_units([rest], p, kids))
                pl = nr.placement if nr.placement is not None else (rest_pl if d.a.current_placement else None)
                if ledger is not None and nr.placement is not None:
                    ledger.commit(rest_pl, nr.placement)
                nr.status = "realocar"
                nr.current, nr.current_metrics = dict(d.a.current), metrics(d.a.current, types)
                nr.current_placement = {kk: dict(v) for kk, v in d.a.current_placement.items()}
                nr.suggested, nr.suggested_metrics, nr.placement = dict(cfg), metrics(cfg, types), pl
                if nr.used_volume_l and nr.current_metrics.volume_l:
                    nr.fill_now = nr.used_volume_l / nr.current_metrics.volume_l * 100.0
                if nr.used_volume_l and nr.suggested_metrics.volume_l:
                    nr.fill_after = nr.used_volume_l / nr.suggested_metrics.volume_l * 100.0
                nr.notes.append(cede + (_(" e é rearranjado com o que sobra.") if _key(cfg) != _key(rest) else
                                   _("; os itens cabem nas bins que ficam.")))
                out[d.a.id] = nr
    uncovered = {t: n for t, n in need.items() if n > 0}
    return list(out.values()), uncovered, orphans
