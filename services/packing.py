"""
Arranjo das unidades dentro de uma bin: orientação de cada unidade, grade (por camada × camadas) e a posição
de cada unidade, para o desenho na tela (vista de cima + vista de frente) e para a visualização 3D.

Convenção de eixos da bin: x = largura, y = altura (vertical), z = comprimento (profundidade).
Um SKU sozinho na bin usa o mesmo arranjo do cálculo de capacidade da otimização (services/unit_layout.py):
orientações combinadas — as sobras da grade com peças giradas, o catavento na base e, com rotação "qualquer", camadas
deitadas onde a altura sobra. Com vários SKUs na mesma bin, o comprimento da bin é dividido entre eles na proporção do
espaço que cada um precisa, cada um em grade numa orientação (aproximação).
"""
from __future__ import annotations

import itertools
import math
from dataclasses import dataclass, field
from html import escape as _esc  # textos de cadastro dentro do SVG (marcado |safe nos templates)
from typing import Optional
from services.i18n import _, seps

EPS = 1e-9
PALETTE = ["#2f7ed8", "#e8743b", "#19a979", "#ed4a7b", "#945ecf", "#13a4b4", "#c3a32c", "#6f7c87"]
DIM_NAMES = ("altura", "largura", "comprimento")


@dataclass
class ItemArrangement:
    sku: str
    qty: int  # unidades físicas nesta bin
    dims: tuple  # (altura, largura, comprimento) do produto, cm
    oriented: Optional[tuple] = None  # (vertical, ao longo da largura, ao longo do comprimento) da bin
    vertical: str = ""  # qual medida do produto fica na vertical
    nx: int = 0  # unidades ao longo da largura da bin
    nz: int = 0  # ao longo do comprimento
    ny: int = 0  # camadas
    per_bin: int = 0  # capacidade em grade (bin só deste SKU, ou o espaço reservado a ele)
    placed: int = 0  # unidades desenhadas
    overflow: int = 0  # unidades que não cabem no espaço geométrico
    color: str = PALETTE[0]
    region: tuple = (0.0, 0.0)  # (z inicial, z final) reservado na bin
    boxes: list = field(default_factory=list)  # [(x, y, z, dx, dy, dz)]
    reserved: int = 0  # espaço reservado (plano por min/max level acima do saldo): desenhado vazio, tracejado
    real: int = 0  # quantas das `boxes` são unidades físicas (as demais são reserva)
    unit: str = ""  # unitização: "caixas de 12 un." quando o desenho é das caixas do produto (vazio = unidades)
    mixed: bool = False  # orientações combinadas (peças giradas nas sobras, catavento ou camadas deitadas)
    # bin "unidades ou caixas": {"unit": medidas da peça, "k": peças por caixa} — `qty` em peças, repartidas entre
    # caixas inteiras e peças soltas nas sobras (ver `_single_mix`)
    mix: Optional[dict] = None
    loose: bool = False  # as peças soltas de um SKU guardado em caixas (desenhadas nas sobras das caixas)
    note: str = ""  # por que o SKU que tem embalagem ficou em unidades soltas (vai na frente do texto)
    look: Optional[dict] = None  # aparência 3D da embalagem (caixas do SKU; services/appearance.pack_look)
    pack_k: int = 0  # peças por embalagem quando o desenho é das embalagens (0 = desenho em unidades)
    pieces: Optional[int] = None  # peças guardadas nas embalagens (a última pode estar aberta); None = qty × pack_k

    @property
    def units(self) -> int:
        """Quantidade em unidades (peças): as embalagens × peças por embalagem; em unidades, a própria `qty`."""
        if not self.pack_k or self.loose:
            return self.qty
        return self.pieces if self.pieces is not None else self.qty * self.pack_k

    @property
    def per_bin_units(self) -> int:
        """Capacidade da bin em unidades (peças): `per_bin` é contado em embalagens quando o desenho é delas."""
        return self.per_bin * self.pack_k if self.pack_k and not self.loose else self.per_bin

    def layers(self) -> list[tuple[int, float, float, int, int]]:
        """[(nº da camada a partir de baixo, y, altura, unidades físicas, posições de reserva)]"""
        by_y: dict[float, list] = {}
        for k, (x, y, z, dx, dy, dz) in enumerate(self.boxes):
            by_y.setdefault(y, [0, 0, dy])[0 if k < self.real else 1] += 1
        return [(i + 1, y, v[2], v[0], v[1]) for i, (y, v) in enumerate(sorted(by_y.items()))]

    def is_ghost(self, k: int) -> bool:
        return k >= self.real

    @property
    def per_layer(self) -> int:
        return self.nx * self.nz

    @property
    def layers_used(self) -> int:
        if self.mixed:
            return len({b[1] for b in self.boxes[:self.placed]})
        return math.ceil(self.placed / self.per_layer) if self.per_layer else 0

    @property
    def text(self) -> str:
        t = self._text
        return f"{self.note} · {t}" if self.note else t

    @property
    def _text(self) -> str:
        if self.loose:
            t = _("{n} un. soltas no espaço que sobra das caixas", n=self.real)
            if self.reserved:
                t += _(" · + espaço reservado para mais {reserved} un. do plano", reserved=self.reserved)
            if self.overflow:
                t += _(" · {overflow} un. não cabem", overflow=self.overflow)
            return t
        if not self.oriented:
            return _("sem dimensões: orientação não calculada")
        oh, ow, ol = self.oriented
        if not self.per_bin:
            return _("não cabe nesta bin com a rotação permitida")
        if self.mixed:
            t = (self.unit + " · " if self.unit else "") + _("orientações combinadas (peças giradas nas sobras) · {per_bin} por bin · {layers_used} de {ny} camada(s)", per_bin=self.per_bin, layers_used=self.layers_used, ny=self.ny)
            if self.reserved:
                t += _(" · + espaço reservado para mais {reserved} un. do plano", reserved=self.reserved)
            if self.overflow:
                t += _(" · {overflow} un. não cabem", overflow=self.overflow)
            return t
        t = (self.unit + " · " if self.unit else "") + (_("{vertical} na vertical · base {n}×{n2} cm · {nx}×{nz} por camada · {layers_used} de {ny} camada(s)", vertical=self.vertical, n=_n(ow), n2=_n(ol), nx=self.nx, nz=self.nz, layers_used=self.layers_used, ny=self.ny))
        if self.reserved:
            t += _(" · + espaço reservado para mais {reserved} un. do plano", reserved=self.reserved)
        if self.overflow:
            t += _(" · {overflow} un. não cabem", overflow=self.overflow)
        return t


@dataclass
class BinArrangement:
    code: str
    dims: Optional[tuple]  # (altura, largura, comprimento) internos, cm
    items: list
    approx: bool = False  # vários SKUs: divisão aproximada
    # compartimento (fração de uma bin pai): {"h","w","l" da pai, "x0","z0" do compartimento, "k", "axis", "label", "code"}
    parent: Optional[dict] = None
    load_h: Optional[float] = None  # bin aberta em cima: altura da carga quando passa da borda (cm)

    @property
    def ok(self) -> bool:
        return self.dims is not None and all(i.oriented for i in self.items)

    def as_json(self) -> dict:
        h, w, l_ = self.dims or (0, 0, 0)
        return {"code": self.code, "h": h, "w": w, "l": l_, "approx": self.approx, "parent": self.parent, "load_h": self.load_h,
                "items": [{"sku": i.sku, "qty": i.qty, "unit": i.unit, "color": i.color, "text": i.text, "boxes": i.boxes,
                           "layers": [list(x) for x in i.layers()], "real": i.real, "reserved": i.reserved,
                           "dims": i.dims, "oriented": i.oriented, "overflow": i.overflow, "mixed": i.mixed,
                           "loose": i.loose, "look": i.look, "pack_k": i.pack_k, "units": i.units}
                          for i in self.items]}


def _n(v) -> str:
    return f"{v:g}".replace(".", seps()[0])


def _orientations(dims: tuple, rotation: str):
    h, w, l_ = dims
    if rotation == "any":
        seen = []
        for perm in itertools.permutations(range(3)):
            o = tuple(dims[i] for i in perm)
            if o not in [s[0] for s in seen]:
                seen.append((o, perm[0]))
        return seen
    return [((h, w, l_), 0), ((h, l_, w), 0)]


def best_orientation(dims: tuple, box: tuple, rotation: str = "upright"):
    """Melhor orientação em grade dentro de um espaço (altura, largura, comprimento).
    Retorna (orientado, índice da medida vertical, nx, nz, ny, total)."""
    H, W, L = box
    best = None
    for o, vert in _orientations(dims, rotation):
        oh, ow, ol = o
        ny, nx, nz = (math.floor(H / oh + EPS), math.floor(W / ow + EPS), math.floor(L / ol + EPS))
        total = nx * ny * nz
        # empate: prefere menos camadas ocupadas (mais estável) e a orientação "em pé"
        key = (total, -vert)
        if best is None or key > best[0]:
            best = (key, o, vert, nx, nz, ny, total)
    _x, o, vert, nx, nz, ny, total = best
    return o, vert, nx, nz, ny, total


def arrange(bin_code: str, bin_dims: Optional[tuple], items: list[tuple], rotation: str = "upright",
            open_top: bool = False, top: Optional[float] = None, combine: bool = True) -> BinArrangement:
    """items = [(sku, qty, (altura, largura, comprimento) | None[, reserva])]. Calcula orientação e posições.
    `reserva` = posições planejadas além das unidades físicas (desenhadas vazias).
    Bin aberta em cima (`open_top`): a carga pode passar da borda — até `top` (altura útil, cm) ou, sem ela, com as
    camadas que forem precisas (o nível onde a bin fica não é conhecido aqui)."""
    out = []
    for i, it in enumerate(items):
        sku, q, d = it[:3]
        res = float(it[3]) if len(it) > 3 and it[3] else 0.0
        mix = it[5] if len(it) > 5 else None
        pack_k = int(it[7]) if len(it) > 7 and it[7] else 0
        pieces = int(math.ceil(float(it[8]) - EPS)) if len(it) > 8 and it[8] is not None else None
        if mix and len(items) > 1:  # vários SKUs na bin: só caixas (a aberta conta como uma inteira)
            k = mix["k"]
            pieces = int(math.ceil(float(q) - EPS))
            q, res, mix = math.ceil(float(q) / k - EPS), math.ceil(res / k - EPS), None
        out.append(ItemArrangement(sku, int(math.ceil(float(q) - EPS)), d or (None, None, None),
                                   color=PALETTE[i % len(PALETTE)], reserved=max(int(math.ceil(res - EPS)), 0),
                                   unit=it[4] if len(it) > 4 else "", mix=mix, note=it[6] if len(it) > 6 else "",
                                   pack_k=pack_k, pieces=pieces))
    arr = BinArrangement(bin_code, bin_dims, out, approx=len(out) > 1)
    if not bin_dims or not all(bin_dims):
        return arr
    H, W, L = bin_dims
    HU = max(H, top) if (open_top and top) else H  # altura útil para as unidades
    free_top = open_top and not top  # aberta sem limite conhecido: sobe o quanto precisar
    # Um SKU após o outro ao longo do comprimento: cada um ocupa só as fileiras de que precisa
    if len(out) == 1 and out[0].dims and all(out[0].dims):
        if free_top:  # sobe só o necessário para as unidades, com a melhor base (orientações combinadas)
            from services.unit_layout import height_for

            want = out[0].qty + out[0].reserved
            if out[0].mix:  # em caixas inteiras (a sobra vai solta ao lado)
                want = math.ceil(want / out[0].mix["k"] - EPS)
            need = height_for(want, W, L, out[0].dims, rotation, combine)
            HU = max(H, need or 0.0)
        if out[0].mix:
            loose = _single_mix(out[0], HU, W, L, rotation, combine)
            if loose is not None:
                out.append(loose)
        else:
            _single(out[0], HU, W, L, rotation, combine)  # o mesmo arranjo da capacidade (orientações combinadas)
        if open_top:
            tops = [y + dy for it in out for (_x, y, _z, _dx, dy, _dz) in it.boxes]
            if tops and max(tops) > H + EPS:
                arr.load_h = round(max(tops), 3)
        return arr
    z0 = 0.0
    for it in out:
        if None in it.dims or not all(it.dims):
            continue
        room = max(L - z0, 0.0)
        want = it.qty + it.reserved
        o, vert, nx, nz, ny, total = best_orientation(it.dims, (HU, W, room), rotation)
        if free_top:
            if total == 0:  # a unidade é mais alta que a bin: a carga passa da borda
                o, vert, nx, nz, ny, total = best_orientation(it.dims, (H + max(it.dims), W, room), rotation)
            if nx * nz and total < want:
                ny = int(math.ceil(want / (nx * nz)))
                total = nx * nz * ny
        if len(out) > 1 and nx * ny:
            rows = math.ceil(want / (nx * ny))
            nz = min(nz, rows)
            total = nx * ny * nz
        it.oriented, it.vertical = o, DIM_NAMES[vert]
        it.nx, it.nz, it.ny, it.per_bin = nx, nz, ny, total
        it.placed = min(want, total)
        it.real = min(it.qty, it.placed)
        it.overflow = max(0, want - total)
        it.region = (z0, z0 + nz * o[2])
        oh, ow, ol = o
        # preenche camada por camada (de baixo para cima), linha por linha
        k = 0
        for iy in range(ny):
            for iz in range(nz):
                for ix in range(nx):
                    if k >= it.placed:
                        break
                    it.boxes.append((round(ix * ow, 3), round(iy * oh, 3), round(z0 + iz * ol, 3), ow, oh, ol))
                    k += 1
        z0 = it.region[1] if len(out) > 1 else L
    if open_top:
        tops = [y + dy for it in out for (_x, y, _z, _dx, dy, _dz) in it.boxes]
        if tops and max(tops) > H + EPS:
            arr.load_h = round(max(tops), 3)
    return arr


def _fl(v: float) -> int:
    return int(math.floor(v + 1e-6))


def _single(it: ItemArrangement, H: float, W: float, L: float, rotation: str, combine: bool = True) -> None:
    """Um SKU sozinho na bin: o arranjo com orientações combinadas de services/unit_layout.py."""
    from services.unit_layout import layout

    want = it.qty + it.reserved
    # só as peças a desenhar (peças miúdas: milhares); ao menos uma, para a orientação (nenhuma caixa: só soltas)
    lay = layout(H, W, L, it.dims, rotation, limit=max(want, 1), combine=combine)
    if not lay["total"]:  # não cabe: a orientação "em pé" só para o texto
        it.oriented, it.vertical = tuple(it.dims), DIM_NAMES[0]
        it.overflow = want
        return
    x, y, z, dx, dy, dz = lay["boxes"][0]
    it.oriented, it.vertical = (dy, dx, dz), DIM_NAMES[lay["layers"][0][1]]
    it.mixed = lay["mixed"]
    it.ny = sum(m for _v, _i, m, _n in lay["layers"])
    first = lay["layers"][0][3]  # peças por camada (a de baixo)
    if it.mixed:
        it.nx, it.nz = first, 1
    else:  # grade: colunas ao longo da largura × fileiras ao longo do comprimento
        it.nx = _fl(W / dx)
        it.nz = first // max(it.nx, 1)
    it.per_bin = lay["total"]
    it.placed = min(want, it.per_bin)
    it.real = min(it.qty, it.placed)
    it.overflow = max(0, want - it.per_bin)
    it.region = (0.0, L)
    it.boxes = list(lay["boxes"][:it.placed])  # já limitadas a `want`


def _from_slots(it: ItemArrangement, slots: list, want: int) -> None:
    """Preenche `it` com as primeiras `want` posições de `slots` (as posições da bin cheia, de baixo para cima)."""
    if not slots:  # nenhuma caixa: a bin guarda mais só com peças soltas
        it.oriented, it.vertical = tuple(it.dims), DIM_NAMES[0]
        return
    x, y, z, dx, dy, dz = slots[0]
    it.oriented = (dy, dx, dz)
    it.vertical = next((DIM_NAMES[i] for i, v in enumerate(it.dims) if v is not None and abs(float(v) - dy) < 1e-3),
                       DIM_NAMES[0])
    it.mixed = len({b[3:] for b in slots}) > 1
    ys = sorted({round(b[1], 3) for b in slots})
    it.ny = len(ys)
    bottom = [b for b in slots if round(b[1], 3) == ys[0]]
    if it.mixed:
        it.nx, it.nz = len(bottom), 1
    else:
        it.nx, it.nz = len({round(b[0], 3) for b in bottom}), len({round(b[2], 3) for b in bottom})
    it.per_bin = len(slots)
    it.placed = min(want, it.per_bin)
    it.real = min(it.qty, it.placed)
    it.region = (0.0, max(b[2] + b[5] for b in slots))
    it.boxes = list(slots[:it.placed])


def _single_mix(it: ItemArrangement, H: float, W: float, L: float, rotation: str, combine: bool = True):
    """Um SKU sozinho numa bin "unidades ou caixas": a divisão da bin entre caixas e peças soltas que guarda mais peças
    (`unit_layout.mix_plan`: a região das caixas no canto da bin e as soltas no espaço que fica livre ao lado e em
    cima delas). Caixas inteiras primeiro; se as peças que sobram não cabem soltas e ainda há lugar para caixa, vão
    numa caixa aberta (ocupa o lugar de uma inteira). `it` passa a ser o das caixas; devolve o das peças soltas (None
    sem peças soltas)."""
    from services.unit_layout import mix_slots

    k, unit = it.mix["k"], tuple(it.mix["unit"])
    real_q, want = it.qty, it.qty + it.reserved  # em peças
    # a divisão da bin que guarda o saldo (com a reserva) com mais caixas inteiras; peças enfileiradas de k em k no
    # mesmo sentido (cinta, filme) já contam como caixa
    case_slots, loose_slots = mix_slots(H, W, L, it.dims, unit, k, rotation, combine, want=want)
    cc, lc = len(case_slots), len(loose_slots)

    def split(n: int) -> tuple:  # (caixas, peças soltas, peças que não cabem)
        full = min(n // k, cc)
        rest = n - full * k
        if rest <= lc:
            return full, rest, 0
        if full < cc:
            return full + 1, 0, 0
        return full, lc, rest - lc

    cases, loose, over = split(want)
    r_cases, r_loose, _o = split(real_q)
    r_cases, r_loose = min(r_cases, cases), min(r_loose, loose)
    it.qty, it.reserved = r_cases, cases - r_cases
    it.pack_k, it.pieces = k, min(real_q - r_loose, r_cases * k)  # peças nas caixas (a aberta conta só as que tem)
    _from_slots(it, case_slots, cases)
    it.overflow = 0
    it.unit = f"{r_cases} × {it.unit}" if it.unit else it.unit
    if not (loose or over):
        return None
    li = ItemArrangement(it.sku, r_loose, unit, color=PALETTE[(PALETTE.index(it.color) + 1) % len(PALETTE)]
                         if it.color in PALETTE else PALETTE[1], reserved=loose - r_loose, loose=True)
    li.oriented, li.vertical = unit, DIM_NAMES[0]
    li.boxes = list(loose_slots[:loose])
    li.placed = len(li.boxes)
    li.per_bin = lc  # quantas cabem soltas nas sobras
    li.real = min(r_loose, li.placed)
    li.overflow = over
    li.region = (0.0, L)
    return li


def svg_mini(arr: BinArrangement, size: int = 70) -> str:
    """Desenho: vista de cima (largura × comprimento, mostra a camada mais alta de cada coluna, com o nº dela) e
    vista de frente (largura × altura) com as camadas numeradas de baixo (1) para cima."""
    if not arr.dims or (not arr.items and not arr.parent):
        return ""
    H, W, L = arr.dims
    pr = arr.parent
    PH, PW, PL = (pr["h"], pr["w"], pr["l"]) if pr else (H, W, L)
    ox, oz = (pr["x0"], pr["z0"]) if pr else (0.0, 0.0)
    LH = max(PH, arr.load_h or 0.0)  # bin aberta: a carga acima da borda entra no desenho
    sc = size / max(PW, PL, LH)
    tw, tl, th = PW * sc, PL * sc, LH * sc
    rim = th - PH * sc  # distância do alto do desenho até a borda da bin (0 = sem carga acima da borda)
    fs = max(4.5, min(7.0 if size < 100 else 11.0, size / 10))
    num_w = fs * 1.6  # coluna dos números das camadas
    gap = 6
    fx = tw + gap + num_w
    width = fx + tw + 2
    height = max(tl, th) + fs + 5
    oy = fs + 3
    parts = [f'<svg class="nk-pack" width="{width:.0f}" height="{height:.0f}" viewBox="0 0 {width:.1f} {height:.1f}">']
    parts.append(f'<text x="1" y="{fs:.1f}" font-size="{fs:.1f}" fill="#6b7780">cima</text>'
                 f'<text x="{fx + 1:.1f}" y="{fs:.1f}" font-size="{fs:.1f}" fill="#6b7780">frente · camadas</text>')
    parts.append(f'<rect x="0.5" y="{oy + .5:.1f}" width="{tw:.1f}" height="{tl:.1f}" fill="#f7f9fa" stroke="#6c7a84" stroke-width=".8"/>')
    parts.append(f'<rect x="{fx + .5:.1f}" y="{oy + .5 + rim:.1f}" width="{tw:.1f}" height="{th - rim:.1f}" fill="#f7f9fa" stroke="#6c7a84" stroke-width=".8"/>')
    rim_line = ""
    if rim > 0.5:  # bin aberta em cima: a borda tracejada (desenhada por cima da carga, no fim)
        rim_line = (f'<line x1="{fx - 1:.1f}" y1="{oy + .5 + rim:.1f}" x2="{fx + tw + 2:.1f}" y2="{oy + .5 + rim:.1f}" stroke="#b45309" '
                    f'stroke-width="1.6" stroke-dasharray="4 2"><title>{_("borda da bin: a carga passa {v} cm acima", v=_n(round((arr.load_h or 0) - PH, 1)))}</title></line>')
    if pr:
        # bin pai com a grade de divisórias; os outros compartimentos ficam em cinza (não pertencem a esta bin)
        nx, nz = pr.get("nx", 1), pr.get("nz", 1)
        cw_, cl_ = PW / nx, PL / nz
        my_col = int(round(ox / cw_)) if cw_ else 0
        for c in range(nx):
            for r in range(nz):
                if abs(c * cw_ - ox) < 1e-6 and abs(r * cl_ - oz) < 1e-6:
                    continue
                parts.append(f'<rect x="{0.5 + c * cw_ * sc:.1f}" y="{oy + .5 + r * cl_ * sc:.1f}" width="{cw_ * sc:.1f}" '
                             f'height="{cl_ * sc:.1f}" fill="#e3e7ea"><title>{_("outro compartimento {label} da {code}", label=_esc(pr["label"]), code=_esc(pr["code"]))}</title></rect>')
            if c != my_col:  # de frente, as outras colunas
                parts.append(f'<rect x="{fx + .5 + c * cw_ * sc:.1f}" y="{oy + .5:.1f}" width="{cw_ * sc:.1f}" height="{th:.1f}" fill="#e3e7ea"/>')
        for c in range(1, nx):
            xx = c * cw_ * sc
            parts.append(f'<line x1="{0.5 + xx:.1f}" y1="{oy + .5:.1f}" x2="{0.5 + xx:.1f}" y2="{oy + .5 + tl:.1f}" stroke="#3b5b8c" stroke-width=".9" stroke-dasharray="2 1.2"/>')
            parts.append(f'<line x1="{fx + .5 + xx:.1f}" y1="{oy + .5:.1f}" x2="{fx + .5 + xx:.1f}" y2="{oy + .5 + th:.1f}" stroke="#3b5b8c" stroke-width=".9" stroke-dasharray="2 1.2"/>')
        for r in range(1, nz):
            yy = oy + .5 + r * cl_ * sc
            parts.append(f'<line x1="0.5" y1="{yy:.1f}" x2="{0.5 + tw:.1f}" y2="{yy:.1f}" stroke="#3b5b8c" stroke-width=".9" stroke-dasharray="2 1.2"/>')
    numbered: set = set()
    for it in arr.items:
        layer_no = {y: n for n, y, *_x in it.layers()}
        top: dict = {}  # (x, z) -> (dx, dz, nº da camada mais alta, reserva?)
        front: dict = {}
        for k, (x, y, z, dx, dy, dz) in enumerate(it.boxes):
            n = layer_no.get(y, 0)
            g = it.is_ghost(k)
            if (x, z) not in top or (top[(x, z)][3] and not g) or (n > top[(x, z)][2] and not g):
                top[(x, z)] = (dx, dz, n, g)
            if (x, y) not in front or not g:
                front[(x, y)] = (dx, dy, g)
        for (x, z), (dx, dz, n, g) in top.items():
            cw, ch = max(dx * sc - .6, .6), max(dz * sc - .6, .6)
            if g:
                parts.append(f'<rect x="{0.5 + (x + ox) * sc:.1f}" y="{oy + .5 + (z + oz) * sc:.1f}" width="{cw:.1f}" height="{ch:.1f}" '
                             f'fill="none" stroke="{it.color}" stroke-width=".7" stroke-dasharray="2 1.5"><title>{_esc(it.sku)}: reserva</title></rect>')
                continue
            parts.append(f'<rect x="{0.5 + (x + ox) * sc:.1f}" y="{oy + .5 + (z + oz) * sc:.1f}" width="{cw:.1f}" height="{ch:.1f}" '
                         f'fill="{it.color}" fill-opacity="{0.35 + 0.5 * n / max(it.ny, 1):.2f}"><title>{_esc(it.sku)}: camada {n}</title></rect>')
            if size >= 60 and min(cw, ch) >= fs * 1.1:
                parts.append(f'<text x="{0.5 + (x + ox) * sc + cw / 2:.1f}" y="{oy + .5 + (z + oz) * sc + ch / 2:.1f}" font-size="{fs * .8:.1f}" '
                             f'text-anchor="middle" dominant-baseline="central" fill="#fff">{n}</text>')
        for (x, y), (dx, dy, g) in front.items():
            style = (f'fill="none" stroke="{it.color}" stroke-width=".7" stroke-dasharray="2 1.5"' if g
                     else f'fill="{it.color}" fill-opacity=".75"')
            parts.append(f'<rect x="{fx + .5 + (x + ox) * sc:.1f}" y="{oy + .5 + th - (y + dy) * sc:.1f}" width="{max(dx * sc - .6, .6):.1f}" '
                         f'height="{max(dy * sc - .6, .6):.1f}" {style}/>')
        for n, y, dy, cnt, gh in it.layers():
            yy = oy + .5 + th - (y + dy / 2) * sc
            if round(yy, 1) in numbered:
                continue
            numbered.add(round(yy, 1))
            parts.append(f'<text x="{fx - 1.5:.1f}" y="{yy:.1f}" font-size="{min(fs, max(dy * sc, 3.5)):.1f}" text-anchor="end" '
                         f'dominant-baseline="central" fill="#1f2d33"><title>{_("Camada {n}: {cnt} un. de {sku}", n=n, cnt=cnt, sku=_esc(it.sku))}'
                         f'{_(" + {gh} de reserva", gh=gh) if gh else ""}</title>{n}</text>')
    parts.append(rim_line)
    parts.append("</svg>")
    return "".join(parts)
