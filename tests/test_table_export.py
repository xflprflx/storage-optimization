"""Exportar tabelas (Excel/CSV): lista paginada inteira pelo servidor, tabela lida pelo navegador e a leitura do HTML."""
import csv
import io
from decimal import Decimal

from openpyxl import load_workbook

from services.table_export import clean, mark_tables, tables


def test_reader_rules():
    html = ('<script>var s = "<table>";</script><table class="table"><thead><tr><th><input type="checkbox"></th><th>SKU</th>'
            '<th class="d-none d-md-table-cell">Peso</th><th>Ações</th></tr></thead><tbody>'
            '<tr><td><input type="checkbox"></td><td>A1<div class="d-sm-none">só no celular</div></td>'
            '<td class="d-none d-md-table-cell">1,5</td><td><a class="btn"><i class="bi bi-pencil"></i></a></td></tr>'
            '<tr><td></td><td colspan="2">X &amp; Y</td><td></td></tr>'
            '<tr><td></td><td><select><option>a</option><option selected>b</option></select></td><td><input value="7"></td><td></td></tr>'
            '</tbody></table><!-- <table> --><table><tr><td>1</td><td>2</td></tr></table>')
    marked = mark_tables(html)
    assert marked.count("data-nk-ti") == 2 and 'var s = "<table>"' in marked
    t = tables(marked)
    assert [x["idx"] for x in t] == [0, 1]
    assert clean(t[0]["rows"], t[0]["head"]) == [["SKU", "Peso"], ["A1", "1,5"], ["X & Y", ""], ["b", "7"]]


def test_export_paginated_list_and_screens(client, db):
    from models import Product

    db.add_all([Product(sku=f"EXP-{i:03d}", name=f"Produto {i}", height=Decimal("1.5"), weight=Decimal(2))
                for i in range(1, 76)])
    db.commit()
    page = client.get("/products?q=EXP-")
    assert page.status_code == 200 and 'data-nk-ti="0"' in page.text and "pagination" in page.text
    ti = page.text.index('data-nk-ti=')  # a tabela da lista
    idx = page.text[ti:ti + 20].split('"')[1]

    r = client.get(f"/products?q=EXP-&_export=xlsx&_t={idx}")
    assert r.status_code == 200 and "spreadsheetml" in r.headers["content-type"]
    assert "attachment" in r.headers["content-disposition"] and ".xlsx" in r.headers["content-disposition"]
    ws = load_workbook(io.BytesIO(r.content)).active
    rows = list(ws.iter_rows(values_only=True))
    assert rows[0][0] == "SKU"  # a caixa de marcar saiu
    skus = [row[0] for row in rows[1:]]
    assert len(skus) == 75 and skus[0] == "EXP-001" and skus[-1] == "EXP-075"  # todas as páginas
    head = list(rows[0])
    assert rows[1][head.index("Alt.")] == 1.5  # número de verdade no Excel
    assert rows[1][head.index("Comp.")] is None  # "—" da tela = vazio

    r = client.get("/products?q=EXP-&_export=csv")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    text = r.content.decode("utf-8-sig")
    data = list(csv.reader(io.StringIO(text), delimiter=";"))
    assert data[0][0] == "SKU" and len(data) == 76

    # sem _export a tela continua normal; formato desconhecido também
    assert "text/html" in client.get("/products?q=EXP-&_export=pdf").headers["content-type"]
    # outras telas com tabela
    for url in ("/branches", "/warehouses", "/bin-types", "/locations", "/stock", "/standard-measures", "/lock-reasons"):
        r = client.get(url + "?_export=xlsx")
        assert r.status_code == 200 and "spreadsheetml" in r.headers["content-type"], url


def test_export_table_from_browser(client):
    body = {"fmt": "xlsx", "head": 1, "title": "Resultado da importação",
            "rows": [["", "Linha", "Mensagem"], ["", "2", "=1+1"], ["", "3", "ok"]]}
    r = client.post("/export/table", json=body)
    assert r.status_code == 200 and "resultado-da-importacao" in r.headers["content-disposition"]
    rows = list(load_workbook(io.BytesIO(r.content)).active.iter_rows(values_only=True))
    assert rows == [("Linha", "Mensagem"), (2, "'=1+1"), (3, "ok")]  # coluna vazia saiu; texto não vira fórmula
    r = client.post("/export/table", json={**body, "fmt": "csv"})
    assert r.content.decode("utf-8-sig").splitlines()[0] == "Linha;Mensagem"
    assert client.post("/export/table", json={"fmt": "pdf", "rows": []}).status_code == 422
    assert client.post("/export/table", json={"fmt": "csv", "rows": [["", ""]]}).status_code == 422
