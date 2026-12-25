"""Trocar o idioma ou as unidades nas telas que respondem a um envio (POST): nunca um erro 405, sem perder o que já
foi enviado e escolhido."""
import html
import io
import re
import time

import pytest

from models import Branch, PickHistory, SiteProject, StorageLocation

CSV = "Pedido;Data;SKU;Quantidade;Outra\nP1;2026-01-05;LS-1;3;9\nP2;2026-01-06;LS-2;4;8\n"
STOCK = "Filial;Armazem;Posicao;SKU;Saldo;Outra\nHB;HW;LS-01-01;H-SKU1;5;7\n"


def _file(text):
    return {"file": ("dados.csv", io.BytesIO(text.encode()), "text/csv")}


def _next(page):
    """Para onde o seletor de idioma da tela volta."""
    return html.unescape(re.search(r'href="(/lang/en\?next=[^"]*)"', page).group(1))


def _token(page):
    return re.search(r'name="token" value="([^"]+)"', page).group(1)


@pytest.fixture()
def english(client):
    """Troca para o inglês (como o seletor faz) e volta ao padrão no fim."""
    def use():
        assert client.get("/lang/en", follow_redirects=False).status_code == 303

    yield use
    client.cookies.delete("nk_lang")


@pytest.mark.parametrize("path,screen", [
    ("/imports/history/upload", "/imports/history"),
    ("/imports/history/confirm", "/imports/history"),
    ("/imports/stock/process", "/imports/stock"),
    ("/imports/stock/pending/abc", "/imports/stock"),
    ("/layout/plan/rearrange", "/layout/plan"),
    ("/levels/recompose", "/levels"),
    ("/optimization/site/1/upload", "/optimization/site/1"),
    ("/optimization/site/new", "/optimization/site"),
    ("/bulk-delete/products/preview", "/"),
])
def test_address_of_a_submission_opens_the_nearest_screen(client, path, screen):
    r = client.get(path, follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (303, screen)
    assert client.get("/lang/en", params={"next": path}).status_code == 200
    client.cookies.delete("nk_lang")


def test_wrong_method_still_answers_405_outside_the_screens(client):
    assert client.delete("/imports/history").status_code == 405
    assert client.get("/optimization/site/1/layout.json").status_code == 405


def test_history_columns_keep_the_choices(client, db, seeded, english):
    page = client.post("/imports/history/upload", data={"branch_id": seeded["b"]}, files=_file(CSV)).text
    assert 'data-nk-again="action=again"' in page
    assert client.get(_next(page)).status_code == 200  # sem JavaScript: volta à tela de envio
    before = db.query(PickHistory).filter_by(branch_id=seeded["b"]).one().filename
    english()
    r = client.post("/imports/history/confirm", data={
        "action": "again", "token": _token(page), "filename": "dados.csv", "branch_id": seeded["b"], "back": "/imports/history",
        "kind": "orders", "sheet": re.search(r'<option value="([^"]+)" selected', page.split('id="sheet"')[1]).group(1),
        "col_order": "0", "col_sku": "2", "col_qty": "4", "mode": "replace", "tz_from": "UTC", "tz_to": "America/Sao_Paulo"})
    assert r.status_code == 200 and '<html lang="en' in r.text
    assert _token(r.text) == _token(page)  # o arquivo enviado continua valendo
    assert '"qty": 4' in re.search(r"const CHOICE = (.*);", r.text).group(1)
    assert re.search(r'value="replace"[^>]*checked', r.text)
    assert re.search(r'value="UTC" selected', r.text)
    db.expire_all()
    assert db.query(PickHistory).filter_by(branch_id=seeded["b"]).one().filename == before  # nada gravado


@pytest.mark.parametrize("kind", ["products", "stock", "locations"])
def test_import_columns_keep_the_choices(client, seeded, english, kind):
    page = client.post(f"/imports/{kind}/upload", data={"has_header": "1"}, files=_file(STOCK)).text
    assert 'data-nk-again="step=edit"' in page
    field = re.search(r'name="(map_\w+)"', page).group(1)
    english()
    r = client.post(f"/imports/{kind}/process", data={"step": "edit", "token": _token(page), "filename": "dados.csv",
                                                      "has_header": "1", field: "5", "default_branch_code": "HB"})
    assert r.status_code == 200 and '<html lang="en' in r.text and _token(r.text) == _token(page)
    assert re.search(r'value="5" selected', r.text.split(f'name="{field}"')[1].split("</select>")[0])
    assert 'value="HB"' in r.text


def test_stock_preview_is_rebuilt_and_nothing_is_saved(client, db, seeded, english):
    before = db.query(StorageLocation).count()
    page = client.post("/imports/stock/upload", data={"has_header": "1"}, files=_file(STOCK)).text
    data = {"token": _token(page), "filename": "dados.csv", "has_header": "1", "map_branch_code": "0",
            "map_warehouse_code": "1", "map_location": "2", "map_sku": "3", "qty_columns": "4"}
    for name in re.findall(r'name="(map_\w+)"', page):
        data.setdefault(name, "")
    pv = client.post("/imports/stock/process", data=data).text
    assert 'id="previewForm" data-nk-again="step=preview"' in pv
    english()
    seen = re.search(r'name="seen" value="([^"]+)"', pv).group(1)
    r = client.post("/imports/stock/process", data={**data, "seen": seen, "step": "preview"})
    assert r.status_code == 200 and 'id="previewForm"' in r.text and '<html lang="en' in r.text
    db.expire_all()
    assert db.query(StorageLocation).count() == before  # só a prévia


def test_new_branch_project_columns_keep_the_choices(client, db, seeded, english):
    pid = seeded["prj"]
    page = client.post(f"/optimization/site/{pid}/upload", files=_file(CSV)).text
    assert "next=/optimization/site/" in _next(page).replace("%2F", "/")
    sheet = re.search(r'<option value="([^"]+)"', page.split('name="sheet_orders"')[1].split("</option>", 1)[1]).group(1)
    before = db.get(SiteProject, pid).config
    english()
    r = client.post(f"/optimization/site/{pid}/upload/confirm", data={
        "action": "again", "token": _token(page), "filename": "dados.csv", "sheet_orders": sheet, "col_orders_qty": "4"})
    assert r.status_code == 200 and '<html lang="en' in r.text and "dados.csv" in r.text and _token(r.text) == _token(page)
    assert '"qty": 4' in re.search(r"MAP = (.*);", r.text).group(1)
    db.expire_all()
    assert db.get(SiteProject, pid).config == before


def test_bulk_delete_confirmation_goes_back_to_the_list(client, seeded):
    page = client.post("/bulk-delete/products/preview", data={"ids": seeded["p"], "back": "/products?q=H-"}).text
    assert 'data-nk-again-url="/bulk-delete/products/preview"' in page
    assert _next(page).endswith("next=/products%3Fq%3DH-")


def test_waiting_screen_survives_the_switch(client, db, seeded, english):
    """A espera de um cálculo tem endereço próprio: a busca em andamento não se perde na troca de idioma."""
    from services import jobs

    br = db.get(Branch, seeded["b"])
    go = []

    def fn(progress, cancelled):
        while not go:
            time.sleep(0.01)
        return {"error": "fim"}

    try:
        for owner, base in ((f"rearr:{br.id}:", "/layout/plan/rearrange"), (f"rearr:{br.id}:", "/layout/plan/combined"),
                            (f"recomp:{br.id}:", "/levels/recompose")):
            token = jobs.start(owner, fn)
            url = f"{base}/job/{token}/result"
            page = client.get(url, follow_redirects=False)
            assert page.status_code == 200 and f"{base}/job/{token}'" in page.text
            assert url in _next(page.text).replace("%2F", "/")
            assert '<html lang="en' in client.get(_next(page.text)).text
            client.cookies.delete("nk_lang")
    finally:
        go.append(1)
