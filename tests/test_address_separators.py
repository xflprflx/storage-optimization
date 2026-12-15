"""Separador de cada parte do endereço (Configurações): montagem, leitura, regravação dos códigos e telas."""


def _seps(client, s):
    return client.post("/settings", data={f"addr_sep{i + 1}": c for i, c in enumerate(s)}, follow_redirects=False)


def test_address_separators(client, db, settings):
    from models import Branch, StorageLocation
    from services.addressing import build_address, join_parts, parse_address, split_address

    br = Branch(code="SEPX", name="SEPX")
    db.add(br)
    db.flush()
    db.add_all([StorageLocation(branch_id=br.id, aisle="A", bay="01", level="01", position="01", compartment=c,
                                address=build_address("A", "01", "01", "01", c)) for c in ("B", "C")])
    db.add(StorageLocation(branch_id=br.id, aisle="A", bay="02", address=build_address("A", "02", "", "")))
    db.commit()
    try:
        r = _seps(client, "...-")
        assert r.status_code == 303
        assert "".join(settings.addr_seps()) == "...-"
        db.expire_all()
        codes = sorted(l.address for l in db.query(StorageLocation).filter_by(branch_id=br.id))
        assert codes == ["A.01.01.01-B", "A.01.01.01-C", "A.02"]
        # leitura aceita qualquer separador; montagem usa o da empresa
        assert parse_address("A-01-01-01-B") == parse_address("A.01.01.01-B") == ("A", "01", "01", "01", "B")
        assert build_address("A", "01", "", "", "X") == "A.01-X"
        assert join_parts(("A", "01", "3")) == "A.01.3" and split_address("A.01/3-B") == ["A", "01", "3", "B"]
        # endereço novo pela tela já sai com os separadores
        assert client.post("/locations/new", data={"branch_id": br.id, "aisle": "A", "bay": "03", "level": "1",
                                                   "position": "", "compartment": ""}, follow_redirects=False).status_code == 303
        db.expire_all()
        assert db.query(StorageLocation).filter_by(branch_id=br.id, address="A.03.1").count() == 1
        # a busca encontra com outro separador; telas mostram o exemplo
        assert "A.01.01.01-B" in client.get(f"/locations?branch_id={br.id}&q=A-01-01-01-B").text
        page = client.get("/settings").text
        assert 'id="addr_sep4"' in page and "NK_ADDR_SEPS" in page
        # separador inválido é ignorado
        _seps(client, "x..-")
        assert "".join(settings.addr_seps()) == "...-"
    finally:
        _seps(client, "----")
    db.expire_all()
    assert sorted(l.address for l in db.query(StorageLocation).filter_by(branch_id=br.id))[0] == "A-01-01-01-B"
