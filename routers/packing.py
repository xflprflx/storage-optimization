"""Visualização do arranjo das unidades dentro de uma bin (2D e 3D)."""
from __future__ import annotations

import json
import re
from typing import Optional

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from database import get_db
from models import BinType, Product
from routers.common import render, to_int
from services.packing import arrange, svg_mini
from services.i18n import N_, _

router = APIRouter(prefix="/packing", tags=[N_("Arranjo nas bins")])


def _f(v):
    return float(v) if v is not None else None


def parent_info(bt, seq: Optional[int] = None) -> Optional[dict]:
    """Compartimento (fração): dados da bin pai e a posição deste compartimento nela (pela numeração da bin)."""
    if bt is None or not bt.is_fraction or bt.parent is None:
        return None
    p = bt.parent
    if None in (p.height, p.width, p.length) or None in (bt.width, bt.length):
        return None
    k = bt.per_parent
    nx, nz = bt.grid
    slot = ((seq or 1) - 1) % k  # ordem: da esquerda para a direita, da frente para o fundo
    cw, cl = float(p.width) / nx, float(p.length) / nz
    return {"h": float(p.height), "w": float(p.width), "l": float(p.length), "k": k, "nx": nx, "nz": nz,
            # fileira 1 = frente (a frente da bin fica em z = comprimento, como a seta no 3D)
            "grid": bt.grid_label, "x0": (slot % nx) * cw, "z0": float(p.length) - (slot // nx + 1) * cl,
            "slot": slot + 1, "n": ((seq or 1) - 1) // k + 1, "label": bt.fraction_label, "code": p.code}


def _item(bt, p, sku: str, q, res=0, mode: str = "off", branch=None, packs: Optional[dict] = None,
          vao=None) -> tuple:
    """Item do desenho: unidades soltas ou, quando a bin guarda caixas/palete e a unitização está ligada, as
    embalagens escolhidas para a bin (medidas da embalagem e a quantidade em embalagens, arredondada para cima).
    `packs` (opcional) recebe {SKU: nome da embalagem} dos que vão em caixas (a aparência 3D delas)."""
    import math

    from services.bin_content_service import open_top_height
    from services.bin_optimizer import BinSpec, choose, mixes
    from services.packaging import ANY, loose_reason, unit_of

    branch = ANY if branch is None else branch  # filial do endereço: as embalagens habilitadas nela

    if p is None or None in (p.height, p.width, p.length):
        return (sku, q, None, res)
    d = (_f(p.height), _f(p.width), _f(p.length))
    if bt is not None and (bt.store_as or "units") != "units" and mode != "off":
        u = unit_of(p, 0, mode, branch)
        spec = BinSpec(bt.id, bt.code, _f(bt.height), _f(bt.width), _f(bt.length), store_as=bt.store_as,
                       unit_h=open_top_height(bt, None if vao is NO_VAO else vao))
        ch = choose(u, spec)
        if ch.how in ("cases", "pallet"):
            if packs is not None:
                packs[sku] = ch.pack.name or ""
            k = ch.pack.qty
            cq = lambda v: math.ceil(float(v or 0) / k - 1e-9)  # noqa: E731
            label = (ch.pack.name or _("caixas")).lower()
            if ch.how == "cases" and mixes(u, spec):  # caixas inteiras + peças soltas nas sobras: em unidades
                return (sku, q, (ch.pack.h, ch.pack.w, ch.pack.l), res, _("{name} de {k} un.", name=label, k=k),
                        {"unit": d, "k": k}, "", k, q)
            return (sku, cq(q), (ch.pack.h, ch.pack.w, ch.pack.l), cq(res), _("{name} de {k} un.", name=label, k=k),
                    None, "", k, q)
        if u.pack is not None and ch.how == "units":
            return (sku, q, d, res, "", None, _("em unidades soltas: a embalagem {name} não cabe na bin",
                                                   name=u.pack.name or _("caixa")))
    why = loose_reason(p, bt.store_as if bt is not None else "units", mode, branch) if bt is not None else None
    if why:
        return (sku, q, d, res, "", None, _("em unidades soltas: {why}", why=why))
    return (sku, q, d, res)


def _unit_mode(db: Session, branch=None) -> str:
    """Modo de unitização do desenho: o da filial do endereço ou, sem endereço, o mais amplo entre as filiais."""
    from services.packaging import branch_mode, scope_mode

    return branch_mode(db, branch) if branch else scope_mode(db, None)


NO_VAO = object()  # o nível da bin não é conhecido (desenho avulso)


def _top(bt, vao) -> Optional[float]:
    """Altura útil de uma bin aberta em cima no nível de vão `vao`: a mesma conta da capacidade do conteúdo
    (bin_optimizer.open_height: até o vão e até o máximo do tipo; sem os dois, a borda)."""
    from services.bin_content_service import open_top_height

    return open_top_height(bt, vao) or _f(bt.height)


def pack_looks(db: Session, arr, packs: dict, products: dict) -> None:
    """Aparência 3D das caixas: cada SKU guardado em embalagens leva a do modelo dela (a embalagem do produto tem o
    nome = código do modelo); sem modelo, a automática pelo nome (caixa de papelão quando nada combina)."""
    from models import PackagingModel
    from services.appearance import look_of, pack_look

    if arr is None or not packs:
        return
    names = {n for n in packs.values() if n}
    models = {m.code: m for m in db.scalars(select(PackagingModel).where(PackagingModel.code.in_(names)))} if names else {}
    cache: dict = {}
    for it in arr.items:
        name = packs.get(it.sku)
        if name is None or it.loose or not it.unit:
            continue
        if name not in cache:
            m = models.get(name)
            if m is not None:
                cache[name] = pack_look(m)
            else:
                d = (it.dims[1], it.dims[0], it.dims[2]) if it.dims else (0, 0, 0)  # (largura, altura, comprimento)
                cache[name] = look_of("pack", "", None, d, name)
        it.look = cache[name]


def _arrange_bt(bt, data, rotation, seq=None, combine: bool = True, vao=NO_VAO):
    bdims = (_f(bt.height), _f(bt.width), _f(bt.length)) if bt and None not in (bt.height, bt.width, bt.length) else None
    # bin aberta em cima: a carga só passa da borda com o máximo acima da borda do tipo — até ele e, com o nível
    # conhecido (`vao`), até o vão (a mesma altura da capacidade do conteúdo). Sem o máximo, para na borda; o palete
    # fechado sobe até o vão (nível desconhecido: o quanto precisar)
    top, free = None, False
    if bt is not None and bt.open_top and bdims:
        if bt.over_cm or vao is not NO_VAO:
            top = _top(bt, None if vao is NO_VAO else vao)
        elif (bt.store_as or "units") == "pallet":
            free = True
    arr = arrange(bt.code if bt else "?", bdims, data, rotation, open_top=free or (top is not None and top > _f(bt.height)), top=top,
                  combine=combine)
    arr.parent = parent_info(bt, seq)
    return arr


def full_items(bt, items: list, products: dict, mode: str, branch=None, vao=NO_VAO) -> list:
    """Lotação máxima: as quantidades que enchem a bin (a mesma capacidade da conta do conteúdo — encaixe, vão do nível,
    peso máximo, caixas e peças soltas). Um SKU: a capacidade dele; vários: todos sobem na mesma proporção até a bin
    ficar em 100%. SKU sem capacidade conhecida fica como está; a reserva do plano sai."""
    import math

    from services.bin_content_service import _caps
    from services.packaging import ANY

    if bt is None:
        return items
    ctx = (mode, ANY if branch is None else branch, None if vao is NO_VAO else vao)
    caps = []
    for sku, q, *_r in items:
        p = products.get(sku)
        caps.append(_caps(p, bt, None, ctx) if p is not None else None)
    fill = sum(float(it[1]) / c for it, c in zip(items, caps) if c)
    if not fill:
        return items
    return [(it[0], math.floor(float(it[1]) / fill + 1e-9) if c else it[1]) for it, c in zip(items, caps)]


def _lane_of(bt, p, mode: str, branch, rotation: str, combine: bool):
    """(faixa mínima da frente para n unidades, unidades que cabem em w cm) de um SKU no espaço do nível direto: o mesmo
    cálculo do planejamento e da ocupação (direct_store.lane_width). None = sem medidas."""
    import math

    from services.bin_optimizer import Params, capacity
    from services.direct_store import DLevel, _spec, lane_width
    from services.packaging import ANY, unit_of

    u = unit_of(p, 0, mode, ANY if branch is None else branch) if p is not None else None
    if u is None or not u.has_dims:
        return None
    lv = DLevel((), 0, _f(bt.width), _f(bt.length), _f(bt.height))
    prm = Params(fill_limit=1.0, rotation=rotation, combine=combine, volume_cap=False)
    return (lambda n: lane_width(u, float(n), lv, prm)), (lambda w: int(capacity(u, _spec(lv, math.floor(w + 1e-6)), prm)))


def _share_lanes(lanes: list, qtys: list, front: float, top: float) -> Optional[list]:
    """As faixas de cada SKU com todos na mesma proporção da quantidade: a maior, até `top` (1 = a quantidade toda), em
    que elas cabem lado a lado na `front`, com ao menos uma unidade de cada. None = nem uma de cada cabe."""
    import math

    def widths(f: float) -> Optional[list]:
        ws = [ln[0](max(1, math.floor(q * f + 1e-9))) for q, ln in zip(qtys, lanes)]
        return ws if None not in ws and sum(ws) <= front + 1e-6 else None

    best = widths(top) or widths(0.0)
    if best is None or best == widths(top):
        return best
    lo, hi = 0.0, top
    for _i in range(30):
        mid = (lo + hi) / 2
        ws = widths(mid)
        if ws is None:
            hi = mid
        else:
            lo, best = mid, ws
    return best


def full_lanes(bt, items: list, products: dict, mode: str, branch, rotation: str, combine: bool) -> list:
    """Lotação máxima de um endereço direto com vários SKUs: todos na mesma proporção do saldo, a maior em que as faixas
    deles cabem lado a lado na frente, e cada faixa cheia. Se nem uma unidade de cada cabe lado a lado, ou falta medida
    de algum, vale a conta de `full_items`."""
    lanes = [_lane_of(bt, products.get(it[0]), mode, branch, rotation, combine) for it in items]
    qtys, front = [float(it[1]) for it in items], _f(bt.width)
    ws = None
    if None not in lanes and all(q > 0 for q in qtys):  # acima de `top`, um dos SKUs já não cabe nem sozinho
        ws = _share_lanes(lanes, qtys, front, min(ln[1](front) / q for q, ln in zip(qtys, lanes)))
    if ws is None:
        return full_items(bt, items, products, mode, branch)
    return [(it[0], ln[1](w)) for it, ln, w in zip(items, lanes, ws)]


def _arrange_lanes(bt, items: list, products: dict, mode: str, branch, rotation: str, combine: bool, packs=None):
    """Endereço de nível direto na estrutura com vários SKUs: cada um na sua faixa da frente, lado a lado e com a
    profundidade toda, para nenhum ficar atrás do outro. A faixa é a mínima para a quantidade; quando as faixas não
    cabem na frente, ela é repartida na mesma proporção das quantidades e o que não cabe é apontado."""
    from services.packing import PALETTE

    front = _f(bt.width)
    lanes = [_lane_of(bt, products.get(it[0]), mode, branch, rotation, combine) for it in items]
    qtys = [float(it[1]) + float((it[2] if len(it) > 2 else 0) or 0) for it in items]
    known = [i for i, ln in enumerate(lanes) if ln is not None and qtys[i] > 0]
    kept = dict(zip(known, _share_lanes([lanes[i] for i in known], [qtys[i] for i in known], front, 1.0) or []))
    out, x0 = None, 0.0
    for i, (sku, q, *res) in enumerate(items):
        p, r = products.get(sku), (res[0] if res else 0) or 0
        room = max(front - x0 - sum(w for k, w in kept.items() if k > i), 0.01)  # sem a faixa dos próximos
        w = min((lanes[i][0](qtys[i]) if lanes[i] else None) or room, room)
        sub = space_type((w, bt.length, bt.height))
        arr = _arrange_bt(sub, [_item(sub, p, sku, q, r, mode, branch, packs)], rotation, None, combine)
        end = x0
        for it in arr.items:
            it.boxes = [(round(x + x0, 3), *b) for x, *b in it.boxes]
            end = max([end, *(b[0] + b[3] for b in it.boxes)])
        x0 = end
        if out is None:
            out = arr
        else:
            out.items += arr.items
    out.code, out.dims = bt.code, (_f(bt.height), front, _f(bt.length))
    for i, it in enumerate(out.items):
        it.color = PALETTE[i % len(PALETTE)]
    return out


def _tok(item) -> str:
    """(SKU, qtd[, reserva]) -> 'SKU:qtd' ou 'SKU:qtd+reserva' (reserva = espaço planejado além do saldo)."""
    sku, q = item[0], item[1]
    r = item[2] if len(item) > 2 else 0
    return f"{sku}:{float(q):g}" + (f"+{float(r):g}" if r else "")


def _parse_tok(tok: str):
    sku, _x, q = tok.rpartition(":")
    if not sku:
        return None
    q, _x, r = q.replace(",", ".").partition("+")
    try:
        return (sku, float(q), float(r or 0))
    except ValueError:
        return None


def space_type(space: tuple, code: str = "") -> BinType:
    """O espaço de um nível direto na estrutura (largura da faixa da frente, profundidade, vão), em cm, no papel de
    bin para o desenho do arranjo: fechada em cima (a altura já é o vão) e guarda unidades ou caixas, como no
    planejamento do direto (direct_store). Não é gravado."""
    from decimal import Decimal

    w, l, h = (Decimal(str(round(float(v), 4))) for v in space)
    return BinType(id=0, code=code or _("Direto na estrutura"), name="", height=h, width=w, length=l,
                   store_as="both", open_top=False)


def _space(values) -> Optional[tuple]:
    """(largura, profundidade, vão) em cm, ou None se não forem três medidas positivas."""
    try:
        v = tuple(float(x) for x in values or ())
    except (TypeError, ValueError):
        return None
    return v if len(v) == 3 and all(0 < x < float("inf") for x in v) else None


def _space_q(request: Request) -> Optional[tuple]:
    """Parâmetro `space` da URL ("largura,profundidade,vão"): o desenho de um nível direto na estrutura."""
    return _space((request.query_params.get("space") or "").split(","))


def bin_arrangement(db: Session, bin_type_id: int, items: list[tuple[str, float]], rotation: str = "upright",
                    seq: Optional[int] = None, combine: bool = True, vao=NO_VAO, branch: Optional[int] = None,
                    full: bool = False, space: Optional[tuple] = None):
    """items = [(SKU, qtd)] -> BinArrangement (dimensões vindas do cadastro, ou do espaço do nível direto)."""
    bt = space_type(space) if space else db.get(BinType, bin_type_id)
    if bt is None:
        return None
    skus = [i[0] for i in items]
    prods = {p.sku: p for p in db.scalars(select(Product).where(Product.sku.in_(skus)))} if skus else {}
    data = []
    mode = _unit_mode(db, branch)
    lanes = bool(space) and len(items) > 1  # direto na estrutura: os SKUs lado a lado
    if full:  # lotação máxima
        items = full_lanes(bt, items, prods, mode, branch, rotation, combine) if lanes \
            else full_items(bt, items, prods, mode, branch, vao)
    packs: dict = {}
    if lanes:
        arr = _arrange_lanes(bt, items, prods, mode, branch, rotation, combine, packs)
        pack_looks(db, arr, packs, prods)
        return arr
    for sku, q, *res in items:
        data.append(_item(bt, prods.get(sku), sku, q, res[0] if res else 0, mode, branch, packs, vao))
    arr = _arrange_bt(bt, data, rotation, seq, combine, vao)
    pack_looks(db, arr, packs, prods)
    return arr


def _vao_q(request: Request):
    """Parâmetro `vao` da URL: ausente = nível desconhecido; vazio = nível sem vão (a carga para na borda)."""
    if "vao" not in request.query_params:
        return NO_VAO
    try:
        return float(request.query_params["vao"].replace(",", "."))
    except ValueError:
        return None


@router.get("/3d")
def view_3d(request: Request, bt: int = 0, rot: str = "upright", title: str = "", mix: str = "1",
            db: Session = Depends(get_db)):
    items = []
    for raw in request.query_params.getlist("i"):
        t = _parse_tok(raw)
        if t:
            items.append(t)
    m = re.search(r"#(\d+)", title or "")
    arr = bin_arrangement(db, to_int(bt) or 0, items, "any" if rot == "any" else "upright", int(m.group(1)) if m else None,
                          mix != "0", _vao_q(request), to_int(request.query_params.get("br")),
                          request.query_params.get("full") == "1", _space_q(request))
    if arr is None:
        return render(request, "packing/view3d.html", status_code=404, arr=None, data="null", title=title, svg="")
    return render(request, "packing/view3d.html", arr=arr, data=json.dumps(arr.as_json()).replace("<", "\\u003c"), title=title,
                  svg=svg_mini(arr, 160), rot=rot, mix=mix, full=request.query_params.get("full") == "1")


@router.get("/data")
def arrangement_data(request: Request, bt: int = 0, rot: str = "upright", title: str = "", mix: str = "1",
                     db: Session = Depends(get_db)):
    """O arranjo de /packing/3d em JSON (para desenhar o 3D dentro de outra tela)."""
    from fastapi.responses import JSONResponse

    items = [t for t in map(_parse_tok, request.query_params.getlist("i")) if t]
    m = re.search(r"#(\d+)", title or "")
    arr = bin_arrangement(db, to_int(bt) or 0, items, "any" if rot == "any" else "upright", int(m.group(1)) if m else None,
                          mix != "0", _vao_q(request), to_int(request.query_params.get("br")),
                          request.query_params.get("full") == "1", _space_q(request))
    if arr is None or not arr.dims:
        return JSONResponse({"error": _("Tipo de bin sem dimensões.")}, status_code=404)
    size = to_int(request.query_params.get("size"))
    # o desenho 2D e os textos vão junto: quem troca para a lotação máxima redesenha sem recarregar a página
    return {**arr.as_json(), "svg": svg_mini(arr, min(size or 130, 400)), "texts": _texts(arr)}


MANY_BINS = 400  # bins por pedido das embalagens na planta (uma estante, sob demanda)
MANY_BOXES = 30000  # caixas/unidades no total: acima disso, as bins seguintes ficam sem desenho (e o 3D avisa)


@router.post("/many")
async def arrangement_many(request: Request, db: Session = Depends(get_db)):
    """Embalagens na planta 3D, sob demanda: o arranjo de várias bins de uma vez (as de uma estante).
    {rot, mix, br, bins: [{bt, seq, vao?, space?, i: [[SKU, qtd], ...]}]} -> {bins: [arranjo | null], boxes, capped}.
    `space` = [largura, profundidade, vão] de um endereço de nível direto na estrutura, no lugar do tipo de bin."""
    body = await request.json()
    rot = "any" if body.get("rot") == "any" else "upright"
    combine = body.get("mix") not in (False, 0, "0")
    branch = to_int(body.get("br"))
    out, total, capped = [], 0, False
    for b in (body.get("bins") or [])[:MANY_BINS]:
        items = []
        for row in b.get("i") or []:
            try:
                sku, q = str(row[0]), float(row[1])
            except (TypeError, ValueError, IndexError):
                continue
            if q > 0:
                items.append((sku, q))
        if capped or not items:
            out.append(None)
            continue
        vao = NO_VAO if "vao" not in b else (None if b.get("vao") in (None, "") else float(b["vao"]))
        arr = bin_arrangement(db, to_int(b.get("bt")) or 0, items, rot, to_int(b.get("seq")), combine, vao, branch,
                              space=_space(b.get("space")))
        if arr is None or not arr.dims:
            out.append(None)
            continue
        n = sum(len(i.boxes) for i in arr.items)
        if total + n > MANY_BOXES:
            capped = True
            out.append(None)
            continue
        total += n
        out.append(arr.as_json())
    return {"bins": out, "boxes": total, "capped": capped, "limit": MANY_BOXES}


def _texts(arr) -> dict:
    """Texto de cada SKU no desenho (caixas + peças soltas do mesmo SKU: os dois juntos)."""
    out: dict = {}
    for i in arr.items:
        out[i.sku] = f"{out[i.sku]} + {i.text}" if i.sku in out else i.text
    return out


class Arranger:
    """Calcula arranjos em lote para uma tela (carrega tipos e produtos uma vez)."""

    def __init__(self, db: Session, rotation: str = "upright", combine: bool = True):
        from urllib.parse import urlencode

        self._urlencode = urlencode
        self.db = db
        self.rotation = "any" if rotation == "any" else "upright"
        self.combine = bool(combine)  # orientações combinadas; False = padrão (grade simples)
        self.types = {t.id: t for t in db.scalars(select(BinType))}
        self.products: dict[str, Product] = {}
        self.unit_mode = _unit_mode(db)  # quem souber a filial do escopo pode trocar (restringir)
        self._modes: dict = {}

    def _mode(self, branch: int) -> str:
        if branch not in self._modes:
            self._modes[branch] = _unit_mode(self.db, branch)
        return self._modes[branch]

    def _load(self, skus):
        missing = [s for s in skus if s not in self.products]
        for i in range(0, len(missing), 900):
            for p in self.db.scalars(select(Product).where(Product.sku.in_(missing[i:i + 900]))):
                self.products[p.sku] = p

    def view(self, type_id: int, items: list[tuple[str, float]], title: str = "", size: int = 46,
             seq: Optional[int] = None, vao=NO_VAO, branch: Optional[int] = None, full: bool = False,
             space: Optional[tuple] = None) -> dict:
        """{'svg', 'url', 'texts': {sku: texto}, 'overflow': bool, 'above': cm acima da borda (bin aberta) | None,
        'over_max': máximo acima da borda do tipo}. `space` (largura, profundidade, vão): o espaço de um nível direto
        na estrutura no lugar do tipo de bin."""
        self._load([i[0] for i in items])
        bt = space_type(space) if space else self.types.get(type_id)
        data = []
        mode = self._mode(branch) if branch else self.unit_mode
        if space and len(items) > 1:  # direto na estrutura: os SKUs lado a lado
            shown = full_lanes(bt, items, self.products, mode, branch, self.rotation, self.combine) if full else items
            arr = _arrange_lanes(bt, shown, self.products, mode, branch, self.rotation, self.combine)
        else:
            shown = full_items(bt, items, self.products, mode, branch, vao) if full else items
            for sku, q, *res in shown:
                data.append(_item(bt, self.products.get(sku), sku, q, res[0] if res else 0, mode, branch, vao=vao))
            arr = _arrange_bt(bt, data, self.rotation, seq, self.combine, vao)
        q = [("bt", 0 if space else type_id), ("rot", self.rotation), ("title", title)] \
            + ([("space", ",".join(f"{float(v):g}" for v in space))] if space else []) + ([] if self.combine else [("mix", "0")]) \
            + ([] if vao is NO_VAO else [("vao", "" if vao is None else f"{vao:g}")]) + ([("br", branch)] if branch else []) + ([("full", "1")] if full else []) \
            + [("i", _tok(i)) for i in items]
        return {"svg": svg_mini(arr, size) if arr.ok else "", "url": "/packing/3d?" + self._urlencode(q),
                "texts": _texts(arr), "overflow": any(i.overflow for i in arr.items), "ok": arr.ok,
                "above": round(arr.load_h - float(bt.height), 1) if arr.load_h and bt is not None and bt.height else None,
                "over_max": _f(bt.over_cm) if bt is not None else None}


def case_url(title: str, rotation: str, bins: list[tuple], combine: bool = True, vao=NO_VAO) -> str:
    """bins = [(lado 'before'|'after', tipo, rótulo, [(SKU, qtd)])] -> URL da tela de detalhe do caso. `vao`: o vão do
    nível do endereço (o mesmo para todas as bins)."""
    from urllib.parse import urlencode

    q = [("title", title), ("rot", "any" if rotation == "any" else "upright")] + ([] if combine else [("mix", "0")]) \
        + ([] if vao is NO_VAO else [("vao", "" if vao is None else f"{vao:g}")])
    for side, t, label, items in bins:
        q.append(("b", f"{side}|{t}|{label}|" + ";".join(_tok(i) for i in items)))
    return "/packing/case?" + urlencode(q)


def bin_card(arranger: "Arranger", type_id: int, label: str, items: list, seq: Optional[int] = None,
             vao=NO_VAO) -> dict:
    """Uma bin da tela do caso: arranjo, desenho 2D e dados do 3D. items = [(SKU, qtd[, reserva])]. `vao`: o vão do nível
    onde ela está."""
    items = [i for i in items if (i[1] or 0) > 0 or (len(i) > 2 and i[2])]
    bt = arranger.types.get(type_id)
    arranger._load([i[0] for i in items])
    data = []
    packs: dict = {}
    for sku, q, *res in items:
        data.append(_item(bt, arranger.products.get(sku), sku, q, res[0] if res else 0, arranger.unit_mode, packs=packs,
                          vao=vao))
    arr = _arrange_bt(bt, data, arranger.rotation, seq, arranger.combine, vao)
    pack_looks(arranger.db, arr, packs, arranger.products)
    return {"label": label, "arr": arr, "svg": svg_mini(arr, 150) if arr.ok and (items or arr.parent) else "",
            "json": json.dumps(arr.as_json()) if arr.dims else "null", "empty": not items}


def section(sid: str, label: str, icon: str, bins: Optional[list], note: str = "", empty: str = N_("Nenhuma bin.")) -> dict:
    """Bloco do acordeão da tela do caso. bins None = sem mudança."""
    return {"id": sid, "label": label, "icon": icon, "bins": bins or [], "unchanged": bins is None, "note": note,
            "empty": empty}


@router.get("/case")
def view_case(request: Request, title: str = "", rot: str = "upright", mix: str = "1", db: Session = Depends(get_db)):
    """Detalhe de um caso a partir das bins na URL (antes e depois), cada uma em 2D e 3D."""
    arranger = Arranger(db, rot, mix != "0")
    sides = {"before": [], "after": []}
    for raw in request.query_params.getlist("b"):
        parts = raw.split("|", 3)
        if len(parts) != 4 or parts[0] not in sides:
            continue
        side, t, label, items_raw = parts
        items = [x for x in map(_parse_tok, filter(None, items_raw.split(";"))) if x]
        m = re.search(r"#(\d+)", label)
        sides[side].append(bin_card(arranger, to_int(t) or 0, label, items, int(m.group(1)) if m else None, _vao_q(request)))
    sections = [section("before", _("Antes (hoje)"), "bi-clock-history", sides["before"])]
    if "after" in {r.split("|", 1)[0] for r in request.query_params.getlist("b")}:
        sections.append(section("after", _("Depois (sugestão)"), "bi-arrow-right-circle", sides["after"]))
    return render(request, "packing/case.html", title=title, rot=arranger.rotation, sections=sections, scenarios=None)
