"""Saldos: filtro "Somente com saldo / Incluir zerados / Somente zerados", na lista e em "todos do filtro"."""
import re
from decimal import Decimal

from models import Branch, Product, StockItem, StorageLocation
from routers.stock import filtered_stock


def test_zero_filter(client, db):
    br = Branch(code="SZF", name="Zerados")
    db.add(br)
    db.flush()
    loc = StorageLocation(branch_id=br.id, aisle="Z", bay="01", address="SZF-01")
    items = {"SZF-CHEIO": Decimal(3), "SZF-ZERO": Decimal(0), "SZF-NEGATIVO": Decimal(-2)}
    products = [Product(sku=sku, name=f"Item {i}") for i, sku in enumerate(items)]
    db.add_all([loc, *products])
    db.flush()
    db.add_all(StockItem(product_id=p.id, location_id=loc.id, quantity=items[p.sku]) for p in products)
    db.commit()

    expected = {None: ["SZF-CHEIO", "SZF-NEGATIVO"], "1": ["SZF-CHEIO", "SZF-NEGATIVO"],
                "0": ["SZF-CHEIO", "SZF-NEGATIVO", "SZF-ZERO"], "zero": ["SZF-ZERO"]}
    for value, skus in expected.items():
        params = {"branch_id": str(br.id)} | ({} if value is None else {"only_positive": value})
        html = client.get("/stock", params=params).text
        assert re.findall(r'<a href="/products/\d+">(SZF-\w+)</a>', html) == skus
        assert re.findall(r'<option value="(\w+)" selected>(?:Somente|Incluir)', html) == [value or "1"]
        # a exclusão de "todos do filtro" usa a mesma consulta
        assert sorted(s.product.sku for s in db.scalars(filtered_stock(params))) == skus
