"""Fuso horário das importações: o relatório pode vir em outro fuso, e a conversão corrige o horário e, quando ele
passa da meia-noite, também a data."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone, tzinfo
from typing import Optional
from zoneinfo import ZoneInfo

from services.i18n import N_, _, fmt_datetime

DEFAULT_TO = "America/Sao_Paulo"  # destino sugerido quando o fuso do navegador não está na lista
# fusos por região: seguem o horário de verão de cada data
ZONES = {
    "UTC": "UTC (GMT)",
    "America/Sao_Paulo": N_("Brasília"),
    "America/Manaus": N_("Manaus, Cuiabá"),
    "America/Rio_Branco": N_("Rio Branco"),
    "America/Noronha": N_("Fernando de Noronha"),
    "America/Argentina/Buenos_Aires": N_("Buenos Aires"),
    "America/Santiago": N_("Santiago"),
    "America/Bogota": N_("Bogotá, Lima"),
    "America/Mexico_City": N_("Cidade do México"),
    "America/New_York": N_("Nova York (leste dos EUA)"),
    "America/Chicago": N_("Chicago (centro dos EUA)"),
    "America/Denver": N_("Denver (montanhas dos EUA)"),
    "America/Los_Angeles": N_("Los Angeles (Pacífico dos EUA)"),
    "Europe/London": N_("Londres, Lisboa"),
    "Europe/Zurich": N_("Basileia, Zurique"),
    "Europe/Paris": N_("Paris, Madri, Berlim, Roma"),
    "Europe/Helsinki": N_("Helsinque, Atenas"),
    "Europe/Moscow": N_("Moscou"),
    "Asia/Dubai": N_("Dubai"),
    "Asia/Kolkata": N_("Índia"),
    "Asia/Shanghai": N_("China, Singapura"),
    "Asia/Tokyo": N_("Tóquio, Seul"),
    "Australia/Sydney": N_("Sydney"),
}
# deslocamentos fixos (sem horário de verão), em minutos
OFFSETS = sorted([h * 60 for h in range(-12, 15) if h] + [-570, -210, 210, 270, 330, 345, 390, 570, 630, 765])


def _offset_label(minutes: int) -> str:
    h, m = divmod(abs(minutes), 60)
    return "UTC" + ("−" if minutes < 0 else "+") + str(h) + (f":{m:02d}" if m else "")


def _offset_id(minutes: int) -> str:
    h, m = divmod(abs(minutes), 60)
    return f"UTC{'-' if minutes < 0 else '+'}{h:02d}:{m:02d}"


_FIXED = {_offset_id(m): m for m in OFFSETS}


def zone(zid: str) -> Optional[tzinfo]:
    if zid in _FIXED:
        return timezone(timedelta(minutes=_FIXED[zid]))
    return ZoneInfo(zid) if zid in ZONES else None


def label(zid: str) -> str:
    """Nome do fuso com o deslocamento: "Brasília (UTC−3)", "Nova York … (UTC−5/−4)" se tiver horário de verão."""
    if zid in _FIXED:
        return _offset_label(_FIXED[zid])
    if zid == "UTC":
        return ZONES[zid]
    z, year = ZoneInfo(zid), date.today().year
    offs = sorted({int(datetime(year, m, 15, tzinfo=z).utcoffset().total_seconds() // 60) for m in (1, 7)})
    return f"{_(ZONES[zid])} · " + "/".join([_offset_label(offs[0])] + [_offset_label(o)[3:] for o in offs[1:]])


def options() -> list[tuple[str, list[tuple[str, str]]]]:
    """Grupos da lista de fusos: por região e por deslocamento fixo."""
    return [(_("Por região (com horário de verão)"), [(z, label(z)) for z in ZONES]),
            (_("Deslocamento fixo"), [(z, label(z)) for z in _FIXED])]


def parse_choice(src, dst) -> Optional[dict]:
    """{"from", "to"} escolhidos na tela; None = não converter. Fuso fora da lista -> ValueError."""
    src, dst = str(src or "").strip(), str(dst or "").strip()
    if not src:
        return None
    if zone(src) is None or zone(dst) is None:
        raise ValueError(_("Escolha o fuso do arquivo e o fuso para converter."))
    return None if src == dst else {"from": src, "to": dst}


def convert(day: str, sec: int, tz: dict) -> tuple[str, int]:
    """(AAAA-MM-DD, segundos desde 0h) no fuso do arquivo -> no fuso de destino. Sem data (ou com data que não
    existe), só o horário muda, com o deslocamento de hoje."""
    a, b = zone(tz["from"]), zone(tz["to"])
    try:
        d = date.fromisoformat(day)
        out = (datetime.combine(d, time(), a) + timedelta(seconds=sec)).astimezone(b)
        return out.date().isoformat(), out.hour * 3600 + out.minute * 60 + out.second
    except (ValueError, OverflowError):
        out = (datetime.combine(date.today(), time(), a) + timedelta(seconds=sec)).astimezone(b)
        return day, out.hour * 3600 + out.minute * 60 + out.second


def convert_orders(seen: dict[str, dict], tz: dict, date_timed: bool, rel_timed: bool) -> tuple[dict, dict, dict]:
    """Data e liberação de cada pedido no fuso de destino. `seen[pedido]` = {"d": data da 1ª linha com data, "dt": o
    horário que veio nela (None = só data), "rel": [(horário, data junto da liberação, data da linha)], "rd": data da
    liberação sem horário}. `date_timed`/`rel_timed`: a coluna tem horários de verdade (data do Excel sem horário chega
    como 00:00 e não pode voltar um dia). Retorna ({pedido: data}, {pedido: segundos}, resumo).

    Liberação só com a hora usa a data da linha: as duas formam o momento, e a data do pedido passa a ser a dele. Com
    data própria diferente da coluna Data, cada uma segue sozinha (data sem horário fica como está)."""
    day_of: dict[str, str] = {}
    rel_of: dict[str, int] = {}
    moved = converted = undated = 0
    for o, e in seen.items():
        old = e["d"] or e["rd"]
        new, done = old, False
        if date_timed and e["d"] and e["dt"] is not None:
            new, done = convert(e["d"], e["dt"], tz)[0], True
        if e["rel"] and not rel_timed:
            rel_of[o] = min(t for t, _rd, _d in e["rel"])
        elif e["rel"]:
            cands = []
            for t, rd, d in e["rel"]:
                row_day = d or e["d"]
                base = rd or row_day
                if base:
                    cands.append((*convert(base, t, tz), base, not rd or not row_day or rd == row_day))
            if cands:
                day, sec, base, same = min(cands)  # a primeira liberação do pedido, já com a data
                rel_of[o] = sec
                if same:
                    old, new = base, day
            else:
                rel_of[o] = min(convert("", t, tz)[1] for t, _rd, _d in e["rel"])
                undated += 1
            done = True
        if new:
            day_of[o] = new
        moved += new != old
        converted += done
    return day_of, rel_of, {**tz, "moved": moved, "converted": converted, "undated": undated}


def note(data: Optional[dict]) -> str:
    """Resultado da conversão para a mensagem da importação ("" sem conversão)."""
    tz = (data or {}).get("tz")
    if not tz:
        return ""
    if not tz["converted"]:
        return " " + _("Fuso horário: nenhum horário encontrado nas colunas Data e Liberação; nada foi convertido.")
    txt = " " + _("Fuso horário convertido de {a} para {b}: {n} pedido(s), {m} com a data corrigida.",
                  a=label(tz["from"]), b=label(tz["to"]), n=tz["converted"], m=tz["moved"])
    if tz["undated"]:
        txt += " " + _("{n} pedido(s) sem data: só o horário mudou.", n=tz["undated"])
    return txt


def example(rows: list, tz: dict) -> Optional[dict]:
    """Um valor da amostra antes e depois ([[Data, Liberação], …]); de preferência um em que a data muda."""
    from services.site_import import _iso_date, _time_of_day

    first = None
    for d_raw, r_raw in rows:
        day, sec = _iso_date(r_raw) or _iso_date(d_raw), _time_of_day(r_raw)
        if sec is None:
            day, sec = _iso_date(d_raw), _time_of_day(d_raw)
            if not sec:  # sem horário (data do Excel chega como 00:00)
                continue
        new_day, new_sec = convert(day, sec, tz)
        out = {"before": _show(day, sec), "after": _show(new_day, new_sec), "moved": new_day != day}
        if out["moved"]:
            return out
        first = first or out
    return first


def _show(day: str, sec: int) -> str:
    try:
        return fmt_datetime(datetime.combine(date.fromisoformat(day), time()) + timedelta(seconds=sec))
    except ValueError:
        return f"{sec // 3600:02d}:{sec // 60 % 60:02d}"
