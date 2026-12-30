"""O que mudou por SKU no plano do Pool: quem reduziu o saldo fora de bin, quem deu lugar a outro SKU (e a qual), quem
ganhou ou perdeu espaço em bin e quem só mudou de endereço.

Tudo sai do plano pronto (bins de hoje × bins do plano), não das etapas do cálculo: vale para qualquer objetivo e motor, e
bate com o passo a passo. Um SKU pode estar em mais de um grupo.
"Fora de bin" conta também o que está registrado numa bin além do que cabe nela."""
from __future__ import annotations

from dataclasses import dataclass, field

from services.i18n import N_, _, fmt_num

EPS = 1e-6

GROUPS = [  # (chave, título, cor)
    ("loose_down", N_("Reduziram o saldo fora de bin"), "success"),
    ("loose_up", N_("Aumentaram o saldo fora de bin"), "danger"),
    ("loose_same", N_("Continuam com o mesmo saldo fora de bin"), "warning"),
    ("gave", N_("Deram lugar a outro SKU"), "primary"),
    ("grew", N_("Ganharam espaço em bins"), "info"),
    ("shrank", N_("Usam menos espaço em bins"), "secondary"),
    ("moved", N_("Mudaram de endereço sem dar lugar a outro SKU"), "light"),
]


@dataclass
class SkuChange:
    sku: str
    loose_before: float = 0.0
    loose_after: float = 0.0
    bins_before: int = 0
    bins_after: int = 0
    liters_before: float = 0.0
    liters_after: float = 0.0
    addr_before: list = field(default_factory=list)
    addr_after: list = field(default_factory=list)
    gave: dict = field(default_factory=dict)  # SKU que fica com o lugar -> [bins deixadas]
    only_for: list = field(default_factory=list)  # SKUs para os quais ele mudou só para abrir espaço (opção do Pool)
    took: list = field(default_factory=list)  # SKUs que deram lugar a ele
    brought: int = 0  # bins trazidas de outro endereço
    new: int = 0  # bins novas, a providenciar
    groups: list = field(default_factory=list)

    @property
    def bins_text(self) -> str:
        return (f"{fmt_num(self.bins_before)} → {fmt_num(self.bins_after)} bin(s) · "
                f"{fmt_num(round(self.liters_before, 1))} → {fmt_num(round(self.liters_after, 1))} L")

    @property
    def loose_text(self) -> str:
        return f"{fmt_num(round(self.loose_before, 2))} → {fmt_num(round(self.loose_after, 2))} un."

    @property
    def addr_text(self) -> str:
        a, b = ", ".join(self.addr_before) or "—", ", ".join(self.addr_after) or "—"
        return a if a == b else f"{a} → {b}"

    @property
    def gave_text(self) -> str:
        return "; ".join(f"{s} ({', '.join(w)})" if w else s for s, w in self.gave.items())

    @property
    def why_text(self) -> str:
        """De onde veio o espaço, ou por que saiu."""
        out = []
        if self.only_for:
            out.append(_("mudou só para abrir espaço para {v}", v=", ".join(self.only_for)))
        if self.took:
            out.append(_("ocupa o lugar de {v}", v=", ".join(self.took)))
        if self.brought:
            out.append(_("{n} bin(s) trazida(s) de outro endereço", n=self.brought))
        if self.new:
            out.append(_("{n} bin(s) nova(s), a providenciar", n=self.new))
        return "; ".join(out)


def _hosts(r) -> dict:
    """{id da bin do plano: {id: bin de hoje}}: a própria e, na que mudou de forma ou de endereço, as que a formaram."""
    src = {b.id: {b.id: b} for b in r.bins}
    ops = list(r.reshape or [])
    made = {c.id: op for op in ops for c in op["created"]}

    def roots(b, seen=()) -> dict:
        op = made.get(b.id)
        out = {b.id: b}
        if op is not None and b.id not in seen:
            for x in op["removed"]:
                out |= roots(x, (*seen, b.id))
        return out

    for b in r.bins:
        if b.id in made:
            src[b.id] = roots(b)
    return src


def sku_changes(results, locs, types: dict) -> list:
    """[SkuChange] de quem mudou alguma coisa ou tem saldo fora de bin, por SKU."""
    addr = lambda l: locs[l][0] if l in locs else "?"  # noqa: E731
    out: dict[str, SkuChange] = {}
    for r in results:
        if r.unlimited:
            continue
        plans = {p.sku: p for p in r.plans}
        rows: dict[str, SkuChange] = {}
        liters = lambda bs: sum((types[b.type_id].volume_cm3 or 0) for b in bs if b.type_id in types) / 1000.0  # noqa: E731
        for p in r.plans:
            c = rows[p.sku] = SkuChange(p.sku)
            before = {b.id: b for b, q in p.orig_bins if q > EPS}
            after = {b.id: b for b, q in p.allocations if q > EPS} | {b.id: b for _l, b, q in p.stays if q > EPS}
            c.loose_before = max(0.0, sum(p.current.values()) - sum(q for _b, q in p.orig_bins)) + p.over_before
            c.loose_after = p.outside + p.over_after
            c.bins_before, c.bins_after = len(before), len(after)
            c.liters_before, c.liters_after = liters(before.values()), liters(after.values())
            c.addr_before = sorted({addr(l) for l, q in p.current.items() if q > EPS})
            stay = {b.location_id for b in after.values()} | {l for l, _b, q in p.left if q > EPS}
            c.addr_after = sorted({addr(l) for l in stay})
            for op in r.reshape or []:
                if op["kind"] in ("move", "add") and any(b.id in after for b in op["created"]):
                    c.brought += op["kind"] == "move"
                    c.new += op["kind"] == "add"
        # quem estava na bin (ou nas que a formaram) e saiu dá lugar a quem o plano põe nela
        hosts = _hosts(r)
        for b in r.bins:
            for new in b.contents:
                if new not in rows:
                    continue
                for h in hosts[b.id].values():
                    for old in h.orig:
                        if old == new or old not in rows or old in b.contents:
                            continue
                        # só quem saiu dela: o passo a passo tira o SKU desta bin
                        p = plans[old]
                        if not (any(m.src_bin is h for m in p.moves) or any(x is h for _l, x, _q in p.left)):
                            continue
                        w = rows[old].gave.setdefault(new, [])
                        lbl = f"{h.address} · {h.tag}"
                        if lbl not in w:
                            w.append(lbl)
        for p in r.plans:
            for x in p.rescue:
                for s in x["skus"] if x["kind"] == "room" else ():
                    if s in rows and rows[s].addr_before != rows[s].addr_after:
                        rows[s].gave.setdefault(p.sku, [])
                        rows[s].only_for.append(p.sku)
        for sku, c in rows.items():
            for s in c.gave:
                rows[s].took.append(sku)
        # itens fora do foco que perdem a bin (opção "Deixar fora de bin")
        lost: dict[str, float] = {}
        for sku, l, b, q in r.orphans or []:
            if sku in rows:
                continue
            c = out.get(sku) or SkuChange(sku)
            out[sku] = c
            if b is not None:
                lost[sku] = lost.get(sku, 0) + q
            if addr(l) not in c.addr_before:
                c.addr_before.append(addr(l))
                c.addr_after.append(addr(l))
        for sku, q in lost.items():
            out[sku].loose_after += q
        for sku, c in rows.items():
            old = out.get(sku)
            out[sku] = c if old is None else _merge(old, c)
    for c in out.values():
        _classify(c)
    return sorted((c for c in out.values() if c.groups), key=lambda c: c.sku)


def _merge(a: SkuChange, b: SkuChange) -> SkuChange:
    """O mesmo SKU em mais de um pool (armazém ou faixa da planta): uma linha só."""
    for k in ("loose_before", "loose_after", "bins_before", "bins_after", "liters_before", "liters_after", "brought", "new"):
        setattr(a, k, getattr(a, k) + getattr(b, k))
    for k in ("addr_before", "addr_after", "only_for", "took"):
        setattr(a, k, list(dict.fromkeys(getattr(a, k) + getattr(b, k))))
    for s, w in b.gave.items():
        a.gave.setdefault(s, []).extend(w)
    return a


def _classify(c: SkuChange) -> None:
    g = c.groups = []
    d = c.loose_after - c.loose_before
    if d < -EPS:
        g.append("loose_down")
    elif d > EPS:
        g.append("loose_up")
    elif c.loose_after > EPS:
        g.append("loose_same")
    if c.gave:
        g.append("gave")
    # em litros: fracionar ou juntar muda o número de bins sem mudar o espaço
    v = c.liters_after - c.liters_before
    v = v if abs(v) > 0.05 else (c.bins_after - c.bins_before if not (c.liters_after and c.liters_before) else 0)
    if v:
        g.append("grew" if v > 0 else "shrank")
    if not c.gave and c.addr_before != c.addr_after:
        g.append("moved")


def grouped(changes: list) -> list:
    """[(chave, título, cor, [SkuChange])] só com os grupos que têm alguém, o que mais muda primeiro."""
    order = {
        "loose_down": lambda c: c.loose_after - c.loose_before,
        "loose_up": lambda c: c.loose_before - c.loose_after,
        "loose_same": lambda c: -c.loose_after,
        "gave": lambda c: not c.only_for,
        "grew": lambda c: c.liters_before - c.liters_after,
        "shrank": lambda c: c.liters_after - c.liters_before,
        "moved": lambda c: 0,
    }
    out = []
    for key, title, cls in GROUPS:
        rows = sorted((c for c in changes if key in c.groups), key=lambda c: (order[key](c), c.sku))
        if rows:
            out.append((key, _(title), cls, rows))
    return out


def columns() -> list:
    return ["SKU", _("O que mudou"), _("Fora de bin antes"), _("Fora de bin depois"), _("Bins antes"), _("Bins depois"),
            _("Volume de bins antes (L)"), _("Volume de bins depois (L)"), _("Endereço antes"), _("Endereço depois"),
            _("Deu lugar a"), _("Detalhe")]


def table_rows(changes: list) -> list:
    """Uma linha por SKU, para o Excel."""
    names = {k: _(t) for k, t, _c in GROUPS}
    return [[c.sku, "; ".join(names[k] for k in c.groups), round(c.loose_before, 4), round(c.loose_after, 4), c.bins_before,
             c.bins_after, round(c.liters_before, 2), round(c.liters_after, 2), ", ".join(c.addr_before),
             ", ".join(c.addr_after), c.gave_text, c.why_text] for c in changes]
