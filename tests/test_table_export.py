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


def _xlsx(r):
    return list(load_workbook(io.BytesIO(r.content)).active.iter_rows(values_only=True))


def test_code_that_looks_like_number_stays_text(client, db):
    """184.182 é o SKU, não 184182; as quantidades da mesma tabela continuam números."""
    from models import Product

    db.add_all([Product(sku="184.182", name="10.500", height=Decimal("1.5"), weight=Decimal(2)),
                Product(sku="184183", name="Produto 184.18", height=Decimal(1234), weight=Decimal(2))])
    db.commit()
    rows = _xlsx(client.get("/products?q=184&_export=xlsx"))
    head = list(rows[0])
    got = {r[0]: r for r in rows[1:]}
    assert set(got) == {"184.182", "184183"}  # o SKU só de algarismos também é texto
    assert got["184.182"][1] == "10.500" and got["184.182"][head.index("Alt.")] == 1.5
    assert got["184183"][head.index("Alt.")] == 1234  # 1.234 na tela, alinhado à direita: número


def test_cell_kinds():
    from services.table_export import Cell, cell_number

    def n(text, kind="", code=False, dec=",", th="."):
        v = cell_number(Cell(text, kind), code, dec, th)
        return v and v[0]

    assert n("184.182") is None and n("184.182", "code") is None and n("184.182", code=True) is None
    assert n("184.182", "num") == 184182 and n("184.182", "num", True) == 184182
    assert n("184182", code=True) is None and n("12", "code") == 12 and n("12,5") == 12.5 and n("12,50", "code") is None
    assert n("12,5%", "code") == 0.125
    assert n("184.180", "code", dec=".", th=",") is None  # em inglês o ponto é decimal: viraria 184,18
    for sp in (" ", "\u202f"):  # francês
        assert n(f"184{sp}182", th="\u202f") is None and n(f"184{sp}182", "num", th="\u202f") == 184182
    # a marca vem da classe da célula ou de um elemento dentro dela; à direita é sempre número
    t = tables('<table><tr><td class="mono">1</td><td><a class="mono x">2</a></td><td class="text-end mono">3</td>'
               '<td class="text-end"><b class="mono">4</b></td><td>5</td></tr></table>')
    assert [c.kind for c in clean(t[0]["rows"], 0)[0]] == ["code", "code", "num", "num", ""]


def test_browser_table_kinds(client):
    body = {"fmt": "xlsx", "head": 1, "title": "t", "kinds": {"1,2": "num", "2,1": "code"},
            "rows": [["", "Ref.", "Qtd.", "SKU"], ["", "184.182", "184.182", "184182"], ["", "7,10", "3", "184.182"]]}
    rows = _xlsx(client.post("/export/table", json=body))
    assert rows[1:] == [("184.182", 184182, "184182"), ("7,10", 3, "184.182")]  # a coluna vazia saiu e as marcas acompanham
    assert client.post("/export/table", json={**body, "kinds": "x"}).status_code == 422
    r = client.post("/export/table", json={**body, "fmt": "csv"})
    assert "184.182;184.182;184182" in r.content.decode("utf-8-sig")
