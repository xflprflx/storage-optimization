"""Saída média por dia de cada SKU, usada na cobertura e nas reposições (Plano de ocupação e Demanda).

Média simples: unidades do histórico ÷ dias do período. É a única possível sem a data dos pedidos ou com um histórico
salvo antes de as saídas por dia serem guardadas (PickHistory.flow vazio).

Média ajustada, com as saídas por dia:
- **demanda recente**: cada dia pesa 0,5 ^ (idade ÷ `half_life`), contada do último dia do histórico: as saídas de
  `half_life` dias atrás valem metade das de hoje. None = todos os dias pesam igual;
- **pico**: o maior pedido de um dia que passa de `peak_times` × o pedido típico do SKU (a mediana dos maiores pedidos
  de cada dia) conta só até esse limite. Só quando é isolado: o SKU tem pelo menos PEAK_MIN_DAYS dias com saída e os
  pedidos grandes estão em até 1 de cada PEAK_MIN_DAYS × 2 deles (ou num só). Pedidos grandes frequentes são a demanda
  normal. None = sem tratamento;
- **item novo**: conta os dias desde a primeira saída (no mínimo NEW_MIN_DAYS), não o período inteiro. É novo o SKU com
  saída em 2 dias ou mais que ficou mais tempo sem sair antes da primeira saída do que em qualquer intervalo depois dela
  (inclusive até o fim do histórico). Quem sai pouco não vira novo por acaso.

Confiança da média (simples ou ajustada), avaliada com as saídas por dia:
- a **margem** é o erro padrão da média ÷ a média, com os mesmos pesos, pela variação das saídas de um dia para o outro
  ou de uma semana para a outra (a maior das duas: as semanas mostram a demanda concentrada em poucas épocas). Cresce
  com poucas saídas, pouco histórico ou demanda irregular;
- **baixa**: margem acima de MARGIN_LOW, menos de MIN_SALES dias com saída, menos de NEW_MIN_DAYS dias contados ou item
  novo na média simples, quando o período sem ele a distorce mais que MARGIN_LOW;
- **demanda mudou**: a saída por dia das últimas 4 semanas (RECENT_DAYS) difere da média mais que MARGIN_MID (confiança
  média) ou MARGIN_LOW (baixa), e a diferença passa de 2 desvios da variação normal do SKU;
- **média**: margem acima de MARGIN_MID ou menos de MID_DAYS dias contados; **alta**: o resto.
Só informa: não muda a média nem o max level.

Intervalos entre arquivos somados (history_periods) não contam em nenhum caso. Sazonalidade não é tratada.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from math import sqrt
from statistics import median
from typing import Optional

from services.i18n import _, fmt_num

HALF_LIFE = 60.0  # padrões dos campos da tela
PEAK_TIMES = 5.0
NEW_MIN_DAYS = 14
PEAK_MIN_DAYS = 5
MIN_SALES = 5  # confiança: dias com saída
MID_DAYS = 30
RECENT_DAYS = 28
MARGIN_MID, MARGIN_LOW = 0.25, 0.5


@dataclass
class Rate:
    daily: float  # unidades por dia, com os ajustes
    simple: float  # unidades do histórico ÷ dias do período
    new_days: Optional[int] = None  # item novo: os dias contados
    peaks: int = 0  # pedidos grandes isolados que contaram só até o limite
    peak_limit: float = 0.0
    trust: str = ""  # "high" | "mid" | "low"; "" = não avaliada (sem as saídas por dia)
    margin: Optional[float] = None  # erro padrão ÷ média
    why: str = ""  # o que baixou a confiança
    # as parcelas da conta, para a memória de cálculo da tela do item (services/demand_item.py)
    start: int = 0  # posição, nos dias cobertos, do primeiro dia contado
    weighted: float = 0.0  # soma das unidades × peso do dia
    weight: float = 0.0  # soma dos pesos dos dias contados
    err_day: float = 0.0  # erro padrão da média (unidades por dia), pela variação entre dias
    err_week: float = 0.0  # o mesmo, pela variação entre semanas
    recent: Optional[float] = None  # saída por dia das últimas 4 semanas; None = pouco histórico para comparar
    recent_noise: float = 0.0  # diferença até a qual `recent` é variação normal (2 desvios)


def day_number(day: str) -> Optional[int]:
    try:
        return date.fromisoformat(day).toordinal()
    except ValueError:  # data impossível no arquivo (31/02)
        return None


def flow_of(lines: dict[tuple, float], day_of: dict[str, str]) -> dict[str, list]:
    """{(pedido, SKU): unidades} -> {SKU: [[dia, unidades, maior pedido, linhas de pedido], …]}, em ordem de dia; pedidos
    sem data ficam fora. Os históricos salvos antes de as linhas entrarem não têm o 4º número."""
    nums = {d: day_number(d) for d in set(day_of.values())}
    acc: dict[str, dict[int, list]] = {}
    for (o, s), q in lines.items():
        n = nums.get(day_of.get(o, ""))
        if n is None:
            continue
        e = acc.setdefault(s, {}).setdefault(n, [0.0, 0.0, 0])
        e[0] += q
        e[1] = max(e[1], q)
        e[2] += 1
    return {s: [[n, round(u, 3), round(m, 3), k] for n, (u, m, k) in sorted(days.items())] for s, days in acc.items()}


def merge_flow(old: Optional[dict], new: Optional[dict]) -> Optional[dict]:
    """Soma as saídas por dia de dois arquivos (o novo já sem os pedidos repetidos). Falta em um deles = None: com só uma
    parte do período a média sairia errada. Se um deles não tem as linhas por dia, a soma também fica sem elas."""
    if old is None or new is None:
        return None
    size = 4 if has_lines(old) and has_lines(new) else 3
    out = {s: [e[:size] for e in v] for s, v in old.items()}
    for s, entries in new.items():
        days = {e[0]: e[1:] for e in out.get(s, [])}
        for n, u, m, *k in (e[:size] for e in entries):
            e = days.get(n)
            days[n] = [round(e[0] + u, 3), max(e[1], m), *(a + b for a, b in zip(e[2:], k))] if e else [u, m, *k]
        out[s] = [[n, *v] for n, v in sorted(days.items())]
    return out


def has_lines(flow: dict) -> bool:
    """As saídas por dia têm também as linhas de pedido?"""
    return all(len(e) > 3 for v in flow.values() for e in v)


def rates(data: Optional[dict], flow: Optional[dict], ndays: int, half_life: Optional[float] = HALF_LIFE,
          peak_times: Optional[float] = PEAK_TIMES, adjusted: bool = True) -> dict[str, Rate]:
    """SKU -> Rate. Sem `flow` (ou sem as datas do período), `daily` é a média simples e a confiança
    não é avaliada; com `adjusted` False, é a simples, com a confiança."""
    if not adjusted:
        half_life = peak_times = None
    out = {s: Rate(float(v[1]) / ndays, float(v[1]) / ndays)
           for s, v in ((data or {}).get("skus") or {}).items() if v and len(v) > 1 and v[1]}
    covered = covered_days(data) if flow else []
    if not covered:
        return out
    end = covered[-1]
    pos = {n: i for i, n in enumerate(covered)}
    # weight[i] = peso somado dos dias de covered[i] até o fim
    w = [0.5 ** ((end - n) / half_life) if half_life else 1.0 for n in covered]
    weight, square = w[:], [x * x for x in w]
    for i in range(len(w) - 2, -1, -1):
        weight[i] += weight[i + 1]
        square[i] += square[i + 1]
    for s, r in out.items():
        entries = [e for e in flow.get(s) or [] if e[0] in pos]
        dated = sum(e[1] for e in entries)
        if not dated:
            continue  # nenhum pedido do SKU tem data: fica a média simples
        limit = _peak_limit([e[2] for e in entries], peak_times)
        units, sales, weeks = 0.0, [], {}
        for n, u, m, *_k in entries:
            if limit and m > limit:
                r.peaks += 1
                r.peak_limit = limit
                u -= m - limit
            units += u * w[pos[n]]
            sales.append((u, w[pos[n]]))
            b = (len(covered) - 1 - pos[n]) // 7  # semana, contada do fim
            weeks[b] = weeks.get(b, 0.0) + u * w[pos[n]]
        since = _new_since([pos[e[0]] for e in entries], len(covered))
        start = since if adjusted else 0
        if start:
            start = min(start, max(0, len(covered) - NEW_MIN_DAYS))
        if start:
            r.new_days = len(covered) - start
        mean = units / weight[start]
        # variância da média ponderada: os dias sem saída também contam, com 0
        var = sum((x * (u - mean)) ** 2 for u, x in sales) + mean ** 2 * max(0.0, square[start] - sum(x * x for _u, x in sales))
        by_week = 0.0
        for b in range((len(covered) - 1 - start) // 7 + 1):
            hi, lo = len(covered) - 7 * b, max(start, len(covered) - 7 * (b + 1))
            by_week += (weeks.get(b, 0.0) - mean * (weight[lo] - (weight[hi] if hi < len(covered) else 0.0))) ** 2
        r.margin = sqrt(max(var, by_week)) / weight[start] / mean
        r.start, r.weighted, r.weight = start, units, weight[start]
        r.err_day, r.err_week = sqrt(var) / weight[start], sqrt(by_week) / weight[start]
        r.trust, r.why = _trust(r.margin, len(entries), len(covered) - start)
        if len(covered) - start >= 2 * RECENT_DAYS:
            recent = sum(u for (u, _x), e in zip(sales, entries) if pos[e[0]] >= len(covered) - RECENT_DAYS) / RECENT_DAYS
            r.recent, r.recent_noise = recent, 2 * sqrt(var / square[start] / RECENT_DAYS)
            gap = abs(recent / mean - 1)
            if gap > MARGIN_MID and abs(recent - mean) > r.recent_noise and r.trust != "low":
                r.trust, r.why = "low" if gap > MARGIN_LOW else "mid", _("a demanda mudou: {n} por dia nas últimas 4 semanas", n=fmt_num(round(recent, 2)))
        if not adjusted and since > MARGIN_LOW * (len(covered) - since):
            r.trust, r.why = "low", _("item novo: a média simples conta dias sem ele")
        # pedidos sem data contam na proporção dos que têm
        total = float(data["skus"][s][1])
        r.daily = mean * (total / dated if total > dated else 1.0)
    return out


def covered_days(data: Optional[dict]) -> list[int]:
    """Os dias do período (date.toordinal), sem os intervalos entre arquivos somados."""
    from services.slotting import history_periods

    days: set[int] = set()
    for a, b in history_periods(data):
        na, nb = day_number(str(a)[:10]), day_number(str(b)[:10])
        if na is None or nb is None:
            return []
        days.update(range(na, nb + 1))
    return sorted(days)


def _trust(margin: float, sales: int, days: int) -> tuple[str, str]:
    few_days = _("só {n} dia(s) de histórico", n=days)
    if days < NEW_MIN_DAYS:
        return "low", few_days
    if sales < MIN_SALES:
        return "low", _("só {n} dia(s) com saída", n=sales)
    if margin > MARGIN_LOW:
        return "low", _("saídas muito irregulares ou raras")
    if days < MID_DAYS:
        return "mid", few_days
    return ("mid", _("saídas irregulares")) if margin > MARGIN_MID else ("high", "")


def _peak_limit(sizes: list[float], times: Optional[float]) -> float:
    """Até quanto um pedido conta; 0 = sem picos isolados."""
    if not times or len(sizes) < PEAK_MIN_DAYS:
        return 0.0
    limit = median(sizes) * times
    big = sum(1 for m in sizes if m > limit)
    return limit if 0 < big <= max(1, len(sizes) // (PEAK_MIN_DAYS * 2)) else 0.0


def _new_since(idx: list[int], n: int) -> int:
    """Posição da primeira saída quando o SKU é novo no histórico; senão 0 (o início do período)."""
    if len(idx) < 2:
        return 0
    gaps = [b - a for a, b in zip(idx, idx[1:])] + [n - 1 - idx[-1]]
    return idx[0] if idx[0] > max(gaps) else 0
