"""Resultados das rodadas de otimização (Por endereço e Pool) guardados na memória do servidor, para o "Aplicar"
gravar exatamente o plano que está na tela, sem rodar a otimização de novo.

Cada rodada ganha um token (vai no formulário do Aplicar) com: o tipo ("address" | "pool"), os endereços do escopo, os
resultados e o carimbo do conteúdo dos dados que a otimização lê (services/data_stamp). Ao aplicar, se os dados mudaram
depois que a rodada começou, o plano guardado não vale mais: a tela pede para otimizar de novo.
Vale para um processo do servidor (como as tarefas em segundo plano); guarda as últimas MAX rodadas por TTL segundos.
"""
from __future__ import annotations

import secrets
import threading
import time
from typing import Optional

TTL = 3600
MAX = 8
_STORE: dict[str, dict] = {}
_LOCK = threading.Lock()


def stamp(db) -> tuple:
    """Carimbo dos dados que a otimização lê (o mesmo do cache do solver)."""
    from services.or_engine import _fingerprint

    return _fingerprint(db)


def inputs(db) -> dict:
    """O estado dos dados para tirar ANTES de rodar e passar ao `save`: o carimbo sem as tabelas que a própria rodada
    grava (capacidade recalculada e distribuição presumida do saldo nas bins) e, delas, só o que as pessoas informaram
    (limites manuais e conteúdo conferido das bins)."""
    from services.data_stamp import digest, informed

    return {"stamp": digest(db, derived=False), "informed": informed(db)}


def _unchanged(db, before: dict, now: tuple) -> bool:
    from services.data_stamp import same_informed

    return set(before["stamp"]) <= set(now) and same_informed(db, before["informed"])


def save(db, kind: str, ids: list[int], results, before: Optional[dict] = None, **extra) -> str:
    """Guarda a rodada e devolve o token. `before` = `inputs(db)` de antes de rodar: se alguém mudou os dados enquanto o
    solver trabalhava, a rodada já nasce desatualizada."""
    token = secrets.token_hex(8)
    now_ = stamp(db)
    if before is not None and not _unchanged(db, before, now_):
        now_ = ("changed while running",)
    with _LOCK:
        now = time.monotonic()
        for k in [k for k, v in _STORE.items() if now - v["t"] > TTL]:
            _STORE.pop(k, None)
        while len(_STORE) >= MAX:
            _STORE.pop(min(_STORE, key=lambda k: _STORE[k]["t"]))
        _STORE[token] = {"kind": kind, "ids": sorted(ids), "results": results, "stamp": now_, "t": now, **extra}
    return token


def load(db, token: str, kind: str, ids: list[int]) -> tuple[Optional[dict], str]:
    """(rodada, "") ou (None, motivo) — expirada, de outro escopo ou com os dados mudados depois dela."""
    from services.i18n import _

    with _LOCK:
        e = _STORE.get(token or "")
    if e is None or time.monotonic() - e["t"] > TTL:
        return None, _("O resultado desta otimização expirou (o servidor guarda as últimas rodadas por 1 hora): "
                       "otimize de novo e aplique.")
    if e["kind"] != kind or e["ids"] != sorted(ids):
        return None, _("O escopo mudou depois desta otimização: otimize de novo e aplique.")
    if e["stamp"] != stamp(db):
        return None, _("Os dados (saldos, bins, níveis ou cadastros) mudaram depois desta otimização: otimize de novo "
                       "para aplicar um plano atualizado.")
    return e, ""


def drop(token: str) -> None:
    with _LOCK:
        _STORE.pop(token or "", None)
