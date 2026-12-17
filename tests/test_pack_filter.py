"""Filtro por tipo de embalagem nas buscas de produto e "aplicar para todos os itens que usam" ao alterar uma medida
padrão."""
import re
from decimal import Decimal


def _setup(db):
    from models import Branch, PackagingModel, Product, ProductPackaging, StockItem, StorageLocation

    br = Branch(code="PKF", name="Filtro")
    db.add(br)
    db.flush()
    loc = StorageLocation(branch_id=br.id, aisle="F", bay="01", address="PKF-01")
    cx = PackagingModel(code="PKF-CX", name="Caixa", height=Decimal(20), width=Decimal(30), length=Decimal(20))
    ms = PackagingModel(code="PKF-MS", name="Master", height=Decimal(40), width=Decimal(60), length=Decimal(40))
    a = Product(sku="PKF-A", name="Caixa")
    b = Product(sku="PKF-B", name="Master")
    c = Product(sku="PKF-C", name="Solto")
    a.packagings.append(ProductPackaging(model=cx, name="PKF-CX", inner_qty=6))
    b.packagings.append(ProductPackaging(model=ms, name="PKF-MS", inner_qty=4))
    db.add_all([loc, cx, ms, a, b, c])
    db.flush()
    for p in (a, b, c):
        db.add(StockItem(product_id=p.id, location_id=loc.id, quantity=Decimal(3)))
    db.commit()
    return br, cx, ms


def _skus(html):
    return sorted(set(re.findall(r"PKF-[ABC]\b", html)))


def test_pack_filter(client, db):
    from services.material_service import pack_types

    br, cx, ms = _setup(db)
    rows = {r[1]: r[3] for r in pack_types(db) if r[0]}
    assert rows["PKF-CX"] == 1 and rows["PKF-MS"] == 1

    r = client.get(f"/products?q=PKF-&pack={cx.id}")
    assert r.status_code == 200 and f'<option value="{cx.id}" selected' in r.text
    body = lambda t: t.split("<tbody")[1].split("</tbody>")[0]  # noqa: E731
    assert _skus(body(r.text)) == ["PKF-A"]
    assert _skus(body(client.get("/products?q=PKF-&pack=__none__").text)) == ["PKF-C"]
    assert _skus(body(client.get("/products?q=PKF-&pack=__any__").text)) == ["PKF-A", "PKF-B"]
    assert _skus(body(client.get(f"/products/measures?q=PKF-&pack={ms.id}").text)) == ["PKF-B"]
    assert _skus(body(client.get(f"/stock?sku=PKF-&pack={cx.id}").text)) == ["PKF-A"]
    # coletas: a de embalagens com "todos" e o filtro do modelo
    r = client.get(f"/packagings/walk?q=PKF-&all=1&pack={ms.id}")
    assert r.status_code == 200 and _skus(r.text.split("const ITEMS = ")[1].split(";\n")[0]) == ["PKF-B"]
    r = client.get("/products/measures/walk?q=PKF-&pack=__none__")
    assert r.status_code == 200 and _skus(r.text.split("const ITEMS = ")[1].split(";\n")[0]) == ["PKF-C"]
    # endereços: o endereço aparece com o modelo usado por algum produto dele
    assert "PKF-01" in client.get(f"/locations?q=PKF&pack={cx.id}").text
    assert "PKF-01" not in body(client.get("/locations?q=PKF&pack=999999").text)
    # exclusão "todos do filtro" respeita o filtro
    from services.delete_service import filter_ids

    ids = filter_ids(db, "products", {"q": "PKF-", "pack": str(cx.id)})
    assert len(ids) == 1


def test_measure_apply_to_users(client, db):
    from models import Product, StandardMeasure

    m = StandardMeasure(name="PKF Caixa", height=Decimal(10), width=Decimal(20), length=Decimal(30))
    p1 = Product(sku="SMU-1", name="Usa", height=Decimal(10), width=Decimal(20), length=Decimal(30), weight=Decimal(2))
    p2 = Product(sku="SMU-2", name="Usa sem peso", height=Decimal(10), width=Decimal(20), length=Decimal(30))
    p3 = Product(sku="SMU-3", name="Outra", height=Decimal(11), width=Decimal(20), length=Decimal(30))
    db.add_all([m, p1, p2, p3])
    db.commit()
    assert "<b>2</b> SKU(s) estão com esta medida" in client.get(f"/standard-measures/{m.id}/edit").text

    form = {"name": "PKF Caixa", "height": "12", "width": "20", "length": "30", "weight": "1,5"}
    # 1º salvar: pergunta (não grava nada ainda)
    r = client.post(f"/standard-measures/{m.id}/edit", data=form)
    assert r.status_code == 200 and 'id="smAsk"' in r.text and r.text.count('name="apply_ids"') == 2
    db.expire_all()
    assert db.get(StandardMeasure, m.id).height == 10
    # sim: aplica nos que usam; o peso novo só nos que estavam sem peso (a medida não tinha peso)
    r = client.post(f"/standard-measures/{m.id}/edit", data={**form, "apply": "yes", "apply_ids": [str(p1.id), str(p2.id)]},
                    follow_redirects=False)
    assert r.status_code in (302, 303)
    db.expire_all()
    assert db.get(StandardMeasure, m.id).height == 12
    assert (db.get(Product, p1.id).height, db.get(Product, p1.id).weight) == (12, 2)
    assert (db.get(Product, p2.id).height, db.get(Product, p2.id).weight) == (12, Decimal("1.5"))
    assert db.get(Product, p3.id).height == 11
    # não: muda só a medida
    r = client.post(f"/standard-measures/{m.id}/edit", data={**form, "height": "13", "apply": "no"},
                    follow_redirects=False)
    db.expire_all()
    assert db.get(StandardMeasure, m.id).height == 13 and db.get(Product, p1.id).height == 12
    # só os marcados: volta para 12 e aplica 15 só no p1
    client.post(f"/standard-measures/{m.id}/edit", data={**form, "weight": "", "apply": "no"}, follow_redirects=False)
    r = client.post(f"/standard-measures/{m.id}/edit", data={**form, "weight": "", "height": "15", "apply": "yes",
                                                             "apply_ids": [str(p1.id)]}, follow_redirects=False)
    db.expire_all()
    assert db.get(Product, p1.id).height == 15 and db.get(Product, p2.id).height == 12
    # sem ninguém usando a medida (13 cm): salva direto, sem perguntar
    # agora só o p1 está com a medida (15): a relação tem 1 SKU; "não" e depois, sem ninguém usando, salva direto
    r = client.post(f"/standard-measures/{m.id}/edit", data={**form, "weight": "", "height": "14"})
    assert r.status_code == 200 and r.text.count('name="apply_ids"') == 1
    client.post(f"/standard-measures/{m.id}/edit", data={**form, "weight": "", "height": "14", "apply": "no"})
    r = client.post(f"/standard-measures/{m.id}/edit", data={**form, "weight": "", "height": "16"}, follow_redirects=False)
    assert r.status_code in (302, 303)


def test_measure_uses_is_live(client, db):
    """Usos = SKUs com a medida agora: acompanha o "aplicar aos selecionados" e as mudanças no produto."""
    from models import Product, StandardMeasure
    from services.standard_measures import usage

    m = StandardMeasure(name="USO", height=Decimal(7), width=Decimal(8), length=Decimal(9), uses=238)
    w = StandardMeasure(name="USO-P", height=Decimal(7), width=Decimal(8), length=Decimal(9), weight=Decimal(1))
    ps = [Product(sku=f"USO-{i}", name="x", height=Decimal(7), width=Decimal(8), length=Decimal(9),
                  weight=Decimal(1) if i == 0 else None) for i in range(3)]
    db.add_all([m, w, *ps])
    db.commit()
    assert usage(db)[m.id] == 3 and usage(db)[w.id] == 1
    row = lambda: re.search(r"USO</td>.*?</span></td>\s*<td[^>]*>[^<]*</td>\s*<td class=\"text-end\">(\d*)</td>",  # noqa: E731
                            client.get("/standard-measures").text, re.S).group(1)
    assert row() == "3"
    form = {"name": "USO", "height": "7", "width": "8", "length": "10", "weight": ""}
    client.post(f"/standard-measures/{m.id}/edit", data={**form, "apply": "yes",
                                                         "apply_ids": [str(ps[1].id), str(ps[2].id)]})
    assert row() == "2"
    assert {i["name"]: i["uses"] for i in client.get("/standard-measures/api").json()["items"]}["USO"] == 2
