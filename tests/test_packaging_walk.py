"""Coleta de embalagens: SKUs sem embalagem na ordem dos endereços, um toque no modelo, desfazer, modelos visíveis e
modelo novo na coleta."""
import json
import re
from decimal import Decimal


def test_packaging_walk(client, db):
    from models import Branch, PackagingModel, Product, ProductPackaging, StockItem, StorageLocation, User

    br = Branch(code="PWK", name="Coleta", unitization="cases")
    db.add(br)
    db.flush()
    locs = [StorageLocation(branch_id=br.id, aisle=a, bay="01", address=f"PW{a}-01") for a in ("B", "A")]
    m = PackagingModel(code="PWK-CX", name="Caixa", height=Decimal(20), width=Decimal(30), length=Decimal(20))
    p1 = Product(sku="PWK-1", name="Um", height=Decimal(10), width=Decimal(10), length=Decimal(10))
    p2 = Product(sku="PWK-2", name="Dois")
    p3 = Product(sku="PWK-3", name="Já tem", height=Decimal(10), width=Decimal(10), length=Decimal(10))
    p3.packagings.append(ProductPackaging(model=m, name="PWK-CX", inner_qty=6))
    db.add_all(locs + [m, p1, p2, p3])
    db.flush()
    for p, loc in zip((p1, p2, p3), locs + [locs[0]]):
        db.add(StockItem(product_id=p.id, location_id=loc.id, quantity=Decimal(5)))
    db.commit()

    def page(url):
        r = client.get(url)
        assert r.status_code == 200, r.text
        return (json.loads(re.search(r"const ITEMS = (\[.*?\]);\n", r.text).group(1)),
                json.loads(re.search(r"const hidden = new Set\((\[.*?\])\);", r.text).group(1)))

    items, hidden = page(f"/packagings/walk?branch_id={br.id}&q=PWK-")
    assert [(x["sku"], x["address"]) for x in items] == [("PWK-2", "PWA-01"), ("PWK-1", "PWB-01")]  # sem embalagem
    items, _h = page(f"/packagings/walk?branch_id={br.id}&q=PWK-&all=1")
    assert [x["sku"] for x in items][-1] == "PWK-3" and items[-1]["packs"][0]["qty"] == 6

    # um toque: quantidade vazia = calculada pelas medidas (caixa 20 × 30 × 20, peça de 10 cm: 12)
    r = client.post("/packagings/walk/set", json={"product_id": p1.id, "model_id": m.id, "qty": "", "branch_ids": [br.id]})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["qty"] == 12 and j["prev"] is None and len(j["created"]) == 1 and j["packs"][0]["branches"] == ["PWK"]
    # sem medidas: grava com "?" e avisa o motivo
    r = client.post("/packagings/walk/set", json={"product_id": p2.id, "model_id": m.id, "branch_ids": [br.id]})
    assert r.json()["qty"] is None and any("o produto não tem altura" in w for w in r.json()["warnings"])
    # quantidade informada num SKU que já tem o modelo: atualiza; o desfazer volta ao que era
    r = client.post("/packagings/walk/set", json={"product_id": p3.id, "model_id": m.id, "qty": 4, "branch_ids": [br.id]})
    j = r.json()
    assert j["qty"] == 4 and j["created"] == [] and j["prev"]["inner_qty"] == 6 and j["prev"]["branch_ids"] == []
    r = client.post("/packagings/walk/undo", json={"product_id": p3.id, "created": j["created"], "prev": j["prev"]})
    assert r.status_code == 200 and r.json()["packs"][0]["qty"] == 6 and r.json()["packs"][0]["branches"] == []
    # desfazer de um criado: apaga
    r = client.post("/packagings/walk/undo", json={"product_id": p1.id, "created": [p for p in [db.scalar(
        __import__("sqlalchemy").select(ProductPackaging.id).where(ProductPackaging.product_id == p1.id))]], "prev": None})
    assert r.json()["packs"] == []
    db.expire_all()
    assert not db.get(Product, p1.id).packagings
    # validações
    assert client.post("/packagings/walk/set", json={"product_id": p1.id, "model_id": m.id, "qty": "0"}).status_code == 422
    assert client.post("/packagings/walk/set", json={"product_id": p1.id, "model_id": 999999}).status_code == 404

    # modelo novo na coleta (mesmas regras do cadastro) e modelos ocultos por usuário
    r = client.post("/packagings/walk/model", json={"code": "pwk-m", "height": "40", "width": "60", "length": "40"})
    assert r.status_code == 200, r.text
    new = r.json()["item"]
    assert new["code"] == "PWK-M" and new["height"] == 40
    assert client.post("/packagings/walk/model", json={"code": "PWK-M", "height": "1", "width": "1", "length": "1"}).status_code == 422
    assert client.post("/packagings/walk/model", json={"code": "PWK-Z", "height": "", "width": "1", "length": "1"}).status_code == 422
    r = client.post("/packagings/walk/models", json={"hidden": [m.id, 999999]})
    assert r.json()["hidden"] == [m.id]
    assert page("/packagings/walk?q=PWK-")[1] == [m.id]
    db.expire_all()
    admin = db.scalar(__import__("sqlalchemy").select(User).where(User.username == "admin"))
    assert admin.prefs["pack_walk_hidden"]["1"] == [m.id]
    client.post("/packagings/walk/models", json={"hidden": []})
