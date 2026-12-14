"""Opção das importações de saldos e de endereços: o endereço genérico (H.06.09) e os sub-endereços dele
(H.06.09.01) convivem. Sem a opção, a linha dá conflito de hierarquia, como antes."""
from pathlib import Path

from services.addressing import check_location_conflict
from services.master_importer import MasterOptions, import_locations
from services.stock_importer import StockImportOptions, import_stock


def _csv(tmp_path: Path, name: str, text: str) -> Path:
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def test_mixed_hierarchy_option_on_stock_and_location_imports(client, db, tmp_path):
    from models import Branch, Product, StorageLocation

    br = Branch(code="MIXH", name="Hierarquia mista")
    db.add(br)
    db.add(Product(sku="MIXH-1", name="Produto"))
    db.commit()
    rows = "Filial;Pos.dpst.;SKU;Qtd\n" + "".join(f"MIXH;{a};MIXH-1;{q}\n" for a, q in
                                                  (("H.06.09", 5), ("H.06.09", 2), ("H.06.09.01", 3),
                                                   ("D.03.03.01", 1), ("D.03.03", 4)))
    path = _csv(tmp_path, "saldos.csv", rows)
    mapping = {"branch_code": 0, "location": 1, "sku": 2}

    res = import_stock(db, path, mapping, [3], StockImportOptions())
    db.expire_all()
    assert len(res.errors) == 2 and all("Conflito de hierarquia" in str(e) for e in res.errors)

    res = import_stock(db, path, mapping, [3], StockImportOptions(allow_mixed_hierarchy=True))
    db.expire_all()
    assert not res.errors, res.errors
    addrs = set(db.scalars(StorageLocation.__table__.select().with_only_columns(StorageLocation.address)
                           .where(StorageLocation.branch_id == br.id)))
    assert {"H-06-09", "H-06-09-01", "D-03-03-01", "D-03-03"} <= addrs
    # endereço igual continua sendo um só (as duas linhas de H.06.09 somam)
    assert sorted(addrs).count("H-06-09") == 1

    # o mesmo código continua recusado, com ou sem a opção
    parts = ("H", "06", "09", "", "")
    assert "já existe" in check_location_conflict(db, br.id, None, parts, hierarchy=False)
    assert "Conflito de hierarquia" in check_location_conflict(db, br.id, None, ("H", "06", "09", "02", ""))
    assert check_location_conflict(db, br.id, None, ("H", "06", "09", "02", ""), hierarchy=False) is None

    # importação de endereços
    loc_rows = "Filial;Endereço\nMIXH;K.01.01\nMIXH;K.01.01.01\n"
    lpath = _csv(tmp_path, "enderecos.csv", loc_rows)
    lmap = {"branch_code": 0, "address": 1}
    r1 = import_locations(db, lpath, lmap, MasterOptions())
    assert len(r1.errors) == 1 and "Conflito de hierarquia" in r1.errors[0][1]
    r2 = import_locations(db, lpath, lmap, MasterOptions(allow_mixed_hierarchy=True))
    assert not r2.errors, r2.errors

    # as telas da filial abrem com o genérico e os sub-endereços juntos
    for url in (f"/locations?branch_id={br.id}", f"/layout?branch_id={br.id}", f"/layout/data?branch_id={br.id}",
                f"/layout/plan?branch_id={br.id}", f"/layout/plan/3d?branch_id={br.id}",
                f"/layout/plan/plan3d.json?branch_id={br.id}", f"/levels?branch_id={br.id}",
                f"/insights?branch_id={br.id}"):
        assert client.get(url).status_code == 200, url

    # editar um endereço sem mudar o código continua possível (só a duplicidade é conferida)
    sub = db.query(StorageLocation).filter_by(branch_id=br.id, address="H-06-09-01").one()
    from tests.test_form_roundtrip import _errors, _submit

    for loc_addr in ("H-06-09-01", "H-06-09"):
        lid = db.query(StorageLocation).filter_by(branch_id=br.id, address=loc_addr).one().id
        r = _submit(client, f"/locations/{lid}/edit", f"/locations/{lid}/edit")
        assert r.status_code == 303, (loc_addr, _errors(r.text))
