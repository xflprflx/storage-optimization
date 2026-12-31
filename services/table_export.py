"""
Exportar as tabelas das telas para Excel (.xlsx) ou CSV, de forma genérica:

- Tela de GET com paginação: o botão pede a mesma URL com `_export=xlsx|csv&_t=<n>`. O middleware liga o "modo
  exportação" (a paginação devolve todas as linhas, até EXPORT_MAX), a tela é montada normalmente e `render()` troca o
  HTML pela planilha da n-ésima tabela (`data-nk-ti`, marcado no próprio render).
- Demais tabelas (sem paginação, montadas no JavaScript ou de telas de resultado de um envio): o navegador lê a tabela
  como ela aparece e envia as linhas para POST /export/table, que devolve o arquivo.

Regras da leitura: a coluna sem nenhum texto no corpo (caixas de marcar, botões de ações) sai; o que só aparece no
celular (`d-*-none`), `d-none` sem outra classe de exibição, `.nk-noexport`, `<script>`, `<style>` e `<template>` não
entram; campos de formulário valem o valor (select: a opção escolhida).

Número ou código: "184.182" pode ser a quantidade 184182 ou o SKU 184.182, e só o texto não diz qual. Quem diz é a tela:
célula à direita (`text-end`) é número; com `.mono`, ou em coluna de código (SKU, Endereço, Nome…), é texto. Sem
nenhuma dessas marcas, o que tem separador de milhar fica como texto (`cell_number`).
"""
from __future__ import annotations

import csv
import io
import re
from contextvars import ContextVar
from datetime import date
from html.parser import HTMLParser
from typing import Optional

from services.i18n import N_, _

EXPORT_MAX = 50000
FORMATS = ("xlsx", "csv")
_EXPORTING: ContextVar[bool] = ContextVar("nk_exporting", default=False)


# --------------------------------------------------------------------------- #
# Modo exportação (paginação sem limite)
# --------------------------------------------------------------------------- #
def begin(query_string: str):
    """Liga o modo exportação se a URL pede `_export=` (chamado pelo middleware); devolve o token para `end`."""
    from urllib.parse import parse_qs

    fmt = (parse_qs(query_string).get("_export") or [""])[0]
    return _EXPORTING.set(fmt in FORMATS)


def end(token) -> None:
    _EXPORTING.reset(token)


def per_page(n: int) -> int:
    return EXPORT_MAX if _EXPORTING.get() else n


def exporting() -> bool:
    return _EXPORTING.get()


# --------------------------------------------------------------------------- #
# Leitura das tabelas do HTML
# --------------------------------------------------------------------------- #
_TABLE_OPEN = re.compile(r"<table(?=[\s>])", re.I)


_RAW = re.compile(r"(<script\b.*?</script\s*>|<style\b.*?</style\s*>|<!--.*?-->)", re.S | re.I)


def mark_tables(html: str) -> str:
    """Numera as tabelas do HTML (data-nk-ti="0", "1"…) na ordem em que aparecem (fora de scripts, estilos e
    comentários, como o leitor das tabelas)."""
    n = iter(range(10 ** 6))
    parts = _RAW.split(html)
    for i in range(0, len(parts), 2):  # as posições pares ficam fora dos trechos crus
        parts[i] = _TABLE_OPEN.sub(lambda m: f'<table data-nk-ti="{next(n)}"', parts[i])
    return "".join(parts)


_HIDE_ALWAYS = re.compile(r"^d-(sm|md|lg|xl|xxl)-none$")
_SHOW = re.compile(r"^d-(sm|md|lg|xl|xxl)-(table-cell|block|inline|inline-block|flex|inline-flex|table|table-row|grid)$")
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}


def _hidden(attrs: dict) -> bool:
    cls = (attrs.get("class") or "").split()
    if "nk-noexport" in cls or "visually-hidden" in cls or "data-noexport" in attrs or "hidden" in attrs:
        return True
    if any(_HIDE_ALWAYS.match(c) for c in cls):
        return True
    return "d-none" in cls and not any(_SHOW.match(c) for c in cls)


class Cell(str):
    """Texto de uma célula + o que a tela diz dela: "num" (número), "code" (código) ou "" (não diz)."""
    kind = ""

    def __new__(cls, text: str, kind: str = ""):
        self = super().__new__(cls, text)
        self.kind = kind
        return self


def _kind(cls: str, now: str = "") -> str:
    """O tipo da célula depois de ver as classes dela ou de um elemento dentro dela (`text-end` só vale na célula)."""
    return "code" if not now and "mono" in cls.split() else now


class _Tables(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables: list[dict] = []
        self.stack: list[dict] = []  # tabelas abertas (aninhadas)
        self.skip = 0  # profundidade dentro de um elemento oculto
        self.tags: list[tuple[str, bool]] = []  # (tag, abriu um trecho oculto)
        self.select: Optional[dict] = None
        self.count = 0  # nº de <table> já abertas (a mesma numeração de mark_tables)

    # célula atual da tabela mais interna
    def _cell(self):
        t = self.stack[-1] if self.stack else None
        return t["cell"] if t is not None else None

    def handle_starttag(self, tag, attrs_list):
        attrs = dict(attrs_list)
        hide = tag in ("script", "style", "template") or _hidden(attrs)
        if tag not in _VOID:
            self.tags.append((tag, hide))
            if hide:
                self.skip += 1
        idx = None
        if tag == "table":  # conta também as ocultas (a numeração tem de bater com mark_tables)
            idx, self.count = self.count, self.count + 1
        if self.skip:
            return
        if tag == "table":
            self.stack.append({"rows": [], "head": 0, "row": None, "cell": None, "in_head": False, "nested": bool(self.stack),
                               "idx": idx})
            return
        if not self.stack:
            return
        t = self.stack[-1]
        if tag == "thead":
            t["in_head"] = True
        elif tag in ("tbody", "tfoot"):
            t["in_head"] = False
        elif tag == "tr":
            t["row"] = []
            t["row_head"] = t["in_head"]
        elif tag in ("td", "th") and t["row"] is not None:
            cls = attrs.get("class") or ""
            t["cell"] = {"text": [], "kind": "num" if "text-end" in cls.split() else _kind(cls), "span": max(1, min(int(attrs.get("colspan") or 1) if str(attrs.get("colspan") or "1").isdigit() else 1, 50))}
        elif t["cell"] is not None:
            t["cell"]["kind"] = _kind(attrs.get("class") or "", t["cell"]["kind"])
            if tag == "br":
                t["cell"]["text"].append(" ")
            elif tag == "input" and (attrs.get("type") or "text") in ("text", "number", "search", "date", "email", "tel", "url"):
                t["cell"]["text"].append(" " + (attrs.get("value") or "") + " ")
            elif tag == "select":
                self.select = {"first": None, "chosen": None, "opt": None}
            elif tag == "option" and self.select is not None:
                self.select["opt"] = {"text": [], "sel": "selected" in attrs}
            elif tag in ("div", "p", "li"):
                t["cell"]["text"].append(" ")

    def handle_endtag(self, tag):
        if tag in _VOID:
            return
        # fecha até a tag correspondente (tolera tags sem fechamento; ignora fechamento sem abertura)
        if not any(t_open == tag for t_open, _h in self.tags):
            return
        while self.tags:
            t_open, hide = self.tags.pop()
            if hide:
                self.skip -= 1
            if t_open == tag:
                break
        if self.skip:
            return
        if not self.stack:
            return
        t = self.stack[-1]
        if tag == "option" and self.select is not None and self.select["opt"] is not None:
            o = self.select["opt"]
            txt = " ".join("".join(o["text"]).split())
            if self.select["first"] is None:
                self.select["first"] = txt
            if o["sel"]:
                self.select["chosen"] = txt
            self.select["opt"] = None
        elif tag == "select" and self.select is not None:
            if t["cell"] is not None:
                t["cell"]["text"].append(" " + (self.select["chosen"] or self.select["first"] or "") + " ")
            self.select = None
        elif tag in ("td", "th") and t["cell"] is not None and t["row"] is not None:
            c = t["cell"]
            t["row"].append(Cell(" ".join("".join(c["text"]).split()), c["kind"]))
            t["row"].extend([""] * (c["span"] - 1))
            t["cell"] = None
        elif tag == "tr" and t["row"] is not None:
            if t["row"]:
                t["rows"].append(t["row"])
                if t.get("row_head") and len(t["rows"]) == t["head"] + 1:
                    t["head"] += 1
            t["row"] = None
        elif tag == "thead":
            t["in_head"] = False
        elif tag == "table":
            done = self.stack.pop()
            if not done["nested"]:
                self.tables.append({"rows": done["rows"], "head": done["head"], "idx": done["idx"]})
            elif self.stack and self.stack[-1]["cell"] is not None:  # tabela dentro de célula: vira texto
                self.stack[-1]["cell"]["text"].append(" " + " ".join(" ".join(r) for r in done["rows"]) + " ")

    def handle_data(self, data):
        if self.skip or not self.stack:
            return
        if self.select is not None:
            if self.select.get("opt") is not None:
                self.select["opt"]["text"].append(data)
            return
        c = self._cell()
        if c is not None:
            c["text"].append(data)


def tables(html: str) -> list[dict]:
    """Tabelas de 1º nível do HTML, na ordem: {"rows": [[...]], "head": nº de linhas de cabeçalho}."""
    p = _Tables()
    p.feed(html)
    p.close()
    return p.tables


def clean(rows: list[list], head: int) -> list[list[str]]:
    """Linhas do mesmo tamanho, sem as colunas vazias no corpo (caixas de marcar, ações) nem linhas vazias."""
    rows = [[Cell(str(c if c is not None else "").strip(), getattr(c, "kind", "")) for c in r] for r in rows if r]
    if not rows:
        return []
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    body = rows[head:] or rows
    keep = [i for i in range(width) if any(r[i] for r in body)]
    out = [[r[i] for i in keep] for r in rows]
    out = [r for r in out if any(r)]
    # "—" é como as telas mostram o vazio: na planilha vira célula vazia (a coluna, se tem título, fica)
    return [r if n < head else ["" if v in ("—", "–") else v for v in r] for n, r in enumerate(out)]


# --------------------------------------------------------------------------- #
# Arquivos
# --------------------------------------------------------------------------- #
def _number(text: str, dec: str, th: str):
    """Texto no formato do idioma -> número (para o Excel); códigos com zero à esquerda continuam texto."""
    t = text.replace(" ", " ").replace(" ", " ").strip()
    m = re.fullmatch(r"(-?)([\d .,]+?)(\s?%)?", t)
    if not m or not any(ch.isdigit() for ch in t):
        return None
    th = " " if th.isspace() else th  # em francês o milhar é um espaço estreito, igualado acima
    sign, digits, pct = m.group(1), m.group(2).strip(), m.group(3)
    if th == " ":
        digits = digits.replace(" ", "")
    elif " " in digits:
        return None
    if th and th != " ":
        groups = digits.split(dec)[0].split(th)
        if len(groups) > 1 and (any(len(g) != 3 for g in groups[1:]) or not groups[0] or len(groups[0]) > 3):
            return None
        digits = digits.replace(th, "")
    if digits.count(dec) > 1:
        return None
    int_part = digits.split(dec)[0]
    if len(int_part) > 1 and int_part.startswith("0"):
        return None  # 01, 007: código
    if len(int_part) > 15:
        return None  # EAN e afins: texto
    try:
        v = float(digits.replace(dec, "."))
    except ValueError:
        return None
    v = -v if sign else v
    if pct:
        return v / 100, True
    return (int(v) if v.is_integer() and dec not in digits else v), False


# Colunas que identificam alguma coisa: o valor é texto mesmo quando só tem algarismos
_CODE_HEADS = (N_("SKU"), N_("Código"), N_("Produto"), N_("Item"), N_("Nome"), N_("Descrição"), N_("Apelido"), N_("Pedido"),
               N_("Endereço"), N_("Endereço antigo"), N_("Endereço padrão"), N_("Endereço padrão hoje"), N_("Novo endereço"),
               N_("Novo endereço padrão"), N_("Onde"), N_("Onde está"), N_("Sai de"), N_("Vai para"), N_("Manter em"),
               N_("Destino"), N_("Filial"), N_("Armazém"), N_("Empresa"), N_("Usuário"), N_("Estante"), N_("Estrutura"),
               N_("Corredor"), N_("Bin"), N_("Tipo de bin"), N_("Modelo"), N_("Modelo de embalagem"), N_("Modelo de dentro"),
               N_("Modelo de fora"), N_("Material"), N_("Tipo de material"), N_("Peça"), N_("Observação"))


def code_columns(rows: list[list[str]], head: int) -> set[int]:
    """Posições das colunas com título de código (no idioma atual ou em português)."""
    names = {n.casefold() for h in _CODE_HEADS for n in (h, _(h))}
    return {i for r in rows[:head] for i, v in enumerate(r) if v.casefold() in names}


def cell_number(val: str, in_code_column: bool, dec: str, th: str):
    """O número da célula (como em `_number`) ou None, se ela é texto ou código."""
    kind = getattr(val, "kind", "")
    if kind != "num" and in_code_column:
        return None
    num = _number(val, dec, th)
    if num is None or kind == "num" or num[1]:
        return num
    digits = val.lstrip("-")
    if kind == "code":  # nº de linha (12) continua número; 184.182 e 12,50 são código
        return num if digits.isdigit() else None
    grouped = th in digits or any(ch.isspace() for ch in digits)  # (em francês o milhar é um espaço)
    return None if grouped else num


def xlsx_bytes(rows: list[list[str]], head: int, title: str) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    from services.i18n import seps

    dec, th = seps()
    codes = code_columns(rows, head)
    wb = Workbook()
    ws = wb.active
    ws.title = re.sub(r"[\[\]:*?/\\]", " ", title)[:31] or "Planilha"
    bold, fill = Font(bold=True), PatternFill("solid", fgColor="E9EEF2")
    widths: dict[int, int] = {}
    for r_i, row in enumerate(rows, start=1):
        for c_i, val in enumerate(row, start=1):
            cell = ws.cell(row=r_i, column=c_i)
            num = None if r_i <= head else cell_number(val, c_i - 1 in codes, dec, th)
            if num is not None:
                cell.value = num[0]
                if num[1]:
                    cell.number_format = "0.0%"
            else:
                cell.value = val if val == "" or val[0] not in "=+-@" else "'" + val  # sem fórmulas vindas do texto
                if r_i > head and val[:1].isdigit():
                    cell.number_format = "@"  # texto também depois de editar a célula no Excel
            if r_i <= head:
                cell.font, cell.fill = bold, fill
            widths[c_i] = max(widths.get(c_i, 0), min(len(val), 60))
    for c_i, w in widths.items():
        ws.column_dimensions[get_column_letter(c_i)].width = max(8, w + 2)
    if head:
        ws.freeze_panes = ws.cell(row=head + 1, column=1)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def csv_bytes(rows: list[list[str]]) -> bytes:
    """CSV para o Excel do idioma: `;` quando a vírgula é o separador decimal, UTF-8 com BOM."""
    from services.i18n import seps

    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";" if seps()[0] == "," else ",", lineterminator="\r\n")
    for r in rows:
        w.writerow([("'" + v) if v and v[0] in "=+-@" else v for v in r])
    return ("﻿" + buf.getvalue()).encode("utf-8")


def filename(title: str, fmt: str) -> str:
    import unicodedata

    base = unicodedata.normalize("NFKD", title or "tabela").encode("ascii", "ignore").decode()
    base = re.sub(r"[^A-Za-z0-9]+", "-", base).strip("-").lower()[:60] or "tabela"
    return f"{base}-{date.today().isoformat()}.{fmt}"


def response(rows: list[list[str]], head: int, fmt: str, title: str):
    from fastapi.responses import Response

    if fmt == "csv":
        data, mime = csv_bytes(rows), "text/csv; charset=utf-8"
    else:
        data, mime = xlsx_bytes(rows, head, title), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return Response(data, media_type=mime, headers={"Content-Disposition": f'attachment; filename="{filename(title, fmt)}"'})


def page_title(html: str) -> str:
    import html as _html

    m = re.search(r"<title>(.*?)</title>", html, re.S | re.I)
    t = _html.unescape(m.group(1)).strip() if m else ""
    return re.sub(r"\s*[-–|·]\s*Slotta\s*$", "", t) or "tabela"
