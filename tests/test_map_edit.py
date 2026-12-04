"""Edição visual no mapa do estoque: bins (+/−, por nível), mover bins entre níveis e endereços, excluir endereço,
nível (capacidade, vão, excluir), lote e desfazer — cada ação desfeita volta a estante exatamente como estava."""
from decimal import Decimal

import pytest


@pytest.fixture()
def bay(client):
    """Filial ME, estante M-01: endereços nos níveis 1 e 2 (1 bin ME-B cada; o do nível 1 com saldo), nível 3 sem
    endereço; capacidade 3 ME-B por nível, vão 40 cm."""
    from database import SessionLocal
    from models import BinType, Branch, LocationBin, Product, StockItem, StorageLocation
    from services import map_edit
    from services.level_service import ensure_level, set_capacity

    map_edit._UNDO.clear()  # a pilha de desfazer é por usuário: cada teste começa vazio
    with SessionLocal() as db:
        br = Branch(code="ME", name="Mapa edição")
        bt = BinType(code="ME-B", name="Bin ME", height=Decimal(20), width=Decimal(30), length=Decimal(40))
        bt2 = BinType(code="ME-C", name="Bin ME alta", height=Decimal(60), width=Decimal(30), length=Decimal(40))
        db.add_all([br, bt, bt2])
        db.flush()
        p = Product(sku="ME-P", name="Peça", height=Decimal(5), width=Decimal(5), length=Decimal(5), weight=Decimal("0.1"))
        db.add(p)
        db.flush()
        ids = []
        for lv in ("1", "2"):
            loc = StorageLocation(branch_id=br.id, aisle="M", bay="01", level=lv, position="1", compartment="",
                                  address=f"M-01-{lv}-1")
            db.add(loc)
            db.flush()
            db.add(LocationBin(location_id=loc.id, bin_type_id=bt.id, quantity=1))
            ids.append(loc.id)
        db.add(StockItem(location_id=ids[0], product_id=p.id, quantity=Decimal(4)))
        lv_ids = {}
        for lv in ("1", "2", "3"):
            sl = ensure_level(db, (br.id, None, "M", "01", lv))
            sl.height_cm = Decimal(40)
            db.flush()
            set_capacity(db, [(br.id, None, "M", "01", lv)], bt.id, 3)
            lv_ids[lv] = sl.id
        from services.stock_service import refresh_occupancy

        refresh_occupancy(db, ids)
        db.commit()
        out = {"b": br.id, "bt": bt.id, "bt2": bt2.id, "l1": ids[0], "l2": ids[1], "lv": lv_ids, "p": p.id}
    yield out
    from models import BinContent, ShelfLevel, UnaddressedStock

    with SessionLocal() as db:
        db.query(UnaddressedStock).filter_by(branch_id=out["b"]).delete(synchronize_session=False)  # tipos de bin são globais: limpa tudo o que o teste criou
        locs = [x.id for x in db.query(StorageLocation).filter_by(branch_id=out["b"])]
        if locs:
            db.query(BinContent).filter(BinContent.location_id.in_(locs)).delete(synchronize_session=False)
            db.query(LocationBin).filter(LocationBin.location_id.in_(locs)).delete(synchronize_session=False)
            db.query(StockItem).filter(StockItem.location_id.in_(locs)).delete(synchronize_session=False)
            db.query(StorageLocation).filter(StorageLocation.id.in_(locs)).delete(synchronize_session=False)
        db.query(ShelfLevel).filter_by(branch_id=out["b"]).delete(synchronize_session=False)
        db.query(Product).filter_by(id=out["p"]).delete()
        db.query(BinType).filter(BinType.id.in_([out["bt"], out["bt2"]])).delete(synchronize_session=False)
        db.query(Branch).filter_by(id=out["b"]).delete()
        db.commit()


def _bins(db, lid):
    from models import LocationBin

    db.expire_all()
    return sorted((lb.bin_type_id, lb.quantity, lb.shelf_level_id) for lb in db.query(LocationBin).filter_by(location_id=lid))


def _post(client, path, **body):
    r = client.post("/layout/edit" + path, json=body)
    return r.status_code, r.json()


def test_bins_plus_minus_and_undo(client, db, bay):
    st, r = _post(client, "/bins", location_id=bay["l1"], type_id=bay["bt"], level="", delta=1)
    assert st == 200 and r["level"] == "success" and r["undo"]["n"] >= 1, r
    assert _bins(db, bay["l1"]) == [(bay["bt"], 2, None)]
    st, r = _post(client, "/bins", location_id=bay["l1"], type_id=bay["bt"], level="", delta=-5)  # nunca abaixo de 0
    assert _bins(db, bay["l1"]) == []
    st, r = _post(client, "/undo")
    assert st == 200 and "Desfeito" in r["msg"]
    assert _bins(db, bay["l1"]) == [(bay["bt"], 2, None)]
    _post(client, "/undo")
    assert _bins(db, bay["l1"]) == [(bay["bt"], 1, None)]
    # nível inexistente na estante: recusa
    st, r = _post(client, "/bins", location_id=bay["l1"], type_id=bay["bt"], level="9", delta=1)
    assert st == 400 and "não existe" in r["msg"]


def test_excess_goes_up_with_the_usual_rule(client, db, bay):
    """Mais bins do que cabem no nível (3): o excedente sobe para o nível de cima, como no cadastro."""
    st, r = _post(client, "/bins", location_id=bay["l1"], type_id=bay["bt"], level="", delta=3)
    assert st == 200 and ("nível de cima" in r["msg"] or "nível dedicado" in r["msg"]), r
    rows = _bins(db, bay["l1"])
    assert sum(q for _t, q, _sl in rows) == 4 and any(sl for _t, _q, sl in rows)
    _post(client, "/undo")
    assert _bins(db, bay["l1"]) == [(bay["bt"], 1, None)]


def test_move_bins_between_levels_and_addresses(client, db, bay):
    # para o nível 3 (sem endereço) do mesmo endereço
    st, r = _post(client, "/move", location_id=bay["l1"], type_id=bay["bt"], from_level="", to_location_id=bay["l1"],
                  to_level="3", qty=1)
    assert st == 200, r
    assert _bins(db, bay["l1"]) == [(bay["bt"], 1, bay["lv"]["3"])]
    data = client.get(f"/layout/data?branch_id={bay['b']}&warehouse_id=none").json()
    lvl3 = next(lv for lv in data["aisles"][0]["children"][0]["children"] if lv["code"] == "3")
    assert lvl3["lvl"]["extra"] and lvl3["lvl"]["extra"][0]["owner_id"] == bay["l1"]  # o mapa mostra a bin no nível 3
    # de volta ao próprio nível
    _post(client, "/move", location_id=bay["l1"], type_id=bay["bt"], from_level="3", to_location_id=bay["l1"],
          to_level="1", qty=1)
    assert _bins(db, bay["l1"]) == [(bay["bt"], 1, None)]
    # para outro endereço (a bin muda de dono)
    st, r = _post(client, "/move", location_id=bay["l2"], type_id=bay["bt"], from_level="", to_location_id=bay["l1"],
                  to_level="", qty=1)
    assert st == 200 and _bins(db, bay["l1"]) == [(bay["bt"], 2, None)] and _bins(db, bay["l2"]) == []
    # mais do que o endereço tem: recusa
    st, r = _post(client, "/move", location_id=bay["l2"], type_id=bay["bt"], from_level="", to_location_id=bay["l1"],
                  to_level="", qty=1)
    assert st == 400
    for _i in range(3):
        _post(client, "/undo")
    assert _bins(db, bay["l1"]) == [(bay["bt"], 1, None)] and _bins(db, bay["l2"]) == [(bay["bt"], 1, None)]


def test_delete_location_and_undo_restores_same_id(client, db, bay):
    from models import StorageLocation

    st, r = _post(client, "/location/delete", location_id=bay["l1"])
    assert st == 409 and r["confirm"] and "saldo" in r["msg"]  # tem saldo: pede confirmação, nada muda
    db.expire_all()
    assert db.get(StorageLocation, bay["l1"]) is not None
    st, r = _post(client, "/location/delete", location_id=bay["l2"])
    assert st == 200
    db.expire_all()
    assert db.get(StorageLocation, bay["l2"]) is None
    _post(client, "/undo")
    db.expire_all()
    loc = db.get(StorageLocation, bay["l2"])
    assert loc is not None and loc.address == "M-01-2-1" and _bins(db, bay["l2"]) == [(bay["bt"], 1, None)]


def test_level_capacity_height_delete_and_undo(client, db, bay):
    from models import LevelCapacity, ShelfLevel

    st, r = _post(client, "/level", sl_id=bay["lv"]["2"], caps={str(bay["bt"]): 2}, height=55, notes="baixo")
    assert st == 200, r
    db.expire_all()
    sl = db.get(ShelfLevel, bay["lv"]["2"])
    cap = db.query(LevelCapacity).filter_by(shelf_level_id=sl.id, bin_type_id=bay["bt"]).one()
    assert float(sl.height_cm) == 55 and sl.notes == "baixo" and cap.max_bins == 2
    _post(client, "/undo")
    db.expire_all()
    sl = db.get(ShelfLevel, bay["lv"]["2"])
    assert float(sl.height_cm) == 40 and sl.notes == ""
    assert db.query(LevelCapacity).filter_by(shelf_level_id=sl.id, bin_type_id=bay["bt"]).one().max_bins == 3
    # excluir o nível 3 (sem endereço) e desfazer: volta com o mesmo id
    st, r = _post(client, "/level/delete", sl_id=bay["lv"]["3"])
    assert st == 200
    db.expire_all()
    assert db.get(ShelfLevel, bay["lv"]["3"]) is None
    _post(client, "/undo")
    db.expire_all()
    assert db.get(ShelfLevel, bay["lv"]["3"]) is not None
    # nível com bins de outro endereço: recusa
    _post(client, "/move", location_id=bay["l2"], type_id=bay["bt"], from_level="", to_location_id=bay["l2"],
          to_level="3", qty=1)
    st, r = _post(client, "/level/delete", sl_id=bay["lv"]["3"])
    assert st == 400 and "Mova-as" in r["msg"]


def test_taller_bin_raises_the_level_height(client, db, bay):
    """Bin mais alta que o vão (60 > 40): a estrutura acompanha, como no cadastro."""
    from models import ShelfLevel

    st, r = _post(client, "/bins", location_id=bay["l2"], type_id=bay["bt2"], level="", delta=1)
    assert st == 200 and "60" in r["msg"], r
    db.expire_all()
    assert float(db.get(ShelfLevel, bay["lv"]["2"]).height_cm) == 60
    _post(client, "/undo")
    db.expire_all()
    assert float(db.get(ShelfLevel, bay["lv"]["2"]).height_cm) == 40


def test_batch_actions(client, db, bay):
    from models import StorageLocation

    ids = [bay["l1"], bay["l2"]]
    st, r = _post(client, "/batch", ids=ids, action="add", type_id=bay["bt"], qty=1)
    assert st == 200 and _bins(db, bay["l2"]) == [(bay["bt"], 2, None)]
    st, r = _post(client, "/batch", ids=ids, action="remove", type_id=bay["bt"], qty=1)
    assert _bins(db, bay["l2"]) == [(bay["bt"], 1, None)]
    st, r = _post(client, "/batch", ids=ids, action="set", type_id=bay["bt2"], qty=1)
    assert _bins(db, bay["l2"]) == [(bay["bt2"], 1, None)]
    st, r = _post(client, "/batch", ids=ids, action="clear")
    assert _bins(db, bay["l1"]) == [] and _bins(db, bay["l2"]) == []
    st, r = _post(client, "/batch", ids=ids, action="delete")
    assert st == 409 and r["confirm"] and "M-01-1-1" in r["msg"]  # o ocupado pede confirmação; nada muda
    db.expire_all()
    assert db.get(StorageLocation, bay["l2"]) is not None and db.get(StorageLocation, bay["l1"]) is not None
    st, r = _post(client, "/batch", ids=ids, action="delete", keep_items=True)
    assert st == 200, r
    db.expire_all()
    assert db.get(StorageLocation, bay["l2"]) is None and db.get(StorageLocation, bay["l1"]) is None
    from models import UnaddressedStock

    assert [(u.former_address, u.quantity) for u in db.query(UnaddressedStock).filter_by(branch_id=bay["b"])] == [
        ("M-01-1-1", 4)]
    for _i in range(5):
        _post(client, "/undo")
    db.expire_all()
    assert _bins(db, bay["l1"]) == [(bay["bt"], 1, None)] and _bins(db, bay["l2"]) == [(bay["bt"], 1, None)]
    st, r = _post(client, "/undo")
    assert r["level"] == "warning"  # nada mais para desfazer


def test_rename_location_code(client, db, bay):
    from models import StorageLocation

    def addr(lid):
        db.expire_all()
        return db.get(StorageLocation, lid).address

    st, r = _post(client, "/location/rename", location_id=bay["l2"], position="2")
    assert st == 200 and "M-01-2-2" in r["msg"], r
    assert addr(bay["l2"]) == "M-01-2-2" and _bins(db, bay["l2"]) == [(bay["bt"], 1, None)]  # bins vão junto
    _post(client, "/undo")
    assert addr(bay["l2"]) == "M-01-2-1"
    # com saldo: pede confirmação; confirmado, o saldo vai junto
    st, r = _post(client, "/location/rename", location_id=bay["l1"], position="9")
    assert st == 409 and r["confirm"] and "saldo" in r["msg"] and addr(bay["l1"]) == "M-01-1-1"
    st, r = _post(client, "/location/rename", location_id=bay["l1"], position="9", confirm_stock=True)
    assert st == 200 and addr(bay["l1"]) == "M-01-1-9", r
    from models import StockItem

    assert db.query(StockItem).filter_by(location_id=bay["l1"]).one().quantity == 4
    _post(client, "/undo")
    assert addr(bay["l1"]) == "M-01-1-1"
    # conflito com outro endereço
    st, r = _post(client, "/location/rename", location_id=bay["l2"], level="1")
    assert st == 400 and addr(bay["l2"]) == "M-01-2-1"
    # hierarquia estrita
    st, r = _post(client, "/location/rename", location_id=bay["l2"], position="", compartment="X")
    assert st == 400 and "hierarquia" in r["msg"]
    # muda de estante: as bins em outro nível da estante antiga voltam para o nível do endereço
    _post(client, "/move", location_id=bay["l2"], type_id=bay["bt"], from_level="", to_location_id=bay["l2"],
          to_level="3", qty=1)
    st, r = _post(client, "/location/rename", location_id=bay["l2"], bay="02")
    assert st == 200 and "voltaram" in r["msg"], r
    assert addr(bay["l2"]) == "M-02-2-1" and _bins(db, bay["l2"]) == [(bay["bt"], 1, None)]
    _post(client, "/undo")
    assert addr(bay["l2"]) == "M-01-2-1" and _bins(db, bay["l2"]) == [(bay["bt"], 1, bay["lv"]["3"])]
    data = client.get(f"/layout/data?branch_id={bay['b']}&warehouse_id=none").json()
    leaf = next(lv for lv in data["aisles"][0]["children"][0]["children"] if lv["code"] == "2")["children"][0]["leaf"]
    assert leaf["raw"] == ["M", "01", "2", "1", ""]  # segmentos do cadastro para o painel


def test_delete_with_stock_keeps_it_unaddressed_and_undo(client, db, bay):
    """Excluir endereço com saldo (confirmado): o saldo vai para "Saldos sem endereço"; desfazer devolve o saldo ao
    endereço e tira a pendência; depois de endereçada a pendência, o desfazer é recusado."""
    from models import StockItem, StorageLocation, UnaddressedStock

    st, r = _post(client, "/location/delete", location_id=bay["l1"], keep_items=True)
    assert st == 200 and r["level"] == "warning", r
    db.expire_all()
    assert db.get(StorageLocation, bay["l1"]) is None
    u = db.query(UnaddressedStock).filter_by(branch_id=bay["b"]).one()
    assert (u.former_address, u.quantity, u.product_id) == ("M-01-1-1", 4, bay["p"])
    page = client.get("/stock/pending").text
    assert "ME-P" in page and "M-01-1-1" in page
    _post(client, "/undo")
    db.expire_all()
    assert db.query(UnaddressedStock).filter_by(branch_id=bay["b"]).count() == 0
    assert db.query(StockItem).filter_by(location_id=bay["l1"]).one().quantity == 4
    # exclui de novo e endereça parte do saldo no M-01-2-1: o desfazer não pode mais trazer o saldo de volta
    _post(client, "/location/delete", location_id=bay["l1"], keep_items=True)
    db.expire_all()
    uid = db.query(UnaddressedStock).filter_by(branch_id=bay["b"]).one().id
    r = client.post(f"/stock/pending/{uid}/assign", data={"address": "m-01-2-1", "quantity": "1"},
                    follow_redirects=False)
    assert r.status_code in (302, 303)
    db.expire_all()
    assert db.query(StockItem).filter_by(location_id=bay["l2"]).one().quantity == 1
    assert db.get(UnaddressedStock, uid).quantity == 3  # o resto continua pendente
    r = client.post(f"/stock/pending/{uid}/assign", data={"address": "M-01-2-1", "quantity": ""},
                    follow_redirects=False)
    db.expire_all()
    assert db.get(UnaddressedStock, uid) is None
    assert db.query(StockItem).filter_by(location_id=bay["l2"]).one().quantity == 4
    st, r = _post(client, "/undo")
    assert st == 400 and "desfazer" in r["msg"]
    db.expire_all()
    assert db.get(StorageLocation, bay["l1"]) is None  # nada mudou


def test_pending_discard_and_unknown_address(client, db, bay):
    from models import UnaddressedStock

    _post(client, "/location/delete", location_id=bay["l1"], keep_items=True)
    db.expire_all()
    uid = db.query(UnaddressedStock).filter_by(branch_id=bay["b"]).one().id
    client.post(f"/stock/pending/{uid}/assign", data={"address": "Z-99", "quantity": ""}, follow_redirects=False)
    db.expire_all()
    assert db.get(UnaddressedStock, uid).quantity == 4  # endereço inexistente: nada muda
    client.post(f"/stock/pending/{uid}/discard", follow_redirects=False)
    db.expire_all()
    assert db.get(UnaddressedStock, uid) is None


def test_move_into_full_level_is_refused_in_red(client, db, bay):
    """Nível 2 comporta 3 ME-B: levar 3 bins para lá (que já tem 1) não cabe — erro (400, vermelho) e nada muda."""
    _post(client, "/bins", location_id=bay["l1"], type_id=bay["bt"], level="", delta=2)
    before1, before2 = _bins(db, bay["l1"]), _bins(db, bay["l2"])
    st, r = _post(client, "/move", location_id=bay["l1"], type_id=bay["bt"], from_level="", to_location_id=bay["l2"],
                  to_level="", qty=3)
    assert st == 400 and r["level"] == "danger" and "não cabe" in r["msg"], r
    assert _bins(db, bay["l1"]) == before1 and _bins(db, bay["l2"]) == before2


def _rows_of(db, lid):
    from models import LocationBin

    db.expire_all()
    return [(lb.bin_type_id, lb.quantity, lb.shelf_level_id) for lb in db.query(LocationBin).filter_by(location_id=lid)]


def test_rename_to_other_bay_merges_bins_of_same_type(client, db, bay):
    """Mesmo tipo no nível do endereço e em outro nível da estante: ao mudar de estante as linhas se somam (antes: erro
    de unicidade uq_location_bin_type_level)."""
    from models import StorageLocation

    _post(client, "/bins", location_id=bay["l2"], type_id=bay["bt"], level="", delta=1)
    _post(client, "/move", location_id=bay["l2"], type_id=bay["bt"], from_level="", to_location_id=bay["l2"],
          to_level="3", qty=1)
    assert set(_rows_of(db, bay["l2"])) == {(bay["bt"], 1, None), (bay["bt"], 1, bay["lv"]["3"])}
    st, r = _post(client, "/location/rename", location_id=bay["l2"], bay="02")
    assert st == 200 and "voltaram" in r["msg"], r
    assert _rows_of(db, bay["l2"]) == [(bay["bt"], 2, None)]
    db.expire_all()
    assert db.get(StorageLocation, bay["l2"]).address == "M-02-2-1"
    _post(client, "/undo")
    assert set(_rows_of(db, bay["l2"])) == {(bay["bt"], 1, None), (bay["bt"], 1, bay["lv"]["3"])}


# --------------------------------------------------------------------------- estantes
@pytest.fixture()
def stype(bay):
    """Modelo de estrutura ME-S: 3 níveis × 40 cm, módulo 100 × 50 cm."""
    from database import SessionLocal
    from models import BayLock, BayStructure, LockReason, StructureType

    with SessionLocal() as db:
        st = StructureType(code="ME-S", name="Estante ME", width=Decimal(100), depth=Decimal(50), height=Decimal(150),
                           levels=3, level_height=Decimal(40))
        st2 = StructureType(code="ME-T", name="Estante ME baixa", width=Decimal(35), depth=Decimal(50),
                            height=Decimal(150), levels=3, level_height=Decimal(40))
        rs = LockReason(name="ME cravada")
        db.add_all([st, st2, rs])
        db.commit()
        ids = {"st": st.id, "st2": st2.id, "rs": rs.id}
    yield ids
    with SessionLocal() as db:
        db.query(BayStructure).filter_by(branch_id=bay["b"]).delete(synchronize_session=False)
        db.query(BayLock).filter_by(branch_id=bay["b"]).delete(synchronize_session=False)
        db.query(StructureType).filter(StructureType.id.in_([ids["st"], ids["st2"]])).delete(synchronize_session=False)
        db.query(LockReason).filter_by(id=ids["rs"]).delete()
        db.commit()


def _bay_body(bay, **kw):
    return {"branch_id": bay["b"], "warehouse_id": "none", "aisle": "M", "bay": "01", **kw}


def test_bay_structure_apply_remove_and_undo(client, db, bay, stype):
    from models import BayStructure, LevelCapacity

    info = client.get(f"/layout/edit/bay?branch_id={bay['b']}&warehouse_id=none&aisle=M&bay=01").json()
    assert info["structure_id"] is None and [lv["code"] for lv in info["levels"]] == ["1", "2", "3"]
    assert any(s["code"] == "ME-S" for s in info["structures"])
    st, r = _post(client, "/bay/structure", **_bay_body(bay, structure_id=stype["st"]))
    assert st == 200 and "ME-S" in r["msg"], r
    db.expire_all()
    link = db.query(BayStructure).filter_by(branch_id=bay["b"]).one()
    assert link.structure_type_id == stype["st"]
    assert db.query(LevelCapacity).filter_by(shelf_level_id=bay["lv"]["1"], bin_type_id=bay["bt"]).one().calc_bins
    # desfazer volta à estante sem estrutura
    _post(client, "/undo")
    db.expire_all()
    assert db.query(BayStructure).filter_by(branch_id=bay["b"]).count() == 0
    assert db.query(LevelCapacity).filter_by(shelf_level_id=bay["lv"]["1"], bin_type_id=bay["bt"]).one().max_bins == 3
    # aplica e remove
    _post(client, "/bay/structure", **_bay_body(bay, structure_id=stype["st"]))
    st, r = _post(client, "/bay/structure", **_bay_body(bay, structure_id="remove"))
    assert st == 200 and "removido" in r["msg"]
    db.expire_all()
    assert db.query(BayStructure).filter_by(branch_id=bay["b"]).count() == 0
    _post(client, "/undo")
    db.expire_all()
    assert db.query(BayStructure).filter_by(branch_id=bay["b"]).count() == 1


def test_bay_structure_that_spills_asks_first(client, db, bay, stype):
    """Módulo estreito (35 cm de frente: cabe 1 ME-B de 30 cm) e o endereço com 3 bins: pergunta; confirmado, sobem."""
    from models import BayStructure

    _post(client, "/bins", location_id=bay["l1"], type_id=bay["bt"], level="", delta=2)
    before = _rows_of(db, bay["l1"])
    st, r = _post(client, "/bay/structure", **_bay_body(bay, structure_id=stype["st2"]))
    assert st == 409 and r["confirm"] and "ME-T" in r["msg"], r
    db.expire_all()
    assert db.query(BayStructure).filter_by(branch_id=bay["b"]).count() == 0 and _rows_of(db, bay["l1"]) == before
    st, r = _post(client, "/bay/structure", **_bay_body(bay, structure_id=stype["st2"], confirm_spill=True))
    assert st == 200 and r["level"] == "warning", r
    assert len(_rows_of(db, bay["l1"])) > 1  # parte das bins foi para outro nível
    _post(client, "/undo")
    assert _rows_of(db, bay["l1"]) == before


def test_bay_locks_and_new_level(client, db, bay, stype):
    from models import BayLock, ShelfLevel

    st, r = _post(client, "/bay/locks", **_bay_body(bay, fixed=True, no_recompose=False, reason_id=stype["rs"]))
    assert st == 200, r
    db.expire_all()
    lk = db.query(BayLock).filter_by(branch_id=bay["b"]).one()
    assert lk.fixed_position and not lk.no_recompose and lk.reason_id == stype["rs"]
    info = client.get(f"/layout/edit/bay?branch_id={bay['b']}&warehouse_id=none&aisle=M&bay=01").json()
    assert info["fixed"] and info["reason_id"] == stype["rs"]
    _post(client, "/undo")
    db.expire_all()
    assert db.query(BayLock).filter_by(branch_id=bay["b"]).count() == 0
    # nível novo: o próximo acima (4), com o vão do nível de baixo
    st, r = _post(client, "/bay/level", **_bay_body(bay))
    assert st == 200 and "4" in r["msg"], r
    db.expire_all()
    sl = db.query(ShelfLevel).filter_by(branch_id=bay["b"], level="4").one()
    assert float(sl.height_cm) == 40
    st, r = _post(client, "/bay/level", **_bay_body(bay, code="4"))
    assert st == 400 and "já existe" in r["msg"]
    _post(client, "/undo")
    db.expire_all()
    assert db.query(ShelfLevel).filter_by(branch_id=bay["b"], level="4").count() == 0
    # estante inexistente
    st, r = _post(client, "/bay/locks", **{**_bay_body(bay), "bay": "99", "fixed": True})
    assert st == 400


def test_save_bay_as_new_structure_model(client, db, bay, stype):
    """Estante ajustada (nível 2 com vão 55 e um nível 4 a mais) vira um modelo novo; desfazer volta ao modelo de
    origem e apaga o modelo criado."""
    from models import BayStructure, StructureType

    st, r = _post(client, "/bay/save-model", **_bay_body(bay, code="ME-NOVO", name="Novo"))
    assert st == 400 and "aplique um modelo" in r["msg"]
    _post(client, "/bay/structure", **_bay_body(bay, structure_id=stype["st"]))
    info = client.get(f"/layout/edit/bay?branch_id={bay['b']}&warehouse_id=none&aisle=M&bay=01").json()
    assert info["differs"] is False
    _post(client, "/level", sl_id=bay["lv"]["2"], caps={}, height=55)
    _post(client, "/bay/level", **_bay_body(bay))
    info = client.get(f"/layout/edit/bay?branch_id={bay['b']}&warehouse_id=none&aisle=M&bay=01").json()
    assert info["differs"] is True and [lv["height"] for lv in info["levels"]] == [40, 55, 40, 40]
    st, r = _post(client, "/bay/save-model", **_bay_body(bay, code="ME-S", name="Repetido"))
    assert st == 400 and "Já existe" in r["msg"]
    st, r = _post(client, "/bay/save-model", **_bay_body(bay, code="me-novo", name="Estante ME ajustada"))
    assert st == 200 and "ME-NOVO" in r["msg"], r
    db.expire_all()
    new = db.query(StructureType).filter_by(code="ME-NOVO").one()
    assert new.levels == 4 and new.vaos() == [40, 55, 40, 40] and float(new.width) == 100 and float(new.depth) == 50
    assert db.query(BayStructure).filter_by(branch_id=bay["b"]).one().structure_type_id == new.id
    info = client.get(f"/layout/edit/bay?branch_id={bay['b']}&warehouse_id=none&aisle=M&bay=01").json()
    assert info["differs"] is False
    _post(client, "/undo")
    db.expire_all()
    assert db.query(BayStructure).filter_by(branch_id=bay["b"]).one().structure_type_id == stype["st"]
    assert db.query(StructureType).filter_by(code="ME-NOVO").count() == 0
