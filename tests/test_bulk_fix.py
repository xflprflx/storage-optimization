"""Corrigir em massa pelas medidas atuais: medidas dos produtos e embalagens (modelo e quantidade)."""
import re
from decimal import Decimal as D


def _setup(db, pre):
    from models import (BinType, Branch, PackagingModel, PackagingPallet, Product, ProductPackaging)

    br = Branch(code=f"{pre}B", name="Correção", unitization="full")
    pal = BinType(code=f"{pre}PAL", name="Palete", height=D(15), width=D(100), length=D(120), store_as="pallet",
                  open_top=True, over_cm=D(120))
    cx = PackagingModel(code=f"{pre}CX", name="Caixa", height=D(20), width=D(20), length=D(20), tare=D("0.5"))
    gd = PackagingModel(code=f"{pre}GD", name="Caixa grande", height=D(20), width=D(20), length=D(40), tare=D(1))
    ms = PackagingModel(code=f"{pre}MS", name="Master", height=D(40), width=D(40), length=D(40))
    db.add_all([br, pal, cx, gd, ms])
    ps = {}
    for n, dims, mat in (("1", (10, 10, 10), "TA"), ("2", (10, 10, 10), "TB"), ("3", (10, 20, 5), "TA"),
                         ("4", (20, 5, 10), "TA"), ("5", (None, None, None), "TA")):
        p = Product(sku=f"{pre}-{n}", name="Item", material_type=pre + mat, height=dims[0], width=dims[1], length=dims[2],
                    weight=D(1))
        db.add(p)
        ps[n] = p
    db.flush()
    for n in "123":
        k = ProductPackaging(model=cx, name=cx.code, inner_qty=8, weight=D("8.5"), sort=1, branches=[br])
        k.pallets.append(PackagingPallet(pallet_type=pal, layer=30, layers=6))
        ps[n].packagings.append(k)
    db.flush()
    k1 = ps["1"].packagings[0]
    ps["1"].packagings.append(ProductPackaging(model=ms, name=ms.code, inner=k1, inner_qty=8, weight=D(68), sort=2))
    db.commit()
    return ps, cx, gd, ms


def _skus(html, pre):
    return sorted(set(re.findall(rf"{pre}-\d\b", html.split("<tbody")[1].split("</tbody>")[0])))


def _packs(db, p):
    db.expire_all()
    return [(k.model.code, k.inner_qty, float(k.weight), [(x.layer, x.layers) for x in k.pallets]) for k in p.packagings]


def test_filter_by_current_measures(client, db):
    _ps, cx, _gd, _ms = _setup(db, "BFA")
    get = lambda q: _skus(client.get(f"/products/measures?q=BFA-&{q}").text, "BFA")  # noqa: E731
    assert get("mh=10&mw=10&ml=10") == ["BFA-1", "BFA-2"]
    assert get("mh=10") == ["BFA-1", "BFA-2", "BFA-3"]  # campo vazio = qualquer
    assert get("mh=10&mw=20&ml=5") == ["BFA-3"]
    assert get("mh=10&mw=20&ml=5&mperm=1") == ["BFA-3", "BFA-4"]  # em qualquer ordem
    assert get("mh=5&mperm=1") == ["BFA-3", "BFA-4"]
    assert get("mh=10,0&mw=10&material=BFATB") == ["BFA-2"]
    assert get(f"mh=10&pack={cx.id}&material=BFATA") == ["BFA-1", "BFA-3"]
    assert get("mh=1-0x-") == []  # número inválido não vira "todos"
    pk = lambda q: _skus(client.get(f"/packagings?q=BFA-&{q}").text, "BFA")  # noqa: E731
    assert pk("mh=10&mw=10&ml=10") == ["BFA-1", "BFA-2"]
    assert pk("mh=5&mw=10&ml=20&mperm=1") == ["BFA-3"]
    assert pk("material=BFATB") == ["BFA-2"] and pk("qty=9") == [] and pk("qty=x") == []


def test_fix_measures_of_the_whole_filter(client, db):
    ps, _cx, _gd, _ms = _setup(db, "BFB")
    page = client.get("/products/measures?q=BFB-&mh=10&mw=10&ml=10").text
    assert 'name="f_mh" value="10"' in page and '"height": [10.0, 10.0, false]' in page
    r = client.post("/products/measures", follow_redirects=False, data={
        "back": "/products/measures?q=BFB-", "length": "20", "scope": "filtered", "f_q": "BFB-", "f_mh": "10", "f_mw": "10",
        "f_ml": "10"})
    db.expire_all()
    assert [ps[n].length for n in "1234"] == [20, 20, 5, 10]
    # a caixa de 20 × 20 × 20 tinha 8 un. e agora só cabem 4: avisa onde corrigir
    assert "2+SKU" in r.headers["location"] and "msg_level=warning" in r.headers["location"]
    client.post("/products/measures", data={"height": "9", "scope": "filtered", "f_q": "BFB-", "f_mh": "abc-"})
    db.expire_all()
    assert ps["1"].height == 10


def test_fix_packagings_preview_and_apply(client, db):
    ps, cx, gd, ms = _setup(db, "BFC")
    flt = {"scope": "filtered", "back": "/packagings?q=BFC-", "mode": "level", "f_q": "BFC-", "f_model": str(cx.id),
           "f_mh": "10", "f_mw": "10", "f_ml": "10"}
    before = {n: _packs(db, ps[n]) for n in "123"}
    page = client.post("/packagings/fix", data=flt)
    assert page.status_code == 200 and "BFC-1, BFC-2" in page.text and "BFC-3" not in page.text
    ids = re.search(r'name="ids" value="([\d,]+)"', page.text).group(1)
    # sem modelo e mantendo a quantidade, não há o que corrigir
    assert client.post("/packagings/fix", data={"ids": ids, "step": "apply", "qty_mode": "keep"}).status_code == 422
    assert client.post("/packagings/fix", data={"ids": ids, "step": "apply", "qty_mode": "set", "inner_qty": "0"}).status_code == 422
    # prévia: mostra e não grava
    go = {"ids": ids, "back": flt["back"], "model_id": str(gd.id), "qty_mode": "calc"}
    r = client.post("/packagings/fix", data={**go, "step": "preview"})
    assert r.status_code == 200 and "BFCGD" in r.text and "<strong>16</strong>" in r.text and re.search(r"<strong>17(,0+)?</strong>", r.text)
    assert {n: _packs(db, ps[n]) for n in "123"} == before
    # grava: modelo, quantidade, peso e palete; o master que a contém é refeito; o SKU de outra medida não muda
    r = client.post("/packagings/fix", data={**go, "step": "apply"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/packagings?q=BFC-")
    one, two = _packs(db, ps["1"]), _packs(db, ps["2"])
    assert one[0][:3] == ("BFCGD", 16, 17.0) and two[0] == one[0] and one[0][3] != before["1"][0][3]
    assert one[1][:3] == ("BFCMS", 4, 68.0)
    assert _packs(db, ps["3"]) == before["3"]


def test_fix_only_the_quantity_and_conflicts(client, db):
    from models import ProductPackaging

    ps, cx, gd, ms = _setup(db, "BFD")
    k = [ps[n].packagings[0].id for n in "123"]
    client.post("/packagings/fix", data={"ids": k, "step": "apply", "qty_mode": "set", "inner_qty": "6"})
    one = _packs(db, ps["1"])
    assert one[0][:3] == ("BFDCX", 6, 6.5) and one[1][:3] == ("BFDMS", 8, 52.0)  # o master fica com as 8 caixas
    # o SKU 1 já tem o master: fica como está; os outros trocam, e a quantidade é mantida
    r = client.post("/packagings/fix", data={"ids": k, "step": "preview", "model_id": str(ms.id), "qty_mode": "keep"})
    assert "já tem uma embalagem BFDMS" in r.text
    r = client.post("/packagings/fix", follow_redirects=False,
                    data={"ids": k, "step": "apply", "model_id": str(ms.id), "qty_mode": "keep"})
    assert "msg_level=warning" in r.headers["location"]
    assert _packs(db, ps["1"]) == one and _packs(db, ps["2"])[0][:3] == ("BFDMS", 6, 6.0)
    # modelo em que a peça não cabe: não troca
    ps["3"].width = D(300)
    db.commit()
    kid = ps["3"].packagings[0].id
    client.post("/packagings/fix", data={"ids": kid, "step": "apply", "model_id": str(gd.id), "qty_mode": "calc"})
    db.expire_all()
    assert db.get(ProductPackaging, kid).model_id == ms.id


def test_apply_packaging_respects_every_filter(client, db):
    """"Aplicar embalagem" em todos do filtro: vale também o filtro de embalagem e o de medidas (antes, o de embalagem
    era ignorado)."""
    _ps, _cx, _gd, _ms = _setup(db, "BFE")
    r = client.post("/packagings/apply", data={"scope": "filtered", "back": "/products", "f_q": "BFE-", "f_pack": "__none__"})
    assert "BFE-4, BFE-5" in r.text and "BFE-1" not in r.text
    r = client.post("/packagings/apply", data={"scope": "filtered", "back": "/products/measures", "f_q": "BFE-", "f_mh": "20"})
    assert "BFE-4" in r.text and "BFE-5" not in r.text


def test_filter_in_inches_finds_what_the_screen_shows(db, monkeypatch):
    """No sistema imperial, 10 cm aparece como 3,9 in, e a tela devolve 3,9 in = 9,906 cm."""
    from sqlalchemy import select

    from models import Product
    from services import i18n
    from services.measure_filter import conditions

    _setup(db, "BFF")
    stmt = select(Product.sku).where(Product.sku.like("BFF-%"), *conditions({"mh": "9.906", "mw": "9.906"}))
    assert list(db.scalars(stmt)) == []
    monkeypatch.setattr(i18n, "is_imperial", lambda: True)
    stmt = select(Product.sku).where(Product.sku.like("BFF-%"), *conditions({"mh": "9.906", "mw": "9.906"}))
    assert sorted(db.scalars(stmt)) == ["BFF-1", "BFF-2"]


def test_measure_filter_offers_what_exists(client, db):
    """O filtro traz as medidas que existem, com quantos têm cada uma, e, sem resultado, diz se é só a ordem."""
    _setup(db, "BFG")
    opts = lambda url: re.findall(r"<option value=\"([^\"]*)\" (?:selected)?>([\d ×]+ cm \(\d+\))", client.get(url).text)  # noqa: E731
    got = opts("/products/measures?q=BFG-")
    assert [t for _u, t in got] == ["10 × 10 × 10 cm (2)", "10 × 20 × 5 cm (1)", "20 × 5 × 10 cm (1)"]
    assert _skus(client.get(got[0][0].replace("&amp;", "&")).text, "BFG") == ["BFG-1", "BFG-2"]
    # com uma escolhida, as outras continuam na lista; os outros filtros valem
    assert len(opts("/products/measures?q=BFG-&mh=10&mw=20&ml=5")) == 3
    assert [t for _u, t in opts("/products/measures?q=BFG-&material=BFGTB")] == ["10 × 10 × 10 cm (1)"]
    assert [t for _u, t in opts("/packagings?q=BFG-")] == ["10 × 10 × 10 cm (3)", "10 × 20 × 5 cm (1)"]
    # altura × comprimento × largura, trocados: nada nesta ordem, e o aviso leva aos dois
    page = client.get("/products/measures?q=BFG-&mh=10&mw=5&ml=20").text
    assert "mas 2 têm as mesmas em outra ordem" in page and "mperm=1" in page
    assert "Nenhum item tem estas medidas hoje" in client.get("/packagings?q=BFG-&mh=77").text


def test_only_the_height(client, db):
    """Só a altura: diz quantos achou junto do filtro ou, sem nenhum, as alturas mais próximas que existem."""
    from services.measure_filter import nearest
    from routers.products import measures_stmt

    _setup(db, "BFH")
    page = client.get("/products/measures?q=BFH-&mh=10").text
    assert "3 encontrado(s) com estas medidas" in page and 'href="#msList"' in page and 'id="msList"' in page
    base = measures_stmt("BFH-", "", "", "contains", "")
    assert nearest(db, base, {"mh": "11"}) == [(10, None, None, 3), (20, None, None, 1)]
    assert nearest(db, base, {"mh": "16", "ml": "9"})[0] == (20, None, 10, 1)
    assert nearest(db, base, {"mh": "x-"}) == []
    page = client.get("/products/measures?q=BFH-&mh=11").text
    assert "As mais próximas" in page and "mh=10&amp;mw=&amp;ml=" in page and "Alt. 10 cm (3)" in page
    assert "Alt. 10 cm (4)" in client.get("/packagings?q=BFH-&mh=11").text  # aqui conta embalagens
