"""
Análise de um SKU na filial: o comportamento das saídas em gráficos, com a leitura em palavras e a memória de cálculo.

Tudo sai das saídas por dia do histórico (PickHistory.flow). A média, a confiança e o limite dos picos são os de
services/demand_rate.py, com os mesmos parâmetros do Plano de ocupação; aqui as parcelas da conta são abertas por dia,
semana e mês, para dar para refazer à mão. As leituras abaixo usam as unidades já com os picos isolados limitados e só
os dias contados (o item novo conta desde a primeira saída):

- **tendência**: a reta de mínimos quadrados pelas semanas completas (blocos de 7 dias, contados do fim). Sobe ou desce
  quando a inclinação passa de 2 erros padrão e a diferença entre as pontas da reta passa de MARGIN_MID da média.
  Estável quando a diferença, somado o erro, não chega a isso; senão, sem tendência clara. Pede TREND_WEEKS semanas;
- **época do ano**: a saída por dia de cada mês comparada com a média. Só é sazonalidade quando se repete: são precisos
  dois anos de meses completos. Os anos precisam se parecer (correlação ≥ YEARS_ALIKE entre eles, depois de descontada a
  reta de cada ano, para um crescimento não virar época do ano) e o mês ficar acima (ou abaixo) da média do ano mais que
  MARGIN_MID em todos eles. Com menos histórico, a tela mostra os meses e diz que ainda não dá para afirmar;
- **dia da semana**: a média de cada dia comparada com a dos dias em que a filial costuma ter saída (metade das semanas
  ou mais). Destaca diferença acima de MARGIN_MID e de WEEKDAY_ERRORS erros padrão (são vários dias comparados juntos);
- **regularidade**: em quantas semanas saiu e quanto a quantidade varia nelas, com os cortes de Syntetos e Boylan
  (intervalo médio de 1,32 semana, isto é, saída em 76% das semanas; coeficiente de variação² de 0,49, isto é, 70%).
"""
from __future__ import annotations

from calendar import monthrange
from collections import defaultdict
from datetime import date
from itertools import combinations
from math import floor, log10, sqrt
from statistics import mean, median, pstdev
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from services.demand_rate import (HALF_LIFE, MARGIN_LOW, MARGIN_MID, MID_DAYS, MIN_SALES, NEW_MIN_DAYS, PEAK_TIMES, Rate,
                                  covered_days, rates)
from services.i18n import N_, _, fmt_datetime, fmt_num

TREND_WEEKS = 8
YEARS_ALIKE = 0.6
WEEKDAY_ERRORS = 3
OFTEN, VARIES = 1 / 1.32, 0.7  # regularidade: fração das semanas com saída; desvio ÷ média das semanas com saída
WEEKDAYS = (N_("segunda-feira"), N_("terça-feira"), N_("quarta-feira"), N_("quinta-feira"), N_("sexta-feira"),
            N_("sábado"), N_("domingo"))


def num(v: float) -> str:
    """Uma casa a partir de 10; duas abaixo, para o SKU de giro baixo não virar 0."""
    return fmt_num(round(v, 1 if abs(v) >= 10 else 2))


def pct(v: float) -> str:
    return fmt_num(round(v * 100))


def month_label(ym: tuple[int, int]) -> str:
    return f"{ym[1]:02d}/{ym[0]}"


def _next(ym: tuple[int, int], n: int = 1) -> tuple[int, int]:
    k = ym[0] * 12 + ym[1] - 1 + n
    return k // 12, k % 12 + 1


# --------------------------------------------------------------------------- #
# Contas (sem banco)
# --------------------------------------------------------------------------- #
def fit(xs: list[float], ys: list[float]) -> tuple[float, float, float]:
    """Reta de mínimos quadrados: (inclinação, valor em x = 0, erro padrão da inclinação)."""
    n, mx, my = len(xs), mean(xs), mean(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    base = my - slope * mx
    sse = sum((y - base - slope * x) ** 2 for x, y in zip(xs, ys))
    return slope, base, sqrt(sse / (n - 2) / sxx) if n > 2 else 0.0


def trend(weeks: list[dict], sales: int) -> dict:
    """A tendência pelas semanas completas; grava em cada uma o valor da reta (`line`, unidades por semana)."""
    full = [w for w in weeks if w["days"] == 7]
    out = {"weeks": len(full), "kind": "short"}
    if len(full) < TREND_WEEKS or sales < MIN_SALES:
        return out
    xs, ys = [w["x"] for w in full], [w["counted"] for w in full]
    slope, base, err = fit(xs, ys)
    for w in full:
        w["line"] = max(0.0, base + slope * w["x"])
    avg, span = mean(ys), xs[-1] - xs[0]
    gap, noise = abs(slope) * span, 2 * err * span
    if abs(slope) > 2 * err and gap > MARGIN_MID * avg:
        kind = "up" if slope > 0 else "down"
    else:
        kind = "stable" if gap + noise <= MARGIN_MID * avg or abs(slope) > 2 * err else "unclear"
    return {**out, "kind": kind, "slope": slope, "base": base, "err": err, "avg": avg, "span": span, "gap": gap / avg,
            "noise": noise / avg, "first": full[0]["line"] / 7, "last": full[-1]["line"] / 7}


def _alike(a: list[float], b: list[float]) -> float:
    """Correlação entre dois anos, descontada a reta de cada um."""
    def rest(ys):
        slope, base, _err = fit(list(range(12)), ys)
        return [y - base - slope * x for x, y in enumerate(ys)]

    ra, rb = rest(a), rest(b)
    den = sqrt(sum(x * x for x in ra) * sum(x * x for x in rb))
    return sum(x * y for x, y in zip(ra, rb)) / den if den > 1e-9 else 0.0


def season(months: list[dict]) -> dict:
    """A época do ano pelos meses completos e seguidos do fim do histórico."""
    run: list[dict] = []
    for m in months:
        if not m["full"]:
            continue
        run = run + [m] if run and _next(run[-1]["ym"]) == m["ym"] else [m]
    out = {"months": len(run), "years": len(run) // 12, "kind": "short", "high": [], "low": []}
    if len(run) < 24:
        first = run[0]["ym"] if run else _next(months[-1]["ym"])
        return {**out, "when": _next(first, 23)}
    run = run[-12 * out["years"]:]
    blocks = [run[i:i + 12] for i in range(0, len(run), 12)]
    avgs = [sum(m["counted"] for m in b) / sum(m["days"] for m in b) for b in blocks]
    index = [[m["daily"] / a if a else 0.0 for m in b] for b, a in zip(blocks, avgs)]
    alike = mean(_alike(a, b) for a, b in combinations(index, 2))
    table = []
    for i in range(12):
        vs = [ix[i] for ix in index]
        table.append({"month": run[i]["ym"][1], "years": [(b[i]["ym"][0], v) for b, v in zip(blocks, vs)], "avg": mean(vs)})
        if all(v > 1 + MARGIN_MID for v in vs):
            out["high"].append(run[i]["ym"][1])
        elif all(v < 1 - MARGIN_MID for v in vs):
            out["low"].append(run[i]["ym"][1])
    table.sort(key=lambda t: t["month"])
    found = alike >= YEARS_ALIKE and (out["high"] or out["low"])
    return {**out, "kind": "repeats" if found else "differs", "alike": alike, "table": table}


def weekday_pattern(days: list[int], counted: dict[int, float], open_days: set[int], sales: int) -> dict:
    """A média por dia da semana. `open_days` = os dias em que a filial teve alguma saída."""
    rows = []
    for wd in range(7):
        ds = [n for n in days if date.fromordinal(n).weekday() == wd]
        rows.append({"wd": wd, "days": len(ds), "units": sum(counted.get(n, 0.0) for n in ds),
                     "open": bool(ds) and sum(1 for n in ds if n in open_days) * 2 >= len(ds), "mark": ""})
        rows[-1]["daily"] = rows[-1]["units"] / len(ds) if ds else 0.0
    used = {r["wd"] for r in rows if r["open"]}
    values = [counted.get(n, 0.0) for n in days if date.fromordinal(n).weekday() in used]
    base, dev = (mean(values), pstdev(values)) if values else (0.0, 0.0)
    ok = sales >= MIN_SALES and len(used) > 1 and base > 0 and all(r["days"] >= TREND_WEEKS for r in rows if r["open"])
    for r in rows:
        r["err"] = dev / sqrt(r["days"]) if r["days"] else 0.0
        gap = r["daily"] - base
        if ok and r["open"] and abs(gap) > MARGIN_MID * base and abs(gap) > WEEKDAY_ERRORS * r["err"]:
            r["mark"] = "high" if gap > 0 else "low"
    return {"kind": "short" if not ok else "marked" if any(r["mark"] for r in rows) else "even", "rows": rows,
            "base": base, "dev": dev}


def regularity(weeks: list[dict]) -> dict:
    full = [w["counted"] for w in weeks if w["days"] == 7]
    sold = [v for v in full if v > 0]
    out = {"weeks": len(full), "sold": len(sold), "kind": "short"}
    if len(full) < TREND_WEEKS or not sold:
        return out
    share, varies = len(sold) / len(full), pstdev(sold) / mean(sold)
    kind = ("smooth" if varies <= VARIES else "erratic") if share >= OFTEN else ("sparse" if varies <= VARIES else "lumpy")
    return {**out, "kind": kind, "share": share, "varies": varies, "avg": mean(sold), "dev": pstdev(sold)}


def breakdown(days: list[int], entries: list, r: Rate, half_life: Optional[float]) -> dict:
    """As parcelas da média e da confiança por dia com saída, por semana (blocos de 7 dias, contados do fim) e por mês."""
    end, avg = days[-1], r.weighted / r.weight
    w = {n: 0.5 ** ((end - n) / half_life) if half_life else 1.0 for n in days}
    rows = []
    for n, u, m, *_k in entries:
        if n not in w:
            continue
        cut = m - r.peak_limit if r.peak_limit and m > r.peak_limit else 0.0
        c = u - cut
        rows.append({"day": date.fromordinal(n), "n": n, "units": u, "biggest": m, "cut": cut, "counted": c, "weight": w[n],
                     "weighted": c * w[n], "square": (w[n] * (c - avg)) ** 2})
    by = {e["n"]: e for e in rows}

    def part(ds: list[int]) -> dict:
        es = [by[n] for n in ds if n in by]
        g = {k: sum(e[k] for e in es) for k in ("units", "cut", "counted", "weighted")}
        g.update(days=len(ds), sales=len(es), wdays=sum(w[n] for n in ds), a=date.fromordinal(ds[0]), b=date.fromordinal(ds[-1]))
        g["daily"] = g["counted"] / len(ds)
        return g

    weeks = []
    for hi in range(len(days), 0, -7):
        g = part(days[max(0, hi - 7):hi])
        g["expected"] = avg * g["wdays"]
        g["square"] = (g["weighted"] - g["expected"]) ** 2
        weeks.append(g)
    weeks.reverse()
    first = next((g["a"] for g in weeks if g["days"] == 7), weeks[0]["a"])
    for g in weeks:
        g["x"] = (g["a"] - first).days / 7 + 1
    groups: dict[tuple, list[int]] = defaultdict(list)
    for n in days:
        d = date.fromordinal(n)
        groups[(d.year, d.month)].append(n)
    months = [{**part(ds), "ym": ym, "full": len(ds) == monthrange(*ym)[1]} for ym, ds in sorted(groups.items())]
    idle_w2 = sum(w[n] ** 2 for n in days if n not in by)
    return {"rows": rows, "weeks": weeks, "months": months, "avg": avg, "sales_square": sum(e["square"] for e in rows),
            "idle_square": avg ** 2 * idle_w2, "weeks_square": sum(g["square"] for g in weeks)}


def analyse(data: dict, flow: dict, sku: str, r: Rate, half_life: Optional[float]) -> dict:
    """Tudo o que se calcula das saídas por dia do SKU (`r` = o Rate dele, com a confiança avaliada)."""
    days = covered_days(data)[r.start:]
    b = breakdown(days, flow[sku], r, half_life)
    rows = b["rows"]
    counted = {e["n"]: e["counted"] for e in rows}
    total = sum(counted.values())
    base = total / len(days)
    for m in b["months"]:
        m["index"] = m["daily"] / base
    ns = [e["n"] for e in rows]
    gaps = [y - x for x, y in zip(ns, ns[1:])]
    open_days = {e[0] for es in flow.values() for e in es}
    return {**b, "days": len(days), "from": date.fromordinal(days[0]), "to": date.fromordinal(days[-1]), "base": base,
            "counted": total, "dated": sum(e["units"] for e in rows), "before": days.index(ns[0]), "sales": len(rows), "typical": median(e["biggest"] for e in rows),
            "top": max(rows, key=lambda e: e["units"]), "gap": mean(gaps) if gaps else None, "gap_max": max(gaps, default=None),
            "idle": days[-1] - ns[-1], "last_sale": date.fromordinal(ns[-1]),
            "trend": trend(b["weeks"], len(rows)), "season": season(b["months"]),
            "weekday": weekday_pattern(days, counted, open_days, len(rows)), "regular": regularity(b["weeks"])}


# --------------------------------------------------------------------------- #
# Leitura em palavras
# --------------------------------------------------------------------------- #
def _list(items: list[str]) -> str:
    return ", ".join(items)


def readings(a: dict, r: Rate) -> list[dict]:
    """[{icon, title, head, text, calc}]: o comportamento do SKU em frases curtas; `calc` = a âncora da conta."""
    out = []

    def add(icon, title, head, text, calc):
        out.append({"icon": icon, "title": title, "head": head, "text": [t for t in text if t], "calc": calc})

    add("bi-speedometer2", _("Quanto sai"), _("{n} unidades por dia", n=num(r.daily)), [
        _("É a média usada no plano de ocupação e na cobertura."),
        _("Sem os ajustes, seriam {n}.", n=num(r.simple)) if num(r.simple) != num(r.daily) else "",
        _("Nas últimas 4 semanas saíram {n} por dia.", n=num(r.recent)) if r.recent is not None else ""], "calc-mean")

    g = a["regular"]
    heads = {"smooth": _("Regular"), "erratic": _("Frequente, com quantidade variável"),
             "sparse": _("Esporádico, com quantidade parecida"), "lumpy": _("Esporádico e com quantidade variável")}
    idle = (_("Atenção: está há {n} dia(s) sem saída, mais do que qualquer intervalo anterior ({m} dia(s)).", n=a["idle"], m=a["gap_max"])
            if a["sales"] >= MIN_SALES and a["idle"] > a["gap_max"] else "")
    if g["kind"] == "short":
        add("bi-calendar-check", _("Regularidade"), _("Ainda não dá para dizer"),
            [_("São precisas {n} semanas completas de histórico; há {m}.", n=TREND_WEEKS, m=g["weeks"]), idle], "calc-regular")
    else:
        add("bi-calendar-check", _("Regularidade"), heads[g["kind"]], [
            _("Saiu em {n} de {m} semanas. Nelas, a quantidade varia cerca de {p}% para mais ou para menos.", n=g["sold"],
              m=g["weeks"], p=pct(g["varies"])), idle], "calc-regular")

    t = a["trend"]
    span = _("A reta que resume as semanas vai de {a} para {b} por dia.", a=num(t["first"]), b=num(t["last"])) if "slope" in t else ""
    if t["kind"] == "short":
        add("bi-graph-up-arrow", _("Tendência"), _("Ainda não dá para dizer"), [
            _("São precisas {n} semanas completas e {m} dias com saída; há {a} e {b}.", n=TREND_WEEKS, m=MIN_SALES,
              a=t["weeks"], b=a["sales"])], "calc-trend")
    elif t["kind"] in ("up", "down"):
        add("bi-graph-up-arrow" if t["kind"] == "up" else "bi-graph-down-arrow", _("Tendência"),
            _("Subindo") if t["kind"] == "up" else _("Caindo"), [
                span, _("Com menos de dois anos de histórico, parte disso pode ser só uma época do ano.")
                if a["season"]["kind"] == "short" else ""], "calc-trend")
    elif t["kind"] == "stable":
        add("bi-arrow-right", _("Tendência"), _("Estável"), [span, _("A diferença é pequena perto da média.")], "calc-trend")
    else:
        add("bi-question-circle", _("Tendência"), _("Sem tendência clara"), [
            span, _("As semanas variam tanto que essa diferença pode ser acaso.")], "calc-trend")

    s = a["season"]
    if s["kind"] == "short":
        full = [m for m in a["months"] if m["full"]]
        hi, lo = (max(full, key=lambda m: m["daily"]), min(full, key=lambda m: m["daily"])) if len(full) > 1 else (None, None)
        add("bi-calendar3", _("Época do ano"), _("Ainda não dá para confirmar"), [
            _("Para dizer que um mês é forte todo ano, é preciso ver o mesmo mês em dois anos. Há {n} meses completos e seguidos; com {m}, em {d}, a tela passa a avaliar.",
              n=s["months"], m=24, d=month_label(s["when"])),
            _("Neste período, o mês mais forte foi {a} ({p}% da média) e o mais fraco, {b} ({q}%).", a=month_label(hi["ym"]),
              p=pct(hi["index"]), b=month_label(lo["ym"]), q=pct(lo["index"])) if hi and hi["daily"] > lo["daily"] else ""],
            "calc-season")
    elif s["kind"] == "repeats":
        nm = lambda ms: _list([f"{m:02d}" for m in sorted(ms)])  # noqa: E731
        add("bi-calendar3", _("Época do ano"), _("Há um padrão que se repete"), [
            _("Meses fortes em todos os anos: {m}.", m=nm(s["high"])) if s["high"] else "",
            _("Meses fracos em todos os anos: {m}.", m=nm(s["low"])) if s["low"] else ""], "calc-season")
    else:
        add("bi-calendar3", _("Época do ano"), _("Nenhum padrão que se repita"), [
            _("Comparando {n} anos, os meses fortes de um não são os mesmos do outro ou a diferença é pequena.", n=s["years"])],
            "calc-season")

    k = a["weekday"]
    if k["kind"] == "short":
        add("bi-calendar-week", _("Dia da semana"), _("Ainda não dá para dizer"), [
            _("São precisas {n} semanas e {m} dias com saída.", n=TREND_WEEKS, m=MIN_SALES)], "calc-weekday")
    elif k["kind"] == "even":
        add("bi-calendar-week", _("Dia da semana"), _("Sem dia preferido"), [
            _("As diferenças entre os dias são pequenas ou podem ser acaso.")], "calc-weekday")
    else:
        names = lambda mark: _list([f"{_(WEEKDAYS[x['wd']])} ({pct(x['daily'] / k['base'])}%)" for x in k["rows"] if x["mark"] == mark])  # noqa: E731
        hi, lo = names("high"), names("low")
        add("bi-calendar-week", _("Dia da semana"), _("Alguns dias se destacam"), [
            _("Acima da média: {d}.", d=hi) if hi else "", _("Abaixo da média: {d}.", d=lo) if lo else "",
            _("100% = a média dos dias em que a filial costuma ter saída.")], "calc-weekday")
    return out


def trust_rules(a: dict, r: Rate, adjusted: bool) -> list[dict]:
    """As regras da confiança com os números do SKU: [{name, value, mid, low, level}]."""
    lv = lambda low, mid: "low" if low else "mid" if mid else "high"  # noqa: E731
    out = [
        {"name": _("Dias contados"), "value": fmt_num(a["days"]), "mid": _("menos de {n}", n=MID_DAYS),
         "low": _("menos de {n}", n=NEW_MIN_DAYS), "level": lv(a["days"] < NEW_MIN_DAYS, a["days"] < MID_DAYS)},
        {"name": _("Dias com saída"), "value": fmt_num(a["sales"]), "mid": "—", "low": _("menos de {n}", n=MIN_SALES),
         "level": lv(a["sales"] < MIN_SALES, False)},
        {"name": _("Margem de erro"), "value": f"±{pct(r.margin)}%", "mid": _("acima de {n}%", n=pct(MARGIN_MID)),
         "low": _("acima de {n}%", n=pct(MARGIN_LOW)), "level": lv(r.margin > MARGIN_LOW, r.margin > MARGIN_MID)}]
    if r.recent is not None:
        gap = abs(r.recent / a["avg"] - 1)
        real = abs(r.recent - a["avg"]) > r.recent_noise
        out.append({"name": _("Diferença das últimas 4 semanas para a média"),
                    "value": f"{pct(gap)}%" + ("" if real else " (" + _("dentro da variação normal") + ")"),
                    "mid": _("acima de {n}%", n=pct(MARGIN_MID)), "low": _("acima de {n}%", n=pct(MARGIN_LOW)),
                    "level": lv(real and gap > MARGIN_LOW, real and gap > MARGIN_MID)})
    if not adjusted:
        new = r.trust == "low" and all(x["level"] != "low" for x in out)
        out.append({"name": _("Dias antes da primeira saída (média simples)"), "value": fmt_num(a["before"]), "mid": "—",
                    "low": _("item novo no histórico"), "level": lv(new, False)})
    return out


# --------------------------------------------------------------------------- #
# Desenho dos gráficos (o SVG é montado na tela)
# --------------------------------------------------------------------------- #
def ticks(top: float) -> list[float]:
    """De 0 ao primeiro valor redondo que cobre `top`, em 3 a 6 marcas."""
    if top <= 0:
        return [0.0, 1.0]
    raw = top / 4
    mag = 10 ** floor(log10(raw))
    step = next(k * mag for k in (1, 2, 2.5, 5, 10) if k * mag >= raw * (1 - 1e-9))
    out = [0.0]
    while out[-1] < top * (1 - 1e-9):
        out.append(round(out[-1] + step, 10))
    return out


def chart(items: list[dict], width: int, height: int = 240, line: Optional[float] = None) -> dict:
    """Barras: cada item traz `value`, `label`, `tip` e, se houver, `extra` (empilhado em cima), `trend` (ponto da reta),
    `dots`, `text` (valor escrito) e `soft` (barra clara). `line` = uma linha horizontal de referência. Um pico que
    passa do dobro das outras barras é cortado no alto, com o total escrito, para não achatar o resto (`broken`)."""
    tops = [i["value"] for i in items] + [i.get("trend") or 0.0 for i in items]
    whole = max(i["value"] + i.get("extra", 0.0) for i in items)
    broken = whole > 2 * max(tops)
    tops.append(max(tops) * 1.3 if broken else whole)
    tops += [v for i in items for v in i.get("dots", ())] + [line or 0.0]
    tk = ticks(max(tops))
    x0, x1, y0, y1 = 52, width - 8, height - 26, 18
    y = lambda v: round(y0 - (y0 - y1) * v / tk[-1], 1)  # noqa: E731
    slot = (x1 - x0) / len(items)
    bar = max(1.0, min(slot - 2, slot * 0.8, 48))
    bars = []
    for i, it in enumerate(items):
        cx = x0 + slot * (i + 0.5)
        total = it["value"] + it.get("extra", 0.0)
        cut = total > tk[-1]
        yv, ye = y(it["value"]), y(min(total, tk[-1]))
        bars.append({**it, **({"text": num(total)} if cut else {}), "cut": cut, "x": round(cx - bar / 2, 1), "w": round(bar, 1), "cx": round(cx, 1), "y": yv, "h": round(y0 - yv, 1),
                     "ey": ye, "eh": round(yv - ye, 1), "hx": round(cx - slot / 2, 1), "hw": round(slot, 1),
                     "dy": [y(v) for v in it.get("dots", ())]})
    points = " ".join(f"{b['cx']},{y(b['trend'])}" for b in bars if b.get("trend") is not None)
    return {"w": width, "h": height, "x0": x0, "x1": x1, "y0": y0, "y1": y1, "bars": bars, "points": points, "broken": broken,
            "ticks": [(y(v), v) for v in tk], "line": y(line) if line is not None else None}


def charts(a: dict, r: Rate) -> dict:
    d = lambda x: fmt_datetime(x, False, False)  # noqa: E731
    weeks, wk = a["weeks"], []
    step = max(1, -(-len(weeks) // 13))
    for i, w in enumerate(weeks):
        tip = [_("{a} a {b}", a=d(w["a"]), b=fmt_datetime(w["b"], False)), _("{n} unidades", n=fmt_num(round(w["units"], 1)))]
        if w["cut"]:
            tip.append(_("{n} acima do limite do pico", n=fmt_num(round(w["cut"], 1))))
        if "line" in w:
            tip.append(_("tendência: {n}", n=num(w["line"])))
        if w["days"] < 7:
            tip.append(_("semana incompleta: {n} dia(s)", n=w["days"]))
        wk.append({"value": w["counted"], "extra": w["cut"], "trend": w.get("line"), "soft": w["days"] < 7,
                   "label": d(w["a"]) if i % step == 0 else "", "tip": tip})
    ms = a["months"]
    few, step = len(ms) <= 14, max(1, -(-len(ms) // 14))
    peak = max(ms, key=lambda m: m["daily"])
    month = [{"value": m["daily"], "soft": not m["full"], "label": month_label(m["ym"]) if i % step == 0 else "",
              "text": num(m["daily"]) if few or m is peak else "",
              "tip": [month_label(m["ym"]), _("{n} por dia", n=num(m["daily"])), _("{p}% da média", p=pct(m["index"]))]
              + ([] if m["full"] else [_("mês incompleto: {n} dia(s)", n=m["days"])])} for i, m in enumerate(ms)]
    k = a["weekday"]
    week = [{"value": x["daily"], "soft": not x["open"], "label": _(WEEKDAYS[x["wd"]]).split("-")[0], "text": num(x["daily"]),
             "tip": [_(WEEKDAYS[x["wd"]]), _("{n} por dia", n=num(x["daily"]))]
             + ([_("{p}% da média", p=pct(x["daily"] / k["base"]))] if x["open"] and k["base"] else [_("a filial quase não tem saída neste dia")])}
            for x in k["rows"]]
    out = {"weeks": chart(wk, 940, 270), "months": chart(month, 940 if len(ms) > 14 else 700, line=a["base"]),
           "weekday": chart(week, 460, line=k["base"] or None)}
    if a["season"].get("table"):
        out["season"] = chart([{"value": t["avg"] * 100, "label": f"{t['month']:02d}", "text": pct(t["avg"]) + "%",
                                "dots": [v * 100 for _y, v in t["years"]],
                                "tip": [f"{t['month']:02d}"] + [f"{y}: {pct(v)}%" for y, v in t["years"]]}
                               for t in a["season"]["table"]], 940, line=100.0)
    return out


# --------------------------------------------------------------------------- #
# A tela
# --------------------------------------------------------------------------- #
def build(db: Session, branch_id: int, sku: str, days: Optional[int] = None, adjusted: bool = True,
          half_life: Optional[float] = HALF_LIFE, peak_times: Optional[float] = PEAK_TIMES) -> Optional[dict]:
    """A análise do SKU na filial (None = a filial não tem histórico ou o SKU não está nele)."""
    from models import PickHistory, Product, StockItem, StockPolicy, StorageLocation
    from services.demand import period_days
    from services.occupancy_plan import PlanRow
    from services.slotting import PQR, classify_abc, popularity

    h = db.scalar(select(PickHistory).where(PickHistory.branch_id == branch_id))
    data = (h.data or {}) if h is not None else {}
    units = popularity(data, "units")
    if sku not in units:
        return None
    by_lines = data.get("kind") != "column"
    lines = popularity(data, "lines") if by_lines else {}
    ndays = period_days(data, days)
    flow = h.flow if ndays else None
    one = {**data, "skus": {sku: data["skus"][sku]}}
    r = rates(one, {sku: (flow or {}).get(sku)} if flow else None, ndays, half_life, peak_times, adjusted)[sku] if ndays else None

    prod = db.scalar(select(Product).where(Product.sku == sku))
    stock, mn, mx = 0.0, None, None
    if prod is not None:
        stock = float(db.scalar(select(func.sum(StockItem.quantity)).join(StorageLocation, StorageLocation.id == StockItem.location_id)
                                .where(StorageLocation.branch_id == branch_id, StockItem.product_id == prod.id)) or 0)
        pol = db.scalar(select(StockPolicy).where(StockPolicy.branch_id == branch_id, StockPolicy.product_id == prod.id))
        if pol is not None:
            mn, mx = (float(v) if v is not None else None for v in (pol.min_level, pol.max_level))
    calc = PlanRow(0, sku, "", daily=r.daily if r else None, min_level=mn)
    out = {"sku": sku, "product": prod, "units": units[sku], "lines": int(lines[sku]) if sku in lines else None,
           "abc": classify_abc(units)[sku], "pqr": classify_abc(lines, PQR)[sku] if sku in lines else "",
           "share": units[sku] / sum(units.values()), "rate": r, "days": ndays, "dates": data.get("dates"), "by_lines": by_lines,
           "stock": stock, "min": mn, "max": mx, "stock_days": calc.coverage(stock), "max_days": calc.coverage(mx),
           "per_month": calc.per_month(mx), "a": None}
    if r is not None and r.trust:
        a = analyse(data, flow, sku, r, half_life if adjusted else None)
        out.update(a=a, readings=readings(a, r), rules=trust_rules(a, r, adjusted), charts=charts(a, r))
    return out
