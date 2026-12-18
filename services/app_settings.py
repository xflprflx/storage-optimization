"""
Configurações do sistema (tabela app_settings), com cache em memória.

Simulação de separação (sim_*): velocidade de caminhada (m/s), tempo fixo por parada, tempo por peça e tempos a mais
fora da zona de ouro da pega (por item e por peça) — valores iniciais das telas de simulação, otimização e 3D.

Endereços:
  - addr_sort: "natural" (os números ordenam pelo valor: 2 antes de 10) ou "alpha" (ordem alfabética: 10 antes de 2);
  - addr_zero_eq: True = zeros à esquerda não diferenciam os códigos, em qualquer parte do endereço (corredor,
    estante, nível, posição, compartimento): "F.07.01.01" e "F.7.01.02" são a mesma estante "F.7" / "F.07".
    Vale para conflitos de endereço, para agrupar estantes e níveis (mapa, planta, 3D, capacidade dos níveis,
    estruturas e posição pela saída) e para a ordenação;
  - addr_seps: o caractere entre cada parte do código (4 letras: depois do corredor, da estante, do nível e da
    posição). Trocar regrava o código de todos os endereços da empresa.
"""
from __future__ import annotations

import re
from typing import Any

DEFAULTS: dict[str, Any] = {"addr_sort": "natural", "addr_zero_eq": False,
                            # separador depois de cada parte do endereço: corredor|estante|nível|posição (antes do
                            # compartimento). Ex.: "...-" = A.01.01.01-B
                            "addr_seps": "----",
                            # simulação de separação (valores iniciais das telas; cada tela ainda pode mudar)
                            "sim_v": 1.0, "sim_stop": 10.0, "sim_piece": 2.0, "sim_gold": 5.0, "sim_gold_piece": 0.0,
                            "sim_batch": 4,  # separação em lote: pedidos por trajeto
                            "sim_bwait": 0,  # lote com horário de liberação: espera máx. para completar o lote (min)
                            # caminhada 3D: velocidade do vídeo (×) e câmera iniciais
                            "sim_video": 10, "sim_camera": "follow",
                            # largura mínima do corredor (cm) por equipamento que anda nele e o equipamento padrão
                            # (fileira sem equipamento escolhido na planta) — usados na proposta de rearranjo
                            "aisle_foot": 90.0, "aisle_cart": 120.0, "aisle_jack": 180.0, "aisle_reach": 280.0,
                            "aisle_forklift": 350.0, "aisle_equip": "cart",
                            # conteúdo das bins (distribuição automática do saldo, "Refazer arranjo das bins"):
                            # rotação das unidades, orientações combinadas e o que passa da capacidade —
                            # "in" = tudo nas bins (a última fica acima de 100%) | "out" = até o topo, o resto fora
                            "arr_rotation": "upright", "arr_combine": True, "arr_overflow": "in"}
EQUIPS = ("foot", "cart", "jack", "reach", "forklift")  # do mais estreito ao mais largo
AISLE_LIMITS = (40.0, 600.0)  # até o vão máximo entre fileiras que se olham (branch_layout.MAX_AISLE)
SIM_VIDEO = (1, 2, 5, 10, 20, 50)
SIM_CAMERAS = ("follow", "fp", "top", "free")
# limites de cada valor da simulação (mínimo, máximo)
SIM_LIMITS = {"sim_v": (0.2, 3.0), "sim_stop": (0.0, 600.0), "sim_piece": (0.0, 600.0), "sim_gold": (0.0, 600.0),
              "sim_gold_piece": (0.0, 600.0), "sim_batch": (2, 20), "sim_bwait": (0, 240)}
ADDR_SEPS = ("-", ".", "/")  # separadores aceitos (os mesmos que a leitura de endereços reconhece)
_caches: dict[Any, dict[str, Any]] = {}  # por empresa (cada empresa tem as próprias configurações)
_DIGITS = re.compile(r"\d+")


def _read(db) -> dict[str, Any]:
    from sqlalchemy import select

    from models import AppSetting

    out = dict(DEFAULTS)
    for s in db.scalars(select(AppSetting)):
        if s.key in DEFAULTS:
            out[s.key] = (s.value or {}).get("v", DEFAULTS[s.key])
    return out


def _cfg() -> dict[str, Any]:
    """Configurações da empresa ativa (lidas do banco na primeira vez; sem empresa: os padrões)."""
    from services import tenancy

    cid = tenancy.current()
    c = _caches.get(cid)
    if c is None:
        if cid is None:
            return DEFAULTS
        from database import SessionLocal

        with SessionLocal() as db:
            c = _caches[cid] = _read(db)
    return c


def load(db) -> None:
    """Relê as configurações da empresa ativa."""
    from services import tenancy

    cid = tenancy.current()
    if cid is not None:
        _caches[cid] = _read(db)


def forget(company_id) -> None:
    _caches.pop(company_id, None)


def get(key: str) -> Any:
    return _cfg().get(key, DEFAULTS.get(key))


def save(db, values: dict) -> None:
    from sqlalchemy import select

    from models import AppSetting

    for k, v in values.items():
        if k not in DEFAULTS:
            continue
        row = db.scalar(select(AppSetting).where(AppSetting.key == k)) or AppSetting(key=k)
        row.value = {"v": v}
        db.add(row)
    db.commit()
    load(db)


def arr_options() -> tuple[str, bool, str]:
    """(rotação, combinada, excedente) da distribuição automática do saldo pelas bins."""
    rot = "any" if get("arr_rotation") == "any" else "upright"
    return rot, bool(get("arr_combine")), "out" if get("arr_overflow") == "out" else "in"


def addr_seps() -> tuple[str, str, str, str]:
    """Separadores do endereço da empresa ativa: depois do corredor, da estante, do nível e da posição."""
    v = str(get("addr_seps") or "")
    return tuple(v[i] if i < len(v) and v[i] in ADDR_SEPS else "-" for i in range(4))  # type: ignore[return-value]


def sim_times() -> dict[str, float]:
    """Tempos padrão da simulação de separação, com as chaves do simulador (t_v, t_stop, t_piece, t_gold, t_gold_piece)."""
    return {"t_v": float(get("sim_v")), "t_stop": float(get("sim_stop")), "t_piece": float(get("sim_piece")),
            "t_gold": float(get("sim_gold")), "t_gold_piece": float(get("sim_gold_piece")),
            "t_batch": int(float(get("sim_batch") or 4)), "t_bwait": float(get("sim_bwait") or 0),
            "video": int(get("sim_video")) if get("sim_video") in SIM_VIDEO else 10,
            "camera": get("sim_camera") if get("sim_camera") in SIM_CAMERAS else "follow"}


def aisle_mins() -> dict[str, float]:
    """Largura mínima do corredor (cm) por equipamento: {"foot": 90, …}."""
    return {k: float(get(f"aisle_{k}")) for k in EQUIPS}


def default_equip() -> str:
    v = get("aisle_equip")
    return v if v in EQUIPS else "cart"


def canon(code: str) -> str:
    """Código de um segmento (ou endereço) para comparar: maiúsculas e, com addr_zero_eq, os números sem zeros à
    esquerda ("07" -> "7", "C01" -> "C1")."""
    v = (code or "").strip().upper()
    if _cfg().get("addr_zero_eq"):
        v = _DIGITS.sub(lambda m: str(int(m.group())), v)
    return v


def sql_canon(code) -> str:
    """Função SQL nk_canon (registrada na conexão): o mesmo que canon(), sempre com a configuração atual."""
    return canon(code if isinstance(code, str) else ("" if code is None else str(code)))
