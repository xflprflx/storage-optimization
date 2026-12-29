"""Telas de listagem não fazem uma consulta por linha (N+1): o número de consultas não cresce com os dados."""
from decimal import Decimal

from sqlalchemy import event


def _queries(client, url: str) -> int:
    from database import engine

    client.get(url)  # a sessão é renovada a cada 10 minutos: essa consulta a mais não entra na conta
    n = [0]

    def count(*_a, **_k):
        n[0] += 1

    event.listen(engine, "before_cursor_execute", count)
    try:
        assert client.get(url).status_code == 200
    finally:
        event.remove(engine, "before_cursor_execute", count)
    return n[0]


def _add_bays(db, br, wh, bt, start: int, n: int) -> None:
    from models import LocationBin, StorageLocation

    for i in range(start, start + n):
        loc = StorageLocation(branch_id=br.id, warehouse_id=wh.id, aisle="QC", bay=f"{i:02d}", level="1",
                              address=f"QC-{i:02d}-1")
        db.add(loc)
        db.flush()
        db.add(LocationBin(location_id=loc.id, bin_type_id=bt.id, quantity=1))
    db.commit()


def test_levels_page_does_not_grow_with_rows(client, db):
    from models import BinType, Branch, Warehouse

    br = Branch(code="QCF", name="Filial QC", unitization="off")
    wh = Warehouse(code="QCW", name="Armazém QC")
    br.warehouses.append(wh)
    bt = BinType(code="QCB", name="bin QC", height=Decimal(20), width=Decimal(30), length=Decimal(40))
    db.add_all([br, bt])
    db.commit()
    url = f"/levels?branch_id={br.id}&warehouse_id={wh.id}"
    _add_bays(db, br, wh, bt, 0, 5)
    client.get(url)  # primeira visita cria os níveis
    few = _queries(client, url)
    _add_bays(db, br, wh, bt, 5, 25)
    client.get(url)
    many = _queries(client, url)
    assert many == few, (few, many)


def test_structure_kinds_page_does_not_grow_with_rows(client, db):
    from models import StructureKind, StructureKindPiece, StructurePiece

    piece = StructurePiece(code="QCP", name="peça QC")
    db.add(piece)
    db.flush()

    def add(n0, n):
        for i in range(n0, n0 + n):
            db.add(StructureKind(name=f"QC tipo {i:02d}", pieces=[StructureKindPiece(piece_id=piece.id, qty=2, per="bay")]))
        db.commit()

    add(0, 2)
    few = _queries(client, "/structure-kinds?q=QC")
    add(2, 10)
    many = _queries(client, "/structure-kinds?q=QC")
    assert many == few, (few, many)
