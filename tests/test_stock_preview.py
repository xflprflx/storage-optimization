"""Prévia da importação de saldos (nada gravado até confirmar) e liberação das posições que esvaziaram."""
import html
import re
from decimal import Decimal

import pytest
from sqlalchemy import select

from models import Branch, Product, StockItem, StockPolicy, StorageLocation, Warehouse
from services.stock_importer import StockImportOptions, import_stock
from services.stock_preview import base_signature, preview_stock

MAP = {"branch_code": 0, "warehouse_code": 1, "location": 2, "sku": 3}


@pytest.fixture()
def base(client, db, tmp_path, request):
    """Filial própria: P1 com 10 em A-1 (W1), P2 com 5 em A-2 (W1) e 7 em B-1 (W2)."""
    code = "PV" + str(abs(hash(request.node.name)) % 10**8)
    db.add_all([Branch(code=code, name=code), Product(sku=f"{code}-1", name="Um"), Product(sku=f"{code}-2", name="Dois")])
    db.commit()

    class B:
        def file(self, *rows):
            f = tmp_path / "saldos.csv"
            f.write_text("Filial;Armazem;Posicao;SKU;Qtd\n" + "".join(
                f"{code};{w};{a};{code}-{p};{q}\n" for w, a, p, q in rows), encoding="utf-8")
            return f

        def imp(self, *rows, **o):
            return import_stock(db, self.file(*rows), MAP, [4], StockImportOptions(**o))

        def pv(self, *rows, **o):
            return preview_stock(self.file(*rows), MAP, [4], StockImportOptions(**o))

        def stock(self):
            db.expire_all()
            return {(p[-1], a): float(q) for p, a, q in db.execute(
                select(Product.sku, StorageLocation.address, StockItem.quantity)
                .join(StockItem, StockItem.product_id == Product.id)
                .join(StorageLocation, StorageLocation.id == StockItem.location_id)
                .join(Branch, Branch.id == StorageLocation.branch_id).where(Branch.code == code))}

        def occupied(self):
            db.expire_all()
            return {a: o for a, o in db.execute(select(StorageLocation.address, StorageLocation.is_occupied)
                                                .join(Branch, Branch.id == StorageLocation.branch_id)
                                                .where(Branch.code == code))}

    b = B()
    b.code = code
    b.imp((f"{code}W1", "A-1", 1, 10), (f"{code}W1", "A-2", 2, 5), (f"{code}W2", "B-1", 2, 7))
    b.w1, b.w2 = f"{code}W1", f"{code}W2"
    assert b.stock() == {("1", "A-1"): 10, ("2", "A-2"): 5, ("2", "B-1"): 7}
    return b


def test_preview_writes_nothing_and_matches_import(base, db):
    rows = [(base.w1, "A-9", 1, 12), (base.w1, "A-2", 2, 6)]
    sig, st, occ = base_signature(db), base.stock(), base.occupied()
    n = [len(db.scalars(select(m.id)).all()) for m in (Branch, Warehouse, StorageLocation, Product, StockPolicy)]
    pv = base.pv(*rows, zero_missing=True)
    assert pv.signature == sig == base_signature(db)
    assert (base.stock(), base.occupied()) == (st, occ)
    assert n == [len(db.scalars(select(m.id)).all()) for m in (Branch, Warehouse, StorageLocation, Product, StockPolicy)]

    [m] = pv.moves
    assert (m["sku"], [x["address"] for x in m["src"]], [x["address"] for x in m["dst"]], m["delta"]) == (
        f"{base.code}-1", ["A-1"], ["A-9"], 2)
    assert [(x["address"], x["before"], x["after"]) for x in pv.changed] == [("A-2", 5, 6)]
    assert (pv.zeroed, pv.added, pv.duplicated, pv.reserved) == ([], [], [], [])
    assert [x["address"] for x in pv.created] == ["A-9"]
    assert [x["address"] for x in pv.freed] == ["A-1"]
    assert [(x["warehouse"], x["items"], x["qty"]) for x in pv.absent] == [(base.w2, 1, 7)]
    assert pv.units_after - pv.units_before == 3

    r = base.imp(*rows, zero_missing=True)
    assert base.stock() == {("1", "A-9"): 12, ("2", "A-2"): 6, ("2", "B-1"): 7}
    assert base.occupied() == {"A-1": False, "A-2": True, "A-9": True, "B-1": True}
    assert (r.stock_items_zeroed, len(r.freed_ids)) == (1, 1)


def test_preview_warns_duplicated_balance(base):
    pv = base.pv((base.w1, "A-9", 1, 10))  # mudou de posição, sem zerar os ausentes
    [d] = pv.duplicated
    assert (d["sku"], [x["address"] for x in d["new"]], [x["address"] for x in d["kept"]]) == (
        f"{base.code}-1", ["A-9"], ["A-1"])
    assert pv.moves == [] and [x["address"] for x in pv.added] == ["A-9"]
    # com um erro no arquivo, nada é zerado: o aviso continua
    pv = base.pv((base.w1, "A-9", 1, 10), (base.w1, "A-2", 3, 1), zero_missing=True)
    assert (pv.result.error_count, len(pv.duplicated), pv.zeroed) == (1, 1, [])


def test_preview_survives_discarded_chunk(base, db):
    """Um lote que falha é desfeito só dentro da prévia; a base continua intacta."""
    st = base.stock()
    pv = base.pv(("X" * 31, "A-1", 1, 3))  # código de armazém longo demais: o lote inteiro é descartado
    assert pv.result.error_count == 1 and not pv.has_changes
    assert base.stock() == st


def test_item_without_stock_keeps_default_reserved(base):
    rows = [(base.w1, "A-2", 2, 5)]  # P1 sumiu do arquivo: sem saldo em lugar nenhum
    pv = base.pv(*rows, zero_missing=True)
    assert [x["address"] for x in pv.zeroed] == ["A-1"]
    assert pv.freed == [] and [x["address"] for x in pv.reserved] == ["A-1"]
    base.imp(*rows, zero_missing=True)
    assert base.stock() == {("2", "A-2"): 5, ("2", "B-1"): 7}
    assert base.occupied()["A-1"] is True


def test_release_off_keeps_zero_and_next_import_cleans(base):
    rows = [(base.w1, "A-9", 1, 10), (base.w1, "A-2", 2, 5)]
    base.imp(*rows, zero_missing=True, release_empty=False)
    assert base.stock()[("1", "A-1")] == 0 and base.occupied()["A-1"] is True
    r = base.imp(*rows, zero_missing=True)  # o zerado que sobrou da importação anterior também sai
    assert ("1", "A-1") not in base.stock() and base.occupied()["A-1"] is False
    assert (r.stock_items_zeroed, len(r.freed_ids)) == (0, 1)


def test_zero_line_in_file(base):
    """Linha com 0: sai do endereço se o item tem saldo em outro da filial; senão, fica como atribuição."""
    base.imp((base.w1, "A-1", 1, 0), (base.w1, "A-9", 1, 10))
    assert ("1", "A-1") not in base.stock() and base.occupied()["A-1"] is False
    base.imp((base.w1, "A-9", 1, 0))
    assert base.stock()[("1", "A-9")] == 0 and base.occupied()["A-9"] is True


def _post(client, base, rows, **extra):
    r = client.post("/imports/stock/upload", files={"file": ("saldos.csv", base.file(*rows).read_bytes(), "text/csv")},
                    data={"has_header": "1"})
    form = {"token": re.search(r'name="token" value="([^"]+)"', r.text).group(1), "has_header": "1",
            "filename": "saldos.csv", "map_branch_code": "0", "map_warehouse_code": "1", "map_location": "2",
            "map_sku": "3", "qty_columns": "4", "release_empty": "1", **extra}
    return form, client.post("/imports/stock/process", data=form)


def test_screen_flow(client, base, db):
    rows = [(base.w1, "A-9", 1, 10), (base.w1, "A-2", 2, 5)]
    st = base.stock()
    form, r = _post(client, base, rows, zero_missing="1")
    assert r.status_code == 200 and 'id="pvMoves"' in r.text and 'id="pvAbsent"' in r.text
    assert base.stock() == st
    hidden = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', r.text.split('id="previewForm"')[1].split("</form>")[0]))
    assert {k: hidden[k] for k in form} == form

    # voltar: colunas e opções como estavam
    back = client.post("/imports/stock/process", data={**hidden, "step": "edit"})
    assert back.status_code == 200 and 'id="mapForm"' in back.text
    assert re.search(r'name="zero_missing"[^>]*checked', back.text) and base.stock() == st

    # a base mudou depois da prévia: nada é gravado e a prévia é refeita
    si = db.scalar(select(StockItem).join(Product).where(Product.sku == f"{base.code}-1"))
    si.quantity = Decimal(11)
    db.commit()
    r = client.post("/imports/stock/process", data={**hidden, "step": "save"})
    assert 'id="pvStale"' in r.text and base.stock() == {**st, ("1", "A-1"): 11}

    seen = re.search(r'name="seen" value="(\w+)"', r.text).group(1)
    assert seen != hidden["seen"]
    r = client.post("/imports/stock/process", data={**hidden, "seen": seen, "step": "save"})
    assert r.status_code == 200 and 'id="previewForm"' not in r.text
    assert base.stock() == {("1", "A-9"): 10, ("2", "A-2"): 5, ("2", "B-1"): 7}
    assert base.occupied()["A-1"] is False


@pytest.mark.parametrize("ref", [b"A1", b"A1:E2", b"A1:XFD1048576"])
@pytest.mark.parametrize("release", ["1", ""])
def test_zero_missing_with_a_spreadsheet_that_declares_the_wrong_size(client, base, db, tmp_path, monkeypatch, ref, release):
    """O caso da produção, pela tela: a planilha diz que tem menos linhas do que tem, com "Zerar saldos ausentes" ligado.
    A prévia e a gravação leem até a última linha: só zera o que não está mesmo na planilha."""
    import io
    import zipfile

    from openpyxl import Workbook

    import services.stock_preview as sp

    c, w1, w2 = base.code, base.w1, base.w2
    # saldos existentes: os 3 da base + 40 endereços do item 1; o item 2 em A-2 é o único que não vem na planilha
    base.imp(*[(w1, f"C-{i}", 1, i) for i in range(1, 41)])
    before = base.stock()
    assert len(before) == 43
    wb = Workbook()
    for r in [["Filial", "Armazem", "Posicao", "SKU", "Qtd"], [c, w1, "A-1", f"{c}-1", 10],
              *[[c, w1, f"C-{i}", f"{c}-1", i + (100 if i == 40 else 0)] for i in range(1, 41)],
              [], [c, w2, "B-1", f"{c}-2", 7], [c, w2, "B-9", f"{c}-1", 3]]:
        wb.active.append(r)
    raw, bad = io.BytesIO(), io.BytesIO()
    wb.save(raw)
    with zipfile.ZipFile(raw) as zi, zipfile.ZipFile(bad, "w") as zo:
        for n in zi.namelist():
            d = zi.read(n)
            if n.endswith("sheet1.xml"):
                d, k = re.subn(rb'<dimension ref="[^"]*"', b'<dimension ref="' + ref + b'"', d)
                assert k == 1
            zo.writestr(n, d)
    want = {**before, ("1", "C-40"): 140, ("1", "B-9"): 3}
    del want[("2", "A-2")]

    shown = []
    real = sp.preview_stock
    monkeypatch.setattr(sp, "preview_stock", lambda *a, **k: shown.append(real(*a, **k)) or shown[-1])
    r = client.post("/imports/stock/upload", files={"file": ("saldos.xlsx", bad.getvalue())}, data={"has_header": "1"})
    form = {"token": re.search(r'name="token" value="([^"]+)"', r.text).group(1), "has_header": "1",
            "filename": "saldos.xlsx", "map_branch_code": "0", "map_warehouse_code": "1", "map_location": "2",
            "map_sku": "3", "qty_columns": "4", "zero_missing": "1", "release_empty": release}
    r = client.post("/imports/stock/process", data=form)
    assert r.status_code == 200 and base.stock() == before  # a prévia não grava
    [pv] = shown
    assert (pv.result.rows_read, pv.result.rows_ok, pv.result.error_count) == (43, 43, 0)
    assert [(x["address"], x["before"], x["after"]) for x in pv.changed] == [("C-40", 40, 140)]
    assert [x["address"] for x in pv.zeroed] == ["A-2"] and pv.moves == []
    assert [x["address"] for x in pv.added] == ["B-9"]

    hidden = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">',
                             r.text.split('id="previewForm"')[1].split("</form>")[0]))
    r = client.post("/imports/stock/process", data={**hidden, "step": "save"})
    assert r.status_code == 200 and 'id="previewForm"' not in r.text and len(shown) == 1  # gravou o que foi visto
    got = base.stock()
    assert {k: v for k, v in got.items() if v} == want  # sem liberar as posições, o ausente fica com 0
    assert set(got) - set(want) == (set() if release else {("2", "A-2")})
    # o gravado é o que a prévia mostrou: aplicar as diferenças dela ao saldo de antes dá o mesmo resultado
    calc = dict(before)
    for x in pv.changed + pv.zeroed + pv.added:
        calc[(x["sku"][-1], x["address"])] = float(x["after"])
    assert {k: v for k, v in calc.items() if v} == want
    assert float(pv.units_after - pv.units_before) == sum(want.values()) - sum(before.values())


def _save(client, r):
    """Confirma a prévia que está na tela."""
    hidden = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">',
                             r.text.split('id="previewForm"')[1].split("</form>")[0]))
    return client.post("/imports/stock/process", data={**hidden, "step": "save"})


@pytest.mark.parametrize("text, qty", [
    ("1E5", 100000), ("1e+05", 100000), ("1,5E3", 1500), ("1.5E3", 1500), ("1.234,5E2", 123450), ("25E-1", 2.5),  # científica
    ("10,5", 10.5), ("1.234,56", 1234.56), ("1,234.56", 1234.56), ("1.234.567", 1234567), ("1234.56", 1234.56),  # as de sempre
    ("R$ 12,00", 12), ("12 UN", 12), ("5 EA", 5), ("5EA", 5), ("7 emb", 7), ("1 234,5", 1234.5), ("1 234 567", 1234567), ("1'234.5", 1234.5),
    ("1,234,567.89", 1234567.89), ("1.234", 1.234), (",5", 0.5), ("1.234.567,5 kg.", 1234567.5), ("12 m²", 12)])
def test_quantity_formats_from_preview_to_database(client, base, text, qty):
    """1E5 era gravado como 15: o E era descartado como se fosse uma unidade."""
    st = base.stock()
    _form, r = _post(client, base, [(base.w1, "A-1", 1, text)])
    assert r.status_code == 200 and base.stock() == st  # a prévia não grava
    [x] = base.pv((base.w1, "A-1", 1, text)).changed
    assert (x["address"], float(x["before"]), float(x["after"])) == ("A-1", 10, qty)
    assert _save(client, r).status_code == 200
    assert base.stock() == {**st, ("1", "A-1"): qty}


@pytest.mark.parametrize("kind", ["csv", "xlsx"])
@pytest.mark.parametrize("text", ["1E", "1eX5", "1 E", "1E+", "E5", "1E5E3", "1E5,5", "10 e 5", "1x10^5", "12 CX 5", "1E99", "1E999999999",
                                  "1.2.3", "1 2 3", "12 34", "1.234.56", "1,2345.6", "1.234 567", "1,5.", "0.123.456", "(5)", "−5", "5-"])
def test_malformed_quantity_keeps_balances(client, base, text, kind):
    """1E era gravado como 1 e 1eX5 como 15, e o ausente era zerado. A linha é recusada e a prévia avisa que a zeragem
    não roda; a linha boa é gravada. 1.2.3 e 1 2 3 valiam 123: o milhar tem grupos de 3 algarismos, com o mesmo separador."""
    from io import BytesIO

    from openpyxl import Workbook

    rows = [(base.w1, "A-1", 1, text), (base.w1, "A-9", 2, 3)]  # A-2 não vem no arquivo
    st = base.stock()
    raw = base.file(*rows).read_bytes()
    if kind == "xlsx":
        wb, buf = Workbook(), BytesIO()
        for line in raw.decode().splitlines():
            wb.active.append(line.split(";"))
        wb.save(buf)
        raw = buf.getvalue()
    r = client.post("/imports/stock/upload", files={"file": (f"saldos.{kind}", raw)}, data={"has_header": "1"})
    r = client.post("/imports/stock/process", data={
        "token": re.search(r'name="token" value="([^"]+)"', r.text).group(1), "has_header": "1", "filename": f"saldos.{kind}",
        "map_branch_code": "0", "map_warehouse_code": "1", "map_location": "2", "map_sku": "3", "qty_columns": "4",
        "zero_missing": "1", "release_empty": "1"})
    page = html.unescape(r.text)
    why = "Quantidade negativa (-5) não permitida" if text == "−5" else f"Quantidade inválida na coluna 5: {text!r}"
    assert why in page
    assert "Sincronização NÃO executada: o arquivo teve 1 linha(s) com erro" in page
    assert base.stock() == st
    assert _save(client, r).status_code == 200
    assert base.stock() == {**st, ("2", "A-9"): 3}  # A-1 com 10 e A-2 com 5, como antes


def test_scientific_quantity_in_spreadsheet(base, tmp_path):
    """Na planilha, tanto o número quanto o texto 1E5 valem 100.000."""
    from openpyxl import Workbook

    wb = Workbook()
    for r in [["Filial", "Armazem", "Posicao", "SKU", "Qtd"], [base.code, base.w1, "A-1", f"{base.code}-1", 1e5],
              [base.code, base.w1, "A-2", f"{base.code}-2", "1E5"]]:
        wb.active.append(r)
    wb.save(tmp_path / "s.xlsx")
    pv = preview_stock(tmp_path / "s.xlsx", MAP, [4], StockImportOptions())
    assert [(x["address"], float(x["after"])) for x in pv.changed] == [("A-1", 100000), ("A-2", 100000)]
