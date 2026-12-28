"""Parâmetros do Plano de ocupação salvos por filial (branches.plan_params): a média da saída por dia, que a Demanda e a
Análise do item também usam, a ocupação desejada e a cobertura máxima.

Guardados como o texto dos campos; vazio tem significado (sem limite, sem peso, sem tratamento). Só mudam pelo botão
Salvar para a filial: gerar um plano com outros valores é uma simulação e não muda as outras telas."""
from __future__ import annotations

import math
from typing import Optional

from services.demand_rate import HALF_LIFE, PEAK_TIMES
from services.i18n import _

DEFAULTS = {"target": "85", "cover_days": "", "days": "30", "avg": "adj", "recent": f"{HALF_LIFE:g}",
            "peak": f"{PEAK_TIMES:g}"}


def positive(value: str) -> Optional[float]:
    """Número maior que zero; vazio = None (sem limite, sem peso ou sem tratamento)."""
    text = value.strip().replace(",", ".")
    if not text:
        return None
    d = float(text)
    if not (d > 0 and math.isfinite(d)):
        raise ValueError
    return d


def errors_of(raw: dict) -> list[str]:
    errors = []
    try:
        if not 1 <= float(raw["target"].replace(",", ".")) <= 100:
            raise ValueError
    except ValueError:
        errors.append(_("Ocupação desejada: informe um número de 1 a 100."))
    try:
        positive(raw["recent"])
    except ValueError:
        errors.append(_("Peso da demanda recente: informe um número de dias maior que zero ou deixe vazio."))
    try:
        times = positive(raw["peak"])
        if times is not None and times < 1:
            raise ValueError
    except ValueError:
        errors.append(_("Pedido de pico: informe um número a partir de 1 ou deixe vazio."))
    try:
        positive(raw["cover_days"])
    except ValueError:
        errors.append(_("Cobertura máxima: informe um número de dias maior que zero ou deixe vazio."))
    return errors


def saved(branch) -> dict[str, str]:
    """Os valores da filial: os salvos e, no que faltar, os padrões."""
    data = (branch.plan_params or {}) if branch is not None else {}
    return {k: str(data[k]) if k in data else v for k, v in DEFAULTS.items()}


def saved_days(branch) -> Optional[int]:
    """Dias do histórico salvos na filial, para o histórico sem datas; None = não informados."""
    v = str(((branch.plan_params or {}) if branch is not None else {}).get("days") or "")
    return int(v) if v.isdigit() and int(v) > 0 else None


def same(a: dict, b: dict) -> bool:
    """Os dois têm os mesmos valores (60 e 60,0 são iguais)."""
    def norm(raw, k):  # noqa: E306
        try:
            return positive(raw[k])
        except ValueError:
            return raw[k]
    return all(norm(a, k) == norm(b, k) for k in DEFAULTS)


def mean_args(raw: dict) -> dict:
    """Os argumentos da média para `demand_rate.rates`; valor inválido = o padrão."""
    def num(k, low=0.0):
        try:
            v = positive(raw[k])
            if v is not None and v < low:
                raise ValueError
            return v
        except ValueError:
            return positive(DEFAULTS[k])
    return {"adjusted": raw["avg"] != "simple", "half_life": num("recent"), "peak_times": num("peak", 1.0)}
