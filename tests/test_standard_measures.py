"""Medidas padrão da empresa: cadastro, API da coleta (criar, importar repetida, excluir) e contagem de usos."""
from decimal import Decimal


def test_standard_measures(client, db):
    from models import Product, StandardMeasure

    r = client.post("/standard-measures/new", data={"height": "10", "width": "20,5", "length": "30", "weight": "",
                                                   "name": "Caixa P"}, follow_redirects=False)
    assert r.status_code == 303
    m = db.query(StandardMeasure).filter_by(name="Caixa P").one()
    assert (m.height, m.width, m.length, m.weight) == (10, Decimal("20.5"), 30, None)
    # repetida, faltando medida ou zero: recusa
    for data in ({"height": "10", "width": "20,5", "length": "30"}, {"height": "10", "width": "", "length": "3"},
                 {"height": "0", "width": "1", "length": "1"}):
        assert client.post("/standard-measures/new", data=data).status_code == 422
    # com peso é outra medida
    assert client.post("/standard-measures/new", data={"height": "10", "width": "20,5", "length": "30", "weight": "1",
                                                       "name": "Caixa P 1kg"}, follow_redirects=False).status_code == 303
    # apelido: obrigatório e único (sem diferenciar maiúsculas)
    assert client.post("/standard-measures/new", data={"height": "1", "width": "2", "length": "3"}).status_code == 422
    r = client.post("/standard-measures/new", data={"height": "1", "width": "2", "length": "3", "name": " caixa  p "})
    assert r.status_code == 422 and "já está em uso" in r.text
    page = client.get("/standard-measures")
    assert page.status_code == 200 and "Caixa P" in page.text
    assert client.get(f"/standard-measures/{m.id}/edit").status_code == 200
    assert client.get(f"/standard-measures/new?copy={m.id}").status_code == 200
    r = client.post(f"/standard-measures/{m.id}/edit", data={"height": "11", "width": "20,5", "length": "30", "name": "Caixa P"},
                    follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    assert db.get(StandardMeasure, m.id).height == 11

    # API: criar e "importar" a mesma medida devolve a existente
    j = client.post("/standard-measures/api", json={"height": 5, "width": 5, "length": 12.5}).json()
    assert j["existed"] is False
    j2 = client.post("/standard-measures/api", json={"height": 5, "width": 5, "length": 12.5}).json()
    assert j2["existed"] is True and j2["item"]["id"] == j["item"]["id"]
    assert j["item"]["name"] == "M1"  # sem apelido: automático
    assert client.post("/standard-measures/api", json={"height": 6, "width": 6, "length": 6, "name": "CAIXA P"}).status_code == 422
    j3 = client.post("/standard-measures/api", json={"height": 6, "width": 6, "length": 6, "name": "Fardo 12"}).json()
    assert j3["item"]["name"] == "Fardo 12"
    assert "Fardo 12" in client.get("/products/measures").text
    assert client.post("/standard-measures/api", json={"height": 5}).status_code == 422
    sid = j["item"]["id"]

    # a coleta mostra as medidas padrão e conta o uso (o desfazer desconta)
    p = Product(sku="STDM-1", name="x")
    db.add(p)
    db.commit()
    assert "12.5" in client.get("/products/measures/walk?q=STDM-").text
    assert "msStd" in client.get("/products/measures").text
    r = client.post("/products/measures/walk/set", json={"product_id": p.id, "measure_id": sid,
                                                         "vals": {"height": 5, "width": 5, "length": 12.5}})
    db.expire_all()
    assert db.get(StandardMeasure, sid).uses == 1
    client.post("/products/measures/walk/set", json={"product_id": p.id, "measure_id": sid, "restore": True,
                                                    "vals": r.json()["prev"]})
    db.expire_all()
    assert db.get(StandardMeasure, sid).uses == 0

    # excluir não mexe nos SKUs
    client.post("/products/measures/walk/set", json={"product_id": p.id, "vals": {"height": 5, "width": 5, "length": 12.5}})
    assert client.post(f"/standard-measures/api/{sid}/delete").json() == {"ok": True}
    assert client.post(f"/standard-measures/{m.id}/delete", follow_redirects=False).status_code == 303
    db.expire_all()
    assert db.get(StandardMeasure, sid) is None and db.get(Product, p.id).length == Decimal("12.5")
