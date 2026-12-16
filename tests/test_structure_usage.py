"""Contagem de estantes de um modelo de estrutura: só as que ainda têm endereço (as que a planta desenha)."""
from decimal import Decimal as D


def test_usage_ignores_bays_without_locations(client, db):
    from models import BayStructure, Branch, StorageLocation, StructureKind, StructureType
    from services.structure_service import affected_bays, apply_structure, usage_counts

    br = Branch(code="SUSE", name="SUSE")
    k = StructureKind(name="SUSE-K", notes="")
    db.add_all([br, k])
    db.flush()
    st = StructureType(code="SUSE-S", name="S", kind=k.name, kind_id=k.id, width=D(100), depth=D(50), height=D(200),
                       levels=2, level_height=D(60))
    db.add(st)
    db.flush()
    locs = [StorageLocation(branch_id=br.id, aisle=a, bay=b, level="1", position="1", address=f"{a}-{b}-1-1")
            for a, b in (("H", "10"), ("Y", "1"), ("Z", "99"))]
    db.add_all(locs)
    db.flush()
    apply_structure(db, [(br.id, None, a, b) for a, b in (("H", "10"), ("Y", "1"), ("Z", "99"))], st)
    db.commit()
    sid = st.id
    assert usage_counts(db)[sid] == 3
    for l in locs[1:]:
        db.delete(l)
    db.commit()
    assert usage_counts(db)[sid] == 1
    assert [g["bays"] for g in affected_bays(db, [sid])] == [["H-10"]]
    db.delete(locs[0])
    db.commit()
    assert usage_counts(db).get(sid, 0) == 0
    r = client.post(f"/structures/{sid}/delete", follow_redirects=False)
    assert r.status_code in (302, 303)
    db.expire_all()
    assert db.get(StructureType, sid) is None
    assert not db.query(BayStructure).filter_by(structure_type_id=sid).count()
