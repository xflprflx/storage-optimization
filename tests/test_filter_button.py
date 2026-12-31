"""Filtros das listas: com campo de digitar, a consulta só sai no botão Filtrar (ou no Enter); ver nkAutoFilter em base.html."""
import re

import pytest

PAGES = ["/branches", "/warehouses", "/locations", "/levels", "/products", "/products/measures", "/packagings", "/packaging-models",
         "/bin-types", "/structures", "/structure-kinds", "/structure-pieces", "/lock-reasons", "/stock", "/demand",
         "/optimization/runs"]


@pytest.mark.parametrize("url", PAGES)
def test_typed_filter_waits_for_the_button(client, url):
    r = client.get(url)
    assert r.status_code == 200, url
    for form in re.findall(r"<form[^>]*data-autofilter.*?</form>", r.text, re.S):
        if re.search(r'<input(?![^>]*type="(?:hidden|checkbox|radio)")', form):
            assert re.search(r"<button(?![^>]*type=\"button\").*?Filtrar\s*</button>", form, re.S), url
            assert "form.submit()" not in form, url  # escolher num select não descarta o que falta preencher
