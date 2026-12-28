"""Medidas da embalagem mudaram: a otimização guardada deixa de valer, a divisão nas bins é refeita e Recalcular
Capacidade mostra e grava o que cabe hoje."""
import re
from decimal import Decimal as D

from sqlalchemy import select


def _setup(db, pre):
    from models import (BinType, Branch, LocationBin, PackagingModel, PackagingModelContent, PackagingPallet, Product,
                        ProductPackaging, StockItem, StorageLocation)

    br = Branch(code=f"{pre}B", name="Recalc", unitization="full")
    cx = BinType(code=f"{pre}X", name="Caixas", height=D(40), width=D(40), length=D(40), store_as="cases")
    pal = BinType(code=f"{pre}P", name="Palete", height=D(15), width=D(100), length=D(120), store_as="pallet",
                  open_top=True, over_cm=D(120))
    m = PackagingModel(code=f"{pre}CX", name="Caixa", height=D(20), width=D(20), length=D(20), tare=D("0.5"))
    mst = PackagingModel(code=f"{pre}MST", name="Master", height=D(40), width=D(40), length=D(40))
    mst.contents.append(PackagingModelContent(inner_model=m, qty=8, sort=1))
    db.add_all([br, cx, pal, m, mst])
    db.flush()
    loc = StorageLocation(branch_id=br.id, aisle=pre, bay="01", level="1", address=f"{pre}-01-1")
    p1 = Product(sku=f"{pre}-1", name="Um", height=D(10), width=D(10), length=D(10), weight=D(1))
    p2 = Product(sku=f"{pre}-2", name="Dois", height=D(10), width=D(10), length=D(10), weight=D(1))
    p3 = Product(sku=f"{pre}-3", name="Sem medidas")
    db.add_all([loc, p1, p2, p3])
    db.flush()
    k1 = ProductPackaging(model=m, name=m.code, inner_qty=8, weight=D("8.5"), sort=1, branches=[br])
    k1.pallets.append(PackagingPallet(pallet_type=pal, layer=30, layers=6))
    p1.packagings.append(k1)
    db.flush()
    p1.packagings.append(ProductPackaging(model=mst, name=mst.code, inner=k1, inner_qty=8, weight=D(68), sort=2))
    p2.packagings.append(ProductPackaging(model=m, name=m.code, inner_qty=6, weight=D("6.5"), sort=1))  # do fornecedor
    p3.packagings.append(ProductPackaging(model=m, name=m.code, inner_qty=5, sort=1))
    db.add_all([LocationBin(location_id=loc.id, bin_type_id=cx.id, quantity=3),
                StockItem(product_id=p1.id, location_id=loc.id, quantity=D(100))])
    db.commit()
    return br, m, mst, loc, p1, p2, p3


def _edit(client, m, dims, **extra):
    h, w, ln = dims
    return client.post(f"/packaging-models/{m.id}/edit", follow_redirects=False,
                       data={"code": m.code, "name": m.name, "height": h, "width": w, "length": ln, "tare": "0.5", **extra})


def _qty(db, p):
    db.expire_all()
    return [(k.inner_qty, float(k.weight) if k.weight is not None else None, [(x.layer, x.layers) for x in k.pallets])
            for k in p.packagings]


def test_recalc_button_previews_and_applies(client, db):
    br, m, mst, loc, p1, p2, p3 = _setup(db, "RCA")
    assert 'value="recalc"' in client.get(f"/packaging-models/{m.id}/edit").text
    assert 'value="recalc"' not in client.get("/packaging-models/new").text
    # medidas novas: salva, não grava nada nos SKUs e abre a conferência com o aviso
    r = _edit(client, m, (20, 20, 40))
    assert r.headers["location"].startswith(f"/packaging-models/{m.id}/recalc?") and "msg_level=warning" in r.headers["location"]
    assert "msg=Modelo+de+embalagem+RCACX+atualizado.+2+SKU" in r.headers["location"]
    assert _qty(db, p1) == [(8, 8.5, [(30, 6)]), (8, 68.0, [])]
    page = client.get(r.headers["location"]).text
    assert re.findall(r'name="ids" value="(\d+)" (checked)?', page) == [(str(p1.id), "checked"), (str(p2.id), "checked")]
    assert "RCA-3" in page and "o produto não tem altura" in page
    from services.field_help import find

    assert all(find(f"/packaging-models/{m.id}/recalc", key)["t"] != "" for key in ("ids", "cont_ids", "#check-all"))
    cont = re.findall(r'name="cont_ids" value="(\d+)" checked', page)
    assert len(cont) == 1
    # só o marcado muda; a cadeia inteira dele (caixa → master) e o Contém também
    r = client.post(f"/packaging-models/{m.id}/recalc", data={"ids": [p1.id], "cont_ids": cont}, follow_redirects=False)
    assert r.status_code == 303
    assert _qty(db, p1) == [(16, 16.5, [(15, 6)]), (4, 66.0, [])]
    assert _qty(db, p2) == [(6, 6.5, [])] and _qty(db, p3) == [(5, None, [])]
    db.refresh(mst)
    assert [c.qty for c in mst.contents] == [4]
    # o que ficou de fora continua na lista; o já recalculado sai
    page = client.get(f"/packaging-models/{m.id}/recalc").text
    assert re.findall(r'name="ids" value="(\d+)"', page) == [str(p2.id)]
    # nada marcado: avisa. Botão sem mudar medida: abre a conferência; salvar normal: volta à lista
    r = client.post(f"/packaging-models/{m.id}/recalc", data={}, follow_redirects=False)
    assert "msg_level=warning" in r.headers["location"]
    assert _edit(client, m, (20, 20, 40), then="recalc").headers["location"].startswith(f"/packaging-models/{m.id}/recalc?")
    assert _edit(client, m, (20, 20, 40)).headers["location"].startswith("/packaging-models?")


def test_low_and_high_pallet_and_weight_only(client, db):
    from models import PackagingPallet
    from services.packaging_recalc import plan

    br, m, mst, loc, p1, p2, p3 = _setup(db, "RCB")
    k = p1.packagings[0]
    k.pallets.append(PackagingPallet(pallet_type=k.pallets[0].pallet_type, layer=30, layers=2))
    p2.packagings[0].inner_qty, p2.packagings[0].weight = 8, D("8.7")  # peso medido na balança
    db.commit()
    rows = {r.product.sku: r for r in plan(db, m).rows}
    assert list(rows) == ["RCB-2"] and rows["RCB-2"].only_weight
    m.length = D(40)
    db.commit()
    row = plan(db, m).rows[0]
    assert [(a, b) for _pp, a, b in row.lines[0].pallets] == [(15, 6), (15, 2)]


def test_bins_follow_new_measures(client, db, settings):
    """Caixa maior: a divisão calculada nas bins é refeita ao salvar o modelo e a embalagem; a conferida fica."""
    from models import BinContent
    from services.bin_content_service import refresh_contents

    settings.save(db, {"arr_overflow": "out"})  # cada bin só até a capacidade
    br, m, mst, loc, p1, p2, p3 = _setup(db, "RCC")
    refresh_contents(db, [loc.id])
    db.commit()

    def inside():
        db.expire_all()
        return [int(q) for q in db.scalars(select(BinContent.quantity).where(BinContent.location_id == loc.id)
                                           .order_by(BinContent.seq))]

    assert inside() == [34, 33, 33]
    _edit(client, m, (30, 30, 40))
    assert inside() == [8, 8, 8]  # uma caixa de 8 por bin
    k = p1.packagings[0]
    client.post(f"/products/{p1.id}/packagings/{k.id}/edit",
                data={"model_id": m.id, "inner_qty": "10", "sort": "1", "branch_ids": br.id})
    assert inside() == [10, 10, 10]
    client.post(f"/packaging-models/{m.id}/recalc", data={"ids": [p1.id]})
    assert inside() == [34, 33, 33]  # 36 por caixa
    for c in db.scalars(select(BinContent).where(BinContent.location_id == loc.id)):
        c.presumed = False
    db.commit()
    _edit(client, m, (40, 40, 80))  # não cabe mais na bin: o conferido não é mexido
    assert inside() == [34, 33, 33]


def test_optimization_notices_packaging_changes(client, db):
    """O resultado guardado (cache e Aplicar) deixa de valer quando algo da embalagem muda."""
    from services import run_store
    from services.run_history import data_fingerprint

    br, m, mst, loc, p1, p2, p3 = _setup(db, "RCD")

    def stale(change) -> bool:
        token = run_store.save(db, "address", [loc.id], [])
        assert run_store.load(db, token, "address", [loc.id])[0] is not None
        change()
        db.commit()
        return run_store.load(db, token, "address", [loc.id])[0] is None

    k = p1.packagings[0]
    before = data_fingerprint(db)
    assert stale(lambda: setattr(m, "length", D(41)))
    assert data_fingerprint(db) != before
    assert stale(lambda: setattr(k, "inner_qty", 9))
    assert stale(lambda: setattr(k.pallets[0], "layers", 4))
    assert stale(lambda: k.branches.clear())


def test_imports_refresh_bins_and_warn(db, tmp_path, settings):
    from models import BinContent
    from services.bin_content_service import refresh_contents
    from services.master_importer import MasterOptions, import_packaging_models, import_packagings
    from services.product_importer import ImportOptions, import_products

    settings.save(db, {"arr_overflow": "out"})
    br, m, mst, loc, p1, p2, p3 = _setup(db, "RCE")
    refresh_contents(db, [loc.id])
    db.commit()
    lid, f = loc.id, tmp_path / "a.csv"

    def inside():
        db.expire_all()
        return [int(q) for q in db.scalars(select(BinContent.quantity).where(BinContent.location_id == lid)
                                           .order_by(BinContent.seq))]

    f.write_text("Codigo;Altura;Largura;Comprimento\nRCECX;30;30;40\n", encoding="utf-8")
    cols = {"code": 0, "height": 1, "width": 2, "length": 3}
    res = import_packaging_models(db, f, cols, MasterOptions())
    assert inside() == [8, 8, 8]
    assert [n for n in res.notes if "Recalcular Capacidade" in n] == [
        "RCECX: 2 SKU(s) com quantidade ou paletização diferente da calculada pelas medidas novas. Abra o modelo de "
        "embalagem e use Recalcular Capacidade."]
    assert import_packaging_models(db, f, cols, MasterOptions()).notes == []  # mesmas medidas: sem aviso
    f.write_text("SKU;Modelo;Qtd\nRCE-1;RCECX;12\n", encoding="utf-8")
    import_packagings(db, f, {"sku": 0, "model": 1, "qty": 2}, MasterOptions())
    assert inside() == [12, 12, 12]
    f.write_text("SKU;Qtd\nRCE-1;15\n", encoding="utf-8")
    import_products(db, f, {"sku": 0, "case_qty": 1}, ImportOptions())
    assert inside() == [15, 15, 15]
