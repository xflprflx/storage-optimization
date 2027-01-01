"""Um compartimento por endereço: a bin que é divisão de outra (compartimento) é uma posição própria, então um endereço
pode ter no máximo UMA, de qualquer tipo de compartimento. Bins inteiras podem repetir.

O cadastro, o mapa e a importação não deixam passar de uma. O endereço que já está com mais de uma continua editável (sem
aumentar) e aparece no aviso da otimização e no filtro da lista de endereços. As otimizações usam uma por endereço."""
from __future__ import annotations

from typing import Iterable, Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from models import BinType, LocationBin, StorageLocation
from services.i18n import _

CHUNK = 900


def is_fraction_sql():
    """BinType.is_fraction numa consulta."""
    one = lambda c: func.coalesce(c, 1)  # noqa: E731
    return BinType.parent_id.is_not(None) & (one(BinType.div_w) * one(BinType.div_l) > 1)


def fraction_ids(db: Session) -> set[int]:
    return set(db.scalars(select(BinType.id).where(is_fraction_sql())))


def count(cfg: dict, fractions: Optional[Iterable[int]]) -> int:
    """Compartimentos em {tipo: quantidade}."""
    return sum(n for t, n in cfg.items() if n > 0 and t in fractions) if fractions else 0


def as_cfg(rows: Iterable[tuple]) -> dict[int, int]:
    """{tipo: quantidade} de linhas (tipo, quantidade, ...), somando os níveis."""
    out: dict[int, int] = {}
    for r in rows:
        out[r[0]] = out.get(r[0], 0) + r[1]
    return out


def current(db: Session, location_ids: Iterable[int], fractions: set) -> dict[int, int]:
    """{endereço: compartimentos hoje}."""
    ids, out = list(location_ids), {}
    for i in range(0, len(ids) if fractions else 0, CHUNK):
        out.update(db.execute(select(LocationBin.location_id, func.sum(LocationBin.quantity))
                              .where(LocationBin.location_id.in_(ids[i:i + CHUNK]), LocationBin.bin_type_id.in_(fractions))
                              .group_by(LocationBin.location_id)).tuples().all())
    return out


def refused(before: int, after: int) -> bool:
    """A mudança deixa mais de um compartimento no endereço? O que já estava repetido pode ficar igual ou diminuir."""
    return after > max(1, before)


def message(address: str, n: int) -> str:
    return _("Cada endereço pode ter só uma bin que é compartimento de outra: {address} ficaria com {n}. Use um endereço "
             "para cada compartimento.", address=address or _("o endereço"), n=n)


def problem(db: Session, address: str, rows: Iterable[tuple], location_id: Optional[int] = None) -> Optional[str]:
    """Erro ao gravar `rows` [(tipo, quantidade, ...)] no endereço, ou None."""
    fr = fraction_ids(db)
    n = count(as_cfg(rows), fr)
    if n <= 1:
        return None
    return message(address, n) if refused(current(db, [location_id], fr).get(location_id, 0) if location_id else 0, n) else None


def repeated_ids():
    """Consulta: endereços com mais de um compartimento."""
    return (select(LocationBin.location_id).join(BinType, BinType.id == LocationBin.bin_type_id).where(is_fraction_sql())
            .group_by(LocationBin.location_id).having(func.sum(LocationBin.quantity) > 1))


def repeated(db: Session, location_ids: Iterable[int]) -> list[tuple[str, int]]:
    """[(endereço, compartimentos)] dos que têm mais de um, entre estes endereços."""
    from services.layout_service import natural_key

    now = {lid: n for lid, n in current(db, location_ids, fraction_ids(db)).items() if n > 1}
    ids, out = list(now), []
    for i in range(0, len(ids), CHUNK):
        out += [(a, int(now[lid])) for lid, a in db.execute(
            select(StorageLocation.id, StorageLocation.address).where(StorageLocation.id.in_(ids[i:i + CHUNK])))]
    return sorted(out, key=lambda x: natural_key(x[0]))


def lock_extra(bins: Iterable, fractions: set) -> None:
    """Pool: em cada endereço, só um compartimento recebe SKU no plano (o que já guarda algo, na ordem do nº). Os outros
    ficam travados e marcados (`extra`): o que há neles sai para outra bin, se houver lugar."""
    by: dict[int, list] = {}
    for b in bins:
        if b.type_id in fractions and b.location_id is not None:
            by.setdefault(b.location_id, []).append(b)
    for lst in by.values():
        lst.sort(key=lambda b: (not b.locked, not b.orig, b.type_id, b.seq, b.id))
        for b in lst[1:]:
            if not b.locked:
                b.locked = b.extra = True
