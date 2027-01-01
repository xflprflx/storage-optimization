"""Andamento e comandos de um cálculo do motor exato que roda em segundo plano (services/calc_jobs).

O motor publica aqui em que etapa está, o melhor valor e o limite provado; a tela lê (`status`) e manda avançar a etapa,
terminar agora ou cancelar. O controle fica num ContextVar: sem cálculo em segundo plano, `current()` é None e o motor
funciona como sempre."""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Callable, Optional

_CURRENT: ContextVar[Optional["Control"]] = ContextVar("nk_solve_control", default=None)


class Cancelled(BaseException):
    """O usuário cancelou o cálculo (BaseException: nenhum `except Exception` do caminho engole)."""


class Control:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.mode = "prep"  # "prep" (heurística e montagem) | "stages" (critério a critério) | "parts" (por partes)
        self.group = (0, 0)  # pool atual e total de pools da rodada
        self.stages: list[dict] = []
        self.cur = -1
        self.seq = 0  # muda a cada etapa: um clique atrasado em "Avançar" não pula a etapa seguinte
        self.skip = self.finish = self.cancel = False
        self.skipped = False  # alguma etapa foi interrompida pelo usuário
        self.solver = None
        self.improved_at: Optional[float] = None
        self._show: Callable = lambda _c, v: v

    # ---- o motor ----
    @property
    def interrupted(self) -> bool:
        return self.skipped or self.finish

    def check(self) -> None:
        if self.cancel:
            raise Cancelled()

    def prepare(self, i: int, n: int) -> None:
        with self.lock:
            self.group, self.mode, self.stages, self.cur = (i, n), "prep", [], -1
        self.check()

    def begin(self, names: list, show: Callable, heur: dict, mode: str = "stages") -> None:
        """`show(critério, valor do modelo)` -> valor na unidade da tela; `heur` = valores da heurística, já nela."""
        with self.lock:
            self.mode, self.cur, self._show, self.improved_at = mode, -1, show, None
            self.stages = [{"criterion": c, "state": "todo", "value": None, "bound": None, "heur": heur.get(c)} for c in names]

    def start_stage(self, i: int, solver) -> None:
        with self.lock:
            self.cur, self.skip = i, False
            self.seq += 1
            self.solver = solver
            self.stages[i].update(state="run")
            self.improved_at = None
            if self.finish or self.cancel:  # pedido feito entre uma etapa e outra
                self._halt()

    def watch(self, solver) -> None:
        """Um solver sem etapa na tela (partes, conferência): só terminar e cancelar o param."""
        with self.lock:
            self.solver = solver
            if self.finish or self.cancel:
                self._halt()

    def solution(self, value: float, bound: Optional[float] = None) -> None:
        st = self.stages[self.cur] if 0 <= self.cur < len(self.stages) else None
        if st is None:
            return
        st["value"] = self._show(st["criterion"], value)
        if bound is not None:
            st["bound"] = self._show(st["criterion"], bound)
        self.improved_at = time.monotonic()
        if self.skip and self.cur == 0 and self.solver is not None:  # avançar pedido antes da 1ª solução
            self._halt()

    def bound(self, value: float) -> None:
        if 0 <= self.cur < len(self.stages):
            st = self.stages[self.cur]
            st["bound"] = self._show(st["criterion"], value)

    def end_stage(self, value: Optional[float], optimal: bool) -> bool:
        """Fecha a etapa. Retorna se foi o usuário que a interrompeu."""
        with self.lock:
            st = self.stages[self.cur]
            stopped = not optimal and (self.skip or self.finish)
            st["state"] = "optimal" if optimal else ("skipped" if stopped else "best")
            if value is not None:
                st["value"] = self._show(st["criterion"], value)
            self.skipped |= stopped
            self.solver, self.skip = None, False
        self.check()
        return stopped

    # ---- a tela ----
    def _halt(self) -> None:
        """Para o solver em andamento. Repete até ele parar: um pedido feito antes de a busca abrir se perderia."""
        solver = self.solver
        if solver is None:
            return

        def work() -> None:
            while self.solver is solver:
                solver.StopSearch()
                time.sleep(0.1)
        threading.Thread(target=work, daemon=True).start()

    def press(self, what: str, seq: Optional[int] = None) -> bool:
        with self.lock:
            if what == "skip":
                if self.mode != "stages" or self.cur < 0 or self.solver is None or (seq is not None and seq != self.seq):
                    return False
                self.skip = True
                if self.cur == 0 and self.stages[0]["value"] is None:
                    return True  # sem nenhuma solução ainda não há o que fixar: avança assim que achar a 1ª
            elif what == "finish":
                self.finish = True
            elif what == "cancel":
                self.cancel = True
            else:
                return False
            self._halt()
        return True

    def status(self) -> dict:
        with self.lock:
            return {"mode": self.mode, "group": self.group[0], "groups": self.group[1], "stages": [dict(s) for s in self.stages],
                    "cur": self.cur, "seq": self.seq, "skipping": self.skip, "finishing": self.finish, "cancelling": self.cancel,
                    "can_skip": self.mode == "stages" and self.solver is not None and not (self.skip or self.finish or self.cancel),
                    "idle": None if self.improved_at is None else round(time.monotonic() - self.improved_at, 1)}


def current() -> Optional[Control]:
    return _CURRENT.get()


@contextmanager
def use(ctl: Control):
    t = _CURRENT.set(ctl)
    try:
        yield ctl
    finally:
        _CURRENT.reset(t)


def check() -> None:
    ctl = _CURRENT.get()
    if ctl is not None:
        ctl.check()


def finished() -> bool:
    """O usuário pediu para terminar agora: nada mais é calculado, fica o melhor que já há."""
    ctl = _CURRENT.get()
    return ctl is not None and ctl.finish


def release(db) -> None:
    """Antes de um cálculo longo em segundo plano: grava o que a preparação recalculou (capacidades, conteúdo presumido) e
    fecha a transação, para o resto do sistema poder gravar enquanto o motor trabalha."""
    if _CURRENT.get() is not None:
        db.commit()
