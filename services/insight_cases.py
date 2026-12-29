"""Raio-X da filial: os casos específicos de cada insight (os endereços, SKUs, níveis e embalagens que ele contou).

Cada tipo de caso é uma tabela: {"cols": [Col], "rows": [[célula]]}. Célula: texto, número (formatado no idioma pela
tela) ou `Link`. As linhas são exatamente os itens contados no texto do insight, do mais grave para o menos.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Optional
from urllib.parse import urlencode

from sqlalchemy import select
from sqlalchemy.orm import Session

from database import fold_text
from services.i18n import _, fmt_num, to_display, unit_label

PREVIEW = 10  # casos mostrados dentro do insight; a lista completa fica na tela dos casos
MAX_IN_CELL = 5  # endereços/SKUs numa célula na tela (a exportação leva todos)

_SEP = re.compile(r"[-./\s|\\]+")


@dataclass(frozen=True)
class Col:
    label: str
    kind: str = "text"  # text | num | pct


@dataclass(frozen=True)
class Link:
    text: str
    href: str


def natural(v: str):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", v or "")]


def _join(parts: list[str], sep: str = ", ") -> str:
    from services.table_export import exporting

    if exporting() or len(parts) <= MAX_IN_CELL:
        return sep.join(parts)
    return sep.join(parts[:MAX_IN_CELL]) + sep + _("e mais {n}", n=len(parts) - MAX_IN_CELL)


class Cases:
    """Monta as tabelas a partir do que o Raio-X já leu (endereços, bins, saldos e produtos)."""

    def __init__(self, locs: dict, prods: dict, types: dict, bins_at: dict, stock: dict, where: dict, units: dict):
        self.locs, self.prods, self.types, self.bins_at = locs, prods, types, bins_at
        self.stock, self.where, self.units = stock, where, units
        self.tables: dict[str, dict] = {}

    # ---- células ----
    def loc(self, lid: int) -> Link:
        return Link(self.locs[lid].address, f"/locations/{lid}/edit")

    def sku(self, pid: int, edit: bool = False) -> Link:
        return Link(self.prods[pid].sku, f"/products/{pid}" + ("/edit" if edit else ""))

    def places(self, pid: int, only: Optional[Iterable[int]] = None) -> str:
        return _join(sorted((self.locs[l].address for l in (self.where[pid] if only is None else only)), key=natural))

    def bins(self, lid: int) -> str:
        return ", ".join(f"{q}× {self.types[t].code}" for t, q in self.bins_at[lid].items() if q and t in self.types)

    def contents(self, lid: int) -> str:
        """O que está guardado, do maior volume para o menor, com as medidas da unidade (onde costuma estar o erro)."""
        def vol(p, q):
            return float(p.height * p.width * p.length) * q if p.height and p.width and p.length else 0.0

        items = [(self.prods[pid], q) for pid, q in self.stock[lid].items() if pid in self.prods]
        items.sort(key=lambda it: (-vol(*it), it[0].sku))
        return _join([_("{sku}: {u} un. ({dims})", sku=p.sku, u=fmt_num(q), dims=self.dims(p)) for p, q in items], "; ")

    @staticmethod
    def dims(p) -> str:
        if not (p.height and p.width and p.length):
            return _("sem medidas")
        return "×".join(fmt_num(round(to_display(v, "cm"), 2)) for v in (p.height, p.width, p.length)) \
            + " " + unit_label("cm")

    # ---- tabelas ----
    def add(self, kind: str, cols: list[Col], rows: list[list]) -> None:
        if rows:
            self.tables[kind] = {"cols": cols, "rows": rows}

    def add_fill(self, kind: str, rows: list[tuple]) -> None:
        """`rows`: (endereço, ocupação %, volume dos SKUs cm³, volume das bins cm³), já em ordem."""
        self.add(kind, [Col(_("Endereço")), Col(_("Ocupação"), "pct"), Col(_("Volume dos SKUs (L)"), "num"),
                        Col(_("Volume das bins (L)"), "num"), Col(_("Bins")), Col(_("O que está guardado"))],
                 [[self.loc(l), round(p, 1), round(uv / 1000.0, 2), round(bv / 1000.0, 2), self.bins(l),
                   self.contents(l)] for l, p, uv, bv in rows])

    def add_loose(self, loose: dict[int, dict[int, float]]) -> None:
        """Saldo fora de bin, um SKU de cada endereço por linha, do maior volume fora para o menor."""
        def litres(pid, q):
            p = self.prods[pid]
            return float(p.height * p.width * p.length) * q / 1000.0 if p.height and p.width and p.length else None

        rows = [(l, pid, q, litres(pid, q)) for l, d in loose.items() for pid, q in d.items()]
        rows.sort(key=lambda r: (-(r[3] or 0.0), natural(self.locs[r[0]].address), self.prods[r[1]].sku))
        self.add("loose", [Col(_("Endereço")), Col("SKU"), Col(_("Fora de bin (un.)"), "num"),
                           Col(_("Saldo no endereço"), "num"), Col(_("Volume fora de bin (L)"), "num"), Col(_("Bins"))],
                 [[self.loc(l), self.sku(pid), q, self.stock[l][pid], "—" if v is None else round(v, 2), self.bins(l)]
                  for l, pid, q, v in rows])

    def add_idle(self, lids: list[int]) -> None:
        rows = sorted(lids, key=lambda l: (-sum(self.bins_at[l].values()), natural(self.locs[l].address)))
        self.add("idle", [Col(_("Endereço")), Col(_("Quantidade de bins"), "num"), Col(_("Bins"))],
                 [[self.loc(l), sum(self.bins_at[l].values()), self.bins(l)] for l in rows])

    def add_no_dims(self, pids: list[int]) -> None:
        def missing(p):
            return ", ".join(t for v, t in ((p.height, _("altura")), (p.width, _("largura")),
                                            (p.length, _("comprimento"))) if not v)

        self.add("no_dims", [Col("SKU"), Col(_("Produto")), Col(_("Medidas que faltam")), Col(_("Saldo"), "num"),
                             Col(_("Endereços"))],
                 [[self.sku(p, edit=True), self.prods[p].name, missing(self.prods[p]), self.units[p], self.places(p)]
                  for p in sorted(pids, key=lambda p: natural(self.prods[p].sku))])

    def add_level(self, kind: str, label: str, rows: list[tuple]) -> None:
        """Saldo × min/max level. `rows`: (produto, limite), já em ordem."""
        self.add(kind, [Col("SKU"), Col(_("Produto")), Col(_("Saldo"), "num"), Col(label, "num"),
                        Col(_("Diferença"), "num"), Col(_("Endereços"))],
                 [[self.sku(p), self.prods[p].name, self.units[p], lim, round(self.units[p] - lim, 4), self.places(p)]
                  for p, lim in rows])

    def add_skus(self, kind: str, pids: Iterable[int], only: Optional[dict] = None) -> None:
        """SKUs com o saldo e onde estão, na ordem recebida. `only` {produto: endereços}: só esses endereços e o saldo
        neles."""
        rows = []
        for p in pids:
            ls = self.where[p] if only is None else only[p]
            rows.append([self.sku(p), self.prods[p].name, round(sum(self.stock[l].get(p, 0.0) for l in ls), 4), len(ls),
                         self.places(p, ls)])
        self.add(kind, [Col("SKU"), Col(_("Produto")), Col(_("Saldo"), "num"), Col(_("Nº de endereços"), "num"),
                        Col(_("Endereços"))], rows)

    def add_levels_over(self, rows: list[tuple]) -> None:
        """`rows`: (nível, uso %, bins no nível), já em ordem."""
        def link(lv):
            q = {"branch_id": lv.branch_id, "warehouse_id": lv.warehouse_id or "none", "aisle": lv.aisle,
                 "bay": lv.bay, "level": lv.level}
            return Link(lv.code, "/levels?" + urlencode(q))

        self.add("levels_over", [Col(_("Nível")), Col(_("Uso da capacidade"), "pct"), Col(_("Bins"))],
                 [[link(lv), round(p, 1), ", ".join(f"{q}× {self.types[t].code}" for t, q in on.items()
                                                    if q and t in self.types)] for lv, p, on in rows])

    def add_climate(self, cf: dict) -> None:
        from services.climate import state_label

        cols = [Col(_("Endereço")), Col("SKU"), Col(_("Produto")), Col(_("Saldo"), "num"), Col(_("Produto exige")),
                Col(_("Local garante")), Col(_("Motivo"))]
        for kind, key in (("climate_bad", "bad"), ("climate_unv", "unv")):
            self.add(kind, cols, [[self.loc(r["loc"]), Link(r["sku"], f"/products/{r['pid']}"), r["name"], r["qty"],
                                   r["req"], r["where"], "; ".join(r["why"])]
                                  for r in sorted(cf[key], key=lambda r: natural(r["address"]))])
        self.add("no_range", [Col(_("Endereço")), Col(_("Situação")), Col(_("Cercas"))],
                 [[self.loc(r["loc"]), state_label(r["state"]), r["fences"]]
                  for r in sorted(cf["no_range"], key=lambda r: natural(r["address"]))])

    def add_packs(self, db: Session, branch_id: int) -> None:
        from models import Product, ProductPackaging
        from models.entities import packaging_branches

        rows = db.execute(select(Product.id, Product.sku, Product.name, ProductPackaging.name)
                          .join(ProductPackaging, ProductPackaging.product_id == Product.id)
                          .join(packaging_branches, packaging_branches.c.packaging_id == ProductPackaging.id)
                          .where(packaging_branches.c.branch_id == branch_id)).all()
        self.add("packs", [Col("SKU"), Col(_("Produto")), Col(_("Embalagem"))],
                 [[Link(sku, f"/products/{pid}/packagings"), name, pack]
                  for pid, sku, name, pack in sorted(rows, key=lambda r: (natural(r[1]), r[3]))])


def cell_text(c: Any) -> str:
    return c.text if isinstance(c, Link) else c if isinstance(c, str) else ""


def search(rows: list[list], q: str) -> list[list]:
    """Linhas em que todas as palavras de `q` aparecem em alguma célula de texto (sem acento nem maiúsculas; os
    separadores do endereço não contam: 'A01' encontra 'A-01')."""
    words = [(w, _SEP.sub("", w)) for w in fold_text(q).split()]
    if not words:
        return rows
    out = []
    for r in rows:
        cells = [fold_text(cell_text(c)) for c in r]
        bare = [_SEP.sub("", c) for c in cells]
        if all(any(w in c for c in cells) or (b and any(b in c for c in bare)) for w, b in words):
            out.append(r)
    return out
