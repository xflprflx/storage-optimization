"""Herança pela hierarquia dos modelos: o SKU que tem a embalagem X tem também o modelo que contém X, sem cadastro."""
from decimal import Decimal as D

from models import Branch, PackagingModel, PackagingModelContent, Product, ProductPackaging
from services.packaging import inherited, product_packs


def _model(code, dims, tare=None, inside=()):
    h, w, ln = dims
    m = PackagingModel(code=code, name=code, height=D(h), width=D(w), length=D(ln), tare=D(tare) if tare else None)
    m.contents = [PackagingModelContent(inner_model=im, qty=q, sort=n) for n, (im, q) in enumerate(inside, 1)]
    return m


def _setup(db, pre, mixed=True):
    """Cinta de 5 un. (5×10×16) → caixa com 16 → master com 2 caixas; e a caixa grande com 36 cintas."""
    br = Branch(code=f"{pre}F", name="Filial", unitization="full")
    cinta = _model(f"{pre}CINTA", (5, 10, 16))
    cx = _model(f"{pre}CX", (20, 20, 32), "0.25", [(cinta, 16)])
    big = _model(f"{pre}GR", (20, 30, 48), "0.45", [(cinta, None)])
    mst = _model(f"{pre}MST", (20, 40, 50), "1", [(cx, 2)])
    p = Product(sku=f"{pre}-1", name="Um", height=D(2), width=D(3), length=D(10), weight=D("0.012"), mixed_packs=mixed)
    k = ProductPackaging(model=cinta, name=cinta.code, inner_qty=5, sort=1, branches=[br])
    p.packagings.append(k)
    db.add_all([br, cinta, cx, big, mst, p])
    db.commit()
    return br, cinta, cx, big, mst, p


def _heirs(db, p, **kw):
    db.expire_all()
    return [(k.name[3:], k.inner.name[3:], k.inner_qty, k.units()) for k in inherited(p, **kw)]


def _skip(client, p, m, use):
    r = client.post(f"/products/{p.id}/packagings/inherited/{m.id}", data={"use": use}, follow_redirects=False)
    assert r.status_code == 303


def test_sku_inherits_the_whole_chain_from_smaller_to_larger(client, db):
    br, cinta, cx, big, mst, p = _setup(db, "HRA")
    # quantidade vazia no Contém = quantas cabem (4 × 3 × 3); o master chega por meio da caixa
    assert _heirs(db, p) == [("CX", "CINTA", 16, 80), ("GR", "CINTA", 36, 180), ("MST", "CX", 2, 160)]
    assert _heirs(db, p, branch=br.id) == _heirs(db, p) and _heirs(db, p, branch=br.id + 999) == []
    first, alts = product_packs(p, "full", br.id)
    assert (first.name, first.qty) == ("HRACINTA", 5)
    assert [(a.name, a.qty, round(a.weight, 3)) for a in alts] == [("HRACX", 80, 1.21), ("HRAGR", 180, 2.61),
                                                                 ("HRAMST", 160, 3.42)]
    assert len(p.packagings) == 1  # nada gravado no SKU


def test_without_mixed_packs_the_plan_does_not_change(client, db):
    br, *_m, p = _setup(db, "HRB", mixed=False)
    first, alts = product_packs(p, "full", br.id)
    assert first.name == "HRBCINTA" and alts == ()


def test_inherited_never_becomes_the_first_option(client, db):
    br, *_m, p = _setup(db, "HRC")
    p.packagings[0].branches = []
    db.commit()
    assert product_packs(p, "full", br.id) == (None, ())


def test_own_packaging_wins_over_the_inherited(client, db):
    br, cinta, cx, big, mst, p = _setup(db, "HRD")
    p.packagings.append(ProductPackaging(model=cx, name=cx.code, inner=p.packagings[0], inner_qty=10, sort=2))
    db.commit()
    assert _heirs(db, p) == [("GR", "CINTA", 36, 180), ("MST", "CX", 2, 100)]  # o master usa a caixa de 10 do SKU
    assert _heirs(db, p, branch=br.id) == [("GR", "CINTA", 36, 180)]  # a caixa do SKU não está habilitada na filial


def test_skip_in_this_sku_and_use_again(client, db):
    br, cinta, cx, big, mst, p = _setup(db, "HRE")
    url = f"/products/{p.id}/packagings"
    page = client.get(url).text
    assert page.count("Não usar neste SKU") == 3 and "Voltar a usar" not in page and "herdada de HRECINTA" in page
    _skip(client, p, cx, "0")
    assert _heirs(db, p) == [("GR", "CINTA", 36, 180)]  # sem a caixa, o master que só chega por ela também sai
    assert _heirs(db, p, skipped=True) == [("CX", "CINTA", 16, 80)]
    page = client.get(url).text
    assert page.count("Não usar neste SKU") == 1 and page.count("Voltar a usar") == 1
    _skip(client, p, cx, "1")
    assert len(_heirs(db, p)) == 3 and _heirs(db, p, skipped=True) == []
    assert "herdada de HRECINTA" in client.get(f"/products/{p.id}").text


def test_model_page_lists_outer_models_and_who_inherits(client, db):
    import re

    from services.packaging import outer_models

    br, cinta, cx, big, mst, p = _setup(db, "HRG")
    p2 = Product(sku="HRG-2", name="Dois")
    p2.packagings.append(ProductPackaging(model=cinta, name=cinta.code, inner_qty=5, sort=1))
    p2.packagings.append(ProductPackaging(model=cx, name=cx.code, inner_qty=16, sort=2))
    db.add(p2)
    db.commit()
    _skip(client, p, big, "0")
    db.expire_all()
    got = [(r["model"].code, r["qty"], r["heirs"], r["skipped"], r["own"]) for r in outer_models(db, cinta)]
    assert got == [("HRGCX", 16, 1, 0, 1), ("HRGGR", 36, 1, 1, 0)]
    # o master: herdado por quem herda ou tem a caixa
    assert [(r["model"].code, r["heirs"]) for r in outer_models(db, cx)] == [("HRGMST", 2)]
    page = client.get(f"/packaging-models/{cinta.id}/edit").text
    table = page[page.index('id="outerTable"'):].split("</table>")[0]
    assert re.findall(r'href="/packaging-models/(\d+)/edit"', table) == [str(cx.id), str(big.id)]
    assert 'id="outerTable"' not in client.get(f"/packaging-models/{mst.id}/edit").text


def test_circular_hierarchy_does_not_hang(client, db):
    br, cinta, cx, big, mst, p = _setup(db, "HRH")
    cx.contents.insert(0, PackagingModelContent(inner_model=mst, qty=1, sort=0))
    db.commit()
    assert "GR" in [h[0] for h in _heirs(db, p)]
    assert client.get(f"/products/{p.id}/packagings").status_code == 200
    assert client.get(f"/packaging-models/{cinta.id}/edit").status_code == 200


def test_hierarchy_changes_invalidate_the_stored_optimization(client, db):
    """Não usar, voltar a usar e mudar o Contém: o resultado guardado deixa de valer e os SKUs que herdam o modelo
    entram no recálculo das bins."""
    from services.or_engine import _fingerprint
    from services.packaging import inheriting_ids

    br, cinta, cx, big, mst, p = _setup(db, "HRI")

    def mark():
        db.expire_all()
        return [x for x in _fingerprint(db) if x[0] in ("packaging_model_contents", "product_packaging_skips")]

    start = mark()
    _skip(client, p, cx, "0")
    skipped = mark()
    _skip(client, p, cx, "1")
    assert skipped != start and mark() == start
    assert inheriting_ids(db, [cx.id]) == inheriting_ids(db, [mst.id]) == {p.id} and inheriting_ids(db, [cinta.id]) == set()
    _edit(client, cx, [(cinta.id, 12)])
    assert mark() != start and _heirs(db, p)[0] == ("CX", "CINTA", 12, 60)
    _edit(client, cx, [])
    assert _heirs(db, p) == [("GR", "CINTA", 36, 180)] and inheriting_ids(db, [mst.id]) == set()
    r = client.post(f"/packaging-models/{big.id}/delete", follow_redirects=False)
    assert "msg_level=danger" not in r.headers["location"]
    assert _heirs(db, p) == []


def test_import_of_contents_reaches_the_skus(client, db):
    from services.packaging_recalc import after_import

    br, cinta, cx, big, mst, p = _setup(db, "HRJ")
    new = _model("HRJNOVO", (30, 40, 50), None, [(cinta, 50)])
    db.add(new)
    assert after_import(db, set(), {"HRJNOVO"}) == []
    db.commit()
    assert ("NOVO", "CINTA", 50, 250) in _heirs(db, p)


def _edit(client, m, contents):
    data = {"code": m.code, "name": m.name, "height": 20, "width": 20, "length": 32, "tare": "0.25",
            "cont_idx": [str(i) for i in range(len(contents))]}
    for i, (mid, q) in enumerate(contents):
        data[f"cont_model_{i}"], data[f"cont_qty_{i}"] = mid, q
    r = client.post(f"/packaging-models/{m.id}/edit", data=data, follow_redirects=False)
    assert r.status_code == 303, r.text[:500]
