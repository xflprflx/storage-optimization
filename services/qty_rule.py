"""Quantidade considerada por SKU nas otimizações: a base (saldo atual, min ou max level) e a condição opcional
"Quando [saldo/mín/máx] [> < = ≥ ≤ ≠] [saldo/mín/máx], considere [saldo/mín/máx]", avaliada SKU a SKU.

- Condição atendida: vale o "considere", com o valor EXATO (pode ficar abaixo do saldo físico: o SKU entra em `over`).
- Não atendida, ou sem um dos níveis comparados (vazio ou 0): vale a base, nunca abaixo do saldo físico.
- Nível escolhido (na base ou no "considere") sem cadastro: vale o saldo atual.
Vale no endereço padrão do produto, onde os níveis valem; o saldo comparado é o desse endereço."""
from __future__ import annotations

import operator
from dataclasses import dataclass
from typing import Optional

from services.i18n import N_, _, fmt_num

EPS = 1e-9
FIELDS = {"stock": N_("Saldo"), "min": N_("Mín"), "max": N_("Máx")}
OPS = {"gt": ">", "lt": "<", "eq": "=", "ge": "≥", "le": "≤", "ne": "≠"}
_CMP = {"gt": operator.gt, "lt": operator.lt, "eq": operator.eq, "ge": operator.ge, "le": operator.le, "ne": operator.ne}
KEYS = ("cond", "cond_when", "cond_op", "cond_than", "cond_use")  # campos do formulário
DEFAULTS = {"cond": "", "cond_when": "stock", "cond_op": "lt", "cond_than": "min", "cond_use": "max"}


@dataclass(frozen=True)
class QtyRule:
    when: str
    op: str
    than: str
    use: str

    def text(self) -> str:
        return _("quando {a} {op} {b}, considere {c}", a=_(FIELDS[self.when]), op=OPS[self.op], b=_(FIELDS[self.than]),
                 c=_(FIELDS[self.use]))

    def met(self, values: dict) -> bool:
        a, b = values[self.when], values[self.than]
        return a is not None and b is not None and _CMP[self.op](a, b)


def parse_rule(raw: dict, errors: list) -> Optional[QtyRule]:
    """A condição do formulário (None = desligada). Completa em `raw` os campos ausentes, para a tela."""
    for k in KEYS[1:]:
        ok = OPS if k == "cond_op" else FIELDS
        if raw.get(k) not in ok:
            raw[k] = DEFAULTS[k]
    if str(raw.get("cond") or "").lower() not in {"1", "on", "true"}:
        return None
    if raw["cond_when"] == raw["cond_than"]:
        errors.append(_("Condição por SKU: escolha quantidades diferentes para comparar."))
        return None
    return QtyRule(raw["cond_when"], raw["cond_op"], raw["cond_than"], raw["cond_use"])


def _level(v) -> Optional[float]:
    return float(v) if v is not None and float(v) > 0 else None  # 0 = não cadastrado


def quantity(basis: str, rule: Optional[QtyRule], stock: float, min_level, max_level) -> tuple[float, Optional[str]]:
    """(quantidade considerada, nível que faltou: "min", "max" ou None) de um SKU no endereço padrão dele."""
    values = {"stock": float(stock), "min": _level(min_level), "max": _level(max_level)}
    met = rule is not None and rule.met(values)
    use = rule.use if met else basis
    v = values[use]
    if v is None:
        return values["stock"], use
    return (v if met else max(v, values["stock"])), None


def over_text(over: list, limit: int = 10) -> str:
    """Aviso dos SKUs com saldo acima da quantidade considerada. `over` = [(sku, saldo, considerado)]."""
    parts = [_("{sku} (saldo {stock}, considerado {qty})", sku=s, stock=fmt_num(round(a, 2)), qty=fmt_num(round(b, 2)))
             for s, a, b in sorted(over)[:limit]]
    return ", ".join(parts) + ("…" if len(over) > limit else "")


def over_note(over: list) -> str:
    return _("{n} SKU(s) com saldo acima da quantidade considerada pela condição: ", n=len(over)) + over_text(over) + "."
