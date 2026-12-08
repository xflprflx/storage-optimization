"""Cadastro realista: os níveis e as colunas da planta e do 3D saem só das medidas — 1º nível, vão de cada nível (ou a
altura de cada um a partir do piso), espessura do nível e largura da coluna do tipo — sem sobra repartida."""
from decimal import Decimal


def _kind(db, **kw):
    from models import StructureKind

    k = StructureKind(name=kw.pop("name", "Mini PP medidas"), floor=False, notes="", **kw)
    db.add(k)
    db.commit()
    return k


def _form(k, **kw):
    data = {"code": "MED-1", "name": "Medidas", "kind_id": str(k.id), "width": "100", "depth": "50", "height": "220",
            "levels": "9", "level_height": "21.5", "first_level_cm": "6"}
    data.update(kw)
    return data


def test_structure_is_blocked_when_the_measures_pass_the_height(client, db):
    from models import StructureKind, StructureType

    k = _kind(db, beam_cm=Decimal("2.5"))
    try:
        # 6 + 9 × 21,5 + 8 × 2,5 = 219,5: cabe (sobra 0,5 no topo)
        r = client.post("/structures/new", data=_form(k), follow_redirects=False)
        assert r.status_code == 303
        st = db.query(StructureType).filter_by(code="MED-1").one()
        # 10 níveis: 6 + 215 + 22,5 = 243,5 > 220 — bloqueia e mostra a conta
        r = client.post(f"/structures/{st.id}/edit", data=_form(k, levels="10"), follow_redirects=False)
        assert r.status_code == 422 and "243,5" in r.text.replace("243.5", "243,5") and "23,5" in r.text.replace("23.5", "23,5")
        # a espessura do tipo não pode passar a estourar a altura das estruturas dele
        r = client.post(f"/structure-kinds/{k.id}/edit", data={"name": k.name, "beam_cm": "3"}, follow_redirects=False)
        assert r.status_code == 422 and "MED-1" in r.text
        r = client.post(f"/structure-kinds/{k.id}/edit", data={"name": k.name, "beam_cm": "2", "column_cm": "5"},
                        follow_redirects=False)
        assert r.status_code == 303
        db.expire_all()
        assert db.get(StructureKind, k.id).column_cm == Decimal(5)
    finally:
        db.query(StructureType).filter_by(code="MED-1").delete()
        db.delete(db.get(StructureKind, k.id))
        db.commit()


def test_levels_can_be_given_by_their_height_from_the_floor(client, db):
    from models import StructureKind, StructureType

    k = _kind(db, beam_cm=Decimal("2.5"))
    try:
        # medido na estrutura montada: a base de cada nível a partir do piso
        r = client.post("/structures/new", data=_form(k, levels="", level_heights="", level_height="",
                                                       level_z="6; 30; 50; 80", levels_by="z"), follow_redirects=False)
        assert r.status_code == 303, r.text[:3000]
        st = db.query(StructureType).filter_by(code="MED-1").one()
        assert st.levels == 4 and st.first_level_cm == 6
        assert st.vaos()[:3] == [21.5, 17.5, 27.5] and st.vaos()[3] == 140  # o de cima: até o topo
        page = client.get(f"/structures/{st.id}/edit").text
        assert "6.0; 30.0; 50.0; 80.0" in page or "6; 30; 50; 80" in page  # mostra os dois
        # níveis mais perto que a espessura: sem vão
        r = client.post(f"/structures/{st.id}/edit", data=_form(k, level_z="6; 8; 50", levels_by="z"), follow_redirects=False)
        assert r.status_code == 422
    finally:
        db.query(StructureType).filter_by(code="MED-1").delete()
        db.delete(db.get(StructureKind, k.id))
        db.commit()


def test_kind_column_width_drives_plan_and_3d(db):
    from models import StructureKind, StructureType
    from services.appearance import _post
    from services.structure_kinds import column_of

    k = _kind(db, column_cm=Decimal("7"), shared_sides=True)
    st = StructureType(code="MED-2", name="M", kind=k.name, kind_id=k.id, width=Decimal(100), depth=Decimal(50),
                       height=Decimal(220), levels=3, level_height=Decimal(40))
    db.add(st)
    db.commit()
    try:
        assert column_of(db, st, k) == (7.0, (k.id, 50.0))
        assert _post({"w": 100, "d": 50, "fx": True}, {"col": 7.0, "look": None}, "lo") == 7.0
    finally:
        db.delete(st)
        db.delete(db.get(StructureKind, k.id))
        db.commit()
