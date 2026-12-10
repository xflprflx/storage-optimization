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
        # a tela manda junto os vãos que calculou das alturas (aqui, um negativo): o erro é só das alturas, e o vão por
        # nível (opcional, calculado) não acusa nada
        r = client.post(f"/structures/{st.id}/edit", data=_form(k, level_z="6; 8; 50", level_heights="-0.5; 39.5; 21.5",
                                                                   levels_by="z"), follow_redirects=False)
        assert r.status_code == 422 and "não têm vão" in r.text and "devem ser maiores que zero" not in r.text
        assert 'name="levels_by" value="z"' in r.text  # continua no modo das alturas
        # o vão por nível vazio no modo dos vãos: salva com o vão útil em todos os níveis
        r = client.post(f"/structures/{st.id}/edit", data=_form(k, level_heights="", levels_by="vao"), follow_redirects=False)
        assert r.status_code == 303
        db.expire_all()
        assert db.get(StructureType, st.id).level_heights is None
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


def test_editing_the_model_updates_existing_bays_in_the_3d(client, db):
    """Alterar o modelo de estrutura atualiza as estantes que já o usam (níveis, vãos e 3D), sem reaplicar; o
    formulário avisa quais módulos mudam. Vão próprio (recomposição) e níveis com endereços ficam."""
    from models import Branch, ShelfLevel, StorageLocation, StructureKind, StructureType
    from services.appearance import enrich
    from services.branch_layout import auto_layout, build, clean, layout_3d, scope_bays
    from services.structure_service import apply_structure

    br = Branch(code="SYNC", name="SYNC")
    db.add(br)
    k = _kind(db, name="Estante SYNC")
    st = StructureType(code="SYNC-E", name="E", kind=k.name, kind_id=k.id, width=Decimal(100), depth=Decimal(50),
                       height=Decimal(200), levels=3, level_height=Decimal(40))
    db.add(st)
    db.flush()
    for bay in ("01", "02"):
        for lv in ("1", "2"):
            db.add(StorageLocation(branch_id=br.id, warehouse_id=None, aisle="A", bay=bay, level=lv, position="1",
                                   compartment="", address=f"A-{bay}-{lv}-1"))
        db.flush()
        apply_structure(db, [(br.id, None, "A", bay)], st)
    db.query(ShelfLevel).filter_by(branch_id=br.id, bay="02", level="1").one().height_cm = Decimal(30)  # recomposto
    db.commit()

    def heights(bay):
        db.expire_all()
        return {sl.level: float(sl.height_cm) for sl in db.query(ShelfLevel).filter_by(branch_id=br.id, bay=bay)}

    def mods():
        bays = scope_bays(db, br.id, None)
        g = build(clean(auto_layout(bays)), bays, with_net=True)
        return {m["code"]: m for m in enrich(db, layout_3d(db, g, br.id, None))["modules"]}

    try:
        assert heights("01") == {"1": 40, "2": 40, "3": 40}
        page = client.get(f"/structures/{st.id}/edit").text
        assert 'id="affectedBays"' in page and "A-01, A-02" in page
        assert "A-01, A-02" in client.get(f"/structure-kinds/{k.id}/edit").text
        form = {"code": "SYNC-E", "name": "E", "kind_id": str(k.id), "width": "100", "depth": "50", "height": "200",
                "levels": "4", "level_height": "35"}
        r = client.post(f"/structures/{st.id}/edit", data=form, follow_redirects=False)
        assert r.status_code == 303
        assert heights("01") == {"1": 35, "2": 35, "3": 35, "4": 35}  # vão novo + o nível que faltava
        assert heights("02") == {"1": 30, "2": 35, "3": 35, "4": 35}  # o vão próprio fica
        m = mods()
        assert [lv["z"] for lv in m["A-01"]["levels"]] == [0, 35, 70, 105]
        # menos níveis: os vazios que a estrutura criou saem; os com endereços ficam
        r = client.post(f"/structures/{st.id}/edit", data=dict(form, levels="1"), follow_redirects=False)
        assert r.status_code == 303
        assert heights("01") == {"1": 35, "2": 35}
        assert len(mods()["A-01"]["levels"]) == 2
    finally:
        from models import BayStructure, LevelCapacity

        ids = [sl.id for sl in db.query(ShelfLevel).filter_by(branch_id=br.id)]
        db.query(LevelCapacity).filter(LevelCapacity.shelf_level_id.in_(ids)).delete(synchronize_session=False)
        db.query(ShelfLevel).filter_by(branch_id=br.id).delete()
        db.query(BayStructure).filter_by(branch_id=br.id).delete()
        db.query(StorageLocation).filter_by(branch_id=br.id).delete()
        db.delete(db.get(StructureType, st.id))
        db.delete(db.get(StructureKind, k.id))
        db.delete(db.get(Branch, br.id))
        db.commit()


def test_deeper_model_widens_the_rows_drawn_with_it(client, db):
    """Profundidade nova do modelo: a fileira da planta desenhada com a profundidade antiga acompanha (o 3D mostra o
    módulo inteiro)."""
    from models import BayStructure, Branch, BranchLayout, StorageLocation, StructureKind, StructureType
    from services.branch_layout import auto_layout, build, clean, get_layout, layout_3d, scope_bays
    from services.structure_service import apply_structure, sync_structure

    br = Branch(code="SYNC2", name="SYNC2")
    db.add(br)
    k = _kind(db, name="Estante SYNC2")
    st = StructureType(code="SYNC2-E", name="E", kind=k.name, kind_id=k.id, width=Decimal(100), depth=Decimal(50),
                       height=Decimal(200), levels=2, level_height=Decimal(40))
    db.add(st)
    db.flush()
    db.add(StorageLocation(branch_id=br.id, warehouse_id=None, aisle="A", bay="01", level="1", position="1",
                           compartment="", address="A-01-1-1"))
    db.flush()
    apply_structure(db, [(br.id, None, "A", "01")], st)
    db.add(BranchLayout(branch_id=br.id, warehouse_id=None, data=clean(auto_layout(scope_bays(db, br.id, None)))))
    db.commit()
    try:
        assert [r["depth"] for r in get_layout(db, br.id, None).data["rows"]] == [50]
        st.depth = Decimal(70)
        db.flush()
        s = sync_structure(db, st, st.vaos(), 50)
        db.commit()
        assert s["rows"] == 1
        lay = get_layout(db, br.id, None)
        assert [r["depth"] for r in lay.data["rows"]] == [70]
        bays = scope_bays(db, br.id, None)
        m = layout_3d(db, build(lay.data, bays, with_net=True), br.id, None)["modules"][0]
        assert m["d"] == 70 or m["w"] == 70
    finally:
        from models import LevelCapacity, ShelfLevel

        db.rollback()
        ids = [sl.id for sl in db.query(ShelfLevel).filter_by(branch_id=br.id)]
        db.query(LevelCapacity).filter(LevelCapacity.shelf_level_id.in_(ids)).delete(synchronize_session=False)
        for M in (ShelfLevel, BayStructure, StorageLocation, BranchLayout):
            db.query(M).filter_by(branch_id=br.id).delete()
        db.delete(db.get(StructureType, st.id))
        db.delete(db.get(StructureKind, k.id))
        db.delete(db.get(Branch, br.id))
        db.commit()
