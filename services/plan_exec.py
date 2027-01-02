"""Execução de um plano, passo a passo (tabelas plan_executions e plan_steps).

O Aplicar das otimizações não grava mais o plano de uma vez: ele cria uma execução, com a lista de passos
(services/plan_steps), e a tela de execução mostra um passo por vez, como as coletas. Cada passo apontado como feito grava
só a parte dele, então o sistema acompanha o depósito.

Um passo guarda operações (`ops`):
    move    leva unidades de um SKU de uma bin (ou de fora de bin) para outra, no mesmo endereço ou não
    bins    tira e põe bins (fracionar, juntar, trazer, acrescentar); o que estava nelas segue para a 1ª que entra
    set     deixa um endereço com as bins e o conteúdo do plano (otimização por endereço)
    pol     troca o endereço padrão de um SKU
    lv      muda o vão de um nível
    recomp  recompõe uma estante; unrecomp a devolve ao que era
    bay     uma estante que mudou de lugar: a planta muda quando todas as do mesmo corredor estiverem feitas

Regras que evitam erro no depósito:
  - um passo só pode ser feito depois dos que liberam o lugar dele (`after`); passo pulado ou com problema segura os que
    dependem dele;
  - antes de gravar, o passo confere se o saldo, as bins, a estante e a planta continuam como o plano espera. Se mudaram
    (importação, edição), ele não grava e diz o que mudou. Vale também para o que está na bin de destino e o lugar que
    sobra nela (`_check_dest`), para as bins que entram num endereço (o que vai dentro delas, `_check_set`, e a capacidade do
    nível, `_check_levels`) e para as bins da estante no vão novo (recompose.misfit);
  - na volta, o que foi devolvido em parte vira um passo novo com o que falta (`_split_rest`): a aplicação de origem só fica
    desfeita quando tudo voltar;
  - cada passo fica reservado para o aparelho que o abriu por CLAIM_MIN minutos; os outros recebem o próximo livre;
  - duas execuções abertas não mexem nas mesmas coisas (`touches`);
  - apontar duas vezes o mesmo passo (rede que caiu na resposta) não grava duas vezes.

A área de espera não é um endereço: o que está nela continua no saldo do endereço de onde saiu, fora de bin.
Ao terminar, a execução vira uma aplicação (OptimizationApply) e/ou uma recomposição (RecompositionLog), com o mesmo
Desfazer de antes.
"""
from __future__ import annotations

import copy
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Iterable, Optional

from sqlalchemy import delete, func, insert, or_, select, update
from sqlalchemy.orm import Session

from models import (BinContent, BinType, LocationBin, OptimizationApply, PlanExecution, PlanStep, Product, ShelfLevel,
                    StockItem, StockPolicy, StorageLocation)
from services.i18n import N_, _, fmt_num

KINDS = {"address": N_("Por endereço"), "pool": N_("Pool de bins"), "recompose": N_("Recomposição"),
         "rearrange": N_("Rearranjo da planta"), "combined": N_("Rearranjo e recomposição"),
         "rollback": N_("Volta passo a passo")}
STATUS = {"open": N_("Em andamento"), "done": N_("Concluída"), "closed": N_("Encerrada com pendências"),
          "cancelled": N_("Cancelada")}
STEP_STATUS = {"pending": N_("a fazer"), "done": N_("feito"), "partial": N_("feito em parte"),
               "problem": N_("problema"), "skipped": N_("pulado")}
REASONS = {"qty": N_("Quantidade diferente"), "busy": N_("Destino ocupado"), "missing": N_("Item não encontrado"),
           "nofit": N_("Não cabe no destino"), "other": N_("Outro motivo")}
CLAIM_MIN = 10  # minutos sem uso até a reserva do passo vencer (a tela informa)
MADE = ("done", "partial")
EPS = Decimal("0.0001")


class Stale(ValueError):
    """O cadastro não está mais como o plano espera: o passo não grava."""


def _d(v) -> Decimal:
    return Decimal(str(v or 0))


def _chunks(ids, n=900):
    ids = list(ids)
    for i in range(0, len(ids), n):
        yield ids[i:i + n]


def _n(v) -> str:
    return fmt_num(_d(v).normalize())


def who() -> str:
    from services.auth import current_user

    u = current_user() or {}
    return str(u.get("name") or u.get("username") or "")[:150]


def line(item) -> str:
    """Texto guardado como [chave em português, valores], no idioma de quem lê."""
    if isinstance(item, (list, tuple)) and not item[0]:
        return ""
    return _(item[0], **item[1]) if isinstance(item, (list, tuple)) else str(item or "")


# --------------------------------------------------------------------------- #
# Criar e consultar
# --------------------------------------------------------------------------- #
def create(db: Session, kind: str, branch_id: int, steps: list[dict], touches: Iterable[str], bins: Optional[dict] = None,
           data: Optional[dict] = None, warehouse_id: Optional[int] = None, run_id: Optional[int] = None,
           title: str = "") -> PlanExecution:
    """Grava a execução com os passos (services/plan_steps) e faz o commit. ValueError se outra execução aberta mexe nas
    mesmas coisas; a que ainda não começou (nenhum passo feito, ninguém nela) dá lugar à nova e fica cancelada."""
    touches = sorted(set(touches))
    replaced = []
    for old in running(db, branch_id):
        if set(touches) & set(old.touches or []) and not _started(db, old):
            old.status, old.closed_at = "cancelled", datetime.now()
            replaced.append(old.id)
    db.flush()
    why = running_over(db, branch_id, touches)
    if why:
        raise ValueError(why)
    ex = PlanExecution(kind=kind, branch_id=branch_id, warehouse_id=warehouse_id, run_id=run_id, title=title[:300],
                       user_name=who(), touches=touches, bins=bins or {},
                       data={**(data or {}), **({"replaced": replaced} if replaced else {})})
    db.add(ex)
    db.flush()
    if bins:
        _foresee(db, ex, steps)
    _foresee_bins(db, ex, steps)
    db.add_all([PlanStep(execution_id=ex.id, n=i, view=s["view"], ops=s["ops"], after=sorted(s.get("after") or []))
                for i, s in enumerate(steps, 1)])
    db.commit()
    return ex


def _started(db: Session, ex: PlanExecution) -> bool:
    return db.scalar(select(PlanStep.id).where(PlanStep.execution_id == ex.id, or_(
        PlanStep.status.in_(MADE), PlanStep.claim_at >= _cut())).limit(1)) is not None


def running(db: Session, branch_id: Optional[int] = None) -> list[PlanExecution]:
    q = select(PlanExecution).where(PlanExecution.status == "open")
    if branch_id:
        q = q.where(PlanExecution.branch_id == branch_id)
    return list(db.scalars(q.order_by(PlanExecution.id)))


def running_over(db: Session, branch_id: int, touches: Iterable[str]) -> str:
    """Aviso se uma execução aberta da filial mexe em alguma destas coisas ("" = nenhuma)."""
    want = set(touches)
    for ex in running(db, branch_id):
        if want & set(ex.touches or []):
            return _("A execução nº {n} está em andamento e mexe nos mesmos endereços: conclua ou encerre antes "
                     "(Otimização › Execuções).", n=ex.id)
    return ""


def bay_touches(db: Session, branch_id: int, wid: Optional[int], bays: Iterable[tuple]) -> list[str]:
    """O que uma mudança nas estantes toca: elas e os endereços delas."""
    from services.app_settings import canon

    want = {(canon(a), canon(b)) for a, b in bays}
    q = select(StorageLocation.id, StorageLocation.aisle, StorageLocation.bay).where(StorageLocation.branch_id == branch_id)
    q = q.where(StorageLocation.warehouse_id.is_(None) if wid is None else StorageLocation.warehouse_id == wid)
    out = [f"B{wid or 0}:{a}:{b}" for a, b in want]
    return out + [f"L{i}" for i, a, b in db.execute(q) if (canon(a), canon(b)) in want]


def lock(db: Session, ex_id: int) -> Optional[PlanExecution]:
    """A execução, travada para esta transação: dois apontamentos ao mesmo tempo gravam um depois do outro. A 1ª instrução
    é uma gravação para o SQLite também esperar a vez."""
    hit = db.execute(update(PlanExecution).where(PlanExecution.id == ex_id).values(status=PlanExecution.status)
                     .execution_options(synchronize_session=False)).rowcount
    if not hit:
        return None
    ex = db.scalar(select(PlanExecution).where(PlanExecution.id == ex_id).execution_options(populate_existing=True))
    _link_old(db, ex)
    return ex


def _link_old(db: Session, ex: PlanExecution) -> None:
    """Recomposição criada antes de o passo esperar a estante que libera as peças dele: acrescenta essas dependências (só as
    de passos anteriores na lista, como ela foi montada)."""
    if ex.kind not in ("recompose", "combined") or (ex.data or {}).get("linked"):
        return
    from services.plan_steps import piece_links

    recs = [(st, o) for st in db.scalars(select(PlanStep).where(PlanStep.execution_id == ex.id).order_by(PlanStep.n))
            for o in st.ops if o["t"] == "recomp"]
    need, _short = piece_links([(st.n, o["change"].get("pieces") or {}) for st, o in recs])
    for st, _o in recs:
        if need[st.n] - set(st.after or []):
            st.after = sorted({*(st.after or []), *need[st.n]})
    ex.data = {**(ex.data or {}), "linked": True}
    db.flush()


def get_step(db: Session, ex: PlanExecution, n: int) -> Optional[PlanStep]:
    return db.scalar(select(PlanStep).where(PlanStep.execution_id == ex.id, PlanStep.n == n)
                     .execution_options(populate_existing=True))


def statuses(db: Session, ex: PlanExecution) -> dict[int, str]:
    return dict(db.execute(select(PlanStep.n, PlanStep.status).where(PlanStep.execution_id == ex.id)).all())


# --------------------------------------------------------------------------- #
# Endereços: bins com identidade própria (o nº delas muda quando outras entram ou saem)
# --------------------------------------------------------------------------- #
class _Loc:
    """Um endereço no meio de um passo: bins ({uid, type, level, items}), saldo e o que gravar."""

    def __init__(self, db: Session, ex: PlanExecution, lid: int):
        from services.bin_content_service import physical_bins

        self.db, self.ex, self.loc = db, ex, db.get(StorageLocation, lid)
        if self.loc is None:
            raise Stale(_("Um endereço deste passo foi excluído."))
        self.lid = lid
        phys = physical_bins(db, [lid]).get(lid, [])
        items: dict[tuple, dict] = {}
        for t, seq, pid, q in db.execute(select(BinContent.bin_type_id, BinContent.seq, BinContent.product_id,
                                                BinContent.quantity).where(BinContent.location_id == lid)):
            items.setdefault((t, seq), {})[pid] = q
        self.bins = [{"uid": None, "type": b.type_id, "level": b.level, "items": items.get((b.type_id, b.seq), {})}
                     for b in phys]
        self.cfg0 = self._cfg()
        exp = (ex.bins or {}).get(str(lid))
        if exp is not None:
            if [(t, lv) for _u, t, lv in exp] != [(b["type"], b["level"]) for b in self.bins]:
                raise Stale(_("As bins do endereço {a} mudaram depois do plano.", a=self.loc.address))
            for b, (uid, _t, _l) in zip(self.bins, exp):
                b["uid"] = uid
        self.stock = {pid: q for pid, q in db.execute(select(StockItem.product_id, StockItem.quantity)
                                                      .where(StockItem.location_id == lid))}

    def _cfg(self) -> list:
        return sorted((b["type"], b["level"]) for b in self.bins)

    def bin(self, uid) -> dict:
        b = next((b for b in self.bins if b["uid"] == uid), None)
        if b is None:
            raise Stale(_("Uma bin deste passo não está mais no endereço {a}.", a=self.loc.address))
        return b

    def in_bins(self, pid: int) -> Decimal:
        return sum((b["items"].get(pid, Decimal(0)) for b in self.bins), Decimal(0))

    def take(self, pid: int, qty: Decimal, uid) -> None:
        """Tira das bins as unidades que saem: da bin do passo; o que faltar nela, do que está fora de bin e, por último, das
        outras bins (a distribuição nas bins pode ser presumida; quem manda é o saldo do endereço)."""
        left = qty
        loose = self.stock.get(pid, Decimal(0)) - self.in_bins(pid)
        order = [self.bin(uid)] if uid is not None else []
        for b in order:
            left -= self._drop(b, pid, left)
        left -= min(left, max(loose, Decimal(0)))
        for b in self.bins:
            if left > 0 and b not in order:
                left -= self._drop(b, pid, left)

    @staticmethod
    def _drop(b: dict, pid: int, q: Decimal) -> Decimal:
        m = min(q, b["items"].get(pid, Decimal(0)))
        if m > 0:
            b["items"][pid] -= m
            if b["items"][pid] <= EPS / 10:
                del b["items"][pid]
        return max(m, Decimal(0))

    def put(self, pid: int, qty: Decimal, uid) -> None:
        if uid is not None:
            b = self.bin(uid)
            b["items"][pid] = b["items"].get(pid, Decimal(0)) + qty

    def set_stock(self, pid: int, qty: Decimal) -> None:
        si = self.db.scalar(select(StockItem).where(StockItem.product_id == pid, StockItem.location_id == self.lid)
                            .execution_options(populate_existing=True))
        if qty <= 0:
            if si is not None:
                self.db.delete(si)
            self.stock.pop(pid, None)
        else:
            if si is None:
                self.db.add(StockItem(product_id=pid, location_id=self.lid, quantity=qty))
            else:
                si.quantity = qty
            self.stock[pid] = qty
        self.db.flush()

    def save(self) -> None:
        """Grava bins e conteúdo, com as bins na ordem em que o cadastro as numera."""
        from services.layout_service import natural_key
        from services.level_service import ensure_level

        db, lid = self.db, self.lid
        self.bins.sort(key=lambda b: (b["type"], b["level"] != "", natural_key(b["level"]) if b["level"] else (0,)))
        if self._cfg() != self.cfg0:
            rows: dict[tuple, int] = {}
            for b in self.bins:
                rows[(b["type"], b["level"])] = rows.get((b["type"], b["level"]), 0) + 1
            loc = self.loc
            ids = {lv: ensure_level(db, (loc.branch_id, loc.warehouse_id, loc.aisle, loc.bay, lv)).id
                   for lv in {lv for _t, lv in rows if lv}}
            db.execute(delete(LocationBin).where(LocationBin.location_id == lid))
            if rows:
                db.execute(insert(LocationBin), [{"location_id": lid, "bin_type_id": t, "quantity": q,
                                                  "shelf_level_id": ids.get(lv)} for (t, lv), q in rows.items()])
            self.cfg0 = self._cfg()
        db.execute(delete(BinContent).where(BinContent.location_id == lid))
        seq: dict[int, int] = {}
        out = []
        for b in self.bins:
            seq[b["type"]] = seq.get(b["type"], 0) + 1
            out += [{"location_id": lid, "bin_type_id": b["type"], "seq": seq[b["type"]], "product_id": p, "quantity": q,
                     "presumed": False} for p, q in b["items"].items() if q > 0]
        if out:
            db.execute(insert(BinContent), out)
        if str(lid) in (self.ex.bins or {}):
            self.ex.bins = {**self.ex.bins, str(lid): [[b["uid"], b["type"], b["level"]] for b in self.bins]}
        db.flush()


def _reshape(locs: dict, o: dict) -> None:
    """Tira e põe as bins de uma operação `bins` nos endereços `locs`, sem gravar."""
    inside: dict[int, dict] = {}
    for lid, uid, _t, _lv in o["rm"]:
        b = locs[lid].bin(uid)
        for p, q in b["items"].items():
            inside.setdefault(lid, {})[p] = inside.get(lid, {}).get(p, Decimal(0)) + q
        locs[lid].bins.remove(b)
    for lid, uid, t, lv in o["add"]:  # o que estava na bin que mudou de forma segue na 1ª que entra no lugar
        locs[lid].bins.append({"uid": uid, "type": t, "level": lv, "items": inside.pop(lid, {})})


# --------------------------------------------------------------------------- #
# A bin de destino: quem o plano põe nela e quanto cabe
# --------------------------------------------------------------------------- #
class _Sim(_Loc):
    """Um endereço só na memória, para prever o que o plano deixa em cada bin."""

    def __init__(self, bins: list, stock: dict):
        from types import SimpleNamespace

        self.bins, self.stock, self.loc = bins, stock, SimpleNamespace(address="")


def _pool_prm(db: Session, ex: PlanExecution) -> Optional[dict]:
    """Os parâmetros da rodada (Pool ou Por endereço) que definem quanto cabe numa bin. A execução criada antes de eles serem guardados usa os da
    otimização salva (a volta, os da execução de origem); None = não há como saber."""
    from models import OptimizationRun

    data = ex.data or {}
    if data.get("pool"):
        return data["pool"]
    src = db.get(PlanExecution, data["source"]["execution"]) if (data.get("source") or {}).get("execution") else None
    if src is not None:
        return _pool_prm(db, src)
    run = db.get(OptimizationRun, ex.run_id) if ex.run_id else None
    p = (run.params or {}) if run is not None and run.kind in ("pool", "address") else {}
    if "objective" not in p:  # rodada sem o formulário enviado: as opções não ficaram guardadas
        return None
    on = lambda k: str(p.get(k) or "").lower() in {"1", "on", "true"}  # noqa: E731
    return {"mix": on("mix"), "use_geometry": on("geometry"), "rotation": "any" if p.get("rotation") == "any" else "upright",
            "enforce_weight": on("weight"), "unitization": p.get("unitization") or "branch"}


class _Room:
    """Quanto da bin o conteúdo ocupa (1 = cheia), com as medidas, as embalagens e o vão de agora e o encaixe da rodada
    (`prm` None = o encaixe do conteúdo de hoje, como em "Refazer arranjo das bins")."""

    def __init__(self, db: Session, ex: PlanExecution, prm: Optional[dict], products: Optional[dict] = None):
        from services.bin_optimizer import Params
        from services.packaging import branch_mode, run_mode

        self.db, self.ex, self.products, self.memo = db, ex, products or {}, {}
        self.mode = run_mode(branch_mode(db, ex.branch_id), (prm or {}).get("unitization"))
        self.prm = None if prm is None else Params(fill_limit=1.0, use_geometry=prm["use_geometry"], rotation=prm["rotation"],
                                                   enforce_weight=prm["enforce_weight"])

    def cap(self, pid: int, lid: int, b: dict) -> Optional[int]:
        """Unidades do produto numa bin como `b` (None = sem medidas: não dá para calcular)."""
        from services.bin_content_service import _caps, level_vaos

        bt, p = self.db.get(BinType, b["type"]), self.products.get(pid) or self.db.get(Product, pid)
        if bt is None or p is None:
            return None
        where = (lid, b["level"])
        if bt.open_top and where not in self.memo:
            self.memo[where] = level_vaos(self.db, [where]).get(where)
        k = (pid, bt.id, self.memo.get(where) if bt.open_top else None)
        if k not in self.memo:
            self.memo[k] = _caps(p, bt, self.prm, (self.mode, self.ex.branch_id, k[2]))
        return self.memo[k]

    def size(self, pid: int) -> float:
        p = self.products.get(pid) or self.db.get(Product, pid)
        return float(p.height or 0) * float(p.width or 0) * float(p.length or 0) if p is not None else 0.0

    def load(self, lid: int, b: dict) -> tuple[float, list]:
        """(fração ocupada da bin, produtos sem medidas, que não entram na conta)."""
        total, unknown = 0.0, []
        for pid, q in b["items"].items():
            c = self.cap(pid, lid, b) if q > EPS else 0
            if c is None:
                unknown.append(pid)
            elif q > EPS:
                total += float(q) / c if c > 0 else float("inf")
        return total, unknown


def _foresee(db: Session, ex: PlanExecution, steps: list[dict]) -> None:
    """Anota em cada movimentação para uma bin o que o plano prevê nela: `with` = os outros produtos que podem estar lá e
    `load` = o mais cheia que ela fica (None = o plano já passa do que dá para calcular) e `dims` = o produto tem medidas. É com isso que o passo compara a
    bin na hora de gravar: um item que já estava nela, ou uma bin que já passava de 100%, não impedem o plano."""
    from services.packaging import load_products

    lids = [int(i) for i in ex.bins]
    inside: dict[tuple, dict] = {}
    stock: dict[int, dict] = {}
    for ch in _chunks(lids):
        for lid, t, seq, pid, q in db.execute(select(BinContent.location_id, BinContent.bin_type_id, BinContent.seq, BinContent.product_id,
                                                     BinContent.quantity).where(BinContent.location_id.in_(ch))):
            inside.setdefault((lid, t, seq), {})[pid] = q
        for lid, pid, q in db.execute(select(StockItem.location_id, StockItem.product_id, StockItem.quantity)
                                      .where(StockItem.location_id.in_(ch))):
            stock.setdefault(lid, {})[pid] = q
    locs: dict[int, _Sim] = {}
    for lid in lids:
        seq: dict[int, int] = {}
        rows = []
        for uid, t, lv in ex.bins[str(lid)]:
            seq[t] = seq.get(t, 0) + 1
            rows.append({"uid": uid, "type": t, "level": lv, "items": dict(inside.get((lid, t, seq[t]), {}))})
        locs[lid] = _Sim(rows, stock.get(lid, {}))
    moves = [o for s in steps for o in s["ops"] if o["t"] == "move"]
    pids = {o["pid"] for o in moves} | {p for d in inside.values() for p in d}
    room = _Room(db, ex, _pool_prm(db, ex), load_products(db, pids))
    puts: dict[int, set] = {}
    full: dict[int, float] = {}
    for s in steps:
        for o in s["ops"]:
            if o["t"] == "bins":
                _reshape(locs, o)
            elif o["t"] == "move":
                (la, ua), (lb, ub), pid, q = o["a"], o["b"], o["pid"], _d(o["q"])
                a, b = locs[la], locs[lb]
                a.take(pid, q, ua)
                if la != lb:
                    a.stock[pid] = a.stock.get(pid, Decimal(0)) - q
                    b.stock[pid] = b.stock.get(pid, Decimal(0)) + q
                b.put(pid, q, ub)
                if ub is not None:
                    at = b.bin(ub)
                    o["with"] = {p for p, n in at["items"].items() if n > EPS and p != pid}
                    puts.setdefault(ub, set()).add(pid)
                    full[ub] = max(full.get(ub, 0.0), room.load(lb, at)[0])
                    o["dims"] = room.cap(pid, lb, at) is not None
    for o in moves:
        ub = o["b"][1]
        if ub is not None:
            o["with"] = sorted((o["with"] | puts[ub]) - {o["pid"]})
            o["load"] = round(full[ub], 6) if full[ub] != float("inf") else None


def _check_dest(db: Session, ex: PlanExecution, o: dict, loc: _Loc) -> None:
    """Levanta Stale se a bin de destino, já com as unidades do passo (`loc`, na memória), tem item que o plano não previu
    (sem mistura de SKUs) ou passa do que cabe nela. A execução criada antes de o plano anotar `load` não sabe se a bin já
    passava de 100%: nela vale o que cabe agora, e o aviso pede para gerar uma nova."""
    at, pid, prm = loc.bin(o["b"][1]), o["pid"], _pool_prm(db, ex)
    if "with" in o:
        plan = {pid, *o["with"]}
    else:  # execução criada antes desta conferência: os SKUs que os passos dela põem nesta bin
        plan = {x["pid"] for ops in db.scalars(select(PlanStep.ops).where(PlanStep.execution_id == ex.id)) for x in ops
                if x["t"] == "move" and x["b"] == o["b"]}
    other = [p for p, q in at["items"].items() if q > EPS and p not in plan]
    if other and not (prm or {}).get("mix"):
        raise Stale(_("A bin de destino em {a} foi ocupada depois do plano, por {v}.", a=loc.loc.address,
                      v=", ".join(sorted(db.scalars(select(Product.sku).where(Product.id.in_(other)))))))
    old = "load" not in o
    full, unknown = _Room(db, ex, prm).load(loc.lid, at)
    known = set() if old else {*o["with"], *([] if o.get("dims", False) else [pid])}  # já estavam sem medidas no plano
    unknown = [p for p in unknown if p not in known]
    why = ""
    if unknown:
        why = _("Não dá para conferir se cabe na bin de destino em {a}: {v} está sem medidas no cadastro.", a=loc.loc.address,
                v=", ".join(sorted(db.scalars(select(Product.sku).where(Product.id.in_(unknown))))))
    elif (old or o["load"] is not None) and full > (1.0 if old else max(1.0, o["load"])) + 1e-6:
        skus = dict(db.execute(select(Product.id, Product.sku).where(Product.id.in_(list(at["items"])))).all())
        why = _("Não cabe na bin de destino em {a}: com este passo ela ficaria com {v}, mais do que comporta agora.",
                a=loc.loc.address, v=" + ".join(f"{_n(q)} un. {skus.get(p, p)}" for p, q in sorted(
                    at["items"].items(), key=lambda kv: str(skus.get(kv[0], kv[0])))))
    if why:
        raise Stale(why + (" " + _(OLD_PLAN) if old else ""))


# --------------------------------------------------------------------------- #
# As bins que entram num endereço: o que vai dentro delas e a capacidade do nível
# --------------------------------------------------------------------------- #
def _in_step(ops: list) -> tuple[list, dict]:
    """(operações que põem ou tiram bins, {nível: vão} dos vãos que o mesmo passo muda)."""
    from services.level_service import _ck

    return [o for o in ops if o["t"] in ("bins", "set")], {_ck(o["key"]): o["to"] for o in ops if o["t"] == "lv"}


def _bin_delta(db: Session, o: dict, raw: dict) -> dict[tuple, dict]:
    """{nível (armazém, corredor, estante, nível): {tipo: bins a mais ou a menos}} de uma operação. O endereço sem nível (ou
    genérico) não ocupa nível. `raw` recebe os códigos de cada nível como estão no cadastro."""
    from services.level_service import _ck

    if o["t"] == "set":
        rows = [(o["loc"], b[0], b[1], n) for k, n in (("from", -1), ("to", 1)) for b in o[k]]
    else:
        rows = [(x[0], x[2], x[3], n) for k, n in (("rm", -1), ("add", 1)) for x in o[k]]
    out: dict[tuple, dict] = {}
    for lid, t, lv, n in rows:
        loc = db.get(StorageLocation, lid)
        lv = lv or ("" if loc is None or loc.is_generic else loc.level)
        if loc is not None and loc.bay and lv:
            k = (loc.warehouse_id, loc.aisle, loc.bay, lv)
            raw.setdefault(_ck(k), (loc.branch_id, *k))
            d = out.setdefault(_ck(k), {})
            d[t] = d.get(t, 0) + n
    return out


class _Levels:
    """Capacidade e uso de agora dos níveis, pela mesma regra da otimização (optimization_service.level_slots)."""

    def __init__(self, db: Session, keys: dict):  # {nível: códigos do cadastro}
        from services.level_service import usage_for
        from services.optimization_service import level_slots, load_types

        use = usage_for(db, set(keys.values())) if keys else {}
        slots = level_slots(db, use, load_types(db)) if use else {}
        self.slot = {k: slots[x] for k, x in keys.items()}
        self.used = {k: dict(use[x].used) for k, x in keys.items()}
        self.family = {t.id: (t.parent_id, t.per_parent) for t in db.scalars(select(BinType).where(BinType.parent_id.is_not(None)))
                       if t.is_fraction} if keys else {}

    def put(self, k: tuple, delta: dict) -> tuple[float, float, list]:
        """Soma `delta` ao nível: (fração ocupada depois, quanto ela muda, tipos que entram e não cabem no nível)."""
        for t, n in delta.items():
            self.used[k][t] = self.used[k].get(t, 0) + n
        caps = self.slot[k].caps or {}
        net: dict[int, float] = {}  # dividir ou juntar uma bin não muda o que ela ocupa
        for t, n in delta.items():
            p, per = self.family.get(t, (t, 1))
            net[p] = net.get(p, 0.0) + n / per
        share = lambda d: sum(n / caps[t] for t, n in d.items() if caps.get(t))  # noqa: E731
        return share({t: n for t, n in self.used[k].items() if n > 0}), share(delta), [
            t for t, n in net.items() if n > 1e-6 and t in self.slot[k].blocked]


def _set_bins(o: dict) -> list[dict]:
    return [{"type": t, "level": lv, "items": {int(p): _d(q) for p, q in items.items()}} for t, lv, items in o["to"]]


def _changed(o: dict) -> list[int]:
    """Índices das bins de `to` que o passo muda (as outras ficam como estão, com o mesmo conteúdo)."""
    from services.plan_steps import _match

    return sorted(_match(o["from"], o["to"])[1])


def _raise_vaos(db: Session, room: _Room, o: dict, vaos: dict) -> None:
    """A conta de um passo `set` usa os vãos que o plano muda."""
    from services.level_service import _ck

    loc = db.get(StorageLocation, o["loc"])
    for lv in {"", *(b[1] for b in [*o["from"], *o["to"]])} if vaos else ():
        v = vaos.get(_ck((loc.warehouse_id, loc.aisle, loc.bay, lv or loc.level)))
        if v is not None:
            room.memo[(loc.id, lv)] = float(v)


def _outside(room: _Room, lid: int, bins: list[dict], stock: dict) -> dict[int, Decimal]:
    """O que fica fora das bins ao distribuir o saldo por elas, cada uma só até a capacidade (um SKU por bin)."""
    out = {p: _d(q) for p, q in stock.items() if _d(q) > 0}
    free = list(bins)
    for p in sorted(out, key=lambda p: (-(room.size(p) * float(out[p])), p)):
        for b in list(free):
            c = room.cap(p, lid, b)
            if out[p] <= 0 or c == 0:
                continue
            free.remove(b)
            out[p] = Decimal(0) if c is None else max(Decimal(0), out[p] - c)
    return {p: q for p, q in out.items() if q > EPS}


def _foresee_bins(db: Session, ex: PlanExecution, steps: list[dict]) -> None:
    """Anota em cada passo que põe bins o que o plano já prevê, para a conferência não recusar o que já era assim:
    `levels` = a ocupação máxima de cada nível ({nível: fração}; None = o plano já passa do que dá para calcular);
    `loads` = a ocupação de cada bin que ele deixa (Por endereço), `out` = o que fica fora das bins e `nodims` = os
    produtos sem medidas. Uma bin que só cabe no nível depois que outra sai dele espera o passo que a tira."""
    from services.packaging import load_products

    todo = [(n, s, *_in_step(s["ops"])) for n, s in enumerate(steps, 1)]
    todo = [x for x in todo if x[2]]
    if not todo:
        return
    _locs = [x for ch in _chunks({i for _n_, _s, ops, _v in todo for i in _lids(ops)})  # em lote: o db.get abaixo os acha na sessão
             for x in db.scalars(select(StorageLocation).where(StorageLocation.id.in_(ch)))]
    raw: dict = {}
    delta = {id(o): _bin_delta(db, o, raw) for _n_, _s, ops, _v in todo for o in ops}
    lev = _Levels(db, raw)
    peak: dict[tuple, float] = {}
    gone: dict[tuple, list] = {}
    raised: set = set()
    notes = []
    for n, s, ops, vaos in todo:
        for o in ops:
            o["levels"] = {}
            for k, d in delta[id(o)].items():
                full, more, unfit = lev.put(k, d)
                peak[k] = max(peak.get(k, 0.0), full)
                notes.append((o, k, k in raised or bool(unfit and k not in vaos)))
                if more < -1e-6:
                    gone.setdefault(k, []).append((n, -more))
                elif more > 1e-6 and full + sum(x for _m, x in gone.get(k, [])) > 1 + 1e-6:
                    s["after"] = sorted({*(s.get("after") or []), *(m for m, _x in gone.get(k, []) if m != n)})
        raised |= set(vaos)
    for o, k, odd in notes:
        o["levels"][_lv_id(k)] = None if odd else round(peak[k], 6)
    sets = [(o, vaos) for _n_, _s, ops, vaos in todo for o in ops if o["t"] == "set"]
    if not sets:
        return
    prods = load_products(db, {int(p) for o, _v in sets for p in [*o["stock"], *(p for b in o["to"] for p in b[2])]})
    room, high = _Room(db, ex, _pool_prm(db, ex), prods), {}
    for o, vaos in sets:
        high.update(vaos)
        _raise_vaos(db, room, o, high)
        bins = _set_bins(o)
        got = [room.load(o["loc"], b) for b in bins]
        o["loads"] = [round(x, 6) if x != float("inf") else None for x, _u in got]
        stock = {int(p): _d(q) for p, q in o["stock"].items()}
        o["nodims"] = sorted({p for _x, u in got for p in u} | {p for p in stock if any(room.cap(p, o["loc"], b) is None for b in bins)})
        o["out"] = {str(p): str(q) for p, q in _outside(room, o["loc"], bins, stock).items()}


def _lv_id(k: tuple) -> str:
    return "|".join(str(x or "") for x in k)


OLD_PLAN = N_("Esta execução é de uma versão anterior e não guardou a ocupação prevista das bins: encerre-a e gere uma nova.")


def _check_levels(db: Session, ex: PlanExecution, ops: list[dict], vaos: dict) -> None:
    """Levanta Stale se as bins que o passo põe num nível não cabem nele ou passam da capacidade de agora (a calculada pela
    estrutura ou o limite manual)."""
    raw: dict = {}
    delta = [(o, _bin_delta(db, o, raw)) for o in ops]
    lev = _Levels(db, raw)
    for o, d in delta:
        for k, types in d.items():
            full, more, unfit = lev.put(k, types)
            old = "levels" not in o
            plan = (o.get("levels") or {}).get(_lv_id(k), 0.0)
            if plan is None or more <= 1e-6 and not unfit:
                continue
            code = {t.id: t.code for t in db.scalars(select(BinType).where(BinType.id.in_([*types, *lev.used[k], *unfit])))}
            name, why = "-".join(x for x in k[1:] if x), ""
            if unfit and k not in vaos and not (old and o["t"] == "set"):
                why = _("As bins {v} deste passo não cabem mais no nível {lv}, com as medidas de agora.", lv=name,
                        v=", ".join(sorted(code.get(t, str(t)) for t in unfit)))
            elif more > 1e-6 and full > max(1.0, plan) + 1e-6:
                caps = lev.slot[k].caps or {}
                have = {t: n for t, n in lev.used[k].items() if n > 0}
                why = _("O nível {lv} não comporta mais as bins deste passo: ele ficaria com {v}, e agora cabem {c}.", lv=name,
                        v=" + ".join(f"{n}× {code.get(t, t)}" for t, n in sorted(have.items())),
                        c=" / ".join(f"{caps[t]}× {code.get(t, t)}" for t in sorted(have) if caps.get(t)))
            if why:
                raise Stale(why + (" " + _(OLD_PLAN) if old else ""))


def _check_set(db: Session, ex: PlanExecution, o: dict, loc: _Loc, vaos: dict) -> None:
    """Levanta Stale se o que o endereço guarda não cabe nas bins que o passo deixa nele, com as medidas de agora. Com o saldo do
    plano, confere cada bin que muda; com outro saldo, se a troca deixa de fora mais do que o plano previa e do que já fica
    de fora nas bins de hoje."""
    from services.packaging import load_products

    stock = {p: q for p, q in loc.stock.items() if q > 0}
    bins, old, known = _set_bins(o), "loads" not in o, set(o.get("nodims") or [])
    room = _Room(db, ex, _pool_prm(db, ex), load_products(db, {*stock, *(p for b in bins for p in b["items"])}))
    _raise_vaos(db, room, o, vaos)
    bad: set[int] = set()
    unknown: set[int] = set()
    if {str(p): _n(q) for p, q in stock.items()} == {p: _n(q) for p, q in o["stock"].items()}:
        for i in _changed(o):
            full, no = room.load(loc.lid, bins[i])
            unknown |= set(no)
            plan = 1.0 if old else o["loads"][i]
            if plan is not None and full > max(1.0, plan) + 1e-6:
                bad |= set(bins[i]["items"])
    else:
        now, out = _outside(room, loc.lid, loc.bins, stock), _outside(room, loc.lid, bins, stock)
        bad = {p for p, q in out.items() if q > max(now.get(p, Decimal(0)), _d((o.get("out") or {}).get(str(p)))) + EPS}
        unknown = {p for p in stock if any(room.cap(p, loc.lid, b) is None for b in bins)}
    unknown -= known
    if not bad and not unknown:
        return
    v = ", ".join(sorted(db.scalars(select(Product.sku).where(Product.id.in_(bad or unknown)))))
    why = (_("O que está em {a} não cabe mais nas bins deste passo, com as medidas de agora: {v}.", a=loc.loc.address, v=v) if bad else
           _("Não dá para conferir se cabe nas bins deste passo em {a}: {v} está sem medidas no cadastro.", a=loc.loc.address, v=v))
    raise Stale(why + (" " + _(OLD_PLAN) if old else ""))


def _sig(bins: list) -> list:
    """Bins de um endereço ([tipo, nível, …]) sem ordem nem conteúdo, para comparar."""
    return sorted((b[0], b[1]) for b in bins)


# --------------------------------------------------------------------------- #
# Planta
# --------------------------------------------------------------------------- #
def _clean(data: Optional[dict]) -> dict:
    from services.branch_layout import clean

    return clean(copy.deepcopy({k: v for k, v in (data or {}).items() if k != "_prev"}))


def merged_layout(lay: dict, done: set) -> dict:
    """A planta com os grupos de corredores `done` já no lugar novo e os outros ainda no antigo."""
    from services.app_settings import canon

    old, new, groups = lay["from"], lay["to"], lay["groups"]
    if not done:
        return _clean(old)
    if len(done) >= len(groups):
        return _clean(new)
    went = {canon(a) for i in done for a in groups[i]}
    keep = [r for r in old["rows"] if canon(r["aisle"]) not in went]
    ids = {r["id"] for r in keep}
    come = [{**r, "pair": 0} if r["id"] in ids or r.get("pair") in ids else r
            for r in new["rows"] if canon(r["aisle"]) in went]
    return _clean({**old, "L": max(old["L"], new["L"]), "W": max(old["W"], new["W"]), "rows": keep + come})


def _groups_done(db: Session, ex: PlanExecution, but: Optional[int] = None) -> set:
    """Grupos de corredores com todas as estantes feitas (`but` = passo a desconsiderar)."""
    lay = (ex.data or {}).get("layout")
    if not lay:
        return set()
    left = set()
    for n, st, ops in db.execute(select(PlanStep.n, PlanStep.status, PlanStep.ops).where(PlanStep.execution_id == ex.id)):
        if st not in MADE or n == but:
            left |= {o["group"] for o in ops if o["t"] == "bay"}
    return set(range(len(lay["groups"]))) - left


def _check_layout(db: Session, ex: PlanExecution, done: set):
    from services.branch_layout import get_layout

    lay = get_layout(db, ex.branch_id, ex.warehouse_id)
    if lay is None or _clean(lay.data) != merged_layout(ex.data["layout"], done):
        raise Stale(_("A planta da filial foi editada depois do plano."))
    return lay


# --------------------------------------------------------------------------- #
# Conferir se o cadastro continua como o plano espera
# --------------------------------------------------------------------------- #
def check(db: Session, ex: PlanExecution, st: PlanStep, qty: Optional[Decimal] = None) -> str:
    """Levanta Stale se o passo não pode ser gravado como está; senão, um aviso que não impede ("" = nenhum)."""
    warn = []
    locs: dict[int, _Loc] = {}
    shape, vaos = _in_step(st.ops)

    def at(lid) -> _Loc:
        if lid not in locs:
            locs[lid] = _Loc(db, ex, lid)
        return locs[lid]
    for o in st.ops:
        if o["t"] == "move":
            a, need = at(o["a"][0]), _d(o["q"]) if qty is None else qty
            have = a.stock.get(o["pid"], Decimal(0))
            sku = st.view.get("sku") or ""
            if o["a"][1] is not None:
                a.bin(o["a"][1])
            if have + EPS < need:
                raise Stale(_("O saldo mudou depois do plano: {sku} tem {have} un. em {a}, e o passo pede {need}.", sku=sku,
                              have=_n(have), a=a.loc.address, need=_n(need)))
            b = at(o["b"][0])
            a.take(o["pid"], need, o["a"][1])  # só na memória: como a bin de destino fica com o passo
            b.put(o["pid"], need, o["b"][1])
            if o["b"][1] is not None:
                _check_dest(db, ex, o, b)
        elif o["t"] == "bins":
            for lid, uid, _t, _lv in o["rm"]:
                at(lid).bin(uid)
            for lid, *_x in o["add"]:
                at(lid)
        elif o["t"] == "set":
            loc = at(o["loc"])
            if _sig([[b["type"], b["level"]] for b in loc.bins]) != _sig(o["from"]):
                raise Stale(_("As bins do endereço {a} mudaram depois do plano.", a=loc.loc.address))
            if {str(p): _n(q) for p, q in loc.stock.items() if q > 0} != {p: _n(q) for p, q in o["stock"].items()}:
                warn.append(_("O saldo de {a} mudou depois do plano: o sistema vai distribuir o saldo de agora pelas bins do "
                              "passo.", a=loc.loc.address))
            _check_set(db, ex, o, loc, vaos)
        elif o["t"] == "pol":
            pol = _policy(db, ex, o["pid"])
            if (pol.default_location_id if pol is not None else None) != o["from"]:
                raise Stale(_("O endereço padrão de {sku} mudou depois do plano.", sku=st.view.get("sku") or ""))
        elif o["t"] in ("recomp", "unrecomp"):
            _check_bay(db, ex, o)
        elif o["t"] == "bay":
            from services.bay_locks import fixed_bays

            _check_layout(db, ex, _groups_done(db, ex))
            if o["bay"] and tuple(o["bay"]) in fixed_bays(db, ex.branch_id, ex.warehouse_id):
                raise Stale(_("A estante {a} foi marcada como posição fixa depois do plano.", a="-".join(o["bay"])))
    if shape:
        _check_levels(db, ex, shape, vaos)
    return " ".join(warn)


def _policy(db: Session, ex: PlanExecution, pid: int) -> Optional[StockPolicy]:
    return db.scalar(select(StockPolicy).where(StockPolicy.branch_id == ex.branch_id, StockPolicy.product_id == pid)
                     .execution_options(populate_existing=True))


def bay_shape(snap: dict) -> list:
    """O que identifica uma estante para o plano: a estrutura e o vão de cada nível."""
    return [snap["structure_id"], sorted([lv["level"], lv["height"]] for lv in snap["levels"])]


def _check_bay(db: Session, ex: PlanExecution, o: dict) -> None:
    from services.app_settings import canon
    from services.bay_locks import no_recompose_bays
    from services.recompose import _snapshot_bay

    a, b = o["bay"]
    if (canon(a), canon(b)) in {(canon(x), canon(y)) for x, y in no_recompose_bays(db, ex.branch_id, ex.warehouse_id)}:
        raise Stale(_("A estante {a} foi marcada como não recompor depois do plano.", a=f"{a}-{b}"))
    if bay_shape(_snapshot_bay(db, ex.branch_id, ex.warehouse_id, a, b)) != o["shape"]:
        raise Stale(_("A estrutura ou os vãos da estante {a} mudaram depois do plano.", a=f"{a}-{b}"))
    from services.recompose import misfit

    why = ""
    if o["t"] == "recomp":
        why = misfit(db, ex.branch_id, ex.warehouse_id, a, b, o["change"]["to_id"], o["change"]["vaos_to"])
    elif o.get("was"):  # na volta, só se antes da recomposição o guardado cabia
        why = misfit(db, ex.branch_id, ex.warehouse_id, a, b, o["was"]["st"], o["was"]["vaos"], back=True)
    if why:
        raise Stale(why)


# --------------------------------------------------------------------------- #
# Gravar um passo
# --------------------------------------------------------------------------- #
def waiting(ex_status: dict[int, str], st: PlanStep) -> list[int]:
    """Passos que ainda seguram este."""
    return [n for n in st.after or [] if ex_status.get(n) not in MADE]


def _levels_of(db: Session, ex: PlanExecution, st: PlanStep) -> list[int]:
    """Níveis (ids) das estantes dos endereços que o passo toca e dos níveis cujo vão ele muda."""
    lids = _lids(st.ops)
    bays = {(w, a, b) for w, a, b in db.execute(select(StorageLocation.warehouse_id, StorageLocation.aisle, StorageLocation.bay)
                                                .where(StorageLocation.id.in_(lids)))} if lids else set()
    bays |= {(o["key"][0], o["key"][1], o["key"][2]) for o in st.ops if o["t"] == "lv"}
    out = []
    for w, a, b in bays:
        out += db.scalars(select(ShelfLevel.id).where(
            ShelfLevel.branch_id == ex.branch_id, ShelfLevel.aisle == a, ShelfLevel.bay == b,
            ShelfLevel.warehouse_id.is_(None) if w is None else ShelfLevel.warehouse_id == w))
    return out


def _lids(ops: list) -> list[int]:
    out = set()
    for o in ops:
        if o["t"] == "move":
            out |= {o["a"][0], o["b"][0]}
        elif o["t"] == "bins":
            out |= {x[0] for x in [*o["rm"], *o["add"]]}
        elif o["t"] == "set":
            out.add(o["loc"])
        elif o["t"] == "pol":
            out |= {i for i in (o["from"], o["to"]) if i}
    return sorted(out)


def do(db: Session, ex: PlanExecution, st: PlanStep, key: str = "", qty=None, commit: bool = True) -> str:
    """Aponta o passo como feito e grava a parte dele. `qty` = unidades encontradas, se menos que as do plano: move essas, e o
    resto fica no saldo da origem, fora de bin, para conferir. Retorna um aviso ("" = nenhum). ValueError (nada é gravado)
    se ele depende de outro passo ou se o cadastro mudou."""
    from services.apply_log import capture, diff
    from services.stock_service import refresh_occupancy, sync_default_locations

    if ex.status != "open":
        raise ValueError(_("Esta execução já foi encerrada."))
    if st.status in MADE:
        raise ValueError(_("Este passo já foi feito."))
    all_st = statuses(db, ex)
    wait = waiting(all_st, st)
    if wait:
        raise ValueError(_("Este passo depende do(s) passo(s) {v}, que ainda não foram feitos.", v=", ".join(map(str, wait))))
    ops = copy.deepcopy(st.ops)
    part = None
    if qty is not None:
        mv = [o for o in ops if o["t"] == "move"]
        if len(mv) != 1:
            raise ValueError(_("Este passo não tem uma quantidade a informar."))
        plan, part = _d(mv[0]["q"]), _d(qty)
        if not 0 < part <= plan:
            raise ValueError(_("Informe uma quantidade maior que zero e até {max}.", max=_n(plan)))
        if part == plan:
            part = None
        else:
            mv[0]["q"], mv[0]["rest"] = str(part), str(plan - part)
    warn = check(db, ex, st, part)
    lids = _lids(ops)
    pids = sorted({o["pid"] for o in ops if "pid" in o} | {p for o in ops if o["t"] == "set" for p in map(int, o["stock"])})
    scope = lambda: (lids, pids, _levels_of(db, ex, st))  # noqa: E731
    before = capture(db, ex.branch_id, scope()) if lids or pids else None
    bins0 = {str(i): (ex.bins or {})[str(i)] for i in lids if str(i) in (ex.bins or {})}
    extra: dict = {}
    for o in ops:
        _RUN[o["t"]](db, ex, o, extra)
    st.status = "partial" if part is not None else "done"
    rest = _split_rest(db, ex, st, ops[0]) if part is not None and (ex.data or {}).get("source") else []
    db.flush()
    moved = {o["pid"] for o in ops if o["t"] == "move" and o["a"][0] != o["b"][0]}
    if lids:
        refresh_occupancy(db, lids)
        sync_default_locations(db, moved)
    _final_defaults(db, ex, {o["pid"] for o in ops if o["t"] == "move"})
    if any(o["t"] == "bay" for o in ops):
        _move_layout(db, ex, st, extra)
    ch: dict = {}
    if before is not None:
        db.flush()
        ch = diff(before, capture(db, ex.branch_id, scope()))
    ch["bins"], ch["ops"] = bins0, ops
    if rest:
        ch["rest"] = rest
    ch.update(extra)
    if part is not None and st.view.get("pair"):  # foi para a espera: volta de lá só o que foi
        _resize(get_step(db, ex, st.view["pair"]), part)
    now = datetime.now()
    st.changes, st.found_qty, st.reason = ch, part, "qty" if part is not None else ""
    st.done_key, st.done_by, st.done_at = key[:40], who(), now
    st.order_no = 1 + (db.scalar(select(func.max(PlanStep.order_no)).where(PlanStep.execution_id == ex.id)) or 0)
    st.claim_key, st.claim_name, st.claim_at = "", "", None
    db.flush()
    if not rest and all(s in MADE for n, s in all_st.items() if n != st.n):
        finish(db, ex)
    if commit:
        db.commit()
    return warn


def _split_rest(db: Session, ex: PlanExecution, st: PlanStep, op: dict) -> list[int]:
    """Volta devolvida em parte: o que ficou no endereço (fora de bin, a conferir) vira um passo novo, com a 2ª perna dele se o
    passo passa pela área de espera. Os passos que tiram a bin aonde essas unidades voltam esperam por ele. Retorna os
    nº dos passos criados."""
    top = db.scalar(select(func.max(PlanStep.n)).where(PlanStep.execution_id == ex.id))
    pair = get_step(db, ex, st.view["pair"]) if st.view.get("pair") else None
    legs = [(st, {**op, "a": [op["a"][0], None]})]
    if pair is not None and pair.status not in MADE:
        legs.append((pair, next(o for o in pair.ops if o["t"] == "move")))
    todo = list(db.scalars(select(PlanStep).where(PlanStep.execution_id == ex.id, PlanStep.status.not_in(MADE), PlanStep.n != st.n)))
    made = []
    for src, o in legs:
        n = top + 1 + len(made)
        o = {k: v for k, v in o.items() if k not in ("rest", "q0", "frees")} | {"q": op["rest"]}
        view = {**src.view, "qty": op["rest"], "lines": [[N_("Falta devolver: o passo {n} levou {a} de {b} un."), {
            "n": st.n, "a": _n(op["q"]), "b": _n(_d(op["q"]) + _d(op["rest"]))}]], "pair": None}
        if src is st:
            view["src_bin"] = [N_("fora de bin"), {}]
        if len(legs) == 2:
            view["pair"] = top + 2 if not made else top + 1
        after = [st.n] if not made else sorted({made[0], *(x for x in src.after or [] if x != st.n)})
        db.add(PlanStep(execution_id=ex.id, n=n, view=view, ops=[o], after=after))
        for x in todo:
            if o["b"][1] is not None and any(y["t"] == "bins" and any(r[1] == o["b"][1] for r in y["rm"]) for y in x.ops):
                x.after = sorted({*(x.after or []), n})
        made.append(n)
    return made


def _resize(st: Optional[PlanStep], qty: Optional[Decimal]) -> None:
    """Quantidade do passo que traz de volta da espera (None = a do plano)."""
    if st is None:
        return
    ops = copy.deepcopy(st.ops)
    for o in ops:
        if o["t"] == "move":
            o.setdefault("q0", o["q"])
            o["q"] = o["q0"] if qty is None else str(qty)
            st.view = {**st.view, "qty": o["q"]}
    st.ops = ops


def _run_move(db: Session, ex: PlanExecution, o: dict, _x: dict) -> None:
    from services.arrange_walk import EMPTY_SIG

    (la, ua), (lb, ub), pid, q = o["a"], o["b"], o["pid"], _d(o["q"])
    a = _Loc(db, ex, la)
    b = a if la == lb else _Loc(db, ex, lb)
    a.take(pid, q, ua)
    if o.get("rest"):  # não estava lá: sai da bin (que fica livre) e continua no saldo, a conferir
        rest = _d(o["rest"])
        for u in [ua] if ua is not None else o.get("frees") or []:
            rest -= a._drop(a.bin(u), pid, rest)
    if a is not b:
        a.set_stock(pid, a.stock.get(pid, Decimal(0)) - q)
        b.set_stock(pid, b.stock.get(pid, Decimal(0)) + q)
        db.execute(update(StorageLocation).where(StorageLocation.id == lb, StorageLocation.arranged_sig == EMPTY_SIG)
                   .values(arranged_sig=None))
    b.put(pid, q, ub)
    a.save()
    if a is not b:
        b.save()


def _run_bins(db: Session, ex: PlanExecution, o: dict, _x: dict) -> None:
    locs = {lid: _Loc(db, ex, lid) for lid in {x[0] for x in [*o["rm"], *o["add"]]}}
    _reshape(locs, o)
    for loc in locs.values():
        loc.save()


def _run_set(db: Session, ex: PlanExecution, o: dict, _x: dict) -> None:
    from services.bin_content_service import refresh_contents

    loc = _Loc(db, ex, o["loc"])
    same = {str(p): _n(q) for p, q in loc.stock.items() if q > 0} == {p: _n(q) for p, q in o["stock"].items()}
    loc.bins = [{"uid": None, "type": t, "level": lv, "items": {int(p): _d(q) for p, q in items.items()} if same else {}}
                for t, lv, items in o["to"]]
    loc.save()
    if not same:  # o saldo mudou: distribui o de agora pelas bins do plano
        refresh_contents(db, [o["loc"]], force=True)


def _run_pol(db: Session, ex: PlanExecution, o: dict, _x: dict) -> None:
    from services.policy_service import get_policy
    from services.pool_rehome import move_zero_rows

    if o["to"] is not None:
        move_zero_rows(db, o["pid"], ex.branch_id, o["from"], o["to"])
    get_policy(db, ex.branch_id, o["pid"], create=True).default_location_id = o["to"]
    db.flush()


def _run_lv(db: Session, ex: PlanExecution, o: dict, _x: dict) -> None:
    from services.level_service import ensure_level
    from services.structure_service import recalc_capacities

    w, a, b, lv = o["key"]
    ensure_level(db, (ex.branch_id, w, a, b, lv)).height_cm = _d(o["to"]) if o["to"] is not None else None
    db.flush()
    recalc_capacities(db, {(ex.branch_id, w, a, b)})


def _run_recomp(db: Session, ex: PlanExecution, o: dict, x: dict) -> None:
    from services.recompose import _snapshot_bay, apply_changes, shape_now

    snap = _snapshot_bay(db, ex.branch_id, ex.warehouse_id, *o["bay"])
    was = shape_now(db, ex.branch_id, ex.warehouse_id, *o["bay"])
    stats, created = apply_changes(db, ex.branch_id, ex.warehouse_id, [o["change"]])
    if not stats["bays"]:
        raise Stale(_("A estante {a} não tem mais a estrutura do plano.", a="-".join(o["bay"])))
    after = _snapshot_bay(db, ex.branch_id, ex.warehouse_id, *o["bay"])
    x["recomp"] = {"before": [snap], "created": created, "stats": stats, "gain": o["change"].get("gain") or 0,
                   "shape": bay_shape(after), "was": was}


def _run_unrecomp(db: Session, ex: PlanExecution, o: dict, x: dict) -> None:
    from services.recompose import _snapshot_bay, restore

    snap = _snapshot_bay(db, ex.branch_id, ex.warehouse_id, *o["bay"])
    restore(db, ex.branch_id, ex.warehouse_id, o["data"])
    x["recomp"] = {"before": [snap], "created": {}, "stats": {"bays": 1, "levels_created": 0, "levels_removed": 0},
                   "gain": 0, "shape": bay_shape(_snapshot_bay(db, ex.branch_id, ex.warehouse_id, *o["bay"]))}


_RUN = {"move": _run_move, "bins": _run_bins, "set": _run_set, "pol": _run_pol, "lv": _run_lv, "recomp": _run_recomp,
        "unrecomp": _run_unrecomp, "bay": lambda *_a: None}


def _move_layout(db: Session, ex: PlanExecution, st: PlanStep, x: dict) -> None:
    """Depois da última estante de um grupo de corredores: a planta passa a mostrá-los no lugar novo."""
    was, now = _groups_done(db, ex, but=st.n), _groups_done(db, ex)
    if was == now:
        return
    lay = _check_layout(db, ex, was)
    x["layout"] = {"before": lay.data}
    lay.data = {**merged_layout(ex.data["layout"], now), **({"_prev": lay.data["_prev"]} if (lay.data or {}).get("_prev") else {})}
    db.flush()


def _final_defaults(db: Session, ex: PlanExecution, pids: set) -> None:
    """Depois da última movimentação de um SKU: o endereço padrão é o do plano (no meio do caminho, é onde há saldo)."""
    want = {int(p): l for p, l in ((ex.data or {}).get("pol") or {}).items() if int(p) in pids}
    if not want:
        return
    from services.stock_service import refresh_occupancy

    for pid, target in want.items():
        left = [s for s, ops in db.execute(select(PlanStep.status, PlanStep.ops).where(PlanStep.execution_id == ex.id))
                if s not in MADE and any(o["t"] == "move" and o["pid"] == pid for o in ops)]
        pol = _policy(db, ex, pid)
        if left or pol is None or pol.default_location_id == target:
            continue
        if db.scalar(select(StockItem.id).where(StockItem.product_id == pid, StockItem.location_id == target,
                                                StockItem.quantity > 0)) is None:
            continue  # uma parte ficou no caminho: vale onde o saldo está
        old, pol.default_location_id = pol.default_location_id, target
        db.flush()
        refresh_occupancy(db, [old, target])


# --------------------------------------------------------------------------- #
# Problema, pular e desfazer um passo
# --------------------------------------------------------------------------- #
def set_aside(db: Session, ex: PlanExecution, st: PlanStep, status: str, reason: str = "", note: str = "") -> None:
    """Marca o passo como pulado ou com problema, sem gravar nada no cadastro. Os que dependem dele ficam em espera."""
    if ex.status != "open":
        raise ValueError(_("Esta execução já foi encerrada."))
    if st.status in MADE:
        raise ValueError(_("Este passo já foi feito."))
    st.status, st.reason, st.note = status, reason if reason in REASONS else "", note.strip()[:300]
    st.done_by, st.done_at = who(), datetime.now()
    st.claim_key, st.claim_name, st.claim_at = "", "", None
    db.commit()


def retry(db: Session, ex: PlanExecution) -> int:
    """Os passos pulados e com problema voltam para a lista."""
    n = db.execute(update(PlanStep).where(PlanStep.execution_id == ex.id, PlanStep.status.in_(("skipped", "problem")))
                   .values(status="pending").execution_options(synchronize_session=False)).rowcount
    db.commit()
    return n


def undo_step(db: Session, ex: PlanExecution, st: PlanStep) -> None:
    """Desfaz um passo feito: o cadastro volta ao que era antes dele. ValueError se outro passo já contou com ele ou se
    algo mudou depois."""
    from services.apply_log import capture, restore, state_conflicts

    if ex.status != "open":
        raise ValueError(_("Esta execução já foi encerrada."))
    if st.status not in MADE:
        raise ValueError(_("Este passo ainda não foi feito."))
    used = [n for n, s, after in db.execute(select(PlanStep.n, PlanStep.status, PlanStep.after)
                                            .where(PlanStep.execution_id == ex.id)) if s in MADE and st.n in (after or [])]
    if used:
        raise ValueError(_("O(s) passo(s) {v} contaram com este: desfaça-os primeiro.", v=", ".join(map(str, sorted(used)))))
    ch = st.changes or {}
    rest = set(ch.get("rest") or [])  # os passos do que faltava devolver (nenhum feito: eles dependem deste)
    if "locs" in ch:
        lids = [int(i) for i in ch["locs"]]
        bad = state_conflicts(db, ch, capture(db, ex.branch_id, (lids, [int(p) for p in ch["pol"]], [int(i) for i in ch["lv"]])))
        if bad:
            raise ValueError(_("Não dá para desfazer este passo: {v} mudou depois dele. Desfaça antes os passos mais recentes.",
                               v=", ".join(bad[:6])))
    if "recomp" in ch:
        from services.recompose import _snapshot_bay
        from services.recompose import restore as restore_bay

        s0 = ch["recomp"]["before"][0]
        if bay_shape(_snapshot_bay(db, ex.branch_id, ex.warehouse_id, s0["aisle"], s0["bay"])) != ch["recomp"]["shape"]:
            raise ValueError(_("A estrutura ou os vãos da estante {a} mudaram depois do plano.", a=f"{s0['aisle']}-{s0['bay']}"))
        restore_bay(db, ex.branch_id, ex.warehouse_id, ch["recomp"])
    if "layout" in ch:
        lay = _check_layout(db, ex, _groups_done(db, ex))
        lay.data = {**merged_layout(ex.data["layout"], _groups_done(db, ex, but=st.n)),
                    **({"_prev": lay.data["_prev"]} if (lay.data or {}).get("_prev") else {})}
    if "locs" in ch:
        db.flush()
        restore(db, ex.branch_id, ch)
    if ch.get("bins"):
        ex.bins = {**ex.bins, **ch["bins"]}
    if st.status == "partial" and st.view.get("pair"):
        _resize(get_step(db, ex, st.view["pair"]), None)
    if rest:
        for x in db.scalars(select(PlanStep).where(PlanStep.execution_id == ex.id, PlanStep.n.not_in(rest))):
            if rest & set(x.after or []):
                x.after = [n for n in x.after if n not in rest]
        db.execute(delete(PlanStep).where(PlanStep.execution_id == ex.id, PlanStep.n.in_(rest)))
    st.status, st.changes, st.found_qty, st.reason, st.note = "pending", None, None, "", ""
    st.done_key, st.done_by, st.done_at, st.order_no = "", "", None, 0
    db.commit()


# --------------------------------------------------------------------------- #
# Reserva: cada aparelho com um passo
# --------------------------------------------------------------------------- #
def _cut() -> datetime:
    return datetime.now() - timedelta(minutes=CLAIM_MIN)


def claim(db: Session, ex: PlanExecution, n: int, key: str) -> bool:
    """Reserva (ou renova) o passo para o aparelho. Falso se está com outro. Um aparelho segura um passo por vez."""
    now = datetime.now()
    hit = db.execute(update(PlanStep).where(
        PlanStep.execution_id == ex.id, PlanStep.n == n, PlanStep.status.not_in(MADE),
        or_(PlanStep.claim_key == "", PlanStep.claim_key == key, PlanStep.claim_at.is_(None), PlanStep.claim_at < _cut()))
        .values(claim_key=key[:40], claim_name=who(), claim_at=now).execution_options(synchronize_session=False)).rowcount
    if hit:
        release(db, ex, key, but=n)
    db.commit()
    return bool(hit)


def release(db: Session, ex: PlanExecution, key: str, but: Optional[int] = None) -> None:
    q = update(PlanStep).where(PlanStep.execution_id == ex.id, PlanStep.claim_key == key[:40])
    if but is not None:
        q = q.where(PlanStep.n != but)
    db.execute(q.values(claim_key="", claim_name="", claim_at=None).execution_options(synchronize_session=False))
    db.commit()


def taken(st, key: str) -> bool:
    """O passo está reservado para outro aparelho."""
    return bool(st.claim_key) and st.claim_key != key and st.claim_at is not None and st.claim_at >= _cut()


def next_step(db: Session, ex: PlanExecution, key: str) -> Optional[int]:
    """Reserva para o aparelho o 1º passo livre: a fazer, sem depender de ninguém e sem estar com outra pessoa."""
    rows = db.execute(select(PlanStep.n, PlanStep.status, PlanStep.after, PlanStep.claim_key, PlanStep.claim_at)
                      .where(PlanStep.execution_id == ex.id).order_by(PlanStep.n)).all()
    st = {r.n: r.status for r in rows}
    free = [r for r in rows if r.status == "pending" and not waiting(st, r)]
    for r in sorted(free, key=lambda r: (r.claim_key != key, r.n)):
        if not taken(r, key) and claim(db, ex, r.n, key):
            return r.n
    release(db, ex, key)
    return None


# --------------------------------------------------------------------------- #
# O que a tela mostra
# --------------------------------------------------------------------------- #
def overview(db: Session, ex: PlanExecution, key: str = "", steps: bool = True) -> dict:
    """Contagens, quem está com qual passo, o que está na espera e, com `steps`, a lista dos passos (sem conferir o
    cadastro). `blocked` = os passos a fazer que dependem de um pulado ou com problema."""
    rows = list(db.scalars(select(PlanStep).where(PlanStep.execution_id == ex.id).order_by(PlanStep.n)
                           .execution_options(populate_existing=True)))
    st = {r.n: r.status for r in rows}
    held: set[int] = set()
    count = {k: 0 for k in STEP_STATUS}
    out, people, staging, last = [], [], [], (0, None)
    for r in rows:
        count[r.status] += 1
        v = r.view
        if r.status == "pending" and any(st.get(n) in ("skipped", "problem") or n in held for n in r.after or []):
            held.add(r.n)
        who_ = (r.claim_name or _("outra pessoa")) if taken(r, key) else ""
        if who_ and r.status not in MADE:
            people.append({"name": who_, "n": r.n})
        if v.get("pair") and v["pair"] > r.n and r.status in MADE and st.get(v["pair"]) not in MADE:
            staging.append({"n": r.n, "sku": v.get("sku") or "", "qty": _n(r.found_qty or v["qty"]), "from": v["src"]})
        if key and r.done_key == key and r.status in MADE:
            last = max(last, (r.order_no, r.n))
        if steps:
            out.append({"n": r.n, "group": line(v.get("group")), "action": _(v["action"]), "sku": v.get("sku") or "",
                        "src": v.get("src") or "", "dst": v.get("dst") or "", "qty": _n(v["qty"]) if v.get("qty") else "",
                        "lines": [line(x) for x in v.get("lines") or []], "alert": v.get("alert") or "", "status": r.status,
                        "label": _("em espera") if r.n in held else _(STEP_STATUS[r.status]), "held": r.n in held,
                        "wait": waiting(st, r) if r.status not in MADE else [], "why": problem_text(r), "with": who_})
    return {"id": ex.id, "status": ex.status, "total": len(rows), "count": {**count, "blocked": len(held)},
            "made": count["done"] + count["partial"], "steps": out, "people": people, "apply_id": ex.apply_id,
            "staging": staging, "last": last[1]}


def problem_text(st: PlanStep) -> str:
    if st.status == "partial":
        return _("{found} de {plan} un.: o resto ficou no saldo da origem, a conferir", found=_n(st.found_qty),
                 plan=_n(st.view.get("qty")))
    if st.status == "problem":
        return " · ".join(x for x in (_(REASONS[st.reason]) if st.reason in REASONS else "", st.note) if x)
    return ""


def step_view(db: Session, ex: PlanExecution, st: PlanStep, key: str = "") -> dict:
    """O passo como a tela mostra, com o nº de cada bin como está agora no cadastro e o que mudou depois do plano."""
    v = st.view
    all_st = statuses(db, ex)
    stale = warn = ""
    have = None
    if st.status not in MADE:
        try:
            warn = check(db, ex, st)
        except Stale as e:
            stale = str(e)
        mv = [o for o in st.ops if o["t"] == "move"]
        if len(mv) == 1:
            have = db.scalar(select(StockItem.quantity).where(StockItem.product_id == mv[0]["pid"],
                                                              StockItem.location_id == mv[0]["a"][0])) or Decimal(0)
    tags = _tags(db, ex, [o[k] for o in st.ops if o["t"] == "move" for k in ("a", "b")])
    mv = next((o for o in st.ops if o["t"] == "move"), None)
    wait = waiting(all_st, st)
    return {"n": st.n, "group": line(v.get("group")), "action": _(v["action"]), "tone": v.get("tone") or "secondary",
            "src": v.get("src") or "", "dst": v.get("dst") or "",
            "src_bin": line(v.get("src_bin")) or (tags.get(tuple(mv["a"])) if mv else "") or v.get("src_tag") or "",
            "dst_bin": line(v.get("dst_bin")) or (tags.get(tuple(mv["b"])) if mv else "") or v.get("dst_tag") or "",
            "sku": v.get("sku") or "", "name": v.get("name") or "", "qty": _n(v["qty"]) if v.get("qty") else "",
            "qty_raw": float(v["qty"]) if v.get("qty") else None, "have": float(have) if have is not None else None,
            "lines": [line(x) for x in v.get("lines") or []], "alert": v.get("alert") or "", "after": st.after or [],
            "wait": wait, "status": st.status, "label": _(STEP_STATUS[st.status]), "why": problem_text(st), "stale": stale,
            "warn": warn, "partial_ok": mv is not None and len([o for o in st.ops if o["t"] == "move"]) == 1,
            "by": st.done_by, "with": (st.claim_name or _("outra pessoa")) if taken(st, key) else ""}


def _tags(db: Session, ex: PlanExecution, places: list) -> dict[tuple, str]:
    """{(endereço, bin): "CX-M #2"} pelas bins de agora."""
    codes = {t.id: t.code for t in db.scalars(select(BinType))} if places else {}
    out = {}
    for lid, uid in places:
        if uid is None:
            continue
        seq: dict[int, int] = {}
        for u, t, lv in (ex.bins or {}).get(str(lid)) or []:
            seq[t] = seq.get(t, 0) + 1
            if u == uid:
                out[(lid, uid)] = f"{codes.get(t, t)} #{seq[t]}" + (f" ↳{lv}" if lv else "")
    return out


# --------------------------------------------------------------------------- #
# Terminar
# --------------------------------------------------------------------------- #
def _merge(steps: list) -> tuple[dict, bool]:
    """As mudanças dos passos numa só (formato de apply_log.diff) e se elas se encaixam: falso quando algo de fora mudou um
    endereço entre dois passos (desfazer tudo apagaria essa mudança)."""
    out: dict = {"locs": {}, "occ": {}, "pol": {}, "pol_new": [], "lv": {}, "lv_new": []}
    fits = True
    for st in steps:
        ch = st.changes or {}
        for lid, c in (ch.get("locs") or {}).items():
            cur = out["locs"].get(lid)
            if cur is None:
                out["locs"][lid] = {"before": c["before"], "after": c["after"]}
            else:
                fits = fits and cur["after"] == c["before"]
                cur["after"] = c["after"]
        for lid, o in (ch.get("occ") or {}).items():
            if lid in out["occ"]:  # mudou e voltou: como antes
                del out["occ"][lid]
            else:
                out["occ"][lid] = o
        for k in ("pol", "lv"):
            for i, (b, a) in (ch.get(k) or {}).items():
                if i in out[k]:
                    fits = fits and out[k][i][1] == b
                    out[k][i] = [out[k][i][0], a]
                else:
                    out[k][i] = [b, a]
        for k in ("pol_new", "lv_new"):
            out[k] = sorted(set(out[k]) | set(ch.get(k) or []), key=int)
    out["locs"] = {i: c for i, c in out["locs"].items() if c["before"] != c["after"]}
    for k in ("pol", "lv"):
        out[k] = {i: v for i, v in out[k].items() if v[0] != v[1] or i in out[k + "_new"]}
    return out, fits


def finish(db: Session, ex: PlanExecution) -> None:
    """Encerra a execução (sem commit): o que foi feito vira uma aplicação e/ou uma recomposição, para desfazer de uma vez."""
    from services.apply_log import capture, create_log

    steps = list(db.scalars(select(PlanStep).where(PlanStep.execution_id == ex.id, PlanStep.status.in_(MADE))
                            .order_by(PlanStep.order_no)))
    total = db.scalar(select(func.count(PlanStep.id)).where(PlanStep.execution_id == ex.id))
    data = dict(ex.data or {})
    full = len(steps) == total
    if data.get("source") and any(st.status == "partial" and not (st.changes or {}).get("rest") for st in steps):
        full = False  # volta devolvida em parte antes de o sistema criar o passo do que falta
    ex.status = "done" if full else ("closed" if steps else "cancelled")
    ex.closed_at = datetime.now()
    db.execute(update(PlanStep).where(PlanStep.execution_id == ex.id).values(claim_key="", claim_name="", claim_at=None)
               .execution_options(synchronize_session=False))
    merged, fits = _merge(steps)
    src = data.get("source") or {}
    if full and src:  # a volta inteira: o que ela desfez deixa de valer
        _source_undone(db, ex, src)
    elif any(merged[k] for k in ("locs", "pol", "lv")):
        log = create_log(db, ex.kind, ex.branch_id, data.get("scope") or [int(i) for i in merged["locs"]], None,
                         capture(db, ex.branch_id), merged if fits else None, ex.run_id, ex.title,
                         measured_before=data.get("measured") or {}, changed=merged)
        ex.apply_id = log.id
    recs = [st.changes["recomp"] for st in steps if (st.changes or {}).get("recomp")]
    if recs and not (full and src):
        from models import RecompositionLog

        created: dict = {}
        for r in recs:
            created.update(r["created"])
        summary = {k: sum(r["stats"][k] for r in recs) for k in ("bays", "levels_created", "levels_removed")}
        rl = RecompositionLog(branch_id=ex.branch_id, warehouse_id=ex.warehouse_id, data={
            "before": [b for r in recs for b in r["before"]], "created": created,
            "summary": {**summary, "gain": sum(r["gain"] for r in recs)}})
        db.add(rl)
        db.flush()
        data["recomp_log"] = rl.id
    if any((st.changes or {}).get("layout") for st in steps):
        from services.branch_layout import get_layout

        lay = get_layout(db, ex.branch_id, ex.warehouse_id)
        if lay is not None:
            now = {k: v for k, v in lay.data.items() if k != "_prev"}
            lay.data = now if full and src else {**now, "_prev": data["layout"]["from"]}
    ex.data = data
    db.flush()


def _source_undone(db: Session, ex: PlanExecution, src: dict) -> None:
    from models import RecompositionLog

    log = db.get(OptimizationApply, src["apply"]) if src.get("apply") else None
    if log is not None:
        log.undone, log.undone_at, log.undone_by = True, datetime.now(), who()
        new = [db.get(ShelfLevel, int(i)) for i in (log.changes or {}).get("lv_new") or []]
        if any(new):  # níveis que só existiam por causa do plano
            from services.level_service import drop_unused_levels

            drop_unused_levels(db, [(x.branch_id, x.warehouse_id, x.aisle, x.bay, x.level) for x in new if x is not None])
    rl = db.get(RecompositionLog, src["recomp"]) if src.get("recomp") else None
    if rl is not None:
        rl.undone = True


def close(db: Session, ex: PlanExecution) -> None:
    """Encerra antes do fim: os passos feitos valem, os outros não são mais executados."""
    if ex.status != "open":
        raise ValueError(_("Esta execução já foi encerrada."))
    finish(db, ex)
    db.commit()


def run_batch(db: Session, ex: PlanExecution, seconds: float = 2.0) -> tuple[int, str]:
    """Aponta como feitos os passos seguintes, na ordem, por até `seconds` (quem executou pelo papel, no Excel ou PDF).
    Para no primeiro que não pode ser gravado. Retorna (quantos fez, motivo de parar ou "")."""
    import time

    t0, made = time.monotonic(), 0
    for n in list(db.scalars(select(PlanStep.n).where(PlanStep.execution_id == ex.id, PlanStep.status == "pending")
                             .order_by(PlanStep.n))):
        st = get_step(db, ex, n)
        if waiting(statuses(db, ex), st):
            continue  # depende de um pulado ou com problema
        if taken(st, ""):
            return made, _("O passo {n} está com {who}.", n=n, who=st.claim_name or _("outra pessoa"))
        try:
            do(db, ex, st, commit=False)
        except ValueError as e:
            db.rollback()
            return made, _("Passo {n}: {why}", n=n, why=str(e))
        db.commit()
        made += 1
        if time.monotonic() - t0 > seconds:
            break
        ex = lock(db, ex.id)
    return made, ""


# --------------------------------------------------------------------------- #
# Voltar passo a passo
# --------------------------------------------------------------------------- #
def back_blocker(db: Session, ex: PlanExecution) -> str:
    """Motivo para não poder voltar esta execução passo a passo ("" = pode)."""
    from models import RecompositionLog
    from services.apply_log import blocker, conflicts

    if ex.status not in ("done", "closed"):
        return _("Só uma execução terminada pode ser desfeita passo a passo.")
    if (ex.data or {}).get("source") and ex.status == "done":
        return _("Esta execução já é a volta de outra.")
    log = db.get(OptimizationApply, ex.apply_id) if ex.apply_id else None
    if log is not None:
        why = blocker(db, log)
        if why:
            return why
        bad = conflicts(db, log)
        if bad:
            return _("Não dá para voltar passo a passo: {v} mudou depois da execução.", v=", ".join(bad[:8]) + ("…" if len(bad) > 8 else ""))
    rl = db.get(RecompositionLog, ex.data["recomp_log"]) if (ex.data or {}).get("recomp_log") else None
    if rl is not None and rl.undone:
        return _("A recomposição desta execução já foi desfeita.")
    return running_over(db, ex.branch_id, ex.touches or [])


def start_back(db: Session, ex: PlanExecution) -> PlanExecution:
    """Cria a execução que desfaz esta, passo a passo, na ordem contrária."""
    from services.apply_log import capture, measure
    from services.plan_steps import reverse_steps

    why = back_blocker(db, ex)
    if why:
        raise ValueError(why)
    _link_old(db, ex)  # a volta segue as mesmas dependências, ao contrário
    db.flush()
    made = list(db.scalars(select(PlanStep).where(PlanStep.execution_id == ex.id, PlanStep.status.in_(MADE))
                           .order_by(PlanStep.order_no.desc())))
    data: dict = {"source": {"execution": ex.id, "apply": ex.apply_id, "recomp": (ex.data or {}).get("recomp_log")},
                  "scope": (ex.data or {}).get("scope") or []}
    if _pool_prm(db, ex):
        data["pool"] = _pool_prm(db, ex)
    if ex.apply_id:
        data["measured"] = measure(db, capture(db, ex.branch_id), data["scope"])
        log = db.get(OptimizationApply, ex.apply_id)
        moved = {o["pid"] for st in made for o in st.ops if o["t"] == "move"}
        now = {str(p): l for ch in _chunks(moved) for p, l in db.execute(
            select(StockPolicy.product_id, StockPolicy.default_location_id)
            .where(StockPolicy.branch_id == ex.branch_id, StockPolicy.product_id.in_(ch)))}
        now.update({p: b for p, (b, _a) in log.changes["pol"].items()})
        data["pol"] = {p: l for p, l in now.items() if l is not None}
    if (ex.data or {}).get("layout"):
        lay = ex.data["layout"]
        done = _groups_done(db, ex)
        data["layout"] = {"from": merged_layout(lay, done), "to": lay["from"], "groups": [lay["groups"][i] for i in sorted(done)]}
        regroup = {g: i for i, g in enumerate(sorted(done))}
    else:
        regroup = {}
    steps = reverse_steps(made, regroup)
    return create(db, "rollback", ex.branch_id, steps, ex.touches or [], ex.bins, data, ex.warehouse_id,
                  title=_("Volta da execução nº {n}", n=ex.id) + (f" · {ex.title}" if ex.title else ""))
