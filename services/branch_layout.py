"""
Planta desenhada de um depósito existente (filial + armazém).

O cadastro só tem endereços (corredor, estante, nível, posição…); a planta diz ONDE cada estante fica. Ela é feita de
FILEIRAS: um retângulo com as estantes de um corredor/rua lado a lado, de um lado dos números (ímpares, pares ou
todos). Cada fileira guarda:
    aisle   corredor/rua dos endereços (ex.: "A")
    side    "odd" (ímpares), "even" (pares) ou "all" (todas as estantes do corredor)
    x, y    canto da fileira na planta (cm; X ao longo do comprimento, Y ao longo da largura, a partir de cima)
    orient  "h" (estantes lado a lado ao longo de X) ou "v" (ao longo de Y)
    rev     a numeração começa na outra ponta
    pos     ordem das posições (bins) em cada nível: "" = segue a numeração das estantes (01 na ponta onde começa a
            1ª estante), "l" = da esquerda para a direita e "r" = da direita para a esquerda, visto do corredor
    face    lado do corredor de acesso: "+" (Y/X maior) ou "-" (Y/X menor)
    depth   profundidade da fileira (cm); bay_w = frente de cada estante sem estrutura cadastrada (cm)
    id      identificador estável da fileira (para o vizinho de frente)
    pair    vizinho de frente: 0 = automático (a fileira mais perto que olha para esta), -1 = nenhum (fileira sozinha)
            ou o id da fileira escolhida
    flow    sentido do corredor: "" = dois sentidos (contra fluxo permitido), "+" = só no sentido crescente de X/Y,
            "-" = só no decrescente (mão única)
    equip   opcional: equipamento que anda no corredor da fileira ("foot", "cart", "jack", "reach", "forklift"); sem
            ele, o padrão das Configurações. Define a largura mínima do corredor na proposta de rearranjo
    bays    opcional: lista fixa das estantes da fileira, na ordem (plantas geradas do projeto de filial nova)
A frente de cada estante vem da estrutura cadastrada (Estruturas nas estantes) ou de bay_w.

Corredores de caminhada: duas fileiras que se olham (mesma orientação, faces opostas, até MAX_AISLE de vão; as mais
perto primeiro, sem uma fileira "atravessar" outra) formam um corredor com o eixo no meio; com o vizinho escolhido à
mão, vale a escolha (qualquer vão). Uma fileira sozinha tem o eixo a LONE_AISLE da face. As pontas do corredor (e as
passagens entre fileiras) são por onde se entra e sai. A distância é o menor caminho pela rede de caminhada
(services/walk_net), que contorna as fileiras e os obstáculos e respeita a mão única dos corredores.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from models import BayStructure, BranchLayout, StorageLocation, StructureType
from services.addressing import scope_filter
from services.layout_service import natural_key
from services.route_sim import Node, dist
from services.site_planner import col_gap, is_floor, run_offsets
from services.i18n import N_, _, fmt_num, tr

PALLET_H = 14.0  # altura do palete de madeira (cm): no "Palete no chão" as bins ficam em cima dele

MAX_AISLE = 600.0  # vão máximo entre duas fileiras que se olham (cm)
LONE_AISLE = 100.0  # eixo do corredor de uma fileira sozinha, a partir da face (cm)
MIN_PASSAGE = 80.0  # vão mínimo entre fileiras para servir de passagem (cm)
END_MARGIN = 60.0  # a saída do corredor fica um pouco além da ponta das fileiras (no corredor transversal)
DEFAULT_BAY_W = 100.0
DEFAULT_DEPTH = 60.0
DEFAULT_PITCH = 50.0  # altura de cada nível quando a estante não tem estrutura (cm)
# áreas só de exibição (não bloqueiam a caminhada), como no projeto de filial nova: setores, faixas reservadas, avenidas
# e o contorno das zonas
AREA_KINDS = {"sector": N_("Setor"), "reserved": N_("Faixa reservada"), "avenue": N_("Avenida"), "zone": N_("Zona"),
              "fence": N_("Cerca de condição")}  # cerca: faixa de temperatura etc. dos endereços dentro (services/climate)
SIDES = {"odd": N_("ímpares"), "even": "pares", "all": "todas"}
# equipamento que anda no corredor (a largura mínima de cada um fica nas Configurações)
EQUIP_LABELS = {"foot": N_("A pé"), "cart": N_("Carrinho de separação"), "jack": N_("Transpaleteira"),
                "reach": N_("Empilhadeira retrátil"), "forklift": N_("Empilhadeira contrabalançada")}


def _num(v, default: float, lo: float = 0.0, hi: float = 1e7) -> float:
    try:
        x = float(str(v).replace(",", "."))
    except (TypeError, ValueError):
        return default
    return min(hi, max(lo, x)) if math.isfinite(x) else default


def parity(bay: str) -> Optional[int]:
    d = re.sub(r"\D", "", bay or "")
    return int(d) % 2 if d else None


def get_layout(db: Session, branch_id: int, warehouse_id: Optional[int]) -> Optional[BranchLayout]:
    stmt = select(BranchLayout).where(BranchLayout.branch_id == branch_id)
    stmt = stmt.where(BranchLayout.warehouse_id.is_(None) if warehouse_id is None else BranchLayout.warehouse_id == warehouse_id)
    return db.scalar(stmt)


@dataclass
class Bay:
    aisle: str
    bay: str
    w: float
    d: Optional[float]
    h: Optional[float]
    levels: Optional[int]
    struct: Optional[StructureType] = None
    base: Optional[float] = None  # altura do 1º nível nesta estante (None = a da estrutura)
    door: Optional[dict] = None  # porta do tipo de estrutura (services/doors.door_of)
    col: float = 0.0  # largura da coluna, por fora da frente útil (structure_kinds.column_of)
    share: Optional[tuple] = None  # vizinhos com a mesma chave dividem a coluna
    pallets: int = 1  # palete no chão: paletes lado a lado na frente (w já é a frente de todos)


def bay_offsets(bs: list, bay_w: float) -> tuple[list[float], float]:
    """Início da frente útil de cada estante da fileira e o comprimento da fileira, com as colunas por fora da frente
    (site_planner.run_offsets; espelho em rowBays de templates/layout/plan.html)."""
    return run_offsets([(b.w or bay_w, b.col, b.share) for b in bs])


def scope_bays(db: Session, branch_id: int, warehouse_id: Optional[int]) -> dict[str, list[Bay]]:
    """Estantes (corredor -> [Bay]) do depósito, com as medidas da estrutura cadastrada quando houver."""
    from services.app_settings import canon

    # códigos equivalentes ("07 = 7" nas Configurações) são a mesma estante; o rótulo é o 1º código visto
    disp_a: dict[str, str] = {}
    pairs: dict[tuple, str] = {}
    for a, b in db.execute(scope_filter(select(StorageLocation.aisle, StorageLocation.bay).distinct(), branch_id, warehouse_id)):
        A, B = (a or "").upper(), (b or "").upper()
        disp_a.setdefault(canon(A), A)
        pairs.setdefault((canon(A), canon(B)), B)
    st = {}
    links: dict[tuple, BayStructure] = {}
    bases: dict[tuple, float] = {}
    stmt = select(BayStructure, StructureType).join(StructureType, StructureType.id == BayStructure.structure_type_id) \
        .where(BayStructure.branch_id == branch_id)
    stmt = stmt.where(BayStructure.warehouse_id.is_(None) if warehouse_id is None else BayStructure.warehouse_id == warehouse_id)
    for bs, t in db.execute(stmt):
        st[(canon(bs.aisle), canon(bs.bay))] = t
        links[(canon(bs.aisle), canon(bs.bay))] = bs
        if bs.first_level_cm is not None:
            bases[(canon(bs.aisle), canon(bs.bay))] = float(bs.first_level_cm)
    from services.doors import door_of
    from services.structure_kinds import column_of, kind_of
    from services.structure_service import front_of, pallets_wide, vaos_of

    door_by_st: dict[int, Optional[dict]] = {}
    col_by_st: dict[int, tuple] = {}
    for t in {t.id: t for t in st.values()}.values():
        k = kind_of(db, t)
        door_by_st[t.id] = door_of(k)
        col_by_st[t.id] = column_of(db, t, k)
    out: dict[str, list[Bay]] = {}
    for (ca, cb), b in pairs.items():
        t, ln = st.get((ca, cb)), links.get((ca, cb))
        a = disp_a[ca]
        out.setdefault(a, []).append(Bay(a, b, front_of(ln, t) if t else 0.0, float(t.depth) if t else None,
                                         float(t.height) if t else None, len(vaos_of(ln, t)) if t else None, t,
                                         bases.get((ca, cb)), door_by_st.get(t.id) if t else None,
                                         *(col_by_st[t.id] if t else (0.0, None)),
                                         pallets=pallets_wide(ln, t) if t else 1))
    for a in out:
        out[a].sort(key=lambda x: natural_key(x.bay))
    return dict(sorted(out.items(), key=lambda kv: natural_key(kv[0])))


def bays_json(bays: dict[str, list[Bay]]) -> dict:
    from services.site_planner import is_floor

    return {a: [{"bay": b.bay, "w": b.w or None, "d": b.d, "p": parity(b.bay),
                 **({"c": b.col} if b.col else {}), **({"k": "-".join(f"{v:g}" for v in b.share)} if b.share else {}),
                 **({"f": 1} if b.struct is not None and is_floor(b.struct.kind) else {}),
                 **({"n": b.pallets} if b.pallets > 1 else {})} for b in bs]
            for a, bs in bays.items()}


POS_ORDERS = ("l", "r")  # posições no nível: da esquerda / da direita, visto do corredor ("" = como as estantes)


def positions_desc(row: dict) -> bool:
    """A posição 01 do nível fica na ponta de X/Y maior? Automático: como as estantes (numeração invertida = sim).
    Visto do corredor (planta com Y para baixo): na fileira horizontal com o corredor em Y maior, a esquerda é X
    menor; com o corredor em Y menor, X maior. Na vertical: corredor em X maior, a esquerda é Y maior; em X menor,
    Y menor."""
    pos = row.get("pos")
    if pos in POS_ORDERS:
        left_is_low = (row.get("orient") != "v") == (row.get("face") != "-")
        return (pos == "l") != left_is_low
    return bool(row.get("rev"))


def row_bays(row: dict, bays: dict[str, list[Bay]]) -> list[Bay]:
    from services.app_settings import canon

    side = row.get("side") or "all"
    ra = (row.get("aisle") or "").upper()
    have = bays.get(ra)
    if have is None:  # "07 = 7": o corredor da fileira pode estar escrito do outro jeito
        have = next((v for k, v in bays.items() if canon(k) == canon(ra)), [])
    if row.get("bays"):  # lista fixa (na ordem dada)
        by = {canon(b.bay): b for b in have}
        out = [by[canon(c)] for c in row["bays"] if canon(c) in by]
    else:
        out = [b for b in have if side == "all" or parity(b.bay) == (1 if side == "odd" else 0)]
    return out[::-1] if row.get("rev") else out


def parse_widths(text: str) -> dict[str, float]:
    """"A=3,5; C=2.8" -> {"A": 350.0, "C": 280.0} (metros -> cm): largura própria de alguns corredores."""
    out = {}
    for part in re.split(r"[;\n]+", text or ""):
        if "=" in part:
            k, v = part.split("=", 1)
            w = _num(v, 0.0, 0, 50)
            if k.strip() and w > 0:
                out[k.strip().upper()] = round(w * 100, 1)
    return out


def auto_layout(bays: dict[str, list[Bay]], mode: str = "aisle", aisle_w: float = 300.0, front: float = 400.0,
                widths: Optional[dict] = None) -> dict:
    """Planta inicial: fileiras horizontais empilhadas, na ordem dos corredores, com a frente (expedição) à esquerda.
    mode "aisle": uma letra por corredor — ímpares de um lado e pares do outro, frente a frente;
    mode "row": uma letra por rua — as ruas em pares (A|B, C|D…) frente a frente.
    widths: largura própria (cm) de alguns corredores, pela letra (no modo "row", a de qualquer uma das duas ruas)."""
    aisle_w = _num(aisle_w, 300.0, 80, 2000)
    widths = {str(k).upper(): _num(v, aisle_w, 80, 5000) for k, v in (widths or {}).items()}
    front = _num(front, 400.0, 0, 10000)
    rows, y = [], 150.0

    def depth_of(bs):
        return max([b.d for b in bs if b.d] or [DEFAULT_DEPTH])

    def length_of(bs):
        return bay_offsets(bs, DEFAULT_BAY_W)[1]

    pairs = []
    names = list(bays)
    if mode == "row":
        for i in range(0, len(names), 2):
            a = names[i]
            b = names[i + 1] if i + 1 < len(names) else None
            pairs.append(((a, "all"), (b, "all") if b else None))
    else:
        for a in names:
            odd = [x for x in bays[a] if parity(x.bay) == 1]
            even = [x for x in bays[a] if parity(x.bay) == 0]
            if odd and even:
                pairs.append(((a, "odd"), (a, "even")))
            else:
                pairs.append(((a, "all"), None))
    for top, bottom in pairs:
        r1 = {"aisle": top[0], "side": top[1]}
        d1 = depth_of(row_bays(r1, bays))
        rows.append({**r1, "x": front, "y": y, "orient": "h", "rev": False, "face": "+", "depth": d1, "bay_w": DEFAULT_BAY_W})
        y += d1 + (widths.get(top[0]) or (widths.get(bottom[0]) if bottom else None) or aisle_w)
        if bottom:
            r2 = {"aisle": bottom[0], "side": bottom[1]}
            d2 = depth_of(row_bays(r2, bays))
            rows.append({**r2, "x": front, "y": y, "orient": "h", "rev": False, "face": "-", "depth": d2,
                         "bay_w": DEFAULT_BAY_W})
            y += d2
        y += 60.0  # costas com costas / folga até a próxima fileira
    for i, r in enumerate(rows):
        r.update(id=i + 1, pair=0, flow="")
    length = max([front + length_of(row_bays(r, bays)) for r in rows] + [front + 500.0]) + 300.0
    width = y + 150.0
    return {"L": round(length), "W": round(width), "rows": rows, "obstacles": [],
            "ref": {"x": 100.0, "y": round(width / 2), "label": _("expedição")}}


def clean(data: dict) -> dict:
    """Valida o JSON vindo do editor (números, limites e campos conhecidos)."""
    L = _num(data.get("L"), 3000, 100, 100000)
    W = _num(data.get("W"), 2000, 100, 100000)
    rows = []
    ids: set[int] = set()
    raw = [r for r in (data.get("rows") or []) if isinstance(r, dict) and str(r.get("aisle") or "").strip()]
    for r in raw:  # id estável (o vizinho de frente aponta para ele); repetido ou ausente ganha um novo
        try:
            rid = int(r.get("id"))
        except (TypeError, ValueError):
            rid = 0
        r["_id"] = rid if rid > 0 and rid not in ids else 0
        ids.add(r["_id"])
    nxt = max(ids | {0}) + 1
    for r in raw:
        if not r["_id"]:
            r["_id"], nxt = nxt, nxt + 1
    valid = {r["_id"] for r in raw}
    for r in raw:
        try:
            pair = int(r.get("pair") or 0)
        except (TypeError, ValueError):
            pair = 0
        pair = pair if pair == -1 or (pair in valid and pair != r["_id"]) else 0
        bl = [str(b).strip().upper()[:20] for b in (r.get("bays") or []) if str(b).strip()][:2000] \
            if isinstance(r.get("bays"), list) else []
        rows.append({"id": r["_id"], "pair": pair, "flow": r.get("flow") if r.get("flow") in ("+", "-") else "",
                     **({"equip": r["equip"]} if r.get("equip") in EQUIP_LABELS else {}),
                     **({"both": True} if r.get("both") else {}),
                     **({"pos": r["pos"]} if r.get("pos") in POS_ORDERS else {}),
                     **({"bays": bl} if bl else {}),
                     "aisle": str(r["aisle"]).strip().upper()[:20],
                     "side": r.get("side") if r.get("side") in SIDES else "all",
                     "x": round(_num(r.get("x"), 0, -L, 2 * L), 1), "y": round(_num(r.get("y"), 0, -W, 2 * W), 1),
                     "orient": "v" if r.get("orient") == "v" else "h", "rev": bool(r.get("rev")),
                     "face": "-" if r.get("face") == "-" else "+",
                     "depth": round(_num(r.get("depth"), DEFAULT_DEPTH, 10, 2000), 1),
                     # (fileira sem corredor da planta pela IA: a frente é o comprimento lido, até 100 m)
                     "bay_w": round(_num(r.get("bay_w"), DEFAULT_BAY_W, 10, 10000), 1)})
    obstacles = []
    for o in data.get("obstacles") or []:
        if isinstance(o, dict):
            obstacles.append({"x": round(_num(o.get("x"), 0, 0, L), 1), "y": round(_num(o.get("y"), 0, 0, W), 1),
                              "w": round(_num(o.get("w"), 100, 1, L), 1), "d": round(_num(o.get("d"), 100, 1, W), 1),
                              "name": str(o.get("name") or _("Obstáculo"))[:60]})
    areas = []
    for a in data.get("areas") or []:
        if isinstance(a, dict):
            ar_ = {"kind": a.get("kind") if a.get("kind") in AREA_KINDS else "sector",
                   "x": round(_num(a.get("x"), 0, 0, L), 1), "y": round(_num(a.get("y"), 0, 0, W), 1),
                   "w": round(_num(a.get("w"), 300, 1, L), 1), "d": round(_num(a.get("d"), 300, 1, W), 1),
                   "name": str(a.get("name") or _("Setor"))[:60]}
            if ar_["kind"] == "fence":
                from services.climate import clean_fence

                ar_.update(clean_fence(a))
            areas.append(ar_)
    ref = data.get("ref") or {}
    out_ref = {"x": round(_num(ref.get("x"), 100, 0, L), 1), "y": round(_num(ref.get("y"), W / 2, 0, W), 1),
               "label": str(ref.get("label") or _("expedição"))[:60]}
    # referência presa a uma área: fica no centro dela (e anda junto quando a área muda)
    ar = next((a for a in areas if ref.get("area") and a["name"] == str(ref["area"])[:60]), None)
    if ar is not None:
        out_ref.update(area=ar["name"], x=round(min(L, ar["x"] + ar["w"] / 2), 1), y=round(min(W, ar["y"] + ar["d"] / 2), 1))
    return {"L": L, "W": W, "rows": rows, "obstacles": obstacles, "areas": areas, "ref": out_ref}


@dataclass
class PlacedBay:
    bay: Bay
    row: int
    x: float
    y: float
    w: float
    d: float
    along: float  # centro ao longo do corredor
    gx: float  # ponto de parada (na face, no centro da estante)
    gy: float


@dataclass
class Corridor:
    index: int
    orient: str
    center: float
    width: float
    ends: tuple
    lo: float
    hi: float
    flow: int = 0  # 0 = dois sentidos; +1 / -1 = mão única (sentido crescente / decrescente de X ou Y)
    rows: list = field(default_factory=list)  # índices das fileiras do corredor
    covered: list = field(default_factory=list)  # trechos (ao longo) com fileiras


@dataclass
class Geometry:
    data: dict
    bays: dict[str, list[Bay]]
    placed: dict[tuple, PlacedBay] = field(default_factory=dict)  # (corredor, estante) -> posição
    corridors: list[Corridor] = field(default_factory=list)
    nodes: dict[tuple, Node] = field(default_factory=dict)
    row_rects: list[tuple] = field(default_factory=list)  # (x, y, w, d, row)
    unplaced: list[str] = field(default_factory=list)  # "A (ímpares)…" sem fileira
    dup: list[str] = field(default_factory=list)  # estantes em mais de uma fileira
    pairs: list[tuple] = field(default_factory=list)  # (fileira, fileira, vão em cm, manual?) frente a frente
    back_nodes: dict[tuple, Node] = field(default_factory=dict)  # paradas na face de trás (pega pelos dois lados)
    back_addrs: Optional[set] = None  # endereços com as bins no fundo (atendidos pela face de trás)
    warn: list[str] = field(default_factory=list)
    net: object = None  # rede de caminhada (services/walk_net.WalkNet)
    doors: list = field(default_factory=list)  # portas de giro: {"bay", "pts" (áreas varridas), "hit" (no que bate)}
    added: list = field(default_factory=list)  # corredores com fileira automática (fora da planta salva): fill_missing

    @property
    def ref(self) -> dict:
        return self.data["ref"]

    def ref_node(self) -> Node:
        return Node(key="REF", gx=self.ref["x"], gy=self.ref["y"], net=self.net)

    def node(self, aisle: str, bay: str, address: Optional[str] = None) -> Optional[Node]:
        """Parada da estante; com `address` e pega pelos dois lados, a da face de trás quando as bins do endereço
        ficam no fundo (ver mark_back)."""
        from services.app_settings import canon

        if not hasattr(self, "_cidx"):
            self._cidx = {(canon(a), canon(b)): n for (a, b), n in self.nodes.items()}
            self._bidx = {(canon(a), canon(b)): n for (a, b), n in self.back_nodes.items()}
        k = (canon(aisle or ""), canon(bay or ""))
        if address and self.back_addrs and address in self.back_addrs and k in self._bidx:
            return self._bidx[k]
        return self._cidx.get(k)


def _edge(r: dict, length: float) -> tuple[float, float, float]:
    """(coordenada da face, início e fim ao longo) da fileira."""
    if r["orient"] == "h":
        e = r["y"] + r["depth"] if r["face"] == "+" else r["y"]
        return e, r["x"], r["x"] + length
    e = r["x"] + r["depth"] if r["face"] == "+" else r["x"]
    return e, r["y"], r["y"] + length


def _pairs(rows: list, info: list) -> list[tuple]:
    """Fileiras frente a frente: (i, j, vão, centro do corredor, manual?). Primeiro as escolhidas à mão; depois as mais
    perto, sem que uma fileira forme corredor com outra que está atrás de uma vizinha já aceita (o trecho em comum
    não pode repetir)."""
    cands = []
    for k, (ri, r, e, a0, a1) in enumerate(info):
        for rj, s_, e2, b0, b1 in info[k + 1:]:
            if s_["orient"] != r["orient"] or s_["face"] == r["face"]:
                continue
            gap = (e2 - e) if r["face"] == "+" else (e - e2)
            o0, o1 = max(a0, b0), min(a1, b1)
            manual = r.get("pair") == s_.get("id") or s_.get("pair") == r.get("id")
            if manual:
                if gap >= 0:
                    cands.append((0, gap, ri, rj, o0, o1, (e + e2) / 2))
                continue
            if r.get("pair") or s_.get("pair") or o1 - o0 <= 0 or not 0 <= gap <= MAX_AISLE:
                continue  # quem escolheu o vizinho (ou "nenhum") não entra no automático
            cands.append((1, gap, ri, rj, o0, o1, (e + e2) / 2))
    cands.sort(key=lambda c: (c[0], c[1]))
    taken: dict[int, list] = {}
    out = []
    for auto, gap, ri, rj, o0, o1, c in cands:
        hit = lambda r: any(min(o1, q1) - max(o0, q0) > 1e-6 for q0, q1 in taken.get(r, []))  # noqa: E731
        if auto and (hit(ri) or hit(rj)):
            continue
        taken.setdefault(ri, []).append((o0, o1))
        taken.setdefault(rj, []).append((o0, o1))
        out.append((ri, rj, gap, c, not auto))
    return out


def build(data: dict, bays: dict[str, list[Bay]], with_net: bool = False) -> Geometry:
    g = Geometry(data=data, bays=bays)
    rows = data.get("rows") or []
    info = []
    for ri, r in enumerate(rows):
        bs = row_bays(r, bays)
        offs, cur = bay_offsets(bs, r["bay_w"])  # as colunas ficam por fora da frente útil de cada estante
        for b, at in zip(bs, offs):
            w = b.w or r["bay_w"]
            # profundidade da estrutura cadastrada (alinhada à face do corredor); sem estrutura, a da fileira
            bd = min(b.d, r["depth"]) if b.d else r["depth"]
            off = (r["depth"] - bd) if r["face"] == "+" else 0.0
            if r["orient"] == "h":
                x, y, ww, dd = r["x"] + at, r["y"] + off, w, bd
                along = x + w / 2
                gx, gy = along, (r["y"] + r["depth"] if r["face"] == "+" else r["y"])
            else:
                x, y, ww, dd = r["x"] + off, r["y"] + at, bd, w
                along = y + w / 2
                gx, gy = (r["x"] + r["depth"] if r["face"] == "+" else r["x"]), along
            key = (b.aisle, b.bay)
            if key in g.placed:
                g.dup.append(f"{b.aisle}-{b.bay}")
            else:
                g.placed[key] = PlacedBay(b, ri, x, y, ww, dd, along, gx, gy)
        length = cur or r["bay_w"]
        rw, rd = (length, r["depth"]) if r["orient"] == "h" else (r["depth"], length)
        g.row_rects.append((r["x"], r["y"], rw, rd, ri))
        info.append([ri, r, *_edge(r, length), "front"])
    # pega pelos dois lados: a face de trás também atende um corredor — só se não houver vizinho encostado atrás
    for ri, r in enumerate(rows):
        if not r.get("both"):
            continue
        back = {**r, "face": "-" if r["face"] == "+" else "+", "pair": 0}
        length = info[ri][4] - info[ri][3]
        e, a0, a1 = _edge(back, length)
        blocked = False
        for x, y, w, h, rj in g.row_rects + [(o["x"], o["y"], o["w"], o["d"], -1) for o in data.get("obstacles") or []]:
            if rj == ri:
                continue
            if r["orient"] == "h":
                ov, near_, far_ = min(a1, x + w) - max(a0, x), y, y + h
            else:
                ov, near_, far_ = min(a1, y + h) - max(a0, y), x, x + w
            gap = (near_ - e) if back["face"] == "+" else (e - far_)
            if ov > 0 and -1.0 <= gap < MIN_PASSAGE:
                blocked = True
                break
        if blocked:
            g.warn.append(_("{aisle} {side}: pega pelos dois lados ignorada — há fileira ou obstáculo encostado atrás (menos de {v} m)", aisle=r['aisle'], side=SIDES.get(r['side'], ''), v=f"{MIN_PASSAGE / 100:g}"))
            continue
        info.append([ri, back, e, a0, a1, "back"])
    # corredores: faces que se olham ficam no mesmo; as demais têm o seu (cada face de fileira é uma entrada)
    ent = [(k, r, e, a0, a1) for k, (_ri, r, e, a0, a1, _side) in enumerate(info)]
    parent = list(range(len(info)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    pair_c: dict[int, list] = {}
    for ki, kj, gap, c, manual in _pairs(rows, ent):
        if info[ki][0] == info[kj][0]:
            continue  # as duas faces da mesma fileira
        g.pairs.append((info[ki][0], info[kj][0], gap, manual))
        pair_c.setdefault(ki, []).append((c, gap))
        pair_c.setdefault(kj, []).append((c, gap))
        ra, rb = find(ki), find(kj)
        if ra != rb:
            parent[rb] = ra
    groups: dict[int, list] = {}
    for k, (_ri, _r, _e, a0, a1, _side) in enumerate(info):
        groups.setdefault(find(k), []).append((k, a0, a1))
    ent_corr: dict[tuple, Corridor] = {}  # (fileira, "front"|"back") -> corredor
    for idx, members in enumerate(groups.values()):
        ivs = sorted((a0, a1) for _k, a0, a1 in members)
        lo, hi = ivs[0][0], max(a1 for _a0, a1 in ivs)
        ends, reach = {lo - END_MARGIN, hi + END_MARGIN}, ivs[0][1]
        covered = [[ivs[0][0], ivs[0][1]]]
        for a0, a1 in ivs[1:]:
            if a0 - reach >= MIN_PASSAGE:
                ends.add((a0 + reach) / 2)  # passagem entre fileiras
            if a0 > covered[-1][1]:
                covered.append([a0, a1])
            else:
                covered[-1][1] = max(covered[-1][1], a1)
            reach = max(reach, a1)
        pcs = [pc for k, *_x in members for pc in pair_c.get(k, [])]
        if pcs:
            c = sum(v for v, _g in pcs) / len(pcs)
            wdt = min(gp for _v, gp in pcs)
        else:  # face sozinha: o corredor fica a LONE_AISLE dela
            k0 = members[0][0]
            e, rf = info[k0][2], info[k0][1]
            c = e + (LONE_AISLE if rf["face"] == "+" else -LONE_AISLE)
            wdt = 2 * LONE_AISLE
        mrows = [info[k][0] for k, *_x in members]
        flow = next((rows[ri].get("flow") for ri in mrows if rows[ri].get("flow") in ("+", "-")), "")
        cor = Corridor(idx, rows[mrows[0]]["orient"], c, wdt, tuple(sorted(ends)), lo, hi,
                       {"+": 1, "-": -1}.get(flow, 0), mrows, [tuple(v) for v in covered])
        g.corridors.append(cor)
        for k, *_x in members:
            ent_corr[(info[k][0], info[k][5])] = cor
    _check_doors(g)
    if with_net:
        g.net = _net(g)

    def tg_of(cor):
        if cor.orient == "h":
            return lambda along, cross, w, d: (along, cross, w, d)
        return lambda along, cross, w, d: (cross, along, w, d)

    for key, p in g.placed.items():
        cor = ent_corr[(p.row, "front")]
        dr = p.bay.door
        g.nodes[key] = Node(key=f"{key[0]}-{key[1]}", gx=p.gx, gy=p.gy, zone=cor.index, aisle=0, along=p.along,
                            cross=cor.center, ends=cor.ends, to_global=tg_of(cor), corridor=cor.index, net=g.net,
                            door=(f"{key[0]}-{key[1]}", dr["time"]) if dr and dr.get("time") else None)
        bc = ent_corr.get((p.row, "back"))
        if bc is not None:  # pega pelos dois lados: parada também na face de trás (para as bins do fundo)
            r = rows[p.row]
            if r["orient"] == "h":
                bx, by = p.along, (r["y"] if r["face"] == "+" else r["y"] + r["depth"])
            else:
                bx, by = (r["x"] if r["face"] == "+" else r["x"] + r["depth"]), p.along
            g.back_nodes[key] = Node(key=f"{key[0]}-{key[1]} (fundo)", gx=bx, gy=by, zone=bc.index, aisle=0, along=p.along,
                                     cross=bc.center, ends=bc.ends, to_global=tg_of(bc), corridor=bc.index, net=g.net)
    # estantes sem fileira
    for a, bs in bays.items():
        miss = [b for b in bs if (a, b.bay) not in g.placed]
        if miss:
            odd = [b for b in miss if parity(b.bay) == 1]
            even = [b for b in miss if parity(b.bay) == 0]
            other = len(miss) - len(odd) - len(even)
            parts = [_("{len} ímpares", len=len(odd)) if odd else "", f"{len(even)} pares" if even else "",
                     _("{other} sem número", other=other) if other else ""]
            g.unplaced.append(f"{a} ({', '.join(p for p in parts if p)})")
    return g


NARROW_AISLE = 100.0  # cm: corredor mais estreito que isso é avisado


def conflicts(g: "Geometry", limit: int = 12) -> list[str]:
    """Avisos da planta: fileira por cima de obstáculo (pilar, parede…), fileiras sobrepostas e corredor mais estreito
    que NARROW_AISLE entre fileiras frente a frente."""
    rows = g.data.get("rows") or []
    obs = g.data.get("obstacles") or []

    def lbl(ri):
        r = rows[ri]
        return f"{r['aisle']}{ {'odd': _(' ímp.'), 'even': ' pares', 'all': ''}.get(r.get('side'), '') }"

    def inter(a, b):
        return max(0.0, min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])) * max(0.0, min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1]))
    out = []
    rects = g.row_rects
    L, W = g.data.get("L") or 0, g.data.get("W") or 0
    for x, y, w, h, ri in rects:
        if x < -1 or y < -1 or x + w > L + 1 or y + h > W + 1:
            out.append(_("Fileira {row} passa do imóvel (as estantes cadastradas são mais compridas que o desenho?).",
                         row=lbl(ri)))
        hit = [o["name"] for o in obs if inter((x, y, w, h), (o["x"], o["y"], o["w"], o["d"])) > 25.0]
        if hit:
            names = list(dict.fromkeys(hit))
            out.append(_("Fileira {row} passa por cima de: {list}.", row=lbl(ri), list=", ".join(names[:4]) + ("…" if len(names) > 4 else "")))
    for k, a in enumerate(rects):
        for b in rects[k + 1:]:
            if inter(a[:4], b[:4]) > 25.0:
                out.append(_("Fileiras {a} e {b} se sobrepõem.", a=lbl(a[4]), b=lbl(b[4])))
    for i, j, gap, _m in g.pairs:
        if gap < NARROW_AISLE - 1e-6:
            out.append(_("Corredor entre {a} e {b} com {v} m (mais estreito que {min} m).", a=lbl(i), b=lbl(j),
                         v=f"{gap / 100:.2f}", min=f"{NARROW_AISLE / 100:g}"))
    if len(out) > limit:
        out = out[:limit] + [_("… e mais {n} aviso(s).", n=len(out) - limit)]
    return out


def door_hits(g: "Geometry", key: tuple, pb: "PlacedBay") -> Optional[str]:
    """No que a porta de giro da estante bate (rótulo legível) ou None."""
    from services.doors import hits, sample

    door = pb.bay.door
    if not door or door.get("type") != "swing":
        return None
    r = g.data["rows"][pb.row]
    rects = [(x, y, w, d, _("a fileira {aisle}", aisle=g.data["rows"][ri]["aisle"])) for x, y, w, d, ri in g.row_rects
             if ri != pb.row]
    rects += [(o["x"], o["y"], o["w"], o["d"], _("o obstáculo {name}", name=o.get("name") or "")) for o in g.data.get("obstacles") or []]
    ref = g.data.get("ref") or {}
    if ref:
        rects.append((ref["x"] - 20, ref["y"] - 20, 40, 40, _("a referência")))
    hit = hits(sample(pb.x, pb.y, pb.w, pb.d, r["orient"] == "h", r["face"] == "+", door), rects, (g.data["L"], g.data["W"]))
    return _("a parede") if hit == "@wall" else hit


def _check_doors(g: "Geometry") -> None:
    """Portas de giro: a área de abertura de cada estante e o aviso quando bate em algo."""
    from services.doors import sectors

    for key, pb in g.placed.items():
        door = pb.bay.door
        if not door or door.get("type") != "swing":
            continue
        r = g.data["rows"][pb.row]
        hit = door_hits(g, key, pb)
        g.doors.append({"bay": f"{key[0]}-{key[1]}", "hit": hit,
                        "pts": sectors(pb.x, pb.y, pb.w, pb.d, r["orient"] == "h", r["face"] == "+", door)})
        if hit:
            g.warn.append(_("{bay}: a porta bate em {what} ao abrir", bay=f"{key[0]}-{key[1]}", what=hit))


_NET_CACHE: dict[str, object] = {}


def _net(g: Geometry):
    """Rede de caminhada da planta (guardada pela geometria: a mesma planta não é recalculada a cada tela)."""
    import json

    from services.walk_net import CorridorSpec, WalkNet

    d = g.data
    blocks = [tuple(round(v, 1) for v in r[:4]) for r in g.row_rects] + \
        [(o["x"], o["y"], o["w"], o["d"]) for o in d["obstacles"]]
    cors = [(c.index, c.orient, round(c.center, 1), round(c.width, 1), [round(e, 1) for e in c.ends], c.flow,
             [[round(a, 1), round(b, 1)] for a, b in c.covered]) for c in g.corridors]
    key = json.dumps([blocks, cors, d["ref"]["x"], d["ref"]["y"], d["L"], d["W"]])
    hit = _NET_CACHE.get(key)
    if hit is not None:
        return hit
    specs = {}
    for c in g.corridors:
        to_xy = (lambda e, cc=c.center: (e, cc)) if c.orient == "h" else (lambda e, cc=c.center: (cc, e))
        specs[c.index] = CorridorSpec(ends=c.ends, to_xy=to_xy, flow=c.flow, covered=c.covered,
                                      half_width=c.width / 2, orient=c.orient, center=c.center)
    net = WalkNet(blocks, specs, (d["ref"]["x"], d["ref"]["y"]), (d["L"], d["W"]))
    if len(_NET_CACHE) >= 8:
        _NET_CACHE.pop(next(iter(_NET_CACHE)))
    _NET_CACHE[key] = net
    return net


def fill_missing(data: dict, bays: dict[str, list[Bay]], aisle_w: float = 300.0) -> tuple[dict, list[str]]:
    """Estantes sem fileira na planta salva (endereços gerados depois de desenhar a planta, num corredor novo ou fora da
    lista fixa de uma fileira) ganham fileiras automáticas, montadas como na planta inicial (ímpares frente a frente
    com as pares) e postas abaixo das fileiras que já existem; o imóvel cresce se precisar. A planta salva não muda:
    o editor mostra as fileiras novas para conferir e salvar. Volta (planta, corredores que ganharam fileira)."""
    rows = data.get("rows") or []
    placed = {(b.aisle, b.bay) for r in rows for b in row_bays(r, bays)}
    miss = {a: [b for b in bs if (a, b.bay) not in placed] for a, bs in bays.items()}
    miss = {a: bs for a, bs in miss.items() if bs}
    if not miss:
        return data, []

    def far(r):  # até onde a fileira vai em Y
        return r["y"] + (r["depth"] if r["orient"] == "h" else bay_offsets(row_bays(r, bays), r["bay_w"])[1])

    hx = [r["x"] for r in rows if r["orient"] == "h"]
    sub = auto_layout(miss, aisle_w=aisle_w, front=min(hx) if hx else 400.0)
    shift = (max(far(r) for r in rows) + aisle_w - 150.0) if rows else 0.0  # auto_layout começa em y = 150
    nid = max([r["id"] for r in rows] + [0])
    new_rows = []
    for r in sub["rows"]:
        bl = [b.bay for b in row_bays(r, miss)]
        if bl:
            nid += 1
            new_rows.append({**r, "id": nid, "y": round(r["y"] + shift, 1), "bays": bl})
    if not new_rows:
        return data, []
    out = {**data, "rows": rows + new_rows, "L": max(data.get("L") or 0, sub["L"]),
           "W": max(data.get("W") or 0, round(sub["W"] + shift))}
    return out, sorted({r["aisle"] for r in new_rows}, key=natural_key)


def geometry(db: Session, branch_id: int, warehouse_id: Optional[int]) -> Optional[Geometry]:
    lay = get_layout(db, branch_id, warehouse_id)
    if lay is None or not (lay.data or {}).get("rows"):
        return None
    bays = scope_bays(db, branch_id, warehouse_id)
    data, added = fill_missing(clean(lay.data), bays)
    g = build(data, bays, with_net=True)
    g.added = added
    return g


def walk_m(g: Geometry, node: Node) -> float:
    return dist(g.ref_node(), node) / 100.0


def bay_walks(g: Geometry) -> dict[str, float]:
    """Caminhada (m) da referência até a parada de cada estante, pela rede de caminhada da planta (como na posição pela
    saída): {"corredor|estante": m}. Estantes sem caminho até a referência ficam de fora."""
    if g.net is None:
        g.net = _net(g)
    ref, out = g.ref_node(), {}
    for (a, b), n in g.nodes.items():
        n.net = g.net
        try:
            v = dist(ref, n) / 100.0
        except Exception:  # noqa: BLE001 - parada sem ligação à rede
            continue
        if math.isfinite(v):
            out[f"{a}|{b}"] = round(v, 2)
    return out


def svg(g: Geometry, width_px: int = 1000, mark: Optional[dict] = None) -> str:
    """Planta (vista de cima) em cm no viewBox: fileiras com as estantes, corredores, obstáculos e a referência.
    Quem desenha por cima (rotas) usa as mesmas coordenadas em cm. `mark` = {(corredor, estante): (cor, nota)}: pinta
    essas estantes (propostas: estantes recompostas, mudadas de lugar)."""
    d = g.data
    L, W = d["L"], d["W"]
    fs = max(L, W) / 70
    out = [f'<svg class="nk-floor" viewBox="0 0 {L:.0f} {W:.0f}" width="100%" style="max-width:{width_px}px;background:#fbfcfd" '
           f'xmlns="http://www.w3.org/2000/svg" font-family="system-ui,sans-serif">',
           f'<rect x="0" y="0" width="{L:.0f}" height="{W:.0f}" fill="none" stroke="#1f2d33" stroke-width="{fs / 6:.1f}"/>']
    for c in g.corridors:
        if c.orient == "h":
            x, y, w, h = c.lo, c.center - c.width / 2, c.hi - c.lo, c.width
        else:
            x, y, w, h = c.center - c.width / 2, c.lo, c.width, c.hi - c.lo
        out.append(f'<rect x="{x:.0f}" y="{y:.0f}" width="{w:.0f}" height="{h:.0f}" fill="#e3e9ee"/>')
        out += flow_arrows(c, fs)
    out += areas_svg(d.get("areas") or [], fs)
    for o in d["obstacles"]:
        out.append(f'<rect x="{o["x"]:.0f}" y="{o["y"]:.0f}" width="{o["w"]:.0f}" height="{o["d"]:.0f}" fill="#2b2f33" opacity=".85">'
                   f'<title>{_esc(o["name"])}</title></rect>')
    out.append(f'<defs><pattern id="nkPalletB" width="{fs * 0.6:.0f}" height="{fs * 0.6:.0f}" patternUnits="userSpaceOnUse">'
               f'<rect width="{fs * 0.6:.0f}" height="{fs * 0.35:.0f}" fill="#b8864b" fill-opacity=".6"/></pattern></defs>')
    for p in g.placed.values():
        fl = p.bay.struct is not None and is_floor(p.bay.struct.kind)  # palete no chão: tábuas do palete
        mk = (mark or {}).get((p.bay.aisle, p.bay.bay))
        fill = mk[0] if mk else ("url(#nkPalletB)" if fl else "#cfd8df")
        out.append(f'<rect x="{p.x:.0f}" y="{p.y:.0f}" width="{p.w:.0f}" height="{p.d:.0f}" '
                   f'fill="{fill}" stroke="#7b8a95" '
                   f'stroke-width="{fs / 12:.1f}"><title>{_esc(p.bay.aisle)}-{_esc(p.bay.bay)}'
                   f'{_(" · palete no chão") if fl else ""}{(" · " + _esc(mk[1])) if mk and mk[1] else ""}</title></rect>')
        for i in range(1, p.bay.pallets):  # paletes lado a lado: a divisa entre eles
            k = i / p.bay.pallets
            h_ = d["rows"][p.row]["orient"] == "h"
            x1, y1 = (p.x + p.w * k, p.y) if h_ else (p.x, p.y + p.d * k)
            x2, y2 = (x1, p.y + p.d) if h_ else (p.x + p.w, y1)
            out.append(f'<line x1="{x1:.0f}" y1="{y1:.0f}" x2="{x2:.0f}" y2="{y2:.0f}" stroke="#7a5528" stroke-width="{fs / 12:.1f}"/>')
    rows = d["rows"]
    for dr in g.doors:  # área de abertura das portas de giro (vermelha quando bate em algo)
        col = "#d62728" if dr["hit"] else "#7b3fb5"
        for pts in dr["pts"]:
            out.append(f'<polygon points="{" ".join(f"{x:.0f},{y:.0f}" for x, y in pts)}" fill="{col}" fill-opacity=".12" '
                       f'stroke="{col}" stroke-width="{fs / 10:.1f}" stroke-dasharray="{fs / 4:.0f} {fs / 6:.0f}">'
                       f'<title>{_esc(dr["bay"])}{(" — " + _esc(dr["hit"])) if dr["hit"] else ""}</title></polygon>')
    blocks = [rr[:4] for rr in g.row_rects] + [(o["x"], o["y"], o["w"], o["d"]) for o in d["obstacles"]]
    for x, y, w, h, ri in g.row_rects:
        r = rows[ri]
        out.append(f'<rect x="{x:.0f}" y="{y:.0f}" width="{w:.0f}" height="{h:.0f}" fill="none" stroke="#24548c" stroke-width="{fs / 8:.1f}"/>')
        side = {"odd": _(" ímp."), "even": " pares", "all": ""}[r["side"]]
        others = [b_ for k, b_ in enumerate(blocks) if k != ri]
        tx, ty, anchor = label_spot((x, y, w, h), r["orient"], r["aisle"] + side, fs, others, L, W)
        out.append(f'<text x="{tx:.0f}" y="{ty:.0f}" font-size="{fs:.0f}" fill="#24548c" text-anchor="{anchor}" '
                   f'font-weight="600" stroke="#fbfcfd" stroke-width="{fs / 5:.1f}" paint-order="stroke">'
                   f'{_esc(r["aisle"])}{side}</text>')
    ref = d["ref"]
    out.append(f'<circle cx="{ref["x"]:.0f}" cy="{ref["y"]:.0f}" r="{fs * 0.6:.0f}" fill="#d62728"><title>'
               f'{_esc(_("Referência: {label}", label=tr(ref["label"])))}</title></circle>')
    out.append("</svg>")
    return "".join(out)


def areas_svg(areas: list, fs: float) -> list[str]:
    """Setores, faixas reservadas, avenidas e zonas (só exibição), com as cores e os rótulos da planta do projeto de
    filial nova (site_planner.floor_svg)."""
    from services.site_planner import SHAPE_STYLE

    out = []
    for a in areas:
        fill, stroke, dash = SHAPE_STYLE.get(a["kind"], ("none", "#999", ""))
        x, y, w, d = a["x"], a["y"], a["w"], a["d"]
        out.append(f'<rect x="{x:.0f}" y="{y:.0f}" width="{w:.0f}" height="{d:.0f}" fill="{fill}" stroke="{stroke}" '
                   f'stroke-width="{fs / 10:.1f}"' + (f' stroke-dasharray="{fs / 3:.0f} {fs / 5:.0f}"' if dash else "")
                   + f'><title>{_esc(a["name"])}</title></rect>')
        cx, cy = x + w / 2, y + d / 2
        if a["kind"] == "fence":  # cerca de condição: nome e faixa no canto
            from services.climate import fences_of

            rng = fences_of({"areas": [a]})[0].rng.text()
            out.append(f'<text x="{x + fs * 0.3:.0f}" y="{y + fs:.0f}" font-size="{fs * 0.65:.0f}" fill="#0b6f8a">'
                       f'{_esc(a["name"])} · {_esc(rng)}</text>')
            continue
        if a["kind"] == "zone":
            out.append(f'<text x="{x + fs * 0.3:.0f}" y="{y - fs * 0.25 if y > fs else y + fs:.0f}" font-size="{fs * 0.7:.0f}" '
                       f'fill="#4a6a94">{_esc(a["name"])}</text>')
            continue
        rot = f' transform="rotate(-90 {cx:.0f} {cy:.0f})"' if d > w * (1.6 if a["kind"] == "sector" else 1) else ""
        col = {"sector": "#24613a", "reserved": "#8a6d1c"}.get(a["kind"], "#3b5b8c")
        txt = _esc(a["name"]) + (f' · {fmt_num(round(w * d / 1e4, 2))} m²' if a["kind"] == "sector" else "")
        out.append(f'<text x="{cx:.0f}" y="{cy:.0f}" font-size="{fs * 0.7:.0f}" text-anchor="middle" dominant-baseline="middle" '
                   f'fill="{col}"' + (' font-weight="bold"' if a["kind"] == "sector" else "") + f'{rot}>{txt}</text>')
    return out


def label_spot(rect: tuple, orient: str, text: str, fs: float, others: list, L: float, W: float) -> tuple:
    """Onde escrever o rótulo da fileira para ele ficar visível: tenta à esquerda e à direita (fileira horizontal)
    ou acima e abaixo (vertical), depois os outros lados, e fica com o 1º lugar que não cai sobre outra fileira ou
    obstáculo e fica dentro do imóvel (ou, se nenhum servir, o que menos sobrepõe). (x, y da linha de base, âncora)."""
    x, y, w, h = rect
    tw, th = fs * 0.62 * max(1, len(text)), fs
    g = fs * 0.3
    cands = [(x - g - tw, y + h / 2 - th / 2, "end"), (x + w + g, y + h / 2 - th / 2, "start"),
             (x + w / 2 - tw / 2, y - g - th, "middle"), (x + w / 2 - tw / 2, y + h + g, "middle")]
    if orient == "v":
        cands = [cands[2], cands[3], cands[0], cands[1]]
    best = None
    for bx, by, anchor in cands:
        over = sum(max(0.0, min(bx + tw, ox + ow) - max(bx, ox)) * max(0.0, min(by + th, oy + oh) - max(by, oy))
                   for ox, oy, ow, oh in others)
        out = 0.0 if (bx >= 0 and by >= 0 and bx + tw <= L and by + th <= W) else tw * th * 0.5
        score = over + out
        if best is None or score < best[0] - 1e-6:
            best = (score, bx, by, anchor)
        if score <= 0:
            break
    _s, bx, by, anchor = best
    ax = bx + tw if anchor == "end" else bx if anchor == "start" else bx + tw / 2
    return ax, by + th * 0.85, anchor


def flow_arrows(c: Corridor, fs: float) -> list[str]:
    """Setas do sentido de um corredor de mão única (SVG, cm)."""
    if not c.flow:
        return []
    n = max(1, int((c.hi - c.lo) // max(300.0, fs * 8)))
    out, a = [], fs * 0.5
    for k in range(n):
        t = c.lo + (c.hi - c.lo) * (k + 0.5) / n
        tip, back = t + c.flow * a, t - c.flow * a
        if c.orient == "h":
            pts = [(tip, c.center), (back, c.center - a * 0.8), (back, c.center + a * 0.8)]
        else:
            pts = [(c.center, tip), (c.center - a * 0.8, back), (c.center + a * 0.8, back)]
        out.append('<polygon points="' + " ".join(f"{x:.0f},{y:.0f}" for x, y in pts)
                   + _('" fill="#2f6db5" opacity=".75"><title>Mão única</title></polygon>'))
    return out


def _esc(t) -> str:
    return str(t).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


TYPE_PALETTE = ["#4e79a7", "#f28e2b", "#59a14f", "#b07aa1", "#edc948", "#76b7b2", "#ff9da7", "#9c755f", "#e15759",
                "#bab0ac", "#86bcb6", "#d37295"]
STRUCT_PALETTE = ["#24548c", "#2a9d8f", "#8e5ea2", "#c0392b", "#d68910", "#5d6d7e"]


def _lvl(v: str) -> int:
    d = re.sub(r"\D", "", v or "")
    return max(1, int(d)) if d else 1


def level_id(code) -> object:
    """Identidade de um nível na estante: o número ("01" = "1") ou, se não for só número (ex.: "01D1", nível
    dedicado criado acima do 01), o código equivalente."""
    from services.app_settings import canon

    c = str(code or "").strip()
    return int(c) if c.isdigit() else canon(c)


def shelf_info(db: Session, branch_id: int, warehouse_id: Optional[int]) -> dict:
    """Níveis cadastrados das estantes (Capacidade dos níveis): por estante (códigos equivalentes), nível -> vão (cm
    ou None); e por id do nível -> código (para as bins enviadas a um nível extra)."""
    from models import ShelfLevel
    from services.app_settings import canon

    stl = select(ShelfLevel).where(ShelfLevel.branch_id == branch_id)
    stl = stl.where(ShelfLevel.warehouse_id.is_(None) if warehouse_id is None else ShelfLevel.warehouse_id == warehouse_id)
    levels: dict[tuple, dict] = {}
    by_id: dict[int, str] = {}
    direct: set = set()  # (corredor, estante, nível) dos níveis direto na estrutura (sem bin)
    free: set = set()  # os diretos com espaço livre (cada SKU na faixa de que precisa)
    for sl in db.scalars(stl):
        levels.setdefault((canon(sl.aisle or ""), canon(sl.bay or "")), {})[sl.level] = \
            float(sl.height_cm) if sl.height_cm else None
        by_id[sl.id] = sl.level
        if getattr(sl, "direct", False):
            direct.add((canon(sl.aisle or ""), canon(sl.bay or ""), level_id(sl.level)))
            if (getattr(sl, "direct_space", "") or "fixed") == "free":
                free.add((canon(sl.aisle or ""), canon(sl.bay or ""), level_id(sl.level)))
    return {"levels": levels, "by_id": by_id, "direct": direct, "free": free}


def level_stack(st, codes: list, shelf: dict, base: Optional[float] = None, beam: float = 0.0,
                n_levels: Optional[int] = None) -> dict:
    """Níveis de uma estante, de baixo para cima: os da estrutura (1..N), os dos endereços e os cadastrados
    (inclusive reservados e dedicados), sem repetir os equivalentes. O 1º nível começa na altura `base` (a da
    estante ou, sem ela, a da estrutura; 0 = no piso). Cada nível com a base (z) e a altura: o vão cadastrado no nível
    ou, sem ele, o vão útil da estrutura para aquele nível (50 cm sem estrutura). Entre um nível e o de cima, a espessura
    do nível (`beam`, do tipo de estrutura): nada é repartido, a sobra da altura fica acima do último nível. Zona de ouro da pega: o meio do nível dentro da faixa da estrutura.
    `n_levels` = níveis desta estante quando não são os da estrutura (camadas de paletes no chão).
    {"levels": [{"n", "code", "z", "h", "gold"}], "index": {level_id: n}, "h": altura total}."""
    ids: dict = {}
    for c in [c for c in codes if c] + list(shelf):
        ids.setdefault(level_id(c), c)
    def phys(kv):  # ordem física (sempre numérica, qualquer que seja a ordenação de endereços configurada)
        k, c = kv
        if isinstance(k, int):
            return (0, float(k), "")
        m = re.fullmatch(r"(\d+)D(\d+)", str(c).upper())
        if m:  # nível dedicado "01D1": logo acima do 01
            return (0, int(m.group(1)) + int(m.group(2)) / 1000.0, "")
        return (1, 0.0, str(c))

    if st is not None:
        # os níveis dos endereços ocupam os níveis da estrutura de baixo para cima, qualquer que seja o código (A, B…;
        # 10, 20…), como na aplicação da estrutura; os que faltam completam a estrutura e os dedicados ("01D1") ficam
        # logo acima do seu nível
        ded = {k: c for k, c in ids.items() if re.fullmatch(r"\d+D\d+", str(c).upper())}
        main = sorted(((k, c) for k, c in ids.items() if k not in ded), key=phys)
        for i in range(len(main) + 1, (n_levels or st.levels) + 1):
            k = level_id(str(i))
            if k not in ids:
                main.append((k, str(i)))
        order = []
        for item in main:
            order.append(item)
            base_id = item[0]
            order += sorted(((k, c) for k, c in ded.items()
                             if level_id(re.fullmatch(r"(\d+)D\d+", str(c).upper()).group(1)) == base_id), key=phys)
        order += sorted(((k, c) for k, c in ded.items() if (k, c) not in order), key=phys)
    else:
        order = sorted(ids.items(), key=phys)
    if not order:
        order = [(1, "1")]
    vao = {level_id(c): v for c, v in shelf.items() if v}
    n = len(order)
    if base is None:
        base = float(st.first_level_cm or 0) if st is not None else 0.0
    if st is not None:
        H = float(st.height)
        pitch = max(1.0, H - base) / max(1, n_levels or st.levels)
        # vão útil da estrutura (por nível, de baixo para cima) para os níveis sem vão cadastrado; os que passam dos
        # níveis da estrutura (endereços a mais) ficam com o vão útil
        sv = st.vaos()
        for i, (k, _c) in enumerate(order):
            if not vao.get(k):
                vao[k] = sv[i] if i < len(sv) else float(st.level_height)
    else:
        pitch = DEFAULT_PITCH
        H = pitch * n
    gap = float(beam or 0) if st is not None else 0.0  # espessura do nível
    gold = [float(st.golden_from), float(st.golden_to)] if st is not None and st.golden_from is not None \
        and st.golden_to is not None else None
    out, index, acc = [], {}, base
    for i, (k, c) in enumerate(order, start=1):
        h = vao.get(k) or pitch
        mid = acc + h / 2
        out.append({"n": i, "code": c, "z": acc, "h": h, "gold": bool(gold) and gold[0] <= mid <= gold[1]})
        index[k] = i
        acc += h + (gap if vao.get(k) else 0.0)
    top = out[-1]["z"] + out[-1]["h"] if out else acc  # o topo do último nível (sem a espessura de cima)
    return {"levels": out, "index": index, "h": max(H, top), "has_gold": bool(gold)}


def _f3(v) -> Optional[float]:
    return round(float(v), 1) if v is not None else None


def _stock_3d(locs, stock_of: dict, bins_of: dict, types: dict, per_of: Optional[dict] = None,
              tidx: Optional[dict] = None, all_out: bool = False, vaos: Optional[dict] = None) -> dict:
    """Saldos por endereço para o 3D: {endereço: {"cap": litros das bins do endereço (None = sem bin com volume),
    "items": [[SKU, quantidade, litros (None = SKU sem medidas)], ...]}}.
    Com o conteúdo das bins (`per_of` = {endereço id: {(tipo, nº): [[SKU, qtd, litros]]}}), cada bin desenha o que
    guarda: "per" = {"índice do tipo:nº": {"v": litros da bin, "items": [...]}} e "out" = [[SKU, qtd, litros]] o que
    ficou fora das bins (excedente: não é desenhado, só avisado). Sem conteúdo, o saldo é espalhado igual pelas bins."""
    out = {}
    per_of = per_of or {}
    for r in locs:
        its = stock_of.get(r.id)
        if not its:
            continue
        cap = sum(float(types[t].volume or 0) * q for t, q, _s in bins_of.get(r.id, []) if t in types)
        e = {"cap": round(cap, 3) if cap > 0 else None, "items": its}
        if vaos is not None:
            e["vao"] = vaos.get(r.id)  # vão do nível (o arranjo das unidades das bins abertas em cima sobe até ele)
        per = per_of.get(r.id)
        if (per or all_out) and bins_of.get(r.id) and tidx is not None:
            per = per or {}
            e["per"] = {f"{tidx[t]}:{seq}": {"v": float(types[t].volume or 0) or None, "items": rows}
                        for (t, seq), rows in per.items() if t in tidx}
            inside: dict[str, float] = {}
            for rows in per.values():
                for sku, q, *_r in rows:
                    inside[sku] = inside.get(sku, 0.0) + q
            e["out"] = [[sku, round(q - inside.get(sku, 0.0), 4),
                         round(lt * (q - inside.get(sku, 0.0)) / q, 3) if lt is not None and q else None]
                        for sku, q, lt in its if q - inside.get(sku, 0.0) > 1e-6]
        out[r.address] = e
    return out


def stock_row(prod, q) -> list:
    """[SKU, quantidade, litros (None = SKU sem medidas)]: um saldo no formato do 3D."""
    from services.layout_service import unit_volume_l

    uv = unit_volume_l(prod.height, prod.width, prod.length)
    return [prod.sku, float(q), round(uv * float(q), 3) if uv is not None else None]


def bin_cap_rows(db: Session, branch_id: int, vaos: dict, btypes: dict):
    """Função (produto, tipo, endereço id) -> (unidades que cabem numa bin, kg máx. quando o peso limita, unidades
    pelo encaixe quando o peso limita): a capacidade usada na ocupação das bins do 3D."""
    from services.bin_content_service import _caps, cap_limit
    from services.packaging import branch_mode, run_mode

    umode = run_mode(branch_mode(db, branch_id), None)
    cap_of: dict[tuple, tuple] = {}

    def cap_row(prod, tid, lid):
        cmode = (umode, branch_id, vaos.get(lid))
        k = (prod.id, tid, cmode[2])
        if k not in cap_of:
            bt = btypes.get(tid)
            c = _caps(prod, bt, None, cmode) if bt is not None else None
            lim = cap_limit(prod, bt, cmode) if c else None
            cap_of[k] = (c or None, lim["kg"] if lim else None, lim["geo"] if lim else None)
        return cap_of[k]

    return cap_row


def _direct_needs(db: Session, branch_id: int, warehouse_id: Optional[int], ids: list, level=None) -> dict:
    """Endereços de níveis diretos com saldo: {id: (faixa da frente de que o saldo precisa ou None, (largura,
    profundidade, vão) do desenho do arranjo, os outros níveis que ele ocupa)} — o mesmo espaço da tela Ajuste do arranjo.
    Outros níveis: [(código, faixa, espaço, itens)], com a parte do saldo em cada um; o 1º é o próprio nível.
    `level` (level_occupancy.LevelStock): o estoque no nível mínimo ou máximo no lugar do saldo."""
    from models import Product, StockItem
    from routers.packing import Arranger
    from services.app_settings import arr_options
    from services.direct_store import direct_card, direct_levels, need_width

    want = set(ids)
    spaces = {lid: lv for lv in direct_levels(db, branch_id, warehouse_id, level=level)[0] for lid, _a in lv.locs
              if lid in want}
    rows: dict[int, list] = {}
    dids = sorted(spaces)
    for i in range(0, len(dids), 900):
        for lid, q, p in db.execute(select(StockItem.location_id, StockItem.quantity, Product)
                                    .join(Product, Product.id == StockItem.product_id)
                                    .where(StockItem.location_id.in_(dids[i:i + 900]), StockItem.quantity > 0)):
            rows.setdefault(lid, []).append((p, q))
    if level is not None:
        rows.update({lid: level.items(lid) for lid in dids if lid in level.stock})
    arranger = Arranger(db, *arr_options()[:2])
    out = {}
    for lid, items in rows.items():
        lv = spaces[lid]
        if lid in lv.ups:
            c = direct_card(arranger, lv, items, "", branch_id, lid=lid)
            out[lid] = (c["need"], list(c["space"]), [
                (x.key[4], k["need"], list(k["space"]), [[i["sku"], i["qty"]] for i in k["items"]], x.limit(lid))
                for x, k in zip([lv, *lv.ups[lid]], [c, *c["ups"]])])
        elif lv.free:  # a faixa do desenho depende do arranjo
            c = direct_card(arranger, lv, items, "", branch_id)
            out[lid] = (c["need"], list(c["space"]), [])
        else:
            out[lid] = (need_width(arranger, lv, items, branch_id)[0], [round(lv.slot, 1), lv.depth, lv.height], [])
    return out


def layout_3d(db: Session, g: Geometry, branch_id: int, warehouse_id: Optional[int], abc: Optional[dict] = None,
              level=None) -> dict:
    """Arranjo 3D do depósito desenhado, no mesmo formato de services/site_3d.plan_3d (visualizador view3d.html):
    cada estante da planta com os níveis (da estrutura cadastrada ou dos endereços) e as bins cadastradas em cada
    endereço, lado a lado ao longo da frente, na ordem das posições.
    `level` (level_occupancy.LevelStock): desenha o estoque no nível mínimo ou máximo no lugar do saldo. As bins saem
    iguais e na mesma ordem; só mudam o conteúdo delas e os blocos dos endereços sem bin."""
    from models import BinType, LocationBin, Product, StockItem
    from services.layout_service import unit_volume_l

    d = g.data
    abc = abc or {}
    L = StorageLocation
    locs = list(db.execute(scope_filter(select(L.id, L.aisle, L.bay, L.level, L.position, L.compartment, L.address,
                                               L.is_generic), branch_id, warehouse_id)))
    ids = [r[0] for r in locs]
    bins_of: dict[int, list] = {}
    sku_of: dict[int, tuple] = {}
    vol_of: dict[int, float] = {}
    names: dict[str, str] = {}
    stock_of: dict[int, list] = {}
    leveled = level.stock if level is not None else {}  # endereços com o estoque no nível, no lugar do saldo
    for i in range(0, len(ids), 900):
        chunk = ids[i:i + 900]
        for lid, tid, qty, sl_id in db.execute(select(LocationBin.location_id, LocationBin.bin_type_id, LocationBin.quantity,
                                                      LocationBin.shelf_level_id)
                                               .where(LocationBin.location_id.in_(chunk)).order_by(LocationBin.id)):
            bins_of.setdefault(lid, []).append((tid, int(qty or 1), sl_id))
        for lid, sku, name, q, h, w, ln in db.execute(
                select(StockItem.location_id, Product.sku, Product.name, StockItem.quantity, Product.height, Product.width,
                       Product.length).join(Product, Product.id == StockItem.product_id)
                .where(StockItem.location_id.in_(chunk), StockItem.quantity >= 0).order_by(Product.sku)):
            names[sku] = name
            if lid in leveled:
                continue
            sku_of.setdefault(lid, (sku, name))
            uv = unit_volume_l(h, w, ln)
            if uv is not None:
                vol_of[lid] = vol_of.get(lid, 0.0) + uv * float(q)
            if q and float(q) > 0:  # saldos do endereço (blocos de volume dentro das bins no 3D)
                stock_of.setdefault(lid, []).append([sku, float(q), round(uv * float(q), 3) if uv is not None else None])
    for lid in leveled:
        its = level.items(lid)
        sku_of[lid] = (its[0][0].sku, its[0][0].name)
        names.update({p.sku: p.name for p, _q in its})
        stock_of[lid] = [stock_row(p, q) for p, q in its]
        litres = [v for _s, _q, v in stock_of[lid] if v is not None]
        if litres:
            vol_of[lid] = sum(litres)
    # conteúdo de cada bin física (endereço, tipo, nº) e os nºs de cada linha de bins (mesma ordem de physical_bins)
    from models import BinContent, ShelfLevel
    from services.bin_content_service import physical_bins

    per_of: dict[int, dict] = {}
    from services.bin_content_service import location_vaos

    vaos = location_vaos(db, ids)  # vão do nível de cada endereço: até onde sobe a carga das bins abertas em cima
    cap_row = bin_cap_rows(db, branch_id, vaos, {t.id: t for t in db.scalars(select(BinType))})
    for i in range(0, len(ids), 900):
        chunk = ids[i:i + 900]
        for lid, tid, seq, q, prod in db.execute(
                select(BinContent.location_id, BinContent.bin_type_id, BinContent.seq, BinContent.quantity, Product)
                .join(Product, Product.id == BinContent.product_id)
                .where(BinContent.location_id.in_(chunk), BinContent.quantity > 0).order_by(Product.sku)):
            if lid in leveled:
                continue
            # [SKU, qtd, litros, unidades que cabem na bin (a ocupação é qtd ÷ isso), kg máx. e encaixe (peso limita)]
            per_of.setdefault(lid, {}).setdefault((tid, seq), []).append(
                [*stock_row(prod, q), *cap_row(prod, tid, lid)])
    for lid, per in (level.per if level is not None else {}).items():
        per_of[lid] = {k: [[*stock_row(level.products[pid], q), *cap_row(level.products[pid], k[0], lid)] for pid, q in rows]
                       for k, rows in per.items()}
    seqs_of: dict[tuple, list] = {}
    for lid, pbs in physical_bins(db, [i for i in ids if i in bins_of]).items():
        for pb in pbs:
            seqs_of.setdefault((lid, pb.type_id, pb.level), []).append(pb.seq)
    sl_ids = {sl for bs in bins_of.values() for _t, _q, sl in bs if sl}
    sl_code: dict = {}
    for i in range(0, len(sl_ids), 900):
        sl_code.update(dict(db.execute(select(ShelfLevel.id, ShelfLevel.level)
                                       .where(ShelfLevel.id.in_(list(sl_ids)[i:i + 900]))).all()))
    from services.app_settings import arr_options

    all_out = arr_options()[2] == "out"
    bin_seq: list = []  # nº da bin física de cada bin desenhada (None = bloco direto na estrutura)
    types = {t.id: t for t in db.scalars(select(BinType))}
    used_types = sorted({tid for bs in bins_of.values() for tid, _q, _s in bs if tid in types}, key=lambda t: types[t].code)
    # compartimentos: a bin pai é desenhada (com a aparência dela e as divisórias); o tipo dela entra na lista
    shells = sorted({types[t].parent_id for t in used_types if types[t].is_fraction and types[t].parent_id in types}
                    - set(used_types), key=lambda t: types[t].code)
    used_types += shells
    tidx = {t: i for i, t in enumerate(used_types)}
    DIRECT = -1  # "tipo" dos blocos de produto dos níveis direto na estrutura (sem bin)
    tidx[DIRECT] = len(used_types)
    CHECK = -2  # "tipo" do saldo sem onde ser desenhado (sem bin em nível não marcado, ou bin sem medidas): alerta
    tidx[CHECK] = tidx[DIRECT] + 1
    whys: dict = {}  # endereço com esse alerta -> motivo ("level" | "bin")
    n_direct = 0
    # zona de ouro da caminhada: as 20% estantes mais perto da referência
    ref = g.ref_node()
    walks = sorted(dist(ref, n) for n in g.nodes.values())
    wlim = walks[max(0, int(math.ceil(len(walks) * 0.2)) - 1)] if walks else 0.0

    structs: dict[int, dict] = {}
    out_mods, out_bins, mod_idx = [], [], {}
    out_pbins: list = []  # bins pai dos compartimentos (ver site_3d.pbin_entry)
    from services.site_3d import pbin_entry
    fills_by_type: dict[int, list] = {}
    dspace: dict = {}  # endereço direto -> (faixa de que o saldo precisa, espaço do desenho do arranjo)
    dparts: dict = {}  # endereço direto em mais de um nível -> {nº do bloco: espaço, lugar e a parte do saldo nele}
    dbox: dict = {}  # endereço direto -> o espaço e o lugar dele na planta (as unidades, sob demanda)
    from services.app_settings import canon

    by_bay: dict[tuple, list] = {}
    for r in locs:
        by_bay.setdefault((canon(r.aisle or ""), canon(r.bay or "")), []).append(r)
    sh = shelf_info(db, branch_id, warehouse_id)
    from services.structure_kinds import beam_of

    beams: dict = {}
    if sh["direct"]:
        dspace = _direct_needs(db, branch_id, warehouse_id, [i for i in ids if i in stock_of and i not in bins_of],
                               level)
    back: set = set()
    for key, p in sorted(g.placed.items(), key=lambda kv: (natural_key(kv[0][0]), natural_key(kv[0][1]))):
        b = p.bay
        ckey = (canon(key[0]), canon(key[1]))
        rows_here = by_bay.get(ckey, [])
        st = b.struct
        if st is not None:
            sid = st.id
            if sid not in structs:
                structs[sid] = {"id": sid, "code": st.code, "name": st.name, "qty": 0, "kind": st.kind or "",
                                "floor": is_floor(st.kind), "color": STRUCT_PALETTE[len(structs) % len(STRUCT_PALETTE)],
                                "golden": [float(st.golden_from), float(st.golden_to)]
                                if st.golden_from is not None and st.golden_to is not None else None, "golden_levels": []}
        else:
            sid = 0
            if 0 not in structs:
                structs[0] = {"id": 0, "code": _("Sem estrutura"), "name": _("Estante sem estrutura cadastrada"), "qty": 0,
                              "color": "#8a96a0", "golden": None, "golden_levels": []}
        structs[sid]["qty"] += 1
        lv = level_stack(st, [r.level for r in rows_here], sh["levels"].get(ckey, {}), b.base, beam_of(db, st, cache=beams), b.levels)
        if structs[sid]["golden"]:
            structs[sid]["golden_levels"] = sorted({*structs[sid]["golden_levels"],
                                                    *[x["n"] for x in lv["levels"] if x["gold"]]})
        mi = len(out_mods)
        mod_idx[key] = mi
        node = g.nodes.get(key)
        wgold = node is not None and dist(ref, node) <= wlim + 1e-6
        row = d["rows"][p.row]
        front_x = row["orient"] == "h"
        desc = positions_desc(row)  # posição 01 na ponta de X/Y maior
        out_mods.append({"x": round(p.x, 1), "y": round(p.y, 1), "w": round(p.w, 1), "d": round(p.d, 1),
                         "h": round(lv["h"], 1), "s": sid, "code": f"{b.aisle}-{b.bay}", "fx": front_x, "cap": False,
                         **({"pw": b.pallets} if b.pallets > 1 else {}),
                         "ff": row.get("face") == "+",
                         "levels": [{"n": x["n"], "z": round(x["z"], 1), "h": round(x["h"], 1)} for x in lv["levels"]]})
        # bins de cada nível: as do próprio nível do endereço, as enviadas a um nível extra (ou excedente) e, por
        # último, as de endereços genéricos da estante (sem nível), que preenchem a estante de baixo para cima
        per_level: dict[int, list] = {x["n"]: [] for x in lv["levels"]}
        loose = []
        for r in sorted(rows_here, key=lambda r: (natural_key(r.level or ""), natural_key(r.position or ""),
                                                   natural_key(r.compartment or ""))):
            for tid, q, sl_id in bins_of.get(r.id, []):
                tgt = sh["by_id"].get(sl_id) if sl_id else None
                # endereço genérico: não usa o próprio nível (sem nível escolhido, preenche a estante)
                n = lv["index"].get(level_id(tgt)) if tgt is not None else (lv["index"].get(level_id(r.level))
                                                                             if r.level and not r.is_generic else None)
                (per_level[n] if n in per_level else loose).append((r, tid, q, sl_id))
        front = p.w if front_x else p.d
        depth = p.d if front_x else p.w
        state = {x["n"]: [0.0, 0.0] for x in lv["levels"]}  # (ao longo da frente, profundidade) ocupados
        # base do que fica no nível: em cima do palete (palete no chão) ou logo acima da bandeja
        lift = PALLET_H if st is not None and is_floor(st.kind) else 2.0
        both = bool(row.get("both")) and key in g.back_nodes  # pega pelos dois lados: as bins do fundo saem pelo outro corredor
        seen_addr: set = set()
        lv_of = {x["n"]: x for x in lv["levels"]}

        opens: dict = {}  # (nível, tipo do compartimento, posição) -> bin pai em uso: lugar e células ocupadas

        def place(n, bw, bd, spill):
            """Vaga da próxima bin no nível n (bw ao longo da frente, bd de profundidade): (nível, frente, fundo)."""
            cur, across = state[n]
            if cur + bw > front + 1e-6 and cur > 0:
                cur, across = 0.0, across + bd
            if across + bd > depth + 1e-6:
                nxt = [m for m in sorted(state) if m > n]
                if spill and nxt:  # endereço genérico: passa para o nível de cima
                    state[n] = [cur, across]
                    n = nxt[0]
                    cur, across = state[n]
                else:
                    across = 0.0  # não cabe: sobrepõe (desenho aproximado)
            state[n] = [cur + bw, across]
            return n, cur, across

        def squeeze(items) -> float:
            """Escala da largura das bins para as do nível caberem sem uma cobrir a outra (1 = cabem no tamanho real)."""
            boxes, cells = [], {}  # (frente, profundidade) de cada vaga, na ordem do desenho
            for r, tid, q, _sl in items:
                t = types.get(tid)
                if t is None or t.width is None or t.height is None or t.length is None:
                    continue
                pt = t.parent if t.is_fraction and t.parent.out_width is not None else None
                if pt is None:
                    boxes += [(float(t.out_width), float(t.out_length))] * q
                    continue
                cols, rows = t.grid
                pk = (tid, (canon(r.level or ""), canon(r.position or "")) if (r.level or r.position) else r.address)
                used = cells.get(pk, 0)
                cells[pk] = used + q
                pd = float(pt.out_length) if pt.out_length is not None else float(t.out_length) * rows
                boxes += [(float(pt.out_width), pd)] * (-(-(used + q) // (cols * rows)) - -(-used // (cols * rows)))

            def fits(k):
                cur = across = 0.0
                for bw, bd in boxes:  # a mesma regra de place()
                    if cur + bw * k > front + 1e-6 and cur > 0:
                        cur, across = 0.0, across + bd
                    if across > 0 and across + bd > depth + 1e-6:
                        return False
                    cur += bw * k
                return True

            if fits(1.0):
                return 1.0
            lo, hi = 0.0, 1.0
            for _i in range(24):
                mid = (lo + hi) / 2
                lo, hi = (mid, hi) if fits(mid) else (lo, mid)
            return lo

        def rect(cur, across, bw, bd):  # (x, y, largura em x, profundidade em y) na planta; across = a partir da frente
            acr = (depth - across - bd) if row["face"] == "+" else across  # frente da bin no lado do corredor
            al = (front - cur - bw) if desc else cur  # ordem das posições (ver positions_desc)
            return (p.x + al, p.y + acr, bw, bd) if front_x else (p.x + acr, p.y + al, bd, bw)

        def put(n, r, tid, q, spill, sl_id=None, scale=1.0):
            t = types.get(tid)
            if t is None or t.width is None or t.height is None or t.length is None:
                return
            # a bin desenhada por fora (medidas externas; vazias = as internas)
            bw, bh, bd = float(t.out_width), float(t.out_height), float(t.out_length)
            bw *= scale
            pt = t.parent if t.is_fraction else None
            if pt is not None and pt.out_width is None:
                pt = None
            if pt is not None:  # compartimento: célula da bin pai (colunas na frente × fileiras da frente ao fundo)
                cols, rows = t.grid
                pw, pd = float(pt.out_width) * scale, float(pt.out_length) if pt.out_length is not None else bd * rows
                bh = float(pt.out_height) if pt.out_height is not None else bh
                bw, bd = pw / cols, pd / rows
            bl_ = bins_of.get(r.id, [])
            cap = sum((float(types[tt].volume or 0) * qq) for tt, qq, _s in bl_ if tt in types)
            fill = round(vol_of[r.id] / cap * 100, 1) if r.id in vol_of and cap else None
            sku = sku_of.get(r.id, ("", ""))[0]
            seqs = seqs_of.get((r.id, tid, sl_code.get(sl_id, "") if sl_id else ""), [])
            for _x in range(q):
                o = None
                if pt is not None:
                    # só os compartimentos da mesma posição (endereço sem o compartimento) dividem a bin pai
                    pk = (canon(r.level or ""), canon(r.position or "")) if (r.level or r.position) else r.address
                    o = opens.get((n, tid, pk))
                    if o is None or o["used"] >= cols * rows:  # bin pai nova
                        n2, c0, a0 = place(n, pw, pd, spill)
                        o = opens[(n2, tid, pk)] = {"n": n2, "cur": c0, "across": a0, "used": 0, "pb": None}
                    n = o["n"]
                    k, o["used"] = o["used"], o["used"] + 1
                    cur, across = o["cur"] + (k % cols) * bw, o["across"] + (k // cols) * bd
                else:
                    n, cur, across = place(n, bw, bd, spill)
                x_ = lv_of[n]
                a_first = o["across"] if o is not None else across
                if both and r.address not in seen_addr and a_first > 1e-6:
                    back.add(r.address)  # a 1ª bin do endereço ficou no fundo: atendido pela face de trás
                seen_addr.add(r.address)
                bx, by, bwx, bdy = rect(cur, across, bw, bd)
                bi = len(out_bins)
                out_bins.append([round(bx, 1), round(by, 1), round(x_["z"] + lift, 1),
                                 round(bwx, 1), round(bdy, 1),
                                 round(min(bh, x_["h"]), 1), tidx[tid], fill, mi, r.address, sku, x_["gold"],
                                 abc.get(sku, ""), wgold])
                bin_seq.append(seqs[_x] if _x < len(seqs) else None)
                if o is not None:
                    if o["pb"] is None:
                        o["pb"] = len(out_pbins)
                        px, py, pwx, pdy = rect(o["cur"], o["across"], pw, pd)
                        out_pbins.append(pbin_entry(bi, (bx, by), (px, py, pwx, pdy, min(bh, x_["h"])), tidx[pt.id],
                                                    cols, rows, t.div_thick))
                    out_pbins[o["pb"]][10].append(bi)
                fills_by_type.setdefault(tid, []).append(fill)

        for n, items in per_level.items():
            scale = squeeze(items)  # mais bins do que cabem no nível: estreitadas, para todas aparecerem
            for r, tid, q, sl in items:
                put(n, r, tid, q, False, sl, scale)
        first = min(state) if state else None
        for r, tid, q, sl in loose:
            if first is not None:
                put(first, r, tid, q, True, sl)
        # níveis direto na estrutura: o produto solto é um bloco da largura que ocupa (o encaixe das unidades, como no
        # planejamento do direto; sem ele — não cabe no nível —, volume ÷ profundidade × vão).
        # Espaço fixo: cada endereço do nível tem o mesmo espaço (a frente que sobra das bins ÷ os endereços do nível,
        # na ordem das posições) e o bloco fica no espaço do seu endereço, até a largura dele. Espaço livre: os
        # blocos lado a lado, depois das bins do nível
        d_rows: dict[int, list] = {}
        d_free: set = set()
        for r in sorted(rows_here, key=lambda r: (natural_key(r.level or ""), natural_key(r.position or ""), r.address)):
            if r.is_generic or not r.level or bins_of.get(r.id):
                continue
            n = lv["index"].get(level_id(r.level))
            if n is not None and (ckey[0], ckey[1], level_id(r.level)) in sh["direct"]:
                d_rows.setdefault(n, []).append((r, 0))
                if (ckey[0], ckey[1], level_id(r.level)) in sh["free"]:
                    d_free.add(n)
        for r in [x for rs in list(d_rows.values()) for x, _k in rs]:  # os outros níveis que o endereço ocupa
            for k, part in enumerate(dspace.get(r.id, (None, None, []))[2]):
                n = lv["index"].get(level_id(part[0]))
                if k and n is not None:
                    d_rows.setdefault(n, []).append((r, k))
                    if (ckey[0], ckey[1], level_id(part[0])) in sh["free"]:
                        d_free.add(n)
        for n, rs in d_rows.items():
            start = state[n][0]
            free_lv = n in d_free
            slot = max(1.0, front - start) / len(rs)
            if not free_lv:
                state[n][0] = start + slot * len(rs)
            x_ = lv_of[n]
            lh = max(1.0, x_["h"] - lift)
            for k, (r, pi) in enumerate(rs):
                if not vol_of.get(r.id):
                    continue
                need, space, parts = dspace.get(r.id, (None, None, []))
                vol, its = vol_of[r.id], None
                if parts:
                    _c, need, space, its, _lim = parts[pi]
                    if not its:
                        continue
                    uv = {s: v / q for s, q, v in stock_of[r.id] if v is not None}
                    its = [[s, q, round(uv[s] * q, 3) if s in uv else None] for s, q in its]
                    vol = sum(v or 0.0 for _s, _q, v in its)
                want = need or (vol * 1000.0 / (depth * lh) if depth > 0 else 1.0)
                if free_lv:
                    cur = state[n][0]
                    lane = room = max(1.0, min(front - cur, want))
                    if need and space[0] > need:  # a faixa mínima não serve ao desenho: o que sobra da frente
                        room = max(lane, min(front - cur, space[0]))
                    state[n][0] = cur + lane
                else:
                    cur, lane, room = start + k * slot, max(1.0, min(slot, want)), slot
                if space:  # o arranjo das unidades: o espaço do endereço e onde ele fica na planta (x, y, larg., prof.)
                    where = {"space": space, "box": [round(v, 1) for v in rect(cur, 0.0, room, depth)]}
                    if its is None:
                        dbox[r.address] = where
                    else:
                        dparts.setdefault(r.address, {})[len(out_bins)] = {**where, "items": its}
                bx, by, bwx, bdy = rect(cur, 0.0, lane, depth)
                sku = sku_of.get(r.id, ("", ""))[0]
                out_bins.append([round(bx, 1), round(by, 1), round(x_["z"] + lift, 1), round(bwx, 1), round(bdy, 1),
                                 round(lh, 1), tidx[DIRECT], None, mi, r.address, sku, x_["gold"], abc.get(sku, ""),
                                 wgold])
                bin_seq.append(None)
                n_direct += 1
        # saldo com medidas sem nada desenhado: o endereço não tem bin e o nível não é direto na estrutura, ou as bins
        # dele não têm medidas. Vira um bloco de alerta no nível, com o motivo no painel. Os do mesmo nível ficam lado
        # a lado no que sobra da frente (estreitados se não couberem); com a frente tomada, por cima do que há nela
        c_rows: dict[int, list] = {}
        for r in sorted(rows_here, key=lambda r: (natural_key(r.level or ""), natural_key(r.position or ""), r.address)):
            n = lv["index"].get(level_id(r.level)) if r.level and not r.is_generic else None
            if n is None or not vol_of.get(r.id) or r.address in seen_addr or any(r is x for x, _k in d_rows.get(n, [])):
                continue
            c_rows.setdefault(n, []).append(r)
        for n, rs in c_rows.items():
            x_ = lv_of[n]
            lh = max(1.0, x_["h"] - lift)
            cur = state[n][0] if state[n][1] <= 0 and front - state[n][0] >= 1.0 else 0.0
            wants = [max(1.0, vol_of[r.id] * 1000.0 / (depth * lh) if depth > 0 else 1.0) for r in rs]
            k = min(1.0, (front - cur) / sum(wants))
            for r, want in zip(rs, wants):
                lane = want * k
                bx, by, bwx, bdy = rect(cur, 0.0, lane, depth)
                sku = sku_of.get(r.id, ("", ""))[0]
                out_bins.append([round(bx, 1), round(by, 1), round(x_["z"] + lift, 1), round(bwx, 1), round(bdy, 1),
                                 round(lh, 1), tidx[CHECK], None, mi, r.address, sku, x_["gold"], abc.get(sku, ""),
                                 wgold])
                bin_seq.append(None)
                whys[r.address] = "bin" if bins_of.get(r.id) else "level"
                cur += lane
    g.back_addrs = back
    out_types = []
    shell_set = set(shells)
    for t in used_types:
        fs = [f for f in fills_by_type.get(t, []) if f is not None]
        out_types.append({"id": t, "code": types[t].code, "color": TYPE_PALETTE[tidx[t] % len(TYPE_PALETTE)],
                          "placed": len(fills_by_type.get(t, [])), "fill": sum(fs) / len(fs) if fs else None,
                          **({"shell": True} if t in shell_set else {}),
                          # medidas (cm) [largura, comprimento, altura]: interna (conteúdo) e externa (a bin por fora)
                          "dims": {"in": [_f3(types[t].width), _f3(types[t].length), _f3(types[t].height)],
                                   "out": [_f3(types[t].out_width), _f3(types[t].out_length), _f3(types[t].out_height)]}})
    if n_direct:
        out_types.append({"id": DIRECT, "code": _("Direto na estrutura"), "color": "#d9a441", "placed": n_direct,
                          "fill": None, "direct": True})
    if whys:
        for b in out_bins:  # o índice do tipo é a posição dele na lista (sem o direto, uma a menos)
            if b[6] == tidx[CHECK]:
                b[6] = len(out_types)
        out_types.append({"id": CHECK, "code": _("Saldo a conferir"), "color": "#f97316", "placed": len(whys),
                          "fill": None, "direct": True, "check": True})
    allf = [b[7] for b in out_bins if b[7] is not None]
    areas = []
    for c in g.corridors:
        if c.orient == "h":
            areas.append({"kind": "aisle", "x": c.lo, "y": c.center - c.width / 2, "w": c.hi - c.lo, "d": c.width})
        else:
            areas.append({"kind": "aisle", "x": c.center - c.width / 2, "y": c.lo, "w": c.width, "d": c.hi - c.lo})
    aisles = []
    blocks = [rr[:4] for rr in g.row_rects] + [(o["x"], o["y"], o["w"], o["d"]) for o in d["obstacles"]]
    for x, y, w, h_, ri in g.row_rects:
        r = d["rows"][ri]
        lab = r["aisle"] + {"odd": _(" ímp."), "even": " pares", "all": ""}[r["side"]]
        # o rótulo vai para um lado livre da fileira (não fica escondido atrás de outra fileira)
        tx, ty, anchor = label_spot((x, y, w, h_), r["orient"], lab, 60.0, [b_ for k, b_ in enumerate(blocks) if k != ri],
                                    d["L"], d["W"])
        cx = tx - 0.31 * 60 * len(lab) if anchor == "end" else tx + 0.31 * 60 * len(lab) if anchor == "start" else tx
        aisles.append({"label": lab, "x": cx, "y": ty - 25})
    hmax = max([m["h"] for m in out_mods] + [300.0])
    stock_3d = _stock_3d(locs, stock_of, bins_of, types, per_of, tidx, all_out, vaos)
    for addr, v in dbox.items():
        if addr in stock_3d:
            stock_3d[addr]["direct"] = v
    for addr, v in dparts.items():
        stock_3d[addr]["direct_at"] = v
    for addr, v in whys.items():
        stock_3d[addr]["why"] = v
    return {"building": {"L": d["L"], "W": d["W"], "H": hmax + 60, "name": ""}, "areas": areas,
            "obstacles": [{**o, "h": min(300.0, hmax)} for o in d["obstacles"]], "sectors": [], "zones": [],
            "structs": list(structs.values()), "types": out_types, "modules": out_mods, "bins": out_bins,
            "pbins": out_pbins,
            "aisles": aisles, "skus": names, "ref": d["ref"], "stock": stock_3d, "bin_seq": bin_seq, "arr": list(arr_options()[:2]), "branch": branch_id,
            "kpis": {"modules": len(out_mods), "bins": len(out_bins) - n_direct - len(whys), "bin_fill": sum(allf) / len(allf) if allf else None,
                     "level_fill": None}}


def from_plan(plan) -> dict:
    """Planta da filial a partir do plano do projeto de filial nova (para o cadastro gerado pelo projeto): cada trecho
    contínuo de fileira vira uma fileira com a lista fixa das estantes, na ordem; as cabeceiras (giradas 90°) viram
    fileiras próprias; os obstáculos do imóvel entram como obstáculos; setores, faixas reservadas, avenidas e zonas entram
    como áreas só de exibição (por onde se anda); a referência é a do plano (presa ao setor, quando está no centro de um)."""
    from services.site_planner import ref_point

    fl = plan.floor
    rows = []

    def add(x, y, w, d, orient, face, depth, bay_w, aisle, bays):
        rows.append({"aisle": aisle, "side": "all", "bays": bays, "x": round(x, 1), "y": round(y, 1), "orient": orient,
                     "rev": False, "face": face, "depth": round(depth, 1), "bay_w": round(bay_w, 1), "pair": 0, "flow": ""})

    runs: dict[tuple, list] = {}
    caps: dict[tuple, list] = {}
    for m in plan.modules:
        if m.zone is None or not m.aisle:
            continue
        if m.rotated:
            caps.setdefault((m.zone.index, m.segment, round(m.x0, 1), m.aisle), []).append(m)
        else:
            runs.setdefault((m.zone.index, m.row.index, m.segment, m.aisle), []).append(m)
    for ms in runs.values():
        ms.sort(key=lambda m: m.x0)
        chunk = [ms[0]]
        for m in ms[1:] + [None]:
            if m is not None and abs(m.x0 - (chunk[-1].x0 + chunk[-1].struct.width)
                                     - col_gap(chunk[-1].struct, m.struct)) < 1.0:
                chunk.append(m)
                continue
            zn, r = chunk[0].zone, chunk[0].row
            # a fileira começa na coluna do 1º módulo (build põe as colunas de novo, pelas estruturas)
            x0 = chunk[0].x0 - chunk[0].struct.col
            x1 = chunk[-1].x0 + chunk[-1].struct.width + chunk[-1].struct.col
            X, Y, _w, _d = zn.to_global(x0, r.y, x1 - x0, r.depth)
            add(X, Y, _w, _d, "v" if zn.rot else "h", "+" if r.side == "L" else "-", r.depth,
                chunk[0].struct.width, chunk[0].aisle, [c.bay for c in chunk])
            chunk = [m] if m is not None else []
    for ms in caps.values():
        ms.sort(key=lambda m: m.y0 or 0.0)
        chunk = [ms[0]]
        for m in ms[1:] + [None]:  # cabeceiras encostadas umas nas outras = uma fileira
            if m is not None and abs((m.y0 or 0.0) - ((chunk[-1].y0 or 0.0) + chunk[-1].struct.width)
                                     - col_gap(chunk[-1].struct, m.struct)) < 1.0:
                chunk.append(m)
                continue
            zn, m0 = chunk[0].zone, chunk[0]
            seg = zn.segments[m0.segment] if m0.segment < len(zn.segments) else (zn.x_start, zn.x_end)
            y0 = (m0.y0 or 0.0) - m0.struct.col
            width = (chunk[-1].y0 or 0.0) + chunk[-1].struct.width + chunk[-1].struct.col - y0
            X, Y, _w, _d = zn.to_global(m0.x0, y0, m0.struct.depth, width)
            add(X, Y, _w, _d, "h" if zn.rot else "v", "-" if m0.x0 <= seg[0] + 1.0 else "+", m0.struct.depth,
                m0.struct.width, m0.aisle, [c.bay for c in chunk])
            chunk = [m] if m is not None else []
    rows.sort(key=lambda r: (natural_key(r["aisle"]), natural_key(r["bays"][0])))
    for i, r in enumerate(rows):
        r["id"] = i + 1
    obstacles = [{"x": round(o.x_m * 100, 1), "y": round(o.y_m * 100, 1), "w": round(o.length_m * 100, 1),
                  "d": round(o.width_m * 100, 1), "name": (o.name or _("Obstáculo"))[:60]}
                 for o in (getattr(fl, "obstacles", None) or []) if getattr(o, "kind", "obstacle") == "obstacle"]
    areas = [{"kind": k, "x": round(X, 1), "y": round(Y, 1), "w": round(w, 1), "d": round(d, 1), "name": str(lbl or "")[:60]}
             for k, X, Y, w, d, lbl in fl.shapes() if k in AREA_KINDS]
    ref = (plan.slotting or {}).get("ref") or ref_point(plan, {})
    out_ref = {"x": round(ref["x"], 1), "y": round(ref["y"], 1), "label": str(ref.get("label") or _("expedição"))[:60]}
    # referência no centro de um setor (ou faixa) do projeto: fica presa a ele
    hit = next((a for a in areas if a["kind"] != "zone" and a["name"]
                and abs(a["x"] + a["w"] / 2 - ref["x"]) < 1 and abs(a["y"] + a["d"] / 2 - ref["y"]) < 1), None)
    if hit is not None:
        out_ref["area"] = hit["name"]
    return {"L": round(fl.length_cm, 1), "W": round(fl.width_cm, 1), "rows": rows, "obstacles": obstacles,
            "areas": areas, "ref": out_ref}


def address_golden(db: Session, branch_id: int, warehouse_id: Optional[int], loc_ids: Optional[list] = None) -> dict:
    """Zona de ouro da PEGA de cada endereço pelo nível onde as bins dele estão de fato (próprio nível, nível extra,
    excedente ou, no endereço genérico da estante, os níveis de baixo para cima): True/False pela maioria das bins;
    None quando a estrutura da estante não tem zona de ouro (ou o endereço não tem estante)."""
    from models import LocationBin
    from services.app_settings import canon

    L = StorageLocation
    stmt = scope_filter(select(L.id, L.aisle, L.bay, L.level, L.is_generic), branch_id, warehouse_id).where(L.bay != "")
    rows = list(db.execute(stmt))
    if loc_ids is not None:
        want = set(loc_ids)
        rows_q = [r for r in rows if r[0] in want]
    else:
        rows_q = rows
    bays = scope_bays(db, branch_id, warehouse_id)
    bay_of = {(canon(b.aisle), canon(b.bay)): b for bs in bays.values() for b in bs}
    sh = shelf_info(db, branch_id, warehouse_id)
    from services.structure_kinds import beam_of

    beams: dict = {}
    codes: dict[tuple, list] = {}
    for _i, a, bay, lv, _g in rows:
        codes.setdefault((canon(a), canon(bay)), []).append(lv)
    stacks: dict[tuple, dict] = {}
    bins: dict[int, list] = {}
    ids = [r[0] for r in rows_q]
    for i in range(0, len(ids), 900):
        for lid, q, sl_id, tid in db.execute(select(LocationBin.location_id, LocationBin.quantity, LocationBin.shelf_level_id,
                                                    LocationBin.bin_type_id)
                                             .where(LocationBin.location_id.in_(ids[i:i + 900]))):
            bins.setdefault(lid, []).append((int(q or 1), sl_id, tid))
    from models import BinType

    tdim = {t.id: t for t in db.scalars(select(BinType))}
    out = {}
    for lid, a, bay, lv, generic in rows_q:
        k = (canon(a), canon(bay))
        pb = bay_of.get(k)
        st = pb.struct if pb is not None else None
        if st is None or st.golden_from is None or st.golden_to is None:
            out[lid] = None
            continue
        if k not in stacks:
            stacks[k] = level_stack(st, codes.get(k, []), sh["levels"].get(k, {}), pb.base, beam_of(db, st, cache=beams), pb.levels)
        stk = stacks[k]
        gold_of = {x["n"]: x["gold"] for x in stk["levels"]}
        yes = no = 0
        free = {x["n"]: 1.0 for x in stk["levels"]}  # fração livre de cada nível (endereço genérico da estante)
        for q, sl_id, tid in bins.get(lid, []) or [(1, None, None)]:
            code = sh["by_id"].get(sl_id) if sl_id else (None if generic else lv)
            if code:
                n = stk["index"].get(level_id(code))
                if n is not None:
                    yes, no = (yes + q, no) if gold_of.get(n) else (yes, no + q)
                continue
            # genérico (sem nível): as bins preenchem a estante de baixo para cima, como no 3D
            t = tdim.get(tid)
            per = 1
            if t is not None and t.width and t.length:
                per = max(1, int(pb.w // float(t.out_width)) * max(1, int(float(st.depth) // float(t.out_length))))
            left = q
            for n in sorted(free):
                if left <= 0:
                    break
                take = min(left, int(round(free[n] * per)))
                if take <= 0:
                    continue
                free[n] -= take / per
                left -= take
                yes, no = (yes + take, no) if gold_of.get(n) else (yes, no + take)
            if left > 0:
                no += left
        out[lid] = None if yes + no == 0 else yes >= no
    return out


def mark_back(db: Session, g: Geometry, branch_id: int, warehouse_id: Optional[int]) -> None:
    """Pega pelos dois lados: descobre quais endereços têm as bins no fundo da estante (pela mesma arrumação do 3D),
    para a parada ser na face de trás."""
    if g.back_nodes and g.back_addrs is None:
        layout_3d(db, g, branch_id, warehouse_id)
