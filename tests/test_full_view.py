"""Arranjo na quantidade atual ou na lotação máxima (a bin cheia, com a capacidade da conta do conteúdo)."""
from decimal import Decimal


def test_full_capacity_view(client, db):
    from models import BinType, Product
    from routers.packing import Arranger, full_items
    from services.bin_content_service import _caps

    bt = BinType(code="FV-B", name="B", height=Decimal(20), width=Decimal(20), length=Decimal(20))
    a = Product(sku="FV-A", name="A", height=Decimal(5), width=Decimal(5), length=Decimal(5))
    b = Product(sku="FV-B1", name="B", height=Decimal(10), width=Decimal(10), length=Decimal(10))
    db.add_all([bt, a, b])
    db.commit()
    cap_a = _caps(a, bt, None, ("off", None, None))
    assert cap_a == 64
    prods = {"FV-A": a, "FV-B1": b}
    assert full_items(bt, [("FV-A", 10)], prods, "off") == [("FV-A", 64)]
    # dois SKUs: 16/64 + 2/8 = 50% → os dois dobram
    assert full_items(bt, [("FV-A", 16), ("FV-B1", 2)], prods, "off") == [("FV-A", 32), ("FV-B1", 4)]
    assert full_items(bt, [("FV-X", 3)], prods, "off") == [("FV-X", 3)]  # sem capacidade: como está

    ar = Arranger(db)
    now, full = ar.view(bt.id, [("FV-A", 10)]), ar.view(bt.id, [("FV-A", 10)], full=True)
    assert "1 de 4 camada(s)" in now["texts"]["FV-A"] and "4 de 4 camada(s)" in full["texts"]["FV-A"]
    assert "full=1" in full["url"] and "full=1" not in now["url"]
    r = client.get(f"/packing/data?bt={bt.id}&i=FV-A:10&full=1")
    assert r.status_code == 200
    j = r.json()
    assert j["items"][0]["qty"] == 64 and "<svg" in j["svg"] and "4 de 4" in j["texts"]["FV-A"]
    r = client.get(f"/packing/3d?bt={bt.id}&i=FV-A:10")
    assert r.status_code == 200 and "Lotação máxima" in r.text
