"""Do plano aos passos da execução (services/plan_exec).

O Aplicar roda as mesmas funções de sempre dentro de uma transação que é desfeita: o que elas gravariam (o estado antes e
depois, services/apply_log.capture) e o que escolheram (seleção, "só os completos", quem vai junto) viram a lista de
passos. Assim a execução mostra só o que foi aplicado e termina no mesmo resultado de um Aplicar de uma vez.

Um passo: {"view": o que a tela mostra, "ops": o que ele grava, "after": [nº dos passos que precisam vir antes]}. Textos com
valores ficam como [chave em português, valores], para aparecer no idioma de quem lê. `view["back"]` = a tela do passo
contrário, usada na volta passo a passo.
"""
from __future__ import annotations

from collections import Counter
from decimal import Decimal
from typing import Iterable, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from models import BinType, Product, ShelfLevel, StorageLocation
from services.i18n import N_, _
from services.pool_optimizer import Move

OUT = [N_("fora de bin"), {}]
DIRECT = [N_("direto na estrutura"), {}]
DEC = Decimal("0.0001")


def _qs(v) -> str:
    return format(Decimal(str(v or 0)).quantize(DEC).normalize(), "f")


def _chunks(ids, n=900):
    ids = list(ids)
    for i in range(0, len(ids), n):
        yield ids[i:i + n]


def _step(view: dict, ops: list, after: Iterable[int] = ()) -> dict:
    return {"view": view, "ops": ops, "after": sorted(set(after))}


class _Names:
    """Códigos usados nos textos dos passos."""

    def __init__(self, db: Session, lids: Iterable[int], pids: Iterable[int]):
        self.loc: dict[int, tuple] = {}
        for ch in _chunks(set(lids)):
            for r in db.execute(select(StorageLocation.id, StorageLocation.address, StorageLocation.aisle, StorageLocation.bay,
                                       StorageLocation.warehouse_id).where(StorageLocation.id.in_(ch))):
                self.loc[r.id] = (r.address, r.aisle, r.bay, r.warehouse_id)
        self.prod: dict[int, tuple] = {}
        for ch in _chunks(set(pids)):
            for r in db.execute(select(Product.id, Product.sku, Product.name).where(Product.id.in_(ch))):
                self.prod[r.id] = (r.sku, r.name or "")
        self.type = {t.id: t.code for t in db.scalars(select(BinType))}

    def addr(self, lid) -> str:
        return self.loc[lid][0] if lid in self.loc else ""

    def sku(self, pid) -> str:
        return self.prod[pid][0] if pid in self.prod else str(pid)

    def item(self, pid) -> dict:
        return {"sku": self.sku(pid), "name": self.prod[pid][1] if pid in self.prod else ""}


def _alert(alerts: list, sku: str, kinds: tuple, loc: Optional[int] = None) -> str:
    """Condição de armazenagem que o passo não atende (services/storage_check), como no plano de ação."""
    a = next((a for a in alerts or [] if a.sku == sku and a.kind in kinds and a.loc == loc), None)
    return _("ATENÇÃO: {sku} exige {need} — {why}", sku=sku, need=a.need, why=a.why) if a is not None else ""


# --------------------------------------------------------------------------- #
# Dependências
# --------------------------------------------------------------------------- #
def link(steps: list[dict]) -> None:
    """Preenche `after` de cada passo pelas bins que ele usa: a bin só recebe um SKU depois que os outros saem dela, uma bin
    nova só é usada depois de criada, e uma bin só sai do endereço depois de esvaziada."""
    takers: dict = {}  # lugar -> [(nº, produto)]
    maker: dict[int, int] = {}
    for n, s in enumerate(steps, 1):
        need = set(s["after"])
        for o in s["ops"]:
            if o["t"] == "move":
                (la, ua), (lb, ub) = o["a"], o["b"]
                need |= {maker[u] for u in (ua, ub) if u in maker}
                want = ub if ub is not None else ("D", lb) if o.get("direct") else None
                need |= {k for k, p in takers.get(want, []) if p != o["pid"]} if want is not None else set()
            elif o["t"] == "bins":
                for _lid, uid, *_x in o["rm"]:
                    need |= {k for k, _p in takers.get(uid, [])} | ({maker[uid]} if uid in maker else set())
        for o in s["ops"]:
            if o["t"] == "move":
                for u in ([o["a"][1]] if o["a"][1] is not None else o.get("frees") or []):
                    takers.setdefault(u, []).append((n, o["pid"]))
                if o["a"][0] != o["b"][0]:
                    takers.setdefault(("D", o["a"][0]), []).append((n, o["pid"]))
            elif o["t"] == "bins":
                maker.update({x[1]: n for x in o["add"]})
        s["after"] = sorted(need - {n})


# --------------------------------------------------------------------------- #
# Pool de bins
# --------------------------------------------------------------------------- #
class _Direct(Move):
    """Movimentação de um SKU direto na estrutura, para o sequenciamento: o endereço todo faz o papel da bin."""
    frees: tuple = ()


class _Spot:
    def __init__(self, key):
        self.id = key
        self.orig: dict = {}


def pool_steps(db: Session, trace: dict, ch: dict, staging: str, alerts: Optional[list] = None) -> tuple[list[dict], dict]:
    """(passos, {endereço: [[bin, tipo, nível]]} de hoje) do que o Aplicar do Pool gravaria. `trace` = o de apply_pool e
    `ch` = o que mudou (apply_log.diff)."""
    from services.action_plan import _addr_key, _vacated, sequence_moves
    from services.bin_content_service import physical_bins

    results, going, direct, seqs = trace["results"], trace["going"], trace["direct"], trace["seqs"]
    plans = sorted(going.values(), key=lambda p: p.sku)
    ops = [op for r in results for op in r.reshape or []]
    rehomed = {x.product_id: x for r in results for x in r.rehomed or []}
    lids = {b.location_id for op in ops for b in op["removed"]} | {op["location_id"] for op in ops}
    lids |= {o[2] for o in trace.get("orphans") or []}
    lids |= {l for p in plans for l in [*p.current, *p.planned]}
    lids |= {l for dp in direct for l in [dp.dst, *(l for l, _q in dp.moves)]} | {int(i) for i in ch["locs"]}
    lids |= {l for v in ch["pol"].values() for l in v if l}
    lids.discard(None)
    nm = _Names(db, lids, {p.product_id for p in plans} | {dp.product_id for dp in direct} | {int(p) for p in ch["pol"]}
                | {o[0] for o in trace.get("orphans") or []})
    made = {c.id for op in ops for c in op["created"]}
    uid_at = {}
    for r in results:
        for b in [*r.bins, *(x for op in r.reshape or [] for x in op["removed"])]:
            if b.id not in made and b.location_id is not None:
                uid_at[(b.location_id, b.type_id, seqs[b.id])] = b.id
    now: dict[int, list] = {}
    spare = -1
    for lid, lst in physical_bins(db, lids).items():
        now[lid] = []
        for b in lst:
            uid = uid_at.get((lid, b.type_id, b.seq))
            if uid is None:
                uid, spare = spare, spare - 1
            now[lid].append([uid, b.type_id, b.level])
    known = {x[0] for v in now.values() for x in v} | made
    steps: list[dict] = []

    def move(group, action, tone, pid, q, src, dst, **kw):
        """src/dst = (endereço, bin ou None)."""
        for _l, b in (src, dst):
            if b is not None and b.id not in known:
                raise ValueError(_("O cadastro das bins mudou depois desta otimização: clique em Otimizar para gerar o plano de "
                                   "novo."))
        view = {"group": group, "action": action, "tone": tone, "qty": _qs(q), **nm.item(pid),
                "src": kw.pop("src_name", "") or nm.addr(src[0]), "dst": kw.pop("dst_name", "") or nm.addr(dst[0]),
                "src_tag": src[1].tag if src[1] is not None else "", "dst_tag": dst[1].tag if dst[1] is not None else "",
                "src_bin": kw.pop("src_bin", None) or (OUT if src[1] is None else None),
                "dst_bin": kw.pop("dst_bin", None) or (OUT if dst[1] is None else None), "alert": kw.pop("alert", "")}
        op = {"t": "move", "pid": pid, "q": _qs(q), "a": [src[0], src[1].id if src[1] is not None else None],
              "b": [dst[0], dst[1].id if dst[1] is not None else None], **{k: v for k, v in kw.items() if v}}
        steps.append(_step(view, [op]))

    def reshape(group, lst):
        """Um passo para as operações iguais (mesmo tipo de mudança, no mesmo lugar)."""
        op, k = lst[0], len(lst)
        where = op["address"] + (f" ↳{op['level']}" if op["level"] else "")
        code = lambda t: nm.type.get(t, str(t))  # noqa: E731
        kind, sku = op["kind"], op.get("sku", "")
        split = {"action": N_("Fracionar"), "tone": "change", "dst": where, "lines": [
            [N_("Colocar a divisória: 1× {parent} vira {k}× {child}"), {"parent": code(op["parent"]), "k": op.get("k"), "child": code(op["child"])}]]}
        join = {"action": N_("Juntar"), "tone": "change", "dst": where, "lines": [
            [N_("Tirar a divisória: {k}× {child} (vazios) voltam a ser 1× {parent}"), {"parent": code(op["parent"]), "k": op.get("k"), "child": code(op["child"])}]]}
        if kind == "split":
            view, back = split, join
        elif kind == "join":
            view, back = join, split
        elif kind == "move":
            froms = Counter(nm.addr(b.location_id) for o in lst for b in o["removed"])
            src, t = ", ".join(froms), code(op["removed"][0].type_id)
            view = {"action": N_("Trazer bin"), "tone": "move", "src": src, "dst": where, "lines": [
                [N_("Levar {k}× {type} vazia(s) para {dst}, ao lado das bins de {sku}"), {"k": k, "type": t, "dst": where, "sku": sku}]]}
            back = {"action": N_("Devolver bin"), "tone": "move", "src": where, "dst": src, "lines": [
                [N_("Levar {k}× {type} vazia(s) de volta para {dst}"), {"k": n, "type": t, "dst": a}] for a, n in froms.items()]}
        else:
            t = code(op["created"][0].type_id)
            view = {"action": N_("Acrescentar bin"), "tone": "add", "dst": where, "lines": [
                [N_("Colocar {k}× {type} nova(s) ao lado das bins de {sku}"), {"k": k, "type": t, "sku": sku}]]}
            back = {"action": N_("Retirar bin"), "tone": "remove", "dst": where, "lines": [
                [N_("Retirar {k}× {type}"), {"k": k, "type": t}]]}
        o = {"t": "bins", "rm": [[b.location_id, b.id, b.type_id, b.level or ""] for x in lst for b in x["removed"]],
             "add": [[x["location_id"], c.id, c.type_id, x["level"] or ""] for x in lst for c in x["created"]]}
        steps.append(_step({"group": group, **view, "back": back}, [o]))

    prep = [N_("Preparar"), {}]
    for op in [o for o in ops if o["kind"] == "split"]:  # a divisória antes de guardar nos compartimentos
        reshape(prep, [op])
    for pid, _sku, l, b, q in trace.get("orphans") or []:
        move([N_("Liberar bins (itens órfãos)"), {}], N_("Retirar"), "remove", pid, q, (l, b), (l, None))
    for p in plans:  # o que fica fora de bin sai antes, para liberar a bin de hoje
        for l, b, q in sorted(p.left, key=lambda x: (_addr_key(nm.addr(x[0])), x[1].id if x[1] is not None else 0)):
            if b is not None and b.id not in p.held:
                move([N_("Acima da quantidade considerada") if p.excess else N_("Sem bin"), {}], N_("Deixar fora de bin"), "remove",
                     p.product_id, q, (l, b), (l, None), alert=_alert(alerts, p.sku, ("staging",), l) or _alert(alerts, p.sku, ("short",)))
    extra: dict[tuple, list] = {}
    for op in [o for o in ops if o["kind"] in ("move", "add") and not _vacated(o)]:
        extra.setdefault((op["kind"], op["address"], op["level"] or "", op["child"], op.get("sku", "")), []).append(op)
    for (_k, _a, *_x), lst in sorted(extra.items(), key=lambda kv: (kv[0][0] != "move", _addr_key(kv[0][1]), kv[0][2:])):
        reshape(prep, lst)

    # as movimentações na ordem em que cada destino fica livre, com os SKUs direto na estrutura
    used = {b.id for p in plans for b, _q in p.allocations + p.orig_bins}
    early = [op for op in ops if op["kind"] == "join" and any(c.id in used for c in op["created"])] + [op for op in ops if _vacated(op)]
    moves = [mv for p in plans for mv in p.moves + p.stores]
    hold: dict[tuple, list] = {}  # (SKU, endereço) -> bins de hoje em que ele está
    for r in results:
        for b in r.bins:
            for sku, q in b.orig.items():
                hold.setdefault((sku, b.location_id), []).append((b, q))
    for dp in direct:
        for l, q in dp.moves:
            at = hold.get((dp.sku, l), [])
            b0 = at[0][0] if len(at) == 1 and at[0][1] >= q - 1e-6 else None
            mv = _Direct(dp.sku, dp.product_id, q, l, b0, dp.dst, _Spot(("D", dp.dst)))
            mv.frees = tuple(b.id for b, _q in at)
            moves.append(mv)
    seq = sequence_moves(moves, nm.addr, staging, early)
    waiting_back: dict[int, int] = {}  # movimentação que foi para a espera -> nº do passo de ida
    for it in seq:
        group = [N_("Onda {wave}"), {"wave": it["wave"]}]
        if it["leg"] == "join":
            reshape(group, [it["join"]])
            continue
        mv = it["move"]
        dr = isinstance(mv, _Direct)
        kw = {"frees": list(mv.frees) if dr and mv.src_bin is None else None}
        if it["leg"] == "to_staging":
            move(group, N_("Para a espera"), "remove", mv.product_id, mv.qty, (mv.src_loc, mv.src_bin), (mv.src_loc, None),
                 dst_name=staging, dst_bin=["", {}], alert=_alert(alerts, mv.sku, ("transit",)), **kw)
            waiting_back[id(mv)] = len(steps)
            continue
        back = it["leg"] == "from_staging"
        same = mv.src_loc == mv.dst_loc and not back
        action = (N_("Da espera") if back else N_("Guardar") if same and mv.src_bin is None else N_("Trocar de bin") if same
                  else N_("Mover"))
        move(group, action, "move", mv.product_id, mv.qty, (mv.src_loc, None if back else mv.src_bin),
             (mv.dst_loc, None if dr else mv.dst_bin), src_name=staging if back else "", src_bin=["", {}] if back else None,
             dst_bin=DIRECT if dr else None, direct=dr, alert=_alert(alerts, mv.sku, ("move", "stay"), mv.dst_loc),
             **({} if back else kw))
        if back:
            go = waiting_back[id(mv)]
            steps[-1]["after"], steps[-1]["view"]["pair"], steps[go - 1]["view"]["pair"] = [go], go, len(steps)
    for op in [o for o in ops if o["kind"] == "join" and not any(o is e for e in early)]:
        reshape([N_("Finalizar"), {}], [op])

    # endereço padrão dos itens sem saldo
    walks = {o["pid"] for s in steps for o in s["ops"] if o["t"] == "move" and o["a"][0] != o["b"][0]}
    for pid_s, (old, new) in sorted(ch["pol"].items(), key=lambda kv: nm.sku(int(kv[0]))):
        pid = int(pid_s)
        if pid in walks:
            continue
        rh = rehomed.get(pid)
        waits = set(rh.waits) if rh is not None else set()
        after = [n for n, s in enumerate(steps, 1) for o in s["ops"]
                 if o["t"] == "move" and o["a"][0] == new and nm.sku(o["pid"]) in waits]
        text = [N_("Item sem saldo: muda só o endereço padrão no cadastro (nenhuma unidade a mover)"), {}]
        view = {"group": [N_("Realocar itens sem saldo"), {}], "action": N_("Realocar"), "tone": "change", **nm.item(pid),
                "src": nm.addr(old), "dst": nm.addr(new), "lines": [text], "alert": _alert(alerts, nm.sku(pid), ("default",), new)}
        view["back"] = {**view, "src": view["dst"], "dst": view["src"], "alert": ""}
        steps.append(_step(view, [{"t": "pol", "pid": pid, "from": old, "to": new}], after))
    link(steps)
    seen = {x for s in steps for o in s["ops"] for x in
            ([o["a"][0], o["b"][0]] if o["t"] == "move" else [y[0] for y in [*o["rm"], *o["add"]]] if o["t"] == "bins" else [])}
    return steps, {str(l): now.get(l, []) for l in seen}


# --------------------------------------------------------------------------- #
# Por endereço
# --------------------------------------------------------------------------- #
def _phys(rows: list, contents: list, lv_code: dict) -> list:
    """[[tipo, nível, {produto: qtd}]] de um endereço num estado de apply_log.capture, na numeração do cadastro."""
    from services.layout_service import natural_key

    inside: dict[tuple, dict] = {}
    for t, seq, pid, q, _pr in contents:
        inside.setdefault((t, seq), {})[str(pid)] = q
    out, seq = [], {}
    for t, n, sl in sorted(rows, key=lambda r: (r[0], r[2] is not None, natural_key(lv_code.get(r[2], "")) if r[2] else (0,))):
        for _x in range(n):
            seq[t] = seq.get(t, 0) + 1
            out.append([t, lv_code.get(sl, "") if sl else "", inside.get((t, seq[t]), {})])
    return out


def _match(a: list, b: list) -> tuple[list, list]:
    """Índices de `a` e de `b` sem par igual (tipo, nível e conteúdo)."""
    left = {i: x for i, x in enumerate(b)}
    ra = []
    for i, x in enumerate(a):
        j = next((j for j, y in left.items() if y == x), None)
        if j is None:
            ra.append(i)
        else:
            left.pop(j)
    return ra, list(left)


def _tag(bins: list, i: int, nm: _Names) -> str:
    t, lv, _x = bins[i]
    return f"{nm.type.get(t, t)} #{sum(1 for b in bins[:i + 1] if b[0] == t)}" + (f" ↳{lv}" if lv else "")


def _items(d: dict, nm: _Names) -> str:
    from services.plan_exec import _n

    return " + ".join(f"{_n(q)} un. {nm.sku(int(p))}" for p, q in sorted(d.items(), key=lambda kv: nm.sku(int(kv[0]))))


def set_lines(a: list, b: list, stock: dict, nm: _Names, families: Optional[dict] = None) -> list:
    """O que fazer num endereço para ir das bins e do conteúdo `a` para `b`."""
    out = []
    ra, rb = _match(a, b)
    ca, cb = Counter((t, lv) for t, lv, _x in a), Counter((t, lv) for t, lv, _x in b)
    where = lambda lv: f" ↳{lv}" if lv else ""  # noqa: E731
    out += [[N_("Esvaziar {tag}: tirar {v}"), {"tag": _tag(a, i, nm), "v": _items(a[i][2], nm)}] for i in ra if a[i][2]]
    out += [[N_("Retirar {k}× {type}"), {"k": n, "type": nm.type.get(t, str(t)) + where(lv)}]
            for (t, lv), n in sorted((ca - cb).items())]
    out += [[N_("Colocar {k}× {type}"), {"k": n, "type": nm.type.get(t, str(t)) + where(lv)}]
            for (t, lv), n in sorted((cb - ca).items())]
    out += [[N_("Guardar em {tag}: {v}"), {"tag": _tag(b, j, nm), "v": _items(b[j][2], nm)}] for j in rb if b[j][2]]
    loose = {p: Decimal(q) - sum((Decimal(x[2].get(p, "0")) for x in b), Decimal(0)) for p, q in stock.items()}
    loose = {p: _qs(q) for p, q in loose.items() if q > 0}
    if loose:
        out.append([N_("Fica fora de bin, no próprio endereço: {v}"), {"v": _items(loose, nm)}])
    return out


def address_steps(db: Session, before: dict, after: dict, ch: dict, lv_keys: dict, limited: bool) -> list[dict]:
    """Um passo por endereço que muda. Com bins existentes (`limited`), os endereços que cedem as bins vêm antes dos que
    as recebem; numa troca circular, um deles é feito em duas vezes (retirar as bins e, depois, colocar as novas).
    `lv_keys` = {id do nível: (armazém, corredor, estante, nível)} lidos antes de desfazer a simulação."""
    from services.action_plan import _addr_key
    from services.optimization_service import load_splits

    code = {i: k[3] for i, k in lv_keys.items()}
    pids = {r[0] for c in ch["locs"].values() for r in c["before"]["si"]}
    nm = _Names(db, [int(i) for i in ch["locs"]], pids)
    todo = []
    for lid_s, c in ch["locs"].items():
        a, b = (_phys(c[k]["lb"], c[k]["bc"], code) for k in ("before", "after"))
        stock = {str(p): q for p, q in c["before"]["si"] if Decimal(q) > 0}
        todo.append({"loc": int(lid_s), "a": a, "b": b, "stock": stock})
    todo.sort(key=lambda x: _addr_key(nm.addr(x["loc"])))
    todo = [x for x in todo if x["a"] != x["b"]]
    steps: list[dict] = []

    def add(x, a, b, action, after_):
        lines = set_lines(a, b, x["stock"], nm)
        view = {"group": [N_("Corredor {aisle}"), {"aisle": nm.loc[x["loc"]][1]}], "action": action, "tone": "change",
                "dst": nm.addr(x["loc"]), "lines": lines}
        view["back"] = {**view, "lines": set_lines(b, a, x["stock"], nm)}
        steps.append(_step(view, [{"t": "set", "loc": x["loc"], "from": a, "to": b, "stock": x["stock"]}], after_))
        x["n"] = len(steps)
        return len(steps)
    fam = load_splits(db) if limited else {}
    kids: dict[int, list] = {}
    for t, (p, k) in fam.items():
        kids.setdefault(p, []).append((t, k))
    pool: dict[int, list] = {}  # tipo -> [nº do passo que a liberou] das bins soltas

    def take(need: Counter, dry: bool):
        """Tira as bins de `need` das que já foram liberadas (fracionando ou juntando, se preciso): os passos de origem ou None."""
        av = {t: list(v) for t, v in pool.items()}
        src: set[int] = set()
        for t, n in need.items():
            for _i in range(n):
                if av.get(t):
                    src.add(av[t].pop(0))
                    continue
                par, k = fam.get(t, (None, 0))
                if par is not None and av.get(par):  # fraciona uma bin pai
                    s = av[par].pop(0)
                    av.setdefault(t, []).extend([s] * (k - 1))
                    src.add(s)
                    continue
                kid = next(((c, k) for c, k in kids.get(t, []) if len(av.get(c, [])) >= k), None)
                if kid is None:
                    return None
                src |= {av[kid[0]].pop(0) for _j in range(kid[1])}  # junta os compartimentos
        if not dry:
            pool.clear()
            pool.update(av)
        return src
    types = lambda bins: Counter(b[0] for b in bins)  # noqa: E731
    act = lambda x: N_("Liberar") if not x["b"] else N_("Trocar bins") if types(x["a"]) != types(x["b"]) else N_("Rearrumar bins")  # noqa: E731
    if not limited:
        for x in todo:
            add(x, x["a"], x["b"], act(x), [])
        return steps
    left = list(todo)
    while left:
        x = next((x for x in left if take(types(x["b"]) - types(x["a"]), True) is not None), None)
        if x is not None:
            src = take(types(x["b"]) - types(x["a"]), False)
            n = add(x, x["a"], x["b"], act(x), sorted(src | x.get("pre", set())))
            for t, k in (types(x["a"]) - types(x["b"])).items():
                pool.setdefault(t, []).extend([n] * k)
            left.remove(x)
            continue
        # ciclo: um endereço cede as bins dele antes de receber as novas
        y = next((x for x in left if types(x["a"]) - types(x["b"])), None)
        if y is None:  # bins que não vêm de nenhum endereço da lista
            for x in left:
                add(x, x["a"], x["b"], act(x), sorted(x.get("pre", set())))
            break
        gone = types(y["a"]) - types(y["b"])
        keep, go = [], Counter(gone)
        for b in sorted(y["a"], key=lambda b: bool(b[2])):  # saem primeiro as vazias
            if go[b[0]] > 0:
                go[b[0]] -= 1
            else:
                keep.append(b)
        keep = [b for b in y["a"] if any(b is k for k in keep)]
        n = add(y, y["a"], keep, N_("Retirar bins"), [])
        for t, k in gone.items():
            pool.setdefault(t, []).extend([n] * k)
        y["a"], y["pre"] = keep, {n}
    return steps


def level_steps(steps: list[dict], ch: dict, lv_keys: dict, after: dict, nm_loc: dict) -> None:
    """Vãos que o Aplicar sobe para a bin caber: entram no 1º passo que põe bins naquele nível, antes delas. `nm_loc` = {endereço:
    (armazém, corredor, estante, nível)}."""
    from services.plan_exec import _n

    up = {lv_keys[int(i)]: v for i, v in ch["lv"].items() if int(i) in lv_keys}
    up.update({lv_keys[int(i)]: (None, after["lv"][i]) for i in ch["lv_new"] if after["lv"].get(i) is not None and int(i) in lv_keys})
    for key, (old, new) in sorted(up.items(), key=lambda kv: str(kv[0])):
        where = "-".join(x for x in key[1:] if x)
        text = lambda a, b: [N_("Mudar o vão do nível {lv} de {a} para {b} cm"), {"lv": where, "a": _n(a) if a is not None else "—", "b": _n(b) if b is not None else "—"}]  # noqa: E731
        op = {"t": "lv", "key": list(key), "from": old, "to": new}

        def lands(s) -> bool:
            for o in s["ops"]:
                if o["t"] == "set" and o["loc"] in nm_loc:
                    own = nm_loc[o["loc"]]
                    if own[:3] == key[:3] and any((b[1] or own[3]) == key[3] for b in o["to"]):  # noqa: B023
                        return True
            return False
        s = next((s for s in steps if lands(s)), None)
        if s is None:
            view = {"group": [N_("Preparar"), {}], "action": N_("Ajustar vão"), "tone": "change", "dst": where, "lines": [text(old, new)]}
            steps.append(_step({**view, "back": {**view, "lines": [text(new, old)]}}, [op]))
        else:
            s["ops"].insert(0, op)
            s["view"]["lines"].insert(0, text(old, new))
            s["view"]["back"]["lines"].append(text(new, old))


# --------------------------------------------------------------------------- #
# Recomposição e planta
# --------------------------------------------------------------------------- #
def piece_links(order: list[tuple]) -> tuple[dict, dict]:
    """De quais estantes vêm as peças de cada uma. `order` = [(estante, {peça: a mais (+) ou a menos (-)})] na ordem dos
    passos. Retorna ({estante: as anteriores que liberam o que ela usa}, {estante: as seguintes que liberam o que ainda
    falta}). O que a lista toda usa a mais do que libera vem de fora dela (comprado), e não espera ninguém."""
    total: dict = {}
    for _k, ps in order:
        for p, d in ps.items():
            total[p] = total.get(p, 0.0) + d
    lots: dict = {p: [[None, d]] for p, d in total.items() if d > 1e-6}
    need: dict = {}
    short: dict = {}
    for i, (k, ps) in enumerate(order):
        need[k] = set()
        for p, d in ps.items():
            for lot in lots.get(p, []) if d > 0 else ():
                take = min(d, lot[1])
                if take > 1e-6:
                    lot[1], d = lot[1] - take, d - take
                    need[k] |= {lot[0]} - {None}
            if d > 1e-6:
                short.setdefault(k, []).extend(x for x, later in order[i + 1:] if later.get(p, 0) < -1e-6)
        for p, d in ps.items():
            if d < -1e-6:
                lots.setdefault(p, []).append([k, -d])
    return need, short


def recompose_steps(db: Session, branch_id: int, wid: Optional[int], changes: list[dict], after_bay: Optional[dict] = None,
                    pieces: Optional[dict] = None, first: int = 0) -> list[dict]:
    """Um passo por estante a recompor. As que liberam peças vêm antes das que recebem, e estas esperam por elas. `after_bay` =
    {(corredor, estante): nº do passo que a muda de lugar}; `first` = nº de passos da lista antes destes."""
    from services.layout_service import natural_key
    from services.plan_exec import _n, bay_shape
    from services.recompose import _snapshot_bay

    act = {"respace": N_("Reespaçar os níveis"), "swap": N_("Trocar a estrutura")}
    order = sorted(changes, key=lambda c: (natural_key(c["aisle"]), natural_key(c["bay"])))
    have: dict = {}  # peças à mão: as de fora da lista (compradas) e as que cada estante libera
    for c in changes:
        for p, d in (c.get("pieces") or {}).items():
            have[p] = have.get(p, 0) + d
    have = {p: max(0.0, d) for p, d in have.items()}
    queue, out = [], []
    while order:
        ok = lambda c: all(d <= 1e-6 or have.get(p, 0) + 1e-6 >= d for p, d in (c.get("pieces") or {}).items())  # noqa: E731
        c = next((c for c in order if ok(c)), None) or min(order, key=lambda c: sum(d for d in (c.get("pieces") or {}).values() if d > 0))
        order.remove(c)
        for p, d in (c.get("pieces") or {}).items():
            have[p] = have.get(p, 0) - d
        queue.append(c)
    need, short = piece_links([(i, c.get("pieces") or {}) for i, c in enumerate(queue)])
    at: dict[int, int] = {}
    for i, c in enumerate(queue):
        bay = f"{c['aisle']}-{c['bay']}"
        ring = ", ".join(dict.fromkeys(f"{queue[x]['aisle']}-{queue[x]['bay']}" for x in short.get(i, [])))
        empty = [N_("Esvaziar a estante e, no fim, recarregar cada bin no mesmo nível"), {}]
        vao = lambda v: " / ".join(_n(x) for x in v)  # noqa: E731

        def lines(f, t, a, b, sign, c=c, ring=ring):
            rows = [empty]
            if f != t:
                rows.append([N_("Estrutura: {a} → {b}"), {"a": f, "b": t}])
            rows.append([N_("Níveis: {a} → {b}"), {"a": len(a), "b": len(b)}])
            rows.append([N_("Vãos, de baixo para cima (cm): {v}"), {"v": vao(b)}])
            for p, d in (c.get("pieces") or {}).items():
                name = (pieces or {}).get(p)
                if name and d * sign:
                    rows.append([N_("Peças a mais: {n}× {p}") if d * sign > 0 else N_("Peças que sobram: {n}× {p}"), {"n": _n(round(abs(d), 2)), "p": name}])
            if ring:  # uma usa peças da outra: nenhuma ordem serve
                rows.append([N_("Usa peças que só saem de {v}: desmonte antes de montar"), {"v": ring}])
            return rows
        view = {"group": [N_("Corredor {aisle}"), {"aisle": c["aisle"]}], "action": act.get(c["kind"], N_("Recompor estante")), "tone": "change",
                "dst": bay, "lines": lines(c["from_code"], c["to_code"], c["vaos_from"], c["vaos_to"], 1)}
        view["back"] = {**view, "lines": lines(c["to_code"], c["from_code"], c["vaos_to"], c["vaos_from"], -1)}
        n = (after_bay or {}).get((c["aisle"], c["bay"]))
        out.append(_step(view, [{"t": "recomp", "bay": [c["aisle"], c["bay"]], "change": c,
                                 "shape": bay_shape(_snapshot_bay(db, branch_id, wid, c["aisle"], c["bay"]))}],
                         [*([n] if n else []), *(at[x] for x in need[i])]))
        at[i] = first + len(out)
    return out


def _scc(nodes: list, deps: dict) -> list[list]:
    """Componentes fortemente conexos na ordem das dependências (quem precisa vir antes, antes)."""
    index, low, stack, on, out = {}, {}, [], set(), []
    for root in nodes:
        if root in index:
            continue
        work = [(root, iter(deps.get(root, ())))]
        index[root] = low[root] = len(index)
        stack.append(root)
        on.add(root)
        while work:
            v, it = work[-1]
            w = next(it, None)
            if w is None:
                work.pop()
                if work:
                    low[work[-1][0]] = min(low[work[-1][0]], low[v])
                if low[v] == index[v]:
                    comp = []
                    while True:
                        x = stack.pop()
                        on.discard(x)
                        comp.append(x)
                        if x == v:
                            break
                    out.append(comp)
            elif w not in index:
                index[w] = low[w] = len(index)
                stack.append(w)
                on.add(w)
                work.append((w, iter(deps.get(w, ()))))
            elif w in on:
                low[v] = min(low[v], index[w])
    return out


def layout_steps(db: Session, branch_id: int, wid: Optional[int], new: dict) -> tuple[list[dict], dict, dict]:
    """Um passo por estante que muda de lugar na planta `new`: (passos, {"from", "to", "groups"} para plan_exec, {estante: nº}).
    A estante só vai para onde está outra depois que essa sai; a planta do sistema muda quando o corredor termina."""
    from services.branch_layout import build, clean, get_layout, scope_bays
    from services.layout_service import natural_key

    old = clean({k: v for k, v in (get_layout(db, branch_id, wid).data or {}).items() if k != "_prev"})
    new = clean(new)
    bays = scope_bays(db, branch_id, wid)
    place = lambda g: {(p.bay.aisle, p.bay.bay): (p.x, p.y, p.w, p.d) for p in g.placed.values()}  # noqa: E731
    a, b = place(build(old, bays)), place(build(new, bays))
    r4 = lambda t: tuple(round(v) for v in t)  # noqa: E731
    moved = [k for k in {**a, **b} if (r4(a[k]) if k in a else None) != (r4(b[k]) if k in b else None)]
    moved.sort(key=lambda k: (natural_key(k[0]), natural_key(k[1])))

    def hits(p, q) -> bool:  # sobreposição de verdade (mais de 1 cm nos dois lados)
        return min(p[0] + p[2], q[0] + q[2]) - max(p[0], q[0]) > 1 and min(p[1] + p[3], q[1] + q[3]) - max(p[1], q[1]) > 1
    deps = {k: [o for o in moved if o != k and k in b and o in a and hits(b[k], a[o])] for k in moved}
    aisles = sorted({k[0] for k in moved}, key=natural_key)
    group = {x: i for i, x in enumerate(aisles)}
    steps: list[dict] = []
    at: dict = {}
    m = lambda v: f"{v / 100:.2f}".rstrip("0").rstrip(".").replace(".", ",")  # noqa: E731
    for comp in _scc(moved, deps):
        comp.sort(key=lambda k: (natural_key(k[0]), natural_key(k[1])))
        for k in comp:
            name = f"{k[0]}-{k[1]}"
            full = [N_("Esvaziar, mudar a estante de lugar e recarregar (as bins e os SKUs vão com ela)"), {}]
            pos = lambda p, d: [[N_("Posição nova na planta: X {x} m, Y {y} m"), {"x": m(p[0]), "y": m(p[1])}]] if p else [  # noqa: E731
                [N_("A estante sai da planta: não cabe na disposição nova"), {}]]
            ring = [[N_("Troca de lugar com {v}: desmonte antes de montar"), {"v": ", ".join(f"{x[0]}-{x[1]}" for x in comp if x != k)}]] if len(comp) > 1 else []
            view = {"group": [N_("Corredor {aisle}"), {"aisle": k[0]}], "action": N_("Mudar estante de lugar"), "tone": "move", "dst": name,
                    "lines": [full, *pos(b.get(k), 1), *ring]}
            view["back"] = {**view, "lines": [full, *pos(a.get(k), 0), *ring]}
            after = [at[o] for o in deps[k] if o in at and o not in comp]
            steps.append(_step(view, [{"t": "bay", "bay": list(k), "group": group[k[0]]}], after))
            at[k] = len(steps)
    if not steps and old != new:  # só passagens, portas e outros elementos do desenho
        view = {"group": [N_("Planta"), {}], "action": N_("Atualizar a planta"), "tone": "change", "dst": _("Planta"),
                "lines": [[N_("Nenhuma estante muda de lugar: só o desenho da planta"), {}]]}
        steps.append(_step({**view, "back": view}, [{"t": "bay", "bay": None, "group": 0}]))
        aisles = [""]
    return steps, {"from": old, "to": new, "groups": [[x] for x in aisles]}, at


# --------------------------------------------------------------------------- #
# Volta
# --------------------------------------------------------------------------- #
BACK = {"Mover": "Mover", "Trocar de bin": "Trocar de bin", "Guardar": "Retirar", "Retirar": "Guardar", "Deixar fora de bin": "Guardar",
        "Para a espera": "Da espera", "Da espera": "Para a espera"}


def reverse_steps(made: list, regroup: dict) -> list[dict]:
    """Os passos feitos (PlanStep, do último para o 1º) ao contrário. Quem dependia de um passo volta antes dele."""
    pos = {st.n: i for i, st in enumerate(made, 1)}
    out = []
    for st in made:
        v, ch, ops = st.view, st.changes or {}, []
        for o in reversed(ch.get("ops") or st.ops):
            t = o["t"]
            if t == "move":
                if o.get("rest") and o["a"][1] is not None:  # o que saiu da bin sem ser encontrado volta a constar nela
                    ops.append({"t": "move", "pid": o["pid"], "q": o["rest"], "a": [o["a"][0], None], "b": o["a"]})
                ops.append({"t": "move", "pid": o["pid"], "q": o["q"], "a": o["b"], "b": o["a"]})
            elif t == "bins":
                ops.append({"t": "bins", "rm": o["add"], "add": o["rm"]})
            elif t == "set":
                ops.append({**o, "from": o["to"], "to": o["from"]})
            elif t in ("pol", "lv"):
                ops.append({**o, "from": o["to"], "to": o["from"]})
            elif t in ("recomp", "unrecomp"):
                r = ch["recomp"]
                ops.append({"t": "unrecomp", "bay": o["bay"], "data": {"before": r["before"], "created": r["created"]}, "shape": r["shape"],
                            "was": r.get("was")})
            elif t == "bay":
                if o["group"] in regroup:
                    ops.append({**o, "group": regroup[o["group"]]})
        if not ops:
            continue
        mv = [o for o in ops if o["t"] == "move"]
        if mv:
            w = {**v, "action": BACK.get(v["action"], v["action"]), "src": v["dst"], "dst": v["src"], "src_tag": v.get("dst_tag"),
                 "dst_tag": v.get("src_tag"), "src_bin": v.get("dst_bin"), "dst_bin": v.get("src_bin"), "qty": mv[-1]["q"], "alert": ""}
            w["pair"] = pos.get(v.get("pair"))
        else:
            w = {**v["back"], "group": v["back"].get("group") or v.get("group"),
                 "back": {k: x for k, x in v.items() if k != "back"}}
        out.append(_step(w, ops, [pos[k.n] for k in made if st.n in (k.after or []) and k.n in pos]))
        out[-1]["_n"] = pos[st.n]
    new = {s.pop("_n"): i for i, s in enumerate(out, 1)}  # sem os passos que não têm o que voltar
    for s in out:
        s["after"] = sorted(new[k] for k in s["after"] if k in new)
        if s["view"].get("pair"):
            s["view"]["pair"] = new.get(s["view"]["pair"])
    return out


# --------------------------------------------------------------------------- #
# Aplicar = criar a execução
# --------------------------------------------------------------------------- #
def _level_keys(db: Session, branch_id: int) -> dict:
    return {i: (w, a, b, lv) for i, w, a, b, lv in db.execute(
        select(ShelfLevel.id, ShelfLevel.warehouse_id, ShelfLevel.aisle, ShelfLevel.bay, ShelfLevel.level)
        .where(ShelfLevel.branch_id == branch_id))}


def _simulate(db: Session, branch_id: int, scope: list, fn):
    """Roda `fn` e desfaz tudo: (retorno, antes, depois, mudanças, indicadores de antes, níveis)."""
    from services.apply_log import capture, diff, measure

    before = capture(db, branch_id)
    measured = measure(db, before, scope)
    try:
        out = fn()
        db.flush()
        after = capture(db, branch_id)
        keys = _level_keys(db, branch_id)
    finally:
        db.rollback()
    return out, before, after, diff(before, after), measured, keys


def _touches(steps: list[dict]) -> set:
    from services.plan_exec import _lids

    return {f"L{i}" for s in steps for i in _lids(s["ops"])}


def _fit_prm(prm) -> dict:
    """Os parâmetros da rodada que definem quanto cabe numa bin: cada passo confere a capacidade com eles."""
    return {"mix": bool(prm.mix_skus), "use_geometry": prm.use_geometry, "rotation": prm.rotation,
            "enforce_weight": prm.enforce_weight, "unitization": prm.unitization}


def start_pool(db: Session, branch_id: int, location_ids: list, prm, basis: str, only, focus, results: list, complete: bool = False,
               run_id: Optional[int] = None, staging: str = "", alerts: Optional[list] = None, title: str = ""):
    """Aplicar do Pool: (execução ou None se não há nada a fazer, o retorno de apply_pool)."""
    from services.plan_exec import create
    from services.pool_service import apply_pool

    trace: dict = {}
    try:
        out, _b, after, ch, measured, _k = _simulate(db, branch_id, location_ids, lambda: apply_pool(
            db, location_ids, prm, basis, only, focus, results=results, complete_only=complete, commit=False, trace=trace))
    finally:  # o Aplicar renumera as bins do resultado: volta aos números de hoje (a rodada pode ser aplicada de novo)
        for b in (b for r in results for b in [*r.bins, *(x for op in r.reshape or [] for x in op["removed"])]):
            b.seq = trace.get("seqs", {}).get(b.id, b.seq)
    steps, bins = pool_steps(db, trace, ch, staging or _("ÁREA DE ESPERA"), alerts)
    if not steps:
        return None, out
    gone = {str(o["pid"]) for s in steps for o in s["ops"] if o["t"] == "move" and o["a"][0] != o["b"][0]}
    pol = {p: d for p, d in after["pol"].items() if p in gone and d is not None}
    data = {"scope": list(location_ids), "measured": measured, "pol": pol, "staging": staging,
            "pool": _fit_prm(prm)}
    return create(db, "pool", branch_id, steps, _touches(steps), bins, data, run_id=run_id, title=title), out


def start_address(db: Session, branch_id: int, location_ids: list, prm, only, donors, results, run_id: Optional[int] = None,
                  title: str = ""):
    """Aplicar da otimização por endereço: (execução ou None, nº de endereços)."""
    from services.optimization_service import apply
    from services.plan_exec import create

    scope = sorted(set(location_ids) | set(donors or []))
    n, before, after, ch, measured, keys = _simulate(db, branch_id, scope, lambda: apply(
        db, location_ids, prm, only, donors, results=results, commit=False))
    steps = address_steps(db, before, after, ch, keys, prm.limit_inventory)
    own = {r.id: (r.warehouse_id, r.aisle, r.bay, r.level) for r in db.execute(
        select(StorageLocation.id, StorageLocation.warehouse_id, StorageLocation.aisle, StorageLocation.bay, StorageLocation.level)
        .where(StorageLocation.branch_id == branch_id))} if ch["lv"] or ch["lv_new"] else {}
    level_steps(steps, ch, keys, after, own)
    if not steps:
        return None, n
    data = {"scope": scope, "measured": measured, "pool": _fit_prm(prm)}
    return create(db, "address", branch_id, steps, _touches(steps), {}, data, run_id=run_id, title=title), n


def start_shelves(db: Session, kind: str, branch_id: int, wid: Optional[int], changes: list[dict], new_layout: Optional[dict] = None,
                  pieces: Optional[list] = None, title: str = ""):
    """Recomposição, rearranjo da planta ou os dois: a execução, ou None se não há nada a fazer."""
    from services.plan_exec import bay_touches, create

    steps, layout, at = layout_steps(db, branch_id, wid, new_layout) if new_layout is not None else ([], None, {})
    data = {"linked": True}
    touches: set = set()
    if steps:
        data["layout"] = layout
        touches.add(f"P{wid or 0}")
    names = {p["id"]: p["code"] for p in pieces or []}
    steps += recompose_steps(db, branch_id, wid, changes, at, names, len(steps))
    if not steps:
        return None
    touches |= set(bay_touches(db, branch_id, wid, {(c["aisle"], c["bay"]) for c in changes} | set(at)))
    return create(db, kind, branch_id, steps, touches, None, data, wid, title=title)
