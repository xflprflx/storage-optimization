"""Coleta de medidas (lista de separação): SKUs sem medida na ordem dos endereços, gravação de um toque e desfazer."""
from decimal import Decimal


def test_measures_walk(client, db):
    import json
    import re

    from models import Branch, Product, StockItem, StorageLocation

    br = Branch(code="MWALK", name="Coleta")
    db.add(br)
    db.flush()
    locs = [StorageLocation(branch_id=br.id, aisle=a, bay="01", address=f"{a}-01") for a in ("B", "A", "C")]
    prods = [Product(sku="WLK-1", name="Um"), Product(sku="WLK-2", name="Dois"),
             Product(sku="WLK-3", name="Três", height=Decimal(1), width=Decimal(2), length=Decimal(3), weight=Decimal(4)),
             Product(sku="WLK-4", name="Sem saldo")]
    db.add_all(locs + prods)
    db.flush()
    for p, loc in zip(prods[:3], locs):
        db.add(StockItem(product_id=p.id, location_id=loc.id, quantity=Decimal(5)))
    db.commit()

    def items(url):
        r = client.get(url)
        assert r.status_code == 200
        return json.loads(re.search(r"const ITEMS = (\[.*?\]);\n", r.text).group(1))

    # padrão: só sem medida, na ordem dos endereços; com filial, só os que estão nela
    it = items(f"/products/measures/walk?branch_id={br.id}&q=WLK-")
    assert [(x["sku"], x["address"]) for x in it] == [("WLK-1", "B-01"), ("WLK-2", "A-01")][::-1]
    it = items(f"/products/measures/walk?branch_id={br.id}&q=WLK-&all=1")
    assert [x["sku"] for x in it] == ["WLK-2", "WLK-1", "WLK-3"]
    assert "WLK-4" in [x["sku"] for x in items("/products/measures/walk?q=WLK-")]  # sem filial: entra sem endereço

    # um toque grava (peso opcional não muda); desfazer volta ao que era
    pid = prods[2].id
    r = client.post("/products/measures/walk/set", json={"product_id": pid, "vals": {"height": 10, "width": 20.5, "length": 30}})
    assert r.status_code == 200, r.text
    prev = r.json()["prev"]
    assert prev == {"height": 1.0, "width": 2.0, "length": 3.0, "weight": 4.0}
    db.expire_all()
    p = db.get(Product, pid)
    assert (p.height, p.width, p.length, p.weight) == (10, Decimal("20.5"), 30, 4)
    r = client.post("/products/measures/walk/set", json={"product_id": pid, "restore": True, "vals": prev})
    assert r.status_code == 200
    db.expire_all()
    p = db.get(Product, pid)
    assert (p.height, p.width, p.length, p.weight) == (1, 2, 3, 4)

    # desfazer de um SKU que não tinha medida volta a vazio
    pid = prods[0].id
    r = client.post("/products/measures/walk/set", json={"product_id": pid, "vals": {"height": 1, "width": 1, "length": 1, "weight": 2}})
    client.post("/products/measures/walk/set", json={"product_id": pid, "restore": True, "vals": r.json()["prev"]})
    db.expire_all()
    assert db.get(Product, pid).height is None and db.get(Product, pid).weight is None

    # validações
    assert client.post("/products/measures/walk/set", json={"product_id": pid, "vals": {"height": 1}}).status_code == 422
    assert client.post("/products/measures/walk/set", json={"product_id": pid, "vals": {"height": 0, "width": 1, "length": 1}}).status_code == 422
    assert client.post("/products/measures/walk/set", json={"product_id": 999999, "vals": {}}).status_code == 404


def test_walk_clear_measures(client, db):
    """"Remover medida": zera A, L e C (o peso só se pedido), não conta uso e o desfazer volta ao que era."""
    from models import Product, StandardMeasure

    p = Product(sku="WLK-CLR", name="Limpar", height=Decimal(1), width=Decimal(2), length=Decimal(3), weight=Decimal(4))
    m = StandardMeasure(name="CLR-M", height=Decimal(1), width=Decimal(2), length=Decimal(3), uses=5)
    db.add_all([p, m])
    db.commit()
    r = client.post("/products/measures/walk/set", json={"product_id": p.id, "clear": True, "measure_id": m.id,
                                                          "vals": {"height": 9, "width": 9, "length": 9}})
    assert r.status_code == 200, r.text
    assert r.json()["now"] == {"height": None, "width": None, "length": None, "weight": 4.0}
    prev = r.json()["prev"]
    db.expire_all()
    assert db.get(StandardMeasure, m.id).uses == 5
    r = client.post("/products/measures/walk/set", json={"product_id": p.id, "clear": True, "clear_weight": True})
    assert r.json()["now"]["weight"] is None
    client.post("/products/measures/walk/set", json={"product_id": p.id, "restore": True, "vals": prev})
    db.expire_all()
    q = db.get(Product, p.id)
    assert (q.height, q.width, q.length, q.weight) == (1, 2, 3, 4)


def test_walk_preset_choice(client, db):
    """O usuário escolhe quais medidas padrão aparecem na coleta: guarda as ocultas, por empresa."""
    import json
    import re

    from models import StandardMeasure, User

    ms = [StandardMeasure(name=f"VIS-{i}", height=Decimal(i), width=Decimal(1), length=Decimal(1)) for i in (1, 2, 3)]
    db.add_all(ms)
    db.commit()
    hid = lambda: json.loads(re.search(r"const hidden = new Set\((\[.*?\])\);", client.get("/products/measures/walk").text).group(1))
    assert hid() == []
    r = client.post("/products/measures/walk/presets", json={"hidden": [ms[0].id, ms[2].id, 999999]})
    assert r.status_code == 200, r.text
    assert r.json()["hidden"] == sorted([ms[0].id, ms[2].id])  # id inexistente fica de fora
    assert hid() == sorted([ms[0].id, ms[2].id])
    db.expire_all()
    admin = db.scalar(__import__("sqlalchemy").select(User).where(User.username == "admin"))
    assert admin.prefs["walk_hidden"]["1"] == sorted([ms[0].id, ms[2].id])
    assert client.post("/products/measures/walk/presets", json={"hidden": ["x"]}).status_code == 422
    client.post("/products/measures/walk/presets", json={"hidden": []})
    assert hid() == []
