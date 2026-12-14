"""Tela de medidas e peso em lote: filtro dos SKUs, formulário, marcação das linhas e aplicação."""
from decimal import Decimal


def test_bulk_measures_screen(client, db):
    from models import Product

    db.add_all([Product(sku="BM-1", name="Sem medida"), Product(sku="BM-2", name="Sem medida 2"),
                Product(sku="BM-3", name="Completo", height=Decimal(1), width=Decimal(2), length=Decimal(3), weight=Decimal(4))])
    db.commit()
    ids = {p.sku: p.id for p in db.query(Product).filter(Product.sku.like("BM-%"))}

    r = client.get("/products/measures?q=BM-&missing=missing")
    assert r.status_code == 200
    assert "BM-1" in r.text and "BM-2" in r.text and "BM-3" not in r.text
    assert 'id="msConfirm"' in r.text and "msCanvas" in r.text  # confirmação com o 3D
    assert client.get("/products/measures?q=BM-&missing=filled").text.count('name="ids"') == 1

    back = "/products/measures?q=BM-"
    # só os marcados; campo vazio não muda
    r = client.post("/products/measures", data={"back": back, "height": "10", "width": "20,5", "length": "", "weight": "1.2",
                                                "ids": [str(ids["BM-1"])]}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/products/measures")
    db.expire_all()
    p1, p2, p3 = (db.get(Product, ids[k]) for k in ("BM-1", "BM-2", "BM-3"))
    assert (p1.height, p1.width, p1.length, p1.weight) == (Decimal(10), Decimal("20.5"), None, Decimal("1.2"))
    assert p2.height is None

    # todos do filtro (todas as páginas)
    r = client.post("/products/measures", data={"back": back, "length": "7", "scope": "filtered", "f_q": "BM-",
                                                "f_missing": "missing"})
    assert r.status_code in (200, 303)
    db.expire_all()
    assert db.get(Product, ids["BM-1"]).length == 7 and db.get(Product, ids["BM-2"]).length == 7
    assert db.get(Product, ids["BM-3"]).length == 3  # fora do filtro

    # validações: nada informado, zero, nenhum selecionado
    for data in ({"ids": [str(ids["BM-2"])]}, {"height": "0", "ids": [str(ids["BM-2"])]}, {"height": "5"}):
        r = client.post("/products/measures", data={"back": back, **data}, follow_redirects=False)
        assert r.status_code == 303
    db.expire_all()
    assert db.get(Product, ids["BM-2"]).height is None
    # back de fora da tela volta para a tela
    r = client.post("/products/measures", data={"back": "https://exemplo.com", "height": "5"}, follow_redirects=False)
    assert r.headers["location"].startswith("/products/measures")
