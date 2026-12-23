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

    res = import_stock(db, path, mapping, [3], StockImportOptions(mixed_hierarchy="allow"))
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
    r2 = import_locations(db, lpath, lmap, MasterOptions(mixed_hierarchy="allow"))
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


def _upload(client, kind, name, text, extra):
    import re

    r = client.post(f"/imports/{kind}/upload", files={"file": (name, text.encode("utf-8"), "text/csv")},
                    data={"has_header": "1"})
    assert r.status_code == 200
    token = re.search(r'name="token" value="([^"]+)"', r.text).group(1)
    assert 'name="mixed_hierarchy"' in r.text and 'value="ask"' in r.text
    form = {"token": token, "has_header": "1", "filename": name, **extra}
    r = client.post(f"/imports/{kind}/process", data=form)
    if kind == "stock":  # a 1ª resposta é a prévia; gravar com a base vista nela
        seen = re.search(r'name="seen" value="(\w+)"', r.text).group(1)
        r = client.post(f"/imports/{kind}/process", data={**form, "seen": seen, "step": "save"})
    return r


def _pending_url(html):
    import re

    m = re.search(r'action="(/imports/\w+/pending/[a-f0-9]{32})"', html)
    return m.group(1) if m else None


def test_mixed_hierarchy_case_by_case(client, db):
    """Caso a caso: as linhas que só esbarram na hierarquia esperam a decisão numa tabela; Permitir importa,
    Não permitir descarta, uma a uma ou várias marcadas de uma vez."""
    from models import Branch, Product, StockItem, StorageLocation

    br = Branch(code="MIXA", name="Caso a caso")
    db.add(br)
    db.add(Product(sku="MIXA-1", name="Produto"))
    db.commit()
    text = "Filial;Pos.dpst.;SKU;Qtd\n" + "".join(f"MIXA;{a};MIXA-1;{q}\n" for a, q in (
        ("H.06.09", 5), ("H.06.09.01", 3), ("H.06.09.02", 2), ("H.06.09.03", 7), ("Z.1", 1)))
    r = _upload(client, "stock", "saldos.csv", text,
                {"map_branch_code": "0", "map_location": "1", "map_sku": "2", "qty_columns": "3",
                 "mixed_hierarchy": "ask", "zero_missing": "1"})
    assert r.status_code == 200, r.text[:500]
    url = _pending_url(r.text)
    assert url and r.text.count('name="lines"') == 3  # linhas 3, 4 e 5
    assert "Sincronização NÃO executada" in r.text  # zerar ausentes espera a decisão

    def addrs():
        db.expire_all()
        return set(db.scalars(StorageLocation.__table__.select().with_only_columns(StorageLocation.address)
                               .where(StorageLocation.branch_id == br.id)))

    assert addrs() == {"H-06-09", "Z-1"}
    # uma linha: Não permitir
    r = client.post(url, data={"decide": "deny:4"})
    assert r.status_code == 200 and r.text.count('name="lines"') == 2
    # várias marcadas: Permitir
    r = client.post(url, data={"decide": "allow", "lines": ["3", "5"]})
    assert r.status_code == 200 and _pending_url(r.text) is None  # não sobrou nada
    assert addrs() == {"H-06-09", "Z-1", "H-06-09-01", "H-06-09-03"}
    loc = db.query(StorageLocation).filter_by(branch_id=br.id, address="H-06-09-03").one()
    assert db.query(StockItem).filter_by(location_id=loc.id).one().quantity == 7
    # as pendências já foram apagadas
    assert client.post(url, data={"decide": "allow:3"}).status_code == 404

    # importação de endereços
    r = _upload(client, "locations", "end.csv", "Filial;Endereço\nMIXA;Q.01\nMIXA;Q.01.01\nMIXA;Q.01.02\n",
                {"map_branch_code": "0", "map_address": "1", "mixed_hierarchy": "ask", "replace_bins": "1"})
    assert r.status_code == 200
    url = _pending_url(r.text)
    assert url and r.text.count('name="lines"') == 2
    r = client.post(url, data={"decide": "allow:3"})
    assert r.status_code == 200 and r.text.count('name="lines"') == 1
    r = client.post(url, data={"decide": "deny", "lines": ["4"]})
    assert r.status_code == 200 and _pending_url(r.text) is None
    assert {"Q-01", "Q-01-01"} <= addrs() and "Q-01-02" not in addrs()
